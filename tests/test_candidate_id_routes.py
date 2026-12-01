"""Detail routes take both kinds of candidate id.

Thunder Bay's source has no stable key, so its candidates carry the
tracker's synthetic ``syn:<sha1>`` id. The detail routes were
``<int:candidate_id>``, which 404'd every one of them: the review and
approved panels stayed empty and no spot check could be approved."""
import pytest

from t2 import db as _db

SYN = "syn:a5e8ba7a04dd3abd93c3dfb37ac05d8e5a5a76e3"


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    monkeypatch.setattr(_db._CONFIG, "tool_db_path", tmp_path / "tool.db")
    monkeypatch.setattr(_db._CONFIG, "data_dir", tmp_path)
    from t2.web.app import create_app

    return create_app().url_map.bind("localhost")


@pytest.mark.parametrize("view, endpoint", [
    ("review", "review_detail"),
    ("approved", "approved_detail"),
    ("skipped", "skipped_detail"),
    ("ranges", "ranges_detail"),
])
def test_a_synthetic_id_reaches_its_detail_page(adapter, view, endpoint):
    assert adapter.match(f"/runs/123/{view}/{SYN}") == (
        endpoint, {"run_id": 123, "candidate_id": SYN})


def test_an_integer_id_still_arrives_as_an_int(adapter):
    endpoint, args = adapter.match("/runs/7/review/1234567")
    assert endpoint == "review_detail"
    assert args["candidate_id"] == 1234567
    assert isinstance(args["candidate_id"], int)


def test_the_review_decision_post_takes_a_synthetic_id(adapter):
    assert adapter.match(f"/runs/123/review/{SYN}", method="POST") == (
        "review_resolve", {"run_id": 123, "candidate_id": SYN})


def test_query_string_ids_parse_like_url_segments():
    from t2.web.app import parse_candidate_id

    assert parse_candidate_id(SYN) == SYN
    assert parse_candidate_id("1234567") == 1234567
    assert parse_candidate_id("") is None
    assert parse_candidate_id(None) is None


def test_no_template_writes_a_candidate_id_into_script_unquoted():
    """`const focusId = {{ candidate.candidate_id }};` rendered as
    `const focusId = syn:a5e8…;`, a SyntaxError that left the detail map
    blank. Every id that lands in JavaScript goes through tojson."""
    import re
    from pathlib import Path

    templates = Path(__file__).resolve().parents[1] / "t2" / "web" / "templates"
    bad = []
    for path in templates.glob("*.html"):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"=\s*\{\{\s*[\w.]*candidate_id\s*\}\}\s*;", line):
                bad.append(f"{path.name}:{n}: {line.strip()}")
    assert not bad, "\n".join(bad)


def test_urls_are_built_back_unchanged(adapter):
    assert adapter.build("approved_detail", {"run_id": 123, "candidate_id": SYN}) == (
        f"/runs/123/approved/{SYN}")
