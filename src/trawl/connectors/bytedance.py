"""TikTok's and ByteDance's careers sites, read through the JSON API their own pages use. The board
key is "tiktok" or "bytedance"; only Singapore's jobs are asked for, and the list has full text."""

from __future__ import annotations

import httpx

from ..models import Posting
from .parsing import html_to_text, join_locations

SINGAPORE = "CT_163"
PAGE = 100
MAX = 1500
# board: (API host, the site's own name for itself, company, job page)
SITES = {
    "tiktok": ("api.lifeattiktok.com", "tiktok", "TikTok", "https://lifeattiktok.com/search/{}"),
    "bytedance": ("jobs.bytedance.com", "en", "ByteDance", "https://joinbytedance.com/search/{}"),
}


def fetch(http: httpx.Client, board: str) -> list[Posting]:
    host, path, company, page = SITES[board]
    postings: list[Posting] = []
    for offset in range(0, MAX, PAGE):
        resp = http.post(f"https://{host}/api/v1/public/supplier/search/job/posts",
                         headers={"website-path": path, "accept-language": "en-US"},
                         json={"recruitment_id_list": [], "job_category_id_list": [],
                               "subject_id_list": [], "location_code_list": [SINGAPORE],
                               "keyword": "", "limit": PAGE, "offset": offset})
        resp.raise_for_status()
        data = resp.json().get("data") or {}
        jobs = data.get("job_post_list") or []
        for job in jobs:
            text = "\n".join(filter(None, (job.get("description"), job.get("requirement"))))
            kind = ((job.get("recruit_type") or {}).get("en_name") or "").lower()
            postings.append(Posting(
                source="bytedance",
                external_id=str(job["id"]),
                company=company,
                title=job["title"].strip(),
                url=page.format(job["id"]),
                location=join_locations((job.get("city_info") or {}).get("en_name")),
                posted_at=None,
                description=html_to_text(text),
                facts={"employment_types": ["internship/attachment"]} if kind == "intern" else {},
            ))
        if len(jobs) < PAGE or offset + PAGE >= (data.get("count") or 0):
            break
    return postings
