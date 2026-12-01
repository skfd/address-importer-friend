"""A run whose candidates carry synthetic ids uploads end to end.

Thunder Bay's source has no stable key, so its candidate ids are the
tracker's ``syn:<sha1>``. The upload path negated the id for the osmChange
placeholder (``-int(candidate_id)``), which raised after the changeset was
already open: run 123's first upload left an empty changeset behind. These
tests drive `osm_client.upload()` with OSM stubbed out, through both duplicate
guards, the diffResult mapping and the public manifest.
"""
import xml.etree.ElementTree as ET

import pytest

from t2 import db as _db

A = "syn:00b399830b429afec8dfdc939c3cab77ee40dde0"
B = "syn:1111111111111111111111111111111111111111"
C = "syn:2222222222222222222222222222222222222222"   # same address as B
D = "syn:3333333333333333333333333333333333333333"   # already uploaded elsewhere


@pytest.fixture
def tool_db(tmp_path, monkeypatch):
    monkeypatch.setattr(_db._CONFIG, "tool_db_path", tmp_path / "tool.db")
    monkeypatch.setattr(_db._CONFIG, "data_dir", tmp_path)
    _db.migrate()
    return tmp_path


def _run(conn, run_id):
    conn.execute(
        "INSERT INTO runs (run_id, name, bbox_min_lat, bbox_min_lon, "
        "bbox_max_lat, bbox_max_lon, created_at, config_json) "
        "VALUES (?, ?, 0, 0, 1, 1, '2026-12-01T00:00:00Z', '{}')",
        (run_id, f"tile-{run_id}"),
    )


def _cand(conn, run_id, cid, address, stage="APPROVED", **extra):
    cols = {"run_id": run_id, "candidate_id": cid, "housenumber": address.split()[0],
            "street_raw": "Red River Road", "lat": 48.4, "lon": -89.2,
            "address_full": address, "stage": stage,
            "stage_updated_at": "2026-12-01T00:00:00Z", **extra}
    conn.execute(
        f"INSERT INTO candidates ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)})",
        tuple(cols.values()),
    )


def _seed():
    conn = _db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _run(conn, 1)
        _cand(conn, 1, D, "40 Red River Road", stage="UPLOADED", osm_node_id=900)
        _run(conn, 123)
        _cand(conn, 123, A, "10 Red River Road")
        _cand(conn, 123, B, "20 Red River Road")
        _cand(conn, 123, C, "20 Red River Road")
        _cand(conn, 123, D, "40 Red River Road")
        conn.execute("COMMIT")
    finally:
        conn.close()


@pytest.fixture
def fake_osm(monkeypatch):
    from t2 import osm_client

    sent = {}

    def upload_osmchange(changeset_id, body):
        root = ET.fromstring(body)
        olds = [int(n.attrib["id"]) for n in root.iter("node")]
        sent["olds"] = olds
        out = ET.Element("diffResult", version="0.6")
        for i, old in enumerate(olds):
            ET.SubElement(out, "node", old_id=str(old), new_id=str(5000 + i), new_version="1")
        return ET.tostring(out, encoding="unicode")

    monkeypatch.setattr(osm_client, "find_changeset_by_client_token", lambda tok: None)
    monkeypatch.setattr(osm_client, "create_changeset", lambda tags: 777)
    monkeypatch.setattr(osm_client, "upload_osmchange", upload_osmchange)
    monkeypatch.setattr(osm_client, "close_changeset", lambda cs: None)
    return sent


def test_a_synthetic_run_uploads_and_every_row_lands(tool_db, fake_osm):
    from t2 import osm_client, upload_manifest

    _seed()
    osm_client.upload(123)

    conn = _db.connect()
    try:
        run = conn.execute("SELECT upload_status, changeset_id FROM runs WHERE run_id=123").fetchone()
        rows = {r["candidate_id"]: dict(r) for r in conn.execute(
            "SELECT candidate_id, stage, osm_node_id, local_node_id FROM candidates WHERE run_id=123")}
    finally:
        conn.close()

    assert run["upload_status"] == "uploaded" and run["changeset_id"] == 777
    assert rows[A]["stage"] == "UPLOADED" and rows[A]["osm_node_id"]
    # One of the same-address pair is kept, the other skipped; the address
    # uploaded by run 1 is skipped here.
    assert {rows[B]["stage"], rows[C]["stage"]} == {"UPLOADED", "SKIPPED"}
    assert rows[D]["stage"] == "SKIPPED"
    # Placeholder ids are negative, distinct, and exactly what was sent.
    sent = sorted(fake_osm["olds"])
    assert len(sent) == 2 and len(set(sent)) == 2 and all(x < 0 for x in sent)

    manifest = upload_manifest.fetch_for_run(123)
    assert {m[0] for m in manifest} == {A, rows[B]["stage"] == "UPLOADED" and B or C}


def test_local_ids_stay_put_and_new_ones_do_not_collide(tool_db):
    from t2 import osm_export

    _seed()
    first = {it["candidate_id"]: it["local_node_id"] for it in
             osm_export._assign_local_node_ids(123, osm_export._load_upload_items(123))}
    assert len(set(first.values())) == len(first)

    conn = _db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _cand(conn, 123, "syn:4444444444444444444444444444444444444444", "50 Red River Road")
        conn.execute("COMMIT")
    finally:
        conn.close()

    again = {it["candidate_id"]: it["local_node_id"] for it in
             osm_export._assign_local_node_ids(123, osm_export._load_upload_items(123))}
    assert {k: again[k] for k in first} == first
    assert len(set(again.values())) == len(again)


def test_an_integer_city_keeps_minus_candidate_id(tool_db):
    from t2 import osm_export

    conn = _db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _run(conn, 5)
        _cand(conn, 5, 1234567, "10 Dupont St")
        _cand(conn, 5, 7654321, "12 Dupont St")
        conn.execute("COMMIT")
    finally:
        conn.close()

    items = osm_export._assign_local_node_ids(5, osm_export._load_upload_items(5))
    assert {it["candidate_id"]: it["local_node_id"] for it in items} == {
        1234567: -1234567, 7654321: -7654321}
