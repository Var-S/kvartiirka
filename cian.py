"""Read the public long-term rental results for Rostov-on-Don."""

import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

from feed_status import FeedError, no_cards

URL = "https://rostov.cian.ru/snyat-kvartiru/?sort=creation_date_desc"
CITY_SUBDOMAINS = {"Ростов-на-Дону": "rostov"}
CITY_FEEDS = {
    (city, deal): f"https://{subdomain}.cian.ru/{path}-kvartiru/?sort=creation_date_desc"
    for city, subdomain in CITY_SUBDOMAINS.items()
    for deal, path in (("rent", "snyat"), ("sale", "kupit"))
}
LISTING = re.compile(r"/rent/flat/(\d+)/?$")
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


class Cards(HTMLParser):
    def __init__(self, listing=LISTING, hosts=("rostov.cian.ru", "www.cian.ru", "cian.ru"),
                 markers=("CardComponent",)):
        super().__init__(convert_charrefs=True)
        self.listing = listing
        self.hosts = hosts
        self.markers = markers
        self.stack = []
        self.cards = []
        self.card = None
        self.level = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag not in VOID:
            self.stack.append(tag)
        label = " ".join(attrs.get(key) or "" for key in ("data-name", "data-testid", "class"))
        if self.card is None and (tag == "article" or any(marker in label for marker in self.markers)):
            self.card = {"links": [], "text": []}
            self.level = len(self.stack)
        if self.card is not None and tag == "a":
            href = attrs.get("href") or ""
            try:
                parts = urlsplit(href)
            except ValueError:
                return
            if parts.hostname is None or parts.hostname in self.hosts:
                match = self.listing.fullmatch(parts.path)
                if match:
                    self.card["links"].append((match[1], parts.path))

    def handle_endtag(self, tag):
        if tag in self.stack:
            index = len(self.stack) - 1 - self.stack[::-1].index(tag)
            if self.card is not None and index < self.level:
                self.cards.append(self.card)
                self.card = None
            del self.stack[index:]

    def handle_data(self, data):
        if self.card is not None and (not self.stack or self.stack[-1] not in {"script", "style"}):
            self.card["text"].extend(" ".join(part.split()) for part in data.splitlines() if part.strip())


class CardsMissing(FeedError):
    pass


def parse(data, final_url, *, city="Ростов-на-Дону", deal="rent"):
    final = urlsplit(final_url)
    host = CITY_SUBDOMAINS[city] + ".cian.ru"
    hosts = (host, "www.cian.ru", "cian.ru")
    if "captcha" in final.path.lower() or b"id_captcha_frame_div" in data and b"is_captcha" in data:
        raise FeedError("restricted", "ЦИАН запросил проверку доступа")
    if final.hostname not in hosts:
        raise FeedError("layout", "ЦИАН перенаправил запрос за пределы сайта")
    parser = Cards(re.compile(rf"/{deal}/flat/(\d+)/?$"), hosts)
    parser.feed(data.decode("utf-8", errors="replace"))
    locality = re.compile(rf"(?:^|,\s*)(?:г\.?\s+)?{re.escape(city)}(?=\s*(?:,|$))", re.I)
    price_pattern = r"(?<!\d)(\d{1,3}(?: \d{3})+|\d+)\s*₽"
    if deal == "rent":
        price_pattern += r"\s*/\s*мес"
    offers = {}
    has_listing = False
    for card in parser.cards:
        if not card["links"]:
            continue
        has_listing = True
        text = card["text"]
        joined = " ".join(text)
        title = next((line for line in text if re.search(r"(?:квартира|студия).*м[²2]", line, re.I)), "")
        rooms = re.search(r"(\d+)\s*[-–]?\s*комн", title, re.I)
        area = re.search(r"(\d+(?:[.,]\d+)?)\s*м[²2]", title)
        floor = re.search(r"(\d+)\s*/\s*\d+\s*этаж", title)
        price = re.search(price_pattern, joined)
        location = next((match for line in reversed(text) if (match := locality.search(line))), None)
        if location is None and (city, deal) != ("Ростов-на-Дону", "rent"):
            continue
        address = location.string[location.end():].strip(" ,") if location else ""
        district = re.match(r"р-н\s+([^,]+)\s*,?\s*(.*)", address)
        listing_id, path = card["links"][0]
        offers.setdefault(listing_id, dict(
            id=listing_id, url=f"https://{host}{path}", deal=deal,
            title=title, city=city, district=district[1] if district else "",
            address=district[2] if district else address, rooms=rooms[1] if rooms else "",
            area=area[1] if area else "", floor=floor[1] if floor else "",
            price=price[1].replace(" ", "") if price else "",
            owner=any(line.casefold() == "собственник" for line in text),
        ))
    if not has_listing:
        return no_cards(data, final_url, "ЦИАН", CardsMissing)
    return list(offers.values())
