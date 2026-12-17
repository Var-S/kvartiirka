"""Render a configured public rental search in standard Chromium."""

import os
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.sync_api import TimeoutError, sync_playwright

import avito
import cian

SEARCHES = {
    "avito": (avito.URL, '[data-marker="catalog-serp"] [data-marker="item-title"]'),
    "cian": (cian.URL, 'a[href*="/rent/flat/"]'),
}


def render(url, selector):
    with TemporaryDirectory(prefix="kvartirka-chromium-") as home, sync_playwright() as playwright:
        browser = playwright.chromium.launch(chromium_sandbox=True, timeout=5000, env={**os.environ, "HOME": home})
        try:
            page = browser.new_page(accept_downloads=False)
            try:
                response = page.goto(url, wait_until="domcontentloaded", timeout=12000)
            except TimeoutError:
                return 5
            if response and response.status == 429:
                print(response.headers.get("retry-after", ""))
                return 4
            if response and response.status in (401, 403, 439):
                return 3
            if not response or not response.ok:
                return 1
            if urlsplit(page.url).netloc != urlsplit(url).netloc or "captcha" in urlsplit(page.url).path.lower():
                return 3
            try:
                page.locator(selector).first.wait_for(state="attached", timeout=5000)
            except TimeoutError:
                pass
            if urlsplit(page.url).netloc != urlsplit(url).netloc or "captcha" in urlsplit(page.url).path.lower():
                return 3
            sys.stdout.buffer.write(page.content().encode("utf-8"))
            return 0
        finally:
            browser.close()


if __name__ == "__main__":
    sys.exit(render(*SEARCHES[sys.argv[1]]))
