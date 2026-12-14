import asyncio
import base64
import gc
import json
import sys
from unittest.mock import Mock

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from site_desk import access, cli, server
from site_desk import search_api as api


@pytest.fixture
def cloud(monkeypatch, tmp_path):
    monkeypatch.setenv("SITE_DESK_STATE_DIR", str(tmp_path))
    slots = {}
    monkeypatch.setattr(
        api.keyring, "get_password", lambda service, slot: slots.get(slot)
    )
    monkeypatch.setattr(
        api.keyring,
        "set_password",
        lambda service, slot, value: slots.update({slot: value}),
    )
    monkeypatch.setattr(
        api.keyring, "delete_password", lambda service, slot: slots.pop(slot)
    )
    calls = []
    xml = """<yandexsearch><response><results><grouping>
    <group><doc><url>https://other.example.org/</url><title>Other</title></doc></group>
    <group><doc><url>https://www.example.ru/a2</url><title>Print <hlword>A2</hlword></title>
    <passages><passage>Print <hlword>here</hlword></passage></passages></doc></group>
    <group><doc><url>https://example.ru.test.org/</url></doc></group>
    </grouping></results></response></yandexsearch>"""
    replies = {
        "getRegionsTree": {"regions": [{"id": "213", "label": "Москва"}]},
        "search": {"rawData": base64.b64encode(xml.encode()).decode()},
    }

    def http(method, url, *, headers, json, follow_redirects, trust_env, **kwargs):
        assert method == "POST" and url.startswith(api.ENDPOINT)
        assert (
            headers["Authorization"] == "Api-Key fixture-only"
            and not follow_redirects
            and not trust_env
        )
        assert json["folderId"] == "test-folder"
        calls.append((url.removeprefix(api.ENDPOINT), json))
        data = replies.get(url.rsplit("/", 1)[1], {"results": []})
        if isinstance(data, Exception):
            raise data
        if isinstance(data, int):
            return httpx.Response(data, json={"message": "fixture-only"})
        return httpx.Response(200, json=data)

    monkeypatch.setattr(access.httpx, "request", http)
    return calls, replies, slots


def test_visibility_requires_exact_once_approved_plan(cloud):
    calls, _, _ = cloud
    args = {
        "site_url": "https://example.ru",
        "queries": ["печать", "А2", "печать"],
        "region": 213,
    }
    api.save_connection("test-folder", "fixture-only")
    preview = call("search_visibility", **args)
    assert preview["planned_requests"] == 2 and api.PRICING in preview["billing"]
    assert not calls
    approved = {"plan_id": preview["plan_id"], "max_paid_requests": 2}
    for override in (
        {"region": 1},
        {"queries": ["А3", "A4"]},
        {"max_paid_requests": 1},
    ):
        with pytest.raises(ToolError):
            call("search_visibility", **{**args, **approved, **override})
    assert not calls
    result = call("search_visibility", **args, **approved)
    assert (
        len(calls) == 2 and result["attempted"] == 2 and result["status"] == "complete"
    )
    assert result["queries"][0]["site_positions"] == [2]
    assert "fixture-only" not in str(result)
    assert {r["domain"]: r["queries"] for r in result["competitors"]} == {
        "other.example.org": 2,
        "example.ru.test.org": 2,
    }
    with pytest.raises(ToolError):
        call("search_visibility", **args, **approved)
    assert len(calls) == 2


def test_visibility_stops_on_timeout_and_rejects_a_new_connection(cloud):
    calls, replies, _ = cloud
    args = {"site_url": "https://example.ru", "queries": ["x", "y"], "region": 213}
    api.save_connection("test-folder", "fixture-only")
    old = call("search_visibility", **args)
    api.save_connection("test-folder", "fixture-only")
    with pytest.raises(ToolError):
        call("search_visibility", **args, plan_id=old["plan_id"], max_paid_requests=2)
    assert not calls
    replies["search"] = httpx.ReadTimeout("fixture-only")
    fresh = call("search_visibility", **args)
    result = call(
        "search_visibility", **args, plan_id=fresh["plan_id"], max_paid_requests=2
    )
    assert result["status"] == "uncertain" and result["attempted"] == len(calls) == 1
    assert result["unattempted"] == 1 and "fixture-only" not in str(result)


def test_terminal_warning_and_free_activation(monkeypatch, capsys, cloud):
    calls, replies, slots = cloud
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(
        sys, "argv", ["ya-webmaster", "connect", "wordstat", "--terminal"]
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "нет")
    monkeypatch.setattr(cli.getpass, "getpass", Mock(side_effect=AssertionError))
    cli.main()
    notice = capsys.readouterr().out
    assert "пополните" in notice and "Wordstat" in notice and api.PRICING in notice
    assert not calls and not slots

    def connect():
        answers = iter(["да", "test-folder"])
        monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
        monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "fixture-only")
        cli.main()

    replies["getRegionsTree"] = 403
    with pytest.raises(SystemExit):
        connect()
    assert not slots and "fixture-only" not in capsys.readouterr().err
    replies["getRegionsTree"] = {"regions": [{"id": "213"}]}
    connect()
    assert (
        api.configured()
        and [path for path, _ in calls] == ["wordstat/getRegionsTree"] * 2
    )
    monkeypatch.setattr(sys, "argv", ["ya-webmaster", "disconnect", "search-api"])
    cli.main()
    assert not api.configured()


def call(tool, **args):
    content = asyncio.run(server.mcp.call_tool(tool, args))
    return json.loads(content[0].text)


def test_search_and_wordstat_tools(cloud):
    calls, replies, _ = cloud
    api.save_connection("test-folder", "fixture-only")
    result = call(
        "yandex_web_search",
        query="печать А2",
        site_url="https://example.ru",
        region=213,
    )
    assert result["site_positions"] == [2] and result["scope"] == "web"
    assert (
        result["results"][1]["title"] == "Print A2"
        and result["results"][1]["snippet"] == "Print here"
    )
    assert (
        calls[-1][0] == "web/search"
        and calls[-1][1]["query"]["queryText"] == "печать А2"
    )
    assert (
        calls[-1][1]["region"] == "213"
        and calls[-1][1]["responseFormat"] == "FORMAT_XML"
    )
    result = call(
        "yandex_web_search",
        query="печать А2",
        site_url="https://example.ru",
        within_site=True,
    )
    assert (
        result["scope"] == "site"
        and calls[-1][1]["query"]["queryText"] == "site:example.ru печать А2"
    )
    call("wordstat_top", phrase="печать", regions=["213"], limit=15)
    assert calls[-1] == (
        "wordstat/topRequests",
        {
            "folderId": "test-folder",
            "phrase": "печать",
            "regions": ["213"],
            "numPhrases": 15,
            "devices": ["DEVICE_ALL"],
        },
    )
    call(
        "wordstat_dynamics",
        phrase="печать",
        start="2026-09-01",
        end="2026-09-30",
        period="MONTHLY",
    )
    assert calls[-1][1]["fromDate"] == "2026-09-01T00:00:00Z"
    call("wordstat_regions", phrase="печать", region_type="CITIES")
    assert calls[-1][1]["region"] == "REGION_CITIES"
    call("wordstat_region_tree")
    assert [p for p, _ in calls][-3:] == [
        "wordstat/dynamics",
        "wordstat/regions",
        "wordstat/getRegionsTree",
    ]

    replies["search"] = httpx.ReadTimeout("fixture-only")
    before = len(calls)
    with pytest.raises(ToolError, match="Связь с Yandex Search API прервана") as error:
        call("yandex_web_search", query="печать")
    assert "fixture-only" not in str(error.value) and len(calls) == before + 1
    replies["search"] = {"rawData": "broken"}
    with pytest.raises(ToolError, match="формат"):
        call("yandex_web_search", query="печать")


def test_no_cloud_or_invalid_input(cloud):
    calls, _, _ = cloud
    with pytest.raises(ToolError, match="пополните") as error:
        call("wordstat_top", phrase="печать")
    assert api.PRICING in str(error.value)
    for name, args in [
        ("wordstat_top", {"phrase": " "}),
        ("yandex_web_search", {"query": "x", "within_site": True}),
        (
            "wordstat_dynamics",
            {
                "phrase": "x",
                "period": "MONTHLY",
                "start": "2026-01-02",
                "end": "2026-02-01",
            },
        ),
    ]:
        with pytest.raises(ToolError):
            call(name, **args)
    assert not calls


def test_wizard_warns_before_any_network(monkeypatch, cloud):
    tk = pytest.importorskip("tkinter")
    from tkinter import ttk

    from site_desk import wizard

    gc.collect()
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("No display available")
    root.withdraw()
    open_link = Mock(return_value=True)
    monkeypatch.setattr(tk, "Tk", lambda: root)
    monkeypatch.setattr(wizard.webbrowser, "open", open_link)
    monkeypatch.setattr(root, "mainloop", lambda: None)
    try:
        wizard.window()
        box = root.winfo_children()[0]

        def controls():
            return {
                w.cget("text"): w
                for w in box.winfo_children()
                if isinstance(w, (ttk.Button, ttk.Label))
            }

        controls()["Подключить Поиск и Вордстат (платно)"].invoke()
        assert api.BILLING in controls()
        controls()["Открыть тарифы Яндекса"].invoke()
        open_link.assert_called_once_with(api.PRICING)
        assert not cloud[0] and not cloud[2]
    finally:
        root.destroy()
