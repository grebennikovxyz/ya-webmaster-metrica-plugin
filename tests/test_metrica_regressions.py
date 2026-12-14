import pytest

from site_desk import analytics

HOME = "https://shop.example.org/"


@pytest.fixture(autouse=True)
def isolate_state(monkeypatch, tmp_path):
    monkeypatch.setenv("SITE_DESK_STATE_DIR", str(tmp_path))


def test_mirror_matches_include_legacy_and_current_shapes(monkeypatch):
    rows = [
        {
            "id": 11,
            "name": "Shop",
            "site2": {"site": "example.org"},
            "mirrors2": [{"site": "HTTPS://SHOP.EXAMPLE.ORG./"}],
            "mirrors": ["www.example.org"],
        },
        {
            "id": 12,
            "name": "Cart",
            "site": "other.example.org",
            "mirrors": ["shop.example.org"],
        },
    ]

    def met(method, path, **kwargs):
        assert (method, path) == ("GET", "/counters")
        assert kwargs["params"]["field"] == "mirrors"
        return {"counters": rows}

    monkeypatch.setattr(analytics, "met", met)
    result = analytics.ensure_counter(HOME, "Shop", "UTC", False)
    assert result["created"] is False
    assert result["existing"] == rows
    assert analytics.counter_domains(rows[0]) == {
        "example.org",
        "www.example.org",
        "shop.example.org",
    }


def test_details_recover_missing_mirror_without_exposing_counter_code(monkeypatch):
    row = {"id": 123, "site": "example.org", "name": "Main"}

    def met(method, path, **kwargs):
        assert method == "GET"
        if path == "/counters":
            return {"counters": [row]}
        assert path == "/counter/123"
        assert kwargs["params"]["field"] == "mirrors"
        return {
            "counter": {
                **row,
                "mirrors2": [{"site": "shop.example.org"}],
                "time_zone_name": "Europe/Moscow",
                "code": "unrelated installation code",
            }
        }

    monkeypatch.setattr(analytics, "met", met)
    result = analytics.ensure_counter(HOME, "Shop", "UTC", False)
    assert result["created"] is False
    assert result["existing"][0]["mirrors2"] == [{"site": "shop.example.org"}]
    assert "code" not in result["existing"][0]
    assert analytics.counter_info(123)["time_zone_name"] == "Europe/Moscow"


@pytest.mark.parametrize("extra", [{}, {"mirrors": None}, {"mirrors2": [{}]}])
def test_counter_with_unconfirmed_mirrors_never_triggers_creation(monkeypatch, extra):
    row = {"id": 123, "site": "example.org", **extra}

    def met(method, path, **kwargs):
        assert method == "GET", "Missing mirror data must block creation"
        return {"counters": [row]} if path == "/counters" else {"counter": row}

    monkeypatch.setattr(analytics, "met", met)
    result = analytics.ensure_counter(HOME, "Shop", "UTC", False)
    assert result["created"] is False
    assert result["status"] == "incomplete"
    assert result["unchecked_counter_ids"] == [123]


def test_confirmed_empty_mirrors_allow_creation_for_distinct_host(monkeypatch):
    def met(method, path, **kwargs):
        assert path == "/counters"
        if method == "GET":
            return {
                "counters": [{"site": "www.shop.example.org", "id": 1, "mirrors2": []}]
            }
        assert method == "POST"
        assert kwargs["body"]["counter"]["site2"] == {"site": "shop.example.org"}
        return {"counter": {"id": 123}}

    monkeypatch.setattr(analytics, "met", met)
    assert analytics.ensure_counter(HOME, "Shop", "UTC", False)["created"] is True


def test_short_counter_page_still_follows_reported_total(monkeypatch):
    def met(method, path, **kwargs):
        assert method == "GET"
        index = kwargs["params"]["offset"]
        assert index in (1, 2)
        site = "example.org" if index == 1 else "shop.example.org"
        return {"rows": 2, "counters": [{"id": index, "site": site, "mirrors": []}]}

    monkeypatch.setattr(analytics, "met", met)
    result = analytics.ensure_counter(HOME, "Shop", "UTC", False)
    assert [item["id"] for item in result["existing"]] == [2]


def test_empty_counter_page_with_unread_rows_blocks_creation(monkeypatch):
    def met(method, path, **kwargs):
        assert method == "GET"
        return {"rows": 1, "counters": []}

    monkeypatch.setattr(analytics, "met", met)
    with pytest.raises(ValueError, match="incomplete"):
        analytics.ensure_counter(HOME, "Shop", "UTC", False)


def test_repeated_counter_on_next_page_cannot_hide_a_mirror(monkeypatch):
    def met(method, path, **kwargs):
        assert method == "GET"
        return {
            "rows": 2,
            "counters": [{"id": 1, "site": "example.org", "mirrors2": []}],
        }

    monkeypatch.setattr(analytics, "met", met)
    with pytest.raises(ValueError, match="incomplete"):
        analytics.ensure_counter(HOME, "Shop", "UTC", False)


def test_normalized_counter_domain_is_a_valid_idn_segment(report_api):
    queries = report_api(lambda _: {"data": [], "total_rows": 0})
    hosts = analytics.counter_domains({"site": "ПРИМЕР.РФ", "mirrors": []})
    assert hosts == {"xn--e1afmkfd.xn--p1ai"}
    analytics.report(11, "2025-12-01", "2025-12-31", "days", landing_domain="пример.рф")
    assert queries[0]["filters"] == "ym:s:startURLDomain=='xn--e1afmkfd.xn--p1ai'"


@pytest.fixture
def report_api(monkeypatch):
    queries = []

    def serve(response):
        def request(method, url, *, token, params):
            assert method == "GET"
            queries.append(params)
            return response(params)

        monkeypatch.setattr(analytics, "request", request)
        return queries

    monkeypatch.setattr(analytics, "credential", lambda service: "fixture")
    return serve


def test_all_days_available_once_with_unsampled_pages(report_api):
    def response(params):
        index = params.get("offset", 1) - 1
        return {
            "data": list(range(365))[index : index + params["limit"]],
            "total_rows": 365,
            "sampled": False,
            "totals": [1700],
        }

    queries = report_api(response)
    values = []
    for offset, count, following in [
        (1, 100, 101),
        (101, 100, 201),
        (201, 100, 301),
        (301, 65, None),
    ]:
        page = analytics.report(123, "2025-01-01", "2025-12-31", "days", offset=offset)
        assert page["returned_rows"] == count
        assert page["offset"] == offset and page["limit"] == 100
        assert page["total_rows"] == 365 and page["totals"] == [1700]
        assert page["next_offset"] == following
        assert page["truncated"] is (following is not None)
        assert page["has_more"] == page["truncated"]
        assert page["sampled"] is False
        values.extend(page["data"])
    assert values == list(range(365))
    assert all(query["sort"] == "-ym:s:visits,ym:s:date" for query in queries)


def test_sampled_final_page_preserves_lag_and_privacy_metadata(report_api):
    flags = {
        "sampled": True,
        "sample_share": 0.2,
        "sample_space": 2000,
        "sample_size": 400,
        "contains_sensitive_data": True,
        "data_lag": 360,
        "total_rows_rounded": False,
    }
    report_api(lambda _: {"data": [1], "total_rows": 1, **flags})
    page = analytics.report(123, "2025-12-01", "2025-12-31", "landing")
    assert page["next_offset"] is None and page["truncated"] is False
    assert flags.items() <= page.items()


def test_rounded_total_allows_another_full_page(report_api):
    report_api(lambda _: {"data": [1, 2], "total_rows": 2, "total_rows_rounded": True})
    page = analytics.report(123, "2025-12-01", "2025-12-31", "landing", limit=2)
    assert page["next_offset"] == 3


def test_short_report_page_continues_after_actual_row_count(report_api):
    report_api(lambda _: {"data": [5, 6], "total_rows": 20})
    page = analytics.report(123, "2025-12-01", "2025-12-31", "days", offset=5, limit=10)
    assert page["next_offset"] == 7


def test_empty_page_with_known_unread_rows_cannot_loop(report_api):
    report_api(lambda _: {"data": [], "total_rows": 20})
    with pytest.raises(ValueError, match="incomplete"):
        analytics.report(123, "2025-12-01", "2025-12-31", "landing")


def test_yandex_organic_segment_uses_exact_host_and_keeps_goals_separate(report_api):
    queries = report_api(lambda _: {"data": [], "total_rows": 0})
    page = analytics.report(
        123,
        "2025-01-01",
        "2025-01-31",
        "landing_url",
        7,
        goal_ids=[8, 7],
        landing_domain="WWW.Shop.Example.org.",
        yandex_organic=True,
        device="mobile",
        limit=250,
    )
    [params] = queries
    assert params["filters"].split(" AND ") == [
        "ym:s:startURLDomain=='www.shop.example.org'",
        "ym:s:lastTrafficSource=='organic'",
        "ym:s:lastSourceEngine=='organic.yandex'",
        "ym:s:deviceCategory=='mobile'",
    ]
    assert params["dimensions"] == "ym:s:startURL"
    assert params["limit"] == 250 and params["offset"] == 1
    assert (
        page["metrics"]
        == params["metrics"].split(",")
        == [
            "ym:s:visits",
            "ym:s:users",
            "ym:s:bounceRate",
            "ym:s:goal7reaches",
            "ym:s:goal7conversionRate",
            "ym:s:goal7visits",
            "ym:s:goal8reaches",
            "ym:s:goal8conversionRate",
            "ym:s:goal8visits",
        ]
    )
    assert page["next_offset"] is None


def test_old_single_goal_call_without_a_segment_preserves_paths(report_api):
    queries = report_api(lambda _: {"data": [], "total_rows": 0})
    analytics.report(123, "2025-01-01", "2025-01-31", "landing", 42)
    [params] = queries
    assert "filters" not in params
    assert params["dimensions"] == "ym:s:startURLPath"
    assert params["metrics"].split(",")[-3:] == [
        "ym:s:goal42reaches",
        "ym:s:goal42conversionRate",
        "ym:s:goal42visits",
    ]


@pytest.mark.parametrize(
    "invalid",
    [
        {"offset": 0},
        {"offset": True},
        {"limit": 0},
        {"limit": 1001},
        {"limit": 0.5},
        {"goal_ids": [1, 2, 3, 4, 5, 6]},
        {"goal_ids": [False, 3]},
        {"goal_ids": [0]},
        {"landing_domain": ""},
        {"landing_domain": "shop.example.org/contact"},
        {"landing_domain": "shop.example.org'OR'1'=='1"},
        {"landing_domain": "*.example.org"},
        {"device": "mobile' OR '1"},
        {"yandex_organic": "false"},
    ],
)
def test_invalid_report_parameters_are_rejected_before_request(report_api, invalid):
    report_api(lambda _: pytest.fail("Invalid parameters reached API"))
    with pytest.raises(ValueError):
        analytics.report(123, "2025-01-01", "2025-01-31", "landing", **invalid)
