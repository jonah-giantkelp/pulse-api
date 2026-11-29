from datetime import datetime, timezone

from pulse_api.sync import relink
from pulse_api.sync.health import SourceHealth
from pulse_api.sync.relink import casing_clash, choose, name_match


def test_name_match_rules():
    assert name_match("Alfa Mist", "ALFA MIST") == "exact"
    assert name_match("Amadou & Mariam", "Amadou and Mariam") == "exact"
    assert name_match("Chic", "Nile Rodgers & Chic") == "weak"
    assert name_match("SHEE", "The Shee") == "weak"
    assert name_match("Justice", None) is None
    assert name_match("Four Tet", "Floating Points") is None


def test_choose_one_exact_match_sets():
    assert choose("Four Tet", [("1-four-tet", "Four Tet")], "9-old") == ("set", ["1-four-tet"])


def test_choose_never_returns_current_id():
    assert choose("Four Tet", [("9-old", "Four Tet")], "9-old") == ("clear", [])


def test_choose_several_same_name_asks():
    v, ids = choose("Justice", [("1-justice", "Justice"), ("2-justice", "Justice"), ("3-x", "Just-Ice")], None)
    assert v == "ask" and ids == ["1-justice", "2-justice", "3-x"]   # Just-Ice normalises the same


def test_choose_containment_only_asks_not_sets():
    # "SHEE" is a different act from "The Shee" — never set on containment alone.
    assert choose("SHEE", [("1-the-shee", "The Shee")], "0-shee") == ("ask", ["1-the-shee"])


def test_choose_no_match_clears():
    assert choose("SHEE", [("1-shea", "Shea Butter Club")], "0-shee") == ("clear", [])


def test_stale_requires_two_distinct_days(monkeypatch):
    rows = [
        {"artist_id": "a", "error_message": "Bandsintown HTTP 404 for x (stale id?)", "synced_at": "2026-11-28T02:00:00+00:00"},
        {"artist_id": "a", "error_message": "Bandsintown HTTP 404 for x (stale id?)", "synced_at": "2026-11-29T02:00:00+00:00"},
        {"artist_id": "b", "error_message": "Bandsintown HTTP 404 for y", "synced_at": "2026-11-29T02:00:00+00:00"},
        {"artist_id": "c", "error_message": "browser navigation failed: timeout", "synced_at": "2026-11-28T02:00:00+00:00"},
        {"artist_id": "c", "error_message": "browser navigation failed: timeout", "synced_at": "2026-11-29T02:00:00+00:00"},
    ]

    class _Q:
        def __init__(self): pass
        def select(self, *a): return self
        def eq(self, *a): return self
        def gte(self, *a): return self
        def limit(self, *a): return self
        def execute(self):
            class R: data = rows
            return R()

    class _SB:
        def table(self, name): return _Q()

    monkeypatch.setattr(relink, "supabase", _SB())
    assert relink.stale_artists("bandsintown", since=datetime(2026, 11, 25, tzinfo=timezone.utc)) == ["a"]


def test_unhealthy_source_is_skipped(monkeypatch):
    import asyncio
    h = SourceHealth()
    for _ in range(10):
        h.record_error("bandsintown", "HTTP 403")
    for _ in range(5):
        h.record_success("bandsintown", 1)
    called = []
    monkeypatch.setattr(relink, "stale_artists", lambda s: called.append(s) or [])
    assert asyncio.run(relink.relink_stale(h)) == {}
    assert called == []   # 33% success → never even looked


def test_casing_is_a_signal_only_when_letters_differ():
    assert name_match("Alfa Mist", "ALFA MIST") == "exact"          # platform shouting, same letters
    assert name_match("HAAi", "Haai") == "exact"                    # same letters
    assert name_match("SHEE", "Shees") == "weak"                    # near-equal letters + caps clash → ask
    assert casing_clash("SHEE", "The Shee")
    assert not casing_clash("Four Tet", "Four Tet Live")
