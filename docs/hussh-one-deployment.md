# Hussh One Deployment

Use this flow for a fresh machine that should run the Hussh One variant by default.

```bash
git clone https://github.com/hushh-labs/hussh-one-hermes.git
cd hussh-one-hermes
git remote add upstream https://github.com/NousResearch/hermes-agent.git

scripts/hussh-one-bootstrap.sh --manager auto --start
scripts/hussh-one-doctor.sh --require-services
```

The bootstrap creates or updates `.venv`, installs Hermes dependencies, builds the TUI/dashboard assets when Node is available, sets the Hussh One config defaults, checks Google Application Default Credentials without printing tokens, and reports whether WhatsApp pairing is still needed on this machine.

## Supervisor Policy

`scripts/hussh-one-supervisor.sh` owns dashboard and gateway lifecycle through one manager:

- macOS: `launchd`
- Linux host: user `systemd`
- s6/container: existing container supervisor services when present
- fallback: `screen`

The dashboard service runs `hermes dashboard --tui --no-open` on `127.0.0.1:9119`. The gateway/WhatsApp bridge keeps its health endpoint on `127.0.0.1:8473/health`. The supervisor refuses mixed screen/service-manager state unless `--clean-conflicts` is passed.

The launchd dashboard watchdog owns that one dashboard child. Its memory cap is
an **idle-only sustained safety limit**: it waits 15 minutes before restarting
an over-limit idle tree and never terminates a tree containing an embedded TUI.
This prevents an active chat from being dropped as a browser WebSocket `1006`.
If the dashboard remains over the cap after the user leaves chat, the watchdog
restarts it cleanly; do not add a second dashboard launcher to work around it.

## Daily Commands

```bash
scripts/hussh-one-supervisor.sh status
scripts/hussh-one-supervisor.sh restart
scripts/hussh-one-doctor.sh --require-services
scripts/hussh-one-guard.sh
```

Before merging official Hermes updates:

```bash
git fetch upstream main --tags
git switch main
git branch "backup/hussh-one-before-upstream-$(date +%Y%m%d-%H%M%S)"
git switch -c "sync/upstream-$(date +%Y%m%d)"
git merge --no-ff upstream/main
scripts/hussh-one-guard.sh
```

Do not restart from this branch. Run the Vertex smoke, merge the verified sync
branch into `main`, then restart. The complete conflict and rollback procedure
is in [Upstream maintenance](./hussh-one-upstream-maintenance.md).

Keep secrets in `$HERMES_HOME/.env` or your shell. `.env.example` only documents non-secret Vertex selectors such as `GOOGLE_CLOUD_PROJECT`, `GCP_PROJECT`, and `GOOGLE_CLOUD_LOCATION`.

## VS Code Copilot BYOK (optional, recommended for coding machines)

One command wires official VS Code Copilot Chat to Vertex via ADC — no Google
or Vertex API key is required. Bootstrap leaves it off unless you add `--copilot`:

```bash
scripts/hussh-one-copilot-setup.sh --start          # + --launchd on macOS for KeepAlive
```

This installs the LiteLLM passthrough proxy (`:8643`), the auth shim Copilot
actually points at (`:8644`), and writes `chatLanguageModels.json` with the
**live-probed** context windows (all Vertex Claudes: 1M in / 128k out natively;
gemini-3.5-flash: 1,048,576 in / 65,536 out). Copilot's rolling-window and
summarization heuristics key off these values, so keep them accurate — details
and the probe method in `scripts/copilot-byok/README.md`. Multi-region Gemini
fallback pools make parallel Copilot agent chats 429-proof.

The installer does generate and place a local bearer key in VS Code's endpoint
configuration. That key authenticates VS Code to the loopback-only auth shim;
it is **not** a Google/Vertex credential. The shim and proxy use ADC for every
request sent onward to Vertex.

The same `chatLanguageModels.json` file can expose local LM Studio models to
Copilot Chat. The installer detects loopback LM Studio entries and sets
`apiType: "responses"`, resolving model requests to
`http://127.0.0.1:1234/v1/responses`; when no local entry exists it adds a
discovery provider at that base URL. This keeps Hermes and Copilot on the same
Responses API path without imposing a model or concurrency limit.

Once a local provider exists, the managed `VS Code LM Studio Model Sync`
no-agent job refreshes both supported VS Code profiles every 15 minutes from
LM Studio's metadata catalog. A missing or stopped LM Studio server is treated
as a skipped metadata refresh; no prompt is sent and no configured model is
removed during that outage. Reload VS Code after a refresh to display newly
discovered entries. Once the catalog is materialized, the provider keeps an
explicit model array and full `/v1/responses` URLs so VS Code uses the synced
entries directly.

---

## Developer Onboarding & Multi-Agent Integration Reference

To ensure that other developers and automated agents (such as Salesforce or MuleSoft integrations) can configure and query Gemini models (`gemini-3.5-flash` / `gemini-2.5-flash`) out-of-the-box, developers must understand the boundary and endpoint routing for Google's dual-platform architecture:

### 1. Developer Platform (Google AI Studio)
*   **Platform / Provider:** `gemini`
*   **Model ID:** `gemini-3.5-flash` (or `gemini-1.5-flash`)
*   **Canonical Endpoint Base URL:** `https://generativelanguage.googleapis.com/v1beta`
*   **Authentication:** Single, static API key (`AIzaSy...`). Passed as the query parameter `?key=...` or in request headers.
*   **Best For:** Fast local prototyping, standalone agent scripts, and lightweight third-party connectors.

### 2. Enterprise Cloud Platform (Google Cloud Vertex AI)
*   **Platform / Provider:** `google-vertex` (Gemini) / `google-vertex-claude` (Claude)
*   **Model ID:** `publishers/google/models/gemini-3.5-flash`
*   **Canonical Endpoint Base URL:**
    `https://{region}-aiplatform.googleapis.com/v1/projects/{project_id}/locations/{region}/publishers/google`
*   **Authentication:** GCP OAuth 2.0 Bearer tokens generated dynamically via **Application Default Credentials (ADC)** or GCP Service Account JSON keys.
*   **Best For:** Enterprise-grade security, production deployment pipelines, corporate auditing, VPC network constraints, and robust multi-agent platforms.

### 3. Local / Offline Mode (LM Studio)

LM Studio is a first-class Hermes provider. It is an **opt-in per-profile**
choice: Hussh One never assumes that another user's `localhost:1234` exists,
and re-running bootstrap preserves an explicitly selected provider and model.

Start LM Studio's local server, then use the native model picker:

```bash
hermes model
# Select "LM Studio"
# Keep http://127.0.0.1:1234/v1 (or enter the profile's remote endpoint)
# Select one of the live-discovered chat models
```

The picker queries LM Studio's native `/api/v1/models` endpoint, so the
dropdown always reflects the models actually available to that profile. No
static Hussh model list or provider-specific core tool is required. Use a
tool-trained model for agent work; Qwen, Llama, Mistral, and Hermes-family
models generally provide the most reliable tool calling.

For resilience, configure a credentialed cloud provider as a normal Hermes
fallback rather than making a local endpoint global to every profile:

```yaml
model:
  provider: lmstudio
  default: qwen/qwen3.6-27b # replace with a model returned by your LM Studio server
  base_url: http://127.0.0.1:1234/v1

fallback_providers:
  - provider: gemini
    model: gemini-3.6-flash
```

`LM_API_KEY` is needed only when the LM Studio server enables bearer
authentication. Keep it in the active profile's mode-`0600` `.env`; all model
selection, endpoints, and fallback behavior belong in `config.yaml`.

---

## 🔗 Wiki Links Best Practices & Gating Rules

When communicating with users, developers, and third parties over public messaging interfaces (like WhatsApp groups or Slack), we must adhere to the **Sovereign Privacy by Omission** ruleset:

1. **Contextual Alignment:** Any wiki links or referenced documentation provided must align directly with the user's semantic query or conversation topic (e.g., if explaining the core platform, reference PCHP; if explaining the brand, refer to Naming Standards).
2. **Public-Only Links:** Under no circumstances should private wiki files or internal markdown repository file-system targets (like `.md` file paths) be given out. Only share clean, public reader URLs.
3. **No File Extensions:** Always strip `.md` file extensions from any public link before sending. Format clean URLs using the base reader: e.g. `https://wiki.hushh.ai/wiki/products/hushh-card` instead of raw `.md` paths.
4. **Pessimistic Verification:** Always assume a link could be broken or mis-mapped. Programmatically check file locations and mapping files before outputting documentation.

---

## 🚀 Onboarding Evolution (June 2026)

The **🤫 Hussh One** onboarding setup integrates our dual-process memory structures and isolated environments to ensure other developers and agents can be onboarded seamlessly:

1. **Environmental Separation:** The deployment is governed by the `HERMES_PROFILE` environment variable (e.g., `kushal`). All databases, profiles, and transient states are stored strictly under `~/.hermes/profiles/$HERMES_PROFILE/` to guarantee absolute sandbox isolation.
2. **Layered recovery:** launchd owns process restart, the deterministic self-healing doctor checks service ownership hourly, and the separate LM Studio watchdog checks model inventory hourly without inference. The performance reaper also runs hourly as a no-agent script. Only the doctor can issue a bounded service kickstart; the LM Studio check is alert-only and does not restart services or wake the agent.
3. **Capsule Sandboxing:** When deploying group sandboxes (like `one-team` or `three-musketeers`), ensure the isolated capsule memory rules (`skip_global_memory: true`, `skip_global_user_profile: true`, `block_outbound_send: true`) are verified under `/capsules/` configurations inside `config.yaml` to ensure no data leaks.
