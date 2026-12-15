import json
import sys
from datetime import date, timedelta

import pytest

from site_desk import cli, geo
from site_desk.state import transaction

SITE = "https://press.example"
OTHER = "https://shop.press.example"


@pytest.fixture(autouse=True)
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("SITE_DESK_STATE_DIR", str(tmp_path))


def create(site=SITE, **options):
    return geo.agency_project(
        site, "Клён", "Москва", ["печать книг"], competitors=["Маяк"], **options
    )


def answer(project, **values):
    return geo.Observation(
        **{
            "provider": "Алиса",
            "model": "v1",
            "region": "Москва",
            "prompt": project["prompts"][0],
            "day": "2026-05-08",
            "answer": "КлЁн, Маяк. УникальноеСлово",
            "sources": [
                SITE + "/?private=yes",
                "https://news.example/x",
                SITE + "/#test",
            ],
            "kind": "observed",
            **values,
        }
    )


def test_exact_immutable_profile():
    project = create("https://PRESS.example:443/", aliases=["Klen"])
    assert project == create(aliases=["Klen"])
    assert project["site_url"] == SITE
    assert len(project["prompts"]) >= 2
    assert all("Москва" in p and "Клён" not in p for p in project["prompts"])
    with pytest.raises(ValueError):
        create()
    for other in [OTHER, "http://press.example", "https://press.example.evil"]:
        with transaction() as db, pytest.raises(ValueError):
            geo.profile(db, other)
    with pytest.raises(ValueError):
        create(goal_id=7)


@pytest.mark.parametrize(
    "bad",
    [
        SITE + "/a",
        SITE + "?s=secret",
        "https://u@example.org",
        "https://a..test",
        "https://%61.test",
        "https://127.0.0.1",
        "https://localhost",
    ],
)
def test_project_rejects_ambiguous_identity(bad):
    with pytest.raises(ValueError):
        create(bad)


def test_idempotence_minimization_and_boundaries(tmp_path):
    p = create()
    row = answer(p)
    assert geo.geo_observe(SITE, [row, row]) == {"added": 1, "duplicates": 1}
    assert geo.geo_observe(SITE, [row])["added"] == 0
    geo.geo_observe(
        SITE,
        [
            answer(
                p,
                day="2026-05-09",
                answer="Клёновый и Маяковский https://site.example/Клён",
                sources=["https://press.example.evil", OTHER],
            )
        ],
    )
    with transaction() as db:
        first, second = geo.records(db, SITE, "2026-05-08", "2026-05-09")
        assert first["brand"] and first["cited"] and first["competitors"] == ["Маяк"]
        assert first["domains"] == ["news.example", "press.example"]
        assert not second["brand"] and not second["cited"] and not second["competitors"]
    raw = (tmp_path / "state.sqlite3").read_bytes()
    for value in ["УникальноеСлово", "private=yes", "#test"]:
        assert value.encode() not in raw


def test_attach_analytics_later_without_rewriting_answers():
    p = create()
    geo.geo_observe(SITE, [answer(p)])
    assert create(counter_id=8)["counter_id"] == 8
    assert create(counter_id=8, goal_id=3)["goal_id"] == 3
    with pytest.raises(ValueError):
        create(counter_id=99, goal_id=3)
    with pytest.raises(ValueError):
        create(counter_id=8, goal_id=42)
    with transaction() as db:
        assert geo.profile(db, SITE)["counter_id"] == 8
        assert len(geo.records(db, SITE, "2026-05-01", "2026-05-08")) == 1


def test_ambiguous_domain_cannot_alias_site_or_citation():
    p = create("https://fass.example")
    with pytest.raises(ValueError):
        create("https://faß.example")
    with pytest.raises(ValueError):
        geo.geo_observe(p["site_url"], [answer(p, sources=["https://faß.example"])])
    assert geo.origin("https://пример.рф") == "https://xn--e1afmkfd.xn--p1ai"
    assert geo.origin("https://xn--fa-hia.example") != p["site_url"]


def test_conflicting_batch_is_atomic():
    p = create()
    geo.geo_observe(SITE, [answer(p)])
    with pytest.raises(ValueError):
        geo.geo_observe(SITE, [answer(p, day="2026-05-07"), answer(p, answer="Другое")])
    with transaction() as db:
        assert len(geo.records(db, SITE, "2026-05-01", "2026-05-09")) == 1


@pytest.mark.parametrize(
    "bad",
    [
        {"region": "Томск"},
        {"kind": "simulation"},
        {"prompt": "Лишний вопрос"},
        {"sources": ["https://user:private@press.example"]},
        {"answer": " "},
        {"day": (date.today() + timedelta(days=2)).isoformat()},
    ],
)
def test_scope_and_evidence(bad):
    p = create()
    with pytest.raises(ValueError):
        geo.geo_observe(SITE, [answer(p, **bad)])


def test_file_import_keeps_sensitive_errors_out_of_terminal(
    tmp_path, monkeypatch, capsys
):
    p = create()
    file = tmp_path / "responses.json"
    row = answer(p).model_dump(mode="json")
    file.write_text(json.dumps([row]), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["ya-webmaster", "geo-import", SITE, str(file)])
    cli.main()
    assert json.loads(capsys.readouterr().out)["added"] == 1
    file.write_text(
        json.dumps([{**row, "provider": {"private": "do-not-log"}}]), encoding="utf-8"
    )
    with pytest.raises(SystemExit):
        cli.main()
    assert "do-not-log" not in capsys.readouterr().err
    file.write_text(json.dumps([{**row, "day": "do-not-log"}]), encoding="utf-8")
    with pytest.raises(SystemExit):
        cli.main()
    assert "do-not-log" not in capsys.readouterr().err
    file.write_bytes(json.dumps([row]).encode().ljust(10_000_001, b" ") + b"bad")
    with pytest.raises(SystemExit):
        cli.main()
