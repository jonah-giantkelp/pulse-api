from pulse_api.sync.errors import explain_by_rule, normalise, shape_hash


def test_same_shape_for_different_ids():
    a = "Bandsintown HTTP 404 for https://www.bandsintown.com/a/12345-pulp (stale id?)"
    b = "Bandsintown HTTP 404 for https://www.bandsintown.com/a/9-x (stale id?)"
    assert shape_hash(a) == shape_hash(b)
    assert explain_by_rule(normalise(a))[0] == "stale_id"


def test_status_codes_survive_and_are_classified():
    n = normalise("Client error '429 Too Many Requests' for url 'https://x/y?artist_id=15519839'")
    assert "429" in n and "15519839" not in n
    assert explain_by_rule(n)[0] == "rate_limited"
    assert explain_by_rule(normalise("DICE: fetch returned 403 for https://dice.fm/artist/x"))[0] == "blocked"


def test_quoted_slug_is_collapsed_but_phrase_kept():
    assert normalise("RA could not resolve slug 'mgmt'") == normalise("RA could not resolve slug 'radiohead'")
    assert explain_by_rule(normalise("RA could not resolve slug 'mgmt'"))[0] == "stale_id"


def test_empty_message_has_a_sentence():
    assert explain_by_rule(normalise("")) is not None
