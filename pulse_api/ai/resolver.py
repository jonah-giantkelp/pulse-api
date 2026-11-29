import asyncio
import json
import logging

from giantkelp_ai import AIAgent

from pulse_api.ai import metrics

logger = logging.getLogger(__name__)

from pulse_api.sources.spotify import SpotifySource
from pulse_api.sources.ticketmaster import TicketmasterSource
from pulse_api.sources.bandsintown import BandsintownSource
from pulse_api.sources.instagram import InstagramSource
from pulse_api.sources.twitter import TwitterSource
from pulse_api.sources.skiddle import SkiddleSource
from pulse_api.sources.concerts import ConcertsTrackerSource
from pulse_api.sources.ra import RASource
from pulse_api.sources.dice import DiceSource
from pulse_api.sources.songkick import SongkickSource
from pulse_api.sources.base import SearchResult
from pulse_api.sources.musicbrainz import get_artist_details as mb_get_artist_details
from pulse_api.db import supabase

PLATFORMS = {
    "spotify": SpotifySource,
    "ticketmaster": TicketmasterSource,
    "bandsintown": BandsintownSource,
    "instagram": InstagramSource,
    "twitter": TwitterSource,
    "skiddle": SkiddleSource,
    "concerts_tracker": ConcertsTrackerSource,
    "ra": RASource,
    "dice": DiceSource,
    "songkick": SongkickSource,
}

RESOLUTION_PROMPT = """You are matching the musical artist "{artist_name}" across multiple platforms.
{disambiguator}

For each platform below, identify which result (if any) is the correct match for this artist.
Use cross-referencing signals: genre consistency, follower scale, bio content, linked socials,
profile images, and naming patterns.

{platform_results}

Return a JSON object with this exact structure:
{{
    "matches": {{
        "<platform>": {{
            "platform_id": "<id of best match or null>",
            "confidence": "high" | "medium" | "low",
            "reasoning": "<brief explanation>"
        }}
    }}
}}

Rules:
- platform_id MUST be copied verbatim from the IDs listed for that platform. Never construct, guess or
  recall an ID — an ID that is not in the list is wrong even if it looks plausible.
- If a result has an EXACT name match (case-insensitive), that is almost certainly correct — set confidence to "high"
- If there is one clear match, set confidence to "high"
- If there are multiple plausible matches, set confidence to "medium" and pick the most likely
- If no result is this artist, set platform_id to null and confidence to "low". Many artists are not
  on every platform; null is the correct answer then.
- For unusual or distinctive artist names (e.g. "Hunee", "Antal", "Objekt"), an exact name match is very strong evidence
"""


def _norm(name: str) -> str:
    import re
    import unicodedata
    s = unicodedata.normalize("NFKD", name or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower().replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", "", s)


def _candidate_rows(items: list[SearchResult]) -> list[dict]:
    return [
        {"platform_id": r.platform_id, "name": r.name, "url": r.url,
         "followers": r.followers, "bio": r.bio}
        for r in items
    ]


async def match_platforms(
    artist_name: str,
    disamb_text: str,
    search_results: dict[str, list[SearchResult]],
) -> dict[str, dict]:
    """Turn per-platform search results into resolution matches.

    Cost control: a platform with no candidates is `not_found` and one whose
    single candidate is an exact (normalised) name match is `resolved` —
    neither goes near the model. Only genuinely ambiguous platforms are sent
    to the AI, in one call, and an AI-returned id is accepted only if it is
    one of the candidates (a fabricated id can never be stored).
    """
    matches: dict[str, dict] = {}
    pending: dict[str, list[SearchResult]] = {}
    target = _norm(artist_name)

    for platform, items in search_results.items():
        usable = [r for r in items if r.platform_id and not (r.extra and r.extra.get("is_private"))]
        exact = [r for r in usable if _norm(r.name) == target]
        if not usable:
            matches[platform] = {"platform_id": None, "confidence": "low", "status": "not_found",
                                 "reasoning": "no search results", "candidates": []}
        elif len(exact) == 1 and len(usable) == 1:
            matches[platform] = {"platform_id": exact[0].platform_id, "confidence": "high",
                                 "status": "resolved", "reasoning": "single exact name match (no AI)",
                                 "candidates": _candidate_rows(usable)}
        else:
            pending[platform] = usable

    if pending:
        print(f"  🤖 AI matching {len(pending)} ambiguous platform(s): {', '.join(pending)}")
        prompt = RESOLUTION_PROMPT.format(
            artist_name=artist_name, disambiguator=disamb_text,
            platform_results=_format_results(pending),
        )
        agent = AIAgent(provider="openai", agent_name="artist_resolver")
        response = agent.fast_completion(user_prompt=prompt, json_output=True)
        metrics.record("resolution", "fast", input_chars=len(prompt),
                       output_chars=metrics.response_chars(response))
        ai_matches = (json.loads(response) if isinstance(response, str) else response).get("matches", {})

        for platform, items in pending.items():
            match = ai_matches.get(platform) or {}
            pid = match.get("platform_id")
            confidence = match.get("confidence", "low")
            reasoning = match.get("reasoning", "")
            valid_ids = {r.platform_id for r in items}
            if pid is not None and str(pid) not in valid_ids:
                logger.warning("Resolver: AI returned %r for %s which is not a candidate — dropped",
                               pid, platform)
                pid, confidence = None, "low"
                reasoning = f"AI id not among candidates ({reasoning[:60]})"
            if pid is None:
                status = "not_found"
            elif confidence in ("high", "medium"):
                status = "resolved"
            else:
                status = "ambiguous"
            matches[platform] = {"platform_id": None if pid is None else str(pid),
                                 "confidence": confidence, "status": status,
                                 "reasoning": reasoning, "candidates": _candidate_rows(items)}
    else:
        print("  ⚡ All platforms resolved without AI")

    print(f"\n📋 Resolution results:")
    for platform, m in matches.items():
        icon = {"resolved": "✅", "not_found": "⚫", "ambiguous": "🟡"}[m["status"]]
        print(f"  {icon} {platform}: {m['platform_id'] or 'not found'} ({m['confidence']}) — {m['reasoning'][:60]}")
    return matches


def _format_results(
    results: dict[str, list[SearchResult]],
) -> str:
    sections = []
    for platform, items in results.items():
        if not items:
            sections.append(f"\n## {platform}\nNo results found.")
            continue

        # Filter out empty/private results to reduce noise
        filtered = [
            r for r in items
            if r.platform_id
            and not (r.extra and r.extra.get("is_private"))
        ]
        if not filtered:
            sections.append(f"\n## {platform}\nNo usable results (all empty or private).")
            continue

        lines = [f"\n## {platform}"]
        for i, r in enumerate(filtered[:10]):
            parts = [f"  - ID: {r.platform_id}", f"    Name: {r.name}"]
            if r.followers is not None:
                parts.append(f"    Followers: {r.followers}")
            if r.genres:
                parts.append(f"    Genres: {', '.join(r.genres)}")
            if r.bio:
                parts.append(f"    Bio: {r.bio[:200]}")
            if r.url:
                parts.append(f"    URL: {r.url}")
            if r.extra:
                for k, v in r.extra.items():
                    if v:
                        parts.append(f"    {k}: {v}")
            lines.append(f"  Result {i + 1}:\n" + "\n".join(parts))
        sections.append("\n".join(lines))

    return "\n".join(sections)


async def search_all_platforms(artist_name: str) -> dict[str, list[SearchResult]]:
    results = {}

    async def _search(platform: str, source_cls):
        try:
            source = source_cls()
            found = await source.search_artist(artist_name)
            results[platform] = found
            if found:
                top = found[0]
                print(f"  ✅ {platform}: {len(found)} results — top: \"{top.name}\" (ID: {top.platform_id})")
            else:
                print(f"  ⚪ {platform}: 0 results")
        except Exception as e:
            logger.error("Platform %s search failed", platform, exc_info=True)
            err = str(e).split("\n")[0][:80]
            print(f"  ❌ {platform}: {err}")
            results[platform] = []

    print(f"\n🔍 Searching all platforms for \"{artist_name}\"...")
    await asyncio.gather(
        *[_search(p, cls) for p, cls in PLATFORMS.items()]
    )
    return results


async def resolve_artist(
    artist_name: str,
    disambiguator: str | None = None,
) -> dict:
    """Resolve an artist across all platforms using AI matching."""
    # Step 1: fan out searches
    search_results = await search_all_platforms(artist_name)

    # Step 2+3: match (AI only where ambiguous), statuses
    disamb_text = f"Additional context: {disambiguator}" if disambiguator else ""
    matches = await match_platforms(artist_name, disamb_text, search_results)
    needs_review = [p for p, m in matches.items() if m["status"] == "ambiguous"]

    # Step 4: create artist record with high-confidence matches
    artist_data = {"name": artist_name, "active": True}

    platform_to_column = {
        "spotify": "spotify_id",
        "ticketmaster": "ticketmaster_id",
        "bandsintown": "bandsintown_name",
        "instagram": "instagram_handle",
        "twitter": "twitter_handle",
        "skiddle": "skiddle_id",
        "concerts_tracker": "concerts_tracker_id",
        "ra": "ra_id",
        "dice": "dice_slug",
        "songkick": "songkick_id",
    }

    for platform, match in matches.items():
        col = platform_to_column.get(platform)
        if col and match["status"] == "resolved":
            value = match["platform_id"]
            if platform in ("instagram", "twitter"):
                for r in search_results.get(platform, []):
                    if r.platform_id == value and r.extra and r.extra.get("username"):
                        value = r.extra["username"]
                        break
            artist_data[col] = value

    # Enrich with Spotify metadata if resolved
    if matches.get("spotify", {}).get("status") == "resolved":
        spotify_id = matches["spotify"]["platform_id"]
        try:
            source = SpotifySource()
            details = await source.get_artist_details(spotify_id)
            artist_data["genres"] = details.get("genres", [])
            artist_data["image_url"] = details.get("image_url")
            if details.get("website_url"):
                artist_data["website_url"] = details["website_url"]
            print(f"\n🎵 Spotify enrichment: genres={details.get('genres', [])}, image={'yes' if details.get('image_url') else 'no'}")
        except Exception as e:
            print(f"\n⚠️  Spotify enrichment failed: {e}")

    # Fallback images: RA, then Instagram profile pic
    if not artist_data.get("image_url"):
        ra_results = search_results.get("ra", [])
        if ra_results and ra_results[0].image_url:
            artist_data["image_url"] = ra_results[0].image_url
            print(f"\n🖼️  Image from RA: {ra_results[0].image_url[:60]}...")

    if not artist_data.get("image_url"):
        ig_results = search_results.get("instagram", [])
        if ig_results and ig_results[0].image_url:
            artist_data["image_url"] = ig_results[0].image_url
            print(f"\n🖼️  Image from Instagram: {ig_results[0].image_url[:60]}...")

    # Insert artist
    result = supabase.table("artists").insert(artist_data).execute()
    artist_id = result.data[0]["id"]
    print(f"\n💾 Artist saved: {artist_id}")

    # Step 5: store resolution audit trail
    resolution_rows = [
        {
            "artist_id": artist_id,
            "platform": platform,
            "status": match["status"],
            "confidence": match["confidence"],
            "candidates": match["candidates"],
            "resolved_by": "ai",
            "resolved_at": "now()",
        }
        for platform, match in matches.items()
    ]
    supabase.table("artist_resolutions").insert(resolution_rows).execute()

    if needs_review:
        print(f"\n⚠️  Needs manual review: {', '.join(needs_review)}")
    else:
        print(f"\n🎉 All platforms resolved!")

    return {
        "artist_id": artist_id,
        "matches": matches,
        "needs_review": needs_review,
    }


# Mapping from MusicBrainz relation keys to artist table columns
_MB_TO_COLUMN = {
    "spotify_id": "spotify_id",
    "instagram_handle": "instagram_handle",
    "twitter_handle": "twitter_handle",
    "ra_slug": "ra_id",
}

# Platforms that MusicBrainz can NOT provide — always search these
_SEARCH_ONLY_PLATFORMS = {
    "ticketmaster",
    "bandsintown",
    "skiddle",
    "concerts_tracker",
    "dice",
    "songkick",
}

# MB key → platform name in PLATFORMS dict (for fallback search)
_MB_KEY_TO_PLATFORM = {
    "spotify_id": "spotify",
    "ra_slug": "ra",
    "instagram_handle": "instagram",
    "twitter_handle": "twitter",
}


async def resolve_artist_from_mbid(mbid: str) -> dict:
    """Resolve an artist using their MusicBrainz ID as anchor.

    1. Fetch MusicBrainz details + URL relations
    2. Seed platform IDs directly from relations (Spotify, socials, RA)
    3. Search remaining platforms (event sources) with better context
    4. AI-match only the remaining platforms
    """
    print(f"\n🎵 Resolving artist from MusicBrainz ID: {mbid}")
    mb = await mb_get_artist_details(mbid)
    artist_name = mb["name"]
    print(f"  Name: {artist_name}")
    print(f"  Disambiguation: {mb['disambiguation'] or '(none)'}")
    print(f"  Country: {mb['country'] or '?'}")
    print(f"  Genres: {', '.join(mb['genres']) or '(none)'}")

    # --- Seed platform IDs from MusicBrainz relations ---
    seeded = {}
    for mb_key, col in _MB_TO_COLUMN.items():
        if mb_key in mb["platform_ids"]:
            seeded[col] = mb["platform_ids"][mb_key]
            print(f"  🔗 {col}: {seeded[col]} (from MusicBrainz)")

    # --- Search remaining platforms ---
    # Always search ticketing platforms + any MB-seedable platforms that MB didn't provide
    unseeded_platforms = {
        platform for mb_key, platform in _MB_KEY_TO_PLATFORM.items()
        if mb_key not in mb["platform_ids"]
    }
    if unseeded_platforms:
        print(f"  🔍 MB missing: {', '.join(unseeded_platforms)} — will search")

    remaining_platforms = {
        p: cls for p, cls in PLATFORMS.items()
        if p in _SEARCH_ONLY_PLATFORMS or p in unseeded_platforms
    }

    search_results = {}

    async def _search(platform: str, source_cls):
        try:
            source = source_cls()
            found = await source.search_artist(artist_name)
            search_results[platform] = found
            if found:
                top = found[0]
                print(f"  ✅ {platform}: {len(found)} results — top: \"{top.name}\" (ID: {top.platform_id})")
            else:
                print(f"  ⚪ {platform}: 0 results")
        except Exception as e:
            logger.error("Platform %s search failed", platform, exc_info=True)
            err = str(e).split("\n")[0][:80]
            print(f"  ❌ {platform}: {err}")
            search_results[platform] = []

    print(f"\n🔍 Searching remaining platforms for \"{artist_name}\"...")
    await asyncio.gather(
        *[_search(p, cls) for p, cls in remaining_platforms.items()]
    )

    # --- Match remaining platforms (AI only where ambiguous) ---
    context_parts = []
    if mb["disambiguation"]:
        context_parts.append(f"Disambiguation: {mb['disambiguation']}")
    if mb["country"]:
        context_parts.append(f"Country: {mb['country']}")
    if mb["genres"]:
        context_parts.append(f"Genres: {', '.join(mb['genres'])}")
    disamb_text = (
        "Additional context from MusicBrainz: " + "; ".join(context_parts)
        if context_parts else ""
    )
    matches = await match_platforms(artist_name, disamb_text, search_results) if search_results else {}

    # --- Build artist record ---
    artist_data = {
        "name": artist_name,
        "musicbrainz_id": mbid,
        "active": True,
    }

    # Apply seeded platform IDs
    for col, value in seeded.items():
        artist_data[col] = value

    # Apply AI-resolved platform IDs
    platform_to_column = {
        "spotify": "spotify_id",
        "ticketmaster": "ticketmaster_id",
        "bandsintown": "bandsintown_name",
        "instagram": "instagram_handle",
        "twitter": "twitter_handle",
        "skiddle": "skiddle_id",
        "concerts_tracker": "concerts_tracker_id",
        "ra": "ra_id",
        "dice": "dice_slug",
        "songkick": "songkick_id",
    }

    needs_review = []
    print(f"\n📋 Resolution results:")
    for platform, match in matches.items():
        col = platform_to_column.get(platform)
        if col and match["status"] == "resolved":
            value = match["platform_id"]
            # For social platforms, prefer username over numeric ID
            if platform in ("instagram", "twitter"):
                for r in search_results.get(platform, []):
                    if r.platform_id == value and r.extra and r.extra.get("username"):
                        value = r.extra["username"]
                        break
            artist_data[col] = value
            print(f"  ✅ {platform}: {match['platform_id']}")
        elif match["status"] == "ambiguous":
            needs_review.append(platform)
            print(f"  🟡 {platform}: ambiguous — {match.get('reasoning', '')[:60]}")
        else:
            print(f"  ⚫ {platform}: not found")

    # Enrich: genres from MusicBrainz, image + metadata from Spotify
    if mb["genres"]:
        artist_data["genres"] = mb["genres"]

    # Try Spotify for image, genres, and website
    spotify_id = seeded.get("spotify_id") or artist_data.get("spotify_id")
    if spotify_id:
        try:
            source = SpotifySource()
            details = await source.get_artist_details(spotify_id)
            artist_data["image_url"] = details.get("image_url")
            if details.get("website_url"):
                artist_data["website_url"] = details["website_url"]
            if details.get("genres"):
                existing = set(artist_data.get("genres", []))
                artist_data["genres"] = list(
                    existing | set(details["genres"])
                )
            print(f"\n🎵 Spotify enrichment: image={'yes' if details.get('image_url') else 'no'}")
        except Exception as e:
            print(f"\n⚠️  Spotify enrichment failed: {e}")

    # Fallback images: RA search result, then Instagram profile pic
    if not artist_data.get("image_url"):
        # Check RA search results for an image
        ra_results = search_results.get("ra", [])
        if ra_results and ra_results[0].image_url:
            artist_data["image_url"] = ra_results[0].image_url
            print(f"\n🖼️  Image from RA: {ra_results[0].image_url[:60]}...")

    if not artist_data.get("image_url"):
        # Check Instagram profile pic
        ig_handle = seeded.get("instagram_handle") or artist_data.get("instagram_handle")
        if ig_handle:
            try:
                ig_source = InstagramSource()
                ig_results = await ig_source.search_artist(ig_handle)
                for r in ig_results:
                    if r.image_url and ig_handle.lower() in (r.platform_id or "").lower():
                        artist_data["image_url"] = r.image_url
                        print(f"\n🖼️  Image from Instagram: {r.image_url[:60]}...")
                        break
            except Exception as e:
                print(f"\n⚠️  Instagram image fetch failed: {e}")

    # Insert artist
    result = supabase.table("artists").insert(artist_data).execute()
    artist_id = result.data[0]["id"]
    print(f"\n💾 Artist saved: {artist_id}")

    # Store resolution audit trail
    resolution_rows = []

    # Seeded platforms
    for mb_key, col in _MB_TO_COLUMN.items():
        if mb_key in mb["platform_ids"]:
            platform_name = col.replace("_id", "").replace("_handle", "").replace("_slug", "")
            resolution_rows.append({
                "artist_id": artist_id,
                "platform": platform_name,
                "status": "resolved",
                "confidence": "high",
                "candidates": [],
                "resolved_by": "musicbrainz",
                "resolved_at": "now()",
            })

    # AI-matched platforms
    for platform, match in matches.items():
        resolution_rows.append({
            "artist_id": artist_id,
            "platform": platform,
            "status": match["status"],
            "confidence": match["confidence"],
            "candidates": match.get("candidates", []),
            "resolved_by": "ai",
            "resolved_at": "now()",
        })

    if resolution_rows:
        supabase.table("artist_resolutions").insert(resolution_rows).execute()

    if needs_review:
        print(f"\n⚠️  Needs manual review: {', '.join(needs_review)}")
    else:
        print(f"\n🎉 All platforms resolved!")

    return {
        "artist_id": artist_id,
        "matches": {**{col: {"status": "resolved", "source": "musicbrainz"} for col in seeded}, **matches},
        "needs_review": needs_review,
    }


async def update_resolution(
    artist_id: str,
    platform: str,
    platform_id: str,
) -> None:
    """Manually resolve an ambiguous platform match."""
    platform_to_column = {
        "spotify": "spotify_id",
        "ticketmaster": "ticketmaster_id",
        "bandsintown": "bandsintown_name",
        "instagram": "instagram_handle",
        "twitter": "twitter_handle",
        "skiddle": "skiddle_id",
        "concerts_tracker": "concerts_tracker_id",
        "ra": "ra_id",
        "dice": "dice_slug",
        "songkick": "songkick_id",
    }

    col = platform_to_column.get(platform)
    if not col:
        raise ValueError(f"Unknown platform: {platform}")

    supabase.table("artists").update({col: platform_id}).eq("id", artist_id).execute()
    supabase.table("artist_resolutions").update(
        {
            "status": "resolved",
            "confidence": "high",
            "resolved_by": "user",
        }
    ).eq("artist_id", artist_id).eq("platform", platform).execute()
    print(f"  ✅ {platform} resolved to {platform_id}")
