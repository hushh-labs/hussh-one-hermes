# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Bound the outgoing local request without changing the conversation or its tools."""

from __future__ import annotations

import json
import os

# An offline admission estimate, not a model-specific tokenizer. Charge three
# UTF-8 bytes per unit instead of the usual four, including JSON framing.
_BYTES_PER_UNIT = 3
_CLIPPED = "\n[tool output truncated for local context]"
_CAPS = ("max_output_tokens", "max_completion_tokens", "max_tokens")
_TRANSPORT = {"timeout", "extra_headers", "extra_query"}
_ENCODER = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))


class LocalContextError(ValueError):
    """The prompt cannot fit locally without losing instructions or tool structure."""


def _lower_limit(name: str, ceiling: int) -> int:
    try:
        configured = int(os.environ.get(name, ""))
    except ValueError:
        return ceiling
    return min(configured, ceiling) if configured > 0 else ceiling


def _cap_output(request: dict, ceiling: int) -> None:
    extra = request.get("extra_body")
    if extra is not None and not isinstance(extra, dict):
        raise LocalContextError("Local inference requires a JSON request body.")
    if extra:
        # OpenAI merges extra_body last. Do not let an override replace already
        # admitted history, or silently raise a smaller model-window limit.
        if "messages" in extra or "input" in extra:
            raise LocalContextError(
                "Supply local history directly, outside extra_body."
            )
        request["extra_body"] = extra = dict(extra)

    if "input" in request:
        alias = "max_output_tokens"
    elif "max_completion_tokens" in request or "max_completion_tokens" in (extra or {}):
        alias = "max_completion_tokens"
    else:
        alias = "max_tokens"
    for source in (request, extra or {}):
        for key in _CAPS:
            value = source.pop(key, None)
            if isinstance(value, str) and value.isdecimal() and len(value) <= 10:
                value = int(value)
            if type(value) is int and value > 0:
                ceiling = min(ceiling, value)
    request[alias] = ceiling


def _fits(body: dict, remaining: int) -> bool:
    try:
        for chunk in _ENCODER.iterencode(body):
            remaining -= len(chunk.encode("utf-8"))
            if remaining < 0:
                return False
    except (ValueError, TypeError, RecursionError) as exc:
        raise LocalContextError("Cannot measure local request safely.") from exc
    return True


def _clip(text: str, limit: int) -> str:
    # Slice before encoding so a huge tool result needs only bounded scratch.
    prefix = text[:limit].encode("utf-8", "replace")
    if len(text) <= limit and len(prefix) <= limit:
        return text
    if limit < len(_CLIPPED):
        raise LocalContextError("Local tool budget cannot fit a truncation notice.")
    return prefix[: limit - len(_CLIPPED)].decode("utf-8", "ignore") + _CLIPPED


def _tool_row(row, limit: int):
    if not isinstance(row, dict):
        return row
    if row.get("role") in ("tool", "function"):
        field = "content"
    elif row.get("type") in ("function_call_output", "custom_tool_call_output"):
        field = "output"
    else:
        return row
    content = row.get(field)
    if isinstance(content, str):
        return {**row, field: _clip(content, limit)}
    if isinstance(content, list):
        texts = [
            part
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        if texts:
            share = limit // len(texts)
            return {
                **row,
                field: [
                    {**part, "text": _clip(part["text"], share)}
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                    else part
                    for part in content
                ],
            }
    return row


def bound_local_request(kwargs: dict, *, background: bool) -> dict:
    """Limit local Chat Completions or Responses input and output before dispatch."""
    total = _lower_limit(
        "HUSSH_ONE_PUPPY_LOCAL_INPUT_TOKENS", 16384 if background else 28672
    )
    ceiling = 2048 if background else 4096
    tool = _lower_limit("HUSSH_ONE_PUPPY_LOCAL_TOOL_TOKENS", min(total, ceiling))
    request = dict(kwargs)
    _cap_output(request, ceiling)
    body = {key: value for key, value in request.items() if key not in _TRANSPORT}
    field = "input" if "input" in body else "messages"
    rows = body.get(field)
    # A deterministic per-result cap keeps normal prefixes stable. Reduce it
    # only under aggregate pressure. Never remove calls, IDs, or user messages.
    limit = tool * _BYTES_PER_UNIT
    while True:
        if isinstance(rows, (list, tuple)):
            body[field] = [_tool_row(row, limit) for row in rows]
        if _fits(body, total * _BYTES_PER_UNIT):
            return {**request, **body}
        if not isinstance(rows, (list, tuple)) or limit <= len(_CLIPPED):
            raise LocalContextError(
                "Local input budget exceeded. Compress history or reduce tools."
            )
        limit = max(len(_CLIPPED), limit // 2)
