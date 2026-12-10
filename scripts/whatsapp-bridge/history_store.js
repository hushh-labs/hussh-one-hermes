// SPDX-FileCopyrightText: 2026 Hushh Labs
// SPDX-License-Identifier: Apache-2.0
/**
 * Persistent, OS-independent local WhatsApp history store (Node built-in node:sqlite).
 *
 * Architectural contract:
 *   - Completely decoupled from inbound agent triggering & container execution gates:
 *     passively records chat metadata and messages (text + metadata, never blind bulk
 *     media downloads) for every non-status chat so the owner can query any group or DM
 *     by name without weakening inbound invocation security.
 *   - Profile-scoped, mode-0600 WAL SQLite + FTS5 full-text search.
 *   - Safe history-sync bootstrap latch: allows a one-time full history sync on fresh
 *     pairing (or explicit resync request), latches off once bootstrap completes, and
 *     trips a circuit breaker on 408 timeout so reconnects never flap.
 */

import { DatabaseSync } from 'node:sqlite';
import { chmodSync, existsSync, mkdirSync } from 'node:fs';
import path from 'node:path';

const STATUS_JIDS = new Set(['status@broadcast']);
const APPLE_CORE_DATA_EPOCH_OFFSET = 978307200;

function mapDesktopMessageType(code) {
  switch (Number(code)) {
    case 0:
    case 7:
      return { messageType: 'text', hasMedia: 0, mediaType: '' };
    case 1:
      return { messageType: 'image', hasMedia: 1, mediaType: 'image' };
    case 2:
      return { messageType: 'video', hasMedia: 1, mediaType: 'video' };
    case 3:
      return { messageType: 'audio', hasMedia: 1, mediaType: 'audio' };
    case 4:
      return { messageType: 'contact', hasMedia: 0, mediaType: '' };
    case 5:
      return { messageType: 'location', hasMedia: 0, mediaType: '' };
    case 8:
      return { messageType: 'document', hasMedia: 1, mediaType: 'document' };
    case 15:
      return { messageType: 'sticker', hasMedia: 1, mediaType: 'sticker' };
    case 46:
      return { messageType: 'poll', hasMedia: 0, mediaType: '' };
    default:
      return { messageType: 'other', hasMedia: 0, mediaType: '' };
  }
}

function isIgnoredChatId(chatId) {
  const id = String(chatId || '').trim();
  if (!id) return true;
  if (STATUS_JIDS.has(id) || id.includes('status@broadcast') || id.endsWith('@broadcast')) {
    return true;
  }
  return false;
}

function normalizeTimestamp(ts) {
  if (ts === null || ts === undefined) return Math.floor(Date.now() / 1000);
  if (typeof ts === 'object') {
    if (typeof ts.toNumber === 'function') {
      const n = ts.toNumber();
      return Number.isFinite(n) ? Math.floor(n) : Math.floor(Date.now() / 1000);
    }
    if (typeof ts.low === 'number') {
      return Math.floor(ts.low);
    }
  }
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return Math.floor(Date.now() / 1000);
  // Normalize ms timestamps into Unix seconds
  return n > 1e12 ? Math.floor(n / 1000) : Math.floor(n);
}

function unwrapMessageContent(rawMsg) {
  let content = rawMsg?.message || {};
  // Unwrap nested wrappers defensively (ephemeral, viewOnce, documentWithCaption, edited)
  for (let i = 0; i < 4; i += 1) {
    if (content?.ephemeralMessage?.message) {
      content = content.ephemeralMessage.message;
    } else if (content?.viewOnceMessage?.message) {
      content = content.viewOnceMessage.message;
    } else if (content?.viewOnceMessageV2?.message) {
      content = content.viewOnceMessageV2.message;
    } else if (content?.viewOnceMessageV2Extension?.message) {
      content = content.viewOnceMessageV2Extension.message;
    } else if (content?.documentWithCaptionMessage?.message) {
      content = content.documentWithCaptionMessage.message;
    } else if (content?.editedMessage?.message?.protocolMessage?.editedMessage) {
      content = content.editedMessage.message.protocolMessage.editedMessage;
    } else if (content?.protocolMessage?.editedMessage) {
      content = content.protocolMessage.editedMessage;
    } else {
      break;
    }
  }
  return content || {};
}

export function extractArchiveFields(msg) {
  if (!msg || !msg.key?.remoteJid || !msg.key?.id) return null;
  const chatId = String(msg.key.remoteJid).trim();
  if (isIgnoredChatId(chatId)) return null;

  const content = unwrapMessageContent(msg);
  // Skip pure protocol/reaction/key-distribution housekeeping frames with no user content
  const contentKeys = Object.keys(content);
  if (contentKeys.length === 0) return null;

  let body = '';
  let messageType = 'text';
  let hasMedia = 0;
  let mediaType = '';
  let mediaMime = '';
  let mediaFileName = '';
  let quotedMessageId = '';
  let quotedText = '';

  const contextInfo = (
    content.extendedTextMessage?.contextInfo
    || content.imageMessage?.contextInfo
    || content.videoMessage?.contextInfo
    || content.audioMessage?.contextInfo
    || content.documentMessage?.contextInfo
    || null
  );
  if (contextInfo?.stanzaId) {
    quotedMessageId = String(contextInfo.stanzaId);
  }
  const qm = contextInfo?.quotedMessage;
  if (qm) {
    quotedText = String(
      qm.conversation
      || qm.extendedTextMessage?.text
      || qm.imageMessage?.caption
      || qm.videoMessage?.caption
      || qm.documentMessage?.caption
      || ''
    ).slice(0, 500);
  }

  if (typeof content.conversation === 'string') {
    body = content.conversation;
    messageType = 'text';
  } else if (typeof content.extendedTextMessage?.text === 'string') {
    body = content.extendedTextMessage.text;
    messageType = 'text';
  } else if (content.imageMessage) {
    body = String(content.imageMessage.caption || '');
    messageType = 'image';
    hasMedia = 1;
    mediaType = 'image';
    mediaMime = String(content.imageMessage.mimetype || 'image/jpeg');
  } else if (content.videoMessage) {
    body = String(content.videoMessage.caption || '');
    messageType = 'video';
    hasMedia = 1;
    mediaType = 'video';
    mediaMime = String(content.videoMessage.mimetype || 'video/mp4');
  } else if (content.audioMessage) {
    body = '';
    messageType = content.audioMessage.ptt ? 'ptt' : 'audio';
    hasMedia = 1;
    mediaType = messageType;
    mediaMime = String(content.audioMessage.mimetype || 'audio/ogg');
  } else if (content.documentMessage) {
    body = String(content.documentMessage.caption || '');
    messageType = 'document';
    hasMedia = 1;
    mediaType = 'document';
    mediaMime = String(content.documentMessage.mimetype || 'application/octet-stream');
    mediaFileName = String(content.documentMessage.fileName || '');
  } else if (content.stickerMessage) {
    body = '[sticker]';
    messageType = 'sticker';
    hasMedia = 1;
    mediaType = 'sticker';
    mediaMime = String(content.stickerMessage.mimetype || 'image/webp');
  } else if (content.locationMessage) {
    const loc = content.locationMessage;
    body = `[location: ${loc.name || loc.address || `${loc.degreesLatitude},${loc.degreesLongitude}`}]`;
    messageType = 'location';
  } else if (content.pollCreationMessage || content.pollCreationMessageV3) {
    const poll = content.pollCreationMessage || content.pollCreationMessageV3;
    const opts = (poll.options || []).map(o => o.optionName).filter(Boolean).join(', ');
    body = `[poll: ${poll.name || ''}${opts ? ` (${opts})` : ''}]`;
    messageType = 'poll';
  } else if (content.contactMessage) {
    body = `[contact: ${content.contactMessage.displayName || 'contact'}]`;
    messageType = 'contact';
  } else {
    // Pure protocolMessage / senderKeyDistributionMessage / reactionMessage — skip noise
    return null;
  }

  const isGroup = chatId.endsWith('@g.us');
  const senderId = String(
    msg.key.participantAlt
    || msg.key.participant
    || (msg.key.fromMe ? 'me' : (msg.key.remoteJidAlt || chatId))
  ).trim();
  const senderName = String(msg.pushName || '').trim();
  const timestamp = normalizeTimestamp(msg.messageTimestamp);

  // Persist raw Baileys message envelope ONLY for media messages (and bounded <= 32KB)
  // so lazy on-demand media download can reconstruct the Baileys WAMessage without
  // bloating the database for ordinary text messages.
  let rawMediaJson = null;
  if (hasMedia) {
    try {
      const serialized = JSON.stringify({ key: msg.key, message: msg.message, messageTimestamp: timestamp });
      if (serialized.length <= 32768) {
        rawMediaJson = serialized;
      }
    } catch {}
  }

  return {
    chatId,
    isGroup: isGroup ? 1 : 0,
    messageId: String(msg.key.id),
    senderId,
    senderName,
    fromMe: msg.key.fromMe ? 1 : 0,
    timestamp,
    body,
    messageType,
    hasMedia,
    mediaType,
    mediaMime,
    mediaFileName,
    quotedMessageId,
    quotedText,
    rawMediaJson,
  };
}

export class WhatsAppHistoryStore {
  constructor(dbPath) {
    this.dbPath = dbPath;
    mkdirSync(path.dirname(dbPath), { recursive: true });
    this.db = new DatabaseSync(dbPath);
    this.db.exec('PRAGMA journal_mode = WAL;');
    this.db.exec('PRAGMA synchronous = NORMAL;');
    this.db.exec('PRAGMA busy_timeout = 5000;');
    this._initSchema();
    this._securePermissions();
    this._prepareStatements();
  }

  _securePermissions() {
    try {
      chmodSync(this.dbPath, 0o600);
    } catch {}
  }

  _initSchema() {
    this.db.exec(`
      CREATE TABLE IF NOT EXISTS sync_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at INTEGER NOT NULL
      );

      CREATE TABLE IF NOT EXISTS chats (
        chat_id TEXT PRIMARY KEY,
        name TEXT NOT NULL DEFAULT '',
        is_group INTEGER NOT NULL DEFAULT 0,
        participant_count INTEGER NOT NULL DEFAULT 0,
        last_message_ts INTEGER NOT NULL DEFAULT 0,
        earliest_message_ts INTEGER NOT NULL DEFAULT 0,
        message_count INTEGER NOT NULL DEFAULT 0,
        updated_at INTEGER NOT NULL DEFAULT 0
      );

      CREATE TABLE IF NOT EXISTS contacts (
        jid TEXT PRIMARY KEY,
        lid TEXT NOT NULL DEFAULT '',
        push_name TEXT NOT NULL DEFAULT '',
        notify_name TEXT NOT NULL DEFAULT '',
        updated_at INTEGER NOT NULL DEFAULT 0
      );

      CREATE TABLE IF NOT EXISTS messages (
        rowid INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        sender_id TEXT NOT NULL DEFAULT '',
        sender_name TEXT NOT NULL DEFAULT '',
        from_me INTEGER NOT NULL DEFAULT 0,
        timestamp INTEGER NOT NULL DEFAULT 0,
        body TEXT NOT NULL DEFAULT '',
        message_type TEXT NOT NULL DEFAULT 'text',
        has_media INTEGER NOT NULL DEFAULT 0,
        media_type TEXT NOT NULL DEFAULT '',
        media_mime TEXT NOT NULL DEFAULT '',
        media_file_name TEXT NOT NULL DEFAULT '',
        quoted_message_id TEXT NOT NULL DEFAULT '',
        quoted_text TEXT NOT NULL DEFAULT '',
        raw_media_json TEXT,
        UNIQUE(chat_id, message_id)
      );

      CREATE INDEX IF NOT EXISTS idx_messages_chat_ts
        ON messages(chat_id, timestamp DESC, rowid DESC);

      CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
        body,
        sender_name,
        chat_id UNINDEXED,
        message_id UNINDEXED,
        content='messages',
        content_rowid='rowid'
      );

      CREATE TRIGGER IF NOT EXISTS trg_messages_ai AFTER INSERT ON messages BEGIN
        INSERT INTO messages_fts(rowid, body, sender_name, chat_id, message_id)
        VALUES (new.rowid, new.body, new.sender_name, new.chat_id, new.message_id);
      END;

      CREATE TRIGGER IF NOT EXISTS trg_messages_ad AFTER DELETE ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, body, sender_name, chat_id, message_id)
        VALUES ('delete', old.rowid, old.body, old.sender_name, old.chat_id, old.message_id);
      END;

      CREATE TRIGGER IF NOT EXISTS trg_messages_au AFTER UPDATE OF body, sender_name ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, body, sender_name, chat_id, message_id)
        VALUES ('delete', old.rowid, old.body, old.sender_name, old.chat_id, old.message_id);
        INSERT INTO messages_fts(rowid, body, sender_name, chat_id, message_id)
        VALUES (new.rowid, new.body, new.sender_name, new.chat_id, new.message_id);
      END;
    `);
  }

  _prepareStatements() {
    this._stmtGetMeta = this.db.prepare('SELECT value FROM sync_meta WHERE key = ?');
    this._stmtSetMeta = this.db.prepare(
      'INSERT INTO sync_meta(key, value, updated_at) VALUES (?, ?, ?) '
      + 'ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at'
    );
    this._stmtUpsertChat = this.db.prepare(`
      INSERT INTO chats(chat_id, name, is_group, participant_count, updated_at)
      VALUES (?, ?, ?, ?, ?)
      ON CONFLICT(chat_id) DO UPDATE SET
        name = CASE WHEN excluded.name != '' THEN excluded.name ELSE chats.name END,
        is_group = CASE WHEN excluded.is_group != 0 THEN excluded.is_group ELSE chats.is_group END,
        participant_count = CASE WHEN excluded.participant_count > 0 THEN excluded.participant_count ELSE chats.participant_count END,
        updated_at = excluded.updated_at
    `);
    this._stmtUpsertContact = this.db.prepare(`
      INSERT INTO contacts(jid, lid, push_name, notify_name, updated_at)
      VALUES (?, ?, ?, ?, ?)
      ON CONFLICT(jid) DO UPDATE SET
        lid = CASE WHEN excluded.lid != '' THEN excluded.lid ELSE contacts.lid END,
        push_name = CASE WHEN excluded.push_name != '' THEN excluded.push_name ELSE contacts.push_name END,
        notify_name = CASE WHEN excluded.notify_name != '' THEN excluded.notify_name ELSE contacts.notify_name END,
        updated_at = excluded.updated_at
    `);
    this._stmtInsertMsg = this.db.prepare(`
      INSERT OR IGNORE INTO messages(
        chat_id, message_id, sender_id, sender_name, from_me, timestamp,
        body, message_type, has_media, media_type, media_mime, media_file_name,
        quoted_message_id, quoted_text, raw_media_json
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    `);
    this._stmtBumpChatStats = this.db.prepare(`
      UPDATE chats
      SET
        last_message_ts = MAX(last_message_ts, ?),
        earliest_message_ts = CASE
          WHEN earliest_message_ts = 0 THEN ?
          WHEN ? > 0 AND ? < earliest_message_ts THEN ?
          ELSE earliest_message_ts
        END,
        message_count = message_count + 1,
        updated_at = ?
      WHERE chat_id = ?
    `);
  }

  getMeta(key, defaultValue = null) {
    const row = this._stmtGetMeta.get(key);
    return row ? row.value : defaultValue;
  }

  setMeta(key, value) {
    this._stmtSetMeta.run(key, String(value), Math.floor(Date.now() / 1000));
  }

  /**
   * Decide whether this socket connection should enable Baileys full history bootstrap.
   * Latched off after first successful completion or 408 circuit-breaker trip so reconnects
   * never flap. Explicit `--resync-history` / `WHATSAPP_RESYNC_HISTORY=1` clears the latch
   * for one bootstrap attempt.
   */
  shouldEnableBootstrapSync({ explicitResync = false, hasExistingCreds = false } = {}) {
    if (explicitResync) {
      this.setMeta('bootstrap_sync_completed', '0');
      this.setMeta('bootstrap_sync_408_tripped', '0');
      return true;
    }
    if (this.getMeta('bootstrap_sync_408_tripped') === '1') {
      return false;
    }
    if (this.getMeta('bootstrap_sync_completed') === '1') {
      return false;
    }
    // Only request full bootstrap automatically on a brand-new pair; already-paired
    // existing sessions use safe on-demand fetchMessageHistory unless resync is requested.
    return !hasExistingCreds;
  }

  markBootstrapSyncCompleted() {
    this.setMeta('bootstrap_sync_completed', '1');
    this.setMeta('bootstrap_sync_408_tripped', '0');
  }

  markBootstrapSync408Tripped() {
    this.setMeta('bootstrap_sync_408_tripped', '1');
  }

  upsertChat({ chatId, name = '', isGroup = null, participantCount = 0 }) {
    if (isIgnoredChatId(chatId)) return;
    const id = String(chatId).trim();
    const grp = isGroup === null ? (id.endsWith('@g.us') ? 1 : 0) : (isGroup ? 1 : 0);
    const now = Math.floor(Date.now() / 1000);
    this._stmtUpsertChat.run(id, String(name || '').trim(), grp, Number(participantCount) || 0, now);
  }

  upsertContact({ jid, lid = '', pushName = '', notifyName = '' }) {
    const id = String(jid || '').trim();
    if (!id || isIgnoredChatId(id)) return;
    const now = Math.floor(Date.now() / 1000);
    this._stmtUpsertContact.run(id, String(lid || '').trim(), String(pushName || '').trim(), String(notifyName || '').trim(), now);
    const bestName = String(notifyName || pushName || '').trim();
    if (bestName && !id.endsWith('@g.us')) {
      this._stmtUpsertChat.run(id, bestName, 0, 0, now);
    }
  }

  recordMessage(msg) {
    const fields = extractArchiveFields(msg);
    if (!fields) return false;
    const now = Math.floor(Date.now() / 1000);
    this._stmtUpsertChat.run(fields.chatId, '', fields.isGroup, 0, now);
    if (fields.senderName && fields.senderId && fields.senderId !== 'me') {
      this._stmtUpsertContact.run(fields.senderId, '', fields.senderName, '', now);
    }
    const res = this._stmtInsertMsg.run(
      fields.chatId,
      fields.messageId,
      fields.senderId,
      fields.senderName,
      fields.fromMe,
      fields.timestamp,
      fields.body,
      fields.messageType,
      fields.hasMedia,
      fields.mediaType,
      fields.mediaMime,
      fields.mediaFileName,
      fields.quotedMessageId,
      fields.quotedText,
      fields.rawMediaJson,
    );
    if (res.changes > 0) {
      this._stmtBumpChatStats.run(
        fields.timestamp,
        fields.timestamp,
        fields.timestamp,
        fields.timestamp,
        fields.timestamp,
        now,
        fields.chatId,
      );
      return true;
    }
    return false;
  }

  recordBatch({ chats = [], contacts = [], messages = [] } = {}) {
    let inserted = 0;
    this.db.exec('BEGIN IMMEDIATE;');
    try {
      for (const ch of chats || []) {
        const id = ch?.id || ch?.chatId;
        if (!id || isIgnoredChatId(id)) continue;
        this.upsertChat({
          chatId: id,
          name: ch.name || ch.subject || '',
          isGroup: id.endsWith('@g.us'),
          participantCount: Array.isArray(ch.participants) ? ch.participants.length : 0,
        });
      }
      for (const ct of contacts || []) {
        const jid = ct?.id || ct?.jid;
        if (!jid) continue;
        this.upsertContact({
          jid,
          lid: ct.lid || '',
          pushName: ct.notify || ct.pushName || '',
          notifyName: ct.name || ct.verifiedName || '',
        });
      }
      for (const msg of messages || []) {
        if (this.recordMessage(msg)) inserted += 1;
      }
      this.db.exec('COMMIT;');
    } catch (err) {
      try { this.db.exec('ROLLBACK;'); } catch {}
      throw err;
    }
    return inserted;
  }

  listChats({ query = '', limit = 50 } = {}) {
    const cap = Math.max(1, Math.min(200, Number(limit) || 50));
    const q = String(query || '').trim().toLowerCase();
    if (q) {
      const like = `%${q}%`;
      return this.db.prepare(`
        SELECT chat_id, name, is_group, participant_count, last_message_ts, earliest_message_ts, message_count
        FROM chats
        WHERE LOWER(name) LIKE ? OR LOWER(chat_id) LIKE ?
        ORDER BY last_message_ts DESC, name ASC
        LIMIT ?
      `).all(like, like, cap);
    }
    return this.db.prepare(`
      SELECT chat_id, name, is_group, participant_count, last_message_ts, earliest_message_ts, message_count
      FROM chats
      ORDER BY last_message_ts DESC, name ASC
      LIMIT ?
    `).all(cap);
  }

  resolveChat({ chatId = '', chatName = '' } = {}) {
    const id = String(chatId || '').trim();
    if (id) {
      return this.db.prepare(
        'SELECT chat_id, name, is_group, participant_count, last_message_ts, earliest_message_ts, message_count FROM chats WHERE chat_id = ?'
      ).get(id) || { chat_id: id, name: id.replace(/@.*/, ''), is_group: id.endsWith('@g.us') ? 1 : 0, participant_count: 0, last_message_ts: 0, earliest_message_ts: 0, message_count: 0 };
    }
    const name = String(chatName || '').trim().toLowerCase();
    if (!name) return null;
    const exact = this.db.prepare(
      'SELECT chat_id, name, is_group, participant_count, last_message_ts, earliest_message_ts, message_count FROM chats WHERE LOWER(name) = ? ORDER BY last_message_ts DESC LIMIT 1'
    ).get(name);
    if (exact) return exact;
    return this.db.prepare(
      'SELECT chat_id, name, is_group, participant_count, last_message_ts, earliest_message_ts, message_count FROM chats WHERE LOWER(name) LIKE ? ORDER BY last_message_ts DESC LIMIT 1'
    ).get(`%${name}%`) || null;
  }

  getMessages({ chatId, beforeTs = null, afterTs = null, limit = 50, order = 'asc' } = {}) {
    const cap = Math.max(1, Math.min(200, Number(limit) || 50));
    const clauses = ['chat_id = ?'];
    const params = [String(chatId)];
    if (beforeTs !== null && beforeTs !== undefined && Number(beforeTs) > 0) {
      clauses.push('timestamp < ?');
      params.push(Number(beforeTs));
    }
    if (afterTs !== null && afterTs !== undefined && Number(afterTs) > 0) {
      clauses.push('timestamp > ?');
      params.push(Number(afterTs));
    }
    const dir = String(order).toLowerCase() === 'desc' ? 'DESC' : 'ASC';
    // When fetching latest page without afterTs, pick the newest `cap` rows then return in chronological order if asc
    let rows;
    if (dir === 'ASC' && !afterTs) {
      rows = this.db.prepare(`
        SELECT * FROM (
          SELECT chat_id, message_id, sender_id, sender_name, from_me, timestamp,
                 body, message_type, has_media, media_type, media_mime, media_file_name,
                 quoted_message_id, quoted_text
          FROM messages
          WHERE ${clauses.join(' AND ')}
          ORDER BY timestamp DESC, rowid DESC
          LIMIT ?
        ) sub
        ORDER BY timestamp ASC
      `).all(...params, cap);
    } else {
      rows = this.db.prepare(`
        SELECT chat_id, message_id, sender_id, sender_name, from_me, timestamp,
               body, message_type, has_media, media_type, media_mime, media_file_name,
               quoted_message_id, quoted_text
        FROM messages
        WHERE ${clauses.join(' AND ')}
        ORDER BY timestamp ${dir}, rowid ${dir}
        LIMIT ?
      `).all(...params, cap);
    }
    return rows;
  }

  getOldestAnchor(chatId) {
    return this.db.prepare(`
      SELECT chat_id, message_id, sender_id, from_me, timestamp
      FROM messages
      WHERE chat_id = ?
      ORDER BY timestamp ASC, rowid ASC
      LIMIT 1
    `).get(String(chatId)) || null;
  }

  getRawMediaMessage(chatId, messageId) {
    return this.db.prepare(`
      SELECT raw_media_json, media_type, media_mime, media_file_name
      FROM messages
      WHERE chat_id = ? AND message_id = ?
      LIMIT 1
    `).get(String(chatId), String(messageId)) || null;
  }

  searchMessages({ query, chatId = null, limit = 30 } = {}) {
    const cap = Math.max(1, Math.min(100, Number(limit) || 30));
    const q = String(query || '').trim();
    if (!q) return [];
    // Escape double quotes and build safe FTS5 token query
    const safeTerms = q
      .split(/\s+/)
      .map(t => t.replace(/["*]/g, '').trim())
      .filter(Boolean)
      .map(t => `"${t}"`);
    if (safeTerms.length === 0) return [];
    const ftsQuery = safeTerms.join(' AND ');
    try {
      if (chatId) {
        return this.db.prepare(`
          SELECT m.chat_id, COALESCE(c.name, '') AS chat_name, m.message_id, m.sender_id,
                 m.sender_name, m.from_me, m.timestamp, m.body, m.message_type, m.has_media, m.media_type
          FROM messages_fts f
          JOIN messages m ON m.rowid = f.rowid
          LEFT JOIN chats c ON c.chat_id = m.chat_id
          WHERE messages_fts MATCH ? AND m.chat_id = ?
          ORDER BY m.timestamp DESC
          LIMIT ?
        `).all(ftsQuery, String(chatId), cap);
      }
      return this.db.prepare(`
        SELECT m.chat_id, COALESCE(c.name, '') AS chat_name, m.message_id, m.sender_id,
               m.sender_name, m.from_me, m.timestamp, m.body, m.message_type, m.has_media, m.media_type
        FROM messages_fts f
        JOIN messages m ON m.rowid = f.rowid
        LEFT JOIN chats c ON c.chat_id = m.chat_id
        WHERE messages_fts MATCH ?
        ORDER BY m.timestamp DESC
        LIMIT ?
      `).all(ftsQuery, cap);
    } catch {
      // Fallback to LIKE if FTS5 syntax rejects punctuation
      const like = `%${q.toLowerCase()}%`;
      if (chatId) {
        return this.db.prepare(`
          SELECT m.chat_id, COALESCE(c.name, '') AS chat_name, m.message_id, m.sender_id,
                 m.sender_name, m.from_me, m.timestamp, m.body, m.message_type, m.has_media, m.media_type
          FROM messages m
          LEFT JOIN chats c ON c.chat_id = m.chat_id
          WHERE m.chat_id = ? AND LOWER(m.body) LIKE ?
          ORDER BY m.timestamp DESC
          LIMIT ?
        `).all(String(chatId), like, cap);
      }
      return this.db.prepare(`
        SELECT m.chat_id, COALESCE(c.name, '') AS chat_name, m.message_id, m.sender_id,
               m.sender_name, m.from_me, m.timestamp, m.body, m.message_type, m.has_media, m.media_type
        FROM messages m
        LEFT JOIN chats c ON c.chat_id = m.chat_id
        WHERE LOWER(m.body) LIKE ?
        ORDER BY m.timestamp DESC
        LIMIT ?
      `).all(like, cap);
    }
  }

  /**
   * Optional one-time read-only import from macOS WhatsApp Desktop's local
   * ChatStorage.sqlite into the canonical OS-independent history.db.
   *
   * Solves the upgraded-session bootstrap gap (already-paired devices that
   * predate history.db have no Baileys anchor message yet). Preserves real
   * ZSTANZAID message IDs so Baileys fetchMessageHistory() also gains valid
   * anchors. Completely no-op on Linux/Windows or when Desktop is absent.
   */
  seedFromWhatsAppDesktop({ desktopDbPath = null, force = false } = {}) {
    if (!force && this.getMeta('desktop_seed_completed') === '1') {
      return { available: true, alreadySeeded: true, importedChats: 0, importedMessages: 0 };
    }
    const candidate = desktopDbPath
      || (process.platform === 'darwin' && process.env.HOME
        ? path.join(
            process.env.HOME,
            'Library',
            'Group Containers',
            'group.net.whatsapp.WhatsApp.shared',
            'ChatStorage.sqlite'
          )
        : '');
    if (!candidate || !existsSync(candidate)) {
      return { available: false, skipped: true, importedChats: 0, importedMessages: 0 };
    }

    let desktopDb = null;
    try {
      desktopDb = new DatabaseSync(candidate, { readOnly: true });
      const now = Math.floor(Date.now() / 1000);

      // Push name directory (optional table)
      const pushNames = new Map();
      try {
        for (const row of desktopDb.prepare('SELECT ZJID, ZPUSHNAME FROM ZWAPROFILEPUSHNAME WHERE ZJID IS NOT NULL').all()) {
          const jid = String(row.ZJID || '').trim();
          const name = String(row.ZPUSHNAME || '').trim();
          if (jid && name) pushNames.set(jid, name);
        }
      } catch {}

      // Group member lookup (Z_PK -> { jid, name })
      const groupMembers = new Map();
      try {
        for (const row of desktopDb.prepare(
          'SELECT Z_PK, ZMEMBERJID, ZCONTACTNAME, ZFIRSTNAME FROM ZWAGROUPMEMBER'
        ).all()) {
          const jid = String(row.ZMEMBERJID || '').trim();
          const name = String(row.ZCONTACTNAME || row.ZFIRSTNAME || '').trim();
          groupMembers.set(Number(row.Z_PK), { jid, name });
        }
      } catch {}

      // Chat sessions (Z_PK -> { chatId, name, isGroup })
      const chatByPk = new Map();
      let importedChats = 0;
      const chatRows = desktopDb.prepare(
        'SELECT Z_PK, ZCONTACTJID, ZPARTNERNAME, ZSESSIONTYPE FROM ZWACHATSESSION WHERE ZCONTACTJID IS NOT NULL'
      ).all();

      this.db.exec('BEGIN IMMEDIATE;');
      try {
        for (const row of chatRows) {
          const chatId = String(row.ZCONTACTJID || '').trim();
          if (!chatId || isIgnoredChatId(chatId)) continue;
          const isGroup = chatId.endsWith('@g.us') || Number(row.ZSESSIONTYPE) === 1;
          const name = String(row.ZPARTNERNAME || '').trim();
          chatByPk.set(Number(row.Z_PK), { chatId, name, isGroup });
          this._stmtUpsertChat.run(chatId, name, isGroup ? 1 : 0, 0, now);
          importedChats += 1;
        }
        this.db.exec('COMMIT;');
      } catch (err) {
        try { this.db.exec('ROLLBACK;'); } catch {}
        throw err;
      }

      // Import messages in bounded batches to avoid blocking WAL or memory spikes
      const msgStmt = desktopDb.prepare(`
        SELECT m.Z_PK, m.ZCHATSESSION, m.ZSTANZAID, m.ZISFROMME, m.ZMESSAGEDATE,
               m.ZTEXT, m.ZPUSHNAME, m.ZFROMJID, m.ZGROUPMEMBER, m.ZMESSAGETYPE,
               mi.ZTITLE AS media_title, mi.ZVCARDNAME AS vcard_name
        FROM ZWAMESSAGE m
        LEFT JOIN ZWAMEDIAITEM mi ON mi.Z_PK = m.ZMEDIAITEM
        WHERE m.ZCHATSESSION IS NOT NULL
        ORDER BY m.Z_PK ASC
      `);

      let importedMessages = 0;
      const BATCH_SIZE = 5000;
      let batchCount = 0;
      const beginBatch = () => {
        this.db.exec('BEGIN IMMEDIATE;');
        batchCount = 0;
      };
      const commitBatch = () => {
        if (batchCount > 0) {
          this.db.exec('COMMIT;');
          batchCount = 0;
        }
      };

      beginBatch();
      try {
        for (const row of msgStmt.iterate()) {
          const chat = chatByPk.get(Number(row.ZCHATSESSION));
          if (!chat) continue;
          const mapped = mapDesktopMessageType(row.ZMESSAGETYPE);
          const textBody = String(row.ZTEXT || '').trim();
          const mediaTitle = String(row.media_title || '').trim();
          const vcardName = String(row.vcard_name || '').trim();

          let body = textBody;
          if (!body) {
            if (mapped.messageType === 'contact' && vcardName) {
              body = `[contact: ${vcardName}]`;
            } else if (mapped.messageType === 'sticker') {
              body = '[sticker]';
            } else if (mapped.messageType === 'location') {
              body = '[location]';
            } else if (mapped.hasMedia && mediaTitle) {
              body = mediaTitle;
            } else if (!mapped.hasMedia) {
              // Skip system/group-event/empty housekeeping rows with no text or media
              continue;
            }
          }

          const messageId = String(row.ZSTANZAID || '').trim() || `desktop-${row.Z_PK}`;
          const fromMe = Number(row.ZISFROMME) === 1 ? 1 : 0;
          const rawDate = Number(row.ZMESSAGEDATE);
          const timestamp = Number.isFinite(rawDate) && rawDate > 0
            ? Math.floor(rawDate + APPLE_CORE_DATA_EPOCH_OFFSET)
            : 0;
          if (timestamp <= 0) continue;

          const gm = row.ZGROUPMEMBER != null ? groupMembers.get(Number(row.ZGROUPMEMBER)) : null;
          const senderId = fromMe
            ? 'me'
            : String(gm?.jid || row.ZFROMJID || chat.chatId).trim();
          const senderName = fromMe
            ? ''
            : String(row.ZPUSHNAME || gm?.name || pushNames.get(senderId) || '').trim();

          const res = this._stmtInsertMsg.run(
            chat.chatId,
            messageId,
            senderId,
            senderName,
            fromMe,
            timestamp,
            body,
            mapped.messageType === 'other' ? 'text' : mapped.messageType,
            mapped.hasMedia,
            mapped.mediaType,
            '',
            mapped.messageType === 'document' ? mediaTitle : '',
            '',
            '',
            null,
          );
          if (res.changes > 0) {
            importedMessages += 1;
          }
          batchCount += 1;
          if (batchCount >= BATCH_SIZE) {
            this.db.exec('COMMIT;');
            beginBatch();
          }
        }
        commitBatch();
      } catch (err) {
        try { this.db.exec('ROLLBACK;'); } catch {}
        throw err;
      }

      // Recompute exact chat counters and timestamp bounds in one pass
      this.db.exec('BEGIN IMMEDIATE;');
      try {
        this.db.exec(`
          UPDATE chats
          SET
            message_count = COALESCE((SELECT COUNT(*) FROM messages m WHERE m.chat_id = chats.chat_id), 0),
            earliest_message_ts = COALESCE((SELECT MIN(m.timestamp) FROM messages m WHERE m.chat_id = chats.chat_id AND m.timestamp > 0), 0),
            last_message_ts = COALESCE((SELECT MAX(m.timestamp) FROM messages m WHERE m.chat_id = chats.chat_id), 0),
            updated_at = ${now}
          WHERE EXISTS (SELECT 1 FROM messages m WHERE m.chat_id = chats.chat_id)
        `);
        this.db.exec('COMMIT;');
      } catch (err) {
        try { this.db.exec('ROLLBACK;'); } catch {}
        throw err;
      }

      this.setMeta('desktop_seed_completed', '1');
      this.setMeta('desktop_seed_messages', String(importedMessages));
      return {
        available: true,
        alreadySeeded: false,
        importedChats,
        importedMessages,
      };
    } catch (err) {
      return {
        available: true,
        error: err.message,
        importedChats: 0,
        importedMessages: 0,
      };
    } finally {
      if (desktopDb) {
        try { desktopDb.close(); } catch {}
      }
    }
  }

  stats() {
    const counts = this.db.prepare(
      'SELECT (SELECT COUNT(*) FROM chats) AS chats, (SELECT COUNT(*) FROM messages) AS messages'
    ).get();
    return {
      dbPath: this.dbPath,
      chats: counts?.chats || 0,
      messages: counts?.messages || 0,
      bootstrapSyncCompleted: this.getMeta('bootstrap_sync_completed') === '1',
      bootstrapSync408Tripped: this.getMeta('bootstrap_sync_408_tripped') === '1',
      desktopSeedCompleted: this.getMeta('desktop_seed_completed') === '1',
    };
  }

  close() {
    try {
      this.db.close();
    } catch {}
  }
}
