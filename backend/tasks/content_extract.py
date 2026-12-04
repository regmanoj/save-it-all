"""Fetch a saved URL and extract readable text plus social metadata.

Both the enrichment Celery task and the legacy ``get_content`` helper use this
module. A single HTTP request is shared for text and metadata so we do not hit
the same page twice, and every failure mode returns ``None`` instead of raising
into the worker.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

try:  # trafilatura is optional at import time so the module stays testable.
    import trafilatura
except ImportError:  # pragma: no cover - installed via requirements.txt
    trafilatura = None

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 SaveIt/1.0"
)
REQUEST_TIMEOUT_SECONDS = 10
MAX_HTML_BYTES = 3 * 1024 * 1024
MAX_TEXT_CHARS = 100_000
MAX_TITLE_CHARS = 300
MAX_DESCRIPTION_CHARS = 600


def _is_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _download(url: str) -> tuple[str, str] | None:
    """Download a page, returning ``(html, final_url)`` or ``None``."""
    if not _is_http_url(url):
        logger.info("Skipping non-HTTP url: %s", url)
        return None

    try:
        with requests.get(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*"},
            timeout=REQUEST_TIMEOUT_SECONDS,
            allow_redirects=True,
            stream=True,
        ) as response:
            response.raise_for_status()

            content_type = response.headers.get("Content-Type", "").lower()
            if content_type and "html" not in content_type and "text" not in content_type:
                logger.info("Unsupported content type %s for %s", content_type, url)
                return None

            chunks: list[bytes] = []
            size = 0
            for chunk in response.iter_content(chunk_size=65_536):
                if not chunk:
                    continue
                chunks.append(chunk)
                size += len(chunk)
                if size >= MAX_HTML_BYTES:
                    break

            encoding = response.encoding or "utf-8"
            html = b"".join(chunks).decode(encoding, errors="replace")
            return html, response.url or url

    except requests.exceptions.RequestException as exc:
        logger.warning("Failed to fetch %s: %s", url, exc)
        return None
    except Exception as exc:  # decoding errors, malformed responses, ...
        logger.warning("Unexpected error fetching %s: %s", url, exc)
        return None


def _meta_content(soup: BeautifulSoup, *keys: str) -> str:
    """Read the first non-empty ``<meta>`` value for any of the given keys."""
    for key in keys:
        tag = soup.find("meta", attrs={"property": key}) or soup.find(
            "meta", attrs={"name": key}
        )
        if tag:
            value = (tag.get("content") or "").strip()
            if value:
                return value
    return ""


def extract_metadata(html: str, base_url: str) -> dict[str, Any]:
    """Extract OpenGraph/Twitter metadata with sensible HTML fallbacks."""
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception as exc:  # pragma: no cover - bs4 is very forgiving
        logger.warning("Failed to parse metadata for %s: %s", base_url, exc)
        return {}

    title = _meta_content(soup, "og:title", "twitter:title", "title")
    if not title and soup.title and soup.title.string:
        title = soup.title.string.strip()

    description = _meta_content(
        soup, "og:description", "twitter:description", "description"
    )
    image = _meta_content(soup, "og:image", "twitter:image", "image")
    if image:
        image = urljoin(base_url, image)

    return {
        "og_title": title[:MAX_TITLE_CHARS] if title else None,
        "og_description": description[:MAX_DESCRIPTION_CHARS] if description else None,
        "og_preview_image": image or None,
        "og_site_name": (_meta_content(soup, "og:site_name") or None),
    }


def _fallback_text(html: str) -> str:
    """Extract paragraphs when trafilatura cannot find an article body."""
    try:
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "noscript", "nav", "footer", "header", "aside", "form"]):
            tag.decompose()

        container = soup.find("article") or soup.find("main") or soup.body or soup
        paragraphs = [
            " ".join(p.get_text(" ", strip=True).split())
            for p in container.find_all(["p", "li", "h1", "h2", "h3"])
        ]
        text = "\n\n".join(p for p in paragraphs if len(p) > 40)
        return text or container.get_text(" ", strip=True)
    except Exception as exc:  # pragma: no cover
        logger.warning("Fallback text extraction failed: %s", exc)
        return ""


def extract_text(html: str, url: str = "") -> str:
    """Extract the readable article body, or ``""`` if there is none."""
    if not html:
        return ""

    text = ""
    if trafilatura is not None:
        try:
            text = trafilatura.extract(
                html,
                url=url or None,
                include_comments=False,
                include_tables=False,
                include_links=False,
                favor_precision=True,
            ) or ""
        except Exception as exc:
            logger.warning("trafilatura extraction failed for %s: %s", url, exc)

    if len(text.strip()) < 200:
        fallback = _fallback_text(html)
        if len(fallback) > len(text):
            text = fallback

    return text.strip()[:MAX_TEXT_CHARS]


def extract(url: str) -> dict[str, Any] | None:
    """Fetch a URL once and return ``{text, metadata, final_url}``."""
    downloaded = _download(url)
    if not downloaded:
        return None

    html, final_url = downloaded
    return {
        "text": extract_text(html, final_url),
        "metadata": extract_metadata(html, final_url),
        "final_url": final_url,
    }


def extract_youtube(url: str) -> dict[str, Any] | None:
    """Return title/description/thumbnail for a YouTube style video URL.

    ``yt_dlp`` is imported lazily because it is slow to import and only needed
    for video saves. Failures fall back to the regular HTML extractor.
    """
    try:
        from yt_dlp import YoutubeDL
    except ImportError:  # pragma: no cover
        return None

    options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": REQUEST_TIMEOUT_SECONDS,
    }
    try:
        with YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False) or {}
    except Exception as exc:
        logger.warning("yt-dlp extraction failed for %s: %s", url, exc)
        return None

    if not info.get("title"):
        return None

    description = (info.get("description") or "").strip()
    return {
        "text": description[:MAX_TEXT_CHARS],
        "metadata": {
            "og_title": str(info.get("title"))[:MAX_TITLE_CHARS],
            "og_description": description[:MAX_DESCRIPTION_CHARS] or None,
            "og_preview_image": info.get("thumbnail"),
            "og_site_name": info.get("uploader") or None,
        },
        "final_url": info.get("webpage_url") or url,
    }


def get_content(url: str) -> str | None:
    """Backwards compatible helper: readable text for a URL."""
    page = extract(url)
    return page["text"] if page and page["text"] else None
