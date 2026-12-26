---
title: "Hussh One Pkm Vault Operations — Inspect, unlock, and operate the Hussh One local PKM vault"
sidebar_label: "Hussh One Pkm Vault Operations"
description: "Inspect, unlock, and operate the Hussh One local PKM vault"
---

{/* This page is auto-generated from the skill's SKILL.md by website/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. */}

# Hussh One Pkm Vault Operations

Inspect, unlock, and operate the Hussh One local PKM vault.

## Skill metadata

| | |
|---|---|
| Source | Bundled (installed by default) |
| Path | `skills/mcp/hussh-one-pkm-vault-operations` |
| Version | `1.0.0` |
| Author | Hussh |
| License | Apache-2.0 |
| Platforms | macos |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Hussh One PKM Vault Operations

Use this skill when inspecting, unlocking, diagnosing, or operating the Hussh One Personal Knowledge Model (PKM) local vault bridge (`hermes_cli/hussh_one_pkm`) and native Desktop/TUI adapter.

## Overview & Local Custody

The Hussh One PKM bridge links a local Hermes profile to a Hussh account. A profile can hold one link for each of production, stage, UAT and dev; `/hussh-one env` lists them and switches between them.
- **Storage Path:** `~/.hermes/hussh-one/environments/<environment>/`. A link made before environments were kept apart stays in `~/.hermes/hussh-one/`. In code, use `active_slot(get_hermes_home()).state_dir`.
- **Local Envelope:** `vault-envelope.json` (encrypted vault key sealed via macOS Keychain, AES-256-GCM)
- **Lock State:** `vault-lock-state.json` (`{"locked": false, "reason": "vault_enrolled", ...}`)
- **Identity:** `identity.json` (`account_email`, `device_id`, `profile_id`, `environment`)
- **Replica:** `pkm-replica/domains/` (local JSON snapshot files: `developer.json`, `financial.json`, `food.json`, `identity.json`, `location.json`, `travel.json`)
- **Trusted Device Detection & Push Sync:** This Hermes node is registered as an active trusted device (`custody_mode: trusted_device_until_lock_or_revoke`). Inbound event notifications trigger `sync_encrypted_replica()` immediately to pull incremental ciphertext deltas without polling lag.

### Model-Safe Status Inspection

Use `/hussh-one status` for connection, enrollment, lock, and replica-cursor
status. Do not inspect identity, envelope, lock-state, or replica files with
generic file or terminal tools. Those files are a custody boundary, not model
context.

## Python Inspection & Diagnostics

To programmatically query identity and vault status in Python (always use `.venv/bin/python3` when running shell commands to ensure `httpx` and dependencies are imported):

```python
from hermes_cli.hussh_one_pkm.bridge import HusshVaultBridge

bridge = HusshVaultBridge()

# Query identity registration
identity = bridge.identity_status()
# {'connected': True, 'connection_state': 'connected', 'device_id': '...', 'account_email': '...', ...}

# Query vault lock and custody status
status = bridge.vault_status()
# {'connected': True, 'enrolled': True, 'unlocked': True, 'profile_locked': False, 'custody_mode': 'trusted_device_until_lock_or_revoke', ...}
```

## Reading PKM Information

Use the native `read_my_pkm` tool only:

1. Call `list_domains` when the domain is unknown.
2. Call `read` with the narrowest useful domain and relative `scope_path`.
3. Treat the returned `value` as an authorized, decrypted, memory-only
   projection for the current response.

The stored representation is always an AES-256-GCM ciphertext envelope. Never
call private helpers such as `_snapshot()` or `_decrypt_domain()`, never read or
decrypt replica files directly, and never use an offline/503 condition to bypass
the native read boundary. A service failure remains a failure until the
authorized read path is available.

Never describe the decrypted projection as “the JSON stored in the vault.”
Never merge plaintext with `[VAULT_*]`, `[VAULT_ENCRYPTED]`, or similar
sentinels. Those strings are invalid PKM values, not encryption.

### Pitfalls & Scope Rules
- **Python Execution:** Always invoke `.venv/bin/python3` when running shell commands to execute scripts that import `httpx`, `hermes_cli`, or project tools. Standard system `python3` lacks virtualenv dependencies.
- **CloudStorage / Virtual Mount Hard Links (`os.link`):** On macOS Google Drive / CloudStorage virtual mounts (`/Users/.../Library/CloudStorage/GoogleDrive-*`), `os.link` throws `OSError` (operation not supported). File operations falling back to `shutil.move` / `os.rename` prevent hard-link failures on cloud-mounted trees.
- **Path Resolution across Symlinked Cloud Drives:** `root.resolve(strict=True)` on macOS CloudStorage paths resolves through `/Library/CloudStorage` symlinks to `/Volumes/...`. Ensure path validation compares against both `root` and `root.resolve(strict=True)` to avoid `relative_to` `ValueError` path mismatch exceptions.
- **Scope Paths vs Scope Strings & Character Restrictions:** `client.read(domain='financial', scope_path='...')` expects relative dictionary key paths (e.g., `'profile'`, `'portfolio.holdings'`). Scope paths are strictly validated by `^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*){0,15}$`. Hyphens or special characters in dictionary keys (e.g., `hushh-labs` or `Almari-app`) will cause `The requested PKM scope path is invalid.` Sanitize nested dictionary keys to snake_case (`[a-z0-9_]`) or query the parent scope path.
- **Size Limits on Reads:** Native reads enforce maximum leaf (500) and JSON byte (65,536 bytes) limits. If a read is too broad, request narrower sub-paths. Never bypass the limit with private decryption helpers.
- **Automatic Replica Snapshot Caching:** Whenever `client.read()` or `client._snapshot()` executes, the fetched encrypted snapshot is automatically saved to local replica storage under `~/.hermes/hussh-one/pkm-replica/domains/<domain>.json`.
- **Local CloudStorage Google Drive Mounts & Source Library Steward:** Local Google Drive accounts mounted on macOS live under `~/Library/CloudStorage/GoogleDrive-*`. The Source Library Steward (`ask_source_library_steward` / `hussh_one_sources` toolset) manages these mounted roots via `from hermes_cli.hussh_one_source_library.service import SourceLibraryService; svc = SourceLibraryService(bridge=bridge)` (`bind_mounted_root`, `list_sources`, `sync_status`). File operation proposals (`hussh_one_source_propose_file_operation`) are revision-pinned and require fresh owner approval, guaranteeing zero information loss.
- **macOS Keychain OSStatus -34018 Fallback:** Non-bundled CLI/Python processes lack Data Protection Keychain entitlements (`kSecUseDataProtectionKeychain`). `MacOSKeychain` in `hermes_cli/hussh_one_pkm/keychain.py` falls back to standard generic password Keychain operations (`up_<account>`) when `-34018` is returned.

## Local `/hussh-one` Commands

| Command | Description |
| --- | --- |
| `/hussh-one status` | Shows verified email, device ID, enrollment status, lock state, and replica cursor |
| `/hussh-one connect` | Opens browser approval for device registration (never pass email in chat) |
| `/hussh-one enroll` | Resumes local vault custody ceremony (passkey or protected passphrase) |
| `/hussh-one unlock` | Opens the Keychain-bound envelope into process memory |
| `/hussh-one lock` | Clears unwrapped vault keys and action capabilities from process memory |
| `/hussh-one disconnect` | Revokes server-side device and purges local profile & Keychain custody |

## Native Write Connector & Mutations (`PkmClient`)

- **Contract:** PKM v6.0.0
- **Flow:** Proposal $\rightarrow$ Fresh User Approval $\rightarrow$ Commit $\rightarrow$ Replica Sync.
- **Safety:** Hard-blocks structural keys and external metadata leaks, verifies source revision, and marks overlapping continuous encrypted exports for automatic refresh.

Use `save_to_pkm` for model-initiated writes. It holds the proposal in memory,
shows a safe mutation summary, requires fresh owner approval, rechecks the
source revision, encrypts locally, and commits through the canonical API. Do
not invoke `PkmClient.commit()` from model-authored terminal code.

### Domain & Scope Path Rules
- **Domain:** Lowercase ASCII (`^[a-z][a-z0-9_]{0,63}$`), e.g. `developer`, `financial`.
- **Scope Path:** Dotted lowercase ASCII (`^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*){0,15}$`), e.g. `attr.developer.infrastructure`. Every leaf path in `merge_patch` must remain inside the reviewed scope path.
- **Hussh Consent Integration:** Committed PKM domains auto-register in `mcp__hushh_consent__search_user_scopes` (e.g. `attr.developer.attr.*`).

### Mandatory PKM Storage Confirmation Protocol

Whenever storing, updating, or committing information to the PKM vault, the agent MUST provide a structured confirmation breakdown before or during commit:
1. **Target Domain & Scope Path:** (e.g., `identity` -> `attr.identity.profile.residential_address`)
2. **Attribute Names and Safe Preview:** Show the reviewed field names and only
   the minimum masked values needed for informed approval. Do not call this an
   exact stored JSON representation.
3. **Source Provenance:** Verifiable origin handle (e.g., Gmail thread/message ID, OneDrive document path, direct user confirmation).
4. **Downstream Form Mapping Impact:** How the stored data maps into KYC/KYB schemas (Gusto, Stripe, Mercury, FinCEN BOIR).
5. **Interactive Confirmation Gate:** Never finalize PKM mutations without explicit owner consent and legibility over what is written.

The confirmation is a decrypted in-memory preview. After approval, the durable
vault and replica contain ciphertext only.

## Reference
- KYC/KYB & cross-form onboarding automation reference (Gusto, Stripe, Mercury, FinCEN BOIR): `references/kyc-kyb-cross-form-automation.md`.
- Google Drive & CloudStorage mount technical pitfalls: `references/google-drive-cloudstorage-pitfalls.md`.
- Local bridge diagnostic & inspection guide: `references/local-bridge-inspection.md`.
- Detailed architecture and local custody specs: `docs/hussh-one/features/trusted-device-pkm.md`.
