# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Google Vertex AI Claude provider profile."""

import os
from pathlib import Path

from providers import register_provider
from providers.base import ProviderProfile


def _account_status() -> dict[str, object]:
    """Report local ADC configuration without loading keys, refreshing tokens or querying metadata."""
    explicit = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if explicit:
        path = Path(explicit)
    else:
        config = os.environ.get("CLOUDSDK_CONFIG")
        root = Path(os.environ["APPDATA"]) if os.name == "nt" and "APPDATA" in os.environ else Path.home() / ".config"
        directory = Path(config) if config else root / "gcloud"
        path = directory / "application_default_credentials.json"
    return {
        "logged_in": path.is_file() and os.access(path, os.R_OK),
        "source": "gcp_sdk",
        "source_label": "Local Application Default Credentials",
    }


class GoogleVertexClaudeProfile(ProviderProfile):
    """Vertex Claude uses Google's SDK credential chain, not a REST model API."""

    def fetch_models(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 8.0,
    ) -> list[str] | None:
        """Vertex Claude has no OpenAI-style /models endpoint."""
        return None


google_vertex_claude = GoogleVertexClaudeProfile(
    name="google-vertex-claude",
    aliases=("vertex-claude", "gcp-claude", "google-claude"),
    api_mode="anthropic_messages",
    display_name="Google Vertex AI Claude",
    description="Google Vertex AI Claude via Application Default Credentials.",
    signup_url="https://cloud.google.com/vertex-ai/generative-ai/docs/partner-models/claude/use-claude",
    env_vars=(),  # SDK credentials, like Vertex. Project and region are routing metadata.
    base_url="https://aiplatform.googleapis.com",
    auth_type="gcp_sdk",
    account_card={"cli_command": "gcloud auth application-default login"},
    account_status=_account_status,
    supports_health_check=False,
    supports_model_listing=False,
    default_aux_model="claude-sonnet-4-6",
    static_models=(
        "claude-fable-5",
        "claude-sonnet-5",
        "claude-opus-4-8",
        "claude-sonnet-4-6",
        "claude-haiku-4-5",
    ),
    fallback_models=(
        "claude-fable-5",
        "claude-sonnet-5",
        "claude-opus-4-8",
        "claude-sonnet-4-6",
        "claude-haiku-4-5",
    ),
)

register_provider(google_vertex_claude)
