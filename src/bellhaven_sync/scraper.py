"""Scrapes every community published on the Bellhaven website.

The directory is paginated, and not every community is in it (new acquisitions
can be linked only from the homepage), so this crawls every internal page
rather than trusting the directory alone.
"""

from __future__ import annotations

import re
from collections import deque
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from .models import Location

_DETAIL_PATH = re.compile(r"^/communities/[^/]+/?$")
_CITY_STATE_ZIP = re.compile(r"^(?P<city>.+?),\s*(?P<state>[A-Z]{2})\s+(?P<zip>\d{5}(?:-\d{4})?)$")
MAX_PAGES = 500


class ScrapeError(RuntimeError):
    pass


def scrape_locations(base_url: str, *, client: httpx.Client | None = None) -> list[Location]:
    owns_client = client is None
    client = client or httpx.Client(timeout=30.0, follow_redirects=True)
    try:
        detail_urls = _discover_detail_pages(client, base_url)
        locations = [parse_detail_page(url, _get(client, url)) for url in sorted(detail_urls)]
    finally:
        if owns_client:
            client.close()
    return locations


def _get(client: httpx.Client, url: str) -> str:
    response = client.get(url)
    response.raise_for_status()
    return response.text


def _discover_detail_pages(client: httpx.Client, base_url: str) -> set[str]:
    host = urlparse(base_url).netloc
    queue = deque([base_url.rstrip("/") + "/"])
    seen: set[str] = set(queue)
    details: set[str] = set()
    while queue:
        if len(seen) > MAX_PAGES:
            raise ScrapeError(f"Crawl exceeded {MAX_PAGES} pages; refusing to continue.")
        url = queue.popleft()
        soup = BeautifulSoup(_get(client, url), "html.parser")
        for anchor in soup.find_all("a", href=True):
            link = urljoin(url, anchor["href"]).split("#")[0]
            parsed = urlparse(link)
            if parsed.netloc != host or parsed.path.startswith("/api") or parsed.path.startswith("/crm"):
                continue
            if _DETAIL_PATH.match(parsed.path):
                details.add(f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}")
            elif link not in seen:
                seen.add(link)
                queue.append(link)
    return details


def parse_detail_page(url: str, html: str) -> Location:
    soup = BeautifulSoup(html, "html.parser")
    heading = soup.find("h1")
    detail = soup.find("dl", class_="detail")
    if heading is None or detail is None:
        raise ScrapeError(f"{url}: not a community detail page")

    fields: dict[str, object] = {}
    for dt in detail.find_all("dt"):
        dd = dt.find_next_sibling("dd")
        if dd is not None:
            fields[dt.get_text(strip=True).lower()] = dd

    address = fields.get("address")
    if address is None:
        raise ScrapeError(f"{url}: no address")
    lines = [line.strip() for line in address.get_text("\n").splitlines() if line.strip()]
    match = _CITY_STATE_ZIP.match(lines[-1]) if len(lines) >= 2 else None
    if match is None:
        raise ScrapeError(f"{url}: unparseable address {lines!r}")

    offerings_dd = fields.get("care offerings")
    offerings = (
        tuple(b.get_text(strip=True) for b in offerings_dd.find_all(class_="badge"))
        if offerings_dd is not None
        else ()
    )

    def text(key: str) -> str:
        node = fields.get(key)
        return node.get_text(" ", strip=True) if node is not None else ""

    return Location(
        slug=urlparse(url).path.rstrip("/").rsplit("/", 1)[-1],
        url=url,
        name=heading.get_text(" ", strip=True),
        street=" ".join(lines[:-1]),
        city=match["city"].strip(),
        state=match["state"],
        zip=match["zip"],
        care_offerings=offerings,
        administrator=text("administrator"),
        phone=text("phone"),
    )
