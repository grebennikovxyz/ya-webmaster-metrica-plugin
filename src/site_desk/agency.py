"""Weekly choices for one origin. No account discovery or paid API calls."""

from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import geo, performance
from .state import transaction

WEEK = timedelta(days=7)


def _rate(n, total):
    return round(100 * n / total, 2) if total else None


def totals(rows):
    mentions = sum(r["brand"] for r in rows)
    known = sum(r["cited"] is not None for r in rows)
    cited = sum(r["cited"] is True for r in rows)
    return {
        "answers": len(rows),
        "mentions": mentions,
        "mention_pct": _rate(mentions, len(rows)),
        "known_sources": known,
        "citations": cited,
        "citation_pct": _rate(cited, known),
        "checked": sum(r["facts"] != "unchecked" for r in rows),
        "incorrect": sum(r["facts"] == "incorrect" for r in rows),
    }


def _summary(rows):
    sources = Counter(d for r in rows for d in r["domains"] or [])
    return {
        **totals(rows),
        "competitors": dict(
            Counter(c for r in rows for c in r["competitors"]).most_common()
        ),
        "sources": dict(sources.most_common(20)),
    }


def _panel(current, previous):
    def key(r):
        return (
            r["provider"],
            r["model"],
            r["prompt"],
            date.fromisoformat(r["day"]).weekday(),
        )

    prior = {key(r): r for r in previous if r["model"]}
    matches = [(r, prior[key(r)]) for r in current if key(r) in prior]
    known = [(r, p) for r, p in matches if None not in (r["cited"], p["cited"])]
    return {
        "answers": len(matches),
        "mention_delta_pp": _rate(
            sum(r["brand"] - p["brand"] for r, p in matches), len(matches)
        ),
        "known_sources": len(known),
        "citation_delta_pp": _rate(
            sum(r["cited"] - p["cited"] for r, p in known), len(known)
        ),
    }


def window(end):
    last = date.fromisoformat(end)
    if last > date.today() or last.isoformat() != end or last < date(2000, 1, 1):
        raise ValueError("Укажите дату окончания прошедшего периода ГГГГ-ММ-ДД.")
    return last - timedelta(days=6), last


def _task(code, evidence, action, measure):
    return {"code": code, "evidence": evidence, "action": action, "measure": measure}


def _geo_tasks(rows, project):
    tasks = {}
    for row in reversed(rows):
        evidence = {
            k: row[k]
            for k in (
                "day",
                "provider",
                "model",
                "prompt",
                "brand",
                "cited",
                "competitors",
                "facts",
            )
        }
        if row["facts"] == "incorrect":
            tasks.setdefault(
                "facts",
                _task(
                    "facts",
                    evidence,
                    "Сверить спорный факт с владельцем, страницей услуги, карточкой и разметкой организации.",
                    "Повторить вопрос и проверить исправленный факт по первоисточнику.",
                ),
            )
        if not row["brand"]:
            tasks.setdefault(
                "content",
                _task(
                    "content",
                    evidence,
                    "Подготовить на странице услуги прямой ответ с условиями, примерами и проверяемыми фактами.",
                    "Повторить этот вопрос в той же модели. Проверить упоминание и источники.",
                ),
            )
        elif row["cited"] is False:
            tasks.setdefault(
                "citation",
                _task(
                    "citation",
                    evidence,
                    "Проверить доступность страницы роботу, канонический URL и первичные данные об услуге.",
                    "Проверить, появился ли точный домен в списке источников.",
                ),
            )
    seen = {r["prompt"] for r in rows}
    missing = [p for p in project["prompts"] if p not in seen]
    if missing or not tasks:
        tasks["baseline"] = _task(
            "baseline",
            {
                "questions_without_answers": len(missing),
                "prompt": (missing or project["prompts"])[0],
            },
            "Собрать ответы с источниками на вопросы профиля. Зафиксировать модель и регион.",
            "Сравнить те же вопросы в тот же день недели через семь дней.",
        )
    return tasks


def _goal_visits(row, goal):
    return row.get("goals", {}).get(str(goal), {}).get("visits")


def _funnel(pages, goal):
    rows = [p["metrica"] for p in pages if p["metrica"] is not None]

    def total(values):
        return sum(values) if values and None not in values else None

    visits = total([row["visits"] for row in rows])
    converted = total([_goal_visits(row, goal) for row in rows])
    return {
        "landing_rows": len(rows),
        "visits": visits,
        "goal_visits": converted,
        "goal_rate_pct": _rate(converted, visits) if converted is not None else None,
    }


def _period_closed(report, last):
    try:
        zone = ZoneInfo(report.get("time_zone") or "Etc/GMT+12")
        lag = report.get("data_lag") or 0
        available = datetime.now(UTC) - timedelta(seconds=max(0, lag))
        return last < available.astimezone(zone).date()
    except (ZoneInfoNotFoundError, TypeError, ValueError, OverflowError):
        return False


def _seo_tasks(report, goal, last):
    tasks = {}

    def best(code, metric):
        return tasks[code]["evidence"][metric] if code in tasks else 0

    incomplete = (
        report["previous_missing_webmaster_dates"] + report["missing_webmaster_dates"]
    )
    uncertain = (
        report["sampled"] is not False or report["previous_sampled"] is not False
    )
    closed = _period_closed(report, last)
    if incomplete or uncertain or not closed:
        tasks["coverage"] = _task(
            "coverage",
            {
                "missing_dates": list(incomplete),
                "sampling_or_unknown": uncertain,
                "period_closed": closed,
            },
            "Проверить завершение суток, задержку данных, даты Вебмастера и выборку Метрики.",
            "Проверить обе недели за полные периоды.",
        )
    if not closed:
        return tasks
    if not goal:
        tasks["goal"] = _task(
            "goal",
            {},
            "Выбрать основную цель Метрики и проверить её срабатывание на успешной заявке.",
            "Сверить целевые визиты и принятые заявки.",
        )
    for page in report["pages"]:
        web, met = page["webmaster"] or {}, page["metrica"] or {}
        prior = page["previous"]["metrica"] or {}
        evidence = {"url": page["url"]}
        if "query_variant" in page:
            evidence["query_variant"] = page["query_variant"]
        views = web.get("impressions")
        if (
            not incomplete
            and views
            and web["clicks"] == 0
            and views > best("snippet", "impressions")
        ):
            tasks["snippet"] = _task(
                "snippet",
                {**evidence, "impressions": views, "clicks": 0},
                "Проверить запросы страницы и позицию, затем протестировать более точный заголовок.",
                "Сравнить CTR при близкой позиции и составе запросов.",
            )
        visits = met.get("visits")
        if uncertain or visits is None:
            continue
        now, old = _goal_visits(met, goal), _goal_visits(prior, goal)
        evidence.update(visits=visits, goal_visits=now)
        if (
            now is not None
            and old is not None
            and now - old < best("goal_drop", "goal_visit_delta")
        ):
            tasks["goal_drop"] = _task(
                "goal_drop",
                {**evidence, "goal_visit_delta": now - old},
                "Сначала проверить цель и отправку формы, затем сравнить источники и предложение страницы.",
                "Сопоставить целевые визиты и фактически полученные заявки за полные недели.",
            )
        if now == 0 and visits > best("conversion", "visits"):
            tasks["conversion"] = _task(
                "conversion",
                evidence,
                "Проверить форму на мобильном устройстве и сделать следующий шаг заказа понятнее.",
                "Сравнить долю целевых визитов на странице.",
            )
        delta = page["visit_delta"]
        if delta is not None and delta < best("traffic", "visit_delta"):
            tasks["traffic"] = _task(
                "traffic",
                {**evidence, "visit_delta": delta},
                "Сверить индексацию, изменения страницы и динамику показов по запросам.",
                "Сопоставить визиты, клики и показы за следующие семь дней.",
            )
    return tasks


def agency_week(site_url: str, end: str, include_seo: bool = False) -> dict:
    """Недельный план одного проекта по дату ГГГГ-ММ-ДД включительно. По умолчанию только локальные ответы. include_seo запрашивает Вебмастер и Метрику по привязанному счётчику, без платного поиска."""
    start, last = window(end)
    with transaction() as db:
        project = geo.profile(db, site_url)
        current = geo.records(db, site_url, start.isoformat(), end)
        previous = geo.records(
            db, site_url, (start - WEEK).isoformat(), (last - WEEK).isoformat()
        )
    tasks = _geo_tasks(current, project)
    seo = None
    if include_seo:
        if not project["counter_id"]:
            raise ValueError("Для SEO-отчёта нужен привязанный к профилю счётчик.")
        goal = project["goal_id"]
        data = performance.pages(
            project["site_url"],
            project["counter_id"],
            start.isoformat(),
            end,
            goal_ids=[goal] if goal else [],
            compare_previous=True,
        )
        tasks.update(_seo_tasks(data, goal, last))
        seo = {k: v for k, v in data.items() if k != "pages"}
        seo["page_count"] = len(data["pages"])
        seo["current"] = _funnel(data["pages"], goal)
        seo["previous"] = _funnel((p["previous"] for p in data["pages"]), goal)
    order = (
        "coverage",
        "goal_drop",
        "facts",
        "goal",
        "conversion",
        "traffic",
        "snippet",
        "content",
        "citation",
        "baseline",
    )
    priorities = []
    seen = set()
    for code in order:
        if code not in tasks:
            continue
        evidence = tasks[code]["evidence"]
        if "url" in evidence:
            page = (evidence["url"], evidence.get("query_variant"))
            if page in seen:
                continue
            seen.add(page)
        priorities.append(tasks[code])
    models = defaultdict(list)
    for r in current:
        models[r["provider"], r["model"]].append(r)
    return {
        "project": project,
        "period": [start.isoformat(), end],
        "previous_period": [(start - WEEK).isoformat(), (last - WEEK).isoformat()],
        "current": _summary(current),
        "previous": _summary(previous),
        "paired": _panel(current, previous),
        "models": [
            {"provider": p, "model": m, **totals(rows)}
            for (p, m), rows in models.items()
        ],
        "observations": current,
        "seo": seo,
        "priorities": priorities,
        "next_check": (last + WEEK).isoformat(),
        "notes": [
            "Ответы предоставлены пользователем. Упоминания определены по именам, факты отмечены проверяющим.",
            "Изменение в процентных пунктах рассчитано для совпавших вопросов, систем, моделей и дней недели. Неизвестные источники исключены из расчёта цитирования.",
            "Результаты относятся к этой выборке. Изменение показателей само по себе не доказывает эффект работы.",
        ],
    }
