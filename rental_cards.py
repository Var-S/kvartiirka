"""Adapters for public Yandex Realty and Domclick rental cards."""

import re
from functools import partial
from urllib.parse import urlsplit

from cian import Cards
from feed_status import FeedError, no_cards

YANDEX_URL = "https://realty.yandex.ru/rostov-na-donu/snyat/kvartira/?sort=DATE_DESC"
DOMCLICK_URL = "https://rostov-na-donu.domclick.ru/arenda/kvartiry"
YANDEX_ID = re.compile(r"/offer/(\d+)/?")
DOMCLICK_ID = re.compile(r"/(?:card/rent(?:/flat)?/|card/rent__flat__|arenda/kvartiry/)(\d+)/?")
AREA = re.compile(r"(\d+(?:[.,]\d+)?)\s*м[²2]", re.I)
ROOMS = re.compile(r"(\d+)\s*[-–]?\s*(?:комн|к\.)", re.I)
FLOOR = re.compile(r"(\d+)\s*(?:/\s*\d+\s*(?:эт|$)|этаж(?:\s+из\s+\d+)?)", re.I)
MONTHLY_PRICE = re.compile(r"(?<!\d)(\d{1,3}(?: \d{3})+|\d+)\s*₽\s*(?:/\s*мес|в\s+месяц)", re.I)
CITY = "Ростов-на-Дону"


def parse(data, final_url, *, name, host, listing, markers):
    final = urlsplit(final_url)
    if "captcha" in final.path.casefold():
        raise FeedError("restricted", f"{name} запросил проверку доступа")
    if final.hostname != host:
        raise FeedError("layout", f"{name} перенаправил запрос на другой сайт")
    reader = Cards(listing, (host,), markers)
    reader.feed(data.decode("utf-8", errors="replace"))
    results = {}
    for card in reader.cards:
        if not card["links"]:
            continue
        items = card["text"]
        title = next((item for item in items if AREA.search(item) and
                      re.search(r"квартир|студи|комн|к\.", item, re.I)), "")
        area = AREA.search(title)
        price = MONTHLY_PRICE.search(" ".join(items))
        address = next((item.split(CITY, 1)[1].strip(" ,") for item in items
                        if CITY in item and item.split(CITY, 1)[1].strip(" ,")), "")
        if not area or not price:
            continue
        rooms = ROOMS.search(title)
        floor = FLOOR.search(title) or next((match for item in items if (match := FLOOR.fullmatch(item))), None)
        district = re.match(r"(?:р-н|район)\s+([^,]+),\s*(.+)", address, re.I)
        listing_id, path = card["links"][0]
        results.setdefault(listing_id, dict(
            id=listing_id, url="https://" + host + path, deal="rent",
            city=CITY, district=district[1] if district else "",
            address=district[2] if district else address,
            title=title, rooms=rooms[1] if rooms else "", area=area[1],
            floor=floor[1] if floor else "", price=price[1].replace(" ", ""),
            owner=any(item.casefold() == "собственник" for item in items),
        ))
    if not results:
        return no_cards(data, final_url, name)
    return list(results.values())


parse_yandex = partial(parse, name="Яндекс Недвижимость", host="realty.yandex.ru",
                       listing=YANDEX_ID, markers=("OffersSerpItem", "SerpItem", "offer-card"))
parse_domclick = partial(parse, name="Домклик", host="rostov-na-donu.domclick.ru",
                         listing=DOMCLICK_ID, markers=("OfferCard", "offer-card", "search-result-item"))
