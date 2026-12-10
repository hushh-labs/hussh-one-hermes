# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
from hermes_cli.hussh_one_identity import (
    AUTO_MODE,
    SELECT_MODE,
    display_model_name,
    resolve_runtime_identity,
    selection_mode_from_override,
)
from hermes_cli.models import get_default_model_for_provider


def test_native_gemini_catalog_uses_current_hussh_default():
    # In Hermes v1.0+, the direct Google/Gemini provider lives in an optional
    # external plugin (left-core migration). When unloaded, identity falls back
    # to Hussh's current Gemini Flash default; when loaded, it follows the catalog.
    catalog_default = get_default_model_for_provider("gemini")
    assert (catalog_default or "gemini-3.7-flash") in {"gemini-3.7-flash", "gemini-3.8-flash"}


def test_missing_model_identity_names_the_model_that_would_actually_answer():
    """The label and the route must not be able to disagree.

    They were two independent literals, and they drifted: the catalog's first
    Gemini moved to 3.7 Flash while the display fallback still said 3.6, so a
    profile with nothing configured was labelled "Gemini 3.6 Flash" and routed
    to 3.7. Derived from the catalog now, and asserted against it here rather
    than against a second copy of the name.
    """
    catalog_default = get_default_model_for_provider("gemini")

    assert display_model_name(None) == display_model_name(catalog_default)
    assert display_model_name(None) == "Gemini 3.7 Flash"


def test_vertex_identity_includes_safe_route_and_explicit_selection():
    identity = resolve_runtime_identity(
        "claude-opus-4",
        provider="google-vertex-claude",
        selection_mode=SELECT_MODE,
    )

    assert identity.display_model == "Claude Opus 4.8"
    assert identity.route_label == "Vertex ADC"
    assert identity.mode_token == "[S]"
    assert identity.label == "Claude Opus 4.8 · Vertex ADC · [S]"


def test_automatic_vertex_escalation_remains_auto():
    identity = resolve_runtime_identity(
        "claude-opus-4-8",
        provider="google-vertex-claude",
        selection_mode=AUTO_MODE,
    )

    assert identity.mode_token == "[A]"
    assert identity.label.endswith("Vertex ADC · [A]")


def test_selection_provenance_ignores_legacy_or_automatic_overrides():
    assert selection_mode_from_override(None) == AUTO_MODE
    assert selection_mode_from_override({"model": "claude-opus-4"}) == AUTO_MODE
    assert selection_mode_from_override({"selection_mode": "select"}) == SELECT_MODE
