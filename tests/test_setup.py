import base64
import gc
import hashlib
from contextlib import nullcontext
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from site_desk import setup_auth as auth

CLIENT = "a" * 32
ACCOUNT = "test-user@yandex.ru"


@pytest.fixture
def yandex(monkeypatch):
    responses = {
        f"https://oauth.yandex.ru/client/{CLIENT}/info": {"callback": auth.REDIRECT},
        "https://oauth.yandex.ru/token": {
            "access_token": "fixture-only",
            "scope": "metrika:read webmaster:hostinfo",
        },
        "https://login.yandex.ru/info": {"login": "test-user", "id": "7"},
        auth.WM: {"user_id": 7},
        auth.WM + "/7/hosts": {"hosts": []},
        auth.MET + "/counters": {"counters": []},
    }
    calls = []

    def reply(req):
        calls.append(req)
        data = responses[str(req.url).split("?")[0]]
        if isinstance(data, int):
            return httpx.Response(data, text="private-fixture-error")
        return httpx.Response(200, json=data)

    client = httpx.Client

    def offline(**kwargs):
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        return client(transport=httpx.MockTransport(reply), **kwargs)

    monkeypatch.setattr(auth.httpx, "Client", offline)
    return responses, calls


def test_readonly_authorization(yandex):
    _, calls = yandex
    attempt = auth.begin(ACCOUNT, auth.SCOPES, CLIENT)
    query = parse_qs(urlsplit(attempt.url()).query)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(attempt.verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    assert query["code_challenge"] == [challenge]
    assert query["scope"] == ["webmaster:hostinfo metrika:read"]
    assert query["login_hint"] == [ACCOUNT] and attempt.verifier not in attempt.url()
    assert auth.check_code(attempt, "1234567") == "fixture-only"
    assert [r.method for r in calls] == ["GET", "POST", "GET", "GET", "GET", "GET"]
    assert parse_qs(calls[1].content.decode())["code_verifier"] == [attempt.verifier]
    assert all("fixture-only" not in str(r.url) for r in calls)


def test_unsafe_redirect_rejected_before_login(yandex):
    responses, _ = yandex
    responses[f"https://oauth.yandex.ru/client/{CLIENT}/info"]["callback"] = (
        "https://example.org/"
    )
    with pytest.raises(auth.SetupError, match="Redirect URI"):
        auth.begin(ACCOUNT, auth.SCOPES, CLIENT)


@pytest.mark.parametrize(
    "issue", ["wrong_user", "excess_scope", "metrica_denied", "expired_code"]
)
def test_failed_validation_never_saves(monkeypatch, yandex, issue):
    responses, calls = yandex
    disk = Mock()
    monkeypatch.setattr(auth, "keyring", disk)
    attempt = auth.begin(ACCOUNT, auth.SCOPES, CLIENT)
    if issue == "wrong_user":
        responses["https://login.yandex.ru/info"]["login"] = "other-user"
    if issue == "excess_scope":
        responses["https://oauth.yandex.ru/token"]["scope"] += " metrika:write"
    if issue == "metrica_denied":
        responses[auth.MET + "/counters"] = 403
    if issue == "expired_code":
        responses["https://oauth.yandex.ru/token"] = 400
    with pytest.raises(auth.SetupError) as caught:
        auth.check_code(attempt, "1234567")
    assert "fixture" not in str(caught.value)
    disk.set_password.assert_not_called()
    if issue == "wrong_user":
        assert all(
            r.url.host not in ("api-metrika.yandex.net", "api.webmaster.yandex.net")
            for r in calls
        )


def test_partial_storage_failure_and_existing_credentials(monkeypatch):
    ring = Mock()
    monkeypatch.setattr(auth, "keyring", ring)
    monkeypatch.setattr(auth, "transaction", nullcontext)
    for service in auth.SCOPES:
        monkeypatch.delenv(auth.SERVICES[service], raising=False)
    ring.get_password.return_value = None
    ring.set_password.side_effect = [None, RuntimeError()]
    with pytest.raises(RuntimeError):
        auth.save_checked(tuple(auth.SCOPES), "fixture", dict.fromkeys(auth.SCOPES))
    ring.delete_password.assert_called_once_with(auth.KEYRING, "webmaster")
    ring.reset_mock()
    monkeypatch.setenv(auth.SERVICES["metrica"], "fixture-existing")
    with pytest.raises(auth.SetupError):
        auth.save_checked(tuple(auth.SCOPES), "fixture", dict.fromkeys(auth.SCOPES))
    ring.set_password.assert_not_called()


@pytest.mark.parametrize("manage", [False, True])
def test_gui_from_cli_through_confirmation(monkeypatch, yandex, manage):
    """Drive the actual desktop controls, using synthetic OAuth and an in-memory store."""
    tk = pytest.importorskip("tkinter")
    import sys
    from tkinter import ttk

    from site_desk import cli, wizard

    # Dispose of any previous Tcl interpreter on the test thread before starting a worker.
    gc.collect()
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("No display available")
    root.withdraw()
    monkeypatch.setattr(tk, "Tk", lambda: root)
    argv = ["ya-webmaster", "connect", "--desktop", "--account", ACCOUNT]
    if manage:
        argv.append("--manage")
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setenv("YA_WEBMASTER_CLIENT_ID", "replace-me")
    clipboard = Mock()
    monkeypatch.setattr(ttk.Entry, "clipboard_get", clipboard)
    responses, calls = yandex
    granted = ["webmaster:hostinfo", "metrika:read"]
    if manage:
        granted += ["webmaster:verify", "metrika:write"]
    responses["https://oauth.yandex.ru/token"]["scope"] = " ".join(granted)
    responses[f"https://oauth.yandex.ru/client/{CLIENT}/info"]["scope"] = granted
    save = Mock()
    browser = Mock(return_value=True)
    monkeypatch.setattr(
        auth, "stored_credentials", lambda services: dict.fromkeys(services)
    )
    monkeypatch.setattr(auth, "save_checked", save)
    monkeypatch.setattr(wizard.webbrowser, "open", browser)

    def controls(parent):
        for child in parent.winfo_children():
            yield child
            yield from controls(child)

    stages = iter(["Далее", "Войти через Яндекс", "Проверить и подключить", "Готово"])
    button = next(stages)
    done = []
    failures = []

    def advance():
        nonlocal button
        try:
            widgets = list(controls(root))
            selected = next(
                (
                    w
                    for w in widgets
                    if w.winfo_class() == "TButton" and w.cget("text") == button
                ),
                None,
            )
            if selected is not None:
                if button == "Войти через Яндекс":
                    entry = next(
                        w
                        for w in widgets
                        if isinstance(w, ttk.Entry) and not w.instate(["readonly"])
                    )
                    paste = next(
                        w
                        for w in widgets
                        if isinstance(w, ttk.Button) and w.cget("text") == "Вставить"
                    )
                    entry.selection_range(0, "end")
                    clipboard.side_effect = tk.TclError()
                    paste.invoke()
                    assert entry.get() == "replace-me"
                    clipboard.side_effect = None
                    clipboard.return_value = CLIENT
                    if manage:
                        paste.invoke()
                    else:
                        next(w for w in widgets if isinstance(w, tk.Menu)).invoke(
                            "Вставить"
                        )
                    assert entry.get() == CLIENT
                if button == "Проверить и подключить":
                    secret = next(w for w in widgets if w.winfo_class() == "TEntry")
                    assert secret.cget("show") == "*"
                    clipboard.return_value = "  TestCodeABC7x39z  "
                    secret.event_generate("<<Paste>>")
                    assert secret.get() == clipboard.return_value
                if button == "Готово":
                    done.append(True)
                    root.after_cancel(deadline)
                    selected.invoke()
                    return
                selected.invoke()
                button = next(stages)
            root.after(25, advance)
        except Exception as exc:  # noqa: BLE001 - propagate a Tk callback failure to pytest
            failures.append(exc)
            root.after_cancel(deadline)
            root.destroy()

    root.after(20, advance)
    deadline = root.after(6000, root.destroy)
    cli.main()
    assert not failures, failures
    assert done
    browser.assert_called_once()
    assert set(
        parse_qs(urlsplit(browser.call_args.args[0]).query)["scope"][0].split()
    ) == set(granted)
    assert parse_qs(calls[1].content.decode())["code"] == ["TestCodeABC7x39z"]
    save.assert_called_once_with(
        tuple(auth.SCOPES), "fixture-only", dict.fromkeys(auth.SCOPES)
    )


def test_management_requires_enabled_and_granted_rights(yandex):
    responses, calls = yandex
    app = responses[f"https://oauth.yandex.ru/client/{CLIENT}/info"]
    app["scope"] = ["metrika:read"]
    with pytest.raises(auth.SetupError, match="metrika:write"):
        auth.begin(ACCOUNT, ("metrica",), CLIENT, manage=True)
    app["scope"].append("metrika:write")
    attempt = auth.begin(ACCOUNT, ("metrica",), CLIENT, manage=True)
    assert "webmaster:" not in parse_qs(urlsplit(attempt.url()).query)["scope"][0]
    responses["https://oauth.yandex.ru/token"]["scope"] = "metrika:read"
    with pytest.raises(auth.SetupError, match="права"):
        auth.check_code(attempt, "AaBb123-90")
    assert calls[-1].url.host == "oauth.yandex.ru"


@pytest.mark.parametrize("value", ["", "  ", "abc def", "abc\x00def", "abc\r\ndef"])
def test_incomplete_code(value):
    with pytest.raises(auth.SetupError):
        auth.confirmation_code(value)
