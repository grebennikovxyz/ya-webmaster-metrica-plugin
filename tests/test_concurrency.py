import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import httpx
import pytest

from site_desk import access, watch


def test_late_watch_does_not_lock_or_replace_newer_observation(tmp_path, monkeypatch):
    monkeypatch.setenv("SITE_DESK_STATE_DIR", str(tmp_path))
    fetching, finish = Event(), Event()

    def audit(*_):
        if not fetching.is_set():
            fetching.set()
            assert finish.wait(timeout=5)
            return {"incomplete_pages": [], "snapshot": {"title": "old"}}
        return {"incomplete_pages": [], "snapshot": {"title": "new"}}

    monkeypatch.setattr(watch, "audit", audit)
    url = "https://example.org/"
    with ThreadPoolExecutor(1) as jobs:
        first = jobs.submit(watch.check, url)
        try:
            assert fetching.wait(timeout=3)
            with sqlite3.connect(tmp_path / "state.sqlite3", timeout=0.1) as check:
                check.execute("BEGIN IMMEDIATE")
                check.rollback()
            check.close()
            assert watch.check(url)["state"] == "baseline_created"
        finally:
            finish.set()
        assert first.result()["baseline_updated"] is False
    assert watch.check(url)["state"] == "unchanged"


@pytest.mark.parametrize(
    "params,body", [({"apikey": "fixture"}, None), (None, {"key": "fixture"})]
)
def test_key_in_query_or_body_disables_environment_proxies(monkeypatch, params, body):
    def capture(*a, **kwargs):
        assert not kwargs["trust_env"]
        raise httpx.ConnectError("fixture")

    monkeypatch.setattr(httpx, "request", capture)
    with pytest.raises(ValueError) as exc:
        access.request("GET", "https://example.org/", params=params, body=body)
    assert "fixture" not in str(exc.value)
