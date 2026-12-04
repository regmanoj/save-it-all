"""Document shape, validation and serialisation for the ``links`` collection.

Routes should never write raw request JSON into MongoDB: this module defines
which fields exist, which ones clients may edit, and how they are normalised.
Keeping it in one place means the browser extension, the web dashboard and the
enrichment worker always produce documents with the same shape.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from bson import ObjectId
from bson.errors import InvalidId
from pymongo.cursor import Cursor

import nlp

MAX_TITLE_LENGTH = 300
MAX_URL_LENGTH = 2048
MAX_NOTE_LENGTH = 10_000
MAX_TAGS = 10

LINK_STATUSES = ("pending", "processing", "completed", "failed")

# Fields a client may edit through PATCH /api/links/<id>.
EDITABLE_FIELDS = frozenset(
    {
        "title",
        "url",
        "note",
        "tags",
        "folder_id",
        "is_favorite",
        "selected_text",
    }
)

# Fields owned by the enrichment pipeline; clients must not overwrite them.
PIPELINE_FIELDS = frozenset(
    {
        "status",
        "error",
        "summary",
        "content_type",
        "summary_method",
        "word_count",
        "reading_time_minutes",
        "enriched_at",
        "og_title",
        "og_description",
        "og_preview_image",
        "og_site_name",
    }
)


class ValidationError(ValueError):
    """Raised when a client payload cannot be turned into a safe document."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_url(url: Any) -> str:
    """Validate and normalise an HTTP(S) URL, raising :class:`ValidationError`."""
    if not isinstance(url, str) or not url.strip():
        raise ValidationError("URL is required")

    cleaned = url.strip()
    if len(cleaned) > MAX_URL_LENGTH:
        raise ValidationError("URL is too long")

    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValidationError("URL must be an absolute http(s) URL")
    return cleaned


def _validate_text(value: Any, field: str, *, max_length: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be a string")
    if len(value) > max_length:
        raise ValidationError(f"{field} must be at most {max_length} characters")
    return value.strip()


def build_link_document(
    *,
    user_id: str,
    url: str,
    title: Any = "",
    tags: Any = None,
    note: Any = "",
    save_type: str = "full_page",
    selected_text: Any = "",
) -> dict[str, Any]:
    """Build a new, pipeline-ready link document from extension input."""
    clean_url = validate_url(url)
    site = nlp.site_label(clean_url)
    user_tags = nlp.normalise_tags(tags, limit=MAX_TAGS - 1)

    document: dict[str, Any] = {
        "user_id": user_id,
        "title": _validate_text(title, "title", max_length=MAX_TITLE_LENGTH),
        "url": clean_url,
        "domain": site,
        "tags": nlp.normalise_tags([site, *user_tags], limit=MAX_TAGS),
        "summary": "",
        "note": _validate_text(note, "note", max_length=MAX_NOTE_LENGTH),
        "save_type": save_type or "full_page",
        "content_type": nlp.detect_content_type(clean_url, save_type=save_type or ""),
        "selected_text": _validate_text(
            selected_text, "selected_text", max_length=MAX_NOTE_LENGTH
        ),
        "is_favorite": False,
        "folder_id": "",
        "status": "pending",
        "created_at": utc_now(),
    }
    return document


def build_note_document(
    *,
    user_id: str,
    content: Any,
    title: Any = "",
    tags: Any = None,
    folder_id: Any = "",
) -> dict[str, Any]:
    """Build a note document (notes have no URL and are summarised locally)."""
    clean_content = _validate_text(content, "content", max_length=MAX_NOTE_LENGTH)
    if not clean_content:
        raise ValidationError("content is required")

    user_tags = nlp.normalise_tags(tags, limit=MAX_TAGS - 1)
    return {
        "user_id": user_id,
        "title": _validate_text(title, "title", max_length=MAX_TITLE_LENGTH),
        "content": clean_content,
        "tags": nlp.normalise_tags(["notes", *user_tags], limit=MAX_TAGS),
        "content_type": "note",
        "save_type": "note",
        "folder_id": _validate_text(folder_id, "folder_id", max_length=64),
        "summary": "",
        "is_favorite": False,
        "status": "pending",
        "created_at": utc_now(),
    }


def clean_link_update(data: Any) -> dict[str, Any]:
    """Validate a PATCH payload, returning only editable, normalised fields."""
    if not isinstance(data, dict):
        raise ValidationError("Request body must be a JSON object")
    if not data:
        raise ValidationError("No fields to update")

    blocked = sorted(set(data).intersection(PIPELINE_FIELDS))
    if blocked:
        raise ValidationError(
            "These fields are managed by the server: " + ", ".join(blocked)
        )

    unknown = sorted(set(data) - EDITABLE_FIELDS)
    if unknown:
        raise ValidationError("Unknown fields: " + ", ".join(unknown))

    updates: dict[str, Any] = {}
    if "title" in data:
        updates["title"] = _validate_text(data["title"], "title", max_length=MAX_TITLE_LENGTH)
    if "url" in data:
        updates["url"] = validate_url(data["url"])
    if "note" in data:
        updates["note"] = _validate_text(data["note"], "note", max_length=MAX_NOTE_LENGTH)
    if "selected_text" in data:
        updates["selected_text"] = _validate_text(
            data["selected_text"], "selected_text", max_length=MAX_NOTE_LENGTH
        )
    if "tags" in data:
        tags = data["tags"]
        if isinstance(tags, str):
            tags = [tag for tag in tags.split(",")]
        if not isinstance(tags, list):
            raise ValidationError("tags must be a list of strings")
        updates["tags"] = nlp.normalise_tags(tags, limit=MAX_TAGS)
    if "folder_id" in data:
        updates["folder_id"] = _validate_text(data["folder_id"], "folder_id", max_length=64)
    if "is_favorite" in data:
        if not isinstance(data["is_favorite"], bool):
            raise ValidationError("is_favorite must be a boolean")
        updates["is_favorite"] = data["is_favorite"]

    return updates


def to_object_id(value: Any) -> ObjectId:
    """Convert a path parameter to an ObjectId or raise ValidationError."""
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        raise ValidationError("Invalid link id") from None


def serialise(value: Any) -> Any:
    """Make MongoDB values JSON serialisable (ObjectIds, datetimes, lists)."""
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: serialise(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [serialise(item) for item in value]
    return value


def serialise_link(link: dict[str, Any]) -> dict[str, Any]:
    return serialise(link)


def serialise_links(links: Cursor) -> list[dict[str, Any]]:
    return [serialise_link(link) for link in links]
