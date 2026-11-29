import asyncio

from pulse_api.ai import resolver
from pulse_api.sources.base import SearchResult


def _r(platform, pid, name):
    return SearchResult(platform=platform, platform_id=pid, name=name)


def test_exact_single_match_and_empty_platform_skip_ai(monkeypatch):
    called = []
    monkeypatch.setattr(resolver, "AIAgent", lambda **kw: called.append(kw) or None)
    results = {"dice": [_r("dice", "the-cure-8gy7", "The Cure")], "bandsintown": []}
    m = asyncio.run(resolver.match_platforms("The Cure", "", results))
    assert called == []
    assert m["dice"]["status"] == "resolved" and m["dice"]["platform_id"] == "the-cure-8gy7"
    assert m["bandsintown"]["status"] == "not_found"


def test_ai_id_not_in_candidates_is_dropped(monkeypatch):
    class FakeAgent:
        def __init__(self, **kw): pass
        def fast_completion(self, user_prompt, json_output):
            return '{"matches": {"skiddle": {"platform_id": "999", "confidence": "high", "reasoning": "x"},' \
                   '"ra": {"platform_id": "11209", "confidence": "high", "reasoning": "ok"}}}'
    monkeypatch.setattr(resolver, "AIAgent", FakeAgent)
    monkeypatch.setattr(resolver.metrics, "record", lambda *a, **k: None)
    results = {
        "skiddle": [_r("skiddle", "1", "Cure Tribute"), _r("skiddle", "2", "The Cures")],
        "ra": [_r("ra", "11209", "Jon Hopkins"), _r("ra", "5", "Jon Hopkins Tribute")],
    }
    m = asyncio.run(resolver.match_platforms("The Cure", "", results))
    assert m["skiddle"]["status"] == "not_found" and m["skiddle"]["platform_id"] is None
    assert m["ra"]["status"] == "resolved" and m["ra"]["platform_id"] == "11209"
