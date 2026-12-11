# Feature — WhatsApp Containers, Inbound Triggers, and Owner Archive

## Architecture: Four Orthogonal Controls

`hussh 🤫 One` separates WhatsApp authority into four independent boundaries so reading any group or direct message never weakens inbound security or requires manual JID allowlists:

1. **Owner-Initiated Read (`owner_read`):** Always available on demand in trusted owner sessions (TUI, dashboard, desktop, owner self-chat) via the self-contained `hussh-whatsapp-archive` plugin (`whatsapp_list_chats`, `whatsapp_read_history`, `whatsapp_search_messages`, `whatsapp_fetch_media`).
2. **Inbound Autonomous Triggering (`inbound_trigger` + `trigger_condition`):** Simple boolean gate (default `false` outside owner self-chat) paired with an explicit trigger condition (`who`: `owner_only` or `members`, wake handles such as `@One` / `@OneTeam`, `@none` mute opt-out, and anti-DOS rate limit).
3. **Execution Isolation (`whatsapp.containers`, formerly `whatsapp.capsules`):** Sandboxed group containers with isolated memory, zero owner context, read-only public tools, outbound-send lock to that chat only, and structural exclusion from `hussh_whatsapp_archive`. Legacy `whatsapp.capsules` configs remain fully supported as a read-compatible alias.
4. **Outbound Sending (`outbound_send`):** Independently gated through the Python delivery boundary (`ensure_single_whatsapp_header`). Reading a chat never authorizes sending to it.

## OS-Independent Persistent Bridge Archive

- **No OS/Desktop-app dependency:** The Baileys bridge maintains its own profile-scoped, mode-`0600` WAL SQLite + FTS5 archive (`$HERMES_HOME/whatsapp/history.db`) using Node's built-in `node:sqlite`.
- **Passive archiving before trigger gates:** Non-status messages and chat/group metadata are archived passively without invoking the model or downloading media in bulk.
- **Safe history sync lifecycle:** Fresh pairings perform one latched Desktop-class full-history bootstrap (unlocking Android's maximum 3-year / 1,095-day companion history window + group history, automatically disabled on completion or on a 408 timeout circuit breaker so reconnects never flap). Already-paired devices pull older pages on demand per chat via Baileys' native `fetchMessageHistory` (`backfill_pages` on `whatsapp_read_history`), with `--resync-history` / `WHATSAPP_RESYNC_HISTORY=1` available for an explicit one-time full resync.
- **Full Day-1 archive import (beyond WhatsApp's 3-year companion wall):** Because WhatsApp primary phones cap linked companion devices at 3 years (1,095 days), `hermes whatsapp import` merges older history permanently and non-destructively into `history.db` with exact `key_id` deduplication:
  - **All chats back to Day 1:** `hermes whatsapp import /path/to/msgstore.db.crypt15` (prompts locally via hidden stdin for your 64-digit Android E2EE backup key, decrypts in memory with AES-256-GCM, never persists or logs the key, and merges both modern `message`/`chat`/`jid` and legacy `messages` Android schemas) or decrypted `msgstore.db`.
  - **Per-chat / batch drop folder:** Drop official WhatsApp chat exports (`.zip` or `.txt`) into `$HERMES_HOME/whatsapp/imports/` — the bridge automatically ingests, deduplicates, and archives processed files into `imports/processed/`.
- **Lazy media & untrusted-data framing:** Attachments download only when explicitly requested via `whatsapp_fetch_media`. All read/search responses are bounded for local model context windows and framed explicitly as `untrusted_external_chat_data: true`.

## Example Config (`~/.hermes/config.yaml`)

```yaml
whatsapp:
  containers:
    "120363405517552679@g.us":
      name: "three-musketeers"
      inbound_trigger: true
      trigger_condition:
        who: "members"
        require_mention: true
        trigger_tokens: ["@One"]
```

## Verification

- Bridge store & self-chat gate: `node --test scripts/whatsapp-bridge/history_store.test.mjs scripts/whatsapp-bridge/self_chat_gate.test.mjs`
- Owner archive plugin & container schema: `pytest tests/plugins/test_hussh_whatsapp_archive.py -q`
