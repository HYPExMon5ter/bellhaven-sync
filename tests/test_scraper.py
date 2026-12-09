from __future__ import annotations

import httpx

from bellhaven_sync.scraper import parse_detail_page, scrape_locations

DETAIL = """
<html><body><div class="wrap">
  <h1>Bellhaven Shores of Erie</h1>
  <dl class="detail">
    <dt>Address</dt><dd>4930 W Lake Rd<br>Erie, PA 16505</dd>
    <dt>Care Offerings</dt><dd><span class="badge">Assisted Living</span><span class="badge">Memory Support</span></dd>
    <dt>Administrator</dt><dd>Angela Quinn</dd>
    <dt>Phone</dt><dd>(614) 792-9343</dd>
  </dl>
</div></body></html>
"""


def test_parse_detail_page():
    loc = parse_detail_page("https://x.test/communities/bellhaven-shores-of-erie", DETAIL)
    assert loc.slug == "bellhaven-shores-of-erie"
    assert (loc.name, loc.street, loc.city, loc.state, loc.zip) == (
        "Bellhaven Shores of Erie", "4930 W Lake Rd", "Erie", "PA", "16505",
    )  # fmt: skip
    assert loc.care_offerings == ("Assisted Living", "Memory Support")
    assert loc.administrator == "Angela Quinn"


def test_crawl_finds_communities_linked_only_from_homepage():
    pages = {
        "/": '<a href="/communities">all</a> <a href="/communities/hidden-gem">new!</a>',
        "/communities": '<a href="/communities/listed">x</a> <a href="/communities?page=2">next</a>',
        "/communities?page=2": '<a href="/communities/listed-two">y</a>',
    }

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.url.path + (f"?{request.url.query.decode()}" if request.url.query else "")
        if key in pages:
            return httpx.Response(200, text=pages[key])
        slug = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, text=DETAIL.replace("Bellhaven Shores of Erie", slug))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    names = sorted(l.name for l in scrape_locations("https://x.test", client=client))
    assert names == ["hidden-gem", "listed", "listed-two"]
