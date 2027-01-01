"""Amazon's job site (https://www.amazon.jobs/en/search.json). The board key is a country: "SGP"."""

from __future__ import annotations

from datetime import datetime

import httpx

from ..models import Posting
from .parsing import html_to_text

PAGE = 100
MAX = 1000


def _posted(text: str | None) -> datetime | None:
    try:
        return datetime.strptime(" ".join((text or "").split()), "%B %d, %Y").astimezone()
    except ValueError:
        return None


def fetch(http: httpx.Client, country: str) -> list[Posting]:
    postings: list[Posting] = []
    for offset in range(0, MAX, PAGE):
        resp = http.get("https://www.amazon.jobs/en/search.json", params={
            "normalized_country_code[]": country, "result_limit": PAGE, "offset": offset, "sort": "recent"})
        resp.raise_for_status()
        data = resp.json()
        jobs = data.get("jobs") or []
        for job in jobs:
            parts = [job.get(k) for k in ("description", "basic_qualifications", "preferred_qualifications")]
            postings.append(Posting(
                source="amazon",
                external_id=str(job["id_icims"]),
                company="Amazon",
                title=job["title"].strip(),
                url=f"https://www.amazon.jobs{job['job_path']}",
                location="Singapore" if country == "SGP" else job.get("location") or "",
                posted_at=_posted(job.get("posted_date")),
                description=html_to_text("<br>".join(filter(None, parts))),
            ))
        if len(jobs) < PAGE or offset + PAGE >= (data.get("hits") or 0):
            break
    return postings
