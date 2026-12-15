import json
import re
from datetime import date
from urllib.parse import parse_qsl, urlencode, urlunsplit
from zoneinfo import ZoneInfo

from .access import credential, domain, met, request, website
from .state import transaction

COUNTER_FIELDS = (
    "id",
    "name",
    "site",
    "site2",
    "mirrors",
    "mirrors2",
    "permission",
    "labels",
    "time_zone_name",
)


def positive(value):
    if type(value) is not int or value < 1:
        raise ValueError("Expected a positive integer ID")
    return value


def counter_info(counter_id):
    counter = met(
        "GET", f"/counter/{positive(counter_id)}", params={"field": "mirrors"}
    )["counter"]
    return {
        k: counter[k]
        for k in (
            *COUNTER_FIELDS,
            "code",
            "code_status",
            "activity_status",
            "autogoals_enabled",
        )
        if k in counter
    }


def list_counters(offset=1, limit=100):
    if not 1 <= limit <= 1000 or not 1 <= offset <= 100000:
        raise ValueError("limit 1..1000, offset 1..100000")
    data = met(
        "GET",
        "/counters",
        params={"offset": offset, "per_page": limit, "field": "mirrors"},
    )
    rows = [{k: r[k] for k in COUNTER_FIELDS if k in r} for r in data["counters"]]
    more = offset + len(rows)
    total = data.get("rows")
    has_more = len(rows) == limit if total is None else more <= total
    if has_more and (not rows or (more > 100000 and total is not None)):
        raise ValueError("Metrica returned an incomplete list of counters")
    return {
        "counters": rows,
        "next_offset": more if has_more and more <= 100000 else None,
    }


def _counter_host(value):
    if isinstance(value, dict):
        value = value.get("site")
    if not isinstance(value, str) or not value:
        return ""
    return domain(value if "://" in value else "https://" + value)


def counter_domain(row):
    return _counter_host(row.get("site2")) or _counter_host(row.get("site"))


def _counter_bindings(row):
    primary = counter_domain(row)
    hosts = {primary} if primary else set()
    # A missing mirror list is not evidence that the counter has no mirrors.
    lists = [row[k] for k in ("mirrors2", "mirrors") if k in row]
    complete = bool(primary and lists)
    for mirrors in lists:
        if not isinstance(mirrors, list):
            complete = False
            continue
        for mirror in mirrors:
            host = _counter_host(mirror)
            if host:
                hosts.add(host)
            else:
                complete = False
    return hosts, complete


def counter_domains(row) -> set[str]:
    """Primary domain and all explicit mirrors, retaining subdomains including www."""
    return _counter_bindings(row)[0]


def ensure_counter(site_url, name, timezone, autogoals):
    site = domain(site_url)
    if website(site_url).path not in ("", "/") or not name.strip():
        raise ValueError("Use the site's home URL and a nonempty counter name")
    ZoneInfo(timezone)
    with transaction():
        matches = []
        unchecked = []
        seen = set()
        offset = 1
        while offset:
            page = list_counters(offset, 1000)
            for row in page["counters"]:
                counter_id = positive(row.get("id"))
                if counter_id in seen:
                    raise ValueError("Metrica returned an incomplete list of counters")
                seen.add(counter_id)
                hosts, complete = _counter_bindings(row)
                if site not in hosts and not complete:
                    info = counter_info(counter_id)
                    if info.get("id") != counter_id:
                        raise ValueError(
                            "Metrica returned inconsistent counter details"
                        )
                    row = {**row, **{k: info[k] for k in COUNTER_FIELDS if k in info}}
                    hosts, complete = _counter_bindings(row)
                if site in hosts:
                    matches.append(row)
                elif not complete:
                    unchecked.append(counter_id)
            offset = page["next_offset"]
        if unchecked:
            return {
                "created": False,
                "status": "incomplete",
                "unchecked_counter_ids": unchecked,
                "existing": matches,
            }
        if matches:
            return {"created": False, "existing": matches}
        counter = {
            "name": name.strip(),
            "site2": {"site": site},
            "time_zone_name": timezone,
            "autogoals_enabled": autogoals,
        }
        row = met("POST", "/counters", body={"counter": counter})["counter"]
        return {"created": True, "id": row["id"], "site": site}


def goals(counter_id):
    return met("GET", f"/counter/{positive(counter_id)}/goals")["goals"]


def ensure_goal(counter_id, name, kind, value, match):
    if kind not in ("action", "url", "phone", "email") or match not in (
        "exact",
        "contain",
    ):
        raise ValueError("Unsupported goal or comparison")
    if not name.strip() or not value.strip() or (kind != "url" and match != "exact"):
        raise ValueError("Specify the name, target and an applicable match type")
    if kind == "action" and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,80}", value):
        raise ValueError(
            "Use letters, digits, underscores or hyphens for the event identifier"
        )
    desired = {
        "name": name,
        "type": kind,
        "conditions": [{"type": match, "url": value}],
    }
    with transaction():
        for row in goals(counter_id):
            conditions = [
                {k: c.get(k) for k in ("type", "url")}
                for c in row.get("conditions") or []
            ]
            if row["type"] == kind and conditions == desired["conditions"]:
                return {"created": False, "goal": row}
            if row["name"] == name:
                raise ValueError(
                    "Another goal uses that name with different conditions"
                )
        return {
            "created": True,
            "goal": met("POST", f"/counter/{counter_id}/goals", body={"goal": desired})[
                "goal"
            ],
        }


def ensure_label(counter_id, name):
    name = name.strip()
    if not name:
        raise ValueError("Label name is required")
    with transaction():
        counter = counter_info(counter_id)
        labels = met("GET", "/labels")["labels"]
        label = next((l for l in labels if l["name"] == name), None)
        if not label:
            label = met("POST", "/labels", body={"label": {"name": name}})["label"]
        attached = any(l["id"] == label["id"] for l in counter.get("labels", []))
        if not attached:
            met("POST", f"/counter/{counter_id}/label/{positive(label['id'])}")
        return {"label": label, "attached": True, "already_attached": attached}


def developer_handoff(counter_id):
    counter = counter_info(counter_id)
    rows = goals(counter_id)
    examples = []
    for row in rows:
        for condition in row.get("conditions") or []:
            if row["type"] == "action" and condition.get("type") == "exact":
                target = json.dumps(condition["url"], ensure_ascii=True).replace(
                    "<", r"\u003c"
                )
                examples.append(
                    {
                        "goal": row["name"],
                        "javascript": f"ym({counter_id}, 'reachGoal', {target});",
                    }
                )
    if not counter.get("code"):
        raise ValueError("Metrica returned no installation code for this counter")
    return {
        "counter_id": counter_id,
        "site": counter_domain(counter),
        "html": counter["code"],
        "events": examples,
        "goals": rows,
        "installation": [
            "Install the returned HTML once per intended page, respecting the site's consent settings.",
            "For a successful lead or payment fire the event only after confirmed success. Deduplicate retries.",
            "In an SPA verify virtual page views on navigation and avoid duplicate initial hits.",
            "Check the tag in the browser, perform one test conversion, then verify goal statistics in Metrica.",
        ],
        "settings": f"https://metrika.yandex.ru/settings?id={counter_id}",
    }


def tagged_link(url, source, medium, campaign, content=None, term=None):
    u = website(url)
    pairs = [
        (k, v)
        for k, v in parse_qsl(u.query, keep_blank_values=True)
        if k.lower()
        not in {"utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"}
    ]
    if not all(x.strip() for x in (source, medium, campaign)):
        raise ValueError("Source, medium and campaign are required")
    pairs.extend(
        ("utm_" + k, v)
        for k, v in (
            ("source", source),
            ("medium", medium),
            ("campaign", campaign),
            ("content", content),
            ("term", term),
        )
        if v
    )
    return urlunsplit(u._replace(query=urlencode(pairs)))


def _report_filters(landing_domain, yandex_organic, device):
    filters = []
    if landing_domain is not None:
        if not isinstance(landing_domain, str):
            raise ValueError("Expected a bare landing domain")
        host = landing_domain.encode("idna").decode().lower().removesuffix(".")
        if len(host) > 253 or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in host.split(".")
        ):
            raise ValueError("Expected a bare landing domain")
        filters.append(f"ym:s:startURLDomain=='{host}'")
    if type(yandex_organic) is not bool:
        raise ValueError("yandex_organic must be a boolean")
    if yandex_organic:
        filters.extend(
            [
                "ym:s:lastTrafficSource=='organic'",
                "ym:s:lastSourceEngine=='organic.yandex'",
            ]
        )
    if device is not None:
        if device not in ("desktop", "mobile", "tablet", "tv"):
            raise ValueError("Unknown Metrica device category")
        filters.append(f"ym:s:deviceCategory=='{device}'")
    return " AND ".join(filters)


def _report_metrics(goal_id, goal_ids):
    ids = [] if goal_id is None else [positive(goal_id)]
    if goal_ids is not None:
        ids.extend(positive(item) for item in goal_ids)
    # Metrica permits 20 metrics per request. Preserve the caller's goal order.
    unique = dict.fromkeys(ids)
    if len(unique) > 5:
        raise ValueError("Choose at most five distinct goals per report")
    metrics = ["ym:s:visits", "ym:s:users", "ym:s:bounceRate"]
    for goal in unique:
        metrics.extend(
            [
                f"ym:s:goal{goal}reaches",
                f"ym:s:goal{goal}conversionRate",
                f"ym:s:goal{goal}visits",
            ]
        )
    return metrics


def report(
    counter_id,
    start,
    end,
    dimension,
    goal_id=None,
    *,
    offset=1,
    limit=100,
    goal_ids=None,
    landing_domain=None,
    yandex_organic=False,
    device=None,
):
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if first > last:
        raise ValueError("Invalid report period")
    if (
        type(offset) is not int
        or offset < 1
        or type(limit) is not int
        or not 1 <= limit <= 1000
    ):
        raise ValueError("Expected offset >= 1 and limit 1..1000")
    metrics = _report_metrics(goal_id, goal_ids)
    filters = _report_filters(landing_domain, yandex_organic, device)
    dims = {
        "sources": "ym:s:lastTrafficSource",
        "utm": "ym:s:lastUTMCampaign",
        "landing": "ym:s:startURLPath",
        "landing_url": "ym:s:startURL",
        "days": "ym:s:date",
    }
    if dimension not in dims:
        raise ValueError("Unknown Metrica report dimension")
    params = {
        "ids": positive(counter_id),
        "metrics": ",".join(metrics),
        "dimensions": dims[dimension],
        "sort": "-ym:s:visits," + dims[dimension],
        "date1": first.isoformat(),
        "date2": last.isoformat(),
        "limit": limit,
        "offset": offset,
    }
    if filters:
        params["filters"] = filters
    data = request(
        "GET",
        "https://api-metrika.yandex.net/stat/v1/data",
        token=credential("metrica"),
        params=params,
    )
    count = len(data["data"])
    total = data.get("total_rows")
    if total is None or data.get("total_rows_rounded"):
        has_more = count == limit
    else:
        has_more = offset + count <= total
        if has_more and not count:
            raise ValueError("Metrica returned an incomplete report page")
    result = {
        k: data[k]
        for k in (
            "data",
            "totals",
            "total_rows_rounded",
            "sampled",
            "sample_share",
            "sample_size",
            "sample_space",
            "contains_sensitive_data",
            "data_lag",
            "query",
        )
        if k in data
    }
    return {
        **result,
        "total_rows": total,
        "metrics": metrics,
        "offset": offset,
        "limit": limit,
        "returned_rows": count,
        "next_offset": offset + count if has_more else None,
        "has_more": has_more,
        "truncated": has_more,
    }
