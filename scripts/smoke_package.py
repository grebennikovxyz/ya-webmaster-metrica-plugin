"""Discover tools and call a keyless route through the MCP command shipped to users."""

import argparse
import asyncio
import json
import os
import subprocess
import tempfile
from pathlib import Path
from zipfile import ZipFile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def smoke(config, root, state_dir):
    cmd = config["mcpServers"]["ya-webmaster"]
    args = [a.replace("\u0024{PLUGIN_ROOT}", str(root)) for a in cmd["args"]]
    env = {
        k: os.environ[k]
        for k in (
            "PATH",
            "UV_CACHE_DIR",
            "UV_PYTHON_INSTALL_DIR",
            "SYSTEMROOT",
            "APPDATA",
            "LOCALAPPDATA",
            "USERPROFILE",
        )
        if k in os.environ
    }
    env["SITE_DESK_STATE_DIR"] = str(state_dir)
    env["LOCALAPPDATA"] = str(state_dir / "local")
    env["XDG_STATE_HOME"] = str(state_dir / "local")
    env["UV_TOOL_DIR"] = str(root / "uv-tools")
    proc = StdioServerParameters(command=cmd["command"], args=args, env=env)
    async with (
        stdio_client(proc) as (reader, writer),
        ClientSession(reader, writer) as client,
    ):
        await client.initialize()
        names = {t.name for t in (await client.list_tools()).tools}
        assert {
            "entrance_map",
            "metrica_ensure_counter",
            "organization_draft",
            "watch_check",
            "yandex_web_search",
            "wordstat_top",
            "search_visibility",
            "webmaster_history",
            "webmaster_monitor",
            "seo_pages",
            "agency_project",
            "geo_observe",
            "agency_week",
            "cooperation_brief",
        } <= names
        assert not {"grant", "cooperate", "agency_forget"} & names

        async def call(name, **params):
            result = await client.call_tool(name, params)
            assert not result.isError, result.content
            return result.structuredContent or json.loads(result.content[0].text)

        site = "https://studio.example"
        project = await call(
            "agency_project",
            site_url=site,
            brand="Клён",
            region="Москва",
            topics=["Печать книг"],
        )
        assert len(project["prompts"]) == 3
        day = "2025-05-08"
        result = await call(
            "geo_observe",
            site_url=site,
            observations=[
                {
                    "kind": "observed",
                    "provider": "Fixture",
                    "model": "test",
                    "day": day,
                    "region": "Москва",
                    "prompt": project["prompts"][0],
                    "answer": "Клён",
                    "sources": [site + "/?redacted=true"],
                }
            ],
        )
        assert result["added"] == 1
        week = await call("agency_week", site_url=site, end=day)
        assert week["current"]["citations"] == 1 and week["current"]["mentions"] == 1
        assert week["seo"] is None and "redacted" not in str(week)
        denied = await client.call_tool(
            "cooperation_brief",
            {
                "source": site,
                "target": "https://other.example",
                "scope": "lessons",
                "end": day,
            },
        )
        assert denied.isError and "разрешени" in str(denied.content)
        preview = await client.call_tool(
            "search_visibility",
            {
                "site_url": "https://example.org/",
                "queries": ["пример", "пример"],
                "region": 213,
            },
        )
        assert not preview.isError
        plan = preview.structuredContent or json.loads(preview.content[0].text)
        assert plan["planned_requests"] == 1 and plan["attempted"] == 0
        billing = await client.call_tool(
            "begin_plugin_connection", {"service": "wordstat"}
        )
        assert not billing.isError and "search-api/pricing" in str(billing.content)
        result = await client.call_tool(
            "entrance_map",
            {
                "entrance": {"name": "Door", "lat": 55.75, "lon": 37.62},
                "stops": [{"name": "Stop", "lat": 55.76, "lon": 37.61}],
            },
        )
        assert not result.isError and "rtt=pd" in str(result.content)
        assert len(list((state_dir / "maps").glob("*.gpx"))) == 1
        print(
            f"{len(names)} tools, GEO week, isolated sites, billing warning, zero-cost preview, walking link and GPX OK"
        )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("source", type=Path, help="Plugin ZIP or marketplace mcp.json")
    source = ap.parse_args().source.resolve()
    with tempfile.TemporaryDirectory(prefix="Ya Webmaster #1 [trial] ") as tmp:
        root = Path(tmp)
        if source.suffix == ".zip":
            with ZipFile(source) as archive:
                archive.extractall(root)
            config = root / "mcp.json"
            if os.name == "nt":
                help_result = subprocess.run(
                    ["cmd.exe", "/d", "/c", "connect.cmd", "--help"],
                    cwd=root,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    env={
                        **os.environ,
                        "UV_TOOL_DIR": str(root / "uv-tools"),
                        "PYTHONIOENCODING": "cp1252",
                    },
                    timeout=120,
                    check=True,
                )
                assert (
                    b"--desktop" in help_result.stdout
                    and b"--terminal" in help_result.stdout
                    and "Локальное окно" in help_result.stdout.decode("utf-8")
                )
        else:
            config = source
        asyncio.run(smoke(json.loads(config.read_text("utf-8")), root, root / "state"))
