"""Local-only connection, billing consent and credential consistency checks."""

import gc
import json
import sys

import keyring
import pytest
from keyring.errors import PasswordDeleteError

from site_desk import (
    access,
    browser_pairing,
    cli,
    connect_browser,
    search_api,
    setup_auth,
    wizard,
)


@pytest.fixture
def slots(monkeypatch, tmp_path):
    monkeypatch.setenv("SITE_DESK_STATE_DIR", str(tmp_path))
    for name in access.SERVICES.values():
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(connect_browser, "form_available", lambda: True)
    values = {}
    monkeypatch.setattr(keyring, "get_password", lambda name, slot: values.get(slot))
    monkeypatch.setattr(
        keyring, "set_password", lambda name, slot, value: values.update({slot: value})
    )
    monkeypatch.setattr(keyring, "delete_password", lambda name, slot: values.pop(slot))
    return values


def run_cli(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["ya-webmaster", *args])
    try:
        return cli.main() or 0
    except SystemExit as exc:
        return exc.code


@pytest.mark.parametrize("service", ["wordstat", "search-api"])
def test_mcp_requires_informed_choice_before_opening_form(service):
    answer = connect_browser.begin_plugin_connection(service)
    assert answer["status"] == "billing_choice" and "url" not in answer
    assert "пополн" in answer["message"].lower()
    assert search_api.PRICING in answer["message"]
    assert "общ" in answer["message"].lower()
    assert "--desktop" in str(answer)


@pytest.mark.parametrize("service", ["wordstat", "search-api"])
def test_cli_refusal_stops_before_folder_or_key(monkeypatch, capsys, service):
    answers = iter(["нет"])

    def refuse(prompt):
        before_consent = capsys.readouterr().out
        assert "пополн" in before_consent.lower()
        assert search_api.PRICING in before_consent
        assert "--desktop" in before_consent
        return next(answers)

    monkeypatch.setattr("builtins.input", refuse)
    assert run_cli(monkeypatch, "connect", service) == 0


@pytest.mark.parametrize("service", ["geocoder", "router", "indexnow"])
def test_environment_override_only_names_variable(monkeypatch, service):
    name = access.SERVICES[service]
    monkeypatch.setenv(name, "fixture-secret")
    with pytest.raises(setup_auth.SetupError) as exc:
        setup_auth.stored_credentials((service,))
    assert name in str(exc.value) and "fixture-secret" not in str(exc.value)


def test_browser_failure_reaches_cli_exit_code(monkeypatch, slots, capsys):
    monkeypatch.setattr(
        connect_browser.session,
        "begin",
        lambda context: {"url": "https://example.invalid/", "next": ""},
    )
    monkeypatch.setattr(browser_pairing.webbrowser, "open", lambda link: True)
    monkeypatch.setattr(browser_pairing, "getpass", lambda prompt: "invalid-code")
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    assert run_cli(monkeypatch, "connect", "indexnow") == 1
    printed = capsys.readouterr().out
    assert "connection_failed" in printed and "invalid-code" not in printed
    assert not slots


def test_both_with_management_reaches_oauth(monkeypatch, slots, capsys):
    def begin(account, services, client_id, manage):
        assert services == ("webmaster", "metrica")
        assert manage
        return setup_auth.Authorization(account, services, client_id, "fixture", manage)

    monkeypatch.setattr(setup_auth, "begin", begin)
    monkeypatch.setattr("builtins.input", lambda prompt: "a" * 32)
    monkeypatch.setattr(
        connect_browser.session, "begin", lambda context, url: context["auth"]
    )

    def interactive(start):
        auth = start()
        assert auth["account"] == "example"
        return 0

    monkeypatch.setattr(connect_browser.session, "interactive", interactive)
    assert (
        run_cli(monkeypatch, "connect", "both", "--account", "example", "--manage") == 0
    )
    assert "connect both --desktop --manage" in capsys.readouterr().out


def test_terminal_both_stores_one_token_for_each_service(monkeypatch, slots):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "fixture-token")
    assert run_cli(monkeypatch, "connect", "both", "--terminal") == 0
    assert slots == {"webmaster": "fixture-token", "metrica": "fixture-token"}


@pytest.mark.parametrize(
    "args",
    [
        ("router", "--desktop"),
        ("geocoder", "--desktop"),
        ("indexnow", "--desktop"),
        ("wordstat", "--desktop", "--manage"),
        ("search-api", "--desktop", "--manage"),
        ("webmaster", "--terminal", "--manage"),
        ("both", "--terminal", "--account", "example"),
        ("wordstat", "--desktop", "--account", "example"),
        ("both", "--desktop", "--terminal"),
        ("--manage",),  # The prompt chooses a service without OAuth support.
    ],
)
def test_reject_incompatible_options_before_opening_anything(monkeypatch, args):
    monkeypatch.setattr(wizard, "window", lambda *args: pytest.fail("opened desktop"))
    monkeypatch.setattr("builtins.input", lambda prompt: "indexnow")
    monkeypatch.setattr(
        connect_browser.session,
        "interactive",
        lambda begin: pytest.fail("opened browser"),
    )
    assert run_cli(monkeypatch, "connect", *args) == 2


def test_desktop_both_accepts_manage(monkeypatch):
    opened = []
    monkeypatch.setattr(wizard, "window", lambda *options: opened.append(options))
    assert run_cli(monkeypatch, "connect", "both", "--desktop", "--manage") == 0
    assert opened == [("", "both", True)]


def test_terminal_refuses_hidden_environment_override(monkeypatch, slots, capsys):
    name = access.SERVICES["geocoder"]
    monkeypatch.setenv(name, "fixture-secret")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "shadowed-token")
    assert run_cli(monkeypatch, "connect", "geocoder", "--terminal") == 1
    assert not slots
    failure = capsys.readouterr().err
    assert name in failure and "fixture-secret" not in failure


@pytest.mark.parametrize("failure", ["exception", "ignored", "unreadable"])
def test_disconnect_verifies_deletion_and_masks_errors(
    monkeypatch, slots, capsys, failure
):
    slots["search-api"] = "fixture-secret"

    def fail(*args):
        raise PasswordDeleteError("fixture-secret")

    if failure == "unreadable":
        monkeypatch.setattr(keyring, "get_password", fail)
    else:
        monkeypatch.setattr(
            keyring,
            "delete_password",
            fail if failure == "exception" else lambda *args: None,
        )
    assert run_cli(monkeypatch, "disconnect", "wordstat") == 1
    assert slots["search-api"] == "fixture-secret"
    output = capsys.readouterr()
    assert "fixture-secret" not in output.out + output.err
    assert "хранилищ" in output.err


def test_disconnect_reports_active_environment_after_local_deletion(
    monkeypatch, slots, capsys
):
    name = access.SERVICES["indexnow"]
    monkeypatch.setenv(name, "fixture-secret")
    slots["indexnow"] = "fixture-secret"
    assert run_cli(monkeypatch, "disconnect", "indexnow") == 1
    assert not slots
    output = capsys.readouterr()
    assert name in output.err and "fixture-secret" not in output.out + output.err


@pytest.fixture
def open_form(monkeypatch, slots):
    # Keep the plugin context and handler real; replace only the GP1 transport and provider.
    def start(context):
        return {"status": "key_required", "next": "", "context": context}

    monkeypatch.setattr(connect_browser.session, "begin", start)
    monkeypatch.setattr(
        search_api, "request", lambda *args, **kwargs: {"regions": [{"id": "213"}]}
    )

    def open_cloud(service="wordstat", folder="folder-a"):
        return connect_browser.begin_plugin_connection(
            service, folder_id=folder, enable_paid=True
        )

    return open_cloud


def test_form_identifies_shared_folder_and_local_alternative(open_form):
    answer = open_form()
    assert "folder-a" in answer["next"] and "общ" in answer["next"].lower()
    assert "--desktop" in answer["local_command"]


def test_reject_invalid_folder_without_echoing_it(open_form):
    with pytest.raises(search_api.SearchAPIError) as error:
        open_form(folder="bad\nfixture-secret")
    assert "fixture-secret" not in str(error.value)


def test_provider_validation_failure_never_echoes_key(monkeypatch):
    def unavailable(*args, **kwargs):
        raise ValueError("fixture-secret")

    monkeypatch.setattr(search_api, "request", unavailable)
    with pytest.raises(search_api.SearchAPIError) as error:
        search_api.check_connection("folder-a", "fixture-secret")
    assert "fixture-secret" not in str(error.value)


def test_browser_setup_failure_never_prints_backend_message(monkeypatch, slots, capsys):
    def unavailable(*args):
        raise RuntimeError("fixture-secret")

    monkeypatch.setattr(keyring, "get_password", unavailable)
    monkeypatch.setattr(connect_browser.session, "interactive", lambda begin: begin())
    assert run_cli(monkeypatch, "connect", "indexnow") == 1
    failure = capsys.readouterr().err
    assert "хранилищ" in failure and "fixture-secret" not in failure


def test_failed_terminal_store_never_echoes_key(monkeypatch, open_form, capsys):
    def unavailable(*args):
        raise RuntimeError("fixture-secret")

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    answers = iter(["да", "folder-a"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "fixture-secret")
    monkeypatch.setattr(keyring, "set_password", unavailable)
    assert run_cli(monkeypatch, "connect", "wordstat", "--terminal") == 1
    failure = capsys.readouterr().err
    assert "хранилищ" in failure and "fixture-secret" not in failure


def test_older_wordstat_form_cannot_replace_new_search_credentials(open_form, slots):
    old = open_form()
    new = open_form("search-api", "folder-b")
    connect_browser.apply(None, new["context"], {"value": "fixture-b"})
    with pytest.raises(browser_pairing.PairingConflict):
        connect_browser.apply(None, old["context"], {"value": "fixture-a"})
    assert json.loads(slots["search-api"]) == ["folder-b", "fixture-b"]


@pytest.mark.parametrize("already_saved", [True, False])
def test_disconnect_invalidates_pending_forms_even_without_a_key(
    monkeypatch, open_form, slots, capsys, already_saved
):
    if already_saved:
        search_api.save_connection("folder-b", "fixture-b")
    old = open_form()
    assert run_cli(monkeypatch, "disconnect", "search-api") == 0
    if not already_saved:
        assert "отсутств" in capsys.readouterr().out.lower()
    with pytest.raises(browser_pairing.PairingConflict):
        connect_browser.apply(None, old["context"], {"value": "fixture-a"})
    assert not slots


def test_terminal_rechecks_revision_after_provider_check(monkeypatch, slots, capsys):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    answers = iter(["да", "folder-a"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "fixture-a")

    def concurrent_update(*args, **kwargs):
        search_api.save_connection("folder-b", "fixture-b")
        return {"regions": [{"id": "213"}]}

    monkeypatch.setattr(search_api, "request", concurrent_update)
    assert run_cli(monkeypatch, "connect", "wordstat", "--terminal") == 1
    assert "изменил" in capsys.readouterr().err
    assert json.loads(slots["search-api"]) == ["folder-b", "fixture-b"]


def test_legacy_form_without_revision_cannot_replace_credentials(open_form, slots):
    search_api.save_connection("folder-b", "fixture-b")
    legacy = {"service": "search-api", "folder": "folder-a"}
    with pytest.raises(browser_pairing.PairingConflict):
        connect_browser.apply(None, legacy, {"value": "fixture-a"})
    assert json.loads(slots["search-api"]) == ["folder-b", "fixture-b"]


def test_desktop_rejects_update_since_opening(monkeypatch, slots, open_form):
    tk = pytest.importorskip("tkinter")
    from tkinter import ttk

    gc.collect()
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("No display available")
    root.withdraw()
    monkeypatch.setattr(tk, "Tk", lambda: root)
    observed = []

    def wait_for_result():
        box = root.winfo_children()[0]
        text = " ".join(
            widget.cget("text")
            for widget in box.winfo_children()
            if isinstance(widget, (ttk.Label, ttk.Button))
        )
        if "изменил" in text or "Готово" in text:
            observed.append(text)
            root.destroy()
        else:
            root.after(50, wait_for_result)

    def submit_old_form():
        box = root.winfo_children()[0]
        folder, secret = [
            child
            for row in box.winfo_children()
            for child in row.winfo_children()
            if isinstance(child, ttk.Entry)
        ]
        folder.insert(0, "folder-a")
        secret.insert(0, "fixture-a")
        search_api.save_connection("folder-b", "fixture-b")
        button = box.winfo_children()[-1].winfo_children()[-1]
        button.invoke()
        root.after(50, wait_for_result)

    root.after(20, submit_old_form)
    root.after(5000, root.destroy)
    wizard.window(service="wordstat")
    assert json.loads(slots["search-api"]) == ["folder-b", "fixture-b"]
    assert observed and "изменил" in observed[0]
