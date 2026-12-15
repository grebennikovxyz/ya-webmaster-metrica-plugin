"""One-way, expiring local permissions. Only the interactive CLI can issue one."""

import sys
from datetime import UTC, datetime
from time import time as now
from typing import Literal

from . import agency, geo
from .state import transaction

Scope = Literal["lessons", "analysis", "draft"]
DISCLOSURE = {
    "lessons": "Выдать типовые рекомендации по ответам ИИ источника без имён, чисел и ссылок.",
    "analysis": "Открыть для внутреннего анализа сводные показатели ответов ИИ источника за выбранные недели, включая историю.",
    "draft": "Подготовить макет ссылки с первого сайта на второй. Если её разместить, связь будет видна посетителям и поисковикам. Публикация требует отдельного согласия.",
}


def _table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS agency_grants (
        source TEXT NOT NULL, target TEXT NOT NULL, scope TEXT NOT NULL,
        expires REAL NOT NULL, PRIMARY KEY(source,target,scope))""")


def _key(source, target, scope):
    a, b = geo.origin(source), geo.origin(target)
    if a == b or scope not in DISCLOSURE:
        raise ValueError("Выберите два разных проекта и один вид доступа.")
    return a, b, scope


def _expiry(db, key):
    _table(db)
    row = db.execute(
        """SELECT expires FROM agency_grants
        WHERE source=? AND target=? AND scope=? AND expires>?""",
        (*key, now()),
    ).fetchone()
    return datetime.fromtimestamp(row[0], UTC).isoformat() if row else None


def _confirm(notice):
    if not sys.stdin.isatty():
        raise ValueError(
            "Подтверждение доступно только в локальном интерактивном терминале."
        )
    print(notice)
    return input("Подтверждаете? [да/нет] ").strip().casefold() == "да"


def forget(site_url):
    site = geo.origin(site_url)
    if not _confirm(
        f"Удалить локальный профиль {site}, все его наблюдения и разрешения в обе стороны? Восстановить их из плагина нельзя."
    ):
        return
    with transaction() as db:
        geo.profile(db, site)
        _table(db)
        db.execute("DELETE FROM agency_grants WHERE source=? OR target=?", (site, site))
        db.execute("DELETE FROM geo_answers WHERE site=?", (site,))
        db.execute("DELETE FROM agency_sites WHERE site=?", (site,))
    print("Профиль и связанные локальные записи удалены.")


def manage(action, source, target, scope, days):
    key = _key(source, target, scope)
    if action == "grant":
        if not 1 <= days <= 30:
            raise ValueError("Срок доступа от 1 до 30 дней.")
        if not _confirm(
            f"{key[0]} → {key[1]} на {days} дн. {DISCLOSURE[scope]} "
            "Адреса обоих сайтов могут остаться в чате и в истории команд. "
            "Отзыв закроет будущие запросы. Если связь нежелательна, откажитесь."
        ):
            return
    with transaction() as db:
        _table(db)
        if action == "grant":
            geo.profile(db, key[0])
            geo.profile(db, key[1])
            db.execute(
                "INSERT OR REPLACE INTO agency_grants VALUES (?,?,?,?)",
                (*key, now() + days * 86400),
            )
        elif action == "revoke":
            db.execute(
                "DELETE FROM agency_grants WHERE source=? AND target=? AND scope=?", key
            )
        until = _expiry(db, key)
    print(
        f"Разрешение действует до {until}" if until else "Действующего разрешения нет."
    )


def _lessons(stats):
    tips = []
    if stats["incorrect"]:
        tips.append(
            "Регулярно сверять адрес, режим и условия услуги во всех публичных источниках."
        )
    if stats["mentions"] < stats["answers"]:
        tips.append(
            "Проверить полноту ответа на вопрос об услуге, добавить проверяемые примеры работ."
        )
    if stats["citations"] < stats["known_sources"]:
        tips.append(
            "Сделать первоисточник доступным по постоянному адресу и проверить индексацию."
        )
    if not tips:
        tips.append("Повторить нейтральные вопросы с фиксацией модели и источников.")
    return tips


def cooperation_brief(source: str, target: str, scope: Scope, end: str) -> dict:
    """Только по выбору владельца для пары источник → получатель с локальным разрешением. lessons — общие советы, analysis — агрегаты источника за неделю, draft — предпросмотр связи без публикации."""
    key = _key(source, target, scope)
    start, _ = agency.window(end)
    with transaction() as db:
        if not _expiry(db, key):
            raise ValueError(
                "Нет действующего разрешения на эту пару, направление и вид доступа."
            )
        if scope == "draft":
            return {
                "published": False,
                "requires_approval": True,
                "preview": f"На {key[0]} — ссылка на {key[1]}. Связь станет публичной.",
                "review": "Укажите точные страницы, пользу читателю и текст. Проверьте раскрытие в разметке, метках и аналитике. До отдельного согласия владельца ничего не размещайте.",
            }
        rows = geo.records(db, key[0], start.isoformat(), end)
        stats = agency.totals(rows)
        if scope == "lessons":
            return {"lessons": _lessons(stats)}
        return {
            "period": [start.isoformat(), end],
            "totals": stats,
            "note": "Только для внутреннего анализа. Состав вопросов и моделей может отличаться.",
        }
