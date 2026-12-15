"""Capturas automáticas de encabezados periodísticos para Seizure Reports."""

from html import escape
from io import BytesIO
import random
import re
from urllib.parse import urlparse

from PIL import Image
from playwright.sync_api import sync_playwright

from services.screenshot_service import STEALTH_JS, USER_AGENTS, _dismiss_obstructions


AUTOMATED_ACCESS_BLOCK = re.compile(
    r"\bbloqueo\s*:\s*acceso\s+automatizado\b|\bacceso\s+automatizado\s+(?:bloqueado|denegado)\b",
    re.I,
)


def _is_automated_access_block(text: str) -> bool:
    return bool(AUTOMATED_ACCESS_BLOCK.search(text or ""))


def _is_usable_heading(title: str, box: dict | None) -> bool:
    """Descarta encabezados invisibles o contenedores altos que producen capturas vacías."""
    return bool(
        len((title or "").strip()) >= 8
        and box
        and box.get("width", 0) >= 200
        and 24 <= box.get("height", 0) <= 260
    )


def _clean_title_capture(page, title: str) -> bytes:
    """Renderiza un título limpio cuando el sitio reemplaza la nota por un bloqueo."""
    page.set_content(
        """<!doctype html><html><head><meta charset="utf-8"><style>
        html,body{margin:0;background:#fff;font-family:Arial,Helvetica,sans-serif;color:#202020}
        #title-card{box-sizing:border-box;width:1100px;padding:34px 40px;border:1px solid #d6dce2;background:#fff}
        h1{margin:0;font-size:44px;line-height:1.18;font-weight:700;overflow-wrap:anywhere}
        </style></head><body><section id="title-card"><h1>"""
        + escape(title)
        + "</h1></section></body></html>",
        wait_until="domcontentloaded",
    )
    return page.locator("#title-card").screenshot(type="jpeg", quality=94, animations="disabled")


def _article_image_capture(page) -> bytes | None:
    """Obtiene la primera imagen editorial visible y evita logos o íconos pequeños."""
    candidates = page.locator("article img, main img")
    for index in range(min(candidates.count(), 15)):
        candidate = candidates.nth(index)
        try:
            if not candidate.is_visible(timeout=500):
                continue
            candidate.scroll_into_view_if_needed(timeout=1000)
            box = candidate.bounding_box()
            if not box or box.get("width", 0) < 320 or box.get("height", 0) < 160:
                continue
            return candidate.screenshot(type="jpeg", quality=90, animations="disabled")
        except Exception:
            continue
    return None


def _combine_title_and_article_image(title_content: bytes, article_content: bytes | None) -> bytes:
    """Compone una evidencia compacta con el título arriba y la imagen editorial debajo."""
    if not article_content:
        return title_content
    with Image.open(BytesIO(title_content)) as source_title:
        title = source_title.convert("RGB")
    with Image.open(BytesIO(article_content)) as source_article:
        article = source_article.convert("RGB")
    canvas_width = 1100
    # La relación final se mantiene ancha para que Word, PDF y vista previa no
    # la confundan con las capturas antiguas de página completa.
    title.thumbnail((canvas_width, 210), Image.Resampling.LANCZOS)
    article.thumbnail((canvas_width, 300), Image.Resampling.LANCZOS)
    gap = 12
    canvas = Image.new("RGB", (canvas_width, title.height + gap + article.height), "white")
    canvas.paste(title, ((canvas_width - title.width) // 2, 0))
    canvas.paste(article, ((canvas_width - article.width) // 2, title.height + gap))
    output = BytesIO()
    canvas.save(output, format="JPEG", quality=92)
    return output.getvalue()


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
                    heading_box = heading.bounding_box() if title else None
                    body_text = page.locator("body").inner_text(timeout=2500)
                    fallback_title = title or " ".join(page.title().split()) or parsed.hostname
                    blocked = _is_automated_access_block(body_text)
                    article_image = None if blocked else _article_image_capture(page)
                    if blocked or not _is_usable_heading(title, heading_box):
                        title = fallback_title
                        image = _clean_title_capture(page, title)
                    else:
                        image = heading.screenshot(type="jpeg", quality=92, animations="disabled")
                    if not blocked:
                        image = _combine_title_and_article_image(image, article_image)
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
