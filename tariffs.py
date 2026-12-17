"""Time-limited Telegram access and standalone YooKassa checkout."""

import base64
import html
import json
import os
import re
import time
import urllib.request
import uuid
from urllib.parse import urlsplit


DAY = 86400
TRIAL = 3 * 3600
PLANS = {
    "3d": ("3 дня", 99, 3 * DAY),
    "7d": ("Неделя", 149, 7 * DAY),
    "30d": ("Месяц (30 дней)", 399, 30 * DAY),
}
GRANT_PERIODS = {"trial": ("3 часа", TRIAL),
                 **{key: (title, duration) for key, (title, _, duration) in PLANS.items()}}
ENABLED = os.getenv("KV_TARIFFS") == "1"
PUBLIC_ORIGIN = os.getenv("KV_CHECKOUT_ORIGIN", "").rstrip("/")
SHOP_ID = os.getenv("KV_YOOKASSA_SHOP_ID", "")
SECRET = os.getenv("KV_YOOKASSA_SECRET_KEY", "")
VAT_CODE = os.getenv("KV_YOOKASSA_VAT_CODE", "")
ORDER_ID = re.compile(r"[0-9a-f]{32}")


def checkout_ready():
    origin = urlsplit(PUBLIC_ORIGIN)
    return bool(ENABLED and SHOP_ID.isdecimal() and SECRET and origin.scheme == "https"
                and origin.hostname and not (origin.username or origin.path or origin.query or origin.fragment))


def setup(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS tariff_access (
            chat INTEGER PRIMARY KEY, expires INTEGER NOT NULL, trial_used INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tariff_orders (
            id TEXT PRIMARY KEY, plan TEXT NOT NULL, amount INTEGER NOT NULL, duration INTEGER NOT NULL,
            created INTEGER NOT NULL, email TEXT NOT NULL, payment TEXT UNIQUE,
            paid INTEGER NOT NULL DEFAULT 0, claimed_by INTEGER
        );
        CREATE TABLE IF NOT EXISTS tariff_migrations (name TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS tariff_grants (
            id TEXT PRIMARY KEY, chat INTEGER NOT NULL, period TEXT NOT NULL, created INTEGER NOT NULL
        );
    """)
    columns = {row[1] for row in db.execute("PRAGMA table_info(tariff_orders)")}
    if "confirmation_url" not in columns:
        db.execute("ALTER TABLE tariff_orders ADD COLUMN confirmation_url TEXT")
    if ENABLED and db.execute("INSERT OR IGNORE INTO tariff_migrations VALUES ('existing_trial')").rowcount:
        db.execute("""INSERT OR IGNORE INTO tariff_access
                      SELECT chat, ?, 1 FROM subscriptions WHERE json_extract(settings,'$.enabled')=1""",
                   (int(time.time()) + TRIAL,))


def remaining(db, chat):
    return max(0, (access_expiry(db, chat) or 0) - int(time.time()))


def access_expiry(db, chat):
    row = db.execute("SELECT expires FROM tariff_access WHERE chat=?", (chat,)).fetchone()
    return row[0] if row else None


def extend_access(db, chat, duration, now):
    db.execute("""INSERT INTO tariff_access VALUES (?,?,0)
                  ON CONFLICT(chat) DO UPDATE SET expires=max(?,tariff_access.expires)+?""",
               (chat, now + duration, now, duration))


def grant(db, chat, period, request_id):
    """Grant access within the caller's write transaction."""
    if not isinstance(period, str) or period not in GRANT_PERIODS:
        raise ValueError("Укажите один из доступных сроков подписки.")
    if not isinstance(request_id, str) or not ORDER_ID.fullmatch(request_id):
        raise ValueError("Укажите идентификатор выдачи подписки.")
    if not db.execute("SELECT 1 FROM bot_users WHERE chat=?", (chat,)).fetchone():
        raise ValueError("Пользователь не найден.")
    now = int(time.time())
    if db.execute("INSERT OR IGNORE INTO tariff_grants VALUES (?,?,?,?)",
                  (request_id, chat, period, now)).rowcount:
        extend_access(db, chat, GRANT_PERIODS[period][1], now)
    elif not db.execute("SELECT 1 FROM tariff_grants WHERE id=? AND chat=? AND period=?",
                        (request_id, chat, period)).fetchone():
        raise ValueError("Для этого запроса уже оформлена другая выдача.")
    return access_expiry(db, chat)


def start_trial(db, chat):
    now = int(time.time())
    db.execute("""INSERT INTO tariff_access VALUES (?,?,1)
                  ON CONFLICT(chat) DO UPDATE SET expires=excluded.expires, trial_used=1
                  WHERE tariff_access.trial_used=0 AND tariff_access.expires<=?""",
               (chat, now + TRIAL, now))


def claim(db, order_id, chat):
    row = db.execute("SELECT duration, claimed_by FROM tariff_orders WHERE id=? AND paid=1",
                     (order_id,)).fetchone()
    if not row:
        return "Платёж ещё не подтверждён. Проверьте статус на странице заказа."
    if row["claimed_by"] is not None:
        return ("Этот тариф уже активирован в вашем чате." if row["claimed_by"] == chat
                else "Этот тариф уже активирован.")
    if db.execute("""UPDATE tariff_orders SET claimed_by=?
                     WHERE id=? AND paid=1 AND claimed_by IS NULL""", (chat, order_id)).rowcount:
        extend_access(db, chat, row["duration"], int(time.time()))
    return "Тариф активирован. Управлять уведомлениями можно через «Мой поиск»."


def provider(path, payload=None, key=None):
    auth = base64.b64encode(f"{SHOP_ID}:{SECRET}".encode()).decode()
    headers = {"Authorization": f"Basic {auth}"}
    if key:
        headers.update({"Idempotence-Key": key, "Content-Type": "application/json"})
    data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
    with urllib.request.urlopen(urllib.request.Request(
            "https://api.yookassa.ru/v3/payments" + path, data=data, headers=headers), timeout=12) as result:
        return json.load(result)


def amount(rubles):
    return {"value": f"{rubles}.00", "currency": "RUB"}


class PriceChanged(ValueError):
    pass


def create_checkout(db, order_id, plan, email, *, expected_price=None):
    title, price, duration = PLANS[plan]
    with db:
        if expected_price is not None and expected_price != price:
            order = get_order(db, order_id)
            if not order or order["amount"] != expected_price:
                raise PriceChanged
        db.execute("""INSERT OR IGNORE INTO tariff_orders(id,plan,amount,duration,created,email)
                      VALUES (?,?,?,?,?,?)""", (order_id, plan, price, duration, int(time.time()), email))
    order = get_order(db, order_id)
    if (order["plan"] != plan or order["email"] != email
            or (not order["payment"] and time.time() - order["created"] >= 23 * 3600)):
        raise ValueError("Откройте страницу тарифов и создайте новый заказ.")
    if order["payment"]:
        state, url = refresh_order(db, order)
        return url if state == "pending" and url else f"/tariffs/order/{order_id}"
    description = f"Квартирка — доступ на тариф «{title}»"
    payload = {
        "amount": amount(order["amount"]), "capture": True,
        "confirmation": {"type": "redirect", "return_url": f"{PUBLIC_ORIGIN}/tariffs/order/{order_id}"},
        "description": description, "metadata": {"order": order_id},
    }
    if VAT_CODE:
        payload["receipt"] = {"customer": {"email": email}, "items": [{
            "description": description, "quantity": "1.00", "amount": payload["amount"],
            "vat_code": int(VAT_CODE), "payment_mode": "full_payment", "payment_subject": "service",
        }]}
    payment = provider("", payload, order_id)
    if not re.fullmatch(r"[a-z0-9-]{1,64}", payment["id"]):
        raise ValueError("ЮKassa вернула некорректный идентификатор.")
    url = confirmation_url(payment)
    with db:
        db.execute("UPDATE tariff_orders SET payment=?, confirmation_url=? WHERE id=? AND payment IS NULL",
                   (payment["id"], url, order_id))
    return url or f"/tariffs/order/{order_id}"


def confirmation_url(payment):
    url = payment.get("confirmation", {}).get("confirmation_url", "")
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.hostname and not parts.username:
        return url
    return None


def get_order(db, order_id):
    return db.execute("SELECT * FROM tariff_orders WHERE id=?", (order_id,)).fetchone()


def refresh_order(db, order):
    if order["paid"]:
        return "succeeded", None
    payment = provider("/" + order["payment"])
    if (payment.get("id") != order["payment"] or payment.get("amount") != amount(order["amount"])
            or payment.get("metadata", {}).get("order") != order["id"]):
        raise ValueError("Платёж не соответствует заказу.")
    if payment.get("status") == "succeeded" and payment.get("paid") is True:
        with db:
            db.execute("UPDATE tariff_orders SET paid=1 WHERE id=?", (order["id"],))
        return "succeeded", None
    if payment.get("status") == "canceled":
        return "canceled", None
    return "pending", confirmation_url(payment) or order["confirmation_url"]


def page(title, body, *, form=False):
    return (f'<!doctype html><html lang="ru"><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<meta name="referrer" content="{"same-origin" if form else "no-referrer"}">'
            f'<title>{title} — Квартирка</title>'
            '<style>body{font:1.05rem system-ui;max-width:38rem;margin:3rem auto;padding:0 1.3rem;background:#f7f8fc;color:#182641}'
            'li{margin:1rem 0}form,label{display:grid;gap:.65rem;margin:1rem 0}'
            'button,input{font:inherit;padding:.65rem}button{background:#284ce6;color:white;border:0;border-radius:.5rem}'
            'a{color:#2548cb}</style>'
            f'<main><h1>{title}</h1>{body}</main></html>').encode()


def checkout_form(plan, order_id, price=None):
    title, current_price, _ = PLANS[plan]
    price = current_price if price is None else price
    return page(f"{title} · {price} ₽", '<form method="post" action="/tariffs">'
                f'<input type="hidden" name="order" value="{order_id}">'
                f'<input type="hidden" name="plan" value="{plan}">'
                f'<input type="hidden" name="price" value="{price}">'
                '<label>Электронная почта для чека<input type="email" name="email" maxlength="254" required></label>'
                '<button>Перейти к оплате в ЮKassa</button></form>', form=True)


def catalog():
    forms = ['<li><strong>3 часа · бесплатно</strong><br>Первый запуск поиска доступен на три часа.</li>']
    if checkout_ready():
        email = ('<label>Электронная почта для чека<input type="email" name="email" maxlength="254" required></label>'
                 if VAT_CODE else "")
        for key, (title, price, _) in PLANS.items():
            forms.append(f'<li><form method="post" action="/tariffs">'
                         f'<input type="hidden" name="order" value="{uuid.uuid4().hex}">'
                         f'<input type="hidden" name="plan" value="{key}">'
                         f'<input type="hidden" name="price" value="{price}">'
                         f'<strong>{title} · {price} ₽</strong>{email}'
                         '<button>Оплатить через ЮKassa</button></form></li>')
    else:
        forms.extend(f"<li>{title} · {price} ₽</li>" for title, price, _ in PLANS.values())
        forms.append("<li>Онлайн-оплата временно недоступна.</li>")
    return page("Тарифы Квартирки", "<p>Доступ к уведомлениям о новых объявлениях. Разовая оплата.</p>"
                "<ul>" + "".join(forms) + "</ul>", form=True)


def order_page(order_id, status, url, bot_username):
    if status == "succeeded":
        link = html.escape(f"https://t.me/{bot_username}?start=paid_{order_id}", quote=True)
        return page("Платёж подтверждён", f'<p><a href="{link}">Активировать тариф в Telegram</a></p>'
                    "<p>Откройте ссылку и нажмите «Запустить». Срок начнётся после активации.</p>")
    if status == "canceled":
        return page("Платёж отменён", '<p><a href="/tariffs">Вернуться к тарифам</a></p>')
    resume = f'<p><a href="{html.escape(url, quote=True)}">Продолжить оплату</a></p>' if url else ""
    return page("Ожидаем подтверждение оплаты", resume +
                f'<p><a href="/tariffs/order/{order_id}">Обновить статус</a></p>')
