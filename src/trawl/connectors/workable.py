"""Workable job boards: https://apply.workable.com/api/v1/widget/accounts/<account>"""

from __future__ import annotations

import httpx

from ..models import Posting
from .parsing import html_to_text, join_locations, parse_time


def fetch(http: httpx.Client, account: str) -> list[Posting]:
    resp = http.get(f"https://apply.workable.com/api/v1/widget/accounts/{account}",
                    params={"details": "true"})
    resp.raise_for_status()
    data = resp.json()
    return [Posting(
        source="workable",
        external_id=job["shortcode"],
        company=data.get("name") or account,
        title=job["title"].strip(),
        url=job["url"],
        location=join_locations(*(", ".join(filter(None, (p.get("city"), p.get("country"))))
                                  for p in job.get("locations") or [job])),
        posted_at=parse_time(job.get("published_on")),
        description=html_to_text(job.get("description") or ""),
    ) for job in data.get("jobs") or []]
