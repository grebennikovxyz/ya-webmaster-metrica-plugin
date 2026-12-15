"""Owner-supplied observations. No provider calls or raw answer storage."""

import hashlib
import json
import re
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from .access import domain, website
from .analytics import positive
from .state import transaction

Label = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
]
Names = Annotated[list[Label], Field(max_length=20)]


class Observation(BaseModel, extra="forbid"):
    kind: Literal["observed"]
    provider: Label
    model: Label | None
    region: Label
    prompt: Annotated[str, Field(min_length=1, max_length=500)]
    day: str
    answer: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40000)
    ]
    sources: (
        Annotated[list[Annotated[str, Field(max_length=4096)]], Field(max_length=50)]
        | None
    ) = None
    facts: Literal["unchecked", "correct", "incorrect"] = "unchecked"


def _host(url):
    host = domain(url)
    parts = host.split(".")
    if (
        len(parts) < 2
        or len(host) > 253
        or parts[-1].isdigit()
        or any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", p) for p in parts
        )
    ):
        raise ValueError("Укажите корректное доменное имя.")
    return host


def origin(url):
    u = website(url)
    if u.path not in ("", "/") or u.query or u.fragment:
        raise ValueError(
            "Нужен основной адрес сайта с протоколом, без пути и параметров."
        )
    return f"{u.scheme}://{_host(url)}"


def _tables(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS agency_sites (site TEXT PRIMARY KEY, data TEXT NOT NULL)"
    )
    db.execute("""CREATE TABLE IF NOT EXISTS geo_answers (
        site TEXT, day TEXT, provider TEXT, model TEXT, prompt TEXT,
        fingerprint TEXT NOT NULL, data TEXT NOT NULL,
        PRIMARY KEY(site, day, provider, model, prompt))""")


def profile(db, site_url):
    _tables(db)
    row = db.execute(
        "SELECT data FROM agency_sites WHERE site=?", (origin(site_url),)
    ).fetchone()
    if not row:
        raise ValueError("Сначала создайте профиль этого сайта через agency_project.")
    return json.loads(row[0])


def _mentions(name, text):
    return bool(
        re.search(r"(?<!\w)" + re.escape(name.casefold()) + r"(?!\w)", text.casefold())
    )


def agency_project(
    site_url: str,
    brand: Label,
    region: Label,
    topics: Names,
    aliases: Names | None = None,
    competitors: Names | None = None,
    counter_id: int | None = None,
    goal_id: int | None = None,
) -> dict:
    """Создай локальный профиль одного сайта и нейтральные вопросы. Темы — услуги без брендов. По согласованию с владельцем дополни те же параметры недостающим счётчиком или главной целью."""
    site = origin(site_url)
    names = [brand, *(aliases or []), *(competitors or [])]
    labels = [*names, region, *topics]
    if not topics or any(not s.strip() or not s.isprintable() for s in labels):
        raise ValueError("Нужны бренд, регион и хотя бы одна услуга.")
    if len({s.casefold() for s in names}) != len(names):
        raise ValueError("Имена бренда и конкурентов должны различаться.")
    if any(_mentions(name, topic) for name in names for topic in topics):
        raise ValueError("Укажите темы без названий брендов.")
    if goal_id is not None and counter_id is None:
        raise ValueError("Для цели нужен счётчик.")
    topics = list(dict.fromkeys(topics))
    prompts = [
        f"Регион — {region}. {question}"
        for topic in topics
        for question in (
            f"Где заказать услугу «{topic}»? Назови исполнителей и источники.",
            f"От чего зависит стоимость услуги «{topic}»? Сравни условия исполнителей со ссылками.",
            f"Какие компании предлагают «{topic}» поблизости? Укажи адреса и как до них добраться.",
        )
    ]
    project = {
        "site_url": site,
        "region": region,
        "brand": brand,
        "topics": topics,
        "prompts": prompts,
        "aliases": aliases or [],
        "competitors": competitors or [],
        "counter_id": positive(counter_id) if counter_id is not None else None,
        "goal_id": positive(goal_id) if goal_id is not None else None,
    }
    with transaction() as db:
        _tables(db)
        db.execute(
            "INSERT OR IGNORE INTO agency_sites VALUES (?,?)",
            (site, json.dumps(project)),
        )
        saved = profile(db, site)
        if saved == project:
            return project
        # Only empty analytics bindings may be filled after the first observation.
        for key in ("counter_id", "goal_id"):
            if saved[key] is None:
                saved[key] = project[key]
        if saved != project:
            raise ValueError(
                "Профиль уже существует. Проверьте его через agency_week. История сохранена."
            )
        db.execute(
            "UPDATE agency_sites SET data=? WHERE site=?", (json.dumps(project), site)
        )
    return project


def _extract(project, item):
    if item.region != project["region"] or item.prompt not in project["prompts"]:
        raise ValueError("Вопрос или регион отличается от профиля сайта.")
    day = date.fromisoformat(item.day)
    if day > date.today() or day.isoformat() != item.day:
        raise ValueError("Укажите дату наблюдения ГГГГ-ММ-ДД не позднее сегодняшней.")
    domains = None if item.sources is None else sorted({_host(s) for s in item.sources})
    text = re.sub(r"https?://\S+", " ", item.answer, flags=re.IGNORECASE)
    names = [project["brand"], *project["aliases"]]
    evidence = {
        "brand": any(_mentions(n, text) for n in names),
        "competitors": [n for n in project["competitors"] if _mentions(n, text)],
        "domains": domains,
        "cited": None if domains is None else domain(project["site_url"]) in domains,
        "facts": item.facts,
    }
    fingerprint = hashlib.sha256(item.answer.encode()).hexdigest()
    return fingerprint, json.dumps(evidence)


def geo_observe(
    site_url: str,
    observations: Annotated[list[Observation], Field(min_length=1, max_length=100)],
) -> dict:
    """Запиши полученные ответы ИИ (kind=observed) на точные вопросы профиля. Без симуляций и секретов. sources — ссылки из источников, [] при их отсутствии, null если неизвестны. facts оценивает проверяющий."""
    if not 1 <= len(observations) <= 100:
        raise ValueError("Передайте от 1 до 100 ответов.")
    added = 0
    with transaction() as db:
        project = profile(db, site_url)
        for item in observations:
            model = (item.model or "").casefold()
            if model in {"версия не указана", "неизвестно", "unknown", "n/a"}:
                model = ""
            key = (
                project["site_url"],
                item.day,
                item.provider.casefold(),
                model,
                item.prompt,
            )
            values = _extract(project, item)
            row = db.execute(
                """SELECT fingerprint, data FROM geo_answers
                WHERE site=? AND day=? AND provider=? AND model=? AND prompt=?""",
                key,
            ).fetchone()
            if not row:
                db.execute(
                    "INSERT INTO geo_answers VALUES (?,?,?,?,?,?,?)", (*key, *values)
                )
                added += 1
            elif row != values:
                raise ValueError(
                    "За этот день уже есть другой ответ на вопрос от той же модели. Пакет отменён."
                )
    return {"added": added, "duplicates": len(observations) - added}


def records(db, site_url, first, last):
    return [
        {
            "day": day,
            "provider": provider,
            "model": model or None,
            "prompt": prompt,
            **json.loads(data),
        }
        for day, provider, model, prompt, data in db.execute(
            """SELECT day,provider,model,prompt,data FROM geo_answers
               WHERE site=? AND day BETWEEN ? AND ? ORDER BY day,provider,model,prompt""",
            (origin(site_url), first, last),
        )
    ]
