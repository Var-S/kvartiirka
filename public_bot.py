"""Per-chat subscriptions for the public Telegram bot."""
import json
import time
import urllib.error
import uuid
from datetime import datetime, timedelta, timezone

import telemetry
import tariffs
from avito import DEFAULT_CITY

WELCOME = ("🏠 Привет! Я Квартирка. Ищете квартиру для аренды или покупки? "
           "Я буду присылать сюда новые объявления, которые подходят под ваши условия.\n\n"
           "Поиск работает по Ростову-на-Дону.\n\n"
           "1. Нажмите «Настроить поиск» и выберите тип сделки и бюджет.\n"
           "2. Добавьте район, число комнат и другие фильтры, если нужно.\n"
           "3. Нажмите «Включить поиск».\n\n"
           "Проверить настройки можно в «Мой поиск», а остановить уведомления — кнопкой «Приостановить поиск».")
BACK = "⬅️ Главное меню"
CANCEL = "↩️ К настройкам"
RESET = "Сбросить фильтр"
FIELDS = {
    "📍 Город": ("/city", "Доступный город — Ростов-на-Дону.", (DEFAULT_CITY,)),
    "🗺 Район": ("/district", "Напишите название района, например «Кировский».", ()),
    "🏷 Сделка": ("/deal", "Выберите аренду или покупку.", ("Аренда", "Покупка")),
    "🚪 Комнаты": ("/rooms", "Сколько комнат должно быть в квартире?", ("1", "2", "3", "4", "5")),
    "💰 Бюджет": ("/budget", "Введите минимальную и максимальную цену через пробел, например 25000 45000. "
                "Ноль снимает соответствующую границу.", ()),
    "📐 Площадь": ("/area", "Введите минимальную площадь в м², например 35,5.", ()),
    "🏢 Этаж": ("/floor", "Исключить первый этаж и квартиры с неизвестным этажом?", ("Да", "Нет")),
    "👤 Собственники": ("/owner", "Показывать только объявления от собственников?", ("Да", "Нет")),
    "🛡 Качество": ("/quality", "Скрывать объявления с неполными или подозрительными данными?", ("Да", "Нет")),
}
FEEDBACK_BUTTON = "✉️ Обратная связь"
TARIFF_BUTTON = "⭐ Тарифы и оплата"
MAIN_MENU = [["⚙️ Настроить поиск", "ℹ️ Мой поиск"], ["▶️ Включить поиск", "⏸ Приостановить поиск"],
             [TARIFF_BUTTON, FEEDBACK_BUTTON] if tariffs.ENABLED else [FEEDBACK_BUTTON]]
SETTINGS_MENU = [list(FIELDS)[i:i + 2] for i in range(0, len(FIELDS), 2)] + MAIN_MENU[1:] + [[BACK]]
BUTTON_COMMANDS = {"ℹ️ Инфо": "/status", "ℹ️ Мой поиск": "/status",
                   "⚙️ Настройка": "/settings", "⚙️ Настроить поиск": "/settings",
                   "▶️ Включить поиск": "/watch", "⏸ Приостановить поиск": "/pause",
                   FEEDBACK_BUTTON: "/feedback", TARIFF_BUTTON: "/tariffs"}


def keyboard(rows):
    return {"keyboard": [[{"text": label} for label in row] for row in rows],
            "resize_keyboard": True, "is_persistent": True}


def setup(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS subscriptions (
        chat INTEGER PRIMARY KEY, settings TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS bot_queue (
        id INTEGER PRIMARY KEY, chat INTEGER NOT NULL, text TEXT NOT NULL,
        fingerprint TEXT, retry INTEGER NOT NULL DEFAULT 0, delivered INTEGER,
        UNIQUE(chat, fingerprint)
    );
    CREATE INDEX IF NOT EXISTS bot_pending ON bot_queue(retry, id) WHERE delivered IS NULL;
    CREATE TABLE IF NOT EXISTS public_links (
        code TEXT PRIMARY KEY, settings TEXT NOT NULL, expires INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS bot_users (
        chat INTEGER PRIMARY KEY, name TEXT, username TEXT, last_seen INTEGER
    );
    CREATE TABLE IF NOT EXISTS bot_broadcasts (
        id TEXT PRIMARY KEY, text TEXT NOT NULL, recipients INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS bot_input (
        chat INTEGER PRIMARY KEY, field TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS bot_access (chat INTEGER PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS bot_avito_seeds (
        chat INTEGER NOT NULL, source TEXT NOT NULL, PRIMARY KEY(chat, source)
    );
    CREATE TABLE IF NOT EXISTS bot_feedback (
        id INTEGER PRIMARY KEY, chat INTEGER NOT NULL, message_id INTEGER, text TEXT NOT NULL, created INTEGER NOT NULL,
        UNIQUE(chat, message_id)
    );
    CREATE TABLE IF NOT EXISTS bot_feedback_replies (
        id TEXT PRIMARY KEY, feedback INTEGER NOT NULL, text TEXT NOT NULL, created INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'queued'
    );
    CREATE INDEX IF NOT EXISTS bot_feedback_reply_thread ON bot_feedback_replies(feedback, created);
    INSERT OR IGNORE INTO bot_users(chat) SELECT chat FROM subscriptions;
    """)
    tariffs.setup(db)
    queue_columns = {row[1] for row in db.execute("PRAGMA table_info(bot_queue)")}
    for column in ("markup", "photo"):
        if column not in queue_columns:
            db.execute(f"ALTER TABLE bot_queue ADD COLUMN {column} TEXT")
    unsupported = db.execute("""SELECT chat FROM subscriptions WHERE json_extract(settings, '$.enabled')=1
                                AND json_extract(settings, '$.city') IS NOT ?""", (DEFAULT_CITY,)).fetchall()
    for (chat,) in unsupported:
        db.execute("""UPDATE subscriptions SET settings=json_set(settings, '$.enabled', json('false'))
                      WHERE chat=?""", (chat,))
        clear_pending_search(db, chat)


def remember_user(db, chat):
    name = " ".join(filter(None, (chat.get("first_name"), chat.get("last_name"))))
    db.execute("""INSERT INTO bot_users VALUES (?, ?, ?, ?)
                  ON CONFLICT(chat) DO UPDATE SET name=excluded.name,
                  username=excluded.username, last_seen=excluded.last_seen""",
               (chat["id"], name, chat.get("username"), int(time.time())))
    db.execute("INSERT OR IGNORE INTO bot_access VALUES (?)", (chat["id"],))


def users(db, *, require_start=False):
    return [dict(row, search=json.loads(row["search"]) if row["search"] else None)
            for row in db.execute("""
        SELECT CAST(u.chat AS TEXT) AS chat, u.name, u.username, u.last_seen,
               COALESCE(json_extract(s.settings, '$.enabled')=1, 0) AS active,
               (NOT ? OR u.chat IN (SELECT chat FROM bot_access)) AS reachable,
               s.settings AS search, a.expires AS access_expires
        FROM bot_users u LEFT JOIN subscriptions s ON s.chat=u.chat
        LEFT JOIN tariff_access a ON a.chat=u.chat
        ORDER BY active DESC, u.last_seen DESC, u.chat
    """, (require_start,))]


def feedback_inbox(db):
    messages = db.execute("""
        SELECT f.id, CAST(f.chat AS TEXT) AS chat, f.text, f.created, u.name, u.username
        FROM bot_feedback f LEFT JOIN bot_users u ON u.chat=f.chat
        ORDER BY NOT EXISTS(SELECT 1 FROM bot_feedback_replies r WHERE r.feedback=f.id
                            AND r.state IN ('queued','sent')) DESC, f.id DESC LIMIT 100
    """).fetchall()
    inbox = {row["id"]: dict(row, replies=[]) for row in messages}
    if inbox:
        placeholders = ",".join("?" for _ in inbox)
        for row in db.execute(f"""SELECT feedback,text,state,created FROM bot_feedback_replies
                                 WHERE feedback IN ({placeholders}) ORDER BY created,rowid""", tuple(inbox)):
            inbox[row["feedback"]]["replies"].append(dict(row))
    return list(inbox.values())


def set_search(db, chat, enabled):
    row = db.execute("SELECT settings FROM subscriptions WHERE chat=?", (chat,)).fetchone()
    if not row:
        raise ValueError("Пользователь ещё не настроил поиск.")
    settings = json.loads(row["settings"])
    if enabled and settings["city"] != DEFAULT_CITY:
        raise ValueError("Доступен только Ростов-на-Дону. Сначала выберите его в настройках бота.")
    settings["enabled"] = enabled
    db.execute("UPDATE subscriptions SET settings=? WHERE chat=?",
               (json.dumps(settings, ensure_ascii=False), chat))
    if not enabled:
        clear_pending_search(db, chat)


def clear_pending_search(db, chat):
    db.execute("""DELETE FROM bot_queue WHERE chat=? AND delivered IS NULL
                  AND fingerprint NOT LIKE 'direct:%' AND fingerprint NOT LIKE 'broadcast-all:%'""", (chat,))


def broadcast(db, payload, chat=None, *, require_start=False, feedback=None):
    message, request_id = payload.get("text"), payload.get("id")
    if (not isinstance(message, str) or not 1 <= len(message.strip()) <= 4096
            or not isinstance(request_id, str) or str(uuid.UUID(request_id)) != request_id):
        raise ValueError("Укажите сообщение длиной до 4096 символов.")
    message = message.strip()
    audience = payload.get("audience", "active")
    if audience not in ("active", "all") or (audience == "all" and (chat is not None or feedback is not None)):
        raise ValueError("Укажите группу получателей.")
    with db:
        db.execute("BEGIN IMMEDIATE")
        if feedback is not None:
            row = db.execute("SELECT chat FROM bot_feedback WHERE id=?", (feedback,)).fetchone()
            if not row:
                raise ValueError("Обращение не найдено.")
            chat = row["chat"]
        signature = (json.dumps(["feedback", feedback, message], ensure_ascii=False) if feedback is not None
                     else json.dumps(["all", message], ensure_ascii=False) if audience == "all"
                     else message if chat is None else json.dumps([chat, message], ensure_ascii=False))
        existing = db.execute("SELECT text, recipients FROM bot_broadcasts WHERE id=?",
                              (request_id,)).fetchone()
        if existing:
            if existing["text"] != signature:
                raise ValueError("Для нового сообщения обновите форму.")
            return existing["recipients"]
        if chat is None:
            fingerprint = ("broadcast-all:" if audience == "all" else "broadcast:") + request_id
            count = db.execute("""
                INSERT INTO bot_queue(chat, text, fingerprint)
                SELECT u.chat, ?, ? FROM bot_users u LEFT JOIN subscriptions s ON s.chat=u.chat
                WHERE (? OR json_extract(s.settings, '$.enabled')=1)
                AND (NOT ? OR u.chat IN (SELECT chat FROM bot_access))
            """, (message, fingerprint, audience == "all", require_start)).rowcount
        else:
            if not db.execute("SELECT 1 FROM bot_users WHERE chat=?", (chat,)).fetchone():
                raise ValueError("Пользователь не найден.")
            if require_start and not db.execute("SELECT 1 FROM bot_access WHERE chat=?", (chat,)).fetchone():
                raise ValueError("Пользователь пока недоступен в Telegram.")
            count = enqueue(db, chat, message, "direct:" + request_id)
            if feedback is not None:
                db.execute("INSERT INTO bot_feedback_replies (id,feedback,text,created) VALUES (?,?,?,?)",
                           (request_id, feedback, message, int(time.time())))
        db.execute("INSERT INTO bot_broadcasts VALUES (?, ?, ?)", (request_id, signature, count))
        telemetry.event(db, "broadcast_queued" if chat is None else "direct_message_queued", str(count))
    return count


def enqueue(db, chat, message, fingerprint=None, *, menu=None, photo=None, inline=None):
    markup = {"inline_keyboard": inline} if inline else keyboard(menu) if menu else None
    markup = json.dumps(markup, ensure_ascii=False) if markup else None
    return db.execute("INSERT OR IGNORE INTO bot_queue(chat,text,fingerprint,markup,photo) VALUES (?,?,?,?,?)",
                      (chat, message, fingerprint, markup, photo)).rowcount


def status(s, source_count, db=None, chat=None):
    remaining = tariffs.remaining(db, chat) if db is not None and tariffs.ENABLED else None
    tracking = ("Срок доступа истёк" if remaining == 0 else "Отслеживание включено") if s["enabled"] else (
        "Отслеживание приостановлено")
    if remaining:
        expiry = datetime.fromtimestamp(time.time() + remaining, timezone(timedelta(hours=3)))
        tracking += f"\nДоступ до {expiry:%d.%m.%Y %H:%M} МСК"
    return "\n".join((
        tracking,
        f'Город: {s["city"] or "не выбран"} · Район: {s["district"] or "любой"}',
        f'{"Аренда" if s["deal"] == "rent" else "Покупка"} · Комнат: {s["rooms"] or "любое число"}',
        f'Цена: от {s["price_min"]:g} до {format(s["price_max"], "g") if s["price_max"] else "без ограничения"} ₽',
        f'Площадь от {s["area_min"]:g} м²',
        "Этаж выше первого" if s["skip_first"] else "Любой этаж",
        "Только собственники" if s["owner_only"] else "Все продавцы и арендодатели",
        "Скрываем подозрительные по данным ленты" if s["hide_suspicious"] else "Показываем также объявления, требующие проверки",
        f"Подключено лент: {source_count}" if source_count else "Источники пока не подключены администратором.",
    ))


def handle(db, chat, message, defaults, validate, source_count, *, message_id=None):
    message = message.strip()
    row = db.execute("SELECT field FROM bot_input WHERE chat=?", (chat,)).fetchone()
    pending = row[0] if row else None
    if message in FIELDS:
        field, prompt, choices = FIELDS[message]
        rows = [list(choices[i:i + 2]) for i in range(0, len(choices), 2)]
        if field in ("/district", "/rooms", "/budget", "/area"):
            rows.append([RESET])
        db.execute("INSERT OR REPLACE INTO bot_input VALUES (?,?)", (chat, field))
        enqueue(db, chat, prompt, menu=rows + [[CANCEL, BACK]])
        return
    command, _, arg = BUTTON_COMMANDS.get(message, message).partition(" ")
    command = command.split("@", 1)[0].lower()
    if message == CANCEL:
        command = "/settings"
    elif message == BACK:
        command = "/help"
    elif pending and message and message not in BUTTON_COMMANDS and not message.startswith("/"):
        command, arg = pending, "-" if message == RESET else message
    if command.startswith("/"):
        telemetry.usage(db, "telegram_command")
    arg = arg.strip()
    if command == "/tariffs":
        db.execute("DELETE FROM bot_input WHERE chat=?", (chat,))
        if tariffs.checkout_ready():
            buttons = [[{"text": f"{title} · {price} ₽",
                         "url": f"{tariffs.PUBLIC_ORIGIN}/tariffs/buy/{key}/{uuid.uuid4().hex}?price={price}"}]
                       for key, (title, price, _) in tariffs.PLANS.items()]
            enqueue(db, chat, "Первый запуск поиска — 3 часа бесплатно. "
                    "Выберите срок, чтобы перейти к оплате через ЮKassa.", inline=buttons)
        else:
            enqueue(db, chat, "Первый запуск поиска — 3 часа бесплатно. Онлайн-оплата пока недоступна.",
                    menu=MAIN_MENU)
        return
    if tariffs.ENABLED and command == "/start" and arg.startswith("paid_"):
        order_id = arg[5:]
        if tariffs.ORDER_ID.fullmatch(order_id):
            enqueue(db, chat, tariffs.claim(db, order_id, chat), menu=MAIN_MENU)
        else:
            enqueue(db, chat, "Проверьте ссылку активации в заказе.", menu=MAIN_MENU)
        return
    if command in ("/feedback", "/paysupport"):
        db.execute("INSERT OR REPLACE INTO bot_input VALUES (?,?)", (chat, "/feedback-text"))
        prompt = ("Опишите вопрос по оплате. Ответ придёт в этот чат." if command == "/paysupport"
                  else "Напишите ваше сообщение. Ответ придёт в этот чат.")
        enqueue(db, chat, prompt, menu=[[BACK]])
        return
    if command == "/feedback-text" and pending == "/feedback-text" and not message.startswith("/"):
        db.execute("INSERT OR IGNORE INTO bot_feedback(chat,message_id,text,created) VALUES (?,?,?,?)",
                   (chat, message_id, message, int(time.time())))
        db.execute("DELETE FROM bot_input WHERE chat=?", (chat,))
        enqueue(db, chat, "Сообщение отправлено. Если будет ответ, он появится здесь.", menu=MAIN_MENU)
        return
    row = db.execute("SELECT settings FROM subscriptions WHERE chat=?", (chat,)).fetchone()
    s = json.loads(row[0]) if row else dict(defaults, city=DEFAULT_CITY, deal="rent", enabled=False)
    if command == "/start" and arg.startswith("web_"):
        link = db.execute("SELECT settings FROM public_links WHERE code=? AND expires>?",
                          (arg, int(time.time()))).fetchone()
        if not link:
            db.execute("DELETE FROM bot_input WHERE chat=?", (chat,))
            enqueue(db, chat, "Ссылка устарела.\n\n" + WELCOME, menu=MAIN_MENU)
            return
        s = json.loads(link[0])
        if s["city"] != DEFAULT_CITY:
            db.execute("DELETE FROM bot_input WHERE chat=?", (chat,))
            enqueue(db, chat, "Эта ссылка для другого города. Откройте настройки для Ростова-на-Дону.", menu=MAIN_MENU)
            return
        db.execute("DELETE FROM public_links WHERE code=?", (arg,))
        db.execute("INSERT OR REPLACE INTO subscriptions VALUES (?,?)", (chat, link[0]))
        if tariffs.ENABLED and s["enabled"]:
            tariffs.start_trial(db, chat)
        telemetry.usage(db, "search_activated")
        db.execute("""DELETE FROM bot_queue WHERE chat=? AND fingerprint NOT LIKE 'broadcast:%'
                      AND fingerprint NOT LIKE 'broadcast-all:%'
                      AND fingerprint NOT LIKE 'direct:%' AND delivered IS NULL""", (chat,))
        db.execute("DELETE FROM bot_input WHERE chat=?", (chat,))
        enqueue(db, chat, status(s, source_count, db, chat), menu=MAIN_MENU)
        return
    if command in ("/start", "/help", "/settings", "/status"):
        db.execute("DELETE FROM bot_input WHERE chat=?", (chat,))
        if command == "/start":
            telemetry.usage(db, "telegram_start")
        if command == "/settings":
            enqueue(db, chat, "Выберите, что хотите изменить.\n\n" + status(s, source_count, db, chat), menu=SETTINGS_MENU)
        else:
            welcome = WELCOME + ("\n\nПервый запуск поиска даёт 3 часа бесплатного доступа. "
                                 "Подписку можно оформить через «Тарифы и оплата»." if tariffs.ENABLED else "")
            enqueue(db, chat, status(s, source_count, db, chat) if command == "/status" else welcome, menu=MAIN_MENU)
        return

    text_keys = {"/district": "district", "/rooms": "rooms", "/area": "area_min"}
    flags = {"/floor": "skip_first", "/owner": "owner_only", "/quality": "hide_suspicious"}
    try:
        if command == "/city":
            if not arg or arg == "-":
                return handle(db, chat, "📍 Город", defaults, validate, source_count)
            if arg.casefold() != DEFAULT_CITY.casefold():
                raise ValueError("Доступен только Ростов-на-Дону.")
            s["city"] = DEFAULT_CITY
        elif command in text_keys:
            if not arg:
                raise ValueError("Укажите значение после команды или «-» для сброса.")
            if command == "/area":
                arg = 0 if arg == "-" else float(arg.replace(",", "."))
            s[text_keys[command]] = "" if arg == "-" else arg
        elif command == "/budget":
            if arg == "-":
                s["price_min"], s["price_max"] = 0, 0
            else:
                parts = arg.split()
                if len(parts) != 2:
                    raise ValueError("Укажите две суммы, например /budget 25000 45000.")
                s["price_min"], s["price_max"] = map(int, parts)
        elif command == "/deal":
            arg = arg.casefold()
            if arg not in ("аренда", "покупка"):
                raise ValueError("Используйте /deal аренда или /deal покупка.")
            s["deal"] = "rent" if arg == "аренда" else "sale"
        elif command in flags:
            arg = arg.casefold()
            if arg not in ("да", "нет", "-"):
                raise ValueError("Укажите «да» или «нет» после команды.")
            s[flags[command]] = arg == "да"
        elif command in ("/watch", "/pause"):
            s["enabled"] = command == "/watch"
            if s["enabled"] and s["city"] != DEFAULT_CITY:
                return handle(db, chat, "📍 Город", defaults, validate, source_count)
        else:
            enqueue(db, chat, "Выберите действие в меню.", menu=MAIN_MENU if not pending else None)
            return
        s = validate(s)
    except ValueError as exc:
        error = {"/area": "Введите число, например 35,5.",
                 "/budget": "Проверьте диапазон цен. Например, 25000 45000."}.get(command, str(exc))
        enqueue(db, chat, error, menu=MAIN_MENU if not pending else None)
        return

    db.execute("DELETE FROM bot_input WHERE chat=?", (chat,))
    db.execute("INSERT OR REPLACE INTO subscriptions VALUES (?,?)",
               (chat, json.dumps(s, ensure_ascii=False)))
    if command == "/pause":
        clear_pending_search(db, chat)
        telemetry.usage(db, "search_paused")
    elif command == "/watch":
        if tariffs.ENABLED:
            tariffs.start_trial(db, chat)
        telemetry.usage(db, "search_activated")
    if command in ("/watch", "/pause"):
        enqueue(db, chat, status(s, source_count, db, chat), menu=MAIN_MENU)
    else:
        db.execute("""DELETE FROM bot_queue WHERE chat=? AND delivered IS NULL
                      AND fingerprint NOT LIKE '%:%'""", (chat,))
        enqueue(db, chat, "Настройки сохранены.\n\n" + status(s, source_count, db, chat), menu=SETTINGS_MENU)


def send_card(telegram, chat, text, photo=None, **options):
    if photo and len(text.encode("utf-16-le")) <= 2048:
        try:
            return telegram("sendPhoto", chat_id=chat, photo=photo, caption=text, **options)
        except urllib.error.HTTPError as error:
            if error.code != 400:
                raise
            error.close()
    return telegram("sendMessage", chat_id=chat, text=text, link_preview_options={"is_disabled": True}, **options)


def send(db, telegram, *, require_start=False):
    now = int(time.time())
    rows = db.execute("""SELECT q.id,q.chat,q.text,q.fingerprint,q.markup,q.photo,f.message_id AS reply_to
                         FROM bot_queue q
                         LEFT JOIN bot_feedback_replies r ON q.fingerprint LIKE 'direct:%'
                                                        AND r.id=substr(q.fingerprint,8)
                         LEFT JOIN bot_feedback f ON f.id=r.feedback
                         WHERE q.delivered IS NULL AND q.retry <= ?
                         AND (NOT ? OR q.chat IN (SELECT chat FROM bot_access))
                         AND (NOT ? OR q.fingerprint IS NULL OR instr(q.fingerprint, ':')>0
                              OR q.chat IN (SELECT chat FROM tariff_access WHERE expires>?))
                         ORDER BY q.fingerprint IS NOT NULL, q.id LIMIT 15""",
                      (now, require_start, tariffs.ENABLED, now)).fetchall()
    for row in rows:
        fingerprint = row["fingerprint"]
        options = {"reply_markup": json.loads(row["markup"])} if row["markup"] else {}
        if row["reply_to"]:
            options["reply_parameters"] = {"message_id": row["reply_to"], "allow_sending_without_reply": True}
        try:
            send_card(telegram, row["chat"], row["text"], row["photo"], **options)
        except urllib.error.HTTPError as error:
            with db:
                telemetry.usage(db, "telegram_send_error")
                telemetry.event(db, "telegram_send_error", f"HTTP {error.code}")
                if error.code == 403:
                    db.execute("""UPDATE bot_feedback_replies SET state='failed' WHERE state='queued'
                                  AND feedback IN (SELECT id FROM bot_feedback WHERE chat=?)""", (row["chat"],))
                    db.execute("DELETE FROM bot_queue WHERE chat=? AND delivered IS NULL", (row["chat"],))
                    db.execute("DELETE FROM bot_access WHERE chat=?", (row["chat"],))
                    if not require_start:
                        db.execute("DELETE FROM subscriptions WHERE chat=?", (row["chat"],))
                        db.execute("DELETE FROM bot_users WHERE chat=?", (row["chat"],))
                    db.execute("DELETE FROM bot_input WHERE chat=?", (row["chat"],))
                else:
                    db.execute("UPDATE bot_queue SET retry=? WHERE id=?", (now + 60, row["id"]))
            if error.code == 429:
                break
        except OSError:
            break
        else:
            with db:
                if not fingerprint or fingerprint.startswith(("broadcast:", "broadcast-all:", "direct:")):
                    db.execute("DELETE FROM bot_queue WHERE id=?", (row["id"],))
                    if fingerprint and fingerprint.startswith("direct:"):
                        db.execute("UPDATE bot_feedback_replies SET state='sent' WHERE id=?", (fingerprint[7:],))
                else:
                    db.execute("UPDATE bot_queue SET delivered=? WHERE id=?", (now, row["id"]))
                    telemetry.usage(db, "listing_delivered")
