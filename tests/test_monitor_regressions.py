"""Offline acceptance tests for site intake and persistent watches."""

import gzip
import http.client
import io
import json

import pytest

from site_desk import analytics, intake, search, watch

HOME = "https://shop.example.org/"
CONTACT = HOME + "contacts"


@pytest.fixture(autouse=True)
def private_state(tmp_path, monkeypatch):
    monkeypatch.setenv("SITE_DESK_STATE_DIR", str(tmp_path))


def read_body(headers, data):
    wire = b"HTTP/1.1 200 OK\r\n" + headers.encode() + b"\r\n\r\n" + data

    class Socket:
        def makefile(self, mode):
            return io.BytesIO(wire)

    with http.client.HTTPResponse(Socket()) as response:
        response.begin()
        return intake.html_body(response)


@pytest.mark.parametrize("damaged_url", [HOME, CONTACT])
@pytest.mark.parametrize("transfer", ["plain", "gzip", "chunked"])
def test_truncated_body_preserves_baseline(monkeypatch, damaged_url, transfer):
    def fetch(url, allowed):
        html = (
            b'<title>Home</title><a href="/contacts">Contacts</a>'
            if url == HOME
            else b"<title>Contacts</title><address>Street 1</address>"
        )
        broken = interrupted and url == damaged_url
        if transfer == "chunked":
            wire = f"{len(html):x}\r\n".encode() + html + b"\r\n0\r\n\r\n"
            headers = "Transfer-Encoding: chunked"
            if broken:
                wire = wire[:-15]
        elif transfer == "gzip":
            wire = gzip.compress(html)
            # A complete gzip stream can still be shorter than the declared body.
            headers = (
                f"Content-Encoding: gzip\r\nContent-Length: {len(wire) + int(broken)}"
            )
        else:
            wire = html[:-12] if broken else html
            headers = f"Content-Length: {len(html)}"
        return url, read_body(headers, wire)

    monkeypatch.setattr(intake, "public_page", fetch)
    interrupted = False
    assert watch.check(HOME)["state"] == "baseline_created"
    interrupted = True
    report = watch.check(HOME)
    assert report["state"] == "incomplete"
    assert report["pages"][0]["page"] == damaged_url
    assert not report["baseline_updated"]
    interrupted = False
    assert watch.check(HOME)["state"] == "unchanged"


def test_chunked_response_takes_precedence_over_content_length():
    assert (
        read_body(
            "Transfer-Encoding: chunked\r\nContent-Length: 999",
            b"3\r\nabc\r\n0\r\n\r\n",
        )
        == b"abc"
    )


def test_bad_length_cannot_create_a_baseline(monkeypatch):
    def fetch(url, allowed):
        return url, read_body("Content-Length: invalid", b"<title>Bad</title>")

    monkeypatch.setattr(intake, "public_page", fetch)
    assert watch.check(HOME)["state"] == "incomplete"
    monkeypatch.setattr(intake, "public_page", lambda *_: (HOME, b"<title>OK</title>"))
    assert watch.check(HOME)["state"] == "baseline_created"


@pytest.mark.parametrize(
    "host_id, host_url",
    [
        ("http:shop.example.org:80", "http://shop.example.org/"),
        ("https:www.shop.example.org:443", "https://www.shop.example.org/"),
        ("https:shop.example.org:80", HOME),
        ("https:shop.example.org:443", "http://shop.example.org/"),
    ],
)
def test_webmaster_verification_requires_exact_origin(monkeypatch, host_id, host_url):
    monkeypatch.setattr(intake, "public_page", lambda *_: (HOME, b"Shop"))
    monkeypatch.setattr(
        search, "wm", lambda *_: {"host_url": host_url, "verified": True}
    )
    monkeypatch.setattr(search, "site_read", lambda *_: {"problems": {}})
    with pytest.raises(ValueError, match="Webmaster"):
        watch.audit(HOME, host_id)


def test_webmaster_selects_redirect_destination_with_default_port(monkeypatch):
    final = "https://www.shop.example.org:443/"
    monkeypatch.setattr(intake, "public_page", lambda *_: (final, b"Shop"))
    monkeypatch.setattr(
        search,
        "wm",
        lambda *_: {"host_url": "https://www.shop.example.org", "verified": True},
    )
    monkeypatch.setattr(search, "site_read", lambda *_: {"problems": {}})
    report = watch.audit(HOME, "https:www.shop.example.org:443")
    assert report["snapshot"]["webmaster"]["verified"] is True
    assert report["requested_url"] == HOME
    assert report["final_url"] == final


def test_counter_requires_exact_hostname_or_listed_mirror(monkeypatch):
    counter = {"site": "www.shop.example.org"}
    monkeypatch.setattr(intake, "public_page", lambda *_: (HOME, b"Shop"))
    monkeypatch.setattr(analytics, "counter_info", lambda _: counter)
    monkeypatch.setattr(analytics, "goals", lambda _: [])
    with pytest.raises(ValueError, match="Metrica"):
        watch.audit(HOME, counter_id=123)
    counter["mirrors2"] = [{"site": "shop.example.org"}]
    result = watch.audit(HOME, counter_id=123)
    assert result["snapshot"]["metrica"]["id"] == 123


def test_event_calls_and_inactive_code_do_not_prove_installation(monkeypatch):
    html = b"""<!-- ym(1111,'init',{}) -->
        <div>ym(2222,'init',{})</div>
        <script>
          // ym(3333, 'init', {});
          /* ym(4444, 'init', {}); */
          const sample = "ym(5555,'init',{})";
          ym(6666,'reachGoal','order');
        </script>
        <script type="text/plain">ym(7777,'init',{})</script>
        <template><script>ym(8888, 'init', {})</script></template>
        <noscript><img src="//mc.yandex.ru/watch/9999"></noscript>
        <img src="https://notmc.yandex.ru/watch/1010">"""
    monkeypatch.setattr(intake, "public_page", lambda *_: (HOME, html))
    report = watch.audit(HOME)
    assert report["installed_counter_ids"] == []
    evidence = report["counter_evidence"]
    assert evidence["pixel_ids"] == ["9999"]
    assert evidence["mention_ids"] == ["6666"]
    assert evidence["transmission_confirmed"] is None


def test_static_initialization_is_distinct_from_confirmed_traffic(monkeypatch):
    def fetch(url, allowed):
        if url == HOME:
            return (
                url,
                b"""<a href="/contacts">Contacts</a>
                <script>ym(112233, 'init', {});</script>""",
            )
        return (
            url,
            b"""<script>window.ym("445566", "init", {});</script>
            <img src="https://mc.yandex.com/watch/112233?x=1">""",
        )

    monkeypatch.setattr(intake, "public_page", fetch)
    report = watch.audit(HOME)
    assert report["installed_counter_ids"] == ["112233", "445566"]
    assert report["counter_evidence"]["init_ids"] == ["112233", "445566"]
    assert report["counter_evidence"]["pixel_ids"] == ["112233"]
    assert report["counter_evidence"]["transmission_confirmed"] is None
    contact = report["snapshot"]["pages"][CONTACT]
    assert contact["counter_ids"] == ["445566"]
    assert contact["counter_evidence"]["pixel_ids"] == ["112233"]


def business_html(entries):
    return (
        '<script type="application/ld+json">'
        + json.dumps({"@graph": entries})
        + "</script>"
    ).encode()


def test_branch_choice_keeps_address_phone_hours_and_entrance_together(monkeypatch):
    entries = [
        {
            "@type": "LocalBusiness",
            "name": "Studio",
            "address": f"Street {i}",
            "telephone": str(i) * 3,
            "openingHours": f"Mo 0{i}:00-18:00",
            "entrance": f"Door {i}",
        }
        for i in (1, 2)
    ]
    html = business_html(entries) + b'<a href="tel:999">Reception</a>'
    monkeypatch.setattr(intake, "public_page", lambda *_: (HOME, html))
    draft = intake.business_draft(HOME)
    assert draft["choice_required"] is True
    assert "address" in draft["needs_confirmation"]
    assert "telephone" not in draft["fields"]
    assert [v["value"] for v in draft["conflicts"]["address"]] == [
        "Street 1",
        "Street 2",
    ]
    assert len(draft["branches"]) == 2
    branch = draft["branches"][1]
    assert branch["sources"] == [HOME]
    for key, value in (
        ("address", "Street 2"),
        ("telephone", "222"),
        ("openingHours", "Mo 02:00-18:00"),
        ("entrance", "Door 2"),
    ):
        assert branch["fields"][key] == [{"value": value, "source": HOME}]


def test_same_branch_conflicting_numbers_keep_both_sources(monkeypatch):
    def fetch(url, allowed):
        org = {
            "@type": "Store",
            "name": "Shop",
            "address": {"streetAddress": "Street 5", "addressLocality": "City"},
            "telephone": "111" if url == HOME else "222",
        }
        return url, business_html([org]) + b'<a href="/contacts">Contact</a>'

    monkeypatch.setattr(intake, "public_page", fetch)
    draft = intake.business_draft(HOME)
    assert draft["choice_required"]
    assert len(draft["branches"]) == 1
    branch = draft["branches"][0]
    assert "address" not in branch["needs_confirmation"]
    assert "telephone" in branch["needs_confirmation"]
    assert branch["conflicts"]["telephone"] == [
        {"value": "111", "source": HOME},
        {"value": "222", "source": CONTACT},
    ]


def test_two_unstructured_addresses_do_not_assign_shared_phone(monkeypatch):
    html = b'<address>Street 1</address><address>Street 2</address><a href="tel:999">Call</a>'
    monkeypatch.setattr(intake, "public_page", lambda *_: (HOME, html))
    draft = intake.business_draft(HOME)
    assert draft["choice_required"]
    assert len(draft["branches"]) == 2
    for branch in draft["branches"]:
        assert "telephone" in branch["needs_confirmation"]
        assert "telephone" not in branch["fields"]


def test_address_array_does_not_pair_phones_by_list_order(monkeypatch):
    html = business_html(
        [
            {
                "@type": "Organization",
                "name": "Shop",
                "address": ["Street 1", "Street 2"],
                "telephone": ["111", "222"],
            }
        ]
    )
    monkeypatch.setattr(intake, "public_page", lambda *_: (HOME, html))
    draft = intake.business_draft(HOME)
    assert draft["choice_required"]
    assert len(draft["branches"]) == 2
    for branch in draft["branches"]:
        assert "telephone" in branch["needs_confirmation"]
        assert "telephone" not in branch["fields"]


def test_audit_reads_page_level_yandex_signals_without_fetching_canonical(monkeypatch):
    html = b"""<title>Shop</title><base href="/products/">
        <link rel="Canonical" href="paper?weight=150">
        <meta name="ROBOTS" content="follow, index">
        <meta name="Yandex" content="NoIndex, nofollow">
        <header><h1>Printing <span>A2</span></h1></header>
        <h1>Contacts</h1>"""

    def fetch(url, allowed):
        assert url == HOME
        return HOME, html

    monkeypatch.setattr(intake, "public_page", fetch)
    page = watch.audit(HOME)["snapshot"]["pages"][HOME]
    assert page["canonical"] == HOME + "products/paper?weight=150"
    assert page["h1"] == ["Printing A2", "Contacts"]
    assert page["robots"] == {
        "robots": ["follow", "index"],
        "yandex": ["nofollow", "noindex"],
    }
    assert page["noindex"] is True


def test_watch_reports_changes_to_indexability_and_headings(monkeypatch):
    html = b'<meta name="googlebot" content="noindex"><h1>Old</h1>'
    monkeypatch.setattr(intake, "public_page", lambda *_: (HOME, html))
    assert watch.check(HOME)["state"] == "baseline_created"
    html = b'<meta name="robots" content="none"><h1>New</h1><link rel="canonical" href="/new">'
    delta = watch.check(HOME)["changes"]
    changes = {row["field"].split("/")[-1]: row for row in delta}
    assert changes["noindex"]["before"] is False
    assert changes["noindex"]["after"] is True
    assert changes["canonical"]["after"] == HOME + "new"
    assert changes["h1"]["after"] == ["New"]


@pytest.mark.parametrize("title_changed", [False, True])
def test_legacy_snapshot_adds_signals_silently_but_keeps_real_changes(
    monkeypatch, title_changed
):
    monkeypatch.setattr(
        intake, "public_page", lambda *_: (HOME, b"<title>Shop</title>")
    )
    legacy = watch.audit(HOME)
    page = legacy["snapshot"]["pages"][HOME]
    for key in ("canonical", "h1", "robots", "noindex", "counter_evidence"):
        page.pop(key, None)
    page["counter_ids"] = ["456789"]  # reachGoal counted as installed in old versions
    if title_changed:
        page["title"] = "Before"
    with monkeypatch.context() as patch:
        patch.setattr(watch, "audit", lambda *_: legacy)
        assert watch.check(HOME)["state"] == "baseline_created"
    new_html = b"""<title>Shop</title><h1>Shop</h1><meta name="robots" content="noindex">
        <script>ym(456789,'reachGoal','lead')</script>"""
    monkeypatch.setattr(intake, "public_page", lambda *_: (HOME, new_html))
    report = watch.check(HOME)
    if title_changed:
        assert report["changes"] == [
            {"field": f"/pages/{HOME}/title", "before": "Before", "after": "Shop"}
        ]
    else:
        assert report["state"] == "unchanged"
    assert watch.check(HOME)["state"] == "unchanged"


def test_counter_replacement_still_detected_when_upgrading_baseline(monkeypatch):
    html = b"<script>ym(1111,'init',{})</script>"
    monkeypatch.setattr(intake, "public_page", lambda *_: (HOME, html))
    legacy = watch.audit(HOME)
    page = legacy["snapshot"]["pages"][HOME]
    for key in ("canonical", "h1", "robots", "noindex", "counter_evidence"):
        page.pop(key, None)
    with monkeypatch.context() as patch:
        patch.setattr(watch, "audit", lambda *_: legacy)
        assert watch.check(HOME)["state"] == "baseline_created"
    html = b"<script>ym(2222,'init',{})</script>"
    assert watch.check(HOME)["changes"] == [
        {"field": f"/pages/{HOME}/counter_ids", "before": ["1111"], "after": ["2222"]}
    ]
