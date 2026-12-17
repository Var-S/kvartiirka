"""Read public monthly flat rentals in Rostov-on-Don from BPRU."""

import re
from urllib.parse import urlsplit

from cian import Cards
from feed_status import FeedError, no_cards

HOST = "bpru.ru"
URL = "https://bpru.ru/rostov-on-don/catalog-rent?sorting=descDate"
LISTING = re.compile(r"/rostov-on-don/realty/(\d+)/?")
FLAT = re.compile(r"^(?:(\d+)\s*-\s*к(?:омн(?:атная)?)?\.?\s+квартир[аы]|(?:квартира[- ]?)?студия)\b", re.I)
AREA = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:кв\.?\s*м\.?|м[²2])", re.I)
PRICE = re.compile(r"(\d+(?:\s+\d{3})*)\s*₽\s*/\s*мес\b", re.I)
FLOOR = re.compile(r"(\d+)\s*/\s*\d+\s*этаж", re.I)
OWNER = re.compile(r"\b(?:я\s+собственник|от\s+собственника|сдаю\s+сам[а]?|собственник\s*[,!.])", re.I)


def parse(data, final_url):
    if urlsplit(final_url).hostname != HOST:
        raise FeedError("layout", "БезПосредников перенаправил запрос на другой сайт")
    reader = Cards(LISTING, (HOST,), ("b-apartment_cat",))
    reader.feed(data.decode("utf-8", errors="replace"))
    offers = {}
    for card in reader.cards:
        if not card["links"]:
            continue
        title = next((line for line in card["text"] if FLAT.match(line)), "")
        flat = FLAT.match(title)
        text = " ".join(card["text"])
        price = PRICE.search(text)
        if not flat or not price:
            continue
        area = AREA.search(title)
        floor = FLOOR.search(text)
        key, path = card["links"][0]
        offers[key] = dict(
            id=key, title=title, url=f"https://{HOST}{path}", deal="rent", city="Ростов-на-Дону",
            rooms=flat[1] or "", area=area[1] if area else "", floor=floor[1] if floor else "",
            price="".join(price[1].split()), owner=bool(OWNER.search(text)),
        )
    return list(offers.values()) if offers else no_cards(data, final_url, "БезПосредников")
