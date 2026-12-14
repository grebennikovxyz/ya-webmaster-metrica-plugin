"""Read only public site pages, pinning the validated IP for each hop."""

import gzip
import http.client
import io
import ipaddress
import json
import re
import socket
import ssl
import zlib
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import certifi
from bs4 import BeautifulSoup

from .access import domain, website

MAX_BYTES = 2_000_000
FIELDS = (
    "name",
    "legalName",
    "description",
    "telephone",
    "email",
    "address",
    "openingHours",
    "openingHoursSpecification",
    "geo",
    "entrance",
    "url",
    "sameAs",
    "logo",
    "priceRange",
    "hasMap",
    "contactPoint",
)
CONTACT = re.compile(
    r"контакт|contact|как добраться|о компании|about[- ]?us", re.IGNORECASE
)
# Skip comments and string literals before looking for a literal ym() call.
# Static script text cannot establish whether the browser ran it.
SCRIPT_TOKEN = re.compile(
    r"""//[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z)
    | "(?:\\.|[^"\\])*" | '(?:\\.|[^'\\])*' | \x60(?:\\.|[^\x60\\])*\x60
    | (?<![\w$.])(?:window\.)?ym\s*\(\s*
      (?P<quote>['"]?)(?P<id>[1-9][0-9]{2,11})(?P=quote)\s*(?=[,)])
      (?:,\s*(?P<init>'init'|"init")\s*(?=[,)]))?
    """,
    re.VERBOSE,
)
PIXEL = re.compile(
    r"(?:https?:)?//mc\.yandex\.(?:ru|com)/watch/([1-9][0-9]{2,11})(?:[/?#]|$)",
    re.IGNORECASE,
)


class IncompletePage(ValueError):
    """The response cannot be used to replace a complete snapshot."""


def html_body(response):
    try:
        wire = response.read(MAX_BYTES + 1)
    except http.client.IncompleteRead:
        raise IncompletePage("Incomplete HTTP body") from None
    if len(wire) > MAX_BYTES:
        raise ValueError("Page exceeds 2 MB")
    # A bounded HTTPResponse.read() can return a short body without raising.
    # Chunked responses are framed by the HTTP client, not by Content-Length.
    if not response.getheader("Transfer-Encoding", ""):
        declared = response.getheader("Content-Length")
        if declared and (
            not re.fullmatch(r"[0-9]{1,20}", declared.strip())
            or int(declared) != len(wire)
        ):
            raise IncompletePage("Invalid or incomplete HTTP body")
    encoding = response.getheader("Content-Encoding", "").strip().lower()
    if encoding in ("gzip", "x-gzip") or (
        encoding in ("", "identity") and wire.startswith(b"\x1f\x8b")
    ):
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(wire)) as stream:
                data = stream.read(MAX_BYTES + 1)
        except (OSError, EOFError, zlib.error):
            raise IncompletePage("Incomplete gzip page") from None
        if len(data) > MAX_BYTES:
            raise ValueError("Page exceeds 2 MB after decompression")
        return data
    if encoding not in ("", "identity"):
        raise ValueError("Unsupported page compression")
    return wire


def public_page(url, allowed=None):
    for _ in range(6):
        u = website(url)
        host = domain(url)
        if allowed and host not in allowed:
            raise ValueError("Redirect outside the selected website")
        port = 443 if u.scheme == "https" else 80
        records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses = [ipaddress.ip_address(r[4][0]) for r in records]
        if not addresses or any(
            not ip.is_global
            or ip.is_multicast
            or getattr(ip, "ipv4_mapped", None)
            or getattr(ip, "sixtofour", None)
            or getattr(ip, "teredo", None)
            for ip in addresses
        ):
            raise ValueError("Only publicly routed website addresses are supported")
        connection = http.client.HTTPConnection(host, port, timeout=10)
        try:
            connection.sock = socket.create_connection((str(addresses[0]), port), 10)
            if u.scheme == "https":
                context = ssl.create_default_context()
                context.load_verify_locations(cafile=certifi.where())
                connection.sock = context.wrap_socket(
                    connection.sock, server_hostname=host
                )
            path = quote(u.path or "/", safe="/%:@!$&'()*+,;=-._~")
            query = quote(u.query, safe="=&%/:+?,@")
            connection.request(
                "GET",
                path + ("?" + query if query else ""),
                headers={
                    "User-Agent": "Ya-Webmaster/0.1",
                    "Accept": "text/html",
                    "Accept-Encoding": "gzip",
                },
            )
            res = connection.getresponse()
            if res.status in (301, 302, 303, 307, 308) and res.getheader("Location"):
                url = urljoin(url, res.getheader("Location"))
                continue
            if (
                res.status != 200
                or "html" not in res.getheader("Content-Type", "").lower()
            ):
                raise ValueError(f"Expected an HTML page, HTTP {res.status}")
            data = html_body(res)
            return urlunsplit((u.scheme, u.netloc, u.path or "/", "", "")), data
        finally:
            connection.close()
    raise ValueError("Too many redirects")


def nodes(value):
    if isinstance(value, list):
        for item in value:
            yield from nodes(item)
    elif isinstance(value, dict):
        yield value
        for item in value.values():
            if isinstance(item, (list, dict)):
                yield from nodes(item)


def counter_evidence(soup):
    initialized, mentions, pixels = set(), set(), set()
    for script in soup.select("script:not([src]):not(noscript script)"):
        kind = script.get("type", "").split(";", 1)[0].strip().lower()
        if kind not in (
            "",
            "module",
            "application/javascript",
            "text/javascript",
            "application/ecmascript",
            "text/ecmascript",
        ):
            continue
        for token in SCRIPT_TOKEN.finditer(script.string or ""):
            if token["id"]:
                (initialized if token["init"] else mentions).add(token["id"])
    for img in soup.select("img[src]"):
        if match := PIXEL.match(img["src"].strip()):
            pixels.add(match[1])
    return {
        "init_ids": sorted(initialized),
        "mention_ids": sorted(mentions - initialized),
        "pixel_ids": sorted(pixels),
        "transmission_confirmed": None,
    }


def _page_signals(soup, source):
    canonical = ""
    link = soup.select_one('link[rel~="canonical" i][href]')
    if link:
        base = soup.select_one("base[href]")
        try:
            origin = urljoin(source, base["href"]) if base else source
            target = urljoin(origin, link["href"].strip())
            website(target)
            canonical = target[:2048]
        except ValueError:
            canonical = ""

    robots = {}
    for meta in soup.select("meta[name][content]"):
        agent = meta["name"].strip().lower()
        if agent in ("robots", "yandex"):
            tokens = re.split(r"[,\s]+", meta["content"][:1500].lower())
            robots.setdefault(agent, set()).update(filter(None, tokens))
    return {
        "canonical": canonical,
        "robots": {agent: sorted(tokens) for agent, tokens in robots.items()},
        "noindex": any(tokens & {"none", "noindex"} for tokens in robots.values()),
        "h1": [tag.get_text(" ", strip=True)[:250] for tag in soup.select("h1")[:8]],
    }


def parse_page(source, data):
    soup = BeautifulSoup(data, "html.parser")
    for elem in soup("template"):
        elem.decompose()
    orgs = []
    for script in soup.find_all(
        "script", type=re.compile(r"application/ld\+json", re.IGNORECASE)
    ):
        try:
            graph = json.loads(script.string or "")
        except (ValueError, RecursionError):
            continue
        for obj in nodes(graph):
            kind = obj.get("@type", "")
            kinds = kind if isinstance(kind, list) else [kind]
            if not (
                obj.get("name")
                and (
                    any(
                        t
                        in (
                            "Organization",
                            "LocalBusiness",
                            "Corporation",
                            "Store",
                            "Restaurant",
                            "MedicalClinic",
                            "ProfessionalService",
                        )
                        for t in kinds
                    )
                    or (
                        "address" in obj
                        and any(k in obj for k in ("telephone", "openingHours", "geo"))
                    )
                )
            ):
                continue
            entry = {k: obj[k] for k in FIELDS if k in obj}
            entry["@type"] = kind
            if (
                len(json.dumps(entry, ensure_ascii=False)) <= 12000
                and entry not in orgs
            ):
                orgs.append(entry)
    phones, emails, contact_links = set(), set(), []
    signals = set()
    for a in soup.select("a[href]"):
        href = a.get("href", "").strip()
        if href.lower().startswith(("tel:", "mailto:")):
            is_phone = href.lower().startswith("tel:")
            (phones if is_phone else emails).add(
                unquote(href.split(":", 1)[1].split("?")[0])[:160]
            )
            signals.add("phone_click" if is_phone else "email_click")
        target = urljoin(source, href)
        if (
            CONTACT.search(a.get_text(" ", strip=True) + " " + href)
            and len(contact_links) < 12
            and urlsplit(target).netloc == urlsplit(source).netloc
            and not urlsplit(target).query
        ):
            contact_links.append(target.split("#")[0])
        if "yandex." in href.lower() and ("maps" in href.lower() or "rtext=" in href):
            signals.add("directions_click")
    if soup.select_one("form"):
        signals.add("form_present")
    counters = counter_evidence(soup)
    seo = _page_signals(soup, source)

    def meta(**attrs):
        found = soup.find("meta", attrs=attrs)
        return found.get("content", "")[:1500] if found else ""

    site_name = meta(property="og:site_name")
    description = meta(name="description") or meta(property="og:description")
    title = soup.title.get_text(" ", strip=True)[:250] if soup.title else ""
    address = [
        n.get_text(" ", strip=True)[:600]
        for n in soup.select("address, [itemprop=streetAddress]")
    ][:8]
    for elem in soup(["script", "style", "nav", "header", "footer"]):
        elem.decompose()
    lines = [
        s.strip()[:350]
        for s in soup.stripped_strings
        if re.search(
            r"улица|улиц[аеы] |(?:ул|пр-т|наб|пер)\.\s|режим работы|часы работы|ежедневно|понедельник|пн[–—-]|вход |street|opening hours",
            s,
            re.IGNORECASE,
        )
    ]
    return {
        "source": source,
        **seo,
        "title": title,
        "site_name": site_name,
        "description": description,
        "organizations": orgs[:12],
        "phones": sorted(phones)[:20],
        "emails": sorted(emails)[:20],
        "addresses": address,
        "contact_evidence": list(dict.fromkeys(lines))[:18],
        "signals": sorted(signals),
        "counter_ids": counters["init_ids"],
        "counter_evidence": counters,
    }, list(dict.fromkeys(contact_links))


def inspect_site(url):
    base = domain(url)
    naked = base.removeprefix("www.")
    allowed = {naked, "www." + naked}
    source, data = public_page(url, allowed)
    first, links = parse_page(source, data)
    pages, warnings, visited = [first], [], {source.rstrip("/")}
    for link in links:
        if len(visited) >= 4:
            break
        if link.rstrip("/") in visited:
            continue
        visited.add(link.rstrip("/"))
        try:
            final, data = public_page(link, allowed)
            if not any(page["source"] == final for page in pages):
                pages.append(parse_page(final, data)[0])
        except (OSError, ValueError, http.client.HTTPException) as error:
            warnings.append({"page": link, "error": type(error).__name__})
    return {"pages": pages, "incomplete_pages": warnings}


def _add_candidate(fields, field, value, source):
    if value:
        entry = {"value": value, "source": source}
        if entry not in fields.setdefault(field, []):
            fields[field].append(entry)


def _draft_fields(fields):
    conflicts = {
        key: rows
        for key, rows in fields.items()
        if key
        in (
            "name",
            "legalName",
            "telephone",
            "email",
            "address",
            "openingHours",
            "openingHoursSpecification",
            "geo",
            "entrance",
        )
        and any(row["value"] != rows[0]["value"] for row in rows[1:])
    }
    missing = [
        key
        for key in ("name", "address", "telephone", "openingHours")
        if not fields.get(key)
        and not (key == "openingHours" and fields.get("openingHoursSpecification"))
    ]
    return {
        "fields": fields,
        "conflicts": conflicts,
        # Coordinates alone do not identify a confirmed customer entrance.
        "needs_confirmation": list(
            dict.fromkeys([*missing, *conflicts, "category", "entrance"])
        ),
    }


def business_draft(url):
    evidence = inspect_site(url)
    pages = evidence["pages"]
    candidates, branches = {}, {}

    def add_address(address, source, organization=None):
        if not address:
            return
        key = json.dumps(address, sort_keys=True, ensure_ascii=False)
        fields = branches.setdefault(key, {})
        _add_candidate(fields, "address", address, source)
        _add_candidate(candidates, "address", address, source)
        # Only a single-address organization associates these values with a
        # particular location. Never pair page-wide phone lists by position.
        if organization:
            for k in FIELDS:
                if k != "address":
                    _add_candidate(fields, k, organization.get(k), source)

    for page in pages:
        source = page["source"]
        for org in page["organizations"]:
            addresses = org.get("address")
            if not isinstance(addresses, list):
                addresses = [addresses]
            for address in addresses:
                add_address(address, source, org if len(addresses) == 1 else None)
            for k in FIELDS:
                if k != "address":
                    _add_candidate(candidates, k, org.get(k), source)
        for address in page["addresses"]:
            add_address(address, source)
        for k, values in (
            ("telephone", page["phones"]),
            ("email", page["emails"]),
        ):
            for v in values:
                _add_candidate(candidates, k, v, source)
        _add_candidate(candidates, "description", page["description"], source)
        _add_candidate(candidates, "name", page["site_name"], source)
    summary = _draft_fields(candidates)
    if len(branches) > 1:
        summary["fields"] = {}
    return {
        "website": pages[0]["source"],
        **summary,
        "choice_required": len(branches) > 1 or bool(summary["conflicts"]),
        "branches": [
            {
                **_draft_fields(fields),
                "sources": list(
                    dict.fromkeys(row["source"] for row in fields["address"])
                ),
            }
            for fields in branches.values()
        ],
        "evidence": evidence,
        "business_cabinet": "https://business.yandex.ru/companies/",
        "webmaster_cabinet": "https://webmaster.yandex.ru/sites/",
    }
