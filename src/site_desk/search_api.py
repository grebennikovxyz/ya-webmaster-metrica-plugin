"""Yandex Search API v2: synchronous web search and Wordstat reports."""

import base64
import binascii
import calendar
import json
import re
from datetime import date
from typing import Annotated, Literal
from urllib.parse import urlsplit
from xml.etree import ElementTree

import keyring
from keyring.errors import NoKeyringError
from pydantic import Field, StringConstraints

from .access import KEYRING, domain, request

PRICING = "https://aistudio.yandex.ru/ru/docs/search-api/pricing"
DOCS = "https://aistudio.yandex.ru/ru/docs/search-api/operations/wordstat-gettop"
BILLING = "Wordstat API и веб-поиск Яндекса — платные сервисы. Перед включением пополните платёжный счёт в Яндекс Cloud. Каждый запрос статистики или поисковой выдачи оплачивается по тарифу Яндекса."
ENDPOINT = "https://searchapi.api.cloud.yandex.net/v2/"
SLOT = "search-api"

Phrase = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)
]
Regions = Annotated[
    list[Annotated[str, Field(pattern=r"^[0-9]+$")]], Field(max_length=100)
]
Device = Literal["ALL", "DESKTOP", "PHONE", "TABLET"]


class SearchAPIError(ValueError):
    """Safe to display to the user."""


def check_connection(folder_id, api_key):
    folder_id, api_key = folder_id.strip(), api_key.strip()
    if not re.fullmatch(r"[a-zA-Z0-9-]{1,50}", folder_id):
        raise SearchAPIError("Введите идентификатор каталога Яндекс Cloud (Folder ID).")
    if not re.fullmatch(r"[!-~]+", api_key):
        raise SearchAPIError("Введите API-ключ сервисного аккаунта без пробелов.")
    try:
        result = request(
            "POST",
            ENDPOINT + "wordstat/getRegionsTree",
            api_key=api_key,
            body={"folderId": folder_id},
        )
    except ValueError as exc:
        raise SearchAPIError(
            f"Не удалось проверить доступ. Проверьте соединение, Folder ID, ключ и роль сервисного аккаунта. {exc}"
        ) from None
    if not isinstance(result, dict) or not result.get("regions"):
        raise SearchAPIError(
            "Яндекс не вернул справочник регионов. Повторите проверку."
        )
    return folder_id, api_key


def save_connection(folder_id, api_key):
    # Store both parts as a single credential so replacement and disconnect are atomic.
    keyring.set_password(KEYRING, SLOT, json.dumps([folder_id, api_key]))


def _saved_connection():
    try:
        return keyring.get_password(KEYRING, SLOT)
    except NoKeyringError:
        return None


def configured():
    return bool(_saved_connection())


def _report(method, **fields):
    saved = _saved_connection()
    if not saved:
        raise SearchAPIError(
            f"{BILLING} {PRICING} Откройте ya-webmaster connect search-api."
        )
    folder, key = json.loads(saved)
    body = {name: value for name, value in fields.items() if value is not None}
    return request(
        "POST", ENDPOINT + method, api_key=key, body={"folderId": folder, **body}
    )


def wordstat_top(
    phrase: Phrase,
    regions: Regions | None = None,
    limit: Annotated[int, Field(ge=1, le=2000)] = 30,
    device: Device = "ALL",
) -> dict:
    """Платный запрос. Популярные и похожие запросы за 30 дней. Для Москвы regions=["213"]."""
    return _report(
        "wordstat/topRequests",
        phrase=phrase,
        regions=regions,
        numPhrases=limit,
        devices=["DEVICE_" + device],
    )


def wordstat_dynamics(
    phrase: Phrase,
    start: date,
    end: date,
    period: Literal["DAILY", "WEEKLY", "MONTHLY"] = "DAILY",
    regions: Regions | None = None,
    device: Device = "ALL",
) -> dict:
    """Платный запрос. Динамика спроса между датами включительно. Для недель и месяцев укажите полные периоды."""
    if end < start:
        raise ValueError("Дата окончания должна быть не раньше даты начала.")
    if period == "WEEKLY" and (start.weekday() != 0 or end.weekday() != 6):
        raise ValueError("Для недель укажите период с понедельника по воскресенье.")
    if period == "MONTHLY" and (
        start.day != 1 or end.day != calendar.monthrange(end.year, end.month)[1]
    ):
        raise ValueError("Для месяцев укажите первое и последнее число месяца.")
    return _report(
        "wordstat/dynamics",
        phrase=phrase,
        fromDate=f"{start}T00:00:00Z",
        toDate=f"{end}T00:00:00Z",
        period="PERIOD_" + period,
        regions=regions,
        devices=["DEVICE_" + device],
    )


def wordstat_regions(
    phrase: Phrase,
    region_type: Literal["ALL", "REGIONS", "CITIES"] = "ALL",
    device: Device = "ALL",
) -> dict:
    """Платный запрос. Распределение спроса по регионам или городам за 30 дней."""
    return _report(
        "wordstat/regions",
        phrase=phrase,
        region="REGION_" + region_type,
        devices=["DEVICE_" + device],
    )


def wordstat_region_tree() -> dict:
    """Получить справочник регионов Wordstat. По тарифу Яндекса этот метод бесплатный."""
    return _report("wordstat/getRegionsTree")


def yandex_web_search(
    query: Phrase,
    site_url: str | None = None,
    region: Annotated[int, Field(gt=0)] | None = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 10,
    within_site: bool = False,
) -> dict:
    """Один платный запрос в русскую выдачу. site_url отмечает позиции домена и поддоменов. within_site ограничивает поиск этим сайтом. Для Москвы region=213."""
    host = domain(site_url) if site_url is not None else None
    if within_site and not host:
        raise ValueError("Укажите site_url для поиска по сайту.")
    text = f"site:{host} {query}" if within_site else query
    if len(text) > 400:
        raise ValueError(
            "Запрос вместе с оператором site: должен занимать до 400 символов."
        )
    data = _report(
        "web/search",
        query={"searchType": "SEARCH_TYPE_RU", "queryText": text, "page": "0"},
        region=str(region) if region else None,
        groupSpec={
            "groupMode": "GROUP_MODE_FLAT",
            "groupsOnPage": str(limit),
            "docsInGroup": "1",
        },
        responseFormat="FORMAT_XML",
    )
    try:
        raw = data["rawData"]
        if not isinstance(raw, str) or len(raw) > 5_333_336:
            raise ValueError
        xml = base64.b64decode(raw, validate=True)
        if len(xml) > 4_000_000 or b"<!DOCTYPE" in xml.upper():
            raise ValueError
        response = ElementTree.fromstring(xml).find("response")
        if response is None or (
            response.find("error") is None and response.find("results/grouping") is None
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError, binascii.Error, ElementTree.ParseError):
        raise SearchAPIError(
            "Яндекс вернул неожиданный формат поисковой выдачи."
        ) from None
    error = response.find("error")
    if error is not None and error.get("code") != "15":
        raise SearchAPIError(
            "Яндекс сообщил об ошибке поиска. Проверьте доступ и квоты."
        )
    results = []
    for pos, doc in enumerate(
        response.findall("./results/grouping/group/doc")[:limit], 1
    ):
        url = doc.findtext("url", "")
        try:
            parsed = urlsplit(url)
            if (
                parsed.scheme not in ("https", "http")
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                continue
            result_host = parsed.hostname.encode("idna").decode().lower()
        except (UnicodeError, ValueError):
            continue
        title = doc.find("title")
        snippet = " ".join(
            "".join(p.itertext()) for p in doc.findall("./passages/passage")
        )
        results.append(
            {
                "position": pos,
                "url": url,
                "title": "".join(title.itertext()) if title is not None else "",
                "snippet": snippet,
                "matches_site": bool(
                    host and (result_host == host or result_host.endswith("." + host))
                ),
            }
        )
    return {
        "query": text,
        "region": region,
        "scope": "site" if within_site else "web",
        "site": host,
        "site_positions": [r["position"] for r in results if r["matches_site"]],
        "results": results,
    }
