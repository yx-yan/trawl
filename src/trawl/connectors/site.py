"""A company's own careers page, for companies on no board trawl can read.

The key is the page's URL. Jobs are the page's schema.org JobPosting data, its links that read
like job titles, and headings that do, with the text under them, where a small company writes its
jobs on the page itself; `describe` opens one only if it survives the first rules, and notes when the page
isn't a job at all. Pages that draw their jobs with JavaScript show none here (watch.py reports
them, so a person can look).
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from html.parser import HTMLParser
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

import httpx

from ..models import Posting
from .parsing import html_to_text, parse_time

JOB_TITLE = re.compile(
    r"\b(engineer|developer|programmer|scientist|analyst|architect|consultant|strategist|"
    r"intern|interns|internships?|graduate|trainee|associate)\b", re.I)
# What a job's own page says somewhere, and an article or a product page seldom does
JOB_PAGE = re.compile(r"responsibilit|requirements|qualifications|what you.ll (do|be doing)|you will\b|"
                      r"about the (role|job)|job description|apply (now|for|here)", re.I)
# Listings of other companies' jobs, and sites trawl never reads
ELSEWHERE = ("linkedin.com", "indeed.com", "jobstreet.com", "glints.com", "bossjob.sg", "glassdoor.com",
             "mycareersfuture.gov.sg", "ycombinator.com", "facebook.com", "instagram.com")
HEADING = re.compile(r"<(h[1-6]|summary|button|strong)\b[^>]*>(.{5,300}?)</\1>", re.I | re.S)
# A section of a page needs more than an "apply" button: programmes and events have those too
JOB_SECTION = re.compile(r"responsibilit|requirements|qualifications|what you.ll (do|be doing)|you will\b|"
                         r"experience (in|with)\b", re.I)
MAX_JOBS = 200
MIN_SECTION, MAX_SECTION = 200, 8000
MIN_TEXT = 300
JOB_PATH = re.compile(r"career|job|position|vacanc|opening|opportunit", re.I)
ACRONYMS = re.compile(r"\b(ai|ml|qa|it|ui|ux|hr|iot|llm|sre|api|aws|sap|erp)\b", re.I)
MAX_REDIRECTS = 5


def public(url: str) -> bool:
    """A web address on a public host: these URLs come from employers' records and pages."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or "." not in host or host.endswith((".local", ".internal")):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return True


def get(http: httpx.Client, url: str) -> httpx.Response:
    """GET, following redirects to public hosts only."""
    for _ in range(MAX_REDIRECTS):
        if not public(url):
            raise httpx.UnsupportedProtocol(f"not a public web address: {url}")
        resp = http.get(url, follow_redirects=False)
        if not resp.has_redirect_location:
            return resp
        url = urljoin(str(resp.url), resp.headers["location"])
    raise httpx.TooManyRedirects(f"too many redirects: {url}")


class _Links(HTMLParser):
    """(href, text) of every link, and the text of every JSON-LD script."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.data: list[str] = []
        self._href: str | None = None
        self._text: list[str] = []
        self._json = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "a":
            self._close()
            self._href = a.get("href")
        elif tag == "script":
            self._json = (a.get("type") or "").lower() == "application/ld+json"

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._close()
        elif tag == "script":
            self._json = False
        elif self._href is not None:
            self._text.append("\n")  # a block inside the link ends: the title is its first line

    def handle_data(self, data: str) -> None:
        if self._json:
            self.data.append(data)
        elif self._href is not None:
            self._text.append(data)

    def _close(self) -> None:
        if self._href is not None:
            self.links.append((self._href, "".join(self._text)))
        self._href, self._text = None, []


def links(page: str, base: str) -> list[tuple[str, str]]:
    """Every web link on the page as (absolute URL, text), in order, each URL once."""
    parser = _Links()
    parser.feed(page)
    parser.close()
    out: dict[str, str] = {}
    for href, text in parser.links:
        url = urldefrag(urljoin(base, href.strip())).url
        if url.startswith(("http://", "https://")) and (
                not out.get(url, "").strip() or (title_of(text) and not title_of(out[url]))):
            out[url] = text
    return list(out.items())


def _structured(page: str) -> list[dict]:
    """The page's JobPosting records, wherever JSON-LD nests them."""
    parser = _Links()
    parser.feed(page)
    found: list[dict] = []

    def walk(node: object) -> None:
        if isinstance(node, list):
            for n in node:
                walk(n)
        elif isinstance(node, dict):
            if node.get("@type") == "JobPosting" and isinstance(node.get("title"), str):
                found.append(node)
            else:
                for n in node.values():
                    walk(n)

    for text in parser.data:
        try:
            walk(json.loads(text))
        except ValueError:
            continue
    return found


def _place(job: dict) -> str:
    places = job.get("jobLocation") or []
    names = []
    for p in places if isinstance(places, list) else [places]:
        address = p.get("address") if isinstance(p, dict) else None
        if isinstance(address, dict):
            country = address.get("addressCountry")
            country = country.get("name") if isinstance(country, dict) else country
            country = "Singapore" if country == "SG" else country
            names += [n for n in (address.get("addressLocality"), country) if isinstance(n, str) and n]
        elif isinstance(address, str):
            names.append(address)
    return ", ".join(dict.fromkeys(names))


def title_of(text: str) -> str:
    """The link's first line, if it reads like a job title."""
    line = next((" ".join(t.split()) for t in text.splitlines() if t.strip()), "")
    return line if " " in line and len(line) <= 120 and JOB_TITLE.search(line) else ""


def job_title(url: str, text: str) -> str:
    """The job a link leads to: its text, else ("Read more") the address, as /careers/data-engineer."""
    if title := title_of(text):
        return title
    folder, _, slug = urlsplit(url).path.rstrip("/").rpartition("/")
    words = re.sub(r"\.\w+$", "", unquote(slug)).replace("-", " ").replace("_", " ")
    words = ACRONYMS.sub(lambda m: m[0].upper(), words.title())
    return title_of(words) if JOB_PATH.search(folder) else ""


def elsewhere(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    return any(host == site or host.endswith(f".{site}") for site in ELSEWHERE)


def _sections(page: str) -> list[tuple[str, str]]:
    """(title, text) of jobs written on the page itself: a heading that reads like a job title, and
    the text up to the next one. Without real text under it, a heading is only a mention."""
    body = re.sub(r"<(script|style|noscript)\b.*?</\1>", " ", page, flags=re.S | re.I)
    heads = [(m.start(), m.end(), t) for m in HEADING.finditer(body)
             if (t := title_of(html_to_text(m.group(2))))]
    out = []
    for i, (_, end, title) in enumerate(heads):
        stop = heads[i + 1][0] if i + 1 < len(heads) else end + 3 * MAX_SECTION
        text = html_to_text(body[end:stop])[:MAX_SECTION]
        if len(text) >= MIN_SECTION and JOB_SECTION.search(text):
            out.append((title, text))
    return out


def parse(page: str, url: str) -> list[Posting]:
    company = (urlsplit(url).hostname or "").removeprefix("www.")
    here = urldefrag(url).url.rstrip("/")
    out: dict[str, Posting] = {}

    def add(job_url: str, title: str, location: str = "", description: str = "",
            posted_at: str | None = None) -> None:
        key = hashlib.sha1(job_url.encode()).hexdigest()[:20]
        out.setdefault(key, Posting("site", key, company, title, job_url, location,
                                    parse_time(posted_at), description, {"page": job_url}))

    for job in _structured(page):
        title = html_to_text(job["title"])
        link = job.get("url") if isinstance(job.get("url"), str) else ""
        job_url = urljoin(url, link) if link else f"{here}#{hashlib.sha1(title.encode()).hexdigest()[:8]}"
        if title and job_url.startswith(("http://", "https://")):
            add(job_url, title, _place(job), html_to_text(html_to_text(str(job.get("description") or ""))),
                job.get("datePosted") if isinstance(job.get("datePosted"), str) else None)
    for link, text in links(page, url):
        if link.rstrip("/") != here and not elsewhere(link) and (title := job_title(link, text)):
            add(link, title)
    linked = {p.title.lower() for p in out.values()}
    for title, text in _sections(page):
        if title.lower() not in linked:
            add(f"{here}#{hashlib.sha1(title.lower().encode()).hexdigest()[:8]}", title, description=text)
    return list(out.values())[:MAX_JOBS]


def fetch(http: httpx.Client, url: str) -> list[Posting]:
    resp = get(http, url)
    resp.raise_for_status()
    return parse(resp.text, str(resp.url))


def describe(http: httpx.Client, _external_id: str, facts: dict) -> tuple[str, dict]:
    """The job page's text. `job_page` is False for a page that is plainly something else, so the
    rules drop it without a model call."""
    resp = get(http, facts["page"])
    if resp.status_code in (404, 410):
        return "", {"job_page": False}
    resp.raise_for_status()
    if jobs := _structured(resp.text):
        text = html_to_text(html_to_text(str(jobs[0].get("description") or "")))
        if len(text) >= MIN_TEXT:
            place = _place(jobs[0])
            return (f"Location: {place}\n{text}" if place else text), {"job_page": True}
    body = re.sub(r"<(script|style|noscript|nav|header|footer)\b.*?</\1>", " ", resp.text, flags=re.S | re.I)
    text = html_to_text(body)
    return text, {"job_page": len(text) >= MIN_TEXT and bool(JOB_PAGE.search(text))}
