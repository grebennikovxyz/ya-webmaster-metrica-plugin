"""Join aggregate organic traffic by exact site, landing page and reporting day."""

from collections import defaultdict
from datetime import date, timedelta
from urllib.parse import parse_qsl, urljoin

from . import analytics, search
from .access import domain, website


def _page_key(value, origin):
    """Retain service-specific variants internally. Never expose raw query values."""
    if not value:
        return None
    try:
        url = urljoin(origin, value) if value.startswith("/") else value
        parsed = website(url)
        if search.webmaster_host_id(url) != search.webmaster_host_id(origin):
            return None
        arguments = tuple(
            (name, val)
            for name, val in parse_qsl(parsed.query, keep_blank_values=True)
            if not name.lower().startswith("utm_")
            and name.lower() not in ("yclid", "gclid", "ysclid")
        )
        return (origin + (parsed.path or "/"), arguments)
    except ValueError:
        return None


def _collect(fetch, offset, field):
    # Bound both the network work and size of a single response. Never present a partial
    # cross-service join as a complete comparison.
    rows, samples = [], []
    for _ in range(10):
        page = fetch(offset)
        rows.extend(page[field])
        samples.append(
            {k: page[k] for k in ("sampled", "sample_share", "data_lag") if k in page}
        )
        following = page["next_offset"]
        if following is None:
            return rows, samples
        if following <= offset:
            raise ValueError("Сервис вернул некорректное смещение отчёта.")
        offset = following
    raise ValueError(
        "Слишком много строк для сводки. Используйте отдельные отчёты с разбивкой по страницам."
    )


def _visibility(entries, first, last):
    impressions = clicks = position_sum = weight = 0
    has_views = has_clicks = False
    for days in entries:
        for day, fields in days.items():
            if not first <= day <= last:
                continue
            views = fields.get("IMPRESSIONS")
            if views is not None:
                has_views = True
                impressions += views
                if fields.get("POSITION") is not None and views > 0:
                    position_sum += views * fields["POSITION"]
                    weight += views
            if fields.get("CLICKS") is not None:
                has_clicks = True
                clicks += fields["CLICKS"]
    if not (has_views or has_clicks):
        return None
    return {
        "impressions": impressions if has_views else None,
        "clicks": clicks if has_clicks else None,
        "ctr_percent": round(100 * clicks / impressions, 3)
        if impressions and has_clicks
        else None,
        "avg_position": round(position_sum / weight, 2) if weight else None,
        "position_impressions": weight,
    }


def _visits(rows, goals):
    if not rows:
        return None

    def total(index):
        values = [r["metrics"][index] for r in rows]
        return None if None in values else sum(values)

    # Conversion percentages and unique visitors cannot be added across pages.
    return {
        "visits": total(0),
        "goals": {
            str(goal): {"reaches": total(3 + i * 3), "visits": total(5 + i * 3)}
            for i, goal in enumerate(goals)
        },
    }


def pages(
    site_url, counter_id, start, end, goal_ids=None, device=None, compare_previous=False
):
    site = website(site_url)
    if site.path not in ("", "/") or site.query or site.fragment:
        raise ValueError(
            "Укажите основной адрес сайта с протоколом, без пути и параметров."
        )
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    span = (last - first).days + 1
    if span < 1 or span * (2 if compare_previous else 1) > 14:
        raise ValueError(
            "Мониторинг Вебмастера охватывает две недели. Для сравнения выберите до 7 дней."
        )
    goals = list(dict.fromkeys(analytics.positive(g) for g in (goal_ids or [])))
    if len(goals) > 5:
        raise ValueError("Выберите до пяти целей.")
    host = domain(site_url)
    origin = site.scheme + "://" + host
    host_id = search.webmaster_host_id(origin)
    counter = analytics.counter_info(counter_id)
    if host not in analytics.counter_domains(counter):
        raise ValueError("Выбранный домен отсутствует среди адресов и зеркал счётчика.")
    rows, _ = _collect(
        lambda offset: search.monitor(
            host_id, "URL", device=(device or "ALL").upper(), offset=offset, limit=500
        ),
        0,
        "text_indicator_to_statistics",
    )
    web = defaultdict(list)
    dates = set()
    ignored = {"webmaster": 0, "metrica": 0}
    for row in rows:
        key = _page_key(row["text_indicator"].get("value"), origin)
        if key is None:
            ignored["webmaster"] += 1
            continue
        days = defaultdict(dict)
        for stat in row["statistics"]:
            day = date.fromisoformat(stat["date"][:10])
            if (
                stat["field"] in ("IMPRESSIONS", "CLICKS", "POSITION")
                and stat.get("value") is not None
            ):
                days[day][stat["field"]] = stat["value"]
                dates.add(day)
        web[key].append(days)

    def period(begin, finish):
        start_date, end_date = begin.isoformat(), finish.isoformat()
        rows, samples = _collect(
            lambda offset: analytics.report(
                counter_id,
                start_date,
                end_date,
                "landing_url",
                landing_domain=host,
                yandex_organic=True,
                device=device,
                goal_ids=goals,
                offset=offset,
                limit=1000,
            ),
            1,
            "data",
        )
        met = defaultdict(list)
        for row in rows:
            key = _page_key(row["dimensions"][0].get("name"), origin)
            if key is None:
                ignored["metrica"] += 1
                continue
            met[key].append(row)
        result = {}
        for key in web.keys() | met.keys():
            stats = _visibility(web.get(key, []), begin, finish)
            visits = _visits(met.get(key), goals)
            if stats is not None or visits is not None:
                result[key] = {"webmaster": stats, "metrica": visits}
        missing = [
            (begin + timedelta(days=i)).isoformat()
            for i in range(span)
            if begin + timedelta(days=i) not in dates
        ]
        shares = [
            s["sample_share"] for s in samples if s.get("sample_share") is not None
        ]
        sampled = None
        if any(s.get("sampled") is True for s in samples) or any(
            share < 1 for share in shares
        ):
            sampled = True
        elif all(s.get("sampled") is False for s in samples):
            sampled = False
        lags = [s["data_lag"] for s in samples if s.get("data_lag") is not None]
        return result, {
            "period": {"start": start_date, "end": end_date},
            "missing_webmaster_dates": missing,
            "sampled": sampled,
            "data_lag": max(lags, default=None),
            "sample_share": min(shares, default=None),
        }

    current, info = period(first, last)
    previous = {}
    if compare_previous:
        previous, prev_info = period(
            first - timedelta(days=span), first - timedelta(days=1)
        )
        info.update({"previous_" + k: v for k, v in prev_info.items()})
    result = []
    variants = defaultdict(int)
    empty = {"webmaster": None, "metrica": None}
    for key in sorted(current.keys() | previous.keys()):
        url, params = key
        row = {"url": url, **current.get(key, empty)}
        if params:
            variants[url] += 1
            row["query_variant"] = variants[url]
        if compare_previous:
            old = previous.get(key, empty)
            before = (old["metrica"] or {}).get("visits")
            after = (row["metrica"] or {}).get("visits")
            row.update(
                previous=old,
                visit_delta=after - before if None not in (after, before) else None,
            )
        result.append(row)
    result.sort(
        key=lambda r: (r["webmaster"] or {}).get("impressions") or 0, reverse=True
    )
    return {
        **info,
        "host_id": host_id,
        "counter_id": counter_id,
        "time_zone": counter.get("time_zone_name"),
        "device": device or "all",
        "ignored_rows": ignored,
        "pages": result,
        "notes": [
            "Органика Яндекса по странице входа. Целевые визиты не равны заказам и не атрибутируются фразам.",
            "Даты указаны в календарях сервисов. Данные мониторинга доступны за последние две недели.",
            "Отсутствующая строка не равна нулю. Параметры вариантов скрыты, номера действуют в этом отчёте.",
        ],
    }
