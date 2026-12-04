"""Celery pipeline that turns a saved link into a useful library item.

Flow for every link/note:

    pending -> processing -> completed | failed

The task scrapes the page (or video metadata, or the note body), asks
:mod:`tasks.summarization` for a summary and tags, classifies the content type,
and writes the result back to MongoDB. All side effects are idempotent, so
re-running the task (e.g. from the "Enrich" button) simply refreshes the data.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from bson import ObjectId
from bson.errors import InvalidId
from pymongo import MongoClient

import nlp
from celery_worker import celery
from config import Config
from tasks import content_extract, summarization

logger = logging.getLogger(__name__)

DATABASE_NAME = "db"
MAX_STORED_TAGS = 10
MIN_TEXT_CHARS = 80


def get_db():
    """Create a MongoDB database handle for use inside a Celery worker."""
    client = MongoClient(Config.MONGO_URI, serverSelectionTimeoutMS=5000)
    return client[DATABASE_NAME]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _merge_tags(existing: Any, generated: Any) -> list[str]:
    """Merge stored tags (domain, "notes", user tags) with generated ones."""
    ordered = list(existing or []) + list(generated or [])
    return nlp.normalise_tags(ordered, limit=MAX_STORED_TAGS)


def collect_content(link: dict) -> dict[str, Any]:
    """Gather readable text and metadata for a document from the links collection.

    Notes are summarised from their body, highlighted saves from their selected
    text (falling back to the page body), videos from yt-dlp metadata and
    everything else from the fetched page.
    """
    url = (link.get("url") or "").strip()
    content_type = nlp.detect_content_type(
        url,
        save_type=link.get("save_type", ""),
        content_type=link.get("content_type", ""),
    )
    selected_text = nlp.clean_text(link.get("selected_text"))
    note = nlp.clean_text(link.get("note"))

    if content_type == "note":
        return {
            "content_type": content_type,
            "text": nlp.clean_text(link.get("content") or note),
            "metadata": {},
            "final_url": "",
        }

    page: dict[str, Any] | None = None
    if content_type == "video":
        page = content_extract.extract_youtube(url)
    if page is None and url:
        page = content_extract.extract(url)

    metadata = {key: value for key, value in (page or {}).get("metadata", {}).items() if value}
    page_text = (page or {}).get("text") or ""

    # A highlight save should be summarised from the user's selection, but we
    # still keep the page metadata for the preview card.
    if link.get("save_type") == "selected_text" and selected_text:
        text = selected_text
    else:
        text = nlp.clean_text(page_text) or selected_text or note

    return {
        "content_type": content_type,
        "text": text,
        "metadata": metadata,
        "final_url": (page or {}).get("final_url", ""),
    }


def _build_updates(link: dict, collected: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
    """Build the ``$set`` document for a successfully enriched link."""
    now = _utc_now()
    title = nlp.clean_text(link.get("title"), 300) or collected["metadata"].get("og_title") or ""

    updates: dict[str, Any] = {
        **collected["metadata"],
        "content_type": collected["content_type"],
        "title": title,
        "summary": summary.get("summary") or "",
        "tags": _merge_tags(link.get("tags"), summary.get("tags")),
        "reading_time_minutes": summary.get("reading_time_minutes", 0),
        "word_count": summary.get("word_count", 0),
        "summary_method": summary.get("method", "none"),
        "enriched_at": now,
        "updated_at": now,
    }

    if not collected["text"].strip():
        updates["status"] = "failed"
        updates["error"] = "No readable text could be extracted from this link"
    else:
        updates["status"] = "completed"
    return updates


@celery.task(name="enrich_link_task")
def enrich_link_task(link_id: str):
    """Enrich one saved link in the background.

    Returns a small JSON-serialisable result (Celery stores it in the result
    backend) and never raises for per-link problems such as a dead URL.
    """
    try:
        object_id = ObjectId(link_id)
    except (InvalidId, TypeError):
        logger.warning("enrich_link_task called with invalid id: %r", link_id)
        return None

    db = get_db()
    link = db.links.find_one({"_id": object_id})
    if not link:
        logger.warning("No link found for ID %s", link_id)
        return None

    logger.info("Enriching link %s (%s)", link_id, link.get("url") or link.get("content_type"))
    db.links.update_one(
        {"_id": object_id},
        {"$set": {"status": "processing", "updated_at": _utc_now()}},
    )

    try:
        collected = collect_content(link)
        title = nlp.clean_text(link.get("title"), 300) or collected["metadata"].get("og_title", "")
        text = collected["text"]
        if len(text) < MIN_TEXT_CHARS:
            # Short bodies (video descriptions, tweets, highlights) still make
            # a decent summary when combined with the page description.
            description = collected["metadata"].get("og_description") or ""
            if len(description) > len(text):
                text = nlp.clean_text(f"{title}. {description}")

        summary = summarization.summarise(
            text,
            title=title,
            url=link.get("url", ""),
            tags=link.get("tags") or [],
        )

        updates = _build_updates(link, collected, summary)
        update_document: dict[str, Any] = {"$set": updates}
        if updates["status"] == "completed":
            # Clear the error from a previous failed attempt.
            update_document["$unset"] = {"error": ""}
        db.links.update_one({"_id": object_id}, update_document)
        logger.info(
            "Enriched link %s via %s (status=%s, %s words)",
            link_id,
            summary.get("method"),
            updates["status"],
            summary.get("word_count", 0),
        )
        return {
            "link_id": link_id,
            "status": updates["status"],
            "summary": updates["summary"],
            "summary_method": updates["summary_method"],
            "content_type": updates["content_type"],
        }

    except Exception as exc:
        logger.exception("Failed to enrich link %s", link_id)
        db.links.update_one(
            {"_id": object_id},
            {
                "$set": {
                    "status": "failed",
                    "error": str(exc)[:500],
                    "updated_at": _utc_now(),
                }
            },
        )
        return {"link_id": link_id, "status": "failed", "error": str(exc)[:500]}
