# КвартИИрка

Учебный MVP поиска квартир. В веб-интерфейсе задаются условия поиска, а Telegram-бот присылает подходящие объявления.

## Локальный запуск

Понадобится Python 3.12 или новее. Для запуска веб-интерфейса подходят стандартные библиотеки Python.

```sh
python tracker.py
```

Откройте [локальный интерфейс](http://127.0.0.1:8765/). При первом запуске создаётся пустая база SQLite. Путь к ней можно переопределить через `KV_DB`, порт — через `KV_PORT`. Рабочие данные сервиса в репозитории отсутствуют.

## Telegram, сбор объявлений и оплата

- Для запуска со своим тестовым ботом задайте `TELEGRAM_BOT_TOKEN` и `KV_BOT_USERNAME` в окружении процесса.
- Браузерные сборщики `render_cian.py` и `render_listing.py` используют Playwright и Chromium. Если нужен отдельный Python с Playwright, укажите его путь в `KV_BROWSER_PYTHON`.
- При необходимости задайте `KV_PROXY_URL` или `KV_PROXY_FILE` в окружении.
- Для интеграции с ЮKassa используются `KV_TARIFFS`, `KV_CHECKOUT_ORIGIN`, `KV_YOOKASSA_SHOP_ID` и `KV_YOOKASSA_SECRET_KEY`. Для разработки используйте тестовые настройки. Секреты храните вне Git.

## Код

- `tracker.py` — HTTP-сервер, SQLite и фоновые задачи.
- `public_bot.py` — сценарии Telegram-бота.
- `tariffs.py` — сроки доступа, тарифы и оформление платежа.
- `avito.py`, `cian.py`, `bpru.py`, `rental_cards.py` — обработка объявлений.
- `index.html`, `app.js`, `style.css` — локальный интерфейс. `public.html`, `public.js` и `public.css` — публичный интерфейс.
