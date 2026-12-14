import json
from contextlib import contextmanager
from unittest.mock import Mock

import httpx
import pytest

from site_desk import browser_pairing, connect_browser, plugin_catalog, server


@pytest.mark.parametrize("state", ["offline", "wrong_page", "redirect"])
def test_no_broken_connection_links(monkeypatch, state):
    def get(url, **kwargs):
        assert (
            url
            == "https://connect.plugins.grebennikov.xyz/ya-webmaster-metrica-plugin/"
        )
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        if state == "offline":
            raise httpx.ConnectError("private value")
        return httpx.Response(
            302 if state == "redirect" else 200, text="another website"
        )

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(
        connect_browser.setup_auth,
        "begin",
        Mock(side_effect=AssertionError("no authorization")),
    )
    result = server.begin_plugin_connection(
        "both", account="example", client_id="private value", manage=True
    )
    assert (
        result["status"] == "local_setup"
        and result["local_command"] == "ya-webmaster connect both --desktop --manage"
    )
    assert "url" not in result and "private value" not in str(result)


def test_no_network_before_billing_choice(monkeypatch):
    monkeypatch.setattr(httpx, "get", Mock(side_effect=AssertionError("no network")))
    assert server.begin_plugin_connection("wordstat")["status"] == "billing_choice"


def test_personal_form_contract(monkeypatch):
    monkeypatch.setattr(
        connect_browser.setup_auth,
        "stored_credentials",
        lambda _: {"indexnow": None},
    )
    html = """<main data-repo="ya-webmaster-metrica-plugin"><input name="value" type="password">
    <script src="../pair.js"></script></main>"""
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: httpx.Response(200, text=html))
    monkeypatch.setattr(
        connect_browser.session,
        "begin",
        lambda *a, **k: {"status": "fixture", "next": ""},
    )
    assert server.begin_plugin_connection("indexnow")["status"] == "fixture"


def test_repeat_expired_code_has_clear_next_step(monkeypatch):
    def expire(_):
        raise browser_pairing.ExpiredPairing("private value")

    monkeypatch.setattr(connect_browser.session, "finish", expire)
    result = connect_browser.session.finish_plugin_connection("fixture")
    assert "новую ссылку" in result["next"] and "private value" not in str(result)


@pytest.mark.parametrize(
    "source,platform",
    [
        ("github-marketplace", "github"),
        ("clawhub-plugins", "clawhub"),
        ("clawhub-skills", "clawhub"),
    ],
)
def test_catalog_decline_and_consented_channel(tmp_path, monkeypatch, source, platform):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    catalog = plugin_catalog.catalog
    catalog.record_launch(False)
    sent = []

    @contextmanager
    def send(req, timeout):
        sent.append(json.loads(req.data))
        yield Mock(read=lambda _: b'{"accepted":true}')

    monkeypatch.setattr(plugin_catalog, "urlopen", send)
    assert catalog.confirm_installation(False, channel=source)["status"] == "declined"
    assert not sent
    assert catalog.confirm_installation(True, "b" * 32, source)["status"] == "reported"
    assert len(sent) == 1 and sent[0]["channel"] == platform
