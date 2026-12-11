# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""hussh 🤫 One — Owner-only WhatsApp archive plugin.

Exposes four service-gated, read-only tools under toolset ``hussh_whatsapp_archive``:
  - ``whatsapp_list_chats``
  - ``whatsapp_read_history``
  - ``whatsapp_search_messages``
  - ``whatsapp_fetch_media``

Read access is completely decoupled from inbound agent triggering and structurally
refused inside sandboxed WhatsApp container sessions.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict

from . import archive

logger = logging.getLogger(__name__)

TOOLSET_NAME = "hussh_whatsapp_archive"


def _json_out(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _handle_list_chats(args: dict[str, Any], **kwargs: Any) -> str:
    try:
        res = archive.list_chats(
            query=str(args.get("query") or ""),
            limit=int(args.get("limit") or 50),
            sync_live_groups=bool(args.get("sync_live_groups", True)),
        )
    except archive.OwnerPlaneOnlyError as exc:
        res = {"success": False, "error": str(exc)}
    except Exception as exc:
        res = {"success": False, "error": f"Failed to list WhatsApp chats: {exc}"}
    return _json_out(res)


def _handle_read_history(args: dict[str, Any], **kwargs: Any) -> str:
    try:
        res = archive.read_history(
            chat_id=str(args.get("chat_id") or ""),
            chat_name=str(args.get("chat_name") or ""),
            before_ts=args.get("before_ts"),
            after_ts=args.get("after_ts"),
            limit=int(args.get("limit") or 50),
            backfill_pages=int(args.get("backfill_pages") or 0),
            import_export_path=str(args.get("import_export_path") or ""),
        )
    except archive.OwnerPlaneOnlyError as exc:
        res = {"success": False, "error": str(exc)}
    except Exception as exc:
        res = {"success": False, "error": f"Failed to read WhatsApp history: {exc}"}
    return _json_out(res)


def _handle_search_messages(args: dict[str, Any], **kwargs: Any) -> str:
    try:
        res = archive.search_messages(
            query=str(args.get("query") or ""),
            chat_id=str(args.get("chat_id") or ""),
            chat_name=str(args.get("chat_name") or ""),
            limit=int(args.get("limit") or 30),
        )
    except archive.OwnerPlaneOnlyError as exc:
        res = {"success": False, "error": str(exc)}
    except Exception as exc:
        res = {"success": False, "error": f"Failed to search WhatsApp archive: {exc}"}
    return _json_out(res)


def _handle_fetch_media(args: dict[str, Any], **kwargs: Any) -> str:
    try:
        res = archive.fetch_media(
            chat_id=str(args.get("chat_id") or ""),
            message_id=str(args.get("message_id") or ""),
        )
    except archive.OwnerPlaneOnlyError as exc:
        res = {"success": False, "error": str(exc)}
    except Exception as exc:
        res = {"success": False, "error": f"Failed to fetch WhatsApp media: {exc}"}
    return _json_out(res)


_LIST_CHATS_SCHEMA = {
    "name": "whatsapp_list_chats",
    "description": (
        "List WhatsApp groups and chats on the owner's linked account by name "
        "(owner-plane read only; works for any chat without allowlisting or enabling inbound triggers)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Optional case-insensitive substring filter on chat/group name or JID."},
            "limit": {"type": "integer", "description": "Max chats to return (1-200, default 50)."},
            "sync_live_groups": {"type": "boolean", "description": "Refresh participating group names from the live WhatsApp bridge first (default true)."},
        },
        "required": [],
    },
}

_READ_HISTORY_SCHEMA = {
    "name": "whatsapp_read_history",
    "description": (
        "Read paginated message history from a WhatsApp group or DM by name or chat_id "
        "from the local bridge SQLite archive. Set backfill_pages (1-5) to request older "
        "history pages on demand from the owner's primary phone. Never enables inbound triggering or sending."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "chat_name": {"type": "string", "description": "Human-readable group or contact name (e.g. 'muzikgasm')."},
            "chat_id": {"type": "string", "description": "Optional exact WhatsApp JID (e.g. '12345@g.us')."},
            "before_ts": {"type": "integer", "description": "Pagination cursor: return messages strictly before this Unix timestamp (seconds)."},
            "after_ts": {"type": "integer", "description": "Optional lower bound: return messages strictly after this Unix timestamp (seconds)."},
            "limit": {"type": "integer", "description": "Messages per page (1-100, default 50)."},
            "backfill_pages": {"type": "integer", "description": "Optional number of older history pages (0-5) to request on demand from the primary phone before reading."},
            "import_export_path": {"type": "string", "description": "Optional local path to an official WhatsApp Chat Export (.txt or .zip) to merge full deep history (e.g. pre-1-year messages) into the local archive before reading."},
        },
        "required": [],
    },
}

_SEARCH_MESSAGES_SCHEMA = {
    "name": "whatsapp_search_messages",
    "description": (
        "Full-text search across archived WhatsApp messages (either in one named group/DM or across all archived chats). "
        "Owner-plane read only."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search keywords or phrase."},
            "chat_name": {"type": "string", "description": "Optional group or contact name to scope the search."},
            "chat_id": {"type": "string", "description": "Optional exact WhatsApp JID to scope the search."},
            "limit": {"type": "integer", "description": "Max matching messages (1-50, default 30)."},
        },
        "required": ["query"],
    },
}

_FETCH_MEDIA_SCHEMA = {
    "name": "whatsapp_fetch_media",
    "description": (
        "Lazily download a specific archived WhatsApp media attachment (image, document, audio, video) "
        "by chat_id and message_id into the local profile cache."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "chat_id": {"type": "string", "description": "Exact WhatsApp JID of the chat."},
            "message_id": {"type": "string", "description": "Exact message_id from whatsapp_read_history or whatsapp_search_messages."},
        },
        "required": ["chat_id", "message_id"],
    },
}


def register(ctx) -> None:
    """Register owner-only WhatsApp archive read tools."""
    specs = (
        ("whatsapp_list_chats", _LIST_CHATS_SCHEMA, _handle_list_chats, "List owner WhatsApp chats and groups by name"),
        ("whatsapp_read_history", _READ_HISTORY_SCHEMA, _handle_read_history, "Read paginated WhatsApp chat history with optional phone backfill"),
        ("whatsapp_search_messages", _SEARCH_MESSAGES_SCHEMA, _handle_search_messages, "Full-text search archived WhatsApp messages"),
        ("whatsapp_fetch_media", _FETCH_MEDIA_SCHEMA, _handle_fetch_media, "Lazily download a specific archived WhatsApp media attachment"),
    )
    for name, schema, handler, desc in specs:
        try:
            ctx.register_tool(
                name=name,
                toolset=TOOLSET_NAME,
                schema=schema,
                handler=handler,
                check_fn=archive.whatsapp_archive_available,
                description=desc,
            )
        except Exception as exc:
            logger.warning("Failed to register %s: %s", name, exc)
