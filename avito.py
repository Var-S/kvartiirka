"""Read Avito's public long-term rental results for Rostov-on-Don."""

import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from cian import VOID
from feed_status import FeedError, no_cards

DEFAULT_CITY = "Ростов-на-Дону"
CITY_FEEDS = {
    DEFAULT_CITY: "https://www.avito.ru/rostov-na-donu/kvartiry/sdam/na_dlitelnyy_srok-ASgBAgICAkSSA8gQ8AeQUg?s=104"
}
URL = CITY_FEEDS[DEFAULT_CITY]
SALE_FEEDS = {
    city: url.split("/kvartiry/", 1)[0] + "/kvartiry/prodam-ASgBAgICAUSSA8YQ?s=104"
    for city, url in CITY_FEEDS.items()
}
MARKERS = {"item-title": "title", "item-price": "price", "item-address": "address",
           "item-location": "address", "item-seller-name": "seller", "seller-info/name": "seller",
           "item-description": "description", "item/description": "description", "item-snippet": "description"}
PROPS = {"name": "title", "price": "price", "streetAddress": "address", "description": "description"}
HOSTS = {"avito.ru", "www.avito.ru"}
LISTING_ID = re.compile(r"_(\d+)/?$")


class Cards(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.current = None
        self.cards = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        marker = attrs.get("data-marker")
        root = self.current is None and marker == "item"
        if root:
            self.current = {key: [] for key in ("title", "price", "price_meta", "address", "seller", "url",
                                               "description", "photo")}
        field = MARKERS.get(marker) or PROPS.get(attrs.get("itemprop"))
        if self.current is not None:
            if field and attrs.get("content"):
                self.current["price_meta" if field == "price" else field].append(attrs["content"])
            if tag == "img":
                for key in ("src", "data-src", "data-original", "srcset", "data-srcset"):
                    if value := attrs.get(key):
                        if key.endswith("srcset"):
                            self.current["photo"].extend(part.split()[0] for part in value.split(",") if part.strip())
                        else:
                            self.current["photo"].append(value)
            elif attrs.get("itemprop") == "image" and (value := attrs.get("content") or attrs.get("href")):
                self.current["photo"].append(value)
            if tag == "a" and attrs.get("href"):
                parent_field = next((parent for _, parent, boundary in reversed(self.stack)
                                     if parent or boundary), None)
                if field == "title" or (field is None and parent_field == "title"):
                    self.current["url"].append(attrs["href"])
        if tag not in VOID:
            self.stack.append((tag, field, root))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                if any(frame[2] for frame in self.stack[index:]):
                    self.cards.append(self.current)
                    self.current = None
                del self.stack[index:]
                break

    def handle_data(self, data):
        if self.current is not None and data.strip():
            field = next((field for _, field, root in reversed(self.stack) if field or root), None)
            if field:
                self.current[field].append(data.strip())


def listing_id(link, city):
    city_path = urlsplit(CITY_FEEDS[city]).path.split("/")[1]
    if (link.hostname in HOSTS and link.scheme in ("http", "https")
            and link.path.split("/")[1:2] == [city_path]):
        if match := LISTING_ID.search(link.path):
            return match[1]
    return None


def photo_url(value):
    if not isinstance(value, str) or not value or len(value) > 2048:
        return ""
    try:
        link = urlsplit(value)
        host = link.hostname or ""
        if (link.scheme == "https" and (host == "avito.st" or host.endswith(".avito.st"))
                and link.port in (None, 443) and not link.username and not link.password):
            return link._replace(fragment="").geturl()
    except ValueError:
        pass
    return ""


def brief_description(value):
    description = " ".join(value.replace("\x00", "").split()) if isinstance(value, str) else ""
    return description if len(description) <= 220 else description[:219].rstrip() + "…"


def parse(data, final_url, *, city=DEFAULT_CITY, deal="rent"):
    location = urlsplit(final_url)
    city_path = urlsplit(CITY_FEEDS[city]).path.split("/")[1]
    if location.hostname not in HOSTS or location.path.split("/")[1:2] != [city_path]:
        raise FeedError("layout", "Авито перенаправил запрос на другую выдачу")
    parser = Cards()
    parser.feed(data.decode("utf-8", errors="replace"))
    offers = {}
    for card in parser.cards:
        for href in card["url"]:
            try:
                link = urlsplit(urljoin(final_url, href))
            except ValueError:
                continue
            if identifier := listing_id(link, city):
                break
        else:
            continue
        title = " ".join(card["title"])
        address = " ".join(card["address"]).strip()
        rooms = re.search(r"(\d+)\s*[-–]?\s*к\.", title, re.I)
        area = re.search(r"(\d+(?:[.,]\d+)?)\s*м[²2]", title)
        floor = re.search(r"(\d+)\s*/\s*\d+\s*эт", title)
        price_meta = next((value.strip() for value in card["price_meta"] if re.fullmatch(r"[0-9]+", value.strip())), "")
        price = re.search(r"\d+(?:\s+\d{3})*", " ".join(card["price"]))
        parts = [part.strip() for part in address.split(",") if part.strip()]
        district = ""
        street = []
        for part in parts:
            if part.casefold() == city.casefold() or (
                city == DEFAULT_CITY and part.casefold() in {"ростовская область", "ростовская обл."}
            ):
                continue
            match = re.fullmatch(r"(?:р-н|район)\s+(.+)|(.+?)\s+(?:р-н|район)", part, re.I)
            if match:
                district = match[1] or match[2]
            else:
                street.append(part)
        photo = next((photo for value in card["photo"]
                      if (photo := photo_url("https:" + value if value.startswith("//") else value))), "")
        description = brief_description(" ".join(card["description"]))
        offer = offers.setdefault(identifier, dict(id=identifier, url="https://www.avito.ru" + link.path,
                           deal=deal, city=city, title=title, address=", ".join(street),
                           district=district, rooms=rooms[1] if rooms else "",
                           area=area[1] if area else "", floor=floor[1] if floor else "",
                           price=price_meta or ("".join(price[0].split()) if price else ""),
                           owner=any(text.casefold() == "собственник" for text in card["seller"]),
                           photo=photo, description=description))
        offer["photo"] = offer["photo"] or photo
        offer["description"] = offer["description"] or description
    if not offers:
        return no_cards(data, final_url, "Авито")
    return list(offers.values())
