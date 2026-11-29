"""Fingerprint primitives for event deduplication.

Two fingerprint kinds:
  * strict   — venue + date         (safe for cross-artist linking)
  * loose    — city + date          (same-artist only)

Plus the normalisers feeding them. No internal pulse_api deps.
"""

import hashlib
import re
import unicodedata
from datetime import timedelta

from dateutil import parser as dateparser


# A UTC timestamp before this hour (and not exactly midnight) is almost always
# an evening show in the Americas the night before: 8pm Toronto = 01:00Z.
EARLY_UTC_HOUR = 8


def date_bucket(date: str | None) -> str | None:
    """Local calendar day, YYYY-MM-DD, of an event.

    Source strings with an offset ("2027-02-06T20:00:00-05:00") already carry
    the local date. Rows read back from the database are UTC, so the same
    show comes back as 2027-02-07T01:00:00+00:00; without correction it would
    be bucketed a day late and never match its own fingerprint. A UTC time
    before EARLY_UTC_HOUR is therefore treated as the previous local day.
    Exactly midnight UTC means "date only, time unknown" and is left alone.
    """
    if not date:
        return None
    try:
        dt = dateparser.parse(date)
    except (ValueError, OverflowError):
        return date[:10]
    if not dt:
        return date[:10]
    if (dt.utcoffset() is not None and dt.utcoffset().total_seconds() == 0
            and dt.hour < EARLY_UTC_HOUR and (dt.hour, dt.minute, dt.second) != (0, 0, 0)):
        dt = dt - timedelta(days=1)
    return dt.strftime("%Y-%m-%d")


def fold(text: str) -> str:
    """Lower-case and strip diacritics: "München" → "munchen", "Göteborg" → "goteborg".

    Sources disagree on spelling far more than on substance; fingerprints
    must not see the difference.
    """
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()


def normalise_city(city: str | None) -> str:
    """Normalise a city string for fingerprinting.

    Handles full addresses (DICE returns "Straker's Rd, London SE15 3UA, UK")
    by extracting known city names, then falling back to the raw string.
    """
    if not city:
        return "unknown"
    city_lower = fold(city).strip()

    # Try to extract a known city name from a full address
    _KNOWN_CITIES = [
        "london", "berlin", "amsterdam", "paris", "new york", "barcelona",
        "ibiza", "rome", "marseille", "lisbon", "tokyo", "manchester",
        "bristol", "brighton", "leeds", "glasgow", "dublin", "copenhagen",
        "munich", "hamburg", "prague", "brussels", "zagreb", "tisno",
        "wimborne",
    ]
    for known in _KNOWN_CITIES:
        if known in city_lower:
            return known

    # Fall back to first comma-separated part, lowered
    return city_lower.split(",")[0].strip()


def normalise_venue(venue: str | None) -> str:
    """Normalise a venue name for fingerprinting.

    Strips punctuation, whitespace, and common suffixes so cross-source
    variations like "DC-10" / "DC10" / "dc 10" all collapse to the same
    value.
    """
    if not venue:
        return "unknown"
    v = fold(venue).strip()
    # Strip common punctuation that differs across sources
    v = re.sub(r"[^a-z0-9 ]", "", v)
    # Collapse whitespace
    v = re.sub(r"\s+", " ", v).strip()
    return v or "unknown"


def make_fingerprint(
    artist_id: str,
    venue: str | None,
    date: str | None,
    city: str | None = None,
) -> str | None:
    """Strict fingerprint: venue + date.

    The city is deliberately NOT part of the key. Sources spell it every
    way imaginable (München/Munich, Praha 9/Prague, Assago/Milan) while the
    venue name is stable, and the same venue on the same date is the same
    show whatever the city string says. `city` is accepted for call
    compatibility and ignored.

    Returns None when venue is missing/unknown — two events without
    venues should NOT be assumed identical just because they share a
    date.  Use make_fingerprint_loose for same-artist dedup where that
    assumption is safe.
    """
    bucket = date_bucket(date)
    if not bucket:
        return None

    venue_norm = normalise_venue(venue)
    if venue_norm == "unknown":
        return None

    raw = f"{venue_norm}|{bucket}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def make_fingerprint_loose(date: str | None, city: str | None = None) -> str | None:
    """Loose fingerprint: city + date only.

    Safe for same-artist dedup (an artist almost never has two
    different gigs in the same city on the same day).  Must NOT be
    used for cross-artist matching — that's how Armand gets linked
    to Cross The Tracks.
    """
    bucket = date_bucket(date)
    if not bucket:
        return None

    city_norm = normalise_city(city)
    raw = f"{city_norm}|{bucket}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]
