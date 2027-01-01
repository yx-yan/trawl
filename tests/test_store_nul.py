"""Careers pages sometimes contain NUL characters, which Postgres refuses."""

from trawl.models import Posting
from trawl.store import storable


def test_storable_strips_nul_everywhere_and_keeps_the_rest():
    dirty = {"a\x00": ["b\x00", 3, None], "c": {"d": "e\x00f"}}
    assert storable(dirty) == {"a": ["b", 3, None], "c": {"d": "ef"}}


def test_a_posting_with_nul_characters_is_saved(store):
    store.upsert([Posting("site", "1", "Acme", "AI\x00 Engineer", "https://a.test/1", "Singapore", None,
                          "Build\x00 things", {"level": "entry\x00"})])
    [p] = store.pending()
    assert (p.title, p.description, p.facts["level"]) == ("AI Engineer", "Build things", "entry")
    store.save_details(p.id, "More\x00 text", {"salary": ["1\x00"]})
    [p] = store.pending()
    assert (p.description, p.facts["salary"]) == ("More text", ["1"])
