import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import subprocess
import socketserver
import threading
import time
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import cycle
from functools import partial
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import public_bot
import cian
import avito
import bpru
import rental_cards
import telemetry
import tariffs
from feed_status import FeedError, retry_delay
from proxy_config import LOCAL_PROXY_URL_FILE, load_proxy_urls

ROOT = Path(__file__).resolve().parent
DB = Path(os.environ.get("KV_DB", ROOT / "tracker.sqlite3"))
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
INTERVAL = max(30, int(os.environ.get("KV_INTERVAL", "60")))
PORT = int(os.environ.get("KV_PORT", "8765"))
PUBLIC_PORT = int(os.environ.get("KV_PUBLIC_PORT", "0"))
METRICS_SOCKET = os.environ.get("KV_METRICS_SOCKET")
BROWSER_WORKER_TOKEN = os.environ.get("KV_BROWSER_WORKER_TOKEN", "")
BROWSER_CHECK_INTERVAL = 300
OPEN_TAB_INTERVAL = 60
LOCAL_DOM_LEASE = 540  # Five minutes of idle time, then the tab reload and scroll.
BROWSER_LEASE_SECONDS = 140
AVITO_WORKER_LOCK = threading.Lock()
BROWSER_PYTHON = os.environ.get("KV_BROWSER_PYTHON")
BOT_USERNAME = os.environ.get("KV_BOT_USERNAME", "")
PROXY_URL = os.environ.get("KV_PROXY_URL", "").strip()
PROXY_FILE = os.environ.get("KV_PROXY_FILE")
if PROXY_FILE:
    proxy_urls = load_proxy_urls(Path(PROXY_FILE))
elif "KV_PROXY_URLS" in os.environ:
    proxy_urls = json.loads(os.environ["KV_PROXY_URLS"])
elif PROXY_URL:
    proxy_urls = [PROXY_URL]
elif LOCAL_PROXY_URL_FILE.is_file():
    proxy_urls = [LOCAL_PROXY_URL_FILE.read_text(encoding="utf-8-sig").strip()]
else:
    proxy_urls = []
PROXIES = cycle(proxy_urls)
PROXY_LOCK = threading.Lock()
PROVIDERS = {
    "cian": (cian.URL, "ЦИАН", cian.parse),
    "avito": (avito.URL, "Авито", avito.parse),
    "domclick": (rental_cards.DOMCLICK_URL, "Домклик", rental_cards.parse_domclick),
    "yandex": (rental_cards.YANDEX_URL, "Яндекс Недвижимость", rental_cards.parse_yandex),
    "bpru": (bpru.URL, "БезПосредников", bpru.parse),
}
PARSERS = {url: (name, parse) for url, name, parse in PROVIDERS.values()}
PARSERS.update({
    url: ("ЦИАН", partial(cian.parse, city=city, deal=deal))
    for (city, deal), url in cian.CITY_FEEDS.items()
})
AVITO_FEEDS = {(city, deal): url for deal, feeds in (("rent", avito.CITY_FEEDS), ("sale", avito.SALE_FEEDS))
               for city, url in feeds.items()}
AVITO_SEARCHES = {url: (city, deal) for (city, deal), url in AVITO_FEEDS.items()}
PARSERS.update({url: ("Авито", partial(avito.parse, city=city, deal=deal))
                for url, (city, deal) in AVITO_SEARCHES.items()})
SOURCE_MINIMUMS = {"cian": 300, "avito": 300, "domclick": 420, "yandex": 600, "bpru": 600}
SOURCE_INTERVALS = {
    url: max(30, int(os.environ.get(f"KV_INTERVAL_{key.upper()}", str(max(INTERVAL, SOURCE_MINIMUMS[key])))))
    for key, (url, _, _) in PROVIDERS.items()
}
SOURCE_INTERVALS.update(dict.fromkeys(cian.CITY_FEEDS.values(), SOURCE_INTERVALS[cian.URL]))
SOURCE_INTERVALS.update(dict.fromkeys(AVITO_SEARCHES, SOURCE_INTERVALS[avito.URL]))
CSRF = secrets.token_urlsafe(32)
DEFAULTS = dict(city="", district="", deal="sale", rooms="", price_min=0, price_max=0,
                area_min=0, skip_first=False, owner_only=False, hide_suspicious=False,
                enabled=True, sources=[])


def connect():
    db = sqlite3.connect(DB, timeout=15)
    db.row_factory = sqlite3.Row
    return db


def setup():
    with closing(connect()) as db, db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS feeds (url TEXT PRIMARY KEY, checked INTEGER, error TEXT);
        CREATE TABLE IF NOT EXISTS seen (source TEXT, id TEXT, PRIMARY KEY(source,id));
        CREATE TABLE IF NOT EXISTS feed_cities (
            source TEXT NOT NULL, city TEXT NOT NULL, PRIMARY KEY(source, city)
        );
        CREATE TABLE IF NOT EXISTS matches (id INTEGER PRIMARY KEY, fingerprint TEXT UNIQUE,
            offer TEXT, found INTEGER, delivered INTEGER);
        """)
        public_bot.setup(db)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(feeds)")}
        for name in ("next_at", "rate_streak"):
            if name not in columns:
                db.execute(f"ALTER TABLE feeds ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
        telemetry.setup(db)
        for key, (url, _, _) in PROVIDERS.items():
            marker = key + "_initialized"
            if os.environ.get("KV_ENABLE_" + key.upper()) == "1" and not get(db, marker):
                settings = get(db, "settings", DEFAULTS)
                put(db, "settings", dict(settings, sources=list(dict.fromkeys([*settings["sources"], url]))))
                put(db, marker, True)


def get(db, key, fallback=None):
    row = db.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else fallback


def put(db, key, value):
    db.execute("INSERT OR REPLACE INTO config VALUES (?,?)", (key, json.dumps(value, ensure_ascii=False)))


def norm(value):
    return " ".join(str(value or "").casefold().replace("ё", "е").split())


def number(value):
    try:
        result = float(str(value).replace(",", "."))
        return result if 0 < result < 1e12 else 0
    except (ValueError, TypeError):
        return 0


def http_url(value):
    try:
        parts = urlsplit(str(value))
        return parts.scheme in ("http", "https") and bool(parts.hostname) and not parts.username
    except ValueError:
        return False


def tags(node):
    for item in node.iter():
        item.tag = item.tag.split("}")[-1]


def read_feed(url):
    provider = PARSERS.get(url)
    request = urllib.request.Request(url, headers={
        "User-Agent": "KvartirkaTracker/2.0",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    })
    try:
        with PROXY_LOCK:
            proxy_url = next(PROXIES, None)
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        ) if proxy_url else urllib.request.build_opener()
        with opener.open(request, timeout=12) as response:
            data = response.read(8_000_001)
            final_url = response.url
    except (urllib.error.URLError, TimeoutError) as exc:
        if provider:
            name, _ = provider
            if isinstance(exc, urllib.error.HTTPError):
                status = "rate_limited" if exc.code == 429 else "restricted" if exc.code in (401, 403, 439) else "http_error"
                raise FeedError(status, f"{name} вернул HTTP {exc.code}", exc.headers.get("Retry-After")) from exc
            if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
                raise FeedError("timeout", f"{name}: истёк тайм-аут ответа") from exc
            raise FeedError("network_error", f"{name} не ответил с сервера") from exc
        raise
    if len(data) > 8_000_000:
        raise ValueError("Файл больше 8 МБ")
    if provider:
        try:
            return provider[1](data, final_url)
        except FeedError as error:
            browser_source = (
                "cian" if url == cian.URL and isinstance(error, cian.CardsMissing)
                else "avito" if url == avito.URL and error.status == "layout" and b"catalog-serp" in data
                else None
            )
            if not browser_source or not BROWSER_PYTHON or proxy_url:
                raise
            name, parse = provider
            try:
                result = subprocess.run(
                    [BROWSER_PYTHON, str(ROOT / "render_listing.py"), browser_source],
                    env={key: os.environ[key] for key in ("HOME", "PATH", "PLAYWRIGHT_BROWSERS_PATH") if key in os.environ},
                    capture_output=True, timeout=28, check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise FeedError("timeout", f"Chromium: истёк тайм-аут загрузки ({name})") from exc
            except OSError as exc:
                raise FeedError("network_error", f"Не удалось запустить Chromium ({name})") from exc
            if result.returncode == 3:
                raise FeedError("restricted", f"{name}: браузеру ограничен доступ")
            if result.returncode == 4:
                raise FeedError("rate_limited", f"{name} вернул HTTP 429", result.stdout.decode("ascii", errors="ignore").strip())
            if result.returncode == 5:
                raise FeedError("timeout", f"Chromium: истёк тайм-аут загрузки ({name})")
            if result.returncode or len(result.stdout) > 8_000_000:
                raise FeedError("network_error", f"Chromium не получил страницу ({name})")
            return parse(result.stdout, final_url)
    if data.lstrip().startswith((b"{", b"[")):
        payload = json.loads(data)
        offers = payload.get("offers") if isinstance(payload, dict) else payload
        if not isinstance(offers, list) or any(not isinstance(item, dict) for item in offers):
            raise ValueError("Ожидается массив объявлений")
        return offers
    if b"<!DOCTYPE" in data.upper():
        raise ValueError("DOCTYPE в XML не поддерживается")
    root = ET.fromstring(data)
    tags(root)
    if root.tag not in ("realty-feed", "offers"):
        raise ValueError("Ожидается XML-лента недвижимости YRL")
    offers = []
    for node in root.findall(".//offer"):
        def val(path):
            return node.findtext(path, "").strip()
        offers.append(dict(id=node.get("internal-id"), url=val("url"),
                           title=val("title"), deal=val("type"), city=val("location/locality-name"),
                           district=val("location/sub-locality-name"), address=val("location/address"),
                           rooms=val("rooms"), area=val("area/value"), floor=val("floor"),
                           price=val("price/value"), currency=val("price/currency"),
                           category=val("category"), owner=norm(val("sales-agent/category")) == "владелец"))
    return offers


def clean(raw, source):
    link = str(raw.get("url") or "").strip()[:2000]
    if not http_url(link):
        return None
    kind = norm(raw.get("category"))
    if kind and kind not in ("flat", "apartment", "квартира", "апартаменты"):
        return None
    deal = {"sale": "sale", "продажа": "sale", "rent": "rent", "аренда": "rent"}.get(norm(raw.get("deal")))
    currency = norm(raw.get("currency"))
    if not deal or currency not in ("", "rub", "rur", "руб", "₽"):
        return None
    offer = {key: str(raw.get(key) or "").strip()[:240] for key in ("title", "city", "district", "address")}
    offer.update({key: number(raw.get(key)) for key in ("rooms", "area", "floor", "price")})
    offer.update(id=str(raw.get("id") or link)[:2000], url=link, deal=deal, source=source,
                 owner=raw.get("owner") is True, suspicious=raw.get("suspicious") is True or not offer["price"] or not offer["address"])
    offer["title"] = offer["title"] or (f'{offer["rooms"]:g}-комнатная квартира' if offer["rooms"] else "Квартира")
    if source in avito.HOSTS:
        offer["photo"] = avito.photo_url(raw.get("photo"))
        offer["description"] = avito.brief_description(raw.get("description"))
    return offer


def fits(o, s):
    return (o["deal"] == s["deal"]
            and (not s["city"] or norm(o["city"]) == norm(s["city"]))
            and (not s["district"] or norm(s["district"]) in norm(o["district"]))
            and (not s["rooms"] or o["rooms"] == number(s["rooms"]))
            and (not (s["price_min"] or s["price_max"]) or bool(o["price"]))
            and o["price"] >= s["price_min"]
            and (not s["price_max"] or o["price"] <= s["price_max"])
            and o["area"] >= s["area_min"]
            and (not s["skip_first"] or o["floor"] > 1)
            and (not s["owner_only"] or o["owner"])
            and (not s["hide_suspicious"] or not o["suspicious"]))


def fingerprint(o):
    if o["city"] and o["address"] and o["rooms"] and o["area"] and o["floor"]:
        fields = (o["deal"], norm(o["city"]), norm(o["address"]), o["rooms"], o["area"], o["floor"])
    else:
        parts = urlsplit(o["url"])
        fields = (parts.netloc.casefold(), parts.path.rstrip("/"), parts.query)
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def active_bot_searches(db):
    rows = db.execute("""SELECT chat,settings FROM subscriptions
                        WHERE json_extract(settings, '$.enabled')=1
                        AND (NOT ? OR chat IN (SELECT chat FROM bot_access))
                        AND (NOT ? OR chat IN (SELECT chat FROM tariff_access WHERE expires>?))""",
                      (get(db, "telegram_require_start", False), tariffs.ENABLED, int(time.time())))
    return [(row["chat"], json.loads(row["settings"])) for row in rows]


def poll(db, url, settings, *, browser=None, browser_interval=BROWSER_CHECK_INTERVAL, preview_filters=None):
    started = int(time.time())
    clock = time.monotonic()
    interval = browser_interval if browser is not None else SOURCE_INTERVALS.get(url, INTERVAL)
    try:
        offers = read_feed(url) if browser is None else read_browser_page(browser, url)
    except Exception as exc:
        status = exc.status if isinstance(exc, FeedError) else "error"
        message = str(exc) if isinstance(exc, ValueError) else "Не удалось прочитать ленту"
        previous = db.execute("SELECT rate_streak FROM feeds WHERE url=?", (url,)).fetchone()
        streak = ((previous["rate_streak"] if previous else 0) + 1) if status == "rate_limited" else 0
        now = int(time.time())
        delay = interval
        if streak:
            limits = {"minimum": 3600, "maximum": 86400} if url in AVITO_SEARCHES else {}
            delay = retry_delay(interval, streak, exc.retry_after, now, **limits)
        elif url in AVITO_SEARCHES and status == "restricted":
            delay = retry_delay(max(interval, 3600), 0, exc.retry_after, now)
        with db:
            if url in AVITO_SEARCHES and status in ("rate_limited", "restricted"):
                put(db, "avito_cooldown", max(get(db, "avito_cooldown", 0), now + delay))
            db.execute("""INSERT INTO feeds(url,error,next_at,rate_streak) VALUES (?,?,?,?)
                          ON CONFLICT(url) DO UPDATE SET error=excluded.error,
                          next_at=excluded.next_at, rate_streak=excluded.rate_streak""",
                       (url, message[:200], now + delay, streak))
            telemetry.record(db, url, started, time.monotonic() - clock, message[:200], status=status)
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if settings != get(db, "settings", DEFAULTS):
            return
        row = db.execute("SELECT checked FROM feeds WHERE url=?", (url,)).fetchone()
        subscriptions = active_bot_searches(db)
        read_count = new_count = match_count = 0
        preview_count = 0
        preview = []
        cities = set()
        for raw in offers:
            offer = clean(raw, urlsplit(url).hostname)
            if not offer:
                continue
            read_count += 1
            if preview_filters is not None and fits(offer, preview_filters):
                preview_count += 1
                if len(preview) < 12:
                    preview.append({key: offer[key] for key in ("title", "url", "price", "address")})
            if 0 < len(offer["city"]) <= 120:
                cities.add(offer["city"])
            new = db.execute("INSERT OR IGNORE INTO seen VALUES (?,?)", (url, offer["id"])).rowcount
            if not (row and row["checked"] and new):
                continue
            new_count += 1
            if settings["enabled"] and fits(offer, settings):
                match_count += db.execute(
                    "INSERT OR IGNORE INTO matches(fingerprint,offer,found) VALUES (?,?,?)",
                    (fingerprint(offer), json.dumps(offer, ensure_ascii=False), int(time.time()))
                ).rowcount
            for chat, filters in subscriptions:
                if fits(offer, filters):
                    match_count += public_bot.enqueue(db, chat, offer_message(offer), fingerprint(offer),
                                                      photo=offer.get("photo"))
        db.executemany("INSERT OR IGNORE INTO feed_cities VALUES (?,?)",
                       ((url, city) for city in cities))
        now = int(time.time())
        db.execute("""INSERT INTO feeds(url,checked,next_at) VALUES (?,?,?)
                    ON CONFLICT(url) DO UPDATE SET checked=excluded.checked, error=NULL,
                    next_at=excluded.next_at, rate_streak=0""", (url, now, now + interval))
        telemetry.record(db, url, started, time.monotonic() - clock,
                         counts=(read_count, new_count, match_count), status="ok" if read_count else "empty")
        if preview_filters is not None:
            return {"count": preview_count, "offers": preview}


def read_browser_page(payload, url):
    state = payload.get("status")
    if state in ("rate_limited", "restricted", "network_error", "layout"):
        messages = {
            "rate_limited": "Авито вернул HTTP 429 в браузере",
            "restricted": "Авито ограничил доступ в браузере",
            "network_error": "Браузер не загрузил выдачу Авито",
            "layout": "Браузер не нашёл карточки в выдаче Авито",
        }
        retry_after = payload.get("retry_after")
        raise FeedError(state, messages[state], retry_after if isinstance(retry_after, str) else None)
    if state == "empty":
        return []
    if "offers" in payload:
        city, deal = AVITO_SEARCHES[url]
        offers = []
        for row in payload["offers"]:
            link = urlsplit(row["url"])
            if identifier := avito.listing_id(link, city):
                offers.append(dict(row, id=identifier, city=city, deal=deal,
                                   url="https://www.avito.ru" + link.path))
        if not offers:
            raise FeedError("layout", "Локальный парсер не передал карточки выбранного города")
        return offers
    return PARSERS[url][1](payload["cards"].encode(), url)


def publish_local_avito(db, payload):
    url = AVITO_FEEDS[payload.get("city", avito.DEFAULT_CITY), payload.get("deal", "rent")]
    raw_offers = read_browser_page(payload, url)
    host = urlsplit(url).hostname
    offers = [offer for raw in raw_offers if (offer := clean(raw, host))]
    queued = 0
    seeded = {}
    with db:
        db.execute("BEGIN IMMEDIATE")
        known_subscribers = {row[0] for row in db.execute("SELECT chat FROM bot_avito_seeds WHERE source=?", (url,))}
        subscriptions = active_bot_searches(db)
        for offer in offers:
            new = db.execute("INSERT OR IGNORE INTO seen VALUES (?,?)", (url, offer["id"])).rowcount
            for chat, filters in subscriptions:
                if chat in known_subscribers and not new:
                    continue
                if seeded.get(chat, 0) >= 20 or not fits(offer, filters):
                    continue
                count = public_bot.enqueue(db, chat, offer_message(offer), fingerprint(offer), photo=offer.get("photo"))
                queued += count
                if chat not in known_subscribers:
                    seeded[chat] = seeded.get(chat, 0) + count
        db.executemany("INSERT OR IGNORE INTO bot_avito_seeds VALUES (?,?)", ((chat, url) for chat in seeded))
        put(db, "avito_local_until", int(time.time()) + LOCAL_DOM_LEASE)
    return {"read": len(offers), "queued": queued}


def avito_source(db):
    return AVITO_FEEDS.get((get(db, "avito_worker_city"), get(db, "avito_worker_deal", "rent")), avito.URL)


def avito_cooldown(db):
    previous = db.execute("SELECT next_at FROM feeds WHERE url=? AND rate_streak>0",
                          (avito.URL,)).fetchone()
    return max(get(db, "avito_cooldown", 0), previous["next_at"] if previous else 0)


def browser_lease(db, now):
    lease = get(db, "avito_browser")
    return lease if lease and lease["expires"] > now and lease.get("source", avito.URL) in AVITO_SEARCHES else None


def browser_worker(db, payload):
    action, worker = payload["action"], payload["worker"]
    now = int(time.time())
    lease = browser_lease(db, now)
    if lease and lease["worker"] != worker:
        return {"error": "Другой локальный воркер уже проверяет Авито"}, 409
    if action == "stop":
        if lease:
            with db:
                put(db, "avito_browser", None)
            WAKE.set()
        return {"active": False}, 200
    settings = get(db, "settings", DEFAULTS)
    if avito.URL not in settings["sources"]:
        return {"error": "Авито отключён в настройках трекера"}, 409
    preview = None
    if action == "submit":
        if not lease or not lease["job"] or lease["job"] != payload.get("job"):
            return {"error": "Срок проверки истёк"}, 409
        source = lease.get("source", avito.URL)
        interval = lease.get("interval", BROWSER_CHECK_INTERVAL)
        filters = lease.get("filters")
        preview = poll(db, source, settings, browser=payload, browser_interval=interval, preview_filters=filters)
        with db:
            put(db, "avito_browser_next_at", now + interval)
        lease["job"] = None
    else:
        city = payload.get("city", avito.DEFAULT_CITY)
        deal = payload.get("deal", "rent")
        source = AVITO_FEEDS[city, deal]
        interval = payload.get("interval", BROWSER_CHECK_INTERVAL)
        try:
            filters = validate(dict(payload.get("filters", {}), city=city, deal=deal, sources=[]))
        except ValueError as error:
            return {"error": str(error)}, 400
        if lease and (lease.get("source", avito.URL) != source
                      or lease.get("interval", BROWSER_CHECK_INTERVAL) != interval):
            return {"error": "Сначала остановите текущую проверку"}, 409
        if not lease:
            with db:
                put(db, "avito_worker_city", city)
                put(db, "avito_worker_deal", deal)
        lease = dict(lease or {"worker": worker, "job": None}, source=source, filters=filters, interval=interval)
    next_at = 0
    if row := db.execute("SELECT checked,error,next_at FROM feeds WHERE url=?", (source,)).fetchone():
        next_at = row["checked"] + interval if row["checked"] and not row["error"] else row["next_at"]
    pause = avito_cooldown(db)
    due = max(now, next_at, pause, get(db, "avito_browser_next_at", 0))
    wait = due - now
    if action != "submit" and not wait and not lease["job"]:
        lease["job"] = secrets.token_urlsafe(24)
    lease["expires"] = now + BROWSER_LEASE_SECONDS
    with db:
        put(db, "avito_browser", lease)
    WAKE.set()
    return {"active": True, "wait": wait, "next_at": due, "paused": pause > now,
            "job": lease["job"], "preview": preview}, 200


def telegram(method, **params):
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{TOKEN}/{method}",
        data=json.dumps(params).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as response:
        payload = json.load(response)
    if not payload["ok"]:
        raise RuntimeError("Telegram API")
    return payload["result"]


def sync_chat(db):
    offset = get(db, "offset", 0)
    updates = telegram("getUpdates", offset=offset, allowed_updates=["message"])
    with db:
        db.execute("BEGIN IMMEDIATE")
        pending = get(db, "pair")
        for item in updates:
            message = item.get("message", {})
            chat = message.get("chat", {})
            if (pending and pending["expires"] > time.time() and chat.get("type") == "private"
                    and hmac.compare_digest(str(message.get("text", "")).encode(),
                                            ("/start " + pending["code"]).encode())):
                put(db, "chat", {"id": chat["id"], "name": chat.get("first_name", "")})
                put(db, "pair", None)
                pending = None
            elif chat.get("type") == "private" and isinstance(message.get("text"), str):
                public_bot.remember_user(db, chat)
                public_bot.handle(db, chat["id"], message["text"], DEFAULTS, validate,
                                  len(get(db, "settings", DEFAULTS)["sources"]), message_id=message.get("message_id"))
            offset = item["update_id"] + 1
        if updates:
            put(db, "offset", offset)
    if updates:
        WAKE.set()


def offer_message(o):
    price = f'{o["price"]:,.0f} ₽'.replace(",", " ") if o["price"] else "Цена не указана"
    address = ", ".join(filter(None, (o["city"], o["district"], o["address"])))
    details = " · ".join(filter(None, (f'{o["area"]:g} м²' if o["area"] else "",
                                       f'{o["floor"]:g} этаж' if o["floor"] else "",
                                       "Собственник по данным источника" if o["owner"] else "")))
    return "\n".join(filter(None, (o["title"], price, address, details,
                                    o.get("description"),
                                    "Нужно проверить данные объявления" if o["suspicious"] else "",
                                    o["url"])))


def send_matches(db):
    chat = get(db, "chat")
    if not chat:
        return
    rows = db.execute("SELECT * FROM matches WHERE delivered IS NULL ORDER BY id LIMIT 15").fetchall()
    for row in rows:
        offer = json.loads(row["offer"])
        public_bot.send_card(telegram, chat["id"], offer_message(offer), offer.get("photo"))
        with db:
            db.execute("UPDATE matches SET delivered=? WHERE id=?", (int(time.time()), row["id"]))
            telemetry.usage(db, "listing_delivered")


WAKE = threading.Event()


def poll_source(url, settings):
    try:
        with closing(connect()) as db:
            if url in AVITO_SEARCHES:
                with AVITO_WORKER_LOCK:
                    if (not browser_lease(db, time.time()) and time.time() >= get(db, "avito_local_until", 0)
                            and url == avito_source(db)
                            and time.time() >= avito_cooldown(db)):
                        poll(db, url, settings)
            else:
                poll(db, url, settings)
    finally:
        WAKE.set()


def monitor():
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="listing") as workers:
        schedule(workers)


def schedule(workers):
    last_prune = 0
    running = {}
    while True:
        WAKE.clear()
        delay = 30
        try:
            for source, future in list(running.items()):
                if future.done():
                    del running[source]
                    if (error := future.exception()) is not None:
                        print("Feed worker:", type(error).__name__, flush=True)
            with closing(connect()) as db:
                if time.time() - last_prune >= 86400:
                    with db:
                        telemetry.prune(db)
                    last_prune = time.time()
                settings = get(db, "settings", DEFAULTS)
                searches = db.execute("""
                    SELECT DISTINCT json_extract(settings, '$.city'), json_extract(settings, '$.deal')
                    FROM subscriptions WHERE json_extract(settings, '$.enabled')=1
                    AND (NOT ? OR chat IN (SELECT chat FROM tariff_access WHERE expires>?))
                """, (tariffs.ENABLED, int(time.time()))).fetchall()
                if settings["enabled"] or searches:
                    sources = dict.fromkeys(settings["sources"])
                    if settings["enabled"]:
                        searches.append((settings["city"], settings["deal"]))
                    for city, deal in searches:
                        if url := cian.CITY_FEEDS.get((city, deal)):
                            sources[url] = None
                    next_runs = dict(db.execute("SELECT url,next_at FROM feeds"))
                    if avito.URL in sources:
                        del sources[avito.URL]
                        local_until = get(db, "avito_local_until", 0)
                        if local_until > time.time():
                            delay = min(delay, max(0, local_until - time.time()))
                        elif lease := browser_lease(db, time.time()):
                            delay = min(delay, max(0, lease["expires"] - time.time()))
                        else:
                            source = avito_source(db)
                            sources[source] = None
                            next_runs[source] = max(next_runs.get(source, 0), avito_cooldown(db),
                                                    get(db, "avito_browser_next_at", 0))
                    for source in sorted(sources, key=lambda url: next_runs.get(url, 0)):
                        if source in running:
                            continue
                        wait = next_runs.get(source, 0) - time.time()
                        if wait > 0:
                            delay = min(delay, wait)
                        elif len(running) < 4:
                            running[source] = workers.submit(poll_source, source, settings)
        except Exception as exc:
            print("Feed worker:", type(exc).__name__, flush=True)
        WAKE.wait(max(0.2, delay))


def delivery():
    while True:
        if TOKEN:
            try:
                with closing(connect()) as db:
                    sync_chat(db)
                    public_bot.send(db, telegram, require_start=get(db, "telegram_require_start", False))
                    if get(db, "settings", DEFAULTS)["enabled"]:
                        send_matches(db)
                    with db:
                        if get(db, "telegram_error", False):
                            telemetry.event(db, "telegram_recovered")
                        put(db, "telegram_error", False)
            except Exception as exc:
                with closing(connect()) as db, db:
                    if not get(db, "telegram_error", False):
                        telemetry.event(db, "telegram_error", type(exc).__name__)
                    put(db, "telegram_error", True)
        time.sleep(5)


def validate(payload):
    s = DEFAULTS.copy()
    for key in ("city", "district"):
        s[key] = str(payload.get(key, "")).strip()[:120]
    for key in ("deal", "rooms"):
        s[key] = str(payload.get(key, DEFAULTS[key]))
    if s["deal"] not in ("sale", "rent") or s["rooms"] not in ("", "1", "2", "3", "4", "5"):
        raise ValueError("Проверьте тип сделки и число комнат")
    for key in ("price_min", "price_max", "area_min"):
        value = payload.get(key, 0)
        s[key] = number(value)
        if value and not s[key]:
            raise ValueError("Введите положительное число")
    if s["price_max"] and s["price_min"] > s["price_max"]:
        raise ValueError("Минимальная цена выше максимальной")
    for key in ("skip_first", "owner_only", "hide_suspicious", "enabled"):
        s[key] = payload.get(key, DEFAULTS[key]) is True
    sources = payload.get("sources", [])
    if not isinstance(sources, list) or len(sources) > 8 or any(
            not isinstance(url, str) or len(url) > 2000 or not http_url(url) for url in sources):
        raise ValueError("Укажите до восьми ссылок HTTP или HTTPS")
    s["sources"] = list(dict.fromkeys(sources))
    return s


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def respond(self, value, status=200, mime="application/json"):
        data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def valid_host(self):
        return self.headers.get("Host") in {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}

    def do_GET(self):
        if not self.valid_host():
            return self.respond({}, 403)
        if self.path in ("/", "/app.js", "/style.css"):
            files = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                     "/style.css": ("style.css", "text/css")}
            path, mime = files[self.path]
            return self.respond((ROOT / path).read_bytes(), mime=mime)
        path = urlsplit(self.path)
        if path.path == "/api/telemetry":
            days = {"days=1": 1, "days=30": 30, "days=90": 90}.get(path.query, 7)
            with closing(connect()) as db:
                return self.respond(telemetry.snapshot(db, days))
        if self.path != "/api/state":
            return self.respond({}, 404)
        with closing(connect()) as db:
            settings = get(db, "settings", DEFAULTS)
            feeds = {r["url"]: dict(r) for r in db.execute("SELECT * FROM feeds")}
            matches = [dict(json.loads(r["offer"]), found=r["found"], delivered=r["delivered"])
                       for r in db.execute("SELECT * FROM matches ORDER BY id DESC LIMIT 50")]
            chat = get(db, "chat")
            pair = get(db, "pair")
            self.respond(dict(settings=settings, feeds=[feeds.get(url, {}) for url in settings["sources"]],
                              matches=matches, csrf=CSRF, interval=INTERVAL,
                              telegram=dict(configured=bool(TOKEN), name=chat["name"] if chat else None,
                                            pair=pair if pair and pair["expires"] > time.time() else None,
                                            error=get(db, "telegram_error", False))))

    def do_POST(self):
        if not self.valid_host() or self.headers.get("X-Tracker-Token") != CSRF:
            return self.respond({}, 403)
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 <= size <= 24000:
                raise ValueError("Запрос слишком большой")
            payload = json.loads(self.rfile.read(size))
            with closing(connect()) as db, db:
                if self.path == "/api/settings":
                    put(db, "settings", validate(payload))
                    telemetry.event(db, "tracker_updated")
                elif self.path == "/api/pair" and TOKEN:
                    try:
                        username = telegram("getMe")["username"]
                    except Exception:
                        return self.respond({"error": "Telegram API недоступен"}, 502)
                    put(db, "pair", dict(code=secrets.token_urlsafe(16), username=username,
                                         expires=time.time() + 600))
                elif self.path == "/api/check":
                    telemetry.event(db, "manual_check")
                else:
                    return self.respond({}, 404)
            if self.path != "/api/pair":
                WAKE.set()
            self.respond({"ok": True})
        except (ValueError, AttributeError) as exc:
            self.respond({"error": str(exc)}, 400)


class PublicHandler(Handler):
    def redirect_checkout(self, plan, order_id, email="", *, expected_price=None):
        try:
            with closing(connect()) as db:
                url = tariffs.create_checkout(db, order_id, plan, email, expected_price=expected_price)
        except tariffs.PriceChanged:
            return self.respond(tariffs.page("Цена тарифа изменилась",
                                '<p><a href="/tariffs">Посмотреть действующие цены</a></p>'), 409, "text/html")
        except (OSError, ValueError, KeyError):
            return self.respond(tariffs.page("Оплата временно недоступна",
                                '<p>Вернитесь назад и повторите попытку.</p>'), 502, "text/html")
        self.send_response(303)
        self.send_header("Location", url)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        route = urlsplit(self.path)
        path = route.path
        if tariffs.ENABLED and path == "/tariffs":
            return self.respond(tariffs.catalog(), mime="text/html")
        if tariffs.checkout_ready() and path.startswith("/tariffs/buy/"):
            plan, _, order_id = path.removeprefix("/tariffs/buy/").partition("/")
            if plan not in tariffs.PLANS or not tariffs.ORDER_ID.fullmatch(order_id):
                return self.respond({}, 404)
            try:
                # Previously sent monthly buttons had no price parameter and advertised 239 ₽.
                default_price = 239 if plan == "30d" else tariffs.PLANS[plan][1]
                price = int(parse_qs(route.query, max_num_fields=4).get("price", [default_price])[0])
            except ValueError:
                return self.respond({}, 400)
            if tariffs.VAT_CODE:
                return self.respond(tariffs.checkout_form(plan, order_id, price), mime="text/html")
            return self.redirect_checkout(plan, order_id, expected_price=price)
        if tariffs.ENABLED and path.startswith("/tariffs/order/"):
            order_id = path.removeprefix("/tariffs/order/")
            if not tariffs.ORDER_ID.fullmatch(order_id):
                return self.respond({}, 404)
            with closing(connect()) as db:
                order = tariffs.get_order(db, order_id)
                if not order or not order["payment"]:
                    return self.respond({}, 404)
                try:
                    state, url = tariffs.refresh_order(db, order)
                except (OSError, ValueError, KeyError):
                    return self.respond(tariffs.page("Проверка временно недоступна",
                                        "<p>Обновите страницу через минуту.</p>"), 502, "text/html")
            return self.respond(tariffs.order_page(order_id, state, url, BOT_USERNAME), mime="text/html")
        if self.path == "/api/source":
            with closing(connect()) as db:
                source = db.execute("SELECT checked,error FROM feeds WHERE url=?", (cian.URL,)).fetchone()
            return self.respond(dict(source) if source else {"checked": None, "error": None})
        if self.path == "/api/sources":
            with closing(connect()) as db:
                sources = {}
                for key, (url, _, _) in PROVIDERS.items():
                    if key == "avito":
                        url = avito_source(db)
                    row = db.execute("SELECT checked,error FROM feeds WHERE url=?", (url,)).fetchone()
                    sources[key] = dict(row) if row else {"checked": None, "error": None}
            return self.respond(sources)
        if urlsplit(self.path).path != "/":
            return self.respond({}, 404)
        self.send_response(302)
        self.send_header("Location", f"https://t.me/{BOT_USERNAME}")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        if self.path == "/tariffs" and tariffs.checkout_ready():
            if self.headers.get("Origin") != tariffs.PUBLIC_ORIGIN:
                return self.respond({}, 403)
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= 4096:
                    raise ValueError("Некорректный запрос.")
                form = parse_qs(self.rfile.read(size).decode(), max_num_fields=4)
                order_id, plan = form["order"][0], form["plan"][0]
                email = form.get("email", [""])[0].strip() if tariffs.VAT_CODE else ""
                if not tariffs.ORDER_ID.fullmatch(order_id) or plan not in tariffs.PLANS:
                    raise ValueError("Выберите тариф заново.")
                default_price = 239 if plan == "30d" else tariffs.PLANS[plan][1]
                price = int(form.get("price", [default_price])[0])
                if tariffs.VAT_CODE and (len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email)):
                    raise ValueError("Укажите электронную почту для чека.")
            except (ValueError, KeyError):
                return self.respond(tariffs.page("Проверьте данные заказа", '<a href="/tariffs">К тарифам</a>'),
                                    400, "text/html")
            return self.redirect_checkout(plan, order_id, email, expected_price=price)
        if self.path == "/api/subscribe":
            return self.respond({"url": f"https://t.me/{BOT_USERNAME}"}, 410)
        self.respond({}, 404)


class MetricsHandler(Handler):
    def do_GET(self):
        path = urlsplit(self.path)
        if path.path == "/bot-admin":
            with closing(connect()) as db:
                return self.respond({"users": public_bot.users(db, require_start=get(db, "telegram_require_start", False)),
                                     "configured": bool(TOKEN),
                                     "tariffs_enabled": tariffs.ENABLED,
                                     "grant_periods": [{"id": key, "title": title}
                                                       for key, (title, _) in tariffs.GRANT_PERIODS.items()],
                                     "feedback": public_bot.feedback_inbox(db)})
        if path.path != "/metrics":
            return self.respond({}, 404)
        days = {"days=1": 1, "days=30": 30, "days=90": 90}.get(path.query, 7)
        with closing(connect()) as db:
            self.respond(telemetry.snapshot(db, days))

    def do_POST(self):
        if self.path != "/bot-admin":
            return self.respond({}, 405)
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 50000:
                raise ValueError
            payload = json.loads(self.rfile.read(size))
            if not isinstance(payload, dict):
                raise ValueError
            action = payload.get("action", "broadcast")
            chat = None
            feedback = None
            if action == "feedback_reply":
                feedback = payload.get("feedback")
                if type(feedback) is not int or not 1 <= feedback < 2**53:
                    raise ValueError
            if action in ("message", "search", "grant_access"):
                raw_chat = payload.get("chat")
                if not isinstance(raw_chat, str) or not raw_chat.isascii() or not raw_chat.isdecimal() or len(raw_chat) > 16:
                    raise ValueError
                chat = int(raw_chat)
            with closing(connect()) as db:
                if action == "grant_access":
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        expiry = tariffs.grant(db, chat, payload.get("period"), payload.get("id"))
                    WAKE.set()
                    return self.respond({"access_expires": expiry})
                if action == "search" and isinstance(payload.get("enabled"), bool):
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        public_bot.set_search(db, chat, payload["enabled"])
                    return self.respond({"active": payload["enabled"]})
                if action not in ("broadcast", "message", "feedback_reply"):
                    raise ValueError
                if not TOKEN:
                    return self.respond({"error": "Telegram-бот не настроен"}, 503)
                count = public_bot.broadcast(db, payload, chat, require_start=get(db, "telegram_require_start", False),
                                             feedback=feedback)
        except (ValueError, UnicodeError) as error:
            detail = str(error) if error.args and str(error).startswith(
                ("У ", "Укажите ", "Пользователь ", "Для ", "Доступен ", "Обращение ")
            ) else ""
            return self.respond({"error": detail or "Проверьте параметры запроса."}, 400)
        self.respond({"queued": count})


class BrowserWorkerHandler(Handler):
    def do_POST(self):
        if self.path != "/avito":
            return self.respond({}, 404)
        auth = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(auth, ("Bearer " + BROWSER_WORKER_TOKEN).encode()):
            return self.respond({"error": "Неверный ключ воркера"}, 403)
        self.connection.settimeout(10)
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 2_000_000:
                raise ValueError
            payload = json.loads(self.rfile.read(size))
            if not isinstance(payload, dict) or payload.get("action") not in ("claim", "submit", "stop", "options", "publish"):
                raise ValueError
            if payload["action"] == "options":
                return self.respond({"cities": avito.CITY_FEEDS, "sales": avito.SALE_FEEDS,
                                     "intervals": [BROWSER_CHECK_INTERVAL],
                                     "open_tab_interval": OPEN_TAB_INTERVAL,
                                     "default_city": avito.DEFAULT_CITY, "parsed_offers": True,
                                     "local_publish": True})
            action = payload["action"]
            if action != "publish" and (not isinstance(payload.get("worker"), str) or not 1 <= len(payload["worker"]) <= 64):
                raise ValueError
            if action in ("claim", "publish"):
                city = payload.get("city", avito.DEFAULT_CITY)
                interval = payload.get("interval", BROWSER_CHECK_INTERVAL)
                if not isinstance(city, str) or city not in avito.CITY_FEEDS:
                    raise ValueError
                if type(interval) is not int or interval not in (OPEN_TAB_INTERVAL, BROWSER_CHECK_INTERVAL):
                    raise ValueError
                if payload.get("deal", "rent") not in ("rent", "sale") or not isinstance(payload.get("filters", {}), dict):
                    raise ValueError
            if action == "publish" and (payload.get("status") not in ("ok", "empty")
                                        or (payload.get("status") == "ok" and "offers" not in payload)):
                raise ValueError
            if action in ("submit", "publish"):
                state = payload.get("status")
                if state not in ("ok", "empty", "rate_limited", "restricted", "network_error", "layout"):
                    raise ValueError
                if state == "ok":
                    if "offers" in payload:
                        offers = payload["offers"]
                        if not isinstance(offers, list) or not 1 <= len(offers) <= 250:
                            raise ValueError
                        if any(not isinstance(row, dict) or not isinstance(row.get("url"), str)
                               or len(row["url"]) > 2000 for row in offers):
                            raise ValueError
                    elif not isinstance(payload.get("cards"), str) or not payload["cards"]:
                        raise ValueError
        except (ValueError, TimeoutError):
            return self.respond({"error": "Некорректный снимок"}, 400)
        if action == "publish":
            try:
                with closing(connect()) as db:
                    return self.respond(publish_local_avito(db, payload))
            except ValueError as error:
                return self.respond({"error": str(error)}, 400)
        if not AVITO_WORKER_LOCK.acquire(blocking=False):
            return self.respond({"active": False, "wait": 15}, 200)
        try:
            with closing(connect()) as db:
                result, status = browser_worker(db, payload)
        finally:
            AVITO_WORKER_LOCK.release()
        self.respond(result, status)


if __name__ == "__main__":
    setup()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    if METRICS_SOCKET:
        Path(METRICS_SOCKET).unlink(missing_ok=True)
        metrics_server = socketserver.UnixStreamServer(METRICS_SOCKET, MetricsHandler)
        os.chmod(METRICS_SOCKET, 0o660)
        threading.Thread(target=metrics_server.serve_forever, daemon=True).start()
    if PUBLIC_PORT and BOT_USERNAME:
        public_server = ThreadingHTTPServer(("0.0.0.0", PUBLIC_PORT), PublicHandler)
        threading.Thread(target=public_server.serve_forever, daemon=True).start()
    if BROWSER_WORKER_TOKEN:
        browser_server = ThreadingHTTPServer(("127.0.0.1", 8766), BrowserWorkerHandler)
        threading.Thread(target=browser_server.serve_forever, daemon=True).start()
    for worker in (monitor, delivery):
        threading.Thread(target=worker, daemon=True).start()
    print(f"http://127.0.0.1:{PORT}", flush=True)
    server.serve_forever()
