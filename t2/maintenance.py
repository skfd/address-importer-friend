"""Monthly maintenance: import addresses the City feed has gained, and surface
ones it has lost as editor deep-links for a human to delete.

The City of Toronto address feed updates ~daily, but the genuinely new/retired
civic points are a handful per day citywide (the rest of the daily row churn is
internal centreline metadata that never reaches OSM). So instead of re-running
the whole tile pipeline, this tool tracks a **watermark snapshot** and, each
month, processes only what changed since:

  * **Additions** — points whose first appearance is after the watermark. These
    ride the existing conflate → checks → review → upload pipeline, conflated
    against *live* Overpass (the working set is tiny, so no local extract is
    needed). Conflation auto-dedups anything already in OSM.

  * **Retirements** — points that dropped out of the feed. These are NOT
    auto-deleted (feed silence is weak evidence — see README "Out of scope").
    Each is matched to the live OSM element carrying that address, its edit
    history is pulled for provenance, and the operator gets JOSM/iD/OSM links
    to delete it by hand if warranted.

The watermark only advances when the operator confirms it (after uploading the
month's additions), so a skipped or aborted month loses nothing.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor

from . import (
    candidates,
    conflate as _conflate,
    config as _config,
    db as _db,
    osm_fetch,
    osm_history,
    pipeline,
    source_db,
)

def _iso() -> str:
    return datetime.now(timezone.utc).isoformat()


WATERMARK_KEY = "maintenance.watermark_snapshot"
WATERMARK_DATE_KEY = "maintenance.watermark_date"
# Until a city closes its first month there is no stored watermark, and the
# initial one is derived from the import itself: the OLDEST source snapshot any
# uploaded import run was built from. Not where uploads happened to finish —
# Toronto first defaulted to its upload-completion snapshot (2026-05-28), which
# left additions that first appeared between the import's source pull and that
# date unprocessed by both the import and maintenance: 31 of them, swept up by a
# one-off `maint-catchup-snap45-56` run (2026-06-06). Conflation auto-skips
# anything already in OSM, so starting early costs nothing and starting late
# loses addresses. A hard-coded Toronto default used to stand in here, and gave
# every other city a snapshot id that meant nothing in its own source DB.
# Snapshot IDs are per-database: a derived watermark is only right while the
# source DB the import runs were built from is the one still in use, which is
# why the page shows where the watermark came from.

_OSM_WEB = "https://www.openstreetmap.org"
_JOSM_RC = "http://127.0.0.1:8111"
_TYPE_PREFIX = {"node": "n", "way": "w", "relation": "r"}

# Per-process cache of the retirement analysis (keyed by run_id + cache mtime)
# so repeated page loads don't re-hit the OSM history API.
_RETIRE_CACHE: dict[int, tuple[float, dict]] = {}


# ---- watermark (stored in tool.db kv) -------------------------------------

def import_snapshots() -> tuple[int, int] | None:
    """(oldest, newest) source snapshot the uploaded import runs were built
    from, or None when nothing has been imported. Maintenance runs don't count.
    `[maintenance] import_snapshots` overrides it for a city whose runs carry
    another source DB's ids (Toronto)."""
    override = _config.load().maintenance_import_snapshots
    if override:
        return override
    conn = _db.connect()
    try:
        row = conn.execute(
            "SELECT MIN(source_snapshot_id) AS lo, MAX(source_snapshot_id) AS hi "
            "FROM runs WHERE upload_status = 'uploaded' AND name NOT LIKE ?",
            (_MAINT_NAME_LIKE,),
        ).fetchone()
    finally:
        conn.close()
    if not row or row["lo"] is None:
        return None
    return int(row["lo"]), int(row["hi"])


def import_source_snapshot() -> int | None:
    """Oldest source snapshot the import was built from: the initial watermark."""
    snaps = import_snapshots()
    return snaps[0] if snaps else None


def watermark_origin() -> dict:
    """The watermark and where it came from: `stored` once a month has been
    closed, `import` while it is still derived from the import runs, `none`
    when nothing has been imported yet (the latest snapshot, so the delta is
    empty rather than counted from an arbitrary point)."""
    conn = _db.connect()
    try:
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (WATERMARK_KEY,)).fetchone()
    finally:
        conn.close()
    if row and row["value"] is not None:
        try:
            return {"snapshot": int(row["value"]), "origin": "stored"}
        except (ValueError, TypeError):
            pass
    derived = import_source_snapshot()
    if derived is not None:
        return {"snapshot": derived, "origin": "import"}
    return {"snapshot": source_db.latest_snapshot_id(), "origin": "none"}


def get_watermark() -> int:
    return watermark_origin()["snapshot"]


def set_watermark(snapshot_id: int) -> None:
    # Persist the watermark's feed date alongside the id. Snapshot ids are
    # per-database, so a future source swap must re-resolve the id by this date
    # rather than carry the integer across (see the addresses.db -> toronto.db
    # move, where the same date shifted id).
    wm_date = source_db.snapshot_date(snapshot_id)
    conn = _db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (WATERMARK_KEY, str(snapshot_id)),
        )
        if wm_date is not None:
            conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (WATERMARK_DATE_KEY, wm_date),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


# ---- published-snapshot gate ----------------------------------------------

# Stamped by `scripts.publish_db --record-published` once a release actually
# exists on the city repo (it verifies with `gh release view` before writing),
# so these keys mean "published", never "built a file locally".
PUBLISHED_DATE_KEY = "snapshot.published_date"   # feed date the release covers
PUBLISHED_TAG_KEY = "snapshot.published_tag"
PUBLISHED_URL_KEY = "snapshot.published_url"


class SnapshotUnpublished(RuntimeError):
    """Advancing the watermark would close a month whose DB snapshot was never
    published. Raised by :func:`advance_watermark` unless ``force``."""


def get_published_snapshot() -> dict:
    """The newest published DB snapshot this city knows about."""
    conn = _db.connect()
    try:
        rows = conn.execute(
            "SELECT key, value FROM kv WHERE key IN (?, ?, ?)",
            (PUBLISHED_DATE_KEY, PUBLISHED_TAG_KEY, PUBLISHED_URL_KEY),
        ).fetchall()
    finally:
        conn.close()
    kv = {r["key"]: r["value"] for r in rows}
    return {
        "date": kv.get(PUBLISHED_DATE_KEY),
        "tag": kv.get(PUBLISHED_TAG_KEY),
        "url": kv.get(PUBLISHED_URL_KEY),
    }


def set_published_snapshot(feed_date: str, tag: str, url: str | None = None) -> None:
    """Record that `tag` is published and covers the feed date `feed_date`
    (ISO). Called after the release exists, not after the artifact is built."""
    pairs = [(PUBLISHED_DATE_KEY, feed_date[:10]), (PUBLISHED_TAG_KEY, tag)]
    if url:
        pairs.append((PUBLISHED_URL_KEY, url))
    with _db.tx() as conn:
        conn.executemany(
            "INSERT INTO kv (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            pairs,
        )


def snapshot_status() -> dict:
    """Is the published DB snapshot current with the maintenance watermark?

    The living `tool.db` is the only record of what the import pushed to OSM,
    and publishing it is the half of a maintenance month that gets silently
    skipped — Toronto finalized `maint-snap90` on 2026-07-23 and did not
    publish until 2026-08-16, leaving a public snapshot six weeks stale. So the
    page treats a month as unfinished while its snapshot is unpublished.

    `lagging` compares the published snapshot's feed date against the *current*
    watermark: the month you are about to close is the one that must already be
    on the city repo. Unknown watermark date (pre-`watermark_date` DBs) is not
    treated as lagging — never block on a comparison that can't be made."""
    wm = get_watermark()
    wm_date = source_db.snapshot_date(wm)
    pub = get_published_snapshot()
    pub_date = pub["date"]
    if wm_date is None:
        lagging, reason = False, "watermark has no feed date — cannot judge"
    elif pub_date is None:
        lagging, reason = True, "no DB snapshot has ever been published"
    elif pub_date[:10] < wm_date[:10]:
        lagging, reason = True, f"newest published snapshot covers {pub_date[:10]}"
    else:
        lagging, reason = False, "published snapshot is current"
    return {
        "watermark": wm,
        "watermark_date": wm_date[:10] if wm_date else None,
        "published_date": pub_date[:10] if pub_date else None,
        "published_tag": pub["tag"],
        "published_url": pub["url"],
        "lagging": lagging,
        "reason": reason,
    }


def _around_radius() -> float:
    """Overpass `around` radius for the delta query. Must cover the conflation
    match radius so additions can still match an OSM neighbour just outside the
    point, with the same halo margin the bbox fetch uses."""
    cfg = _config.load()
    return max(cfg.match_radius_m * osm_fetch.HALO_MARGIN, 150.0)


# ---- delta (source-only, cheap) -------------------------------------------

def _address_class(row: dict) -> str | None:
    try:
        return (json.loads(row["extra"]) if row.get("extra") else {}).get("ADDRESS_CLASS_DESC")
    except (ValueError, TypeError):
        return None


def compute_delta(watermark: int | None = None) -> dict:
    """Source-side counts/lists of what changed since the watermark. No network."""
    if watermark is None:
        wm = watermark_origin()
        watermark, origin = wm["snapshot"], wm["origin"]
    else:
        origin = "override"
    latest = source_db.latest_snapshot_id()
    new_excluded, retired_excluded = [0], [0]
    new_rows = list(source_db.iter_new_since(watermark, latest, new_excluded))
    retired_rows = list(source_db.iter_retired_since(watermark, latest, retired_excluded))
    delta = {
        "watermark": watermark,
        "watermark_origin": origin,
        "latest_snapshot": latest,
        "new_rows": new_rows,
        "retired_rows": retired_rows,
        "new_count": len(new_rows),
        "retired_count": len(retired_rows),
    }
    # Absent, not zero, for a city that excludes nothing ([municipality]).
    if source_db._EXCLUDED_MUNICIPALITIES:
        delta["new_excluded"] = new_excluded[0]
        delta["retired_excluded"] = retired_excluded[0]
    return delta


# Monthly runs are named `maint-snap{N}`; one-off catch-ups use other `maint-*`
# names (e.g. `maint-catchup-snap45-56`). Both are maintenance runs — the
# interface lists every `maint-*` run, not just the monthly ones.
_RUN_PREFIX = "maint-snap"
_MAINT_NAME_LIKE = "maint-%"


def run_name_for(latest_snapshot: int) -> str:
    return f"{_RUN_PREFIX}{latest_snapshot}"


# ---- maintenance-run window (persisted in runs.config_json) ----------------
# A maintenance run covers the snapshot window (from_snapshot, to_snapshot]. We
# store it on the run rather than infer it from the name, so a back-dated
# catch-up window survives and retirements can be scoped to exactly what the run
# processed. config_json otherwise only holds checks params, so adding a key is
# safe (readers use .get).

def _update_run_maintenance(
    run_id: int, fields: dict, busy_timeout_ms: int | None = None
) -> None:
    """Merge keys into `runs.config_json["maintenance"]`, leaving the rest of it
    alone. The window and the close record share that dict, and `prepare()` is
    idempotent — a re-prepare that replaced the dict wholesale would silently
    drop the close.

    ``busy_timeout_ms`` overrides the connection default (120s, sized for a
    conflate batch). Callers that must not wait that long for the writer lock —
    a page render memoizing something it can just as well recompute — pass a
    short one and handle the failure."""
    conn = _db.connect()
    try:
        if busy_timeout_ms is not None:
            conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT config_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
        cfg_obj = json.loads(row["config_json"]) if row and row["config_json"] else {}
        m = dict(cfg_obj.get("maintenance") or {})
        m.update(fields)
        cfg_obj["maintenance"] = m
        conn.execute("UPDATE runs SET config_json=? WHERE run_id=?", (json.dumps(cfg_obj), run_id))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def set_run_window(run_id: int, from_snapshot: int, to_snapshot: int) -> None:
    _update_run_maintenance(
        run_id, {"from_snapshot": from_snapshot, "to_snapshot": to_snapshot}
    )


def _window_counts(
    run_id: int, maint: dict, frm: int, to: int
) -> tuple[int, int]:
    """(new, retired) source-feed counts for this run's window, memoized on the
    run itself under ``config_json["maintenance"]["counts"]``.

    Both scans read snapshots that are already published and never rewritten,
    so a window's answer is fixed once computed. The cached record carries the
    window it was computed for, so a re-prepare or reopen that moves
    ``to_snapshot`` (see :func:`set_run_window`) invalidates it by not
    matching — nothing has to remember to clear it."""
    cached = maint.get("counts") or {}
    if cached.get("from") == frm and cached.get("to") == to:
        return int(cached["new"]), int(cached["retired"])
    new_count = sum(1 for _ in source_db.iter_new_since(frm, to))
    retired_count = sum(1 for _ in source_db.iter_retired_since(frm, to))
    try:
        _update_run_maintenance(
            run_id,
            {"counts": {"from": frm, "to": to,
                        "new": new_count, "retired": retired_count}},
            busy_timeout_ms=2000,
        )
    except sqlite3.Error:
        pass  # An in-flight run holds the writer lock; recompute next time.
    return new_count, retired_count


def get_run_window(run_id: int) -> dict | None:
    """The (from_snapshot, to_snapshot] this maintenance run processed, or None
    if not a window-tagged run."""
    conn = _db.connect()
    try:
        row = conn.execute(
            "SELECT config_json, source_snapshot_id FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    cfg_obj = json.loads(row["config_json"]) if row["config_json"] else {}
    m = cfg_obj.get("maintenance")
    if m and m.get("from_snapshot") is not None and m.get("to_snapshot") is not None:
        return {"from_snapshot": int(m["from_snapshot"]), "to_snapshot": int(m["to_snapshot"])}
    # Fallback for any maintenance run created before windows were persisted:
    # it can only have started where maintenance did.
    to = int(row["source_snapshot_id"])
    return {"from_snapshot": import_source_snapshot() or to, "to_snapshot": to}


def import_baseline() -> dict:
    """The source snapshots the import was built from (oldest and newest; one
    when every batch used the same pull) and the maintenance watermark, each
    with its feed-publication date. Drives the "Import source data" rows on the
    page. `snapshot` is None for a city that has imported nothing."""
    snaps = import_snapshots()
    first, last = snaps if snaps else (None, None)
    wm = watermark_origin()
    return {
        "snapshot": last,
        "date": source_db.snapshot_date(last) if last is not None else None,
        "first_snapshot": first if first != last else None,
        "first_date": source_db.snapshot_date(first) if first != last else None,
        "watermark": wm["snapshot"],
        "watermark_origin": wm["origin"],
        "watermark_date": source_db.snapshot_date(wm["snapshot"]),
    }


def history() -> list[dict]:
    """One summary row per maintenance run (monthly + catch-up), newest first.

    Each run carries its processed window (from_snapshot, to_snapshot]; new/
    retired counts are reconstructed from the source feed for that window, and
    `uploaded` is the run's candidates that actually reached OSM. The window is
    read from the run (see :func:`get_run_window`), so a back-dated catch-up
    sorts and dates correctly alongside the monthly runs.

    The two feed counts are memoized on the run (see :func:`_window_counts`):
    a closed window over past snapshots can never change its answer, and
    recomputing every run's on every page load is what made /maintenance take
    a minute to open."""
    conn = _db.connect()
    try:
        rows = conn.execute(
            "SELECT run_id, name, source_snapshot_id, config_json, "
            "upload_status, changeset_id, uploaded_at "
            "FROM runs WHERE name LIKE ?",
            (_MAINT_NAME_LIKE,),
        ).fetchall()
    finally:
        conn.close()

    out: list[dict] = []
    for row in rows:
        r = dict(row)
        cfg_obj = json.loads(r["config_json"]) if r["config_json"] else {}
        m = cfg_obj.get("maintenance") or {}
        to = int(m.get("to_snapshot", r["source_snapshot_id"]))
        frm = int(m.get("from_snapshot", import_source_snapshot() or to))
        new_count, retired_count = _window_counts(r["run_id"], m, frm, to)
        r.update(
            from_snapshot=frm,
            to_snapshot=to,
            from_date=source_db.snapshot_date(frm),
            to_date=source_db.snapshot_date(to),
            new_count=new_count,
            retired_count=retired_count,
            uploaded_count=candidates.count_by_stage(r["run_id"]).get("UPLOADED", 0),
            is_catchup=not r["name"].startswith(_RUN_PREFIX),
        )
        out.append(r)
    out.sort(key=lambda r: (r["to_snapshot"], r["run_id"]), reverse=True)  # newest first
    return out


def get_run(run_id: int) -> dict | None:
    """Full run row for a maintenance run_id, or None."""
    conn = _db.connect()
    try:
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def find_run(latest_snapshot: int | None = None) -> dict | None:
    """The monthly maintenance run for the given (default latest) snapshot, if
    prepared. Used to gate the "prepare monthly run" button — catch-ups don't
    count."""
    if latest_snapshot is None:
        latest_snapshot = source_db.latest_snapshot_id()
    name = run_name_for(latest_snapshot)
    conn = _db.connect()
    try:
        row = conn.execute("SELECT * FROM runs WHERE name = ?", (name,)).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


# ---- prepare (additions through the pipeline) -----------------------------

def prepare(watermark: int | None = None, run_name: str | None = None) -> dict:
    """Ingest additions since the watermark and run them through conflate +
    checks against live OSM. Idempotent: re-running resumes the same run.

    ``run_name`` overrides the default ``maint-snap{latest}`` name — used for a
    one-off catch-up over a back-dated watermark so it doesn't reopen the normal
    monthly run for the current snapshot."""
    delta = compute_delta(watermark)
    latest = delta["latest_snapshot"]
    cfg = _config.load()
    name = run_name or run_name_for(latest)

    run_id = pipeline.start_run(name, cfg.osm_city_bbox)
    set_run_window(run_id, delta["watermark"], latest)
    inserted = candidates.ingest_rows(
        run_id, delta["new_rows"], excluded=delta.get("new_excluded", 0)
    )

    # One live Overpass query covers additions (to conflate) and retirements
    # (to locate the OSM element). conflate only looks near the new points;
    # extra elements around retired points are harmless.
    points = [
        (r["latitude"], r["longitude"])
        for r in (delta["new_rows"] + delta["retired_rows"])
        if r.get("latitude") is not None and r.get("longitude") is not None
    ]
    _path, digest = osm_fetch.fetch_around(run_id, points, _around_radius(), force=True)
    _conflate.run(run_id, digest, cfg.match_radius_m, cfg.match_near_m)
    pipeline.run_checks(run_id)

    _RETIRE_CACHE.pop(run_id, None)
    counts = candidates.count_by_stage(run_id)
    return {
        "run_id": run_id,
        "run_name": name,
        "watermark": delta["watermark"],
        "latest_snapshot": latest,
        "inserted": inserted,
        "stage_counts": counts,
        "retired_count": delta["retired_count"],
    }


# ---- retirements (provenance + editor links) ------------------------------

def _josm_zoom_url(osm_type: str, osm_id: int, lat: float, lon: float) -> str:
    d = 0.0008  # ~90 m half-box so the element sits comfortably in view
    sel = f"{osm_type}{osm_id}"
    return (
        f"{_JOSM_RC}/load_and_zoom?left={lon - d:.6f}&right={lon + d:.6f}"
        f"&top={lat + d:.6f}&bottom={lat - d:.6f}&select={sel}"
    )


def _links(osm_type: str, osm_id: int, lat: float | None, lon: float | None) -> dict:
    out = {
        "id": f"{_OSM_WEB}/edit?editor=id&{osm_type}={osm_id}",
        "browse": f"{_OSM_WEB}/{osm_type}/{osm_id}",
    }
    if lat is not None and lon is not None:
        out["josm"] = _josm_zoom_url(osm_type, osm_id, lat, lon)
    return out


def _retire_street_norm(row: dict) -> str:
    from .conflate import apply_street_override, expand_street_name, normalize_street
    raw = expand_street_name(apply_street_override(candidates._street_from_row(row)))
    return normalize_street(raw)


def _match_osm_elements(row: dict, match_idx, poi_idx, radius_m: float) -> list[dict]:
    """OSM elements at the retired address (same normalized number + street,
    within radius). Returns lightweight descriptors; provenance is fetched by
    the caller so it can be cached/limited."""
    lat, lon = row.get("latitude"), row.get("longitude")
    if lat is None or lon is None:
        return []
    num = (row.get("address_number") or "").strip().upper()
    street = _retire_street_norm(row)
    if not num or not street:
        return []
    out: list[dict] = []
    seen: set[tuple[str, int]] = set()
    for idx in (match_idx, poi_idx):
        for o_lat, o_lon, el in idx.query(lat, lon):
            if _conflate.haversine(lat, lon, o_lat, o_lon) > radius_m:
                continue
            if el.get("_norm_number") != num or el.get("_norm_street") != street:
                continue
            key = (el.get("type"), el.get("id"))
            if key in seen:
                continue
            seen.add(key)
            out.append({"type": el["type"], "id": el["id"], "lat": o_lat, "lon": o_lon})
    return out


# Most-cautious-first ranking; the retirement row's badge takes the max over
# its non-feature matches (an address node we'd actually consider deleting).
_VERDICT_RANK = {
    "already_deleted": 0,
    "pristine_ours": 1,
    "community_touched": 2,
    "community_node": 3,
    "unknown": 4,
}


# Which summary bucket each row verdict lands in. `already_deleted` needs its
# own: it used to fall through to "caution", so a month's summary got *worse*
# as the operator worked through it — delete the 22 safe ones and they moved
# from "safe" to "community (review)", which is the opposite of what happened.
_VERDICT_BUCKET = {
    "already_deleted": "deleted",
    "pristine_ours": "safe",
    "address_on_feature": "feature",
    "no_match": "no_match",
}


def _row_verdict(matches: list[dict], non_feature: list[dict]) -> str:
    """One verdict for a retired address from its OSM matches.

    The worst non-feature match decides, by `_VERDICT_RANK` — and because
    `already_deleted` ranks lowest, a row reads as deleted only when *every*
    non-feature match is gone. A row with one deleted match and one
    community-touched one still needs review: something else out there still
    carries that address."""
    if not matches:
        return "no_match"
    if not non_feature:
        # Every match is a building/POI/park carrying the address. That is not a
        # verdict of "keep" — the feature stays, but the City dropped the
        # address it carries, and whether those addr:* tags are still right is a
        # question only a human can answer. It was worded as KEEP once and that
        # was wrong: the cases that land here are the ones needing most research.
        return "address_on_feature"
    return max(
        (m["provenance"]["verdict"] for m in non_feature),
        key=lambda v: _VERDICT_RANK.get(v, 4),
    )


def retirements(run_id: int) -> dict:
    """Match each retired point to live OSM, attach provenance, build links.

    Scoped to the run's own window (see :func:`get_run_window`) so a back-dated
    catch-up surfaces the retirements it actually covered, not the live one.
    Cached per (run_id, OSM-cache mtime). Reads the run's cached Overpass
    elements — so call after :func:`prepare`."""
    cfg = _config.load()
    path = cfg.data_dir / f"osm_current_run{run_id}.json"
    mtime = path.stat().st_mtime if path.exists() else 0.0
    cached = _RETIRE_CACHE.get(run_id)
    if cached and cached[0] == mtime:
        return cached[1]

    window = get_run_window(run_id) or {"from_snapshot": get_watermark(), "to_snapshot": None}
    retired_rows = list(source_db.iter_retired_since(window["from_snapshot"], window["to_snapshot"]))
    elements = osm_fetch.load_cached(run_id)
    match_idx, poi_idx = _conflate.build_osm_index(elements)
    radius = cfg.match_radius_m

    # Match each retired row to OSM elements first (local, cheap), then fetch
    # every element's history concurrently — analyze() is one serial HTTP round
    # trip to the live OSM API each, so a serial loop is what made the page slow.
    row_descriptors = [(r, _match_osm_elements(r, match_idx, poi_idx, radius)) for r in retired_rows]
    unique: dict[tuple[str, int], dict] = {}
    for _r, descs in row_descriptors:
        for d in descs:
            unique[(d["type"], d["id"])] = d
    prov_by_key: dict[tuple[str, int], dict] = {}
    if unique:
        keys = list(unique)
        with ThreadPoolExecutor(max_workers=min(8, len(keys))) as ex:
            prov_by_key = dict(zip(keys, ex.map(lambda k: osm_history.analyze(*k), keys)))

    rows: list[dict] = []
    summary = {"safe": 0, "caution": 0, "feature": 0, "no_match": 0, "deleted": 0}
    safe_objects: list[str] = []
    for r, descriptors in row_descriptors:
        matches = [{
            **d,
            "provenance": prov_by_key[(d["type"], d["id"])],
            "links": _links(d["type"], d["id"], d["lat"], d["lon"]),
        } for d in descriptors]

        non_feature = [m for m in matches if not m["provenance"].get("is_feature")]
        row_verdict = _row_verdict(matches, non_feature)
        summary[_VERDICT_BUCKET.get(row_verdict, "caution")] += 1
        if row_verdict == "pristine_ours":
            safe_objects += [
                f"{_TYPE_PREFIX[m['type']]}{m['id']}"
                for m in non_feature
                if m["provenance"]["verdict"] == "pristine_ours"
            ]

        rows.append({
            "address_full": r.get("address_full"),
            "address_class": _address_class(r),
            "last_snapshot_id": r.get("last_snapshot_id"),
            "lat": r.get("latitude"),
            "lon": r.get("longitude"),
            "verdict": row_verdict,
            "matches": matches,
        })

    josm_all = (
        f"{_JOSM_RC}/load_object?objects=" + ",".join(safe_objects)
        if safe_objects else None
    )
    result = {
        "rows": rows,
        "summary": summary,
        "total": len(rows),
        "josm_open_all_safe": josm_all,
        "safe_object_count": len(safe_objects),
    }
    _RETIRE_CACHE[run_id] = (mtime, result)
    return result


def advance_watermark(latest_snapshot: int | None = None, force: bool = False) -> int:
    """Move the watermark forward to the processed snapshot. Call after the
    month's additions are uploaded. Returns the new watermark.

    Refuses while the month being closed has no published DB snapshot (see
    :func:`snapshot_status`) — advancing is what declares a month finished, so
    it is the honest place to require the record of it to exist. `force`
    overrides: a city with no GitHub repo yet cannot publish at all, and the
    operator, not the tool, decides that trade-off."""
    if not force:
        status = snapshot_status()
        if status["lagging"]:
            raise SnapshotUnpublished(
                f"Watermark #{status['watermark']} "
                f"({status['watermark_date']}) has no published DB snapshot "
                f"({status['reason']}). Publish it first: "
                f"/publish-db <city-dir>. Advance anyway with force=True if "
                f"this city has nowhere to publish."
            )
    if latest_snapshot is None:
        latest_snapshot = source_db.latest_snapshot_id()
    set_watermark(latest_snapshot)
    return latest_snapshot


# ---- closing a month ------------------------------------------------------

# Stages a candidate can be sitting in when the month is genuinely finished.
_TERMINAL_STAGES = ("UPLOADED", "REJECTED", "SKIPPED")


class MonthNotFinished(RuntimeError):
    """Raised when a close is asked for while the run still has work in it."""


class MonthNotReopenable(RuntimeError):
    """Raised when the month asked for is not the one the watermark sits on."""


def get_close(run_id: int) -> dict | None:
    """When this month was declared done and what the operator said about its
    retirements — or None while it is still open.

    The watermark remains the *definition* of closed (a month whose watermark
    has moved is closed whether or not anyone pressed the button). This record
    only says when it was declared and by what account of the retirements, which
    is the part nothing else in the tool remembers."""
    row = get_run(run_id)
    if not row:
        return None
    cfg_obj = json.loads(row["config_json"]) if row["config_json"] else {}
    m = cfg_obj.get("maintenance") or {}
    if not m.get("closed_at"):
        return None
    return {
        "closed_at": m["closed_at"],
        "retirements_note": m.get("retirements_note"),
        "retirement_stats": m.get("retirement_stats"),
    }


def close_month(
    run_id: int, *, retirements_note: str | None = None, force: bool = False
) -> dict:
    """Declare a maintenance month done: advance the watermark to the snapshot
    this run processed, and write down the operator's account of its
    retirements.

    **Advances to the run's own `to_snapshot`, never to whatever is latest.**
    The City publishes daily, so a month closed a day after its run would push
    the watermark past snapshots the run never looked at, and `first_snap > :wm`
    then hides those points from every future month — permanently. That is the
    #45-vs-#52 gap that cost 31 addresses the first time; the bare "advance
    watermark" button had inherited exactly that shape.

    Refuses while candidates are still un-resolved, which is the tool's only
    hard precondition — retirements are *stated* as handled, not proven, in
    keeping with the rest of the retirement design (the operator decides, the
    tool records). `force` overrides.

    Idempotent: closing an already-advanced month re-records the account and
    returns the same report."""
    run = get_run(run_id)
    if not run:
        raise ValueError(f"no run {run_id}")
    window = get_run_window(run_id)
    if not window or window.get("to_snapshot") is None:
        raise ValueError(f"run {run_id} has no maintenance window to close")
    to = int(window["to_snapshot"])

    counts = candidates.count_by_stage(run_id)
    open_now = {s: n for s, n in counts.items() if s not in _TERMINAL_STAGES}
    if open_now and not force:
        detail = ", ".join(f"{n} {s}" for s, n in sorted(open_now.items()))
        raise MonthNotFinished(
            f"run {run['name']} still has unresolved candidates ({detail}). "
            "Finish the review and upload, or close with force."
        )

    watermark = get_watermark()
    advanced_to = None
    if watermark < to:
        # Explicit snapshot: see the docstring. Never the live latest.
        advanced_to = advance_watermark(to, force=force)
    stats, stats_error = capture_retirement_stats(run_id)
    _update_run_maintenance(run_id, {
        "closed_at": _iso(),
        "retirements_note": (retirements_note or "").strip() or None,
        "retirement_stats": stats,
    })
    return {
        "run_id": run_id,
        "run_name": run["name"],
        "closed_at": get_close(run_id)["closed_at"],
        "watermark": get_watermark(),
        "advanced_to": advanced_to,
        "already_advanced": advanced_to is None,
        "retirement_stats": stats,
        "retirement_stats_error": stats_error,
    }


def capture_retirement_stats(run_id: int) -> tuple[dict | None, str | None]:
    """What actually became of this month's retirements, read from OSM.

    Counted, not claimed: `osm_history.analyze` already reports an element as
    `already_deleted` when it is no longer visible, so the outcome of the
    operator's hand-deletions is observable. That beats a ledger they would have
    to keep in step by hand.

    **Busts the cache first.** `_RETIRE_CACHE` is keyed on the *Overpass* cache
    file's mtime, which does not move when someone deletes an element in JOSM —
    and the operator's flow is exactly: open the page (verdicts cached
    pre-deletion), delete, close. Reading through the cache would durably record
    "22 safe, 0 deleted" for a month whose 22 were deleted minutes earlier.

    Best-effort: it is one OSM history request per matched element, and a close
    must not fail because the API is having a bad minute. Returns
    `(stats, error)`, exactly one of which is None."""
    _RETIRE_CACHE.pop(run_id, None)
    try:
        summary = retirements(run_id)["summary"]
    except Exception as exc:
        return None, str(exc)
    return {**summary, "captured_at": _iso()}, None


def reopen_month(run_id: int) -> dict:
    """Undo a close: rewind the watermark to where the month started and drop
    its close record.

    Only the month the watermark is currently sitting on can be reopened.
    Rewinding to an older month's start would re-open every month after it as
    well, and their runs already exist — the delta would be recomputed over
    windows that have been uploaded.

    Deliberately not gated on the published snapshot: that gate is about
    advancing (declaring a month done with no public record of it). Rewinding
    makes no such claim, and the release that was published stays published —
    it is a true record of a real state, so `snapshot.published_*` is left
    alone."""
    run = get_run(run_id)
    if not run:
        raise ValueError(f"no run {run_id}")
    window = get_run_window(run_id)
    if not window or window.get("to_snapshot") is None:
        raise ValueError(f"run {run_id} has no maintenance window to reopen")
    to, frm = int(window["to_snapshot"]), int(window["from_snapshot"])
    watermark = get_watermark()
    if watermark != to:
        raise MonthNotReopenable(
            f"the watermark is at #{watermark}, not at this run's #{to} — only "
            "the most recently closed month can be reopened, or the months "
            "after it would reopen with it."
        )
    set_watermark(frm)
    _update_run_maintenance(run_id, {
        "closed_at": None,
        "retirements_note": None,
        "retirement_stats": None,
    })
    return {
        "run_id": run_id,
        "run_name": run["name"],
        "watermark": get_watermark(),
        "was": to,
    }


# ---- CLI ------------------------------------------------------------------

def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    # Imported here, not at module scope: maintenance_report reads this module,
    # so a top-level import would be circular. The CLI is its only caller.
    from . import maintenance_report

    p = argparse.ArgumentParser(description="Monthly address maintenance delta.")
    p.add_argument("--prepare", action="store_true",
                   help="Ingest + conflate additions (default: just print the delta).")
    p.add_argument("--watermark", type=int, default=None,
                   help="Override the watermark snapshot for this invocation.")
    p.add_argument("--report", nargs="?", const="latest", default=None,
                   metavar="RUN_ID",
                   help="Print a maintenance run's closing report (default: the "
                        "newest run) instead of the delta.")
    p.add_argument("--format", default="text", choices=maintenance_report.FORMATS,
                   help="Report format (default: text).")
    p.add_argument("--no-retirements", action="store_true",
                   help="Leave retirement provenance out of the report — it "
                        "costs one OSM history request per matched element.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    from . import maintenance_report

    args = _parse_args(argv)
    if args.report is not None:
        run_id = None if args.report == "latest" else int(args.report)
        rep = maintenance_report.report(
            run_id, include_retirements=not args.no_retirements
        )
        print(maintenance_report.render(rep, args.format))
        return 0
    delta = compute_delta(args.watermark)
    print(f"watermark snapshot: {delta['watermark']}")
    print(f"latest snapshot:    {delta['latest_snapshot']}")
    print(f"new since watermark:     {delta['new_count']}")
    print(f"retired since watermark: {delta['retired_count']}")
    for r in delta["new_rows"]:
        print(f"  + {r['address_full']}")
    for r in delta["retired_rows"]:
        print(f"  - {r['address_full']} (last seen snap {r['last_snapshot_id']})")
    if args.prepare:
        print("\npreparing additions run...")
        res = prepare(args.watermark)
        print(f"run #{res['run_id']} ({res['run_name']}): inserted {res['inserted']}")
        print(f"stage counts: {res['stage_counts']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
