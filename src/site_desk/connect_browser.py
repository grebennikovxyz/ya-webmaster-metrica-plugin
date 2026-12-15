import re
from dataclasses import asdict
from typing import Literal

import httpx
from bs4 import BeautifulSoup

from . import search_api, setup_auth
from .access import request
from .browser_pairing import Pairing, PairingConflict
from .plugin_catalog import catalog


def apply(db, context, fields):
    if context["service"] == "search-api":
        expected = context.get("revision")
        if expected != search_api.connection_revision():
            raise PairingConflict()
        checked = search_api.check_connection(context["folder"], fields["value"])
        try:
            search_api.save_connection(*checked, expected=expected)
        except search_api.SearchAPIConflict:
            raise PairingConflict() from None
        return
    service = context["service"]
    previous = {
        key: bytes.fromhex(v) if v else None for key, v in context["previous"].items()
    }
    if service in ("geocoder", "router", "indexnow"):
        value = fields["value"].strip()
        if not re.fullmatch("[A-Za-z0-9-]{8,128}", value):
            raise ValueError("Проверьте формат ключа.")
        if service == "geocoder":
            result = request(
                "GET",
                "https://geocode-maps.yandex.ru/v1/",
                params={
                    "apikey": value,
                    "geocode": "Москва",
                    "lang": "ru_RU",
                    "format": "json",
                    "results": 1,
                },
            )
            if "GeoObjectCollection" not in result.get("response", {}):
                raise ValueError("Яндекс не подтвердил ключ Геокодера.")
        if service == "router":
            result = request(
                "GET",
                "https://api.routing.yandex.net/v2/route",
                params={
                    "apikey": value,
                    "waypoints": "55.75,37.62|55.751,37.621",
                    "mode": "walking",
                },
            )
            if not result.get("route", {}).get("legs"):
                raise ValueError("Яндекс не подтвердил ключ Маршрутизации.")
        setup_auth.save_checked((service,), value, previous)
        return
    auth = setup_auth.Authorization(**context["auth"])
    token = setup_auth.check_code(auth, fields["value"])
    setup_auth.save_checked(auth.services, token, previous)


session = Pairing(catalog, apply)
Service = Literal[
    "webmaster",
    "metrica",
    "both",
    "search-api",
    "wordstat",
    "geocoder",
    "router",
    "indexnow",
]


def form_available():
    # Only fetch the public page without credentials, identifiers or a session fragment.
    url = f"https://connect.plugins.grebennikov.xyz/{catalog.repo}/"
    try:
        response = httpx.get(url, timeout=4, follow_redirects=False, trust_env=False)
        page = BeautifulSoup(response.content, "html.parser")
        return bool(
            response.status_code == 200
            and page.select_one(
                f'main[data-repo="{catalog.repo}"] input[name="value"][type="password"]'
            )
            and page.select_one('script[src="../pair.js"]')
        )
    except httpx.RequestError:
        return False


def begin_plugin_connection(
    service: Service,
    account: str = "",
    client_id: str = "",
    manage: bool = False,
    folder_id: str = "",
    enable_paid: bool = False,
    *,
    verify_form=False,
) -> dict:
    """Connect Webmaster or Metrica using Yandex OAuth. Search API and Wordstat require billing consent."""
    cloud = service in ("search-api", "wordstat")
    needs_choice = (cloud and (not enable_paid or not folder_id)) or (
        service in ("geocoder", "router") and not enable_paid
    )
    if verify_form and not needs_choice and not form_available():
        mode = (
            "--terminal"
            if service in ("geocoder", "router", "indexnow")
            else "--desktop"
        )
        if manage and service in ("both", "webmaster", "metrica"):
            mode += " --manage"
        return {
            "status": "local_setup",
            "guide": catalog.guide,
            "local_command": f"ya-webmaster connect {service} {mode}",
            "message": "Защищённая форма недоступна. Откройте локальный мастер на устройстве с плагином. Секреты в чат не отправляйте.",
        }
    if cloud:
        if not enable_paid or not folder_id:
            return {
                "status": "billing_choice",
                "guide": catalog.guide,
                "local_command": "ya-webmaster connect search-api --desktop",
                "message": (
                    f"{search_api.BILLING_NOTICE}\nУточните согласие на подключение "
                    "и Folder ID. Ключ вводите только в форме подключения."
                ),
            }
        folder = search_api.validate_folder(folder_id)
        result = session.begin(
            {
                "service": "search-api",
                "folder": folder,
                "revision": search_api.connection_revision(),
            }
        )
        result["next"] += f" Общий каталог Поиска и Вордстата — {folder}."
        result["local_command"] = "ya-webmaster connect search-api --desktop"
        return result
    if service in ("geocoder", "router", "indexnow"):
        if service != "indexnow" and not enable_paid:
            return {
                "status": "billing_choice",
                "guide": catalog.guide,
                "message": "Проверка ключа Карт выполняет один запрос по вашему тарифу. Требуется согласие.",
            }
        previous = setup_auth.fingerprints(setup_auth.stored_credentials((service,)))
        result = session.begin(
            {
                "service": service,
                "previous": {k: v.hex() if v else None for k, v in previous.items()},
            }
        )
        if service == "indexnow":
            result["next"] += (
                " Владелец сайта также публикует файл ключа IndexNow на своём домене."
            )
        return result
    services = ("webmaster", "metrica") if service == "both" else (service,)
    auth = setup_auth.begin(account, services, client_id, manage)
    previous = setup_auth.fingerprints(setup_auth.stored_credentials(services))
    result = session.begin(
        {
            "service": service,
            "auth": asdict(auth),
            "previous": {k: v.hex() if v else None for k, v in previous.items()},
        },
        auth.url(),
    )
    result["local_command"] = f"ya-webmaster connect {service} --desktop" + (
        " --manage" if manage else ""
    )
    return result
