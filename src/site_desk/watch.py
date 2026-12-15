import json
import secrets
from urllib.parse import urlunsplit

from . import analytics, intake, search
from .access import domain, website
from .state import transaction


def audit(site_url, host_id=None, counter_id=None):
    inspected = intake.inspect_site(site_url)
    pages = inspected["pages"]
    requested = website(site_url)
    final_url = pages[0]["source"]
    snapshot = {
        "pages": {
            p["source"]: {
                k: p[k]
                for k in (
                    "title",
                    "canonical",
                    "h1",
                    "robots",
                    "noindex",
                    "description",
                    "site_name",
                    "organizations",
                    "addresses",
                    "phones",
                    "emails",
                    "contact_evidence",
                    "counter_ids",
                    "counter_evidence",
                    "signals",
                )
            }
            for p in pages
        }
    }
    counters = {
        key: sorted({v for p in pages for v in p["counter_evidence"][key]})
        for key in ("init_ids", "mention_ids", "pixel_ids")
    }
    found = counters["init_ids"]
    result = {
        "requested_url": urlunsplit(
            (requested.scheme, requested.netloc, requested.path or "/", "", "")
        ),
        "final_url": final_url,
        "snapshot": snapshot,
        "incomplete_pages": inspected["incomplete_pages"],
        "installed_counter_ids": found,
        "counter_evidence": {**counters, "transmission_confirmed": None},
    }
    if host_id:
        expected = search.webmaster_host_id(final_url)
        if host_id != expected:
            raise ValueError(
                f"Select the exact Webmaster host of the final page: {expected}"
            )
        detail = search.wm("GET", search.host_path(host_id))
        if search.webmaster_host_id(detail["host_url"]) != expected:
            raise ValueError("Webmaster returned a different origin")
        snapshot["webmaster"] = {
            "verified": detail.get("verified"),
            "diagnostics": search.site_read(host_id, "diagnostics").get("problems", {}),
        }
    if counter_id:
        counter = analytics.counter_info(counter_id)
        if domain(final_url) not in analytics.counter_domains(counter):
            raise ValueError("Metrica counter belongs to another site")
        rows = analytics.goals(counter_id)
        snapshot["metrica"] = {
            "id": counter_id,
            "found_in_html": str(counter_id) in found,
            "goals": {
                str(g["id"]): {
                    k: g[k] for k in ("name", "type", "conditions") if k in g
                }
                for g in rows
            },
            "labels": sorted(l["name"] for l in counter.get("labels", [])),
        }
        result["linking"] = {
            "counter_settings": f"https://metrika.yandex.ru/settings?id={counter_id}",
            "webmaster": "https://webmaster.yandex.ru/sites/",
            "guide": "https://yandex.ru/support/webmaster/ru/indexing-options/link-metrica",
            "status": "Confirm the association in the two cabinets.",
        }
    return result


def changes(old, new, path=""):
    if isinstance(old, dict) and isinstance(new, dict):
        result = []
        for k in sorted(old.keys() | new.keys()):
            p = f"{path}/{k}"
            if k not in old or k not in new:
                result.append({"field": p, "before": old.get(k), "after": new.get(k)})
            else:
                result.extend(changes(old[k], new[k], p))
        return result
    return [] if old == new else [{"field": path, "before": old, "after": new}]


def _snapshot_changes(old, new):
    # Older snapshots conflated comments, event calls, pixels and init. Start
    # tracking these signals when first measured, preserving comparable fields.
    for url, page in new.get("pages", {}).items():
        previous = old.get("pages", {}).get(url)
        if previous is None or "counter_evidence" in previous:
            continue
        for key in ("canonical", "h1", "robots", "noindex", "counter_evidence"):
            previous.setdefault(key, page[key])
        # A legacy ID may now be recognized as an event or a dormant pixel.
        # A newly installed ID is still a real difference.
        if set(page["counter_ids"]) <= set(previous["counter_ids"]):
            previous["counter_ids"] = page["counter_ids"]
            if "metrica" in old and "metrica" in new:
                old["metrica"]["found_in_html"] = new["metrica"]["found_in_html"]
    return changes(old, new)


def check(site_url, host_id=None, counter_id=None):
    u = website(site_url)
    if u.query or u.fragment:
        raise ValueError("Monitor a canonical page URL without a query or fragment")
    key = json.dumps([u.geturl().rstrip("/"), host_id, counter_id])
    # Only the most recently started check of this target can publish its snapshot.
    # Do not block credentials or other monitors during the HTTP calls.
    run = secrets.token_hex(16)
    with transaction() as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS watch_runs (target TEXT PRIMARY KEY, run TEXT NOT NULL)"
        )
        db.execute("INSERT OR REPLACE INTO watch_runs VALUES (?,?)", (key, run))
    try:
        data = audit(site_url, host_id, counter_id)
    except intake.IncompletePage:
        data = {"incomplete_pages": [{"page": site_url, "error": "IncompletePage"}]}
    with transaction() as db:
        if (
            db.execute(
                "DELETE FROM watch_runs WHERE target=? AND run=?", (key, run)
            ).rowcount
            != 1
        ):
            return {"state": "superseded", "baseline_updated": False}
        if data["incomplete_pages"]:
            return {
                "state": "incomplete",
                "pages": data["incomplete_pages"],
                "baseline_updated": False,
            }
        snap = data["snapshot"]
        row = db.execute(
            "SELECT snapshot FROM watches WHERE target=?", (key,)
        ).fetchone()
        delta = _snapshot_changes(json.loads(row[0]), snap) if row else []
        db.execute(
            "INSERT OR REPLACE INTO watches VALUES (?,?)",
            (key, json.dumps(snap, ensure_ascii=False)),
        )
    return {
        "state": ("changed" if delta else "unchanged") if row else "baseline_created",
        "changes": delta,
        "baseline_updated": True,
    }
