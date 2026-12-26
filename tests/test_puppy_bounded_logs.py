# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Exercise daemon logs using synthetic files and pipes, never a running service."""

import io

from hermes_cli import stderr_timestamp


def test_gateway_rotates_an_oversized_existing_log_at_open(tmp_path, monkeypatch):
    monkeypatch.setattr(stderr_timestamp, "_LOG_MAX_BYTES", 128)
    path = tmp_path / "gateway.error.log"
    path.write_bytes(b"old" * 200 + b"tail")
    stderr_timestamp._copy_stderr_with_timestamps(io.BytesIO(b"after restart\n"), path)
    assert path.read_text(encoding="utf-8").endswith(" after restart\n")
    backup = tmp_path / "gateway.error.log.1"
    assert backup.read_bytes() == (b"old" * 200 + b"tail")[-128:]


def test_utf8_rotation_keeps_both_append_handles_current(tmp_path, monkeypatch):
    monkeypatch.setattr(stderr_timestamp, "_LOG_MAX_BYTES", 100)
    path = tmp_path / "gateway.error.log"
    backup = tmp_path / "gateway.error.log.1"
    with stderr_timestamp.open_bounded_log(path) as first, stderr_timestamp.open_bounded_log(path) as second:
        first.write("ä" * 50)
        second.write("second\n")
        first.write("first\n")
        assert path.read_text(encoding="utf-8") == "second\nfirst\n"
        assert backup.read_text(encoding="utf-8") == "ä" * 50
        second.write("z" * 99)
        assert backup.read_text(encoding="utf-8") == "second\nfirst\n"
        assert path.read_text(encoding="utf-8") == "z" * 99
    assert not (tmp_path / "gateway.error.log.2").exists()


def test_mcp_tee_bounds_unterminated_lines_and_retains_raw_tail(tmp_path, monkeypatch):
    from tools.mcp.transport import _StderrTee

    monkeypatch.setattr(stderr_timestamp, "_LOG_MAX_BYTES", 100_000)
    path = tmp_path / "mcp-stderr.log"
    data = b"a" * 280_000 + b"last diagnostic"
    with stderr_timestamp.open_bounded_log(path) as handle:
        tee = _StderrTee(handle)
        with io.BufferedWriter(tee.sink) as stream:
            stream.write(data)
        tail = tee.close(timeout=5)
        assert tail == data[-tee._TAIL_BYTES:].decode()
    assert 0 < path.stat().st_size <= 100_000
    assert 0 < (tmp_path / "mcp-stderr.log.1").stat().st_size <= 100_000
    assert path.read_text(encoding="utf-8").endswith("last diagnostic\n")


def test_gateway_keeps_draining_if_the_sink_cannot_open(tmp_path):
    stream = io.BytesIO(b"diagnostic" * 100_000)
    stderr_timestamp._copy_stderr_with_timestamps(stream, tmp_path)
    assert stream.read() == b""


def test_screen_pump_keeps_utf8_across_read_boundaries(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    monkeypatch.setattr(stderr_timestamp, "_LOG_CHUNK_BYTES", 4)
    data = io.BytesIO("abcädef".encode())
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=data))
    path = tmp_path / "hussh-one-gateway.error.log"
    assert stderr_timestamp.main(["--stdin", "--error-log", str(path)]) == 0
    output = path.read_text(encoding="utf-8")
    assert " abc\n" in output and output.endswith(" ädef\n")
