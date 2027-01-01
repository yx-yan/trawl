"""Watch companies' own careers sites for openings.

MyCareersFuture takes applications only from Singapore citizens and permanent residents, so its jobs
are never shown as jobs to apply to. They do say which companies are hiring for the right kind of
work. Those companies, and any in the person's own list (~/.trawl/watch.csv: company, careers_url),
are watched where a foreign candidate can apply:

1. `resolve` finds where a company lists its jobs: a board trawl can read (Greenhouse, Lever, Ashby,
   Workday, Workable, SmartRecruiters) linked from its site, else one guessed from its name that has the job
   MyCareersFuture advertises, else its careers page. It is looked up again after a while.
2. `collect` reads each of those every run, like the boards in sources.toml, and the postings go
   through the same rules, model and scores.

A company whose jobs can't be read (drawn with JavaScript, or no careers page) is reported, not
guessed about.
"""

from __future__ import annotations

import csv
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from .config import Sources
from .connectors import CONNECTORS, site
from .connectors.site import public
from .models import normalize_company
from .store import Store
from .where import board_leads, company_site

WORKERS = 8
MAX_PAGES = 5  # pages of one company's site opened to find its jobs
BOARD_LINKS = [
    ("greenhouse", re.compile(r"(?:job-)?boards(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?"
                              r"([a-z0-9_-]+)", re.I)),
    ("lever", re.compile(r"jobs\.lever\.co/([a-z0-9_.-]+)", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([a-z0-9_.%-]+)", re.I)),
    ("workable", re.compile(r"apply\.workable\.com/([a-z0-9_-]+)", re.I)),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([a-z0-9_-]+)", re.I)),
]
WORKDAY = re.compile(r"([a-z0-9_-]+\.wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[a-z]{2}/)?([a-z0-9_-]+)", re.I)
# Employers whose own careers site has a connector, by the start of the company's name
OWN = {"tiktok": ("bytedance", "tiktok"), "bytedance": ("bytedance", "bytedance"),
       "amazon": ("amazon", "SGP")}
NOT_BOARDS = {"embed", "v1", "api", "wday", "js", "j", "oneclick-ui"}
CAREERS = re.compile(r"career|\bjobs?\b|vacanc|openings|join[ -]?(us|our)|work[ -]with[ -]us|hiring|"
                     r"opportunit|internship", re.I)


@dataclass
class Target:
    company: str
    careers_url: str = ""  # from the person's list
    external_id: str = ""  # a MyCareersFuture posting, to look up the company's website
    title: str = ""  # the job it advertises there

    @property
    def key(self) -> str:
        return normalize_company(self.company)


@dataclass
class Place:
    """Where a company lists its jobs: `kind` is a connector's name, or "" if nowhere readable."""

    kind: str = ""
    key: str = ""
    website: str = ""
    icon: str = ""
    note: str = ""


def display_name(name: str) -> str:
    """MyCareersFuture gives registered names: "WENTI LABS PTE. LTD." reads as "Wenti Labs"."""
    name = re.sub(r"\s*\((private|singapore|sg|s)\)", "", name, flags=re.I)
    name = re.sub(r"[,\s]*\b(pte|private|ltd|limited)\b\.?", "", name, flags=re.I).strip(" .,")
    if name != name.upper():
        return name
    return " ".join(w if len(w) <= 3 and w not in ("THE", "AND", "RED") else w.capitalize()
                    for w in name.split())


def load_list(path: Path) -> list[Target]:
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f) if r.get("company") and r.get("careers_url")]
    return [Target(r["company"].strip(), r["careers_url"].strip()) for r in rows
            if not site.elsewhere(r["careers_url"]) or "ycombinator" in r["careers_url"]]


def covering(listed: dict[str, Target], key: str) -> Target | None:
    """The listed company that is, or owns, the one with this key: "micron" covers "micron semiconductor
    asia operations"."""
    owners = (t for k, t in listed.items() if len(k) >= 5 and key.startswith(f"{k} "))
    return listed.get(key) or next(owners, None)


def targets(listed: list[Target], hiring: list[dict]) -> list[Target]:
    """Each company once; one that is in both keeps the person's name and link, and the job. A listed
    company covers its subsidiaries: "Micron" is also "Micron Semiconductor Asia Operations"."""
    out: dict[str, Target] = {t.key: t for t in listed if t.key}
    named = dict(out)
    for h in hiring:
        t = Target(display_name(h["company"]), "", h["external_id"], h["title"])
        if known := covering(named, t.key) or out.get(t.key):
            known.external_id, known.title = known.external_id or t.external_id, known.title or t.title
        elif t.key:
            out[t.key] = t
    return [t for t in out.values() if t.careers_url or t.external_id]


def domain(url: str) -> str:
    """"careers.example.com.sg" -> "example.com.sg": the same company's other hosts share it."""
    labels = (urlsplit(url).hostname or "").split(".")
    return ".".join(labels[-3:] if len(labels) > 2 and len(labels[-2]) <= 3 else labels[-2:])


def boards_in(text: str) -> list[tuple[str, str]]:
    """Boards the page links to or embeds, as (connector, key), most mentioned first."""
    text = text.replace("\\/", "/").replace("\\u002F", "/")
    found: dict[tuple[str, str], int] = {}
    for kind, pattern in BOARD_LINKS:
        for m in pattern.finditer(text):
            key = unquote(m.group(1)).rstrip(".")
            if key.lower() not in NOT_BOARDS:
                found[kind, key] = found.get((kind, key), 0) + 1
    for m in WORKDAY.finditer(text):
        if m.group(2).lower() not in NOT_BOARDS:
            k = ("workday", f"{m.group(1)}/{m.group(2)}")
            found[k] = found.get(k, 0) + 1
    return sorted(found, key=lambda k: -found[k])


def icon_in(page: str, base: str) -> str:
    """The site's largest declared icon, for showing the company."""
    best, size = "", -1
    for tag in re.findall(r"<link\b[^>]+>", page, re.I):
        rel = re.search(r"""rel=["']([^"']+)""", tag, re.I)
        href = re.search(r"""href=["']([^"']+)""", tag, re.I)
        kind = rel[1].lower() if rel else ""
        if not href or "icon" not in kind or "mask" in kind or href[1].startswith("data:"):
            continue
        sizes = re.search(r"""sizes=["'](\d+)""", tag, re.I)
        n = int(sizes[1]) if sizes else 180 if "apple" in kind else 32
        if n > size:
            best, size = urljoin(base, href[1].replace("&amp;", "&")), n
    return best


def works(http: httpx.Client, kind: str, key: str) -> bool:
    try:
        return bool(CONNECTORS[kind](http, key))
    except (httpx.HTTPError, KeyError, ValueError):
        return False


def resolve(http: httpx.Client, t: Target) -> Place:
    website = t.careers_url or (company_site(http, t.external_id) if t.external_id else "") or ""
    place = Place(website=website)
    for kind, key in boards_in(website):  # the link is itself a board
        return replace(place, kind=kind, key=key)
    if website and (not public(website) or (site.elsewhere(website) and not t.careers_url)):
        return replace(place, website="", note="no usable website")

    best: tuple[int, str] = (0, "")
    queue, seen = [website] if website else [], set()
    careers = ""
    while queue and len(seen) < MAX_PAGES:
        url = queue.pop(0)
        if url.rstrip("/") in seen or not public(url):
            continue
        seen.add(url.rstrip("/"))
        try:
            resp = site.get(http, url)
        except httpx.HTTPError as e:
            place.note = place.note or f"site: {type(e).__name__}"
            continue
        if resp.status_code != 200 or "html" not in resp.headers.get("content-type", ""):
            place.note = place.note or f"site answered {resp.status_code}"
            continue
        page, here = resp.text, str(resp.url)
        place.icon = place.icon or icon_in(page, here)
        for kind, key in boards_in(here + " " + page)[:3]:
            if works(http, kind, key):
                return replace(place, kind=kind, key=key, note="")
        n = len(site.parse(page, here))
        if url != website or t.careers_url:
            careers = careers or here
            if n > best[0]:
                best = (n, here)
        onward = [u for u, text in site.links(page, here)
                  if (CAREERS.search(urlsplit(u).path) or (len(text.strip()) < 40 and CAREERS.search(text)))
                  and not site.job_title(u, text) and not site.elsewhere(u)
                  and domain(u) == domain(here)]
        queue += onward[:MAX_PAGES]
        if url == website and not onward and not t.careers_url:
            queue += [f"{here.rstrip('/')}/{path}" for path in ("careers", "jobs")]
    if best[0]:
        return replace(place, kind="site", key=best[1], note="")
    if t.title:  # a guessed board counts only with the advertised job on it
        for lead in board_leads(http, t.company, t.title, website or None):
            if lead.fillable:
                return replace(place, kind=lead.board, key=lead.slug, note="")
    if careers:  # kept and read every run: jobs may appear
        return replace(place, kind="site", key=careers, note="no jobs readable on the careers page")
    return replace(place, note=place.note or ("no careers page found" if website else "no website known"))


def client() -> httpx.Client:
    from .cli import USER_AGENT

    return httpx.Client(timeout=15, headers={"User-Agent": USER_AGENT, "Accept-Language": "en"})


def _parallel(fn, items: list) -> list:  # noqa: ANN001
    def safe(x):  # noqa: ANN001, ANN202
        try:
            return fn(x)
        except Exception as e:  # noqa: BLE001 - one odd site must not stop the rest
            return e

    with ThreadPoolExecutor(WORKERS) as pool:
        return list(zip(items, pool.map(safe, items), strict=True))


def refresh(store: Store, sources: Sources, http: httpx.Client, wanted: list[Target]) -> None:
    """Look up where companies list their jobs, for those new or not looked up lately."""
    due = store.companies_due([t.key for t in wanted])
    boards = {re.sub(r"[^a-z0-9]", "", key.lower()): (kind, key) for kind, keys in sources.boards.items()
              if kind not in ("mcf", "workday") for key in keys}

    def look(t: Target) -> Place:
        known = OWN.get(t.key.split()[0]) or boards.get(t.key.replace(" ", ""))
        return Place(*known, website=t.careers_url) if known else resolve(http, t)

    for t, place in _parallel(look, [t for t in wanted if t.key in due]):
        if isinstance(place, Exception):
            print(f"  watch/{t.company}: failed: {place}", file=sys.stderr)
            continue
        store.save_company(t.key, t.company, place)


def collect(store: Store, sources: Sources, http: httpx.Client, listed: list[Target]) -> int:
    """Read every watched company's jobs; returns how many are new."""
    wanted = targets(listed, store.hiring_companies())
    refresh(store, sources, http, wanted)
    known = {(kind, key.lower()) for kind, keys in sources.boards.items() for key in keys}
    places = [c for c in store.companies([t.key for t in wanted])
              if c["kind"] and (c["kind"], c["board"].lower()) not in known]
    # Workday limits how fast it may be asked, across all its employers: one at a time, after the rest
    fast = [c for c in places if c["kind"] != "workday"]
    slow = [c for c in places if c["kind"] == "workday"]
    read = _parallel(lambda c: CONNECTORS[c["kind"]](http, c["board"]), fast)
    for c in slow:
        try:
            read.append((c, CONNECTORS["workday"](http, c["board"])))
        except (httpx.HTTPError, KeyError, ValueError) as e:
            read.append((c, e))
    new = jobs = failed = 0
    for c, postings in read:
        if isinstance(postings, Exception):
            failed += 1
            print(f"  watch/{c['name']}: {c['kind']}: failed: {postings}", file=sys.stderr)
            continue
        # a careers page seldom says where a job is; the model reads that in the job itself
        # Workable names the employer itself, which can be a sister company
        kept = [p if c["kind"] == "workable" else replace(p, company=c["name"]) for p in postings
                if sources.wants(p.location) or (c["kind"] == "site" and not p.location)]
        jobs += len(kept)
        new += store.upsert(kept)
    print(f"  watch: {len(wanted)} companies, {len(places)} read here, {failed} failed; "
          f"{jobs} postings, {new} new")
    return new


def report(store: Store, listed: list[Target]) -> str:
    """Where each watched company's jobs are read, and which need a person to look."""
    rows = store.companies([t.key for t in targets(listed, store.hiring_companies())])
    lines = []
    for heading, group in (("Read every day", [r for r in rows if r["kind"] and not r["note"]]),
                           ("Look by hand", [r for r in rows if not r["kind"] or r["note"]])):
        lines += [f"{heading} ({len(group)})"]
        lines += [f"  {r['name']}: " + (f"{r['kind']} {r['board']}" if r["kind"] else r["website"] or "-")
                  + (f" ({r['note']})" if r["note"] else "") for r in group]
    return "\n".join(lines)
