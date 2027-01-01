"""Give every new posting a verdict, cheapest checks first.

1. Rules on the title and board facts: most postings stop here, with no network or model call.
2. MyCareersFuture postings fetch their detail (description, agency code, years), then the rules
   run again with the new facts.
3. The model reads what's left; rules turn its facts into the verdict.
4. Eligible jobs are scored against the résumé, and scored again when the résumé changes.
5. Their requirements are listed one by one against the résumé, on the same terms.
6. (`tailor_new`) The best fits about to go out in the digest get a résumé tailored to them.

Network and model calls run in a thread pool; all database writes stay on the calling thread.
A posting whose call fails keeps no verdict and is retried on the next run.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import httpx

from . import answer, forms
from .compare import compare, version
from .connectors import DESCRIBE
from .decide import Criteria, Verdict, decide, prefilter
from .extract import Client, JobFacts, Usage, extract_with_retry, with_retry
from .match import RISE, match
from .profile import Profile
from .store import Application, Pending, Store, ToTailor
from .tailor import Compiler, Resume, Tailoring, ask, finish, with_projects

WORKERS = 8


@dataclass
class Stats:
    rules: int = 0  # rejected before any model call
    read: int = 0  # read by the model
    eligible: int = 0
    matched: int = 0  # eligible jobs scored against the résumé
    compared: int = 0  # eligible jobs whose requirements were compared with it
    failed: list[str] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0

    def __str__(self) -> str:
        return (f"{self.rules} rejected by rules, {self.read} read by the model, {self.eligible} eligible, "
                f"{self.matched} scored against the résumé, "
                f"{self.compared} compared with it, {len(self.failed)} failed; "
                f"{self.input_tokens} in / {self.output_tokens} out tokens")


def _parallel[I, T](fn: Callable[[I], T], items: list[I]) -> list[tuple[I, T | Exception]]:
    def safe(p: I) -> T | Exception:
        try:
            return fn(p)
        except Exception as e:  # one bad posting must not stop the batch
            return e

    with ThreadPoolExecutor(WORKERS) as pool:
        return list(zip(items, pool.map(safe, items), strict=True))


def process(store: Store, criteria: Criteria, http: httpx.Client, client: Client,
            resume: tuple[str, str] | None = None, bank: str = "") -> Stats:
    """`resume` is (text, hash) from match.load_resume; without it, jobs are judged but not scored.
    `bank` is what tailor.bank_text gives, for the comparison only: scores are the résumé's."""
    stats = Stats()

    def reject_by_rules(items: list[Pending]) -> list[Pending]:
        left = []
        for p in items:
            if reasons := prefilter(p.title, p.facts, criteria):
                store.save_verdict(p.id, Verdict(eligible=False, reasons=reasons))
                stats.rules += 1
            else:
                left.append(p)
        return left

    left = reject_by_rules(store.pending())

    # 2. details for boards whose lists have no descriptions (MyCareersFuture, Workday, SmartRecruiters)
    bare = [p for p in left if p.source in DESCRIBE and not p.description]
    bare.sort(key=lambda p: p.source == "workday")  # slow, and may refuse: it must not hold up the rest
    for p, result in _parallel(lambda p: DESCRIBE[p.source](http, p.external_id, p.facts), bare):
        if isinstance(result, Exception):
            stats.failed.append(f"{p.company}: {p.title}: detail: {result}")
            left.remove(p)
            continue
        p.description, extra = result
        p.facts = p.facts | extra
        store.save_details(p.id, p.description, extra)
    left = reject_by_rules(left)

    # 3. the model reads the rest
    def read(p: Pending) -> tuple[JobFacts, dict]:
        job, usage = extract_with_retry(client, company=p.company, title=p.title, location=p.location,
                                        description=p.description)
        return job, {"input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
                     "seconds": round(usage.seconds, 2)}

    for p, result in _parallel(read, left):
        if isinstance(result, Exception):
            stats.failed.append(f"{p.company}: {p.title}: model: {result}")
            continue
        job, usage = result
        verdict = decide(p.title, p.facts, job, criteria)
        store.save_verdict(p.id, verdict, job_facts=job.model_dump(), usage=usage)
        stats.read += 1
        stats.eligible += verdict.eligible
        stats.input_tokens += usage["input_tokens"]
        stats.output_tokens += usage["output_tokens"]

    # 4. score eligible jobs against the résumé, again whenever the résumé changes
    if resume:
        text, resume_hash = resume
        todo = store.to_match(resume_hash)
        scored = _parallel(lambda m: with_retry(lambda: match(client, text, company=m.company, title=m.title,
                                                               description=m.description)), todo)
        for m, result in scored:
            if isinstance(result, Exception):
                stats.failed.append(f"{m.company}: {m.title}: match: {result}")
                continue
            new, usage = result
            old = (m.match or {}).get("score")
            rose = m.digested and old is not None and new.score - old >= RISE
            store.save_match(m.id, new.model_dump(), resume_hash, resurface=rose)
            stats.matched += 1
            stats.input_tokens += usage.input_tokens
            stats.output_tokens += usage.output_tokens

        # 5. each requirement against the résumé, for jobs still open
        compared = _parallel(lambda p: with_retry(lambda: compare(
            client, text, company=p.company, title=p.title, description=p.description, bank=bank)),
                             store.to_compare(version(resume_hash, bank)))
        for p, result in compared:
            if isinstance(result, Exception):
                stats.failed.append(f"{p.company}: {p.title}: compare: {result}")
                continue
            rows, usage = result
            store.save_requirements(p.id, rows, version(resume_hash, bank))
            stats.compared += 1
            stats.input_tokens += usage.input_tokens
            stats.output_tokens += usage.output_tokens

    for line in stats.failed:
        print(f"  failed: {line}", file=sys.stderr)
    return stats


def redecide(store: Store, criteria: Criteria) -> int:
    """Apply changed criteria to everything the model has read, without calling it again.
    Postings rejected by rules alone get no verdict and go through `process` again."""
    count = 0
    for p in store.decided_with_facts():
        store.save_verdict(p.id, decide(p.title, p.facts, JobFacts.model_validate(p.job_facts), criteria))
        count += 1
    store.forget_rule_verdicts()
    return count


def tailor_new(store: Store, client: Client, resume: Resume, source_hash: str, compile_tex: Compiler, *,
               min_score: int, limit: int, http: httpx.Client | None = None,
               profile: Profile | None = None) -> tuple[int, list[str]]:
    """Prepare each well-fitting job about to go out: a tailored résumé, and with `http`, drafted
    answers to its application form where trawl can read the form. Returns (prepared, failures).
    Network and model calls run in parallel; compiling and saving stay on this thread."""
    failed: list[str] = []
    done = 0
    for p, result in _parallel(lambda p: prepare(client, resume, p, http, profile),
                               store.to_tailor(source_hash, min_score, limit)):
        try:
            if isinstance(result, Exception):
                raise result
            (t, usage), answers, note = result
            r = finish(resume, compile_tex, t, usage, p.title)
        except Exception as e:  # one job must not stop the rest
            failed.append(f"{p.company}: {p.title}: tailor: {e}")
            continue
        if note:
            failed.append(f"{p.company}: {p.title}: form: {note}")
        store.save_application(p.id, source_hash, r.record(), r.tex, r.pdf, answers)
        done += 1
    for line in failed:
        print(f"  failed: {line}", file=sys.stderr)
    return done, failed


def prepare(client: Client, resume: Resume, p: ToTailor, http: httpx.Client | None,
             profile: Profile | None) -> tuple[tuple[Tailoring, Usage], list[dict] | None, str]:
    """The model's tailoring, the drafted form answers (None if trawl can't read the form) and why
    the form failed, if it did; a form that fails never stops the résumé."""
    tailoring = with_retry(lambda: ask(client, resume, company=p.company, title=p.title,
                                       description=p.description, fit=p.match))
    if http is None:
        return tailoring, None, ""
    try:
        questions = forms.fetch(http, p.source, p.external_id, p.facts, p.url)
        if not questions:
            return tailoring, None, ""
        answers, _ = with_retry(lambda: answer.draft(client, questions, resume.text, profile,
                                                     company=p.company, title=p.title,
                                                     description=p.description))
    except Exception as e:  # noqa: BLE001
        return tailoring, None, str(e)
    return tailoring, [a.to_dict() for a in answers], ""


def prepare_one(store: Store, new_client: Callable[[], Client], loaded: tuple[Resume, str, Compiler],
                profile: Profile | None, http: httpx.Client | None, posting_id: int, *,
                again: bool = False, projects: list[str] | None = None) -> tuple[Application, str]:
    """One job's tailored résumé and drafted form, made now unless this résumé already has them (or
    `again`, or the person chose its `projects`); returns it and why the form couldn't be
    drafted, if it couldn't."""
    resume, rhash, compile_tex = loaded
    p = store.posting(posting_id)
    if p is None:
        raise ValueError(f"#{posting_id}: no such posting")
    used = with_projects(resume, projects) if projects else resume
    app = None if again or projects else store.application(posting_id, rhash)
    note = ""
    if app is None:
        (t, usage), answers, note = prepare(new_client(), used, p, http, profile)
        r = finish(used, compile_tex, t, usage, p.title, master=resume if projects else None)
        store.save_application(posting_id, rhash, r.record(), r.tex, r.pdf, answers)
        app = store.application(posting_id, rhash)
    return app, note
