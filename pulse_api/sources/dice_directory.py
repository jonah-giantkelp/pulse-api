"""DICE artist directory — deterministic name → slug lookup, no AI.

dice.fm publishes an A–Z artist index at ``/artists?letter=<a..z|other>``
(~140k artists, not behind Cloudflare) as plain ``<a href="/artist/<slug>">Name</a>``
anchors. Matching on the normalised display name gives the exact slug, or a
definite "not on DICE" when there's no entry — which the AI web search could
never say with confidence (its index barely covers dice.fm artist pages).

Letter pages are ~1 MB each and cached per process.
"""

import logging
import re
import unicodedata

from pulse_api.sources.base import SourceError
from pulse_api.sources.scraping import direct_fetch

logger = logging.getLogger(__name__)

DIRECTORY_URL = "https://dice.fm/artists"
_ANCHOR_RE = re.compile(r'<a href="/artist/([^"]+)">(.*?)</a>', re.S)
_cache: dict[str, dict[str, list[str]]] = {}  # letter → normalised name → [slugs]


def normalise(name: str) -> str:
    """Case/diacritic/punctuation-insensitive key: 'Röyksopp' → 'royksopp'."""
    s = unicodedata.normalize("NFKD", name)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower().replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", "", s)


def letter_for(name: str) -> str:
    key = normalise(name)
    return key[0] if key and key[0].isalpha() else "other"


async def load_letter(letter: str) -> dict[str, list[str]]:
    if letter in _cache:
        return _cache[letter]
    try:
        resp = await direct_fetch(f"{DIRECTORY_URL}?letter={letter}", source_name="DICE dir", timeout=30)
    except Exception as e:
        raise SourceError(f"DICE directory fetch failed for letter {letter!r}: {e}") from e
    if resp.status_code != 200:
        raise SourceError(f"DICE directory HTTP {resp.status_code} for letter {letter!r}")
    index: dict[str, list[str]] = {}
    for slug, raw_name in _ANCHOR_RE.findall(resp.text):
        key = normalise(_unescape(raw_name))
        if key:
            index.setdefault(key, []).append(slug)
    if not index:
        raise SourceError(f"DICE directory page for {letter!r} had no artist anchors (layout changed?)")
    logger.info("DICE dir: letter %r → %d artists", letter, len(index))
    _cache[letter] = index
    return index


def _unescape(s: str) -> str:
    import html
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


async def lookup(name: str) -> list[str]:
    """Slugs whose display name matches *name* exactly (normalised). [] = not on DICE."""
    index = await load_letter(letter_for(name))
    return list(index.get(normalise(name), []))


async def all_slugs(letter: str) -> set[str]:
    index = await load_letter(letter)
    return {s for slugs in index.values() for s in slugs}
