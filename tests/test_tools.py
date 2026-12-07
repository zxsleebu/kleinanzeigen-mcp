"""The tools end to end through an MCP client, against a fake Kleinanzeigen."""

import httpx
import pytest

from conftest import ToolFailed
from samples import ad, attribute, detail, enum_filter, locations, profile, reputation, search, search_options

pytestmark = pytest.mark.anyio

API = "api.kleinanzeigen.de"
SEARCH = "/api/ads.json"


def paged(ads):
    """A search endpoint that serves `ads` by the request's page and size."""
    def respond(request):
        page, size = int(request.url.params["page"]), int(request.url.params["size"])
        return search(ads[page * size:(page + 1) * size], total=len(ads))
    return respond


async def test_search_summarizes_hits(ka, call):
    ka.on(API, SEARCH, search([ad(1, "iPhone 13 128GB", price=350)], total=4616))
    result = await call("search_kleinanzeigen", query="iPhone 13")
    hit = result["results"][0]
    assert (hit["id"], hit["title"], hit["price_amount"], hit["zip_code"]) == ("1", "iPhone 13 128GB", 350, "85664")
    assert (result["total"], result["has_more"], result["next_offset"]) == (4616, True, 1)
    sent = ka.sent(SEARCH)[0].url.params
    assert (sent["q"], sent["size"], sent["page"]) == ("iPhone 13", "5", "0")


async def test_filters_page_on_until_enough_matches(ka, call):
    ads = ([ad(i, "iPhone 13 Pro 128GB") for i in range(40)]
           + [ad(100 + i, "iPhone 13", description="128 GB, Akku 90%") for i in range(3)])
    ka.on(API, SEARCH, paged(ads))
    result = await call("search_kleinanzeigen", query="iPhone 13", require=["128gb"], exclude=["pro"],
                        title_only=True, rows=3)
    assert [r["id"] for r in result["results"]] == ["100", "101", "102"]
    assert result["scanned"] == 43


async def test_filtered_paging_resumes_mid_page_without_losing_matches(ka, call):
    # matches sit at 0, 2, 4, ... of a 30-ad page; two per call must walk them all
    ads = [ad(i, "iPhone 13" if i % 2 == 0 else "iPhone 13 Pro") for i in range(40)]
    ka.on(API, SEARCH, paged(ads))
    seen, offset = [], 0
    while offset is not None:
        result = await call("search_kleinanzeigen", query="iPhone 13", exclude=["pro"], rows=2, offset=offset)
        seen += [r["id"] for r in result["results"]]
        offset = result.get("next_offset")
    assert seen == [str(i) for i in range(0, 40, 2)]


async def test_plain_search_off_a_page_boundary_skips_into_the_page(ka, call):
    ads = [ad(i, f"Ad {i}") for i in range(40)]
    ka.on(API, SEARCH, paged(ads))
    result = await call("search_kleinanzeigen", query="x", rows=5, offset=27)
    assert [r["id"] for r in result["results"]] == ["27", "28", "29", "30", "31"]
    assert result["next_offset"] == 32


async def test_search_sends_category_attributes_and_ranges(ka, call):
    ka.on(API, SEARCH, search([]))
    await call("search_kleinanzeigen", category="PC-Zubehör & Software", min_price=100, max_price=400,
               attributes={"pc_zubehoer_software.art": ["grafikkarten", "mainboards"]})
    sent = ka.sent(SEARCH)[0].url.params
    assert (sent["categoryId"], sent["minPrice"], sent["maxPrice"]) == ("225", "100.0", "400.0")
    assert sent["attr[pc_zubehoer_software.art]"] == "grafikkarten,mainboards"


async def test_detail_reads_the_whole_ad(ka, call):
    ka.on(API, "/api/ads/7.json", detail(7, "iPhone 13", description="Top<br />Zustand", attributes=[
        attribute("handy_telekom.condition", "Zustand", "gut", "Gut")]))
    result = await call("get_ad_detail", ad_id=7)
    assert result["description"] == "Top\nZustand"
    assert result["shipping_options"] == ["DHL_001"]


async def test_images_come_back_as_image_content(ka):
    from mcp import Client
    from kleinanzeigen import server as main
    ka.on(API, "/api/ads/7.json", detail(7, "iPhone 13", images=3))
    ka.on("img.kleinanzeigen.de", "/", httpx.Response(200, content=b"\xff\xd8jpeg",
                                                      headers={"content-type": "image/jpeg"}))
    async with Client(main.mcp) as client:
        result = await client.call_tool("get_ad_images", {"ad_id": 7, "max_images": 2})
    assert [b.type for b in result.content] == ["text", "image", "image"]
    assert [r.url.params["rule"] for r in ka.sent("/api/v1/prod-ads/images/")] == ["$_1.AUTO", "$_1.AUTO"]


async def _images(ka, count, **args):
    """Call get_ad_images on an ad with `count` photos; return the first
    line and how many images came back."""
    from mcp import Client
    from kleinanzeigen import server as main
    ka.on(API, "/api/ads/7.json", detail(7, "Golf", images=count))
    ka.on("img.kleinanzeigen.de", "/", httpx.Response(200, content=b"\xff\xd8jpeg",
                                                      headers={"content-type": "image/jpeg"}))
    async with Client(main.mcp) as client:
        result = await client.call_tool("get_ad_images", {"ad_id": 7, **args})
    if result.is_error:
        raise ToolFailed(result.content[0].text)
    return result.content[0].text, sum(b.type == "image" for b in result.content)


async def test_every_photo_is_reachable_past_the_per_call_limit(ka):
    head, n = await _images(ka, 35, max_images=35)
    assert n == 30 and head.startswith("Photos 1-30 of 35 ") and head.endswith("the rest from offset=30:")
    head, n = await _images(ka, 35, max_images=35, offset=30)
    assert n == 5 and head.startswith("Photos 31-35 of 35 ") and "offset=" not in head
    sent = [r.url.path for r in ka.sent("/api/v1/prod-ads/images/")][-5:]
    assert sent == [f"/api/v1/prod-ads/images/7-{i}" for i in range(30, 35)]


async def test_high_detail_photos_come_ten_per_call(ka):
    head, n = await _images(ka, 12, max_images=12, detail="high")
    assert n == 10 and head.endswith("the rest from offset=10:")


async def test_an_offset_past_the_last_photo_fails(ka):
    with pytest.raises(ToolFailed, match="ad 7 has 3"):
        await _images(ka, 3, offset=3)


async def test_high_detail_images_ask_for_the_larger_size(ka):
    from mcp import Client
    from kleinanzeigen import server as main
    ka.on(API, "/api/ads/7.json", detail(7, "iPhone 13", images=1))
    ka.on("img.kleinanzeigen.de", "/", httpx.Response(200, content=b"\xff\xd8jpeg",
                                                      headers={"content-type": "image/jpeg"}))
    async with Client(main.mcp) as client:
        await client.call_tool("get_ad_images", {"ad_id": 7, "detail": "high"})
    assert ka.sent("/api/v1/prod-ads/images/")[0].url.params["rule"] == "$_59.AUTO"


async def test_seller_info_joins_profile_and_reputation(ka, call):
    ka.on(API, "/api/users/public/22075716/profile.json", profile())
    ka.on("gateway.kleinanzeigen.de", "/user-reputation-service/", reputation())
    result = await call("get_seller_info", seller_id=22075716)
    assert (result["member_since"], result["total_ads"], result["reputation_score"]) == ("2015-03-01", 40, 4.9)


async def test_a_blocked_profile_still_returns_the_reputation(ka, call):
    ka.on(API, "/api/users/public/", httpx.Response(403, text="Ihre IP wurde gesperrt"))
    ka.on("gateway.kleinanzeigen.de", "/user-reputation-service/", reputation())
    result = await call("get_seller_info", seller_id=22075716)
    assert result["reputation_score"] == 4.9
    assert "blocked this IP range" in result["partial"]


async def test_location_and_filter_lookups(ka, call):
    ka.on(API, "/api/locations.json", locations("Berlin", "Pankow (Berlin)"))
    ka.on(API, "/api/ads/search-metadata/225.json", search_options(
        enum_filter("pc_zubehoer_software.art", "Art", ("grafikkarten", "Grafikkarten"))))
    berlin = await call("search_locations", query="berl")
    assert [loc["name"] for loc in berlin["locations"]] == ["Berlin", "Pankow (Berlin)"]
    assert berlin["count"] == 2
    one = await call("search_locations", query="berl", limit=1)
    assert (one["count"], len(one["locations"])) == (2, 1)
    filters = await call("get_category_filters", category=225)
    assert filters[0]["key"] == "pc_zubehoer_software.art" and filters[0]["multi_select"] is True
    assert filters[0]["values"] == {"grafikkarten": "Grafikkarten"}


async def test_category_filters_narrow_to_one_key(ka, call):
    ka.on(API, "/api/ads/search-metadata/216.json", search_options(
        enum_filter("autos.marke", "Marke", ("bmw", "BMW"), multi=False),
        enum_filter("autos.fuel", "Kraftstoff", ("diesel", "Diesel"))))
    by_label = await call("get_category_filters", category=216, key="marke")
    by_key = await call("get_category_filters", category=216, key="autos.fuel")
    assert ([f["key"] for f in by_label], [f["key"] for f in by_key]) == (["autos.marke"], ["autos.fuel"])
    with pytest.raises(ToolFailed, match="It has: autos.marke, autos.fuel"):
        await call("get_category_filters", category=216, key="farbe")


async def test_category_list(call):
    result = await call("list_categories", query="pc-zubehör")
    assert [c["id"] for c in result["categories"]] == [225]


async def test_paid_top_ads_stay_out_unless_asked_for(ka, call):
    ka.on(API, SEARCH, search([]))
    await call("search_kleinanzeigen", query="iPhone 13")
    await call("search_kleinanzeigen", query="iPhone 13", include_top_ads=True)
    assert [r.url.params["includeTopAds"] for r in ka.sent(SEARCH)] == ["false", "true"]


@pytest.mark.parametrize("filters", [{}, {"exclude": ["zzz"]}])
async def test_paid_placements_on_top_of_a_page_do_not_cost_regular_ads(ka, call, filters):
    # with includeTopAds every page, a short one too, comes back with two paid
    # ads beyond its size
    ads = [ad(i, f"Ad {i}") for i in range(15)]

    def respond(request):
        page, size = int(request.url.params["page"]), int(request.url.params["size"])
        top = [ad(900 + 10 * page + i, "TOP", top=True) for i in range(2)]
        return search(top + ads[page * size:(page + 1) * size], total=len(ads))
    ka.on(API, SEARCH, respond)
    seen, offset = [], 0
    while offset is not None:
        result = await call("search_kleinanzeigen", query="x", include_top_ads=True, rows=5, offset=offset,
                            **filters)
        seen += [r["id"] for r in result["results"] if not r.get("is_top_ad")]
        offset = result.get("next_offset")
    assert seen == [str(i) for i in range(15)]


async def test_a_paid_placement_of_an_ad_already_on_the_page_comes_once(ka, call):
    ka.on(API, SEARCH, search([ad(1, "Ad 1", top=True), ad(1, "Ad 1"), ad(2, "Ad 2")], total=2))
    result = await call("search_kleinanzeigen", query="x", include_top_ads=True)
    assert [r["id"] for r in result["results"]] == ["1", "2"]
    assert "is_top_ad" not in result["results"][0]


async def test_a_filter_paging_on_sends_only_the_first_pages_paid_placements(ka, call):
    ads = [ad(i, "iPhone 13 Pro" if i < 40 else "iPhone 13") for i in range(45)]

    def respond(request):
        page, size = int(request.url.params["page"]), int(request.url.params["size"])
        return search([ad(900 + page, "iPhone 13", top=True)] + ads[page * size:(page + 1) * size],
                      total=len(ads))
    ka.on(API, SEARCH, respond)
    result = await call("search_kleinanzeigen", query="iPhone 13", exclude=["pro"], include_top_ads=True, rows=3)
    assert [r["id"] for r in result["results"]] == ["900", "40", "41", "42"]


async def test_the_empty_page_past_the_paging_cap_keeps_the_total(ka, call):
    def respond(request):
        if request.url.params["page"] == "0":
            return search([ad(i, "Zubehör") for i in range(30)], total=19190)
        return search([], total=0)
    ka.on(API, SEARCH, respond)
    result = await call("search_kleinanzeigen", query="x", exclude=["zubehor"])
    assert (result["total"], result["has_more"]) == (19190, False)


async def test_an_empty_page_ends_the_paging_whatever_total_says(ka, call):
    ka.on(API, SEARCH, search([], total=50))
    result = await call("search_kleinanzeigen", query="x")
    assert result["has_more"] is False and "next_offset" not in result


async def test_detail_of_several_ads_at_once(ka, call):
    ka.on(API, "/api/ads/7.json", detail(7, "iPhone 13"))
    ka.on(API, "/api/ads/8.json", detail(8, "iPhone 14"))
    ka.on(API, "/api/ads/9.json", httpx.Response(404, text="not found"))
    result = await call("get_ad_detail", ids=[7, 8, 9, 7])
    assert [ad["title"] for ad in result["ads"]] == ["iPhone 13", "iPhone 14"]
    assert result["count"] == 2 and [f["id"] for f in result["failed"]] == ["9"]
    with pytest.raises(ToolFailed, match="either 'ad_id' or 'ids'"):
        await call("get_ad_detail")
    with pytest.raises(ToolFailed, match="At most 10"):
        await call("get_ad_detail", ids=list(range(11)))
