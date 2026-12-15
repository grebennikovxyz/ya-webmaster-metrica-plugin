from unittest.mock import Mock

import pytest

from site_desk import search


def test_exact_host_selection():
    assert (
        search.webmaster_host_id("https://Shop.Example.org/page")
        == "https:shop.example.org:443"
    )
    assert (
        search.webmaster_host_id("http://www.example.org:80/")
        == "http:www.example.org:80"
    )


def test_history_has_dates_and_positions(monkeypatch):
    wm = Mock(return_value={"indicators": {}})
    monkeypatch.setattr(search, "wm", wm)
    search.history("https:example.org:443", "2026-11-01", "2026-11-28", "MOBILE")
    assert wm.call_args.args == (
        "GET",
        "/https:example.org:443/search-queries/all/history",
    )
    params = wm.call_args.kwargs["params"]
    assert "AVG_SHOW_POSITION" in params["query_indicator"]
    assert params["date_from"].startswith("2026-11-01")
    assert params["date_to"].startswith("2026-11-28")
    assert params["device_type_indicator"] == "MOBILE"
    with pytest.raises(ValueError):
        search.history("https:example.org:443", "2026-11-28", "2026-11-01")
    assert wm.call_count == 1
