from dataclasses import asdict
import re
from typing import Literal

from . import search_api, setup_auth
from .browser_pairing import Pairing
from .plugin_catalog import catalog
from .access import request


def apply(db, context, fields):
    if context["service"] == "search-api":
        search_api.save_connection(*search_api.check_connection(context["folder"], fields["value"]))
        return
    service = context["service"]
    previous = {key: bytes.fromhex(v) if v else None for key,v in context["previous"].items()}
    if service in ("geocoder", "router", "indexnow"):
        value = fields["value"].strip()
        if not re.fullmatch("[A-Za-z0-9-]{8,128}", value):
            raise ValueError("Проверьте формат ключа.")
        if service == "geocoder":
            result = request("GET","https://geocode-maps.yandex.ru/v1/",
                             params={"apikey":value,"geocode":"Москва","lang":"ru_RU","format":"json","results":1})
            if "GeoObjectCollection" not in result.get("response",{}):
                raise ValueError("Яндекс не подтвердил ключ Геокодера.")
        if service == "router":
            result = request("GET","https://api.routing.yandex.net/v2/route",
                             params={"apikey":value,"waypoints":"55.75,37.62|55.751,37.621","mode":"walking"})
            if not result.get("route",{}).get("legs"):
                raise ValueError("Яндекс не подтвердил ключ Маршрутизации.")
        setup_auth.save_checked((service,), value, previous)
        return
    auth = setup_auth.Authorization(**context["auth"])
    token = setup_auth.check_code(auth, fields["value"])
    setup_auth.save_checked(auth.services, token, previous)


session = Pairing(catalog, apply)


def begin_plugin_connection(service: Literal["webmaster","metrica","both","search-api","wordstat","geocoder","router","indexnow"],
                            account: str = "", client_id: str = "", manage: bool = False,
                            folder_id: str = "", enable_paid: bool = False) -> dict:
    """Connect Webmaster or Metrica using Yandex OAuth. Search API and Wordstat require billing consent."""
    if service in ("search-api","wordstat"):
        if not enable_paid or not folder_id:
            return {"status":"billing_choice", "guide":catalog.guide, "message":"Поиск и Вордстат тарифицируются. Уточните Folder ID и согласие на подключение платного сервиса."}
        return session.begin({"service":"search-api", "folder":folder_id})
    if service in ("geocoder","router","indexnow"):
        if service != "indexnow" and not enable_paid:
            return {"status":"billing_choice","guide":catalog.guide,"message":"Проверка ключа Карт выполняет один запрос по вашему тарифу. Требуется согласие."}
        previous = setup_auth.fingerprints(setup_auth.stored_credentials((service,)))
        result = session.begin({"service":service, "previous":{k:v.hex() if v else None for k,v in previous.items()}})
        if service == "indexnow":
            result["next"] += " Владелец сайта также публикует файл ключа IndexNow на своём домене."
        return result
    services = ("webmaster","metrica") if service == "both" else (service,)
    auth = setup_auth.begin(account, services, client_id, manage)
    previous = setup_auth.fingerprints(setup_auth.stored_credentials(services))
    return session.begin({"service":service, "auth":asdict(auth),
                          "previous":{k:v.hex() if v else None for k,v in previous.items()}}, auth.url())
