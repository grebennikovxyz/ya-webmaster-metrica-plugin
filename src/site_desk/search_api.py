"""Yandex Search API v2: synchronous web search and Wordstat reports."""

import base64
import binascii
import calendar
import hashlib
import json
import re
import secrets
import time
from collections import Counter
from datetime import date
from typing import Annotated, Literal
from urllib.parse import urlsplit
from xml.etree import ElementTree

import keyring
from keyring.errors import NoKeyringError
from pydantic import Field, StringConstraints

from .access import KEYRING, domain, request
from .state import transaction

PRICING = "https://aistudio.yandex.ru/ru/docs/search-api/pricing"
DOCS = "https://aistudio.yandex.ru/ru/docs/search-api/operations/wordstat-gettop"
BILLING = (
    "Wordstat API и веб-поиск Яндекса платные. Перед включением пополните "
    "платёжный счёт в Яндекс Cloud. Запросы статистики и поисковой выдачи "
    "оплачиваются по тарифу Яндекса. У обоих сервисов общее подключение."
)
BILLING_NOTICE = f"{BILLING}\nТариф Яндекса — {PRICING}"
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


class SearchAPIConflict(SearchAPIError):
    """A different form saved or disconnected the shared credential."""


def validate_folder(folder_id):
    folder_id = folder_id.strip()
    if not re.fullmatch(r"[a-zA-Z0-9-]{1,50}", folder_id):
        raise SearchAPIError("Введите идентификатор каталога Яндекс Cloud (Folder ID).")
    return folder_id


def check_connection(folder_id, api_key):
    folder_id, api_key = validate_folder(folder_id), api_key.strip()
    if not re.fullmatch(r"[!-~]+", api_key):
        raise SearchAPIError("Введите API-ключ сервисного аккаунта без пробелов.")
    try:
        result = request(
            "POST",
            ENDPOINT + "wordstat/getRegionsTree",
            api_key=api_key,
            body={"folderId": folder_id},
        )
    except ValueError:
        raise SearchAPIError(
            "Не удалось проверить доступ. Проверьте соединение, Folder ID, ключ и роль сервисного аккаунта."
        ) from None
    if not isinstance(result, dict) or not result.get("regions"):
        raise SearchAPIError(
            "Яндекс не вернул справочник регионов. Повторите проверку."
        )
    return folder_id, api_key


def _revision(db):
    # Only an opaque version lives in SQLite. Recreating the DB invalidates older forms.
    db.execute(
        "CREATE TABLE IF NOT EXISTS search_api_revision "
        "(id INTEGER PRIMARY KEY CHECK(id=1), revision TEXT NOT NULL)"
    )
    db.execute(
        "INSERT OR IGNORE INTO search_api_revision VALUES (1, ?)",
        (secrets.token_hex(16),),
    )
    row = db.execute("SELECT revision FROM search_api_revision WHERE id=1").fetchone()
    return row[0]


def connection_revision():
    with transaction() as db:
        return _revision(db)


def invalidate_forms(db, *, expected=None):
    """Call inside the same transaction as a save or a disconnect, even for an empty slot."""
    current = _revision(db)
    if expected is not None and current != expected:
        raise SearchAPIConflict(
            "Подключение Поиска и Вордстата изменилось в другом окне. Откройте новую форму."
        )
    db.execute(
        "UPDATE search_api_revision SET revision=? WHERE id=1", (secrets.token_hex(16),)
    )


def save_connection(folder_id, api_key, *, expected=None):
    with transaction() as db:
        invalidate_forms(db, expected=expected)
        keyring.set_password(KEYRING, SLOT, json.dumps([folder_id, api_key]))


def _saved_connection():
    try:
        return keyring.get_password(KEYRING, SLOT)
    except NoKeyringError:
        return None


def configured():
    return bool(_saved_connection())


def _report(method, *, expected_revision=None, **fields):
    if expected_revision is None:
        saved = _saved_connection()
    else:
        with transaction() as db:
            if expected_revision != _revision(db):
                raise SearchAPIConflict("Подключение изменилось, проверка остановлена.")
            saved = _saved_connection()
    if not saved:
        raise SearchAPIError(
            f"{BILLING_NOTICE}\nОткройте ya-webmaster connect search-api."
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
    return _web_search(query, site_url, region, limit, within_site)


def _web_search(query, site_url, region, limit, within_site, expected_revision=None):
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
        expected_revision=expected_revision,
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


def search_visibility(
    site_url: str,
    queries: Annotated[list[Phrase], Field(min_length=1, max_length=20)],
    region: Annotated[int, Field(gt=0)],
    limit: Annotated[int, Field(ge=1, le=100)] = 10,
    plan_id: str = "",
    max_paid_requests: Annotated[int, Field(ge=0, le=20)] = 0,
) -> dict:
    """Сначала получите бесплатный план без plan_id. Покажите владельцу фразы, тариф и число запросов. Только по явному согласию повторите с plan_id и одобренным лимитом платных запросов."""
    host = domain(site_url)
    phrases = list(dict.fromkeys(queries))
    plan = {
        "site": host,
        "region": region,
        "limit": limit,
        "phrases": phrases,
        "planned_requests": len(phrases),
        "billing": BILLING_NOTICE,
    }
    # Store no phrases or credentials. Consume once before the first billable request.
    with transaction() as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS visibility_plans (digest TEXT PRIMARY KEY, expires INTEGER NOT NULL)"
        )
        now = int(time.time())
        db.execute("DELETE FROM visibility_plans WHERE expires<=?", (now,))
        revision = _revision(db)
        ticket = plan_id or secrets.token_hex(16)
        digest = hashlib.sha256(
            json.dumps([ticket, revision, plan], sort_keys=True).encode()
        ).hexdigest()
        if not plan_id:
            db.execute("INSERT INTO visibility_plans VALUES (?,?)", (digest, now + 600))
            return {
                **plan,
                "status": "preview",
                "plan_id": ticket,
                "expires_in_seconds": 600,
                "attempted": 0,
            }
        if max_paid_requests < len(phrases):
            raise SearchAPIError("Указанный лимит ниже числа запросов в плане.")
        if (
            db.execute(
                "DELETE FROM visibility_plans WHERE digest=?", (digest,)
            ).rowcount
            != 1
        ):
            raise SearchAPIError(
                "План изменён, использован или истёк. Запросите новый план."
            )
        if not configured():
            raise SearchAPIError(
                f"{BILLING_NOTICE} Подключите Search API и заново проверьте план."
            )

    attempts = 0
    results = []
    competitors = Counter()
    status = "complete"
    for phrase in phrases:
        try:
            report = _web_search(phrase, site_url, region, limit, False, revision)
        except SearchAPIConflict:
            status = "connection_changed"
            break
        except ValueError:
            # The provider might have processed the request. Never retry automatically.
            attempts += 1
            status = "uncertain"
            break
        attempts += 1
        rivals = {
            urlsplit(item["url"]).hostname.encode("idna").decode().lower()
            for item in report["results"]
            if not item["matches_site"]
        }
        competitors.update(rivals)
        results.append(
            {
                "query": phrase,
                "site_positions": report["site_positions"],
                "results_checked": len(report["results"]),
            }
        )
    return {
        **plan,
        "status": status,
        "attempted": attempts,
        "unattempted": len(phrases) - attempts,
        "queries": results,
        "competitors": [
            {"domain": name, "queries": count}
            for name, count in sorted(
                competitors.items(), key=lambda pair: (-pair[1], pair[0])
            )
        ],
    }
