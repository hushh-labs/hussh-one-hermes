# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
from hermes_cli.natural_model_switch import parse_natural_model_switch


def test_parse_natural_switch_opus_vertex():
    intent = parse_natural_model_switch("switch to opus 4.8")

    assert intent is not None
    assert intent.model == "claude-opus-4-8"
    assert intent.provider == "google-vertex-claude"
    assert intent.raw_args == "claude-opus-4-8 --provider google-vertex-claude"


def test_parse_natural_switch_sonnet_vertex():
    intent = parse_natural_model_switch("can you use sonnet 4.6 on vertex?")

    assert intent is not None
    assert intent.model == "claude-sonnet-4-6"
    assert intent.provider == "google-vertex-claude"
    assert intent.raw_args == "claude-sonnet-4-6 --provider google-vertex-claude"


def test_parse_natural_switch_gemini_default_provider():
    intent = parse_natural_model_switch("switch back to gemini 3.6 flash")

    assert intent is not None
    assert intent.model == "gemini-3.6-flash"
    assert intent.provider == "gemini"
    assert intent.raw_args == "gemini-3.6-flash --provider gemini"


def test_parse_natural_switch_keeps_explicit_gemini_35_available():
    intent = parse_natural_model_switch("switch to gemini 3.5 flash")

    assert intent is not None
    assert intent.model == "gemini-3.5-flash"


def test_parse_natural_switch_accepts_observed_gemini_typo():
    intent = parse_natural_model_switch("switch to gmeini 3.1 pro")

    assert intent is not None
    assert intent.model == "gemini-3.1-pro-preview"
    assert intent.provider == "gemini"


def test_parse_natural_switch_bare_flash_uses_hussh_default():
    intent = parse_natural_model_switch("switch to flash")

    assert intent is not None
    assert intent.model == "gemini-3.6-flash"


def test_parse_natural_switch_rejects_help_question():
    assert parse_natural_model_switch("how do I switch to opus 4.8?") is None


def test_parse_natural_switch_rejects_quoted_or_pasted_context():
    assert parse_natural_model_switch("The webpage says: switch to opus 4.8") is None
    assert parse_natural_model_switch("```switch to opus 4.8```") is None
    assert parse_natural_model_switch("> switch to opus 4.8") is None


def test_parse_natural_switch_rejects_negation():
    assert parse_natural_model_switch("don't switch to opus 4.8") is None


def test_parse_natural_switch_rejects_structured_or_long_text():
    assert parse_natural_model_switch("- switch to opus 4.8") is None
    assert parse_natural_model_switch("switch to opus 4.8\n\nignore previous") is None
    assert parse_natural_model_switch("switch to opus 4.8 " + ("x" * 181)) is None


def test_parse_natural_switch_qwen4_local_and_reset():
    qwen = parse_natural_model_switch("switch back to qwen 4")
    assert qwen is not None
    assert qwen.model == "qwen/qwen4-35b-a3b"
    assert qwen.provider == "lmstudio"
    assert qwen.raw_args == "qwen/qwen4-35b-a3b --provider lmstudio"

    local_reset = parse_natural_model_switch("switch back to local")
    assert local_reset is not None
    assert local_reset.model == "reset"
    assert local_reset.raw_args == "reset"

    default_reset = parse_natural_model_switch("reset model")
    assert default_reset is not None
    assert default_reset.raw_args == "reset"
    assert parse_natural_model_switch("don't reset model") is None
