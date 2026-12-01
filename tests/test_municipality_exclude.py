"""[municipality] exclude: source rows a city does not import, by municipality.

Thunder Bay's layer carries 378 Fort William First Nation rows (CITY = 'FWFN')
that the import decided on 2026-11-30 to leave alone. Until this option the
only guard was that their tiles were never run. Ingest now skips those rows on
every path and counts them in the CANDIDATE_INGESTED audit.

A city that declares nothing (Toronto, the suite's config) must not move: no
rows skipped and no audit key.
"""
import json

import pytest

from t2 import candidates, config as _config, db as _db, source_db


def _sf(**kw):
    base = dict(
        street_from="street", full_from="number+street",
        municipality=None, ward=None, lo_num=None, lo_num_suf=None,
        hi_num=None, hi_num_suf=None, address_class=None,
    )
    base.update(kw)
    return _config.SourceFields(**base)


THUNDER_BAY = _sf(municipality="props:CITY")
NO_MUNICIPALITY = _sf()


# ------------------------------------------------------------------ config


def test_no_section_is_no_policy():
    assert _config.parse_municipality_policy({}, THUNDER_BAY) is None
    assert _config.parse_municipality_policy({}, NO_MUNICIPALITY) is None


def test_an_exclusion_list_is_kept_as_written():
    assert _config.parse_municipality_policy(
        {"exclude": ["FWFN"]}, THUNDER_BAY
    ) == ("FWFN",)


def test_exclusion_without_a_declared_municipality_is_refused():
    with pytest.raises(ValueError, match="declares no municipality"):
        _config.parse_municipality_policy({"exclude": ["FWFN"]}, NO_MUNICIPALITY)


@pytest.mark.parametrize("bad", [[], "FWFN", [""], ["  "], [1], [None]])
def test_malformed_lists_are_refused(bad):
    with pytest.raises(ValueError, match="exclude"):
        _config.parse_municipality_policy({"exclude": bad}, THUNDER_BAY)


def test_unknown_keys_are_refused():
    with pytest.raises(ValueError, match="unknown key"):
        _config.parse_municipality_policy({"excluded": ["FWFN"]}, THUNDER_BAY)


def test_the_suite_city_declares_nothing():
    assert _config.load().municipality_excluded is None
    assert candidates._EXCLUDED_MUNICIPALITIES is None


# ------------------------------------------------------------------ ingest


def _row(pid, municipality, lat=48.4, lon=-89.2):
    return {"address_point_id": pid, "address_full": f"{pid} Main Street",
            "address_number": str(pid), "linear_name_full": "Main Street",
            "municipality_name": municipality,
            "latitude": lat, "longitude": lon, "extra": json.dumps({})}


ROWS = [
    _row(1, "THUNDER BAY"),
    _row(2, "FWFN"),
    _row(3, "FWFN"),
    _row(4, None),  # a row with no municipality is never excluded
    _row(5, "FWFN", lat=10.0),  # outside the tile: neither ingested nor counted
]
BBOX = (48.0, -90.0, 49.0, -89.0)


@pytest.fixture
def tool_db(tmp_path, monkeypatch):
    monkeypatch.setattr(_db._CONFIG, "tool_db_path", tmp_path / "tool.db")
    monkeypatch.setattr(_db._CONFIG, "data_dir", tmp_path)
    _db.migrate()
    conn = _db.connect()
    conn.execute(
        "INSERT INTO runs (run_id, name, bbox_min_lat, bbox_min_lon, "
        "bbox_max_lat, bbox_max_lon, created_at, config_json) "
        "VALUES (1, 'r', 48, -90, 49, -89, '2026-11-30T00:00:00Z', '{}')"
    )
    conn.commit()
    conn.close()
    return tmp_path


@pytest.fixture
def source(monkeypatch):
    """The tile query as a fixed row list, bbox-clipped like the real one."""
    def rows_in(bbox, snap):
        min_lat, min_lon, max_lat, max_lon = bbox
        return iter(r for r in ROWS
                    if min_lat <= r["latitude"] <= max_lat
                    and min_lon <= r["longitude"] <= max_lon)
    monkeypatch.setattr(source_db, "iter_active_addresses_in_bbox", rows_in)


@pytest.fixture
def fwfn(monkeypatch):
    monkeypatch.setattr(candidates, "_EXCLUDED_MUNICIPALITIES", ("FWFN",))


def _ingested_ids():
    conn = _db.connect()
    try:
        return sorted(r["candidate_id"] for r in conn.execute(
            "SELECT candidate_id FROM candidates"))
    finally:
        conn.close()


def _ingest_payloads():
    conn = _db.connect()
    try:
        return [json.loads(r["payload_json"]) for r in conn.execute(
            "SELECT payload_json FROM events WHERE event_type = 'CANDIDATE_INGESTED'")]
    finally:
        conn.close()


def _polygon(bbox):
    min_lat, min_lon, max_lat, max_lon = bbox
    return [[[min_lat, min_lon], [min_lat, max_lon], [max_lat, max_lon],
             [max_lat, min_lon], [min_lat, min_lon]]]


@pytest.mark.parametrize("polygon", [None, _polygon(BBOX)])
def test_excluded_rows_are_not_ingested_and_are_counted(tool_db, source, fwfn, polygon):
    assert candidates.ingest(1, BBOX, 1, polygon_latlon=polygon) == 2
    assert [str(i) for i in _ingested_ids()] == ["1", "4"]
    (payload,) = _ingest_payloads()
    assert payload["inserted"] == 2
    assert payload["municipality_excluded"] == 2


def test_per_door_skips_excluded_rows_before_grouping(tool_db, source, fwfn, monkeypatch):
    monkeypatch.setattr(source_db, "PER_DOOR", True)
    asked = []

    def groups(keys, snap):
        asked.extend(keys)
        return {k: [r for r in ROWS if source_db.civic_key(r) == k] for k in keys}

    monkeypatch.setattr(source_db, "fetch_civic_groups", groups)
    monkeypatch.setattr(candidates.unit_verdicts, "load_all", lambda: {})
    assert candidates.ingest(1, BBOX, 1) == 2
    assert all(k[2] != "FWFN" for k in asked)
    (payload,) = _ingest_payloads()
    assert payload["municipality_excluded"] == 2


def test_a_declared_city_counts_zero_when_nothing_matches(tool_db, source, monkeypatch):
    monkeypatch.setattr(candidates, "_EXCLUDED_MUNICIPALITIES", ("NOWHERE",))
    assert candidates.ingest(1, BBOX, 1) == 4
    (payload,) = _ingest_payloads()
    assert payload["municipality_excluded"] == 0


def test_without_the_option_nothing_moves(tool_db, source):
    assert candidates.ingest(1, BBOX, 1) == 4
    (payload,) = _ingest_payloads()
    assert "municipality_excluded" not in payload
    assert set(payload) == {"inserted", "snapshot_id", "bbox"}


def test_the_maintenance_path_skips_and_counts_too(tool_db, fwfn):
    assert candidates.ingest_rows(1, ROWS) == 2
    (payload,) = _ingest_payloads()
    assert payload == {"inserted": 2, "source": "maintenance_delta",
                       "municipality_excluded": 3}
