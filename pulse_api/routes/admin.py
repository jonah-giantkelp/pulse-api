"""Admin / cron endpoints — sync trigger, digest trigger, health check.

`/sync` and `/digest` are gated behind `X-API-Key`; `/health` is open.
"""

from flask import Blueprint, jsonify, request

from pulse_api.routes._helpers import run_async
from pulse_api.mailer import send_daily_digests
from pulse_api.sync import run_daily_sync

admin_bp = Blueprint("admin", __name__)


@admin_bp.post("/sync")
def trigger_sync():
    """Trigger a full sync. Intended for cron / internal use."""
    api_key = request.headers.get("X-API-Key", "")
    from pulse_api.config import settings

    if not api_key or api_key != settings.sync_api_key:
        return jsonify({"error": "Unauthorized"}), 401

    run_async(run_daily_sync())
    return jsonify({"status": "sync complete"})


@admin_bp.post("/digest")
def trigger_digest():
    """Trigger the daily email digest. Intended for cron / internal use.

    Call this after /sync completes so new events are available.
    Authenticated via X-API-Key (same as /sync).
    """
    api_key = request.headers.get("X-API-Key", "")
    from pulse_api.config import settings

    if not api_key or api_key != settings.sync_api_key:
        return jsonify({"error": "Unauthorized"}), 401

    result = run_async(send_daily_digests())
    return jsonify({"status": "digest complete", **result})


@admin_bp.post("/push-test")
def push_test():
    """Send a test push to one user's devices and return APNs diagnostics.

    Body: {"email": "<user email>"}. Authenticated via X-API-Key.
    """
    api_key = request.headers.get("X-API-Key", "")
    from pulse_api.config import settings

    if not api_key or api_key != settings.sync_api_key:
        return jsonify({"error": "Unauthorized"}), 401

    from pulse_api import push
    from pulse_api.db import supabase

    payload = request.get_json(silent=True) or {}
    email = payload.get("email")
    if not email:
        return jsonify({"error": "email required"}), 400
    rows = (
        supabase.table("user_email_preferences")
        .select("user_id")
        .eq("email", email)
        .limit(1)
        .execute()
        .data
    )
    if not rows:
        return jsonify({"error": f"no user with email {email}"}), 404

    results: list = []
    sent = run_async(
        push.send_push_to_user(
            rows[0]["user_id"], "PULSE", "Test push — hello from /push-test", results,
            artist_images=payload.get("artist_images"),
        )
    )
    return jsonify({
        "configured": push.configured(),
        "sandbox": push.APNS_USE_SANDBOX,
        "bundle_id": push.APNS_BUNDLE_ID,
        "sent": sent,
        "results": results,
    })


@admin_bp.get("/health")
def health():
    return jsonify({"status": "ok"})


# ─────────────────────────────────────────────
# Admin UI: source health + manual id editing (JWT + is_admin)
# ─────────────────────────────────────────────

from collections import Counter  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402

from pulse_api.auth import require_admin  # noqa: E402
from pulse_api.db import supabase  # noqa: E402
from pulse_api.sync.health import ERROR_RATE_THRESHOLD, MIN_ATTEMPTS, SourceHealth  # noqa: E402

# Platform id columns on `artists`, in display order. (source, column)
ID_FIELDS: list[tuple[str, str]] = [
    ("ra", "ra_id"),
    ("dice", "dice_slug"),
    ("bandsintown", "bandsintown_name"),
    ("ticketmaster", "ticketmaster_id"),
    ("songkick", "songkick_id"),
    ("instagram", "instagram_handle"),
    ("twitter", "twitter_handle"),
    ("skiddle", "skiddle_id"),
    ("website", "website_url"),
    ("musicbrainz", "musicbrainz_id"),
    ("spotify", "spotify_id"),
]
EDITABLE = {col for _, col in ID_FIELDS} | {"concerts_tracker_id"}
SOURCE_ORDER = [src for src, _ in ID_FIELDS]
RETIRED = {"concerts_tracker"}                       # switched off; hidden from health
CADENCE = {"instagram": "weekly", "twitter": "weekly"}  # social runs Thursdays only
ARTIST_SELECT = "id,name," + ",".join(EDITABLE)


def _source_classes():
    from pulse_api.sources.bandsintown import BandsintownSource
    from pulse_api.sources.dice import DiceSource
    from pulse_api.sources.ra import RASource
    from pulse_api.sources.skiddle import SkiddleSource
    from pulse_api.sources.songkick import SongkickSource
    from pulse_api.sources.ticketmaster import TicketmasterSource
    return {
        "ticketmaster": TicketmasterSource, "bandsintown": BandsintownSource,
        "dice": DiceSource, "ra": RASource, "skiddle": SkiddleSource,
        "songkick": SongkickSource,
    }


def _artist_payload(row: dict) -> dict:
    return {"id": row["id"], "name": row["name"], "ids": {col: row.get(col) for _, col in ID_FIELDS}}


SOCIAL = {"instagram", "twitter", "website"}  # count posts, not events — zero events is normal


def _verdict(source: str, attempts: int, errors: int, events: int) -> str:
    if attempts < MIN_ATTEMPTS:
        return "ok"
    rate = errors / attempts
    if rate >= ERROR_RATE_THRESHOLD or (events == 0 and source not in SOCIAL):
        return "down"
    if rate >= 0.2:
        return "warn"
    return "ok"


@admin_bp.get("/admin/health")
@require_admin
def system_health():
    days = max(1, min(int(request.args.get("days", 14)), 60))
    since_day = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    rows = (supabase.table("system_source_health").select("*")
            .gte("day", since_day).order("day").execute().data)

    # Latest run per source ≈ rows in the most recent 6-hour window containing that source.
    # Ten days back so weekly (Thursday-only) social sources still have a last run.
    since_ts = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    recent = (supabase.table("sync_log").select("source,status,events_found,synced_at,error_shape")
              .gte("synced_at", since_ts).order("synced_at", desc=True).limit(20000).execute().data)
    shapes = {r["error_shape"] for r in recent if r.get("error_shape")}
    explanations = {}
    shape_list = list(shapes)
    for i in range(0, len(shape_list), 200):
        for e in supabase.table("error_explanations").select("shape_hash,sentence,severity").in_(
                "shape_hash", shape_list[i:i + 200]).execute().data:
            explanations[e["shape_hash"]] = e

    out = []
    present = ({r["source"] for r in rows} | {r["source"] for r in recent}) - RETIRED
    ordered = [x for x in SOURCE_ORDER if x in present] + sorted(present - set(SOURCE_ORDER))
    for source in ordered:
        src_recent = [r for r in recent if r["source"] == source]
        last_run = None
        top_errors = []
        if src_recent:
            newest = datetime.fromisoformat(src_recent[0]["synced_at"])
            run = [r for r in src_recent if newest - datetime.fromisoformat(r["synced_at"]) < timedelta(hours=6)]
            errs = [r for r in run if r["status"] == "error"]
            last_run = {"at": newest.isoformat(), "attempts": len(run), "errors": len(errs),
                        "events": sum(r.get("events_found") or 0 for r in run)}
            counts = Counter(r.get("error_shape") for r in errs if r.get("error_shape"))
            for shape, n in counts.most_common(5):
                e = explanations.get(shape)
                top_errors.append({"sentence": e["sentence"] if e else "Unexplained error.",
                                   "severity": e["severity"] if e else "unknown", "count": n})
        verdict = _verdict(source, last_run["attempts"], last_run["errors"], last_run["events"]) if last_run else "ok"
        headline = top_errors[0]["sentence"] if verdict != "ok" and top_errors else (
            "Every call succeeded but found no events at all, which usually means the source is silently blocking us."
            if verdict == "down" else None)
        out.append({
            "source": source, "verdict": verdict, "headline": headline, "last_run": last_run,
            "cadence": CADENCE.get(source, "daily"),
            "days": [{"day": r["day"], "attempts": r["attempts"], "errors": r["errors"], "events": r["events"]}
                     for r in rows if r["source"] == source],
            "top_errors": top_errors,
        })
    return jsonify({"sources": out})


def _load_artist(artist_id: str) -> dict | None:
    rows = supabase.table("artists").select(ARTIST_SELECT).eq("id", artist_id).execute().data
    return rows[0] if rows else None


@admin_bp.get("/admin/artists/<artist_id>/health")
@require_admin
def artist_health(artist_id):
    artist = _load_artist(artist_id)
    if not artist:
        return jsonify({"error": "Artist not found"}), 404
    health = {r["source"]: r for r in supabase.table("artist_source_health").select("*")
              .eq("artist_id", artist_id).execute().data}
    sources = []
    for source, col in ID_FIELDS:
        if source in ("musicbrainz", "spotify"):
            continue
        h = health.get(source, {})
        sources.append({
            "source": source, "id_field": col, "id_value": artist.get(col),
            "last_status": h.get("last_status"), "last_at": h.get("last_at"),
            "last_events": h.get("last_events"),
            "last_error_sentence": h.get("last_error_sentence") if h.get("last_status") == "error" else None,
            "last_error_raw": h.get("last_error_raw") if h.get("last_status") == "error" else None,
            "severity": h.get("severity") if h.get("last_status") == "error" else None,
            "attempts_7d": h.get("attempts_7d", 0), "errors_7d": h.get("errors_7d", 0),
        })
    return jsonify({"artist": _artist_payload(artist), "sources": sources})


@admin_bp.patch("/admin/artists/<artist_id>")
@require_admin
def patch_artist(artist_id):
    body = request.get_json(silent=True) or {}
    unknown = set(body) - EDITABLE
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(sorted(unknown))}"}), 400
    update = {}
    for k, v in body.items():
        if v is not None and not isinstance(v, str):
            return jsonify({"error": f"{k} must be a string or null"}), 400
        update[k] = (v or "").strip() or None
    if not update:
        return jsonify({"error": "Nothing to update"}), 400
    update["updated_at"] = datetime.now(timezone.utc).isoformat()
    rows = supabase.table("artists").update(update).eq("id", artist_id).execute().data
    if not rows:
        return jsonify({"error": "Artist not found"}), 404
    artist = _load_artist(artist_id)
    return jsonify({"artist": _artist_payload(artist)})


@admin_bp.post("/admin/artists/<artist_id>/verify")
@require_admin
def verify_artist_id(artist_id):
    body = request.get_json(silent=True) or {}
    source, value = body.get("source"), (body.get("value") or "").strip()
    classes = _source_classes()
    if source not in classes:
        return jsonify({"error": f"source must be one of {sorted(classes)}"}), 400
    if not value:
        return jsonify({"ok": False, "name_shown": None, "events": None, "message": "No id given."})

    async def _check():
        from pulse_api.sources.browser import close_session
        try:
            name_shown = None
            if source == "bandsintown":
                from pulse_api.sources.bandsintown import fetch_page_name
                name_shown = await fetch_page_name(value)
            events = await classes[source]().get_events(value)
            msg = f"Found the page. {len(events)} upcoming event(s)."
            if name_shown:
                msg = f"Page is titled '{name_shown}'. {len(events)} upcoming event(s)."
            return {"ok": True, "name_shown": name_shown, "events": len(events), "message": msg}
        except Exception as e:
            from pulse_api.sync.errors import explain_by_rule, normalise
            ruled = explain_by_rule(normalise(str(e)))
            return {"ok": False, "name_shown": None, "events": None,
                    "message": ruled[1] if ruled else f"Check failed: {str(e).split(chr(10))[0][:140]}"}
        finally:
            await close_session()

    return jsonify(run_async(_check()))


@admin_bp.post("/admin/artists/<artist_id>/sync")
@require_admin
def sync_artist_now(artist_id):
    artist = _load_artist(artist_id)
    if not artist:
        return jsonify({"error": "Artist not found"}), 404

    async def _run():
        from pulse_api.sources.browser import close_session
        from pulse_api.sync.errors import explain_by_rule, explain_shapes, normalise
        from pulse_api.sync.orchestrator import sync_events_for_artist, upsert_events
        health = SourceHealth()
        try:
            rows = await sync_events_for_artist(artist, health)
        finally:
            await close_session()
        upsert_events(rows)
        try:
            explain_shapes(health.error_messages())
        except Exception:
            pass
        out = []
        for name, s in sorted(health.sources.items()):
            sentence = None
            if s.last_error:
                ruled = explain_by_rule(normalise(s.last_error))
                sentence = ruled[1] if ruled else s.last_error
            out.append({"source": name, "status": "error" if s.errors else "success",
                        "events": s.events, "sentence": sentence})
        return {"events_found": sum(s.events for s in health.sources.values()),
                "new_events": len(rows), "sources": out}

    return jsonify(run_async(_run()))
