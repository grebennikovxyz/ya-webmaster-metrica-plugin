from unittest.mock import Mock

import pytest

from site_desk import analytics, search, server

SITE = "https://example.org/"
HOST = "https:example.org:443"
START, END = "2026-12-10", "2026-12-11"


def page(url, stats):
    return {
        "text_indicator": {"type": "URL", "value": url},
        "popular_complementary_indicator": {"type": "QUERY", "value": "paper"},
        "statistics": [
            {"date": day, "field": field, "value": value}
            for day, impressions, clicks, position in stats
            for field, value in (
                ("IMPRESSIONS", impressions),
                ("CLICKS", clicks),
                ("POSITION", position),
            )
            if value is not None
        ],
    }


def visit(url, visits, hits=0, target=0):
    return {"dimensions": [{"name": url}], "metrics": [visits, 0, 0, hits, 0, target]}


@pytest.fixture()
def sources(monkeypatch):
    wm = Mock(
        return_value={
            "count": 2,
            "text_indicator_to_statistics": [
                page(
                    SITE + "a2",
                    [(START, 20, 1, 6), (END, 80, 2, 11), ("2026-12-09", 10, 1, 2)],
                ),
                page("/b", [(START, 0, 0, None)]),
            ],
        }
    )
    met = Mock(
        return_value={
            "data": [
                visit(SITE + "a2?utm_source=search", 3, 4, 1),
                visit(SITE + "a2?yclid=xxx", 2, 2, 1),
                visit(SITE + "c", 2),
            ],
            "next_offset": None,
            "sampled": True,
            "sample_share": 0.8,
        }
    )
    monkeypatch.setattr(search, "wm", wm)
    monkeypatch.setattr(analytics, "report", met)
    monkeypatch.setattr(
        analytics,
        "counter_info",
        lambda _: {"site": "example.org", "time_zone_name": "Europe/Moscow"},
    )
    return wm, met


@pytest.mark.parametrize(
    "flag,share,expected", [(None, 1, None), (False, 0.7, True), (False, 1, False)]
)
def test_sampling_and_lag_are_conservative(sources, flag, share, expected):
    _, met = sources
    met.return_value.update(sampled=flag, sample_share=share, data_lag=3600)
    data = server.seo_pages(SITE, 1, START, END)
    assert data["sampled"] is expected
    assert data["data_lag"] == 3600


def test_weighted_position_and_goal_visits(sources):
    wm, met = sources
    data = server.seo_pages(SITE, 1, START, END, goal_ids=[12], device="mobile")
    assert wm.call_args.args == ("POST", "/" + HOST + "/query-analytics/list")
    body = wm.call_args.kwargs["body"]
    assert body["text_indicator"] == "URL" and body["device_type_indicator"] == "MOBILE"
    assert met.call_args.kwargs["landing_domain"] == "example.org"
    assert met.call_args.kwargs["yandex_organic"] is True
    assert met.call_args.kwargs["device"] == "mobile"
    rows = {r["url"]: r for r in data["pages"]}
    a = rows[SITE + "a2"]
    assert a["webmaster"]["impressions"] == 100
    assert a["webmaster"]["ctr_percent"] == 3
    assert a["webmaster"]["avg_position"] == 10
    assert a["metrica"]["visits"] == 5
    assert a["metrica"]["goals"]["12"] == {"visits": 2, "reaches": 6}
    assert (
        rows[SITE + "b"]["metrica"] is None
        and rows[SITE + "b"]["webmaster"]["ctr_percent"] is None
    )
    assert rows[SITE + "c"]["webmaster"] is None
    assert data["sampled"] is True and data["sample_share"] == 0.8
    assert data["time_zone"] == "Europe/Moscow"


def test_date_coverage_and_privacy(sources):
    wm, met = sources
    wm.return_value = {
        "count": 1,
        "text_indicator_to_statistics": [
            page(SITE + "a2?size=A2", [(START, 3, 1, None)])
        ],
    }
    met.return_value["data"] = [
        visit(SITE + "a2?size=A3", 1),
        visit(SITE + "a2?key=private-value", 2),
    ]
    data = server.seo_pages(SITE, 1, START, END, goal_ids=[12])
    assert len(data["pages"]) == 3
    assert "private-value" not in str(data)
    assert data["missing_webmaster_dates"] == [END]
    assert all(
        row["webmaster"] is None or row["metrica"] is None for row in data["pages"]
    )


def test_counter_mismatch_and_bad_range_stop_before_reporting(sources):
    for site, start, end in [
        ("https://other.example.org/", START, END),
        (SITE, END, START),
        (SITE, "2026-11-01", END),
    ]:
        with pytest.raises(ValueError):
            server.seo_pages(site, 1, start, end)
    for source in sources:
        source.assert_not_called()


def test_page_continuation_and_comparison(sources):
    wm, met = sources
    wm.side_effect = [
        {
            "count": 2,
            "text_indicator_to_statistics": [page(SITE + "a", [(START, 10, 1, 2)])],
        },
        {
            "count": 2,
            "text_indicator_to_statistics": [page(SITE + "b", [(END, 10, 2, None)])],
        },
    ]
    met.side_effect = [
        {"data": [visit(SITE + "a", 3, 3, 2)], "next_offset": 2},
        {"data": [visit(SITE + "c", 4)], "next_offset": None},
        {"data": [visit(SITE + "a", 1), visit(SITE + "d", 1)], "next_offset": None},
    ]
    data = server.seo_pages(SITE, 1, END, END, goal_ids=[12], compare_previous=True)
    assert wm.call_args_list[-1].kwargs["body"]["offset"] == 1
    assert met.call_args_list[1].kwargs["offset"] == 2
    assert data["previous_period"] == {"start": START, "end": START}
    rows = {r["url"]: r for r in data["pages"]}
    assert rows[SITE + "a"]["visit_delta"] == 2
    assert (
        rows[SITE + "d"]["metrica"] is None
        and rows[SITE + "d"]["previous"]["metrica"]["visits"] == 1
    )
    assert rows[SITE + "c"]["visit_delta"] is None


def test_query_monitoring_filters_and_more(sources):
    wm, _ = sources
    wm.return_value = {
        "count": 6,
        "text_indicator_to_statistics": [
            {"text_indicator": {"type": "QUERY", "value": "paper"}, "statistics": []}
        ],
    }
    result = server.webmaster_monitor(
        HOST, "QUERY", page_url=SITE + "a2", region_ids=[213], offset=3, limit=1
    )
    assert result["next_offset"] == 4
    body = wm.call_args.kwargs["body"]
    assert body["region_ids"] == [213]
    assert body["filters"]["text_filters"][0] == {
        "text_indicator": "URL",
        "operation": "TEXT_MATCH",
        "value": SITE + "a2",
    }
    with pytest.raises(ValueError):
        server.webmaster_monitor(HOST, "QUERY", page_url="https://other.example.org/")
    assert wm.call_count == 1
