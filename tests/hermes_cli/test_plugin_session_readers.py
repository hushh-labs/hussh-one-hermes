# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Plugin readers expose neither session identifiers nor writable training records."""
from contextvars import Context

from gateway.session_context import session_is_restricted
from hermes_cli.hussh_one_routing import playbook


def test_restrictions_are_task_local_and_independent(tmp_path):
    from gateway.outbound.send import reset_outbound_send_lock, set_outbound_send_lock
    from tools.memory_tool import reset_memory_dir_override, set_memory_dir_override

    for bind, reset, value in (
        (set_outbound_send_lock, reset_outbound_send_lock, "one-chat"),
        (set_memory_dir_override, reset_memory_dir_override, tmp_path),
    ):
        token = bind(value)
        try:
            assert session_is_restricted() is True
            assert Context().run(session_is_restricted) is False
        finally:
            reset(token)
        assert session_is_restricted() is False


def test_tactics_exclude_retired_records_and_model_slug_collisions(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    model = "local/model"
    suite = "replay"
    book = playbook.Playbook(model=model, suite=suite)
    book.bullets = [
        playbook.Bullet(text="Use the active instruction.", case_id="one", suite=suite),
        playbook.Bullet(text="Retired instruction.", case_id="two", suite=suite, retired=True),
    ]
    playbook.save(book)
    assert playbook.active_tactics(model, suite) == ("Use the active instruction.",)
    assert playbook.active_tactics("local_model", suite) == ()
    assert playbook.active_tactics(model, "../replay") == ()
    assert playbook.active_tactics("..", suite) == ()
    assert playbook.active_tactics(model, "file_edit") == ()
