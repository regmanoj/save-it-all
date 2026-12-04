"""HTTP API for saved links, notes, favourites and AI enrichment.

Notes: standard -> third-party -> local.
"""
import logging
import re
from datetime import datetime, timedelta, timezone

from bson.objectid import ObjectId
from flask import Blueprint, current_app, jsonify, request
from pymongo.errors import DuplicateKeyError
from werkzeug.exceptions import BadRequest, NotFound

import nlp
from models import schema
from tasks.link_tasks import enrich_link_task
from .google_auth import require_google_auth

logger = logging.getLogger(__name__)

api_bp = Blueprint("api", __name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _json_body() -> dict:
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise BadRequest("Request body must be a JSON object")
    return data


def _owned_link(link_id: str, user_id: str) -> tuple[ObjectId, dict]:
    """Fetch a link that belongs to the caller or raise 400/404."""
    object_id = schema.to_object_id(link_id)
    link = current_app.mongo.db.links.find_one(
        {"_id": object_id, "user_id": user_id}
    )
    if not link:
        raise NotFound("Link not found")
    return object_id, link


def _enqueue_enrichment(link_id: str) -> bool:
    """Queue enrichment without failing the request when the broker is down."""
    try:
        enrich_link_task.delay(link_id)
        return True
    except Exception as exc:  # broker unavailable / serialization problem
        logger.warning("Could not queue enrichment for %s: %s", link_id, exc)
        return False


def _validation_error(exc: schema.ValidationError):
    return jsonify({"error": str(exc)}), 400


def _is_processing(link: dict) -> bool:
    """Whether a job is genuinely running (a crashed worker is ignored)."""
    if link.get("status") != "processing":
        return False

    updated_at = link.get("updated_at")
    if not isinstance(updated_at, str):
        return False
    try:
        started = datetime.fromisoformat(updated_at)
    except ValueError:
        return False
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - started < timedelta(minutes=5)


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------
@api_bp.route("/health", methods=["GET"])
def api_health():
    return jsonify({"status": "running"}), 200


# ---------------------------------------------------------------------------
# Saving (browser extension)
# ---------------------------------------------------------------------------
@api_bp.route("/save", methods=["POST"])
@require_google_auth
def save_data():
    mongo = current_app.mongo
    user_id = request.user_id

    try:
        data = _json_body()
        link = schema.build_link_document(
            user_id=user_id,
            url=data.get("url"),
            title=data.get("title", ""),
            tags=data.get("tags") or [],
            note=data.get("note", ""),
            save_type=data.get("save_type", "full_page"),
            selected_text=data.get("selected_text", ""),
        )
    except schema.ValidationError as exc:
        return _validation_error(exc)

    try:
        existing_link = mongo.db.links.find_one(
            {
                "user_id": user_id,
                "url": link["url"],
                "save_type": link["save_type"],
            }
        )
        if existing_link:
            return jsonify({"error": "Link already exists"}), 409

        result = mongo.db.links.insert_one(link)
        link["_id"] = str(result.inserted_id)
        queued = _enqueue_enrichment(link["_id"])

        return jsonify(
            {
                "message": "Link saved successfully",
                "link": schema.serialise_link(link),
                "enrichment_queued": queued,
            }
        ), 201

    except DuplicateKeyError:
        return jsonify({"error": "Link already exists"}), 409
    except Exception as exc:
        logger.exception("Failed to save link")
        return jsonify({"error": f"Failed to save link: {exc}"}), 500


# ---------------------------------------------------------------------------
# Reading links
# ---------------------------------------------------------------------------
@api_bp.route("/links", methods=["GET"])
@require_google_auth
def get_links():
    mongo = current_app.mongo
    user_id = request.user_id

    tags = nlp.normalise_tags(request.args.getlist("tags"))
    search = request.args.get("search", "").strip()

    query: dict = {"user_id": user_id}
    if tags:
        query["tags"] = {"$in": tags}
    if search:
        # Escape user input so a stray "(" cannot break the regex query.
        pattern = re.escape(search)
        query["$or"] = [
            {"title": {"$regex": pattern, "$options": "i"}},
            {"url": {"$regex": pattern, "$options": "i"}},
            {"note": {"$regex": pattern, "$options": "i"}},
            {"summary": {"$regex": pattern, "$options": "i"}},
        ]

    try:
        links = mongo.db.links.find(query).sort("created_at", -1)
        return jsonify({"links": schema.serialise_links(links)}), 200
    except Exception as exc:
        logger.exception("Failed to fetch links")
        return jsonify({"error": f"Failed to fetch links: {exc}"}), 500


@api_bp.route("/links/<link_id>", methods=["GET"])
@require_google_auth
def get_link(link_id):
    try:
        _, link = _owned_link(link_id, request.user_id)
        return jsonify(schema.serialise_link(link)), 200
    except schema.ValidationError as exc:
        return _validation_error(exc)
    except NotFound as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception as exc:
        logger.exception("Failed to fetch link %s", link_id)
        return jsonify({"error": f"Failed to fetch link: {exc}"}), 500


@api_bp.route("/links/<link_id>", methods=["DELETE"])
@require_google_auth
def delete_link(link_id):
    try:
        object_id, _ = _owned_link(link_id, request.user_id)
        current_app.mongo.db.links.delete_one(
            {"_id": object_id, "user_id": request.user_id}
        )
        return jsonify({"message": "Link deleted successfully"}), 200
    except schema.ValidationError as exc:
        return _validation_error(exc)
    except NotFound as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception as exc:
        logger.exception("Failed to delete link %s", link_id)
        return jsonify({"error": f"Failed to delete link: {exc}"}), 500


@api_bp.route("/links/<link_id>", methods=["PATCH", "PUT"])
@require_google_auth
def update_link(link_id):
    try:
        object_id, _ = _owned_link(link_id, request.user_id)
        updates = schema.clean_link_update(_json_body())
    except schema.ValidationError as exc:
        return _validation_error(exc)
    except BadRequest as exc:
        return jsonify({"error": exc.description}), 400
    except NotFound as exc:
        return jsonify({"error": str(exc)}), 404

    updates["updated_at"] = schema.utc_now()
    try:
        current_app.mongo.db.links.update_one(
            {"_id": object_id, "user_id": request.user_id},
            {"$set": updates},
        )
        _, link = _owned_link(link_id, request.user_id)
        return jsonify(
            {"message": "Link updated successfully", "link": schema.serialise_link(link)}
        ), 200
    except Exception as exc:
        logger.exception("Failed to update link %s", link_id)
        return jsonify({"error": f"Failed to update link: {exc}"}), 500


# ---------------------------------------------------------------------------
# Organisation
# ---------------------------------------------------------------------------
@api_bp.route("/link/<link_id>/assign-folder", methods=["PATCH"])
@require_google_auth
def assign_folder(link_id):
    mongo = current_app.mongo
    user_id = request.user_id

    try:
        object_id, _ = _owned_link(link_id, user_id)
        folder_id = schema.clean_link_update(
            {"folder_id": _json_body().get("folder_id", "")}
        ).get("folder_id", "")
    except (schema.ValidationError, BadRequest) as exc:
        return jsonify({"error": str(exc)}), 400
    except NotFound as exc:
        return jsonify({"error": str(exc)}), 404

    try:
        if folder_id:
            folder = mongo.db.folders.find_one(
                {"_id": schema.to_object_id(folder_id), "user_id": user_id}
            )
            if not folder:
                return jsonify({"error": "Collection not found"}), 404

        mongo.db.links.update_one(
            {"_id": object_id, "user_id": user_id},
            {"$set": {"folder_id": folder_id, "updated_at": schema.utc_now()}},
        )
        return jsonify({"message": "Folder assigned successfully"}), 200
    except schema.ValidationError as exc:
        return jsonify({"error": f"Invalid folder id: {exc}"}), 400
    except Exception as exc:
        logger.exception("Failed to assign folder for %s", link_id)
        return jsonify({"error": f"Failed to assign folder: {exc}"}), 500


@api_bp.route("/fav/<link_id>", methods=["PATCH", "GET"])
@require_google_auth
def favorite_link(link_id):
    try:
        object_id, link = _owned_link(link_id, request.user_id)
    except schema.ValidationError as exc:
        return _validation_error(exc)
    except NotFound as exc:
        return jsonify({"error": str(exc)}), 404

    new_status = not link.get("is_favorite", False)
    try:
        current_app.mongo.db.links.update_one(
            {"_id": object_id, "user_id": request.user_id},
            {"$set": {"is_favorite": new_status}},
        )
        return jsonify(
            {"message": "Link favorite status updated successfully",
             "is_favorite": new_status}
        ), 200
    except Exception as exc:
        logger.exception("Failed to toggle favourite for %s", link_id)
        return jsonify({"error": f"Failed to update favorite status: {exc}"}), 500


# ---------------------------------------------------------------------------
# Notes
# ---------------------------------------------------------------------------
@api_bp.route("/save-note", methods=["POST"])
@require_google_auth
def save_note():
    mongo = current_app.mongo
    user_id = request.user_id

    try:
        data = _json_body()
        note = schema.build_note_document(
            user_id=user_id,
            content=data.get("content"),
            title=data.get("title", ""),
            tags=data.get("tags") or [],
            folder_id=data.get("folder_id", ""),
        )
    except schema.ValidationError as exc:
        return _validation_error(exc)

    try:
        result = mongo.db.links.insert_one(note)
        note_id = str(result.inserted_id)
        note["_id"] = note_id
        _enqueue_enrichment(note_id)
        return jsonify(
            {
                "status": "success",
                "inserted_id": note_id,
                "received": schema.serialise_link(note),
            }
        ), 201
    except Exception as exc:
        logger.exception("Failed to save note")
        return jsonify({"status": "failed", "error": str(exc)}), 500


# ---------------------------------------------------------------------------
# AI enrichment
# ---------------------------------------------------------------------------
def _start_enrichment(link_id: str):
    """Validate ownership and queue the enrichment/summarisation pipeline."""
    try:
        _, link = _owned_link(link_id, request.user_id)
    except schema.ValidationError as exc:
        return _validation_error(exc)
    except NotFound as exc:
        return jsonify({"error": str(exc)}), 404

    if _is_processing(link):
        return jsonify({"message": "Analysis already in progress"}), 202

    queued = _enqueue_enrichment(link_id)
    if not queued:
        return jsonify({"error": "Enrichment queue is unavailable"}), 503

    return jsonify({"message": "Analysis started", "status": "processing"}), 202


@api_bp.route("/analyze/<link_id>", methods=["GET", "POST"])
@require_google_auth
def analyze_link(link_id):
    """Trigger summarisation + tagging for a link (used by the detail page)."""
    return _start_enrichment(link_id)


@api_bp.route("/summarise/<link_id>", methods=["POST"])
@require_google_auth
def summarise_link(link_id):
    """Documented alias of /analyze for regenerating a summary."""
    return _start_enrichment(link_id)
