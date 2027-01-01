"""Watching companies' own careers sites: finding where the jobs are, reading them, and what is shown.
All offline: sites and boards are faked."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from conftest import FakeClient, job_facts

from trawl import openings as openings_module
from trawl import watch
from trawl.config import Sources
from trawl.connectors import amazon, bytedance, site, workable, workday
from trawl.decide import Criteria, Verdict, prefilter
from trawl.models import Posting

TEXT = "You will build software with customers. Requirements: Python. " * 8
SOURCES = Sources(locations=["Singapore"], boards={})


def web(pages: dict[str, str | httpx.Response]) -> httpx.Client:
    """A client for a few pages by URL; anything else is 404."""
    def handler(request: httpx.Request) -> httpx.Response:
        page = pages.get(str(request.url).rstrip("/"))
        if page is None:
            return httpx.Response(404)
        return page if isinstance(page, httpx.Response) else httpx.Response(200, html=page)
    return httpx.Client(transport=httpx.MockTransport(handler))


# -- reading a careers page ---------------------------------------------------

def test_jobs_from_structured_data() -> None:
    data = {"@graph": [{"@type": "JobPosting", "title": "AI Engineer", "url": "/jobs/1",
                        "datePosted": "2026-12-30", "description": "&lt;p&gt;Build agents&lt;/p&gt;",
                        "jobLocation": {"address": {"addressLocality": "Singapore",
                                                    "addressCountry": "SG"}}}]}
    [job] = site.parse(f'<script type="application/ld+json">{json.dumps(data)}</script>', "https://acme.sg/careers")
    assert (job.title, job.url, job.location) == ("AI Engineer", "https://acme.sg/jobs/1", "Singapore")
    assert job.description == "Build agents" and job.posted_at.year == 2026


def test_jobs_from_links() -> None:
    page = """<a href="/careers">Careers</a> <a href="/about">About our engineers and what they do</a>
        <a href="/careers/data-engineer">Read more</a>
        <a href="/careers/7"><h3>Software Engineer</h3><p>Singapore</p></a>
        <a href="https://www.linkedin.com/jobs/view/1">AI Engineer</a>"""
    jobs = site.parse(page, "https://acme.sg/careers")
    assert {(j.title, j.url) for j in jobs} >= {("Data Engineer", "https://acme.sg/careers/data-engineer"),
                                                ("Software Engineer", "https://acme.sg/careers/7")}
    assert not [j for j in jobs if "linkedin" in j.url]


def test_a_title_from_the_address() -> None:
    assert site.job_title("https://a.sg/careers/junior-qa-engineer/", "Read more") == "Junior QA Engineer"
    assert site.job_title("https://a.sg/blog/life-as-an-engineer", "Read more") == ""


def test_jobs_written_on_the_page() -> None:
    page = f"<h3>AI Engineer</h3><p>{TEXT}</p><h3>Data Analyst</h3><p>Soon.</p>"
    [job] = site.parse(page, "https://acme.sg/careers")
    assert job.title == "AI Engineer" and "Requirements" in job.description
    assert job.url.startswith("https://acme.sg/careers#")
    assert site.parse(page, "https://acme.sg/careers") == [job]  # the same id every day


def test_a_page_that_isnt_a_job_is_dropped_by_the_rules() -> None:
    http = web({"https://acme.sg/jobs/1": f"<nav>Menu</nav><p>{TEXT}</p>",
                "https://acme.sg/blog/1": "<p>Our engineers went hiking.</p>"})
    text, facts = site.describe(http, "x", {"page": "https://acme.sg/jobs/1"})
    assert facts == {"job_page": True} and "Requirements" in text and "Menu" not in text
    for page in ("https://acme.sg/blog/1", "https://acme.sg/gone"):
        _, facts = site.describe(http, "x", {"page": page})
        assert prefilter("Software Engineer", facts, Criteria()) == ["not a job page"]


def test_only_public_addresses_are_opened() -> None:
    inside = httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})
    for url in ("http://localhost/", "http://10.0.0.1/", "file:///etc/passwd", "https://acme.sg/careers"):
        with pytest.raises(httpx.HTTPError):
            site.get(web({"https://acme.sg/careers": inside}), url)


# -- employers' own APIs ------------------------------------------------------

def test_bytedance_pages_through_singapore_jobs() -> None:
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        asked.append((request.url.host, body["offset"], body["location_code_list"]))
        jobs = [{"id": str(i), "title": "AI Engineer Intern", "description": "Build", "requirement": "Python",
                 "recruit_type": {"en_name": "Intern"}, "city_info": {"en_name": "Singapore"}}
                for i in range(body["offset"], min(body["offset"] + 100, 130))]
        return httpx.Response(200, json={"data": {"count": 130, "job_post_list": jobs}})

    jobs = bytedance.fetch(httpx.Client(transport=httpx.MockTransport(handler)), "tiktok")
    assert len(jobs) == 130 and asked == [("api.lifeattiktok.com", 0, ["CT_163"]),
                                          ("api.lifeattiktok.com", 100, ["CT_163"])]
    assert (jobs[0].company, jobs[0].url) == ("TikTok", "https://lifeattiktok.com/search/0")
    assert jobs[0].description == "Build\nPython" and jobs[0].facts["employment_types"]


def test_amazon() -> None:
    job = {"id_icims": "9", "title": "Cloud Support Associate", "job_path": "/en/jobs/9/x",
           "location": "SG, Singapore", "posted_date": "December 28, 2026",
           "description": "Help<br/>customers",
           "basic_qualifications": "- Linux"}
    http = httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"hits": 1, "jobs": [job]})))
    [p] = amazon.fetch(http, "SGP")
    assert (p.url, p.location, p.posted_at.day) == ("https://www.amazon.jobs/en/jobs/9/x", "Singapore", 28)
    assert "Linux" in p.description


def test_workable() -> None:
    job = {"title": "AI Engineer", "shortcode": "A1", "url": "https://apply.workable.com/j/A1",
           "published_on": "2026-12-01", "locations": [{"city": "Singapore", "country": "Singapore"}],
           "description": "<p>Build</p>"}
    http = httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"name": "Acme", "jobs": [job]})))
    [p] = workable.fetch(http, "acme")
    assert (p.company, p.external_id, p.description) == ("Acme", "A1", "Build") and "Singapore" in p.location


def test_workday_waits_when_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[int] = []
    monkeypatch.setattr(workday, "_waited", 0)
    monkeypatch.setattr(workday.time, "sleep", waits.append)
    answers = [httpx.Response(429), httpx.Response(429),
               httpx.Response(200, json={"total": 0, "jobPostings": []})]
    http = httpx.Client(transport=httpx.MockTransport(lambda r: answers.pop(0)))
    assert workday.fetch(http, "acme.wd3/Careers") == []
    assert waits == list(workday.WAITS[:2])
    answers += [httpx.Response(429)] * 4
    with pytest.raises(httpx.HTTPStatusError):  # gives up rather than asking for ever
        workday.fetch(http, "acme.wd3/Careers")
    monkeypatch.setattr(workday, "_waited", workday.MAX_WAIT)
    with pytest.raises(httpx.HTTPError, match="next run"):  # and then stops asking: no answer is left here
        workday.fetch(http, "acme.wd3/Careers")


# -- where a company lists its jobs -------------------------------------------

def test_display_name() -> None:
    assert watch.display_name("WENTI LABS PTE. LTD.") == "Wenti Labs"
    assert watch.display_name("Acme (Singapore) Private Limited") == "Acme"


def test_targets_merge_the_list_with_who_is_hiring(tmp_path: Path) -> None:
    (tmp_path / "watch.csv").write_text("company,careers_url\nMicron,https://micron.com/careers\n"
                                        "Seen only there,https://www.mycareersfuture.gov.sg/job/1\n")
    listed = watch.load_list(tmp_path / "watch.csv")
    assert watch.load_list(tmp_path / "none.csv") == []
    got = watch.targets(listed, [
        {"company": "MICRON SEMICONDUCTOR ASIA PTE. LTD.", "external_id": "a", "title": "AI Engineer"},
        {"company": "WENTI LABS PTE. LTD.", "external_id": "b", "title": "FDE"}])
    assert [(t.company, t.careers_url, t.external_id) for t in got] == [
        ("Micron", "https://micron.com/careers", "a"), ("Wenti Labs", "", "b")]


def test_boards_in_a_page() -> None:
    page = """<a href="https://boards.greenhouse.io/embed/job_board?for=acme"></a> jobs.lever.co/acme-2/1
        "https:\\/\\/jobs.ashbyhq.com\\/Acme%20AI" https://acme.wd3.myworkdayjobs.com/en-US/Careers/job/1
        https://apply.workable.com/acme3/"""
    assert set(watch.boards_in(page)) == {("greenhouse", "acme"), ("lever", "acme-2"), ("ashby", "Acme AI"),
                                          ("workday", "acme.wd3/Careers"), ("workable", "acme3")}


def test_resolve_follows_the_site_to_its_board(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(watch.CONNECTORS, "lever", lambda *_: [Posting("lever", "1", "", "x", "u", "", None)])
    http = web({"https://acme.sg": '<link rel="apple-touch-icon" href="/i.png">'
                                   '<a href="/careers">Careers</a>',
                "https://acme.sg/careers": '<a href="https://jobs.lever.co/acme">See jobs</a>'})
    place = watch.resolve(http, watch.Target("Acme", "https://acme.sg"))
    assert (place.kind, place.key, place.icon) == ("lever", "acme", "https://acme.sg/i.png")


def test_resolve_settles_on_the_page_with_the_jobs() -> None:
    http = web({"https://acme.sg": '<a href="/careers">Careers</a>',
                "https://acme.sg/careers": '<a href="/careers/openings">Openings</a>',
                "https://acme.sg/careers/openings": '<a href="/careers/ai-engineer">More</a>',
                "https://acme.sg/careers/ai-engineer": f"<h1>AI Engineer</h1><p>{TEXT}</p>"})
    place = watch.resolve(http, watch.Target("Acme", "https://acme.sg"))
    assert (place.kind, place.key, place.note) == ("site", "https://acme.sg/careers/openings", "")


def test_resolve_says_when_nothing_is_readable(monkeypatch: pytest.MonkeyPatch) -> None:
    http = web({"https://acme.sg": '<a href="/careers">Careers</a>',
                "https://acme.sg/careers": "<div id=app></div>"})
    place = watch.resolve(http, watch.Target("Acme", "https://acme.sg"))
    assert (place.kind, place.note) == ("site", "no jobs readable on the careers page")
    monkeypatch.setattr(watch, "company_site", lambda _h, _i: None)
    monkeypatch.setattr(watch, "board_leads", lambda *_a: [])
    assert watch.resolve(http, watch.Target("Acme", "", "id", "FDE")).note == "no website known"


# -- with the database --------------------------------------------------------

def add(store, source: str, ext: str, company: str, title: str, score: int = 70) -> int:  # noqa: ANN001
    store.upsert([Posting(source, ext, company, title, f"https://{source}/{ext}", "Singapore", None, "text")])
    pid = store.conn.execute("SELECT id FROM postings WHERE source = %s AND external_id = %s",
                             (source, ext)).fetchone()["id"]
    store.save_verdict(pid, Verdict(True), job_facts=job_facts())
    store.save_match(pid, {"score": score, "strengths": [], "gaps": ["rag"], "angle": "x"}, "h",
                     resurface=False)
    return pid


def test_collect_reads_the_companies_mycareersfuture_shows_hiring(store, monkeypatch) -> None:  # noqa: ANN001
    add(store, "mcf", "m1", "ACME PTE. LTD.", "AI Engineer")
    monkeypatch.setattr(watch, "company_site", lambda _h, _i: "https://acme.sg")
    page = '<a href="/careers">Careers</a><a href="/careers/1">AI Engineer</a>'
    http = web({"https://acme.sg": page, "https://acme.sg/careers": page})
    assert watch.collect(store, SOURCES, http, []) == 1
    assert watch.collect(store, SOURCES, http, []) == 0  # not looked up or added twice
    [job] = store.conn.execute("SELECT company, title, url FROM postings WHERE source = 'site'").fetchall()
    assert (job["company"], job["url"]) == ("Acme", "https://acme.sg/careers/1")
    assert "Acme: site https://acme.sg" in watch.report(store, [])


def test_a_site_that_fails_doesnt_stop_the_rest(store) -> None:  # noqa: ANN001
    listed = [watch.Target("Gone", "https://gone.sg/careers"), watch.Target("Acme", "https://acme.sg/careers")]
    http = web({"https://acme.sg/careers": '<a href="/careers/1">AI Engineer</a>'})
    assert watch.collect(store, SOURCES, http, listed) == 1
    assert "Gone: https://gone.sg/careers (site answered 404)" in watch.report(store, listed)


def test_mycareersfuture_jobs_are_never_shown(store) -> None:  # noqa: ANN001
    add(store, "mcf", "m1", "ACME PTE. LTD.", "AI Engineer")
    assert store.undigested().rows == [] and store.openings(60) == [] and store.to_tailor("h", 60, 5) == []
    store.conn.execute("UPDATE postings SET digested_at = now()")  # one sent before this rule
    add(store, "site", "s1", "Acme", "AI Engineer")
    assert [r.source for r in store.undigested().rows] == ["site"]  # its official copy is news


def test_openings_link_adverts_to_the_employer(store) -> None:  # noqa: ANN001
    for i, company in enumerate(["ACME PTE. LTD.", "ROBOT WORKS PTE. LTD.", "CORE PTE. LTD.",
                                 "TIKTOK PTE. LTD."]):
        add(store, "mcf", f"m{i}", company, "AI Engineer", 90 - i)
    add(store, "mcf", "twin", "Echo", "AI Engineer", 70)
    add(store, "site", "twin", "Echo Pte Ltd", "AI Engineer", 70)  # its own copy is the one to show
    store.save_company("core", "Core", watch.Place(kind="site", key="https://core.sg/jobs", website="https://core.sg"))
    got = openings_module.openings(store, 60, lambda: FakeClient({"intro": "x"}), "English",
                                   listed=[watch.Target("Robot", "https://bolt.sg/careers"),
                                           watch.Target("Robot Works", "https://robotics.bolt.sg/careers")])
    links = {o["company"]: (o["entry"], o["url"]) for o in got}
    assert links["ACME PTE. LTD."][0] == "search" and "google.com/search?q=acme" in links["ACME PTE. LTD."][1]
    assert links["ROBOT WORKS PTE. LTD."] == ("careers", "https://robotics.bolt.sg/careers")
    assert links["CORE PTE. LTD."] == ("careers", "https://core.sg/jobs")
    assert [o["entry"] for o in got if "Echo" in o["company"]] == ["job"]
    assert not any("TIKTOK" in c for c in links)  # its own site is read in full
    assert not any("mycareersfuture" in url for _, url in links.values())


def test_limit_on_applications() -> None:
    assert openings_module.limit("Candidates can apply to a maximum of two positions and will be") == 2
    assert openings_module.limit("You will apply a maximum of two frameworks") is None


def test_openings(store) -> None:  # noqa: ANN001
    for i in range(4):
        add(store, "site", f"a{i}", "Acme", f"AI Engineer {i}", 90 - i)
    add(store, "lever", "b", "Bolt", "FDE", 65)
    add(store, "lever", "low", "Low", "FDE", 40)
    applied = add(store, "lever", "done", "Done", "FDE", 95)
    store.conn.execute("INSERT INTO stages (posting_id, stage) VALUES (%s, 'applied')", (applied,))
    for i, company in enumerate(["TikTok", "ByteDance"] * 2):  # one employer, and its best three
        add(store, "bytedance", f"t{i}", company, f"AI Engineer {i}", 64 - i)
    client = FakeClient({"intro": "builds robots"})
    got = openings_module.openings(store, 60, lambda: client, "English", per_company=3)
    assert [(o["company"], o["score"]) for o in got] == [
        ("Acme", 90), ("Acme", 89), ("Acme", 88), ("Bolt", 65),
        ("TikTok", 64), ("ByteDance", 63), ("TikTok", 62)]
    assert got[0]["intro"] == "builds robots" and got[0]["gaps"] == ["rag"]
    assert len(client.requests) == 4  # one a company, and kept
    openings_module.openings(store, 60, lambda: client, "English")
    assert len(client.requests) == 4
