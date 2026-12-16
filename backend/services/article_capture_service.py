"""Capturas automáticas de encabezados periodísticos para Seizure Reports."""

from html import escape
import random
import re
from urllib.parse import unquote, urlparse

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


def _article_preview_capture(page, heading, heading_box: dict) -> bytes:
    """Captura la página real; si no hay foto, conserva el encabezado visible."""
    article_image = _article_image(page, heading_box["y"] + heading_box["height"])
    if not article_image:
        return heading.screenshot(type="jpeg", quality=92, animations="disabled")
    heading.scroll_into_view_if_needed(timeout=3000)
    page.wait_for_timeout(150)
    return page.screenshot(type="jpeg", quality=90, animations="disabled", full_page=False)


def _fallback_article_title(page, parsed, detected_title="") -> str:
    """Obtiene un título legible sin mostrar URLs ni dominios como evidencia."""
    candidates = [detected_title]
    for selector in ('meta[property="og:title"]', 'meta[name="twitter:title"]'):
        try:
            candidates.append(page.locator(selector).first.get_attribute("content") or "")
        except Exception:
            pass
    candidates.append(page.title())
    hostname = (parsed.hostname or "").removeprefix("www.").lower()
    for candidate in candidates:
        cleaned = " ".join(str(candidate or "").split()).strip(" -|·")
        if len(cleaned) >= 8 and cleaned.lower() not in {hostname, f"www.{hostname}"}:
            return cleaned
    slug = unquote(parsed.path.rstrip("/").rsplit("/", 1)[-1])
    cleaned = re.sub(r"[-_]+", " ", slug).strip()
    return cleaned[:1].upper() + cleaned[1:] if cleaned else "Título de la publicación"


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
                viewport={"width": 1440, "height": 2200},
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
                    fallback_title = _fallback_article_title(page, parsed, title)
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
