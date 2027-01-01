"""Workday job sites (https://<tenant>.<wdN>.myworkdayjobs.com/<site>), read through the JSON API
their own pages use: POST /wday/cxs/<tenant>/<site>/jobs. A board key is "<tenant>.<wdN>/<site>",
e.g. "nvidia.wd5/NVIDIAExternalCareerSite".

Large employers list thousands of jobs, so the search asks for Singapore. The list has titles and
places but no descriptions; `describe` fetches one only for postings that survive the first rules,
as for MyCareersFuture. The list's `total` is only in the first page's answer. Applying needs a
Workday account with each employer, so trawl doesn't fill these forms.
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timedelta

import httpx

from ..models import Posting
from .parsing import html_to_text

PAGE = 20  # the most Workday returns per page
MAX = 400
# Without it Workday answers some networks (a cloud server's) with 429 Too Many Requests
JSON = {"Accept": "application/json"}

# It also limits how often a cloud server may ask, across all its employers, so requests go one at
# a time and one that is refused waits before asking again. Once a run has waited MAX_WAIT seconds in
# all, it asks Workday nothing more: what is left is tried again the next day.
WAITS = (10, 20, 30)
MAX_WAIT = 300
_one_at_a_time = threading.Lock()
_waited = 0


def _send(http: httpx.Client, method: str, url: str, **kwargs: object) -> dict:
    global _waited
    with _one_at_a_time:
        for wait in (*WAITS, None):
            if _waited >= MAX_WAIT:
                raise httpx.HTTPError("Workday is refusing requests; left for the next run")
            resp = http.request(method, url, headers=JSON, **kwargs)
            if resp.status_code != 429 or wait is None:
                break
            time.sleep(wait)
            _waited += wait
    resp.raise_for_status()
    return resp.json()


def _site(key: str) -> tuple[str, str]:
    """(the site's base URL, its API base) from "<tenant>.<wdN>/<site>"."""
    host, site = key.split("/", 1)
    tenant = host.split(".")[0]
    origin = f"https://{host}.myworkdayjobs.com"
    return f"{origin}/{site}", f"{origin}/wday/cxs/{tenant}/{site}"


def posted(text: str | None, now: datetime | None = None) -> datetime | None:
    """'Posted Today', 'Posted Yesterday', 'Posted 3 Days Ago', 'Posted 30+ Days Ago'."""
    if not text:
        return None
    now = now or datetime.now().astimezone()
    if "today" in text.lower():
        return now
    if "yesterday" in text.lower():
        return now - timedelta(days=1)
    m = re.search(r"(\d+)\+? days? ago", text, re.I)
    return now - timedelta(days=int(m.group(1))) if m else None


def location(job: dict) -> str:
    """The list says "2 Locations" for several; the path then names the first."""
    text = job.get("locationsText") or ""
    if not re.fullmatch(r"\d+ Locations?", text):
        return text
    parts = (job.get("externalPath") or "").split("/")
    first = parts[2].replace("-", " ") if len(parts) > 2 else ""
    return f"{first} (+ more)" if first else text


def fetch(http: httpx.Client, key: str) -> list[Posting]:
    base, api = _site(key)
    company = key.split(".")[0].capitalize()
    postings: list[Posting] = []
    total = None
    for offset in range(0, MAX, PAGE):
        data = _send(http, "POST", f"{api}/jobs", json={"appliedFacets": {}, "limit": PAGE,
                                                        "offset": offset, "searchText": "Singapore"})
        total = data.get("total") if total is None else total
        jobs = data.get("jobPostings") or []
        for job in jobs:
            path = job.get("externalPath")
            if not path:
                continue
            postings.append(Posting(
                source="workday",
                external_id=path,
                company=company,
                title=job["title"].strip(),
                url=f"{base}{path}",
                location=location(job),
                posted_at=posted(job.get("postedOn")),
                facts={"board": key},
            ))
        if not jobs or offset + PAGE >= (total or 0):
            break
    return postings


def describe(http: httpx.Client, external_id: str, facts: dict) -> tuple[str, dict]:
    """The posting's description, and its time type (Workday's "Full time" / "Part time")."""
    _, api = _site(facts["board"])
    info = _send(http, "GET", f"{api}{external_id}").get("jobPostingInfo") or {}
    extra = {"employment_types": [info["timeType"]]} if info.get("timeType") else {}
    return html_to_text(info.get("jobDescription") or ""), extra
