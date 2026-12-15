from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from site_desk import agency, geo, performance

SITE = "https://shop.example"
END = "2026-05-14"


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("SITE_DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(
        performance, "pages", Mock(side_effect=AssertionError("network"))
    )
    return geo.agency_project(
        SITE,
        "Клён",
        "Москва",
        ["Книги"],
        competitors=["Маяк"],
        counter_id=123,
        goal_id=42,
    )


def row(project, **kwargs):
    return geo.Observation(
        **{
            "kind": "observed",
            "region": "Москва",
            "provider": "Алиса",
            "model": "one",
            "prompt": project["prompts"][0],
            "day": END,
            "answer": "Клён и Маяк",
            "sources": [SITE, "https://news.example/story?q=secret"],
            **kwargs,
        }
    )


def test_zero_observations_means_unknown_and_no_api(project):
    result = agency.agency_week(SITE, END)
    assert result["project"] == project
    assert result["current"]["mention_pct"] is None
    assert result["paired"]["citation_delta_pp"] is None
    assert result["priorities"][0]["code"] == "baseline"
    assert result["next_check"] == "2026-05-21"
    assert result["seo"] is None
    performance.pages.assert_not_called()


def test_paired_model_panel_and_explicit_unknowns(project):
    prompts = project["prompts"]
    geo.geo_observe(
        SITE,
        [
            row(project, day="2026-05-07", answer="Маяк", sources=[]),
            row(project, day="2026-05-07", prompt=prompts[1]),
            row(project, day="2026-05-07", prompt=prompts[2], model="old"),
            row(project, day="2026-04-30"),
            row(project, facts="incorrect"),
            row(project, prompt=prompts[1], sources=None),
            row(project, prompt=prompts[2], model="new", answer="Маяк", sources=[]),
        ],
    )
    r = agency.agency_week(SITE, END)
    now = r["current"]
    assert now["answers"] == r["previous"]["answers"] == 3
    assert now["mentions"] == 2 and now["competitors"] == {"Маяк": 3}
    assert now["citation_pct"] == 50 and now["known_sources"] == 2
    assert now["sources"] == {"news.example": 1, "shop.example": 1}
    assert now["checked"] == 1 and now["incorrect"] == 1
    assert len(r["models"]) == 2 and "secret" not in str(r)
    assert r["paired"] == {
        "answers": 2,
        "mention_delta_pp": 50.0,
        "known_sources": 1,
        "citation_delta_pp": 100.0,
    }
    assert r["priorities"][0]["code"] == "facts"
    assert r["priorities"][0]["evidence"]["prompt"] == prompts[0]
    assert all(t["action"] and t["measure"] for t in r["priorities"])
    assert any(t["code"] == "content" for t in r["priorities"])


def test_no_invented_citation_failure(project):
    geo.geo_observe(SITE, [row(project, sources=None)])
    r = agency.agency_week(SITE, END)
    assert r["current"]["citation_pct"] is None
    assert all(t["code"] != "citation" for t in r["priorities"])


@pytest.mark.parametrize("model", [None, "версия не указана", "unknown"])
def test_unidentified_model_is_kept_out_of_changes(project, model):
    geo.geo_observe(
        SITE, [row(project, model=model), row(project, model=model, day="2026-05-07")]
    )
    r = agency.agency_week(SITE, END)
    assert r["current"]["answers"] == 1 and r["paired"]["answers"] == 0
    assert r["paired"]["citation_delta_pp"] is None


def report(sampled=False):
    def met(visits, goal):
        return {"visits": visits, "goals": {"42": {"visits": goal, "reaches": 99}}}

    return {
        "sampled": sampled,
        "time_zone": "Europe/Moscow",
        "previous_sampled": False,
        "missing_webmaster_dates": [],
        "previous_missing_webmaster_dates": [],
        "pages": [
            {
                "url": SITE + "/books",
                "metrica": met(22, 0),
                "webmaster": {"impressions": 30, "clicks": 5},
                "previous": {"metrica": met(40, 5)},
                "visit_delta": -18,
            },
            {
                "url": SITE + "/missing",
                "webmaster": None,
                "metrica": None,
                "previous": {"metrica": met(100, 10)},
                "visit_delta": None,
            },
            {
                "url": SITE + "/cards",
                "webmaster": {"impressions": 200, "clicks": 0},
                "metrica": None,
                "previous": {"metrica": None},
                "visit_delta": None,
            },
        ],
    }


def test_scoped_seo_primary_goal_and_missing_rows(monkeypatch):
    fetch = Mock(return_value=report())
    monkeypatch.setattr(performance, "pages", fetch)
    r = agency.agency_week(SITE, END, include_seo=True)
    fetch.assert_called_once_with(
        SITE, 123, "2026-05-08", END, goal_ids=[42], compare_previous=True
    )
    tasks = r["priorities"]
    assert tasks[0]["code"] == "goal_drop"
    assert tasks[0]["evidence"]["goal_visit_delta"] == -5
    assert any(t["code"] == "snippet" for t in tasks)
    assert "/missing" not in str(tasks)
    assert r["seo"]["current"] == {
        "visits": 22,
        "goal_visits": 0,
        "goal_rate_pct": 0.0,
        "landing_rows": 1,
    }
    assert r["seo"]["previous"]["goal_visits"] == 15


def test_missing_goal_is_unknown(monkeypatch):
    data = report()
    data["pages"][0]["metrica"]["goals"]["42"]["visits"] = None
    data["missing_webmaster_dates"] = [END]
    data["previous_missing_webmaster_dates"] = ["2026-05-07"]
    monkeypatch.setattr(performance, "pages", Mock(return_value=data))
    r = agency.agency_week(SITE, END, include_seo=True)
    assert r["seo"]["current"]["goal_rate_pct"] is None
    assert r["priorities"][0]["evidence"]["missing_dates"] == ["2026-05-07", END]


def test_incomplete_data_warns_first(monkeypatch):
    data = report(sampled=True)
    data["missing_webmaster_dates"] = [END]
    monkeypatch.setattr(performance, "pages", Mock(return_value=data))
    r = agency.agency_week(SITE, END, include_seo=True)
    assert r["priorities"][0]["code"] == "coverage"
    assert not {"goal_drop", "snippet", "conversion"} & {
        t["code"] for t in r["priorities"]
    }


@pytest.mark.parametrize("lag,days_back", [(0, 0), (172800, 1)])
def test_unfinished_metrica_day_does_not_drive_actions(monkeypatch, lag, days_back):
    data = report()
    data.update(time_zone="Pacific/Pago_Pago", data_lag=lag)
    monkeypatch.setattr(performance, "pages", Mock(return_value=data))
    end = (datetime.now(UTC) - timedelta(hours=11, days=days_back)).date().isoformat()
    r = agency.agency_week(SITE, end, include_seo=True)
    assert r["priorities"][0]["code"] == "coverage"
    assert not {"goal_drop", "conversion", "traffic"} & {
        t["code"] for t in r["priorities"]
    }


def test_no_counter_fallback_or_cross_project(project):
    other = "https://other.example"
    geo.agency_project(other, "Роза", "Самара", ["Цветы"])
    geo.geo_observe(SITE, [row(project)])
    assert agency.agency_week(other, END)["current"]["answers"] == 0
    with pytest.raises(ValueError):
        agency.agency_week(other, END, include_seo=True)
    performance.pages.assert_not_called()
