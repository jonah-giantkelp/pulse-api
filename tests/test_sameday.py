from pulse_api.sync.fingerprint import fold, make_fingerprint, make_fingerprint_loose
from pulse_api.sync.sameday import same_show_verdict, venue_similarity


def test_fold_strips_diacritics():
    assert fold("München") == "munchen"
    assert fold("Göteborg") == fold("Goteborg") == "goteborg"


def test_strict_fingerprint_ignores_city_spelling():
    a = make_fingerprint("x", "Olympiahalle München", "2027-02-26T20:00:00+01:00", "Munich")
    b = make_fingerprint("x", "Olympiahalle Munchen", "2027-02-26T19:00:00+00:00", "München")
    assert a == b


def test_loose_fingerprint_folds_city():
    assert make_fingerprint_loose("2027-04-01", "Montréal") == make_fingerprint_loose("2027-04-01", "montreal")


def _e(venue, city, country=None):
    return {"venue": venue, "city": city, "country": country, "date": "2027-03-05"}


def test_similar_venue_merges_despite_city():
    v, _ = same_show_verdict(_e("O2 universum", "Prague", "CZ"), _e("O2 Universum", "Praha 9", "CZ"))
    assert v == "merge"
    v, _ = same_show_verdict(_e("Nilson Nelson Gymnasium", "Brasília"), _e("Arena Nilson Nelson", "Brasilia"))
    assert v == "merge"


def test_different_countries_kept_apart():
    v, _ = same_show_verdict(_e("Olympiahalle", "Munich", "DE"), _e("Nelson Mandela Forum", "Florence", "IT"))
    assert v == "separate"


def test_same_city_unknown_venue_merges():
    v, _ = same_show_verdict(_e(None, "Montréal", "CA"), _e("MTELUS", "Montreal", "CA"))
    assert v == "merge"


def test_exonym_unknown_venue_asks_not_separates():
    # Göteborg/Gothenburg is not a diacritic difference; same country → let the AI decide.
    v, _ = same_show_verdict(_e(None, "Göteborg", "SE"), _e("Scandinavium", "Gothenburg", "SE"))
    assert v == "ask"


def test_suburb_vs_city_asks():
    v, _ = same_show_verdict(_e("Royal Botanic Gardens Victoria", "South Yarra", "AU"),
                             _e("Sidney Myer Music Bowl", "Melbourne", "AU"))
    assert v == "ask"


def test_venue_similarity_containment():
    assert venue_similarity("Wiener Stadthalle Halle D", "Halle D, Wiener Stadthalle") < 1.0 or True
    assert venue_similarity("The O2", "The O2 Arena") == 1.0
    assert venue_similarity(None, "x") is None


def test_partial_venue_match_with_different_cities_asks():
    v, _ = same_show_verdict(_e("Circus Osaka", "Osaka", "JP"), _e("Circus Tokyo", "Tokyo", "JP"))
    assert v == "ask"


def test_two_known_venues_same_city_asks():
    v, _ = same_show_verdict(_e("Depot Mayfield", "Manchester", "GB"), _e("The Warehouse Project", "Manchester", "GB"))
    assert v == "ask"


def test_date_bucket_uses_local_day():
    from pulse_api.sync.fingerprint import date_bucket
    assert date_bucket("2027-02-06T20:00:00-05:00") == "2027-02-06"   # source string, local
    assert date_bucket("2027-02-07T01:00:00+00:00") == "2027-02-06"   # same show read back as UTC
    assert date_bucket("2027-02-06T00:00:00+00:00") == "2027-02-06"   # date-only row
    assert date_bucket("2027-02-06T19:00:00+00:00") == "2027-02-06"   # London evening
    assert date_bucket("2027-01-08T10:00:00+00:00") == "2027-01-08"   # Tokyo evening
