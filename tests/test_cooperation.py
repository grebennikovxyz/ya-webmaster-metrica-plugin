import sys
from unittest.mock import Mock

import pytest

from site_desk import cli, cooperation, geo
from site_desk.state import transaction

A, B, C = ("https://a.example", "https://b.example", "https://c.example")
END = "2026-05-14"


@pytest.fixture(autouse=True)
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("SITE_DESK_STATE_DIR", str(tmp_path))
    for site in (A, B, C):
        p = geo.agency_project(site, "Секрет", "Владивосток", ["плакаты"])
    geo.geo_observe(
        A,
        [
            geo.Observation(
                kind="observed",
                provider="System",
                model="Model",
                prompt=p["prompts"][0],
                answer="Секрет",
                region="Владивосток",
                sources=["https://source.example"],
                day=END,
            )
        ],
    )
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "да")


def run(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["ya-webmaster", *args])
    cli.main()


def grant(monkeypatch, a=A, b=B, scope="lessons"):
    run(monkeypatch, "cooperate", "grant", a, b, scope, "--days", "1")


def brief(a=A, b=B, scope="lessons"):
    return cooperation.cooperation_brief(a, b, scope, END)


def test_denied_before_project_reads(monkeypatch):
    monkeypatch.setattr(
        geo, "profile", Mock(side_effect=AssertionError("profile read"))
    )
    monkeypatch.setattr(
        geo, "records", Mock(side_effect=AssertionError("answers read"))
    )
    for other in [B, "https://unknown.example"]:
        with pytest.raises(ValueError, match="разрешени"):
            brief(A, other)


def test_direction_expiry_and_revocation(monkeypatch, capsys):
    monkeypatch.setattr(cooperation, "now", lambda: 1000000000)
    grant(monkeypatch)
    grant(monkeypatch, B, C)
    grant(monkeypatch, scope="analysis")
    assert "Владивосток" not in capsys.readouterr().out
    for args in [(B, A), (A, C), (A, B, "draft"), ("http://a.example", B)]:
        with pytest.raises(ValueError):
            brief(*args)
    lessons = brief()
    assert lessons["lessons"]
    summary = brief(scope="analysis")
    assert summary["totals"]["mentions"] == 1
    for word in (
        "Секрет",
        "плакаты",
        "Владивосток",
        A,
        B,
        "source.example",
        "Model",
        "System",
    ):
        assert word not in str(lessons) and word not in str(summary)
    assert "totals" not in lessons
    run(monkeypatch, "cooperate", "revoke", A, B, "lessons")
    with pytest.raises(ValueError):
        brief()
    assert brief(scope="analysis")["totals"]["answers"] == 1
    monkeypatch.setattr(cooperation, "now", lambda: 1000000000 + 86400)
    with pytest.raises(ValueError):
        brief(scope="analysis")
    run(monkeypatch, "cooperate", "status", A, B, "analysis")
    assert "нет" in capsys.readouterr().out.lower()


def test_draft_only_and_deletion(monkeypatch):
    grant(monkeypatch, scope="draft")
    grant(monkeypatch, B, A)
    r = brief(scope="draft")
    assert r["published"] is False and r["requires_approval"]
    assert A in r["preview"] and B in r["preview"]
    assert "Секрет" not in str(r)
    with pytest.raises(ValueError):
        brief(scope="analysis")
    run(monkeypatch, "agency-forget", A)
    with transaction() as db:
        assert not geo.records(db, A, END, END)
        assert geo.profile(db, B)
    geo.agency_project(A, "Другая", "Москва", ["Печать"])
    for args in [(A, B, "draft"), (B, A, "lessons")]:
        with pytest.raises(ValueError):
            brief(*args)


def test_similar_idn_cannot_use_another_grant(monkeypatch):
    geo.agency_project("https://fass.example", "A", "Москва", ["Книги"])
    grant(monkeypatch, "https://fass.example", B)
    with pytest.raises(ValueError):
        brief("https://faß.example", B)


def test_owner_can_decline_and_pipe_cannot_approve(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: "нет")
    grant(monkeypatch)
    with pytest.raises(ValueError):
        brief()
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr("builtins.input", lambda _: "да")
    with pytest.raises(SystemExit):
        grant(monkeypatch)
    with pytest.raises(ValueError):
        brief()


@pytest.mark.parametrize("days", ["0", "31", "-1"])
def test_grant_must_expire(monkeypatch, days):
    with pytest.raises(SystemExit):
        run(monkeypatch, "cooperate", "grant", A, B, "lessons", "--days", days)
    with pytest.raises(ValueError):
        brief()
