"""Flask app factory + routes + HTMX endpoints."""
import json
import os
import subprocess
import sys
from pathlib import Path

from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, send_file, send_from_directory, url_for
from werkzeug.routing import BaseConverter

from .. import audit, campaign_stats as _campaign_stats, candidates, config as _config, db as _db, maintenance as _maintenance, maintenance_report as _maintenance_report, multi_addresses as _multi_addresses, multi_fixes as _multi_fixes, osm_client, osm_export, osm_refresh, osm_store, pipeline, ranges as _ranges, reverse_sweep as _reverse_sweep, review, run_for_all, source_db, source_multi as _source_multi, streets as _streets, tag_diff, tiles_build, unit_shapes as _unit_shapes, unit_verdicts as _unit_verdicts, wiki_sync as _wiki_sync
from ..conflate import _proposed_tags, _is_poi_node, POI_TAG_KEYS, normalize_street
from ..checks import REGISTRY
from .glossary import GLOSSARY

# Cache per-run OSM JSON by (path, mtime) so panning the review map doesn't
# re-parse a multi-megabyte file on every bbox request. The tuple is
# (mtime, elements, interp_node_ids) — interpolation endpoint nodes are the
# numeric endpoints of an addr:interpolation way and must be hidden from the
# sibling map for the same reason conflate drops them from match_idx.
_OSM_CACHE: dict[Path, tuple[float, list[dict], set[int]]] = {}


def _load_osm_for_run(path: Path) -> tuple[list[dict], set[int]]:
    if not path.exists():
        return [], set()
    mtime = path.stat().st_mtime
    cached = _OSM_CACHE.get(path)
    if cached and cached[0] == mtime:
        return cached[1], cached[2]
    data = json.loads(path.read_text(encoding="utf-8"))
    interp: set[int] = set()
    for el in data:
        if el.get("type") != "way":
            continue
        if "addr:interpolation" not in (el.get("tags") or {}):
            continue
        for nid in el.get("nodes") or ():
            interp.add(nid)
    _OSM_CACHE[path] = (mtime, data, interp)
    return data, interp


_TILES_CACHE: dict[Path, tuple[float, list[dict], dict[str, dict], dict]] = {}


def _load_tiles(path: Path) -> tuple[list[dict], dict[str, dict], dict]:
    """Return (tiles_list, tiles_by_id, meta) from data/tiles.json, cached by mtime."""
    if not path.exists():
        return [], {}, {}
    mtime = path.stat().st_mtime
    cached = _TILES_CACHE.get(path)
    if cached and cached[0] == mtime:
        return cached[1], cached[2], cached[3]
    data = json.loads(path.read_text(encoding="utf-8"))
    tiles = data.get("tiles", [])
    by_id = {t["id"]: t for t in tiles}
    meta = {k: v for k, v in data.items() if k != "tiles"}
    _TILES_CACHE[path] = (mtime, tiles, by_id, meta)
    return tiles, by_id, meta


def _uploaded_tile_ids(cfg) -> list[str]:
    """Tile IDs whose bbox matches a run with upload_status='uploaded'.

    Same bbox-match (rounded to 6 dp) the /tiles/<id> route uses to find a
    tile's prior runs. Uploaded is a run fact, not a run-for-all tile state,
    so it's derived from the DB rather than run_for_all_status.json.
    """
    tiles, _by_id, _meta = _load_tiles(cfg.data_dir / "tiles.json")
    if not tiles:
        return []
    conn = _db.connect()
    try:
        rows = conn.execute(
            "SELECT bbox_min_lat, bbox_min_lon, bbox_max_lat, bbox_max_lon "
            "FROM runs WHERE upload_status='uploaded'"
        ).fetchall()
    finally:
        conn.close()
    uploaded = {
        (round(r["bbox_min_lat"], 6), round(r["bbox_min_lon"], 6),
         round(r["bbox_max_lat"], 6), round(r["bbox_max_lon"], 6))
        for r in rows
    }
    if not uploaded:
        return []
    out = []
    for t in tiles:
        b = t["bbox"]
        if (round(b[0], 6), round(b[1], 6), round(b[2], 6), round(b[3], 6)) in uploaded:
            out.append(t["id"])
    return out


def _osm_element_latlon(el: dict) -> tuple[float | None, float | None]:
    if el.get("type") == "node":
        return el.get("lat"), el.get("lon")
    c = el.get("center") or {}
    return c.get("lat"), c.get("lon")





# ---- wrap-up page presentation filters -------------------------------------
# Formatting only; every number they receive is already final. They live here
# rather than in campaign_stats so that module stays a pure read of the DB.

def _f_number(v) -> str:
    """12345 -> '12,345'."""
    return f"{int(v or 0):,}"


def _f_compact(v) -> str:
    """Bar labels: 76531 -> '76.5k'. Below 1,000 the exact number fits."""
    n = int(v or 0)
    if n < 1000:
        return str(n)
    thousands = n / 1000
    return f"{thousands:.0f}k" if thousands >= 100 else f"{thousands:.1f}k"


def _f_bar_pct(v, peak) -> float:
    """Bar height as a percentage of the tallest bar. A real but tiny value
    keeps a visible sliver (2%) so a working day never looks like an idle one;
    a genuine zero stays flat."""
    v, peak = float(v or 0), float(peak or 0)
    if v <= 0 or peak <= 0:
        return 0
    return max(2, round(100 * v / peak))


def _f_pretty_day(iso: str) -> str:
    from datetime import date
    d = date.fromisoformat(iso)
    return f"{d.strftime('%b')} {d.day}"


def _f_pretty_range(first: str, last: str) -> str:
    """'May 13 - 28, 2026', collapsing whatever the two ends share."""
    from datetime import date
    if not first:
        return ""
    a = date.fromisoformat(first)
    b = date.fromisoformat(last) if last else a
    if a == b:
        return f"{a.strftime('%b')} {a.day}, {a.year}"
    if (a.year, a.month) == (b.year, b.month):
        return f"{a.strftime('%b')} {a.day} – {b.day}, {a.year}"
    if a.year == b.year:
        return f"{a.strftime('%b')} {a.day} – {b.strftime('%b')} {b.day}, {a.year}"
    return (f"{a.strftime('%b')} {a.day}, {a.year} – "
            f"{b.strftime('%b')} {b.day}, {b.year}")


def _f_pct(v) -> str:
    """'100.0%' reads like false precision on a number that is exactly all of
    them; 99.4% earns its decimal. Drop the tenth only when it is zero."""
    v = float(v or 0)
    return f"{v:.0f}" if v == int(v) else f"{v:.1f}"


STATS_FILTERS = {
    "pct": _f_pct,
    "number": _f_number,
    "compact": _f_compact,
    "bar_pct": _f_bar_pct,
    "pretty_day": _f_pretty_day,
    "pretty_range": _f_pretty_range,
}


def _josm_import_endpoint(run_id: int, cs_tags: dict[str, str]) -> str:
    """JOSM Remote Control /import URL, everything except the `url=` param.

    JOSM listens on http://127.0.0.1:8111 when Remote Control is enabled
    (Preferences → Remote Control). Every changeset tag rides in
    `changeset_tags` as pipe-separated `key=value` pairs, comment and
    source included. That is not a style choice: `/import` accepts no
    other changeset parameter, and `changeset_comment` / `changeset_source`
    — which do work on `/load_and_zoom` — are dropped here with nothing
    but a line in JOSM's log, which is why the comment field used to come
    up blank.

    The page appends `&url=<the .osm>` at click time, resolved against its
    own location so the same markup serves the live app and the published
    static export. It has to stay last: JOSM's /import handler appends any
    trailing query text to the URL it fetches, so a parameter after `url=`
    lands inside the path it tries to download.
    """
    from urllib.parse import urlencode
    # JOSM splits the list on an *unescaped* pipe (AddTagsDialog
    # .parseUrlTagsToKeyValues), so a pipe inside a value has to carry a
    # backslash to survive as one.
    # (Kept out of the f-string: a backslash in an f-string expression
    # only parses on Python 3.12+.)
    escaped = {k: v.replace("|", '\\|') for k, v in cs_tags.items()}
    tags = "|".join(f"{k}={v}" for k, v in escaped.items())
    params = [
        ("new_layer", "true"),
        ("layer_name", f"run_{run_id}"),
        ("changeset_tags", tags),
    ]
    return "http://127.0.0.1:8111/import?" + urlencode(params)


# The header's links, and the pages that live under each. A run page is
# reached from the dashboard, a tile page from the map, so those count as
# being on the dashboard and the map.
_NAV_LINKS = ("/", "/map", "/osm", "/streets", "/source/multi", "/units/shapes",
              "/osm/multi", "/osm/multi/corners", "/osm/orphans", "/maintenance",
              "/drift", "/data", "/stats", "/oauth")
_NAV_ALIASES = {"/runs": "/", "/tiles": "/map"}


def nav_current(path: str) -> str | None:
    """The header link the page at `path` sits under: the longest link that is
    the path itself or a parent of it, so /osm/multi/corners lights Corners
    and not OSM extract. None for a page no link leads to."""
    for prefix, link in _NAV_ALIASES.items():
        if path == prefix or path.startswith(prefix + "/"):
            return link
    if path == "/":
        return "/"
    hits = [l for l in _NAV_LINKS if l != "/" and (path == l or path.startswith(l + "/"))]
    return max(hits, key=len, default=None)


def _area_label(cfg) -> str:
    """What this city's tiles roll up into. A city with no polygon layer has
    its tiles split straight off the bbox, so 'neighbourhoods' would be a
    promise the data does not keep."""
    return "neighbourhoods" if cfg.city_neighbourhoods_url else "tiles"


def parse_candidate_id(value: str | None):
    """A candidate id from a URL or query string: digits as an int (Toronto's
    address_point_id), anything else as the string it is (``syn:<sha1>``).
    None for an empty value."""
    value = (value or "").strip()
    if not value:
        return None
    return int(value) if value.isdigit() else value


class CandidateIdConverter(BaseConverter):
    """URL segment for a candidate id, which is not always an integer.

    A source with a stable key (Toronto's address_point_id) stores ints; one
    without (Thunder Bay) stores the tracker's synthetic ``syn:<sha1>``. The
    detail routes were ``<int:candidate_id>``, so every synthetic id 404'd and
    the review panel stayed empty. Digits still come back as an int, so the
    integer cities keep exactly the values, comparisons and query parameters
    they had."""

    regex = r"[^/]+"

    def to_python(self, value: str):
        return parse_candidate_id(value)

    def to_url(self, value) -> str:
        return str(value)


def create_app() -> Flask:
    cfg = _config.load()
    _db.migrate()

    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.url_map.converters["cand"] = CandidateIdConverter
    app.secret_key = cfg.flask_secret_key
    app.jinja_env.globals["tip"] = lambda key: GLOSSARY.get(key, "")
    # The tool's own repo, for links that are about the engine rather than
    # about this city (the MIT licence, and the fallback when a city checkout
    # declares no repo of its own).
    app.jinja_env.globals["engine_repo"] = _config.ENGINE_REPO
    app.jinja_env.filters.update(STATS_FILTERS)
    _static_run_id_env = os.environ.get("T2_STATIC_EXPORT_RUN_ID", "")
    _static_run_ids_env = os.environ.get("T2_STATIC_EXPORT_RUN_IDS", "")
    _static_run_id = int(_static_run_id_env) if _static_run_id_env.isdigit() else None
    _static_run_ids = [int(x) for x in _static_run_ids_env.split(",") if x.strip().isdigit()]
    if not _static_run_ids and _static_run_id is not None:
        _static_run_ids = [_static_run_id]
    app.jinja_env.globals["static_export"] = {
        "active": os.environ.get("T2_STATIC_EXPORT") == "1",
        "run_name": os.environ.get("T2_STATIC_EXPORT_RUN_NAME", ""),
        "snapshot_date": os.environ.get("T2_STATIC_EXPORT_SNAPSHOT_DATE", ""),
        "run_id": _static_run_id,
        "run_ids": _static_run_ids,
        "multi": os.environ.get("T2_STATIC_EXPORT_MULTI") == "1",
    }
    _api_base_lower = (cfg.osm_api_base or "").lower()
    if "dev.openstreetmap" in _api_base_lower:
        _target_label, _target_class = "DEV", "dev"
    elif "api.openstreetmap.org" in _api_base_lower:
        _target_label, _target_class = "PROD", "prod"
    else:
        _target_label, _target_class = "OTHER", "other"
    # Prod: api.openstreetmap.org is API-only; the website lives at www.
    # Dev sandbox: same host serves API and website.
    if _target_class == "prod":
        _web_base = "https://www.openstreetmap.org"
    else:
        _web_base = (cfg.osm_api_base or "").rstrip("/")
    app.jinja_env.globals["osm_target"] = {
        "label": _target_label,
        "class": _target_class,
        "api_base": cfg.osm_api_base,
        "web_base": _web_base,
    }

    @app.context_processor
    def _inject_config():
        # Templates name the city in a few places (the extract filename, the
        # clip bbox). Injecting cfg beats threading it through every route.
        return {"cfg": cfg}

    @app.context_processor
    def _inject_nav_current():
        return {"nav_current": nav_current(request.path)}

    @app.context_processor
    def _inject_source_snapshot():
        return {"source_snapshot_info": source_db.latest_snapshot_info()}

    @app.context_processor
    def _inject_run_uploaded():
        # Expose `run_uploaded` + `run_upload` (status / changeset / APPROVED
        # count) to every template rendered for a run-scoped route, so base.html
        # can mark the body and the review-trio header (_run_upload_bar.html)
        # can show status and gate its button without each route re-fetching.
        # One query — same round-trip count as the prior _run_is_uploaded call.
        rid = (request.view_args or {}).get("run_id")
        if rid is None:
            return {"run_uploaded": False, "run_upload": None}
        conn = _db.connect()
        try:
            row = conn.execute(
                """SELECT upload_status, changeset_id, upload_mode, upload_error_msg,
                          (SELECT COUNT(*) FROM candidates
                           WHERE run_id = r.run_id AND stage = 'APPROVED') AS approved_count
                   FROM runs r WHERE r.run_id = ?""",
                (int(rid),),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return {"run_uploaded": False, "run_upload": None}
        return {
            "run_uploaded": row["upload_status"] == "uploaded",
            "run_upload": {
                "status": row["upload_status"],
                "changeset_id": row["changeset_id"],
                "mode": row["upload_mode"],
                "error": row["upload_error_msg"],
                "approved_count": row["approved_count"],
            },
        }

    def _run_is_uploaded(run_id: int) -> bool:
        conn = _db.connect()
        try:
            row = conn.execute(
                "SELECT upload_status FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
        finally:
            conn.close()
        return bool(row and row["upload_status"] == "uploaded")

    def _abort_if_uploaded(run_id: int) -> None:
        if _run_is_uploaded(run_id):
            abort(409, description="Run is uploaded; candidate state is read-only.")

    # ---- Dashboard / runs ----

    @app.get("/")
    def index():
        runs = pipeline.list_runs()
        return render_template("dashboard.html", runs=runs, default_bbox=cfg.default_bbox)

    @app.post("/runs/new")
    def runs_new():
        name = request.form["name"].strip()
        bbox = tuple(float(request.form[k]) for k in ("min_lat", "min_lon", "max_lat", "max_lon"))
        # A run launched from a tile carries the tile id so ingest can clip to
        # the tile polygon; the manual bbox form omits it and stays bbox-only.
        tile_id = request.form.get("tile_id")
        polygon = None
        if tile_id:
            _tiles, by_id, _meta = _load_tiles(cfg.data_dir / "tiles.json")
            tile = by_id.get(tile_id)
            if tile:
                polygon = tile.get("polygon_latlon")
        run_id = pipeline.start_run(name, bbox, polygon_latlon=polygon)  # type: ignore
        return redirect(url_for("run_view", run_id=run_id))

    @app.post("/runs/delete_all")
    def runs_delete_all():
        counts = pipeline.delete_all_runs()
        runs_deleted = counts.get("runs", 0)
        flash(f"Deleted {runs_deleted} run(s) and all related data.")
        return redirect(url_for("index"))

    # ---- Tile picker ----

    @app.get("/map")
    def tiles_map():
        tiles, _by_id, meta = _load_tiles(cfg.data_dir / "tiles.json")
        # Prefer the workers count from the active/last run so the input
        # reflects what's actually running rather than reverting to the
        # default after each form submit.
        status = run_for_all.read_status(cfg)
        initial_workers = (status or {}).get("workers") or run_for_all.default_workers()
        return render_template(
            "map.html",
            tiles=tiles,
            meta=meta,
            city_bbox=list(cfg.osm_city_bbox),
            default_workers=initial_workers,
            cpu_count=os.cpu_count() or 1,
        )

    @app.get("/tiles/<tile_id>")
    def tile_view(tile_id: str):
        tiles, by_id, _meta = _load_tiles(cfg.data_dir / "tiles.json")
        tile = by_id.get(tile_id)
        if not tile:
            abort(404)
        tile_index = next((i + 1 for i, t in enumerate(tiles) if t["id"] == tile_id), None)
        tile_total = len(tiles)
        b = tile["bbox"]
        conn = _db.connect()
        try:
            prior_runs = conn.execute(
                "SELECT run_id, name, created_at, source_snapshot_id FROM runs "
                "WHERE ROUND(bbox_min_lat,6)=? AND ROUND(bbox_min_lon,6)=? "
                "  AND ROUND(bbox_max_lat,6)=? AND ROUND(bbox_max_lon,6)=? "
                "ORDER BY created_at DESC",
                (round(b[0], 6), round(b[1], 6), round(b[2], 6), round(b[3], 6)),
            ).fetchall()
        finally:
            conn.close()
        from datetime import date
        prefill_name = f"{tile['id']}-{date.today().isoformat()}"
        return render_template(
            "tile.html",
            tile=tile,
            tile_index=tile_index,
            tile_total=tile_total,
            prior_runs=prior_runs,
            prefill_name=prefill_name,
        )

    # ---- Drift review ----

    @app.get("/drift")
    def drift_dashboard():
        """One row per street with match_number_drift flags. Drift is a
        street-level phenomenon, so the street is the review unit."""
        status_filter = request.args.get("status", "")
        conn = _db.connect()
        try:
            rows = conn.execute(
                """
                SELECT c.street_norm AS street_norm,
                       MAX(c.street_raw) AS street,
                       COUNT(*) AS flags,
                       SUM(CASE WHEN ru.upload_status = 'uploaded'
                                THEN 1 ELSE 0 END) AS uploaded_flags,
                       COUNT(DISTINCT cr.run_id) AS run_count,
                       ds.status AS status
                FROM check_results cr
                JOIN candidates c USING (run_id, candidate_id)
                JOIN runs ru USING (run_id)
                LEFT JOIN drift_street_status ds ON ds.street_norm = c.street_norm
                WHERE cr.check_id = 'match_number_drift' AND cr.verdict = 'FLAG'
                GROUP BY c.street_norm
                ORDER BY flags DESC, street
                """
            ).fetchall()
        finally:
            conn.close()
        streets = []
        counts = {"open": 0, "fixed": 0, "dismissed": 0}
        total_flags = total_uploaded = 0
        for r in rows:
            st = dict(r)
            st["status"] = st["status"] or "open"
            st["pending_flags"] = st["flags"] - st["uploaded_flags"]
            counts[st["status"]] = counts.get(st["status"], 0) + 1
            total_flags += st["flags"]
            total_uploaded += st["uploaded_flags"]
            streets.append(st)
        shown = [s for s in streets
                 if not status_filter or s["status"] == status_filter]
        return render_template(
            "drift.html", streets=shown, status_filter=status_filter,
            counts=counts, total_streets=len(streets),
            total_flags=total_flags, total_uploaded=total_uploaded,
        )

    @app.get("/drift/street")
    def drift_street():
        """Map + table for one drifted street: city points vs OSM address
        nodes, with a connector from each flagged city point to the OSM node
        it matched. A uniform lean across the connectors is the drift."""
        street_norm = request.args.get("s", "")
        conn = _db.connect()
        try:
            flags = conn.execute(
                """
                SELECT cr.run_id, cr.candidate_id, cr.details_json,
                       c.housenumber, c.street_raw, c.lat, c.lon,
                       cf.verdict, cf.nearest_osm_id, cf.nearest_osm_type,
                       cf.nearest_dist_m, cf.matched_osm_lat, cf.matched_osm_lon,
                       ru.name AS run_name, ru.upload_status
                FROM check_results cr
                JOIN candidates c USING (run_id, candidate_id)
                JOIN conflation cf USING (run_id, candidate_id)
                JOIN runs ru USING (run_id)
                WHERE cr.check_id = 'match_number_drift' AND cr.verdict = 'FLAG'
                  AND c.street_norm = ?
                ORDER BY cr.run_id, CAST(c.housenumber AS INTEGER), c.housenumber
                """,
                (street_norm,),
            ).fetchall()
            st_status = conn.execute(
                "SELECT status, note, updated_at FROM drift_street_status "
                "WHERE street_norm = ?",
                (street_norm,),
            ).fetchone()
        finally:
            conn.close()
        if not flags:
            abort(404)

        # All OSM address nodes on this street, unioned across the snapshots
        # of every run that flagged it (deduped by OSM type+id).
        osm_by_key: dict[tuple, dict] = {}
        for rid in sorted({f["run_id"] for f in flags}):
            elements, _interp = _load_osm_for_run(
                cfg.data_dir / f"osm_current_run{rid}.json")
            for el in elements:
                tags = el.get("tags") or {}
                if normalize_street(tags.get("addr:street", "")) != street_norm:
                    continue
                if not tags.get("addr:housenumber"):
                    continue
                lat, lon = _osm_element_latlon(el)
                if lat is None:
                    continue
                key = (el.get("type"), el.get("id"))
                osm_by_key.setdefault(key, {
                    "type": el.get("type"), "id": el.get("id"),
                    "housenumber": tags.get("addr:housenumber"),
                    "lat": lat, "lon": lon,
                })

        flagged = []
        bounds = []
        for f in flags:
            try:
                details = json.loads(f["details_json"] or "{}")
            except Exception:
                details = {}
            nbrs = details.get("neighbors") or []
            closest = nbrs[0] if nbrs else None
            closest_ll = None
            if closest:
                el = osm_by_key.get(
                    (closest.get("osm_type"), closest.get("osm_id")))
                if el:
                    closest_ll = [el["lat"], el["lon"]]
            flagged.append({
                "run_id": f["run_id"], "run_name": f["run_name"],
                "candidate_id": f["candidate_id"],
                "uploaded": f["upload_status"] == "uploaded",
                "housenumber": f["housenumber"], "verdict": f["verdict"],
                "lat": f["lat"], "lon": f["lon"],
                "matched_id": f["nearest_osm_id"],
                "matched_type": f["nearest_osm_type"],
                "matched_ll": ([f["matched_osm_lat"], f["matched_osm_lon"]]
                               if f["matched_osm_lat"] is not None else None),
                "matched_dist": f["nearest_dist_m"],
                "closest": closest, "closest_ll": closest_ll,
            })
            if f["lat"] is not None:
                bounds.append((f["lat"], f["lon"]))

        center = None
        if bounds:
            center = [sum(p[0] for p in bounds) / len(bounds),
                      sum(p[1] for p in bounds) / len(bounds)]
        return render_template(
            "drift_street.html",
            street=flags[0]["street_raw"], street_norm=street_norm,
            flagged=flagged, osm_nodes=list(osm_by_key.values()),
            st_status=(dict(st_status) if st_status else None),
            center=center,
        )

    @app.post("/drift/street/status")
    def drift_street_set_status():
        from datetime import datetime, timezone
        street_norm = request.form["street_norm"]
        status = request.form.get("status", "open")
        if status not in ("open", "fixed", "dismissed"):
            abort(400)
        note = request.form.get("note", "").strip()
        conn = _db.connect()
        try:
            conn.execute(
                """
                INSERT INTO drift_street_status (street_norm, status, note, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(street_norm) DO UPDATE SET
                    status = excluded.status, note = excluded.note,
                    updated_at = excluded.updated_at
                """,
                (street_norm, status, note,
                 datetime.now(timezone.utc).isoformat()),
            )
            audit.log(actor="operator", event_type="DRIFT_STREET_STATUS",
                      payload={"street_norm": street_norm, "status": status},
                      conn=conn)
        finally:
            conn.close()
        flash(f"Marked '{street_norm}' as {status}.")
        return redirect(url_for("drift_street", s=street_norm))

    # ---- Run for All (background worker) ----

    @app.get("/api/run_for_all/status")
    def run_for_all_status():
        running, pid = run_for_all.is_running(cfg)
        status = run_for_all.read_status(cfg)
        return jsonify({"running": running, "pid": pid, "status": status,
                        "uploaded": _uploaded_tile_ids(cfg)})

    @app.post("/map/run_all")
    def run_for_all_start():
        running, pid = run_for_all.is_running(cfg)
        if running:
            flash(f"Run for All is already running (pid {pid}).")
            return redirect(url_for("tiles_map"))
        snap = source_db.latest_snapshot_info()
        if snap and snap.get("is_stale"):
            flash("Source snapshot is stale; refresh the source DB before Run for All.")
            return redirect(url_for("tiles_map"))
        if cfg.osm_source == "local":
            ext_status = osm_refresh.extract_status(cfg)
            if ext_status in ("missing", "stale"):
                flash(f"OSM extract is {ext_status}; refresh at /osm before Run for All.")
                return redirect(url_for("tiles_map"))
        try:
            workers = int(request.form.get("workers") or run_for_all.default_workers())
        except ValueError:
            workers = run_for_all.default_workers()
        max_workers = os.cpu_count() or 1
        workers = max(1, min(max_workers, workers))
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        args = [sys.executable, "-m", "t2.run_for_all", "--workers", str(workers)]
        with open(run_for_all.log_path(cfg), "wb") as log_file:
            popen_kwargs: dict = {
                "stdout": log_file,
                "stderr": subprocess.STDOUT,
                "stdin": subprocess.DEVNULL,
                "close_fds": True,
                "cwd": str(_config.ROOT),
            }
            if os.name == "nt":
                # CREATE_NO_WINDOW (not DETACHED_PROCESS): the parent keeps a
                # hidden console that multiprocessing workers inherit, so they
                # don't each pop up a new terminal window.
                popen_kwargs["creationflags"] = (
                    subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
                )
            else:
                popen_kwargs["start_new_session"] = True
            subprocess.Popen(args, **popen_kwargs)
        flash("Run for All started.")
        return redirect(url_for("tiles_map"))

    @app.post("/map/run_all/stop")
    def run_for_all_stop():
        running, pid = run_for_all.is_running(cfg)
        if running:
            run_for_all.kill_now(cfg)
        flipped = run_for_all.mark_cancelled_and_cleanup(cfg)
        if running:
            flash(f"Run for All stopped (pid {pid}). {flipped} in-flight tile(s) cancelled.")
        elif pid or flipped:
            flash(f"Run for All was not running. Cleaned up stale state ({flipped} tile(s) flipped to cancelled).")
        else:
            flash("Run for All is not running.")
        return redirect(url_for("tiles_map"))

    @app.post("/map/run_all/reset")
    def run_for_all_reset():
        running, _pid = run_for_all.is_running(cfg)
        if running:
            flash("Stop the worker before resetting state.")
            return redirect(url_for("tiles_map"))
        run_for_all.reset_state(cfg)
        flash("Run for All progress cleared. Runs and DB untouched.")
        return redirect(url_for("tiles_map"))

    def _tile_for_run(run: dict) -> tuple[dict | None, int | None, int]:
        """Resolve (tile, 1-based-index, total_tiles) for a run by rounded bbox."""
        tiles, _by_id, _meta = _load_tiles(cfg.data_dir / "tiles.json")
        if not tiles:
            return None, None, 0
        target = (
            round(run["bbox_min_lat"], 6), round(run["bbox_min_lon"], 6),
            round(run["bbox_max_lat"], 6), round(run["bbox_max_lon"], 6),
        )
        for i, t in enumerate(tiles):
            if tuple(t["bbox"]) == target:
                return t, i + 1, len(tiles)
        return None, None, len(tiles)

    @app.get("/runs/<int:run_id>")
    def run_view(run_id: int):
        run = _get_run(run_id)
        counts = pipeline.counts_by_stage(run_id)
        toggles = _get_toggles(run_id)
        upload_items = osm_export.items_for_view(run_id)
        # Before the import's wiki page exists, changeset_tags refuses (no
        # upload may go out without import_plan). The run page still has to
        # open: it says why there are no tags instead of failing with a 500.
        cs_tags: dict[str, str] = {}
        cs_tags_error = ""
        if counts.get("APPROVED", 0) or run.get("upload_status"):
            try:
                cs_tags = osm_export.changeset_tags(run_id)
            except ValueError as e:
                cs_tags_error = str(e)
        cs_tags_tsv = "\n".join(f"{k}\t{v}" for k, v in cs_tags.items())
        josm_url = _josm_import_endpoint(run_id, cs_tags) if cs_tags else ""
        # Absolute app path, not `_external`: static_export rewrites it to the
        # exported `assets/upload_run_<id>.osm`, and the page resolves whatever
        # it ends up as against its own location before handing it to JOSM.
        josm_osm_url = url_for("run_export_get", run_id=run_id) if cs_tags else ""
        tile, tile_index, tile_total = _tile_for_run(run)
        status = pipeline.stage_status(run_id)
        from datetime import datetime
        stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
        new_run_name = f"{tile['id']}-{stamp}" if tile else f"{run['name']}-rerun-{stamp}"
        missing_sample_every_nth = pipeline.get_check_param(
            run_id, "missing_sample", "every_nth", 50
        )
        return render_template("run.html", run=run, counts=counts, toggles=toggles,
                               unavailable=pipeline.unavailable_checks(),
                               registry=REGISTRY, tile=tile,
                               tile_index=tile_index, tile_total=tile_total,
                               status=status, stage_order=("ingest", "fetch", "conflate", "checks"),
                               ranges_count=candidates.count_ranges(run_id),
                               new_run_name=new_run_name,
                               missing_sample_every_nth=missing_sample_every_nth,
                               upload_items=upload_items, cs_tags=cs_tags,
                               cs_tags_tsv=cs_tags_tsv, josm_url=josm_url,
                               josm_osm_url=josm_osm_url, cs_tags_error=cs_tags_error)

    @app.get("/runs/<int:run_id>/neighbor")
    def run_neighbor(run_id: int):
        direction = request.args.get("dir")
        if direction not in ("prev", "next", "hardest", "easiest"):
            abort(400)
        conn = _db.connect()
        try:
            rows = conn.execute(
                "SELECT r.run_id, r.upload_status, r.bbox_min_lat, r.bbox_min_lon, r.bbox_max_lat, r.bbox_max_lon, "
                "  (SELECT COUNT(*) FROM candidates c WHERE c.run_id = r.run_id AND c.stage = 'REVIEW_PENDING') AS pending_count, "
                "  (SELECT COUNT(*) FROM candidates c WHERE c.run_id = r.run_id AND c.stage = 'APPROVED') AS approved_count "
                "FROM runs r ORDER BY r.created_at DESC, r.run_id DESC"
            ).fetchall()
        finally:
            conn.close()
        latest_by_bbox: dict[tuple, tuple[int, str | None, int, int]] = {}
        for r in rows:
            key = (
                round(r["bbox_min_lat"], 6), round(r["bbox_min_lon"], 6),
                round(r["bbox_max_lat"], 6), round(r["bbox_max_lon"], 6),
            )
            latest_by_bbox.setdefault(key, (r["run_id"], r["upload_status"], r["pending_count"], r["approved_count"]))
        if direction in ("hardest", "easiest"):
            # Easiest also takes a fully reviewed tile still waiting on upload:
            # zero left to review is the easiest there is.
            eligible = [(rid, pc) for rid, status, pc, ac in latest_by_bbox.values()
                        if status != "uploaded" and rid != run_id
                        and (pc > 0 or (direction == "easiest" and ac > 0))]
            if not eligible:
                return jsonify({"run_id": None})
            best = max(eligible, key=lambda x: x[1]) if direction == "hardest" else min(eligible, key=lambda x: x[1])
            return jsonify({"run_id": best[0]})
        run = _get_run(run_id)
        tiles, _by_id, _meta = _load_tiles(cfg.data_dir / "tiles.json")
        if not tiles:
            return jsonify({"run_id": None})
        target = (
            round(run["bbox_min_lat"], 6), round(run["bbox_min_lon"], 6),
            round(run["bbox_max_lat"], 6), round(run["bbox_max_lon"], 6),
        )
        cur_idx = next((i for i, t in enumerate(tiles) if tuple(t["bbox"]) == target), None)
        if cur_idx is None:
            return jsonify({"run_id": None})
        step = 1 if direction == "next" else -1
        i = cur_idx + step
        while 0 <= i < len(tiles):
            key = tuple(tiles[i]["bbox"])
            hit = latest_by_bbox.get(key)
            if hit is not None and hit[1] != "uploaded":
                return jsonify({"run_id": hit[0]})
            i += step
        return jsonify({"run_id": None})

    # ---- Stage triggers (HTMX) ----

    _STAGE_RUNNERS = {
        "ingest":   lambda rid: f"Ingested {pipeline.ingest_stage(rid)} candidates.",
        "fetch":    lambda rid: f"Fetched OSM snapshot: {pipeline.fetch_stage(rid)[:12]}",
        "conflate": lambda rid: f"Conflated: {pipeline.conflate_stage(rid)}",
        "checks":   lambda rid: f"Checks ran: {pipeline.run_checks(rid)}",
    }
    _STAGE_ORDER = ("ingest", "fetch", "conflate", "checks")

    def _render_pipeline(run_id: int, msg: str | None = None, error: str | None = None):
        conn = _db.connect()
        try:
            row = conn.execute("SELECT upload_status FROM runs WHERE run_id=?", (run_id,)).fetchone()
        finally:
            conn.close()
        return render_template(
            "_pipeline.html",
            run_id=run_id,
            msg=msg,
            error=error,
            counts=pipeline.counts_by_stage(run_id),
            status=pipeline.stage_status(run_id),
            stage_order=_STAGE_ORDER,
            ranges_count=candidates.count_ranges(run_id),
            upload_status=row["upload_status"] if row else None,
        )

    @app.post("/runs/<int:run_id>/stage/<stage>")
    def run_stage(run_id: int, stage: str):
        _abort_if_uploaded(run_id)
        if stage == "all":
            parts: list[str] = []
            for s in _STAGE_ORDER:
                try:
                    parts.append(_STAGE_RUNNERS[s](run_id))
                except Exception as exc:
                    return _render_pipeline(
                        run_id,
                        msg=" · ".join(parts) if parts else None,
                        error=f"{s}: {exc}",
                    )
            return _render_pipeline(run_id, msg=" · ".join(parts))
        runner = _STAGE_RUNNERS.get(stage)
        if runner is None:
            abort(400)
        try:
            msg = runner(run_id)
        except Exception as exc:
            return _render_pipeline(run_id, error=f"{stage}: {exc}")
        return _render_pipeline(run_id, msg=msg)

    @app.post("/runs/<int:run_id>/toggle/<check_id>")
    def run_toggle(run_id: int, check_id: str):
        _abort_if_uploaded(run_id)
        enabled = request.form.get("enabled", "0") == "1"
        try:
            pipeline.set_toggle(run_id, check_id, enabled)
        except ValueError as exc:
            # Enabling a check the city's [source_fields] cannot support. The
            # template renders no button for those, so only a hand-crafted
            # request lands here.
            abort(400, description=str(exc))
        toggles = _get_toggles(run_id)
        return render_template("_toggles.html", toggles=toggles,
                               unavailable=pipeline.unavailable_checks(),
                               registry=REGISTRY, run_id=run_id)

    @app.post("/runs/<int:run_id>/sample_rate")
    def run_sample_rate(run_id: int):
        _abort_if_uploaded(run_id)
        try:
            every_nth = int(request.form.get("every_nth", "50"))
        except ValueError:
            abort(400)
        if every_nth < 0:
            abort(400)
        pipeline.set_check_param(run_id, "missing_sample", "every_nth", every_nth)
        flash(f"Sample rate set: every {every_nth} MISSINGs flagged for spot-check.")
        return redirect(url_for("run_view", run_id=run_id))

    # ---- Review ----

    _REVIEW_STATUSES = ("OPEN", "APPROVED", "REJECTED", "DEFERRED")
    _REVIEW_VERDICTS = ("MATCH", "MATCH_FAR", "MATCH_LISTED", "MISSING", "SKIPPED")

    def _parse_csv_arg(name: str, allowed: tuple[str, ...]) -> tuple[str, ...]:
        raw = request.args.get(name)
        if raw is None:
            return ()
        return tuple(v for v in raw.split(",") if v in allowed)

    def _run_name(run_id: int) -> str | None:
        conn = _db.connect()
        try:
            row = conn.execute("SELECT name FROM runs WHERE run_id=?", (run_id,)).fetchone()
        finally:
            conn.close()
        return row["name"] if row else None

    def _queue_position(items, candidate_id: int) -> tuple[int | None, int]:
        for i, it in enumerate(items):
            if it["candidate_id"] == candidate_id:
                return i + 1, len(items)
        return None, len(items)

    @app.get("/runs/<int:run_id>/review")
    def review_page(run_id: int):
        raw = request.args.get("statuses")
        if raw is None:
            statuses = ("OPEN",)
        else:
            statuses = tuple(s for s in raw.split(",") if s in _REVIEW_STATUSES)
        include_auto = request.args.get("auto", "0") == "1"
        verdicts = _parse_csv_arg("verdicts", _REVIEW_VERDICTS)
        poi_ack = request.args.get("poi_ack", "0") == "1"
        postcode_from_poi = request.args.get("postcode_from_poi", "0") == "1"
        door_only = request.args.get("door_only", "0") == "1"
        all_reasons = review.available_reasons(run_id)
        reasons = _parse_csv_arg("reasons", tuple(all_reasons))
        items = review.queue(
            run_id,
            statuses=statuses,
            include_auto=include_auto,
            verdicts=verdicts,
            poi_ack=poi_ack,
            postcode_from_poi=postcode_from_poi,
            door_only=door_only,
            reasons=reasons,
            limit=500,
        )
        partial = request.args.get("partial") == "1"
        template = "_review_list.html" if partial else "review.html"
        tile_index = tile_total = None
        run_name = None
        if not partial:
            conn = _db.connect()
            try:
                run_row = conn.execute(
                    "SELECT name, bbox_min_lat, bbox_min_lon, bbox_max_lat, bbox_max_lon "
                    "FROM runs WHERE run_id=?",
                    (run_id,),
                ).fetchone()
            finally:
                conn.close()
            if run_row is not None:
                run_name = run_row["name"]
                _tile, tile_index, tile_total = _tile_for_run(dict(run_row))
        return render_template(
            template,
            run_id=run_id,
            items=items,
            active_statuses=set(statuses),
            active_verdicts=set(verdicts),
            include_auto=include_auto,
            poi_ack=poi_ack,
            postcode_from_poi=postcode_from_poi,
            door_only=door_only,
            all_statuses=_REVIEW_STATUSES,
            all_verdicts=_REVIEW_VERDICTS,
            all_reasons=all_reasons,
            active_reasons=set(reasons),
            selected_candidate_id=None,
            municipality_collisions=review.colliding_address_fulls(run_id),
            view="review",
            tile_index=tile_index,
            tile_total=tile_total,
            run_name=run_name,
        )

    def _review_detail_context(run_id: int, candidate_id: int):
        conn = _db.connect()
        try:
            row = conn.execute(
                """SELECT c.*, cf.verdict, cf.nearest_osm_id, cf.nearest_osm_type,
                          cf.nearest_dist_m, cf.matched_osm_tags_json, cf.matched_osm_geom_hint,
                          cf.matched_osm_lat, cf.matched_osm_lon,
                          cf.poi_osm_id, cf.poi_osm_type, cf.poi_tags_json,
                          cf.proposed_postcode,
                          cf.dup_sibling_candidate_id, cf.dup_sibling_dist_m
                   FROM candidates c LEFT JOIN conflation cf USING (run_id, candidate_id)
                   WHERE c.run_id=? AND c.candidate_id=?""",
                (run_id, candidate_id),
            ).fetchone()
            sibling_row = None
            if row and row["dup_sibling_candidate_id"]:
                sibling_row = conn.execute(
                    """SELECT c.lat, c.lon, c.address_full, c.housenumber, c.street_raw,
                              cf.verdict
                       FROM candidates c LEFT JOIN conflation cf USING (run_id, candidate_id)
                       WHERE c.run_id=? AND c.candidate_id=?""",
                    (run_id, row["dup_sibling_candidate_id"]),
                ).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        results = review.check_results_for(run_id, candidate_id)
        for r in results:
            try:
                r["details"] = json.loads(r["details_json"] or "{}")
            except Exception:
                r["details"] = {}
        neighbour_ids = []
        for r in results:
            if r["check_id"] == "city_duplicate":
                for n in r["details"].get("neighbors") or []:
                    nid = n.get("candidate_id")
                    if nid is not None:
                        neighbour_ids.append(nid)
        if neighbour_ids:
            conn = _db.connect()
            try:
                placeholders = ",".join("?" * len(neighbour_ids))
                rows = conn.execute(
                    f"""SELECT candidate_id, address_full, housenumber, street_raw
                        FROM candidates WHERE run_id=? AND candidate_id IN ({placeholders})""",
                    (run_id, *neighbour_ids),
                ).fetchall()
            finally:
                conn.close()
            addr_by_id = {
                nr["candidate_id"]: (
                    nr["address_full"]
                    or " ".join(p for p in (nr["housenumber"], nr["street_raw"]) if p)
                    or None
                )
                for nr in rows
            }
            for r in results:
                if r["check_id"] != "city_duplicate":
                    continue
                for n in r["details"].get("neighbors") or []:
                    n["address"] = addr_by_id.get(n.get("candidate_id"))

        cand = dict(row)
        if sibling_row is not None:
            cand["dup_sibling_lat"] = sibling_row["lat"]
            cand["dup_sibling_lon"] = sibling_row["lon"]
            cand["dup_sibling_address"] = (
                sibling_row["address_full"]
                or " ".join(
                    p for p in (sibling_row["housenumber"], sibling_row["street_raw"]) if p
                )
                or None
            )
            cand["dup_sibling_verdict"] = sibling_row["verdict"]
        try:
            osm_tags = json.loads(cand.get("matched_osm_tags_json") or "null")
        except Exception:
            osm_tags = None
        try:
            poi_tags = json.loads(cand.get("poi_tags_json") or "null")
        except Exception:
            poi_tags = None
        cand["poi_tags"] = poi_tags
        proposed = _proposed_tags(cand)
        # MISSING candidates have no matched element, so the "OSM has" column
        # would be empty. When nearby_street_mismatch flagged a nearby address
        # (same housenumber, different/absent street), compare against it so the
        # reviewer can eyeball the spelling variant side by side.
        nearby_osm = None
        if not osm_tags:
            for r in results:
                if r["check_id"] != "nearby_street_mismatch":
                    continue
                ms = r["details"].get("matches") or []
                if r.get("verdict") == "FLAG" and ms:
                    m = ms[0]  # check sorts matches nearest-first
                    osm_tags = {
                        "addr:housenumber": m.get("osm_housenumber")
                        or proposed.get("addr:housenumber", ""),
                        "addr:street": m.get("osm_street") or "",
                    }
                    nearby_osm = {
                        "osm_type": m.get("osm_type"),
                        "osm_id": m.get("osm_id"),
                        "dist_m": m.get("dist_m"),
                    }
                break
        diff_rows = tag_diff.compare_tags(proposed, osm_tags)
        geom = cand.get("matched_osm_geom_hint")
        if cand.get("nearest_osm_id") and geom:
            polygon_hint = " (polygon)" if geom.endswith("-polygon") else ""
            base_type = geom.split("-")[0]
            geom_label = f"{base_type} #{cand['nearest_osm_id']}{polygon_hint}"
        else:
            geom_label = None
        review_state = review.get_review_state(run_id, candidate_id)
        # The other candidates this civic group produced, across every run.
        # Doors scatter across tiles, so the per-run queue cannot show a
        # reviewer that this node is 1 of 12 at one address; this can.
        unit_group = (
            _unit_verdicts.group_candidates(cand["civic_key"]) if cand.get("civic_key") else []
        )
        return {
            "candidate": cand,
            "results": results,
            "run_id": run_id,
            "diff_rows": diff_rows,
            "geom_label": geom_label,
            "nearby_osm": nearby_osm,
            "review_state": review_state,
            "registry": REGISTRY,
            "unit_group": unit_group,
        }

    @app.get("/runs/<int:run_id>/review/<cand:candidate_id>")
    def review_detail(run_id: int, candidate_id: int):
        ctx = _review_detail_context(run_id, candidate_id)
        if ctx is None:
            abort(404)
        raw = request.args.get("statuses")
        if raw is None:
            statuses = ("OPEN",)
        else:
            statuses = tuple(s for s in raw.split(",") if s in _REVIEW_STATUSES)
        include_auto = request.args.get("auto", "0") == "1"
        verdicts = _parse_csv_arg("verdicts", _REVIEW_VERDICTS)
        poi_ack = request.args.get("poi_ack", "0") == "1"
        postcode_from_poi = request.args.get("postcode_from_poi", "0") == "1"
        door_only = request.args.get("door_only", "0") == "1"
        all_reasons = review.available_reasons(run_id)
        reasons = _parse_csv_arg("reasons", tuple(all_reasons))
        items = review.queue(
            run_id,
            statuses=statuses,
            include_auto=include_auto,
            verdicts=verdicts,
            poi_ack=poi_ack,
            postcode_from_poi=postcode_from_poi,
            door_only=door_only,
            reasons=reasons,
            limit=500,
        )
        selected_position, queue_total = _queue_position(items, candidate_id)
        if request.headers.get("HX-Request"):
            return render_template(
                "_review_detail.html", view="review", **ctx
            ) + render_template(
                "_review_header_oob.html",
                run_id=run_id,
                candidate=ctx["candidate"],
                selected_position=selected_position,
                queue_total=queue_total,
            )
        return render_template(
            "review.html",
            items=items,
            active_statuses=set(statuses),
            active_verdicts=set(verdicts),
            include_auto=include_auto,
            poi_ack=poi_ack,
            postcode_from_poi=postcode_from_poi,
            door_only=door_only,
            all_statuses=_REVIEW_STATUSES,
            all_verdicts=_REVIEW_VERDICTS,
            all_reasons=all_reasons,
            active_reasons=set(reasons),
            selected_candidate=True,
            selected_candidate_id=candidate_id,
            municipality_collisions=review.colliding_address_fulls(run_id),
            view="review",
            run_name=_run_name(run_id),
            selected_position=selected_position,
            queue_total=queue_total,
            **ctx,
        )

    @app.post("/runs/<int:run_id>/review/<cand:candidate_id>")
    def review_resolve(run_id: int, candidate_id: int):
        _abort_if_uploaded(run_id)
        status = request.form["status"]
        note = request.form.get("note") or None
        review.resolve(run_id, candidate_id, status, actor="operator", note=note)
        return "", 204

    # ~3 km at Toronto latitude — guards against unbounded zoom-out queries.
    _MAX_BBOX_SPAN_DEG = 0.03
    _SIBLING_LIMIT = 500

    @app.get("/runs/<int:run_id>/siblings")
    def review_siblings(run_id: int):
        raw = request.args.get("bbox") or ""
        try:
            parts = [float(x) for x in raw.split(",")]
        except ValueError:
            abort(400)
        if len(parts) != 4:
            abort(400)
        min_lat, min_lon, max_lat, max_lon = parts
        if min_lat >= max_lat or min_lon >= max_lon:
            abort(400)
        if (max_lat - min_lat) > _MAX_BBOX_SPAN_DEG or (max_lon - min_lon) > _MAX_BBOX_SPAN_DEG:
            cy = (min_lat + max_lat) / 2
            cx = (min_lon + max_lon) / 2
            half = _MAX_BBOX_SPAN_DEG / 2
            min_lat, max_lat = cy - half, cy + half
            min_lon, max_lon = cx - half, cx + half

        # A synthetic id (syn:<sha1>) used to fail int() and fall back to 0:
        # the focus candidate came back as its own sibling and its matched
        # OSM element was no longer left out.
        focus_id = parse_candidate_id(request.args.get("focus")) or 0

        conn = _db.connect()
        try:
            focus_match = None
            if focus_id:
                focus_match = conn.execute(
                    "SELECT nearest_osm_type, nearest_osm_id FROM conflation "
                    "WHERE run_id=? AND candidate_id=?",
                    (run_id, focus_id),
                ).fetchone()
            rows = conn.execute(
                """SELECT c.candidate_id, c.lat, c.lon, c.address_full, c.housenumber,
                          c.street_raw, c.address_class, c.stage, c.unit, c.flats,
                          cf.verdict, cf.nearest_osm_id, cf.nearest_osm_type,
                          r.status AS review_status
                   FROM candidates c
                   LEFT JOIN conflation cf USING (run_id, candidate_id)
                   LEFT JOIN review_items r USING (run_id, candidate_id)
                   WHERE c.run_id = ?
                     AND c.lat BETWEEN ? AND ?
                     AND c.lon BETWEEN ? AND ?
                     AND c.candidate_id != ?
                   LIMIT ?""",
                (run_id, min_lat, max_lat, min_lon, max_lon, focus_id, _SIBLING_LIMIT),
            ).fetchall()
        finally:
            conn.close()

        candidates_out = []
        for row in rows:
            d = dict(row)
            candidates_out.append({
                "candidate_id": d["candidate_id"],
                "lat": d["lat"],
                "lon": d["lon"],
                "address": d["address_full"],
                "housenumber": d["housenumber"],
                "street": d["street_raw"],
                "address_class": d["address_class"],
                "stage": d["stage"],
                "unit": d["unit"],
                "flats": d["flats"],
                "verdict": d["verdict"],
                "review_status": d["review_status"],
                "nearest_osm_type": d["nearest_osm_type"],
                "nearest_osm_id": d["nearest_osm_id"],
            })

        excluded: tuple[str, int] | None = None
        if focus_match and focus_match["nearest_osm_id"]:
            excluded = (focus_match["nearest_osm_type"], focus_match["nearest_osm_id"])

        osm_path = cfg.data_dir / f"osm_current_run{run_id}.json"
        elements, interp_node_ids = _load_osm_for_run(osm_path)
        # include_interp=<street_norm> opts the response into addr:interpolation
        # ways whose normalized street matches and whose bounding box intersects
        # the map bbox — used by the ranges view to overlay interp geometry.
        interp_street = (request.args.get("include_interp") or "").strip()
        osm_out: list[dict] = []
        for el in elements:
            if el.get("type") == "node" and el.get("id") in interp_node_ids:
                continue
            lat, lon = _osm_element_latlon(el)
            if lat is None or lon is None:
                continue
            if not (min_lat <= lat <= max_lat and min_lon <= lon <= max_lon):
                continue
            tags = el.get("tags") or {}
            hn = tags.get("addr:housenumber")
            if not hn:
                continue
            if excluded and el.get("type") == excluded[0] and el.get("id") == excluded[1]:
                continue
            is_poi = _is_poi_node(el)
            poi_tag = None
            if is_poi:
                for key in POI_TAG_KEYS:
                    if key in tags:
                        poi_tag = f"{key}={tags[key]}"
                        break
            osm_out.append({
                "type": el.get("type"),
                "id": el.get("id"),
                "lat": lat,
                "lon": lon,
                "housenumber": hn,
                "street": tags.get("addr:street"),
                "unit": tags.get("addr:unit"),
                "flats": tags.get("addr:flats"),
                "floor": tags.get("addr:floor"),
                "postcode": tags.get("addr:postcode"),
                "name": tags.get("name"),
                "kind": "poi" if is_poi else "address",
                "poi_tag": poi_tag,
            })
            if len(osm_out) >= _SIBLING_LIMIT:
                break

        interp_out: list[dict] = []
        if interp_street:
            node_index = {
                el["id"]: el for el in elements
                if el.get("type") == "node" and el.get("id") is not None
            }
            for el in elements:
                if el.get("type") != "way":
                    continue
                tags = el.get("tags") or {}
                if "addr:interpolation" not in tags:
                    continue
                b = el.get("bounds") or {}
                if not b:
                    continue
                if not (
                    b.get("minlat", 90) <= max_lat
                    and b.get("maxlat", -90) >= min_lat
                    and b.get("minlon", 180) <= max_lon
                    and b.get("maxlon", -180) >= min_lon
                ):
                    continue
                node_ids = el.get("nodes") or []
                ep_ids = node_ids[:1] + node_ids[-1:] if len(node_ids) >= 2 else list(node_ids)
                endpoints: list[dict] = []
                line: list[list[float]] = []
                endpoint_streets: list[str] = []
                for nid in ep_ids:
                    n = node_index.get(nid)
                    if not n:
                        continue
                    nlat, nlon = n.get("lat"), n.get("lon")
                    if nlat is None or nlon is None:
                        continue
                    ntags = n.get("tags") or {}
                    endpoints.append({
                        "id": nid,
                        "lat": nlat,
                        "lon": nlon,
                        "housenumber": ntags.get("addr:housenumber"),
                    })
                    line.append([nlat, nlon])
                    if ntags.get("addr:street"):
                        endpoint_streets.append(ntags["addr:street"])
                # addr:interpolation ways usually carry no addr:street themselves —
                # the street tag lives on the endpoint nodes. Match either source.
                street_label = tags.get("addr:street") or (endpoint_streets[0] if endpoint_streets else None)
                candidates_for_match = [tags.get("addr:street")] + endpoint_streets
                if not any(normalize_street(s) == interp_street for s in candidates_for_match if s):
                    continue
                interp_out.append({
                    "id": el.get("id"),
                    "interpolation": tags.get("addr:interpolation"),
                    "street": street_label,
                    "endpoints": endpoints,
                    "line": line,
                })

        return jsonify({
            "candidates": candidates_out,
            "osm": osm_out,
            "interp_ways": interp_out,
        })

    # ---- Approved / Skipped lists ----

    def _approved_list_context(run_id: int) -> dict:
        verdicts = _parse_csv_arg("verdicts", _REVIEW_VERDICTS)
        poi_ack = request.args.get("poi_ack", "0") == "1"
        postcode_from_poi = request.args.get("postcode_from_poi", "0") == "1"
        door_only = request.args.get("door_only", "0") == "1"
        extra_where, extra_params = review._poi_where(poi_ack, postcode_from_poi, verdicts, door_only)
        and_extra = (" AND " + extra_where) if extra_where else ""
        conn = _db.connect()
        try:
            rows = conn.execute(
                f"""
                SELECT c.candidate_id, c.address_full, c.housenumber, c.street_raw,
                       c.lat, c.lon, c.stage_updated_at, c.address_class, c.municipality_name,
                       cf.verdict, cf.nearest_osm_id, cf.nearest_osm_type, cf.nearest_dist_m,
                       cf.poi_osm_id, cf.proposed_postcode, c.postcode,
                       r.status AS review_status, r.prior_auto_approved
                FROM candidates c
                LEFT JOIN conflation cf USING (run_id, candidate_id)
                LEFT JOIN review_items r USING (run_id, candidate_id)
                WHERE c.run_id = ? AND c.stage = 'APPROVED'{and_extra}
                ORDER BY c.stage_updated_at DESC
                """,
                (run_id, *extra_params),
            ).fetchall()
        finally:
            conn.close()
        return {
            "run_id": run_id,
            "items": [dict(r) for r in rows],
            "active_verdicts": set(verdicts),
            "poi_ack": poi_ack,
            "postcode_from_poi": postcode_from_poi,
            "door_only": door_only,
            "all_verdicts": _REVIEW_VERDICTS,
            "municipality_collisions": review.colliding_address_fulls(run_id),
            "view": "approved",
        }

    def _skipped_list_context(run_id: int) -> dict:
        verdicts = _parse_csv_arg("verdicts", _REVIEW_VERDICTS)
        poi_ack = request.args.get("poi_ack", "0") == "1"
        postcode_from_poi = request.args.get("postcode_from_poi", "0") == "1"
        door_only = request.args.get("door_only", "0") == "1"
        extra_where, extra_params = review._poi_where(poi_ack, postcode_from_poi, verdicts, door_only)
        and_extra = (" AND " + extra_where) if extra_where else ""
        conn = _db.connect()
        try:
            rows = conn.execute(
                f"""
                SELECT c.candidate_id, c.address_full, c.housenumber, c.street_raw,
                       c.lat, c.lon, c.lo_num, c.hi_num, c.stage_updated_at, c.address_class,
                       c.municipality_name,
                       cf.verdict, cf.nearest_osm_id, cf.nearest_osm_type, cf.nearest_dist_m,
                       cf.poi_osm_id, cf.proposed_postcode,
                       cf.dup_sibling_candidate_id, cf.dup_sibling_dist_m, c.postcode,
                       r.status AS review_status
                FROM candidates c
                LEFT JOIN conflation cf USING (run_id, candidate_id)
                LEFT JOIN review_items r USING (run_id, candidate_id)
                WHERE c.run_id = ? AND c.stage = 'SKIPPED'{and_extra}
                ORDER BY c.stage_updated_at DESC
                """,
                (run_id, *extra_params),
            ).fetchall()
        finally:
            conn.close()
        return {
            "run_id": run_id,
            "items": [dict(r) for r in rows],
            "active_verdicts": set(verdicts),
            "poi_ack": poi_ack,
            "postcode_from_poi": postcode_from_poi,
            "door_only": door_only,
            "all_verdicts": _REVIEW_VERDICTS,
            "municipality_collisions": review.colliding_address_fulls(run_id),
            "view": "skipped",
        }

    @app.get("/runs/<int:run_id>/approved")
    def approved_page(run_id: int):
        ctx = _approved_list_context(run_id)
        partial = request.args.get("partial") == "1"
        template = "_approved_list.html" if partial else "approved.html"
        return render_template(template, **ctx)

    @app.get("/runs/<int:run_id>/approved/<cand:candidate_id>")
    def approved_detail(run_id: int, candidate_id: int):
        detail_ctx = _review_detail_context(run_id, candidate_id)
        if detail_ctx is None:
            abort(404)
        if request.headers.get("HX-Request"):
            return render_template("_review_detail.html", view="approved", **detail_ctx)
        list_ctx = _approved_list_context(run_id)
        return render_template(
            "approved.html",
            selected_candidate=True,
            selected_candidate_id=candidate_id,
            **list_ctx,
            **{k: v for k, v in detail_ctx.items() if k != "run_id"},
        )

    @app.get("/runs/<int:run_id>/skipped")
    def skipped_page(run_id: int):
        ctx = _skipped_list_context(run_id)
        partial = request.args.get("partial") == "1"
        template = "_skipped_list.html" if partial else "skipped.html"
        return render_template(template, **ctx)

    @app.get("/runs/<int:run_id>/skipped/<cand:candidate_id>")
    def skipped_detail(run_id: int, candidate_id: int):
        detail_ctx = _review_detail_context(run_id, candidate_id)
        if detail_ctx is None:
            abort(404)
        if request.headers.get("HX-Request"):
            return render_template("_review_detail.html", view="skipped", **detail_ctx)
        list_ctx = _skipped_list_context(run_id)
        return render_template(
            "skipped.html",
            selected_candidate=True,
            selected_candidate_id=candidate_id,
            **list_ctx,
            **{k: v for k, v in detail_ctx.items() if k != "run_id"},
        )

    # ---- Ranges (read-only view of address-range candidates) ----

    _RANGE_COVERAGE_CATS = _ranges.CATEGORIES

    def _ranges_list_context(run_id: int) -> dict:
        raw = request.args.get("coverage")
        if raw is None:
            # Default: hide fully-covered ranges (they're the uninteresting case).
            active_cats: tuple[str, ...] = ("uncovered", "partial", "unknown")
        else:
            active_cats = tuple(c for c in raw.split(",") if c in _RANGE_COVERAGE_CATS)

        def _fetch():
            conn = _db.connect()
            try:
                return conn.execute(
                    """
                    SELECT candidate_id, address_full, housenumber, street_raw, street_norm,
                           lat, lon, lo_num, lo_num_suf, hi_num, hi_num_suf,
                           address_class, municipality_name, stage_updated_at,
                           range_coverage_cat, range_parity_present, range_parity_total
                    FROM candidates
                    WHERE run_id = ?
                      AND stage = 'SKIPPED'
                      AND lo_num IS NOT NULL AND hi_num IS NOT NULL
                      AND lo_num != hi_num
                    ORDER BY stage_updated_at DESC
                    """,
                    (run_id,),
                ).fetchall()
            finally:
                conn.close()

        rows = _fetch()
        # Lazy backfill for runs that predate the range_coverage cache columns.
        if rows and any(r["range_coverage_cat"] is None for r in rows):
            _ranges.compute_for_run(run_id)
            rows = _fetch()

        items: list[dict] = []
        counts = {c: 0 for c in _RANGE_COVERAGE_CATS}
        for r in rows:
            d = dict(r)
            cat = d["range_coverage_cat"] or "unknown"
            d["coverage_cat"] = cat
            d["parity_present_count"] = d["range_parity_present"] or 0
            d["parity_total"] = d["range_parity_total"] or 0
            counts[cat] += 1
            if cat in active_cats:
                items.append(d)
        return {
            "run_id": run_id,
            "items": items,
            "counts": counts,
            "active_cats": set(active_cats),
            "all_cats": _RANGE_COVERAGE_CATS,
            "view": "ranges",
        }

    @app.get("/runs/<int:run_id>/ranges")
    def ranges_page(run_id: int):
        ctx = _ranges_list_context(run_id)
        partial = request.args.get("partial") == "1"
        template = "_ranges_list.html" if partial else "ranges.html"
        return render_template(template, **ctx)

    def _ranges_detail_context(run_id: int, candidate_id: int) -> dict | None:
        conn = _db.connect()
        try:
            row = conn.execute(
                """SELECT candidate_id, address_full, housenumber, street_raw,
                          street_norm, lat, lon, lo_num, lo_num_suf, hi_num, hi_num_suf,
                          address_class, municipality_name, stage
                   FROM candidates
                   WHERE run_id=? AND candidate_id=?""",
                (run_id, candidate_id),
            ).fetchone()
            run_row = conn.execute(
                "SELECT source_snapshot_id FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        cand = dict(row)
        snap_id = int(run_row["source_snapshot_id"]) if run_row and run_row["source_snapshot_id"] else None
        coverage = _ranges.coverage(cand, snap_id)
        return {"run_id": run_id, "candidate": cand, "coverage": coverage}

    @app.get("/runs/<int:run_id>/ranges/<cand:candidate_id>")
    def ranges_detail(run_id: int, candidate_id: int):
        detail_ctx = _ranges_detail_context(run_id, candidate_id)
        if detail_ctx is None:
            abort(404)
        if request.headers.get("HX-Request"):
            return render_template("_ranges_detail.html", **detail_ctx)
        list_ctx = _ranges_list_context(run_id)
        return render_template(
            "ranges.html",
            selected_candidate=True,
            selected_candidate_id=candidate_id,
            **list_ctx,
            **{k: v for k, v in detail_ctx.items() if k != "run_id"},
        )

    # ---- Upload (per run) ----

    def _send_run_osm(run_id: int, as_attachment: bool):
        path = osm_export.write_xml(run_id)
        return send_file(
            path,
            mimetype="application/xml",
            as_attachment=as_attachment,
            download_name=path.name,
        )

    @app.post("/runs/<int:run_id>/export")
    def run_export(run_id: int):
        return _send_run_osm(run_id, as_attachment=True)

    @app.get("/runs/<int:run_id>/export.osm")
    def run_export_get(run_id: int):
        # Inline (not as_attachment) so JOSM Remote Control fetches the body
        # directly rather than receiving a download header it doesn't need.
        return _send_run_osm(run_id, as_attachment=False)

    @app.post("/runs/<int:run_id>/upload")
    def run_upload(run_id: int):
        try:
            osm_client.upload(run_id)
            flash(f"Uploaded run {run_id}.")
        except osm_client.OsmAuthError as e:
            flash(f"Not authorized: {e}. Visit /oauth to set up.")
        except Exception as e:
            flash(f"Upload failed: {e}")
        return redirect(url_for("run_view", run_id=run_id))

    @app.post("/runs/<int:run_id>/mark_uploaded")
    def run_mark_uploaded(run_id: int):
        """Operator confirms they uploaded via JOSM externally."""
        try:
            osm_client.mark_uploaded_externally(run_id)
            flash(f"Run {run_id} marked as uploaded (JOSM).")
        except Exception as e:
            flash(f"Could not mark uploaded: {e}")
        return redirect(url_for("run_view", run_id=run_id))

    # ---- Audit ----

    @app.get("/runs/<int:run_id>/audit")
    def audit_page(run_id: int):
        event_type = request.args.get("type") or None
        conn = _db.connect()
        try:
            if event_type:
                rows = conn.execute(
                    "SELECT * FROM events WHERE run_id=? AND event_type=? ORDER BY event_id DESC LIMIT 500",
                    (run_id, event_type),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events WHERE run_id=? ORDER BY event_id DESC LIMIT 500",
                    (run_id,),
                ).fetchall()
        finally:
            conn.close()
        events = [dict(r) for r in rows]
        for e in events:
            try:
                e["payload"] = json.loads(e["payload_json"] or "{}")
            except Exception:
                e["payload"] = {}
        return render_template("audit.html", run_id=run_id, events=events, event_type=event_type)

    # ---- Wrap-up stats ----

    @app.get("/stats")
    def stats_view():
        """The campaign one-pager. Read-only and cheap enough to re-render on
        every hit — the heaviest query is a grouped count over candidates."""
        tiles, _by_id, _meta = _load_tiles(cfg.data_dir / "tiles.json")
        conn = _db.connect()
        try:
            s = _campaign_stats.collect(
                conn, tiles, session_gap_minutes=cfg.stats.session_gap_minutes
            )
        finally:
            conn.close()
        return render_template(
            "stats.html", s=s, theme=cfg.stats, city=cfg.city_name,
            area_label=_area_label(cfg),
        )

    # ---- Data stats ----

    @app.get("/data")
    def data_view():
        stats = _collect_data_stats(cfg)
        return render_template("data.html", stats=stats)

    # ---- Streets (global source vs OSM) ----

    @app.get("/streets")
    def streets_view():
        data = _streets.read(cfg)
        return render_template("streets.html", data=data)

    @app.post("/streets/regenerate")
    def streets_regenerate():
        try:
            _streets.regenerate(cfg)
            flash("Streets analysis regenerated.")
        except Exception as exc:
            flash(f"Regenerate failed: {exc}")
        return redirect(url_for("streets_view"))

    # ---- Local OSM extract ----

    @app.get("/osm")
    def osm_view():
        meta = osm_refresh.read_meta(cfg)
        running, pid = osm_refresh.is_refresh_running(cfg)
        status = osm_refresh.extract_status(cfg)
        log_tail = osm_refresh.tail_log(cfg, lines=30)
        pbf, pbf_note = osm_store.city_pbf(cfg, meta) if meta else (None, None)
        return render_template(
            "osm.html",
            cfg=cfg,
            meta=meta,
            pbf=pbf,
            pbf_note=pbf_note,
            running=running,
            pid=pid,
            status=status,
            log_tail=log_tail,
        )

    @app.get("/source/multi")
    def source_multi_view():
        stats = _source_multi.collect()
        return render_template("source_multi.html", stats=stats)

    @app.get("/units/shapes")
    def unit_shapes_view():
        # Only per-door-or-collapse has a shape to decide. Under every other
        # policy units are collapsed by SQL before a candidate exists, so the
        # page would describe a decision nobody is making -- 404 rather than an
        # empty table, which would read as "no multi-unit addresses here".
        if not source_db.PER_DOOR:
            abort(404, description=(
                "The unit-shape review exists only under [units] policy = "
                '"per-door-or-collapse".'
            ))
        data = _unit_shapes.collect()
        view = _shape_view_args(request.args)
        rows = _unit_shapes.select(data["rows"], **{k: view[k] for k in ("shape", "osm", "sort")})
        # A candidate's back-link names its group; land on that row even if
        # the filters would have hidden it.
        focus = data["by_key"].get(request.args.get("focus", ""))
        if focus is not None and focus["key"] not in {r["key"] for r in rows}:
            view.update(shape="", osm="")
            rows = _unit_shapes.select(data["rows"], sort=view["sort"])
        return render_template(
            "unit_shapes.html",
            data=data,
            rows=rows,
            active_shape=view["shape"],
            view=view,
            view_counts=_unit_shapes.shape_counts(data["rows"], view["osm"]),
            shapes=_unit_shapes.SHAPES,
            osm_filters=_unit_shapes.OSM_FILTERS,
            sorts=_unit_shapes.SORTS,
            choices=_unit_shapes.CHOICES,
            focus=focus,
        )

    def _shape_view_args(args) -> dict:
        """The page's view state -- shape tile, OSM filter, sort, table or
        review queue -- read from a query string or the verdict form, with
        anything unknown dropped. The verdict form carries it back so the row
        it returns is drawn the way the page around it is."""
        shape = args.get("shape", "")
        osm = args.get("osm", "")
        sort = args.get("sort", "")
        mode = args.get("mode", "")
        return {
            "shape": shape if shape in dict(_unit_shapes.SHAPES) else "",
            "osm": osm if osm in dict(_unit_shapes.OSM_FILTERS) else "",
            "sort": sort if sort in dict(_unit_shapes.SORTS) else "",
            "mode": mode if mode == "queue" else "",
        }

    @app.post("/units/shapes/verdict")
    def unit_shapes_verdict():
        """One chip click: record the operator's verdict on one civic group
        and hand back that row, plus the count tiles out-of-band. A frozen
        group re-renders as frozen instead of silently keeping the old value.
        """
        if not source_db.PER_DOOR:
            abort(404)
        key = request.form.get("civic_key", "")
        choice = request.form.get("choice", "")
        if choice not in ("rule", *_unit_verdicts.VERDICTS):
            abort(400, description=f"unknown verdict {choice!r}")
        view = _shape_view_args(request.form)
        refused = False
        try:
            row = _unit_shapes.decide(key, choice, request.form.get("note"))
        except KeyError:
            abort(404, description="no such civic group")
        except _unit_verdicts.Frozen:
            refused = True
            row = _unit_shapes.collect()["by_key"][key]
        # In the review queue only the verdict block is swapped: re-drawing
        # the whole card would throw away the map the reviewer is looking at.
        partial = "_unit_shape_decide.html" if view["mode"] == "queue" else "_unit_shape_row.html"
        data = _unit_shapes.collect()
        return render_template(
            partial, r=row, choices=_unit_shapes.CHOICES,
            active_shape=view["shape"], view=view, refused=refused,
        ) + render_template(
            "_unit_shape_tiles.html", data=data,
            view_counts=_unit_shapes.shape_counts(data["rows"], view["osm"]),
            active_shape=view["shape"], view=view, shapes=_unit_shapes.SHAPES, oob=True,
        )

    @app.get("/source/multi/partials")
    def source_multi_partials_view():
        try:
            few_threshold = max(0, int(request.args.get("few_threshold", "2")))
        except ValueError:
            few_threshold = 2
        stats = _source_multi.collect()
        partials = [
            r for r in stats["ranges"]
            if r["osm_hits"] > 0 and r["missing_count"] > 0
        ]
        few = [r for r in partials if r["missing_count"] <= few_threshold]
        many = [r for r in partials if r["missing_count"] > few_threshold]
        few.sort(key=lambda r: (r["missing_count"], r["linear_name_full"], r["lo_num"]))
        many.sort(key=lambda r: (-r["missing_count"], r["linear_name_full"], r["lo_num"]))
        return render_template(
            "source_multi_partials.html",
            stats=stats,
            partials_total=len(partials),
            few=few,
            many=many,
            few_threshold=few_threshold,
        )

    @app.get("/osm/orphans")
    def osm_orphans_view():
        data = _reverse_sweep.collect()
        return render_template("osm_orphans.html", data=data)

    @app.get("/osm/orphans/export.csv")
    def osm_orphans_export():
        data = _reverse_sweep.collect()
        if data.get("missing_extract"):
            abort(404, description="OSM extract not built yet; run osm_refresh first.")
        out_path = cfg.data_dir / "osm_orphans.csv"
        _reverse_sweep.write_csv(out_path, data)
        return send_file(
            out_path,
            mimetype="text/csv",
            as_attachment=True,
            download_name="osm_orphans.csv",
        )

    # ---- Monthly maintenance (additions + retirements since watermark) ----

    @app.get("/maintenance")
    def maintenance_view():
        delta = _maintenance.compute_delta()
        history = _maintenance.history()
        # The page focuses one maintenance run (monthly or catch-up): ?run_id=,
        # else the newest. Additions + retirements are scoped to its window.
        req_id = request.args.get("run_id", type=int)
        focused = None
        if req_id is not None:
            focused = next((h for h in history if h["run_id"] == req_id), None)
        if focused is None and history:
            focused = history[0]
        run = _maintenance.get_run(focused["run_id"]) if focused else None
        stage_counts = candidates.count_by_stage(run["run_id"]) if run else {}
        # Retirements are loaded lazily by the page via the fragment route below
        # — analyze() hits the live OSM API per element, so computing them inline
        # here is what made this page slow to open.
        # Prepare button is gated on the *monthly* run for the latest snapshot.
        monthly_run = _maintenance.find_run(delta["latest_snapshot"])
        return render_template(
            "maintenance.html",
            delta=delta,
            run=run,
            focused=focused,
            monthly_run=monthly_run,
            stage_counts=stage_counts,
            baseline=_maintenance.import_baseline(),
            history=history,
            snapshot=_maintenance.snapshot_status(),
            # Cheap: a stat and a config read, no network. The fetch itself is
            # the async fragment below, so this row costs the page nothing.
            wiki_tracked=bool(
                _wiki_sync.local_proposal() and _config.load().export_import_plan
            ),
            watermark_behind=bool(run and run["upload_status"] == "uploaded"
                                  and delta["watermark"] < delta["latest_snapshot"]),
        )

    @app.get("/maintenance/wiki")
    def maintenance_wiki_fragment():
        """Is the published proposal the one in the checkout? Loaded async by
        the maintenance page because it is a network fetch of a third-party
        wiki and the page render is 0.28s cold.

        Warns, never blocks — `t2/wiki_sync.py` records why this is not the
        gate its neighbour (the published DB snapshot) is."""
        return render_template(
            "_maintenance_wiki.html", wiki=_wiki_sync.status()
        )

    @app.get("/maintenance/<int:run_id>/retirements")
    def maintenance_retirements(run_id: int):
        """Retirement-provenance fragment, loaded async by the maintenance page.
        Kept off the main view because analyze() hits the live OSM API per
        element (see maintenance_view)."""
        if not _maintenance.get_run(run_id):
            abort(404)
        retire = None
        retire_error = None
        try:
            retire = _maintenance.retirements(run_id)
        except Exception as exc:  # OSM API / Overpass hiccup — card still renders
            retire_error = f"{type(exc).__name__}: {exc}"
        return render_template(
            "_maintenance_retirements.html", retire=retire, retire_error=retire_error
        )

    @app.get("/maintenance/<int:run_id>/report")
    def maintenance_report_fragment(run_id: int):
        """Closing-report fragment, loaded async like the retirements one.

        Kept off the main render for the same reason: the report needs the run
        history, and each maintenance run's window costs a full scan of the
        source feed. Retirement provenance is left out here — the retirements
        card fetches that itself."""
        run = _maintenance.get_run(run_id)
        if not run:
            abort(404)
        history = _maintenance.history()
        focused = next((h for h in history if h["run_id"] == run_id), None)
        report = _maintenance_report.report(
            run_id,
            include_retirements=False,
            history=history,
            feed_counts=(
                (focused["new_count"], focused["retired_count"]) if focused else None
            ),
        )
        renders = {
            fmt: _maintenance_report.render(report, fmt)
            for fmt in ("text", "wiki", "wikitable", "markdown")
        }
        return render_template(
            "_maintenance_report.html", run=run, report=report, renders=renders
        )

    @app.post("/maintenance/prepare")
    def maintenance_prepare():
        try:
            res = _maintenance.prepare()
        except Exception as exc:
            flash(f"Prepare failed: {type(exc).__name__}: {exc}")
            return redirect(url_for("maintenance_view"))
        flash(
            f"Prepared run {res['run_name']}: ingested {res['inserted']} addition(s) — "
            f"{res['stage_counts'].get('APPROVED', 0)} auto-approved, "
            f"{res['stage_counts'].get('REVIEW_PENDING', 0)} to review."
        )
        return redirect(url_for("maintenance_view"))

    @app.post("/maintenance/<int:run_id>/close")
    def maintenance_close(run_id: int):
        """Declare the month done: advance the watermark to the snapshot this
        run processed and record what was done about its retirements.

        Replaces the bare "advance watermark" button, which advanced to
        whatever snapshot was *latest at click time*. Closing a day after the
        run would have pushed the watermark past snapshots the run never saw,
        hiding those addresses from every later month — the #45-vs-#52 gap that
        cost 31 of them once already."""
        force = request.form.get("force") == "1"
        note = request.form.get("retirements_note", "")
        try:
            res = _maintenance.close_month(
                run_id, retirements_note=note, force=force
            )
        except _maintenance.SnapshotUnpublished as exc:
            flash(f"Month not closed. {exc}")
            return redirect(url_for("maintenance_view", run_id=run_id))
        except _maintenance.MonthNotFinished as exc:
            flash(f"Month not closed. {exc}")
            return redirect(url_for("maintenance_view", run_id=run_id))
        where = (f"Watermark was already at #{res['watermark']}."
                 if res["already_advanced"] else
                 f"Watermark advanced to snapshot #{res['advanced_to']}."
                 + (" Publish gate overridden." if force else ""))
        stats = res.get("retirement_stats")
        outcome = (
            f" Retirements: {stats.get('deleted', 0)} deleted, "
            f"{stats.get('safe', 0)} left in place, "
            f"{stats.get('caution', 0)} community-touched."
            if stats else
            f" Retirement outcome could not be read from OSM "
            f"({res.get('retirement_stats_error')}) — the month is closed "
            f"without it."
        )
        flash(f"{res['run_name']} closed. {where}{outcome} "
              "What it still owes is listed under Closing report.")
        return redirect(url_for("maintenance_view", run_id=run_id))

    @app.post("/maintenance/<int:run_id>/reopen")
    def maintenance_reopen(run_id: int):
        """Undo a close: rewind the watermark to the month's start and drop its
        close record. Only the month the watermark sits on can be reopened."""
        try:
            res = _maintenance.reopen_month(run_id)
        except _maintenance.MonthNotReopenable as exc:
            flash(f"Month not reopened. {exc}")
            return redirect(url_for("maintenance_view", run_id=run_id))
        flash(f"{res['run_name']} reopened — watermark back to #{res['watermark']} "
              f"from #{res['was']}. Its close record and retirement outcome are "
              "cleared; closing again re-reads them.")
        return redirect(url_for("maintenance_view", run_id=run_id))

    @app.get("/osm/multi")
    def osm_multi_view():
        json_path = cfg.osm_extract_json
        stats = _multi_addresses.collect(json_path)
        return render_template("osm_multi.html", stats=stats)

    @app.get("/osm/multi/corners")
    def osm_multi_corners_view():
        json_path = cfg.osm_extract_json
        listing = _multi_addresses.list_corner_lots(json_path)
        return render_template("osm_multi_corners.html", listing=listing)

    @app.get("/osm/multi/all")
    def osm_multi_all_view():
        json_path = cfg.osm_extract_json
        listing = _multi_addresses.list_entries(json_path)
        verdicts = _multi_fixes.load_verdicts()
        exported = _multi_fixes.load_exported_set()
        return render_template(
            "osm_multi_all.html",
            listing=listing,
            verdicts=verdicts,
            exported=exported,
            verdict_options=_multi_fixes.VERDICT_OPTIONS,
        )

    @app.post("/osm/multi/all/save")
    def osm_multi_all_save():
        entries: list[tuple[str, int, str]] = []
        ticked: set[tuple[str, int]] = set()
        for key, value in request.form.items():
            if key.startswith("v-"):
                try:
                    _, osm_type, osm_id = key.split("-", 2)
                    oid = int(osm_id)
                except ValueError:
                    continue
                if osm_type not in ("node", "way", "relation"):
                    continue
                if value not in _multi_fixes.VERDICTS:
                    continue
                entries.append((osm_type, oid, value))
            elif key.startswith("ex-"):
                try:
                    _, osm_type, osm_id = key.split("-", 2)
                    oid = int(osm_id)
                except ValueError:
                    continue
                if osm_type not in ("node", "way", "relation"):
                    continue
                ticked.add((osm_type, oid))

        saved = _multi_fixes.save_verdicts(entries)
        # Apply operator-controlled exported flags for every row that had a
        # verdict picked on this form: ticked rows are marked exported (so
        # they won't be re-shipped), un-ticked rows are cleared. Rows without
        # a verdict this save are untouched.
        entry_keys = [(t, i) for (t, i, _) in entries]
        set_keys = [k for k in entry_keys if k in ticked]
        clear_keys = [k for k in entry_keys if k not in ticked]
        _multi_fixes.set_exported_flags(set_keys, clear_keys)
        # Only export rows that haven't already been written to a prior .osm
        # file. save_verdicts cleared exported_at for any row whose verdict
        # actually changed, and set_exported_flags just applied the checkbox
        # state, so new + re-classified + un-ticked rows are picked up here.
        to_export = _multi_fixes.load_unexported_actionable()
        try:
            summary = _multi_fixes.build_export(
                to_export, cfg.data_dir / "multi_fixes"
            )
            error = None
        except Exception as exc:
            summary = {
                "total_verdicts": len(to_export),
                "actionable": len(to_export),
                "applied": [],
                "conflicts": [],
                "file_name": None,
            }
            error = f"Overpass fetch failed: {exc}"
        return render_template(
            "osm_multi_export.html",
            saved=saved,
            summary=summary,
            error=error,
        )

    @app.get("/osm/multi/export/<path:filename>")
    def osm_multi_export_download(filename: str):
        # Restrict to files we emit: `t2-multi-fix-*.osm` under data/multi_fixes.
        if "/" in filename or "\\" in filename or not filename.startswith("t2-multi-fix-") or not filename.endswith(".osm"):
            abort(404)
        return send_from_directory(
            cfg.data_dir / "multi_fixes",
            filename,
            as_attachment=True,
            mimetype="application/xml",
        )

    @app.post("/osm/refresh")
    def osm_refresh_start():
        running, pid = osm_refresh.is_refresh_running(cfg)
        if running:
            flash(f"Refresh is already running (pid {pid}). Reload to see progress.")
            return redirect(url_for("osm_view"))
        force = request.form.get("force") == "1"
        args = [sys.executable, "-m", "t2.osm_refresh"]
        if force:
            args.append("--force")
        osm_refresh.extract_dir(cfg).mkdir(parents=True, exist_ok=True)
        # Open the log file for the child's stdout/stderr, then close our copy
        # after Popen returns — the child inherits its own fd, so keeping the
        # parent handle open would leak one fd per refresh click.
        with open(osm_refresh.log_path(cfg), "wb") as log_file:
            popen_kwargs: dict = {
                "stdout": log_file,
                "stderr": subprocess.STDOUT,
                "stdin": subprocess.DEVNULL,
                "close_fds": True,
                "cwd": str(_config.ROOT),
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = (
                    subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                )
            else:
                popen_kwargs["start_new_session"] = True
            subprocess.Popen(args, **popen_kwargs)
        flash("OSM extract refresh started. Reload the page to watch progress.")
        return redirect(url_for("osm_view"))

    # ---- OAuth ----

    def _oauth_status() -> dict:
        applications_url = f"{cfg.osm_api_base.rstrip('/')}/oauth2/applications"
        token_present = False
        token_unreadable = False
        token_stored_at = None
        token_scope = None
        try:
            tokens = osm_client.load_tokens()
        except osm_client.OsmAuthError:
            tokens = None
        if tokens is None:
            # Distinguish "no token" from "stored but undecryptable" so the user
            # knows whether to authorize or to fix FERNET_KEY.
            if osm_client.token_blob_present():
                token_unreadable = True
        else:
            token_present = True
            token_scope = tokens.get("scope")
            token_stored_at = osm_client.token_stored_at()
        client_id_set = bool(cfg.osm_client_id)
        client_secret_set = bool(cfg.osm_client_secret)
        fernet_set = bool(cfg.fernet_key)
        flask_secret_set = bool(cfg.flask_secret_key) and cfg.flask_secret_key != "dev-secret"
        return {
            "api_base": cfg.osm_api_base,
            "redirect_uri": cfg.osm_redirect_uri,
            "applications_url": applications_url,
            "client_id_set": client_id_set,
            "client_secret_set": client_secret_set,
            "fernet_set": fernet_set,
            "flask_secret_set": flask_secret_set,
            "ready": client_id_set and client_secret_set and fernet_set,
            "token_present": token_present,
            "token_unreadable": token_unreadable,
            "token_stored_at": token_stored_at,
            "token_scope": token_scope,
        }

    @app.get("/oauth")
    def oauth_view():
        return render_template("oauth.html", status=_oauth_status())

    @app.get("/oauth/start")
    def oauth_start():
        status = _oauth_status()
        if not status["ready"]:
            missing = []
            if not status["client_id_set"]:
                missing.append("OSM_CLIENT_ID")
            if not status["client_secret_set"]:
                missing.append("OSM_CLIENT_SECRET")
            if not status["fernet_set"]:
                missing.append("FERNET_KEY")
            return render_template(
                "oauth.html",
                status=status,
                error=f"Missing required setting(s): {', '.join(missing)}.",
                error_detail="Add them to .env at the repo root and restart the server.",
            ), 400
        url, _state = osm_client.build_auth_url()
        return redirect(url)

    @app.get("/oauth/callback")
    def oauth_callback():
        code = request.args.get("code")
        state = request.args.get("state")
        provider_error = request.args.get("error")
        if provider_error:
            return render_template(
                "oauth.html",
                status=_oauth_status(),
                error=f"OSM rejected the authorization: {provider_error}.",
                error_detail=request.args.get("error_description") or
                    "Check that the redirect URI registered on OSM matches OSM_REDIRECT_URI exactly.",
            ), 400
        if not code or not state:
            return render_template(
                "oauth.html",
                status=_oauth_status(),
                error="Missing code/state on OAuth callback.",
                error_detail="This URL is only meant to be hit by OSM after you authorize. "
                             "Start the flow from the Authorize button below.",
            ), 400
        try:
            osm_client.exchange_code(code, state)
        except osm_client.OsmAuthError as e:
            return render_template(
                "oauth.html",
                status=_oauth_status(),
                error="Token exchange failed.",
                error_detail=str(e),
            ), 400
        except Exception as e:
            return render_template(
                "oauth.html",
                status=_oauth_status(),
                error="Token exchange failed.",
                error_detail=f"{type(e).__name__}: {e}",
            ), 502
        flash("OSM authorization complete.")
        return redirect(url_for("oauth_view"))

    return app


def _get_run(run_id: int) -> dict:
    conn = _db.connect()
    try:
        row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        abort(404)
    return dict(row)


def _get_toggles(run_id: int) -> dict[str, bool]:
    conn = _db.connect()
    try:
        rows = conn.execute(
            "SELECT check_id, enabled FROM check_toggles WHERE run_id=?", (run_id,),
        ).fetchall()
    finally:
        conn.close()
    return {r["check_id"]: bool(r["enabled"]) for r in rows}


_TOOL_DB_TABLES = (
    "runs", "candidates", "conflation", "check_results", "check_toggles",
    "review_items", "changesets", "events",
)


def _file_size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None


def _collect_data_stats(cfg) -> dict:
    tool_db_main = _file_size(cfg.tool_db_path) or 0
    tool_db_wal = _file_size(cfg.tool_db_path.with_suffix(cfg.tool_db_path.suffix + "-wal")) or 0
    tool_db_shm = _file_size(cfg.tool_db_path.with_suffix(cfg.tool_db_path.suffix + "-shm")) or 0

    source_path = Path(cfg.source_sqlite_path)
    source_size = _file_size(source_path)

    extract_dir = cfg.osm_extract_dir
    pbf_path, _note = osm_store.city_pbf(cfg)
    json_path = cfg.osm_extract_json

    run_json_files: list[dict] = []
    run_json_total = 0
    if cfg.data_dir.exists():
        for p in sorted(cfg.data_dir.glob("osm_current_run*.json")):
            size = _file_size(p) or 0
            run_json_total += size
            run_json_files.append({"name": p.name, "bytes": size})

    conn = _db.connect()
    try:
        table_counts: list[dict] = []
        for name in _TOOL_DB_TABLES:
            try:
                row = conn.execute(f"SELECT COUNT(*) AS n FROM {name}").fetchone()
                table_counts.append({"name": name, "rows": int(row["n"])})
            except Exception as e:
                table_counts.append({"name": name, "rows": None, "error": str(e)})
        schema_row = conn.execute(
            "SELECT MAX(version) AS v FROM schema_version"
        ).fetchone()
        schema_version = schema_row["v"] if schema_row else None
    finally:
        conn.close()

    return {
        "tool_db": {
            "path": str(cfg.tool_db_path),
            "main_bytes": tool_db_main,
            "wal_bytes": tool_db_wal,
            "shm_bytes": tool_db_shm,
            "total_bytes": tool_db_main + tool_db_wal + tool_db_shm,
            "schema_version": schema_version,
            "tables": table_counts,
        },
        "source_db": {
            "path": str(source_path),
            "bytes": source_size,
            "exists": source_size is not None,
        },
        "osm_extract": {
            "dir": str(extract_dir),
            "pbf_path": str(pbf_path) if pbf_path else None,
            "pbf_name": pbf_path.name if pbf_path else None,
            "pbf_bytes": _file_size(pbf_path) if pbf_path else None,
            "json_bytes": _file_size(json_path),
        },
        "run_json": {
            "count": len(run_json_files),
            "total_bytes": run_json_total,
            "files": run_json_files,
        },
    }
