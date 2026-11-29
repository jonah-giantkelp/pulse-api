from pulse_api.sync import dedup
from pulse_api.sync.fingerprint import make_fingerprint, make_fingerprint_loose


def _ev(sid, date, title="Four Tet", venue="ICA London", city="London"):
    return {"source": "dice", "source_id": sid, "title": title, "date": date, "venue": venue,
            "city": city, "artist_id": "a1", "ticket_url": "https://dice.fm/event/" + sid,
            "fingerprint": make_fingerprint("a1", venue, date, city),
            "fingerprint_loose": make_fingerprint_loose(date, city)}


def test_residency_nights_are_not_merged(monkeypatch):
    calls = []
    monkeypatch.setattr(dedup, "ai_merge_decision", lambda evs, clusters: calls.append(clusters) or [])
    nights = [_ev(f"n{i}", f"2027-01-{19 + i}T19:00:00+00:00") for i in range(5)]
    unique, extra = dedup.batch_dedup(nights)
    assert len(unique) == 5
    assert calls == []  # nothing ambiguous → no AI spend


def test_same_day_similar_titles_still_go_to_ai(monkeypatch):
    seen = []
    monkeypatch.setattr(dedup, "ai_merge_decision", lambda evs, clusters: seen.append(clusters) or [])
    a = _ev("x1", "2027-01-19T19:00:00+00:00", title="Four Tet live at the ICA", venue="ICA")
    b = _ev("x2", "2027-01-19T20:00:00+00:00", title="Four Tet live show", venue="Institute of Contemporary Arts", city=None)
    dedup.batch_dedup([a, b])
    assert seen and seen[0] == [[0, 1]]
