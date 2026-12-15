"""Capturas automáticas de encabezados periodísticos para Seizure Reports."""

import random
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

from services.screenshot_service import STEALTH_JS, USER_AGENTS, _dismiss_obstructions


def capture_article_previews(urls: list[str]) -> list[dict]:
    """Abre cada enlace y captura el encabezado visible alrededor de su H1."""
    results = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage", "--no-sandbox"],
        )
        try:
            context = browser.new_context(
                user_agent=random.choice(USER_AGENTS), locale="es-AR",
                timezone_id="America/Argentina/Buenos_Aires",
                viewport={"width": 1440, "height": 900},
            )
            context.add_init_script(STEALTH_JS)
            for index, url in enumerate(urls[:10]):
                parsed = urlparse(url)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                    results.append({"url": url, "error": "URL inválida"})
                    continue
                page = context.new_page()
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_timeout(1200)
                    _dismiss_obstructions(page)
                    heading = page.locator("article h1, main h1, h1").first
                    title = ""
                    image = None
                    if heading.count() and heading.is_visible(timeout=1500):
                        title = " ".join(heading.inner_text(timeout=1500).split())
                        heading.scroll_into_view_if_needed(timeout=1500)
                        image = heading.screenshot(type="jpeg", quality=92, animations="disabled")
                    if image is None:
                        image = page.screenshot(type="jpeg", quality=88, full_page=False)
                    results.append({
                        "url": url, "title": title or page.title(), "content": image,
                        "filename": f"media_capture_{index + 1}.jpg",
                    })
                except Exception as exc:
                    results.append({"url": url, "error": str(exc)[:250]})
                finally:
                    page.close()
        finally:
            browser.close()
    return results
