"""Shared diagnostics and scheduling rules for listing sources."""

import re
from datetime import timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit


class FeedError(ValueError):
    def __init__(self, status, message, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class PageText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = None
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden = tag

    def handle_endtag(self, tag):
        if self.hidden == tag:
            self.hidden = None

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def no_cards(data, url, name, missing=FeedError):
    page = PageText()
    page.feed(data.decode("utf-8", errors="replace"))
    text = " ".join(" ".join(page.parts).casefold().split())
    if "captcha" in urlsplit(url).path.casefold() or re.search(
        r"подтвердите,? что вы не робот|подтвердите,? что вы человек|проверка браузера|verify you are human|доступ ограничен|слишком много запросов|access denied|just a moment", text
    ):
        raise FeedError("restricted", f"{name} ограничил доступ к выдаче")
    if re.search(
        r"по (?:вашему )?запросу ничего не найдено|(?:по вашим фильтрам )?не найдено ни одного объявления|нет объявлений, соответствующих|\b0 объявлений\b|^ничего не найдено$", text
    ):
        return []
    raise missing("layout", f"{name} не вернул карточки объявлений")


def retry_after_seconds(header, now):
    if not header:
        return 0
    value = header.strip()
    if re.fullmatch(r"[0-9]{1,10}", value):
        return int(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0, int(date.timestamp() - now + 0.999))
    except (ValueError, TypeError, OverflowError):
        return 0


def retry_delay(interval, streak, retry_after, now, *, minimum=0, maximum=3600):
    base = max(interval, minimum)
    factor = 2 ** min(max(0, streak - (1 if minimum else 0)), 8)
    return max(interval, min(maximum, base * factor),
               retry_after_seconds(retry_after, now))
