"""Desktop OAuth. PKCE and redirect checks adapted from the Ya-Di client."""

import base64
import hashlib
import os
import re
import secrets
from dataclasses import dataclass, field
from urllib.parse import urlencode

import httpx
import keyring

from .access import KEYRING, MET, SERVICES, WM
from .state import transaction

REGISTER = "https://oauth.yandex.ru/client/new"
REDIRECT = "https://oauth.yandex.ru/verification_code"
SCOPES = {"webmaster": "webmaster:hostinfo", "metrica": "metrika:read"}
MANAGE_SCOPES = {"webmaster": "webmaster:verify", "metrica": "metrika:write"}
NAMES = {"webmaster": "Яндекс Вебмастер", "metrica": "Яндекс Метрика"}


class SetupError(Exception):
    """Only locally written messages are safe to show in the wizard."""


def requested_scopes(services, manage):
    scopes = [SCOPES[s] for s in services]
    if manage:
        scopes.extend(MANAGE_SCOPES[s] for s in services)
    return scopes


def confirmation_code(value):
    # Authorization codes are opaque. Keep their case and punctuation intact.
    code = value.strip()
    if not code or not code.isascii() or not code.isprintable() or " " in code:
        raise SetupError("Скопируйте код целиком со страницы Яндекс ID.")
    return code


@dataclass(frozen=True)
class Authorization:
    account: str
    services: tuple[str, ...]
    client_id: str
    verifier: str = field(repr=False)
    manage: bool = False

    def url(self):
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(self.verifier.encode()).digest()
        )
        return "https://oauth.yandex.ru/authorize?" + urlencode(
            {
                "client_id": self.client_id,
                "response_type": "code",
                "redirect_uri": REDIRECT,
                "login_hint": self.account,
                "force_confirm": "yes",
                "scope": " ".join(requested_scopes(self.services, self.manage)),
                "code_challenge": challenge.rstrip(b"=").decode(),
                "code_challenge_method": "S256",
            }
        )


def account_name(value):
    value = value.strip().casefold()
    if not re.fullmatch(r"[^\s@/?#&:]+(?:@[^\s@/?#&:]+\.[^\s@/?#&:]+)?", value):
        raise SetupError("Введите логин или полный адрес аккаунта Яндекса.")
    return value


def api_json(response, message):
    if response.status_code != 200:
        raise SetupError(f"{message} (HTTP {response.status_code}).")
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise SetupError(message)
    return data


def begin(account, services, client_id, manage=False):
    account = account_name(account)
    services = tuple(services)
    if not services or any(service not in SCOPES for service in services):
        raise SetupError("Выберите Вебмастер, Метрику или оба сервиса.")
    client_id = client_id.strip()
    if not re.fullmatch(r"[a-fA-F0-9]{32}", client_id):
        raise SetupError(
            "Скопируйте ClientID из карточки приложения Яндекса. Это 32 символа."
        )
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=15) as http:
        info = api_json(
            http.get(f"https://oauth.yandex.ru/client/{client_id}/info"),
            "Яндекс не подтвердил ClientID. Проверьте идентификатор приложения",
        )
    if info.get("callback") != REDIRECT:
        raise SetupError(
            f"В настройках вашего приложения укажите первым Redirect URI {REDIRECT}"
        )
    registered = info.get("scope")
    if isinstance(registered, list):
        missing = [s for s in requested_scopes(services, manage) if s not in registered]
        if missing:
            raise SetupError(
                "В «Мои приложения» выберите это приложение, добавьте права "
                + ", ".join(missing)
                + " и сохраните изменения. Затем повторите вход."
            )
    return Authorization(
        account, services, client_id, secrets.token_urlsafe(64), manage
    )


def check_code(auth, code):
    code = confirmation_code(code)
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=20) as http:
        grant = api_json(
            http.post(
                "https://oauth.yandex.ru/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": auth.client_id,
                    "code_verifier": auth.verifier,
                },
            ),
            "Яндекс отклонил код. Откройте страницу входа ещё раз и получите новый код",
        )
        token = grant.get("access_token")
        if (
            not isinstance(token, str)
            or not token
            or not token.isascii()
            or not token.isprintable()
        ):
            raise SetupError("Яндекс не выдал токен. Повторите вход.")
        requested = set(requested_scopes(auth.services, auth.manage))
        if "scope" in grant and set(str(grant["scope"]).split()) != requested:
            raise SetupError(
                "Выданные права отличаются от выбранных в мастере. Проверьте разрешения приложения в Яндексе."
            )
        headers = {"Authorization": "OAuth " + token}
        owner = api_json(
            http.get(
                "https://login.yandex.ru/info",
                headers=headers,
                params={"format": "json"},
            ),
            "Не удалось проверить владельца через Яндекс ID",
        )
        login = str(owner.get("login") or "").casefold()
        names = {login, str(owner.get("default_email") or "").casefold()}
        if login and "@" not in login:
            names.add(login + "@yandex.ru")
        if not login or not owner.get("id") or auth.account not in names:
            raise SetupError(
                "Яндекс вернул другой аккаунт. Откройте вход ещё раз и выберите свой аккаунт."
            )
        if "webmaster" in auth.services:
            user = api_json(
                http.get(WM, headers=headers), "Вебмастер не подтвердил доступ"
            )
            if not user.get("user_id"):
                raise SetupError("Вебмастер не вернул идентификатор пользователя.")
            hosts = api_json(
                http.get(f"{WM}/{int(user['user_id'])}/hosts", headers=headers),
                "Проверьте право webmaster:hostinfo в Вебмастере",
            )
            if not isinstance(hosts.get("hosts"), list):
                raise SetupError("Не удалось прочитать список сайтов.")
        if "metrica" in auth.services:
            counters = api_json(
                http.get(MET + "/counters", headers=headers, params={"per_page": 1}),
                "Проверьте право metrika:read в Метрике",
            )
            if not isinstance(counters.get("counters"), list):
                raise SetupError("Не удалось прочитать список счётчиков.")
    return token


def stored_credentials(services):
    for service in services:
        if os.environ.get(SERVICES[service]):
            raise SetupError(
                f"{NAMES.get(service, service)} использует {SERVICES[service]}. "
                "Переменная окружения имеет приоритет. Для локальной настройки сначала уберите её."
            )
    try:
        return {s: keyring.get_password(KEYRING, s) for s in services}
    except Exception:  # noqa: BLE001 - never pass backend details to the CLI or chat
        raise SetupError(
            "Не удалось прочитать системное хранилище учётных данных."
        ) from None


def fingerprints(values):
    return {
        s: hashlib.sha256(v.encode()).digest() if v is not None else None
        for s, v in values.items()
    }


def save_checked(services, token, expected):
    # Write the existing slots so that an already running plugin sees the new login.
    with transaction():
        previous = stored_credentials(services)
        if fingerprints(previous) != expected:
            raise SetupError(
                "Подключение изменилось в другом окне. Проверьте выбор сервисов и повторите вход."
            )
        saved = []
        try:
            for service in services:
                keyring.set_password(KEYRING, service, token)
                saved.append(service)
        except Exception:
            for service in reversed(saved):
                if previous[service] is None:
                    keyring.delete_password(KEYRING, service)
                else:
                    keyring.set_password(KEYRING, service, previous[service])
            raise
