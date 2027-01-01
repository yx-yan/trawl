"""Postgres storage for postings and the verdicts on them.

Every posting in a wanted location is kept, whatever its title: roles are judged by their
description, so the FDE-like ones with unhelpful titles must already be here.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .decide import Verdict
from .models import Posting

SCHEMA = """
CREATE TABLE IF NOT EXISTS postings (
    id          BIGSERIAL PRIMARY KEY,
    source      TEXT NOT NULL,
    external_id TEXT NOT NULL,
    company     TEXT NOT NULL,
    title       TEXT NOT NULL,
    url         TEXT NOT NULL,
    location    TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    posted_at   TIMESTAMPTZ,
    fingerprint TEXT NOT NULL,
    first_seen  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen   TIMESTAMPTZ NOT NULL DEFAULT now(),
    digested_at TIMESTAMPTZ,
    UNIQUE (source, external_id)
);
CREATE INDEX IF NOT EXISTS postings_fingerprint ON postings (fingerprint);
-- M1: board facts, the model's job facts, and the verdict
ALTER TABLE postings
    ADD COLUMN IF NOT EXISTS facts      JSONB NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS job_facts  JSONB,
    ADD COLUMN IF NOT EXISTS llm_usage  JSONB,
    ADD COLUMN IF NOT EXISTS track      TEXT,
    ADD COLUMN IF NOT EXISTS eligible   BOOLEAN,
    ADD COLUMN IF NOT EXISTS reasons    JSONB NOT NULL DEFAULT '[]',
    ADD COLUMN IF NOT EXISTS flags      JSONB NOT NULL DEFAULT '[]',
    ADD COLUMN IF NOT EXISTS decided_at TIMESTAMPTZ,
    DROP COLUMN IF EXISTS title_tier;
-- M1: how well the résumé (by hash) fits each eligible job
ALTER TABLE postings
    ADD COLUMN IF NOT EXISTS match       JSONB,
    ADD COLUMN IF NOT EXISTS resume_hash TEXT,
    ADD COLUMN IF NOT EXISTS resurface   BOOLEAN NOT NULL DEFAULT false;
-- M2: a résumé tailored to each job; M3 will move each one through approval to submission
CREATE TABLE IF NOT EXISTS applications (
    id          BIGSERIAL PRIMARY KEY,
    posting_id  BIGINT NOT NULL REFERENCES postings (id),
    source_hash TEXT NOT NULL,  -- the résumé and bank it was tailored from
    status      TEXT NOT NULL DEFAULT 'drafted',
    tailoring   JSONB NOT NULL,  -- the model's choices, what was put back or cut, token use
    resume_tex  TEXT NOT NULL,
    resume_pdf  BYTEA NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at     TIMESTAMPTZ,  -- when the PDF went out with the digest
    UNIQUE (posting_id, source_hash)
);
-- M2b: drafted answers to the application form (no profile text values, only field names)
ALTER TABLE applications ADD COLUMN IF NOT EXISTS answers JSONB;
-- M3: submission, and every step towards it (field names and counts, never the values typed)
ALTER TABLE applications ADD COLUMN IF NOT EXISTS submitted_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS audit_log (
    id         BIGSERIAL PRIMARY KEY,
    posting_id BIGINT NOT NULL REFERENCES postings (id),
    at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    event      TEXT NOT NULL,
    detail     JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS audit_log_posting ON audit_log (posting_id, at);
-- Where each application stands, whoever sent it: trawl records "applied" when it submits; the
-- person records applications made elsewhere (MyCareersFuture), interviews, offers and rejections
CREATE TABLE IF NOT EXISTS stages (
    id         BIGSERIAL PRIMARY KEY,
    posting_id BIGINT NOT NULL REFERENCES postings (id),
    stage      TEXT NOT NULL,  -- applied, interview, offer, rejected, withdrawn, skipped
    at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    note       TEXT NOT NULL DEFAULT '',
    by_trawl   BOOLEAN NOT NULL DEFAULT false  -- a submission trawl made: it can't be undone
);
CREATE INDEX IF NOT EXISTS stages_posting ON stages (posting_id, at);
-- Where else to apply for a job (where.py): same job elsewhere, the company's board, its site
ALTER TABLE postings
    ADD COLUMN IF NOT EXISTS leads    JSONB,
    ADD COLUMN IF NOT EXISTS leads_at TIMESTAMPTZ;
-- Each requirement of the job against the résumé (compare.py), by the résumé's hash
ALTER TABLE postings
    ADD COLUMN IF NOT EXISTS requirements      JSONB,
    ADD COLUMN IF NOT EXISTS requirements_hash TEXT;
-- Where each watched company lists its jobs (watch.py)
CREATE TABLE IF NOT EXISTS companies (
    key         TEXT PRIMARY KEY,  -- models.normalize_company
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT '',  -- a connector; empty when nowhere is readable
    board       TEXT NOT NULL DEFAULT '',
    website     TEXT NOT NULL DEFAULT '',
    icon        TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    resolved_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    intro       TEXT NOT NULL DEFAULT ''  -- one line on what it does (openings.py)
);
INSERT INTO stages (posting_id, stage, at, note, by_trawl)
    SELECT posting_id, 'applied', submitted_at, '', true FROM applications a
    WHERE status = 'submitted' AND submitted_at IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM stages s WHERE s.posting_id = a.posting_id AND s.stage = 'applied');
"""


STAGES = ("applied", "interview", "offer", "rejected", "withdrawn", "skipped")


def storable[T](value: T) -> T:
    """`value` without the NUL characters some careers pages contain: Postgres refuses them, in text
    and in JSON, and one such posting would stop the whole run."""
    match value:
        case str():
            return value.replace("\x00", "")  # type: ignore[return-value]
        case dict():
            return {storable(k): storable(v) for k, v in value.items()}  # type: ignore[return-value]
        case list() | tuple():
            return type(value)(storable(v) for v in value)  # type: ignore[return-value]
    return value


@dataclass
class Pending:
    """A posting without a verdict yet."""

    id: int
    source: str
    external_id: str
    company: str
    title: str
    location: str
    description: str
    facts: dict
    job_facts: dict | None


@dataclass
class ToMatch:
    id: int
    company: str
    title: str
    description: str
    match: dict | None
    digested: bool


@dataclass
class ToTailor:
    id: int
    company: str
    title: str
    description: str
    match: dict | None
    source: str = ""
    external_id: str = ""
    url: str = ""
    facts: dict = field(default_factory=dict)


@dataclass
class Application:
    posting_id: int
    company: str
    title: str
    url: str
    tailoring: dict
    resume_tex: str
    resume_pdf: bytes
    answers: list[dict] | None = None
    source_hash: str = ""
    status: str = "drafted"


@dataclass
class Row:
    id: int
    source: str
    company: str
    title: str
    url: str
    location: str
    track: str | None
    posted_at: datetime | None
    flags: list[str] = field(default_factory=list)
    match: dict | None = None

    @property
    def score(self) -> int:
        return (self.match or {}).get("score", -1)


@dataclass
class Batch:
    """What one digest covers: the jobs to send, jobs sent before that now fit the résumé
    much better, and a tally of why the rest were dropped."""

    rows: list[Row]
    rejected: Counter[str]
    decided_ids: list[int]
    resurfaced: list[Row] = field(default_factory=list)


class Store:
    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn

    @classmethod
    def connect(cls, url: str, **kwargs: Any) -> Store:
        # autocommit: each `with conn.transaction()` is then a real transaction. Without it, a
        # SELECT leaves a transaction open, the block becomes a savepoint, and nothing commits.
        conn = psycopg.connect(url, row_factory=dict_row, autocommit=True, **kwargs)
        conn.execute(SCHEMA)
        return cls(conn)

    def upsert(self, postings: Iterable[Posting]) -> int:
        """Insert new postings, refresh seen ones; returns how many were new."""
        new = 0
        with self.conn.transaction():
            for p in postings:
                row = self.conn.execute(
                    """
                    INSERT INTO postings (source, external_id, company, title, url, location,
                                          description, posted_at, fingerprint, facts)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (source, external_id) DO UPDATE SET
                        title = EXCLUDED.title, url = EXCLUDED.url, location = EXCLUDED.location,
                        description = CASE WHEN EXCLUDED.description <> ''
                                           THEN EXCLUDED.description ELSE postings.description END,
                        fingerprint = EXCLUDED.fingerprint,
                        facts = postings.facts || EXCLUDED.facts,
                        last_seen = now()
                    RETURNING (xmax = 0) AS inserted
                    """,
                    storable((p.source, p.external_id, p.company, p.title, p.url, p.location,
                              p.description, p.posted_at, p.fingerprint)) + (Jsonb(storable(p.facts)),),
                ).fetchone()
                new += bool(row and row["inserted"])
        return new

    def pending(self) -> list[Pending]:
        rows = self.conn.execute(
            """
            SELECT id, source, external_id, company, title, location, description, facts, job_facts
            FROM postings WHERE decided_at IS NULL ORDER BY first_seen DESC
            """
        ).fetchall()
        return [Pending(**r) for r in rows]

    def decided_with_facts(self) -> list[Pending]:
        """Postings the model has read, to re-apply changed criteria without new model calls."""
        rows = self.conn.execute(
            """
            SELECT id, source, external_id, company, title, location, description, facts, job_facts
            FROM postings WHERE job_facts IS NOT NULL
            """
        ).fetchall()
        return [Pending(**r) for r in rows]

    def save_details(self, posting_id: int, description: str, facts: dict) -> None:
        self.conn.execute(
            "UPDATE postings SET description = %s, facts = facts || %s WHERE id = %s",
            (storable(description), Jsonb(storable(facts)), posting_id),
        )

    def save_verdict(self, posting_id: int, verdict: Verdict, *, job_facts: dict | None = None,
                     usage: dict | None = None) -> None:
        self.conn.execute(
            """
            UPDATE postings SET eligible = %s, reasons = %s, flags = %s, decided_at = now(),
                job_facts = COALESCE(%s, job_facts), llm_usage = COALESCE(%s, llm_usage),
                track = COALESCE(%s, track)
            WHERE id = %s
            """,
            (verdict.eligible, Jsonb(verdict.reasons), Jsonb(verdict.flags),
             Jsonb(job_facts) if job_facts else None, Jsonb(usage) if usage else None,
             (job_facts or {}).get("track"), posting_id),
        )

    def to_match(self, resume_hash: str) -> list[ToMatch]:
        """Eligible postings not yet scored against this version of the résumé."""
        rows = self.conn.execute(
            """
            SELECT id, company, title, description, match, digested_at IS NOT NULL AS digested
            FROM postings WHERE eligible AND resume_hash IS DISTINCT FROM %s
            """,
            (resume_hash,),
        ).fetchall()
        return [ToMatch(**r) for r in rows]

    def save_match(self, posting_id: int, match: dict, resume_hash: str, *, resurface: bool) -> None:
        self.conn.execute(
            "UPDATE postings SET match = %s, resume_hash = %s, resurface = resurface OR %s WHERE id = %s",
            (Jsonb(match), resume_hash, resurface, posting_id),
        )

    def to_compare(self, resume_hash: str) -> list[ToTailor]:
        """Eligible, still-open postings whose requirements haven't been compared with this résumé."""
        rows = self.conn.execute(
            """
            SELECT id, company, title, description, match FROM postings
            WHERE eligible AND source <> 'mcf' AND description <> '' AND last_seen > now() - interval '3 days'
              AND requirements_hash IS DISTINCT FROM %s
            """,
            (resume_hash,),
        ).fetchall()
        return [ToTailor(**r) for r in rows]

    def save_requirements(self, posting_id: int, requirements: list[dict], resume_hash: str) -> None:
        self.conn.execute("UPDATE postings SET requirements = %s, requirements_hash = %s WHERE id = %s",
                          (Jsonb(requirements), resume_hash, posting_id))

    def to_tailor(self, source_hash: str, min_score: int, limit: int) -> list[ToTailor]:
        """Eligible jobs about to go out in the digest (new, or back because they fit better) that
        score at least `min_score` and have no résumé tailored from this résumé and bank yet.
        One per fingerprint, best scores first."""
        rows = self.conn.execute(
            """
            SELECT * FROM (
                SELECT DISTINCT ON (fingerprint) id, company, title, description, match, source,
                       external_id, url, facts
                FROM postings p
                WHERE eligible AND source <> 'mcf' AND (match->>'score')::int >= %s
                  AND (digested_at IS NULL OR resurface)
                  AND NOT EXISTS (SELECT 1 FROM applications a
                                  WHERE a.posting_id = p.id AND a.source_hash = %s)
                ORDER BY fingerprint, first_seen
            ) t ORDER BY (match->>'score')::int DESC, id LIMIT %s
            """,
            (min_score, source_hash, limit),
        ).fetchall()
        return [ToTailor(**r) for r in rows]

    def posting(self, posting_id: int) -> ToTailor | None:
        row = self.conn.execute(
            "SELECT id, company, title, description, match, source, external_id, url, facts "
            "FROM postings WHERE id = %s", (posting_id,)
        ).fetchone()
        return ToTailor(**row) if row else None

    def save_application(self, posting_id: int, source_hash: str, tailoring: dict, tex: str,
                         pdf: bytes, answers: list[dict] | None = None) -> None:
        self.conn.execute(
            """
            INSERT INTO applications (posting_id, source_hash, tailoring, resume_tex, resume_pdf, answers)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (posting_id, source_hash) DO UPDATE SET
                tailoring = EXCLUDED.tailoring, resume_tex = EXCLUDED.resume_tex,
                resume_pdf = EXCLUDED.resume_pdf, answers = EXCLUDED.answers, created_at = now(),
                sent_at = NULL
            """,
            (posting_id, source_hash, Jsonb(tailoring), tex, pdf,
             Jsonb(answers) if answers is not None else None),
        )

    def application(self, posting_id: int, source_hash: str) -> Application | None:
        row = self.conn.execute(
            f"{_APPLICATION} WHERE a.posting_id = %s AND a.source_hash = %s", (posting_id, source_hash)
        ).fetchone()
        return _application(row) if row else None

    def unsent_applications(self, posting_ids: list[int]) -> list[Application]:
        """The newest tailored résumé of each of these postings, if it hasn't been sent."""
        rows = self.conn.execute(
            """
            SELECT * FROM (
                SELECT DISTINCT ON (a.posting_id) a.posting_id, p.company, p.title, p.url, a.tailoring,
                       a.resume_tex, a.resume_pdf, a.answers, a.sent_at
                FROM applications a JOIN postings p ON p.id = a.posting_id
                WHERE a.posting_id = ANY(%s) ORDER BY a.posting_id, a.created_at DESC
            ) t WHERE sent_at IS NULL
            """,
            (posting_ids,),
        ).fetchall()
        return [_application(r) for r in rows]

    def mark_application_sent(self, posting_id: int) -> None:
        self.conn.execute("UPDATE applications SET sent_at = now() WHERE posting_id = %s AND sent_at IS NULL",
                          (posting_id,))

    def latest_application(self, posting_id: int) -> Application | None:
        """The newest tailored application for a posting, whatever résumé it came from."""
        row = self.conn.execute(f"{_APPLICATION} WHERE a.posting_id = %s ORDER BY a.created_at DESC LIMIT 1",
                                (posting_id,)).fetchone()
        return _application(row) if row else None

    def submitted(self, posting_id: int) -> bool:
        return self.conn.execute("SELECT 1 FROM applications WHERE posting_id = %s AND status = 'submitted'",
                                 (posting_id,)).fetchone() is not None

    def mark_submitted(self, posting_id: int, source_hash: str) -> None:
        with self.conn.transaction():
            self.conn.execute("UPDATE applications SET status = 'submitted', submitted_at = now() "
                              "WHERE posting_id = %s AND source_hash = %s", (posting_id, source_hash))
            self.add_stage(posting_id, "applied", by_trawl=True)

    def add_stage(self, posting_id: int, stage: str, note: str = "", *, by_trawl: bool = False) -> int:
        if stage not in STAGES:
            raise ValueError(f"unknown stage: {stage}")
        row = self.conn.execute("INSERT INTO stages (posting_id, stage, note, by_trawl) "
                                "VALUES (%s, %s, %s, %s) RETURNING id",
                                (posting_id, stage, note, by_trawl)).fetchone()
        return row["id"]

    def siblings(self, posting_id: int) -> list[dict]:
        """The same job (same fingerprint) on other boards."""
        return self.conn.execute(
            """SELECT o.id, o.source, o.url FROM postings p JOIN postings o
               ON o.fingerprint = p.fingerprint AND o.id <> p.id WHERE p.id = %s ORDER BY o.id""",
            (posting_id,)).fetchall()

    def save_leads(self, posting_id: int, leads: list[dict]) -> None:
        self.conn.execute("UPDATE postings SET leads = %s, leads_at = now() WHERE id = %s",
                          (Jsonb(leads), posting_id))

    def without_leads(self, source: str = "mcf", days: int = 7) -> list[int]:
        """Eligible, still-open jobs on a board trawl can't apply to, whose leads are missing or old."""
        rows = self.conn.execute(
            """SELECT id FROM postings
               WHERE eligible AND source = %s AND last_seen > now() - interval '3 days'
                 AND (leads_at IS NULL OR leads_at < now() - make_interval(days => %s))
               ORDER BY (match->>'score')::int DESC NULLS LAST""", (source, days)).fetchall()
        return [r["id"] for r in rows]

    def hiring_companies(self, days: int = 60) -> list[dict]:
        """Companies MyCareersFuture showed hiring for suitable work lately, with the best such job."""
        return self.conn.execute(
            """SELECT DISTINCT ON (company) company, external_id, title FROM postings
               WHERE source = 'mcf' AND eligible AND last_seen > now() - make_interval(days => %s)
               ORDER BY company, (match->>'score')::int DESC NULLS LAST, last_seen DESC""",
            (days,)).fetchall()

    def companies(self, keys: list[str]) -> list[dict]:
        return self.conn.execute("SELECT * FROM companies WHERE key = ANY(%s) ORDER BY lower(name)",
                                 (keys,)).fetchall()

    def companies_due(self, keys: list[str]) -> set[str]:
        """Those to look up: new, found two weeks ago, or not readable when looked at three days ago."""
        fresh = self.conn.execute(
            """SELECT key FROM companies WHERE key = ANY(%s) AND resolved_at > now() -
                   CASE WHEN kind <> '' AND note = '' THEN interval '14 days' ELSE interval '3 days' END""",
            (keys,)).fetchall()
        return set(keys) - {r["key"] for r in fresh}

    def save_company(self, key: str, name: str, place: Any) -> None:
        self.conn.execute(
            """INSERT INTO companies (key, name, kind, board, website, icon, note)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (key) DO UPDATE SET name = EXCLUDED.name, kind = EXCLUDED.kind,
                   board = EXCLUDED.board, website = EXCLUDED.website, icon = EXCLUDED.icon,
                   note = EXCLUDED.note, resolved_at = now()""",
            (key, name, place.kind, place.key, place.website, place.icon, place.note))

    def save_intro(self, key: str, name: str, intro: str) -> None:
        self.conn.execute(
            """INSERT INTO companies (key, name, intro, resolved_at) VALUES (%s, %s, %s, 'epoch')
               ON CONFLICT (key) DO UPDATE SET intro = EXCLUDED.intro""", (key, name, intro))

    def openings(self, min_score: int, *, adverts: bool = False) -> list[dict]:
        """Open jobs that fit, on the employer's own site, with nothing recorded for them yet. With
        `adverts`, instead those seen only on MyCareersFuture, where the candidate can't apply."""
        return self.conn.execute(
            """SELECT * FROM (
                   SELECT DISTINCT ON (p.fingerprint) p.id, p.source, p.company, p.title, p.url, p.location,
                          p.description, p.flags, p.facts, (p.match->>'score')::int AS score,
                          p.match->'gaps' AS gaps, p.first_seen
                   FROM postings p
                   WHERE p.eligible AND (p.source = 'mcf') = %s AND p.last_seen > now() - interval '3 days'
                     AND (p.match->>'score')::int >= %s
                     AND (p.source <> 'mcf' OR NOT EXISTS (
                         SELECT 1 FROM postings o WHERE o.fingerprint = p.fingerprint AND o.source <> 'mcf'
                             AND o.last_seen > now() - interval '3 days'))
                     AND NOT EXISTS (SELECT 1 FROM stages s JOIN postings o ON o.id = s.posting_id
                                     WHERE o.fingerprint = p.fingerprint)
                   ORDER BY p.fingerprint, p.first_seen
               ) t ORDER BY score DESC, id""", (adverts, min_score)).fetchall()

    def remove_stage(self, stage_id: int) -> bool:
        """Undo a stage the person recorded; one trawl recorded for a submission it made stays."""
        return self.conn.execute("DELETE FROM stages WHERE id = %s AND NOT by_trawl RETURNING id",
                                 (stage_id,)).fetchone() is not None

    def submitted_since(self, hours: int = 24) -> int:
        row = self.conn.execute("SELECT count(*) AS n FROM audit_log WHERE event = 'submitted' "
                                "AND at > now() - make_interval(hours => %s)", (hours,)).fetchone()
        return row["n"]

    def log(self, posting_id: int, event: str, **detail: Any) -> None:
        self.conn.execute("INSERT INTO audit_log (posting_id, event, detail) VALUES (%s, %s, %s)",
                          (posting_id, event, Jsonb(detail)))

    def audit(self, posting_id: int) -> list[dict]:
        return self.conn.execute("SELECT at, event, detail FROM audit_log WHERE posting_id = %s "
                                 "ORDER BY at, id", (posting_id,)).fetchall()

    def gap_counts(self, days: int = 14) -> list[tuple[str, int, int]]:
        """(gap, jobs, FDE jobs) across eligible jobs still listed in the last `days` days."""
        rows = self.conn.execute(
            """
            SELECT g.gap, count(*) AS jobs, count(*) FILTER (WHERE p.track = 'fde') AS fde
            FROM postings p, jsonb_array_elements_text(p.match->'gaps') AS g(gap)
            WHERE p.eligible AND p.last_seen > now() - make_interval(days => %s)
            GROUP BY g.gap ORDER BY count(*) FILTER (WHERE p.track = 'fde') * 2 + count(*) DESC, g.gap
            """,
            (days,),
        ).fetchall()
        return [(r["gap"], r["jobs"], r["fde"]) for r in rows]

    def forget_job_facts(self) -> None:
        """Drop every verdict and the model's facts, so all postings are read again (after the
        extraction prompt or schema changes)."""
        self.conn.execute("UPDATE postings SET job_facts = NULL, llm_usage = NULL, track = NULL, "
                          "decided_at = NULL, eligible = NULL")

    def forget_other_tracks(self) -> int:
        """Have the model read again the postings dropped only for being no FDE job or path to one
        (after the tracks change); returns how many. They can then be sent as new."""
        return self.conn.execute(
            "UPDATE postings SET job_facts = NULL, llm_usage = NULL, track = NULL, decided_at = NULL, "
            "eligible = NULL, digested_at = NULL "
            "WHERE NOT eligible AND track = 'other' AND jsonb_array_length(reasons) = 1").rowcount

    def forget_rule_verdicts(self) -> None:
        """Drop verdicts made by rules alone, so changed criteria can let those postings through."""
        self.conn.execute("UPDATE postings SET decided_at = NULL WHERE job_facts IS NULL")

    def undigested(self) -> Batch:
        """Eligible postings not yet sent, one per fingerprint, skipping jobs already sent from
        another board, and MyCareersFuture's, which only citizens and PRs can apply to; plus why
        the other newly decided postings were dropped."""
        rows = self.conn.execute(
            """
            SELECT DISTINCT ON (fingerprint)
                   id, source, company, title, url, location, track, posted_at, flags, match
            FROM postings p
            WHERE digested_at IS NULL AND eligible AND source <> 'mcf'
              AND NOT EXISTS (SELECT 1 FROM postings d
                              WHERE d.fingerprint = p.fingerprint AND d.digested_at IS NOT NULL
                                AND d.source <> 'mcf')
            ORDER BY fingerprint, first_seen
            """
        ).fetchall()
        rejected = self.conn.execute(
            """
            SELECT id, reasons FROM postings
            WHERE digested_at IS NULL AND decided_at IS NOT NULL AND NOT eligible
            """
        ).fetchall()
        resurfaced = self.conn.execute(
            """
            SELECT id, source, company, title, url, location, track, posted_at, flags, match
            FROM postings WHERE resurface AND eligible AND digested_at IS NOT NULL AND source <> 'mcf'
            """
        ).fetchall()
        tally: Counter[str] = Counter()
        for r in rejected:
            tally[_reason_kind(r["reasons"][0])] += 1
        return Batch(rows=[Row(**r) for r in rows], rejected=tally,
                     decided_ids=[r["id"] for r in rows] + [r["id"] for r in rejected],
                     resurfaced=[Row(**r) for r in resurfaced])

    def mark_digested(self, batch: Batch) -> None:
        with self.conn.transaction():
            self.conn.execute(
                """
                UPDATE postings SET digested_at = now()
                WHERE (id = ANY(%s)
                       OR fingerprint IN (SELECT fingerprint FROM postings WHERE id = ANY(%s) AND eligible))
                  AND digested_at IS NULL
                """,
                (batch.decided_ids, batch.decided_ids),
            )
            self.conn.execute("UPDATE postings SET resurface = false WHERE id = ANY(%s)",
                              ([r.id for r in batch.resurfaced],))


_APPLICATION = """
    SELECT a.posting_id, p.company, p.title, p.url, a.tailoring, a.resume_tex, a.resume_pdf, a.answers,
           a.source_hash, a.status, a.sent_at
    FROM applications a JOIN postings p ON p.id = a.posting_id
"""


def _application(row: dict) -> Application:
    return Application(**{k: v for k, v in row.items() if k != "sent_at"}
                       | {"resume_pdf": bytes(row["resume_pdf"])})


def _reason_kind(reason: str) -> str:
    """'needs 5+ years' -> 'needs N+ years', so the digest can tally reasons."""
    for kind in ("senior title", "employment", "level", "not FDE or a path", "requires"):
        if reason.startswith(kind):
            return kind
    if reason.startswith("needs"):
        return "too much experience"
    if reason.startswith("pay up to"):
        return "pay below S Pass minimum"
    return reason
