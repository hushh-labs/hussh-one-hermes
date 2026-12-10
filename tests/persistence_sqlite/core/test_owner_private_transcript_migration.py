# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""One-time state_meta migration redacts legacy owner-private and pseudo-vault payloads."""

from __future__ import annotations

import json
import sqlite3

from agent.sensitive_transcript import SENSITIVE_CONTENT_SENTINEL
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.sqlite._schema import _OWNER_PRIVATE_REDACTION_MARKER
from persistence.sqlite._schema_ddl import SCHEMA_VERSION
from persistence_assembly import open_persistence, profile_scope, store_location
from tests.fixtures.storage_read import transcript_rows


def _simulate_pre_redaction_store(db_path):
    """Remove the one-time state_meta marker to simulate a store created before migration."""
    conn = sqlite3.connect(db_path)
    conn.execute(
        "DELETE FROM state_meta WHERE key = ?",
        (_OWNER_PRIVATE_REDACTION_MARKER,),
    )
    conn.commit()
    conn.close()


def _read_redaction_marker(db_path):
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT value FROM state_meta WHERE key = ?",
            (_OWNER_PRIVATE_REDACTION_MARKER,),
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _read_schema_version(db_path):
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT version FROM schema_version").fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def test_one_time_marker_redacts_legacy_private_tool_turn_and_preserves_ordinary_rows(tmp_path):
    scope = profile_scope(home=tmp_path)
    db_path = store_location(scope)
    canary = "PKM_V27_PRIVATE_CANARY_MUST_BE_PURGED"
    ordinary = "ordinary transcript content remains intact"

    handle = open_persistence(scope)
    try:
        handle.sessions.create(NewSession(session_id="legacy-private", source="test", model="test-model"))
        handle.sessions.create(NewSession(session_id="ordinary", source="test", model="test-model"))
        handle.messages.append_batch(
            "legacy-private",
            [
                NewMessage.from_live({"role": "user", "content": "Read my profile."}),
                NewMessage.from_live(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "legacy-read",
                                "type": "function",
                                "function": {
                                    "name": "read_my_pkm",
                                    "arguments": json.dumps({"scope_path": canary}),
                                },
                            }
                        ],
                    }
                ),
                NewMessage.from_live(
                    {
                        "role": "tool",
                        "tool_name": "read_my_pkm",
                        "tool_call_id": "legacy-read",
                        "content": json.dumps({"value": canary}),
                    }
                ),
                NewMessage.from_live({"role": "assistant", "content": f"Private answer: {canary}"}),
            ],
        )
        handle.messages.append("ordinary", NewMessage.from_live({"role": "assistant", "content": ordinary}))
    finally:
        handle.close()

    assert _read_redaction_marker(db_path) == "1"
    _simulate_pre_redaction_store(db_path)
    assert _read_redaction_marker(db_path) is None

    migrated = open_persistence(scope)
    try:
        private_rows = transcript_rows(migrated, "legacy-private")
        ordinary_rows = transcript_rows(migrated, "ordinary")
        assert _read_schema_version(db_path) == SCHEMA_VERSION
        assert canary not in json.dumps(private_rows, default=str)
        assert any(row["content"] == SENSITIVE_CONTENT_SENTINEL for row in private_rows)
        assert any(row["content"] == ordinary for row in ordinary_rows)
    finally:
        migrated.close()

    assert _read_redaction_marker(db_path) == "1"
    for path in db_path.parent.glob(f"{db_path.name}*"):
        assert canary.encode() not in path.read_bytes()


def test_one_time_marker_redacts_non_user_placeholders_but_preserves_user_discussion(tmp_path):
    scope = profile_scope(home=tmp_path)
    db_path = store_location(scope)

    handle = open_persistence(scope)
    try:
        handle.sessions.create(NewSession(session_id="legacy-placeholder", source="test", model="test-model"))
        handle.messages.append_batch(
            "legacy-placeholder",
            [
                NewMessage.from_live({"role": "assistant", "content": '{"tax_id":"[VAULT_ENCRYPTED]"}'}),
                NewMessage.from_live(
                    {"role": "tool", "content": '{"bank_account":"[VAULT_ENCRYPTED]"}', "tool_name": "terminal"}
                ),
                NewMessage.from_live({"role": "user", "content": "Why did the tool show [VAULT_ENCRYPTED]?"}),
                NewMessage.from_live(
                    {
                        "role": "assistant",
                        "content": "A master password discussion without vault output remains ordinary text.",
                    }
                ),
            ],
        )
    finally:
        handle.close()

    _simulate_pre_redaction_store(db_path)

    migrated = open_persistence(scope)
    try:
        contents = [row["content"] for row in transcript_rows(migrated, "legacy-placeholder")]
    finally:
        migrated.close()

    assert _read_redaction_marker(db_path) == "1"
    assert contents.count(SENSITIVE_CONTENT_SENTINEL) == 2
    assert "Why did the tool show [VAULT_ENCRYPTED]?" in contents
    assert any("master password discussion" in content for content in contents)
    assert all(
        "[VAULT_ENCRYPTED]" not in content
        for content in contents
        if not content.startswith("Why did the tool show")
    )
