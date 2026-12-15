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


def _article_image(page, after_y=0):
    """Ubica la primera imagen editorial visible y evita logos o íconos pequeños."""
    candidates = page.locator("article img, main img")
    for index in range(min(candidates.count(), 15)):
        candidate = candidates.nth(index)
        try:
            if not candidate.is_visible(timeout=500):
                continue
            box = candidate.bounding_box()
            if (not box or box.get("width", 0) < 320 or box.get("height", 0) < 160
                    or box.get("y", 0) <= after_y):
                continue
            # Conserva la posición original para recortar la cabecera. Al
            # desplazar la página, Playwright devuelve coordenadas de viewport.
            candidate.scroll_into_view_if_needed(timeout=3000)
            page.wait_for_timeout(250)
            return candidate, box
        except Exception:
            continue
    return None


def _find_article_heading(page):
    """Elige el H1 periodístico y descarta encabezados institucionales ocultos."""
    candidates = page.locator("article h1, main h1, h1")
    matches = []
    for index in range(min(candidates.count(), 10)):
        heading = candidates.nth(index)
        try:
            if not heading.is_visible(timeout=300):
                continue
            title = " ".join(heading.inner_text(timeout=500).split())
            box = heading.bounding_box()
            if _is_usable_heading(title, box):
                matches.append((len(title), heading, title, box))
        except Exception:
            continue
    return max(matches, key=lambda match: match[0])[1:] if matches else (None, "", None)


def _article_header_clip(heading_box: dict, image_box: dict, page_width: float) -> dict:
    """Recorta título, resumen y fecha hasta el comienzo de la foto principal."""
    left = max(0, min(heading_box["x"], image_box["x"]) - 18)
    right = min(page_width, max(
        heading_box["x"] + heading_box["width"],
        image_box["x"] + image_box["width"],
    ) + 18)
    if right - left > 1100:
        right = left + 1100
    top = max(0, heading_box["y"] - 18)
    bottom = min(image_box["y"] - 8, top + 650)
    return {"x": left, "y": top, "width": right - left, "height": bottom - top}


def _stack_article_preview(header_content: bytes, image_content: bytes) -> bytes:
    """Une la cabecera real con la foto principal en un recorte compacto."""
    with Image.open(BytesIO(header_content)) as source:
        header = source.convert("RGB")
    with Image.open(BytesIO(image_content)) as source:
        article = source.convert("RGB")
    width = min(1100, max(header.width, article.width))
    header.thumbnail((width, 650), Image.Resampling.LANCZOS)
    # La foto llena el ancho de la evidencia. Si es vertical, se recorta al
    # centro para evitar que Word reduzca todo el bloque hasta hacerlo ilegible.
    scale = width / article.width
    article = article.resize(
        (width, max(1, round(article.height * scale))), Image.Resampling.LANCZOS
    )
    if article.height > 700:
        top = (article.height - 700) // 2
        article = article.crop((0, top, width, top + 700))
    canvas = Image.new("RGB", (width, header.height + article.height), "white")
    canvas.paste(header, ((width - header.width) // 2, 0))
    canvas.paste(article, ((width - article.width) // 2, header.height))
    output = BytesIO()
    canvas.save(output, format="JPEG", quality=90)
    return output.getvalue()


def _article_preview_capture(page, heading, heading_box: dict) -> bytes:
    """Captura la cabecera real de la nota; si no hay foto, conserva solo el título."""
    article_image = _article_image(page, heading_box["y"] + heading_box["height"])
    if not article_image:
        return heading.screenshot(type="jpeg", quality=92, animations="disabled")
    image, image_box = article_image
    page_width = page.evaluate("() => document.documentElement.scrollWidth")
    clip = _article_header_clip(heading_box, image_box, page_width)
    header_content = page.screenshot(type="jpeg", quality=90, animations="disabled", clip=clip)
    image_content = image.screenshot(type="jpeg", quality=90, animations="disabled")
    return _stack_article_preview(header_content, image_content)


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
                    heading, title, heading_box = _find_article_heading(page)
                    image = None
                    if heading:
                        heading.scroll_into_view_if_needed(timeout=1500)
                    body_text = page.locator("body").inner_text(timeout=2500)
                    fallback_title = title or " ".join(page.title().split()) or parsed.hostname
                    blocked = _is_automated_access_block(body_text)
                    if blocked or not _is_usable_heading(title, heading_box):
                        title = fallback_title
                        image = _clean_title_capture(page, title)
                    else:
                        image = _article_preview_capture(page, heading, heading_box)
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
