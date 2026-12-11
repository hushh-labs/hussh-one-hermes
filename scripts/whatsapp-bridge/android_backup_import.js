// SPDX-FileCopyrightText: 2026 Hushh Labs
// SPDX-License-Identifier: Apache-2.0
/**
 * Full-history WhatsApp archive importers (zero third-party dependencies).
 *
 * Supports:
 *   1. Android end-to-end encrypted local backups (`msgstore.db.crypt15`) with the
 *      owner's 64-digit hex encryption key (AES-256-GCM + zlib, decrypted strictly
 *      locally and never logged or persisted).
 *   2. Already-decrypted Android `msgstore.db` SQLite databases (both modern
 *      `message`/`chat`/`jid` schema and legacy `messages`/`chat_list` schema).
 *   3. Official WhatsApp per-chat exports (`.txt` and `.zip` archives), including
 *      filename-based chat name inference for watched drop-folder batch imports.
 *   4. Desktop-class `DeviceProps.historySyncConfig` registration helper for
 *      3-year (1,095-day) companion initial sync on fresh pairings.
 */

import { createDecipheriv, createHash, createHmac, randomBytes } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, unlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { gunzipSync, inflateRawSync, inflateSync } from 'node:zlib';

const SQLITE_MAGIC = Buffer.from('SQLite format 3\0', 'ascii');
const ZIP_MAGIC = Buffer.from([0x50, 0x4b, 0x03, 0x04]);
const BACKUP_ENCRYPTION_INFO = Buffer.from('backup encryption', 'utf8');
const MAX_HEADER_BYTES = 64 * 1024;
const MAX_EXPORT_TEXT_BYTES = 50 * 1024 * 1024;
const MAX_SQLITE_ZIP_BYTES = 2 * 1024 * 1024 * 1024;
const DESKTOP_HISTORY_CONFIG_WRAPPED = Symbol('hermesDesktopHistoryConfigWrapped');

/**
 * Install an idempotent wrapper on Baileys' `proto.DeviceProps.encode` so fresh
 * pairings with `syncFullHistory: true` request Desktop-class multi-year history
 * (3-year Android companion ceiling) + group history + on-demand readiness.
 */
export function installDesktopHistorySyncConfig(proto) {
  if (!proto?.DeviceProps || typeof proto.DeviceProps.encode !== 'function') {
    return false;
  }
  if (proto.DeviceProps.encode[DESKTOP_HISTORY_CONFIG_WRAPPED]) {
    return true;
  }
  const origEncode = proto.DeviceProps.encode.bind(proto.DeviceProps);
  const wrapped = (message, writer) => {
    if (message && message.requireFullSync && message.historySyncConfig) {
      message = {
        ...message,
        requireFullSync: true,
        historySyncConfig: {
          ...message.historySyncConfig,
          fullSyncDaysLimit: 3650,
          fullSyncSizeMbLimit: 10240,
          storageQuotaMb: 10240,
          supportGroupHistory: true,
          onDemandReady: true,
          completeOnDemandReady: true,
        },
      };
    }
    return origEncode(message, writer);
  };
  wrapped[DESKTOP_HISTORY_CONFIG_WRAPPED] = true;
  proto.DeviceProps.encode = wrapped;
  return true;
}

/**
 * Parse a 64-digit hex key string, raw 32-byte key buffer, or Java-serialized
 * `encrypted_backup.key` file buffer into the 32-byte root key and derive the
 * AES-256-GCM backup key via WhatsApp's HMAC-SHA256 derivation loop.
 */
export function deriveCrypt15Key(keyInput) {
  let rootKey = null;
  if (Buffer.isBuffer(keyInput) || keyInput instanceof Uint8Array) {
    const buf = Buffer.from(keyInput);
    if (buf.length === 32) {
      rootKey = buf;
    } else if (buf.length >= 36 && buf[0] === 0xac && buf[1] === 0xed) {
      // Java serialized byte[32] (encrypted_backup.key): ends with 32 raw bytes
      // preceded by big-endian length 0x00000020.
      const markerIdx = buf.lastIndexOf(Buffer.from([0x00, 0x00, 0x00, 0x20]));
      if (markerIdx !== -1 && markerIdx + 36 <= buf.length) {
        rootKey = buf.subarray(markerIdx + 4, markerIdx + 36);
      }
    } else {
      const asText = buf.toString('utf8').replace(/[\s:-]+/g, '');
      if (/^[0-9a-fA-F]{64}$/.test(asText)) {
        rootKey = Buffer.from(asText, 'hex');
      }
    }
  } else if (typeof keyInput === 'string') {
    const cleaned = keyInput.replace(/[\s:-]+/g, '');
    if (/^[0-9a-fA-F]{64}$/.test(cleaned)) {
      rootKey = Buffer.from(cleaned, 'hex');
    }
  }

  if (!rootKey || rootKey.length !== 32) {
    throw new Error(
      'Invalid WhatsApp crypt15 encryption key: provide your 64-character hex end-to-end backup key (or 32-byte key file).'
    );
  }

  // Exact WhatsApp crypt15 derivation:
  //   privateKey = HMAC-SHA256(key=0x00*32, data=rootKey)
  //   aesKey     = HMAC-SHA256(key=privateKey, data="backup encryption" || 0x01)
  const privateKey = createHmac('sha256', Buffer.alloc(32, 0)).update(rootKey).digest();
  return createHmac('sha256', privateKey)
    .update(Buffer.concat([BACKUP_ENCRYPTION_INFO, Buffer.from([0x01])]))
    .digest();
}

function readVarint(buf, offset) {
  let result = 0;
  let shift = 0;
  let pos = offset;
  while (pos < buf.length && shift < 35) {
    const byte = buf[pos];
    pos += 1;
    result |= (byte & 0x7f) << shift;
    if ((byte & 0x80) === 0) {
      return { value: result >>> 0, nextOffset: pos };
    }
    shift += 7;
  }
  throw new Error('Malformed protobuf varint in WhatsApp backup header.');
}

function parseProtoFields(buf) {
  const fields = new Map();
  let pos = 0;
  while (pos < buf.length) {
    const tag = readVarint(buf, pos);
    pos = tag.nextOffset;
    const fieldNumber = tag.value >>> 3;
    const wireType = tag.value & 0x07;
    if (fieldNumber === 0) {
      throw new Error('Invalid protobuf field number 0 in backup header.');
    }
    let val;
    if (wireType === 0) {
      const v = readVarint(buf, pos);
      pos = v.nextOffset;
      val = v.value;
    } else if (wireType === 1) {
      if (pos + 8 > buf.length) throw new Error('Truncated 64-bit protobuf field in backup header.');
      val = buf.subarray(pos, pos + 8);
      pos += 8;
    } else if (wireType === 2) {
      const len = readVarint(buf, pos);
      pos = len.nextOffset;
      if (pos + len.value > buf.length) throw new Error('Truncated length-delimited field in backup header.');
      val = buf.subarray(pos, pos + len.value);
      pos += len.value;
    } else if (wireType === 5) {
      if (pos + 4 > buf.length) throw new Error('Truncated 32-bit protobuf field in backup header.');
      val = buf.subarray(pos, pos + 4);
      pos += 4;
    } else {
      throw new Error(`Unsupported protobuf wire type ${wireType} in backup header.`);
    }
    fields.set(fieldNumber, val);
  }
  return fields;
}

/**
 * Parse the leading varint-prefixed `BackupPrefix` protobuf header of a `.crypt15` file.
 */
export function parseCrypt15Header(buf) {
  if (!Buffer.isBuffer(buf) || buf.length < 48) {
    throw new Error('File is too small to be a valid WhatsApp .crypt15 backup.');
  }
  const lenInfo = readVarint(buf, 0);
  const headerLen = lenInfo.value;
  const headerStart = lenInfo.nextOffset;
  if (headerLen <= 0 || headerLen > MAX_HEADER_BYTES || headerStart + headerLen >= buf.length) {
    throw new Error('Invalid WhatsApp .crypt15 protobuf header length.');
  }
  const headerBytes = buf.subarray(headerStart, headerStart + headerLen);
  const topFields = parseProtoFields(headerBytes);

  const e2eeData = topFields.get(3);
  if (!Buffer.isBuffer(e2eeData) || e2eeData.length === 0) {
    if (Buffer.isBuffer(topFields.get(2)) && topFields.get(2).length > 0) {
      throw new Error(
        'This backup is .crypt14 (non-E2EE) rather than .crypt15. In Android WhatsApp, enable Settings -> Chats -> Chat backup -> End-to-end encrypted backup -> Use 64-digit encryption key, run Back up, and import the new msgstore.db.crypt15.'
      );
    }
    throw new Error('Backup header does not contain crypt15 e2ee_key_data (field 3).');
  }

  const c15Fields = parseProtoFields(e2eeData);
  const iv = c15Fields.get(1);
  if (!Buffer.isBuffer(iv) || (iv.length !== 16 && iv.length !== 12)) {
    throw new Error(`Unexpected crypt15 IV length (${Buffer.isBuffer(iv) ? iv.length : 0} bytes).`);
  }

  let appVersion = '';
  let jidSuffix = '';
  const metaBuf = topFields.get(4);
  if (Buffer.isBuffer(metaBuf) && metaBuf.length > 0) {
    try {
      const metaFields = parseProtoFields(metaBuf);
      if (Buffer.isBuffer(metaFields.get(1))) appVersion = metaFields.get(1).toString('utf8');
      if (Buffer.isBuffer(metaFields.get(3))) jidSuffix = metaFields.get(3).toString('utf8');
    } catch {}
  }

  return {
    iv,
    payloadOffset: headerStart + headerLen,
    appVersion,
    jidSuffix,
  };
}

/**
 * Pure-Node minimal ZIP entry extractor (supports stored and deflate entries,
 * zero external binary dependencies).
 */
export function listAndExtractZipEntries(zipBuf, { maxEntryBytes = MAX_EXPORT_TEXT_BYTES } = {}) {
  const buf = Buffer.isBuffer(zipBuf) ? zipBuf : Buffer.from(zipBuf);
  if (buf.length < 22) {
    throw new Error('ZIP archive is truncated or invalid.');
  }
  // Locate End of Central Directory record (0x06054b50) within last 65KB
  const minOffset = Math.max(0, buf.length - 65557);
  let eocdOffset = -1;
  for (let i = buf.length - 22; i >= minOffset; i -= 1) {
    if (buf.readUInt32LE(i) === 0x06054b50) {
      eocdOffset = i;
      break;
    }
  }
  if (eocdOffset === -1) {
    throw new Error('Could not locate ZIP central directory.');
  }
  const cdEntries = buf.readUInt16LE(eocdOffset + 10);
  const cdOffset = buf.readUInt32LE(eocdOffset + 16);
  const entries = [];
  let pos = cdOffset;

  for (let i = 0; i < cdEntries && pos + 46 <= buf.length; i += 1) {
    if (buf.readUInt32LE(pos) !== 0x02014b50) break;
    const method = buf.readUInt16LE(pos + 10);
    const compressedSize = buf.readUInt32LE(pos + 20);
    const uncompressedSize = buf.readUInt32LE(pos + 24);
    const nameLen = buf.readUInt16LE(pos + 28);
    const extraLen = buf.readUInt16LE(pos + 30);
    const commentLen = buf.readUInt16LE(pos + 32);
    const localHeaderOffset = buf.readUInt32LE(pos + 42);
    const name = buf.subarray(pos + 46, pos + 46 + nameLen).toString('utf8');
    pos += 46 + nameLen + extraLen + commentLen;

    if (name.endsWith('/') || name.includes('__MACOSX/') || path.basename(name).startsWith('._')) {
      continue;
    }
    entries.push({
      name,
      method,
      compressedSize,
      uncompressedSize,
      read() {
        if (uncompressedSize > maxEntryBytes) {
          throw new Error(`ZIP entry ${name} exceeds size limit (${maxEntryBytes} bytes).`);
        }
        if (localHeaderOffset + 30 > buf.length || buf.readUInt32LE(localHeaderOffset) !== 0x04034b50) {
          throw new Error(`Corrupted ZIP local header for ${name}.`);
        }
        const localNameLen = buf.readUInt16LE(localHeaderOffset + 26);
        const localExtraLen = buf.readUInt16LE(localHeaderOffset + 28);
        const dataStart = localHeaderOffset + 30 + localNameLen + localExtraLen;
        const raw = buf.subarray(dataStart, dataStart + compressedSize);
        if (method === 0) return Buffer.from(raw);
        if (method === 8) return inflateRawSync(raw, { maxOutputLength: maxEntryBytes });
        throw new Error(`Unsupported ZIP compression method ${method} for ${name}.`);
      },
    });
  }
  return entries;
}

/**
 * Decrypt a `.crypt15` buffer into raw SQLite database bytes.
 */
export function decryptCrypt15Buffer(encryptedBuf, keyInput) {
  const buf = Buffer.isBuffer(encryptedBuf) ? encryptedBuf : Buffer.from(encryptedBuf);
  const aesKey = deriveCrypt15Key(keyInput);
  const header = parseCrypt15Header(buf);

  const trailing16 = buf.subarray(buf.length - 16);
  const md5WithoutTrailer = createHash('md5').update(buf.subarray(0, buf.length - 16)).digest();
  const hasMd5Checksum = md5WithoutTrailer.equals(trailing16);

  let authTag;
  let ciphertext;
  if (hasMd5Checksum) {
    if (buf.length - 32 <= header.payloadOffset) {
      throw new Error('Truncated .crypt15 payload.');
    }
    authTag = buf.subarray(buf.length - 32, buf.length - 16);
    ciphertext = buf.subarray(header.payloadOffset, buf.length - 32);
  } else {
    if (buf.length - 16 <= header.payloadOffset) {
      throw new Error('Truncated multifile .crypt15 payload.');
    }
    authTag = trailing16;
    ciphertext = buf.subarray(header.payloadOffset, buf.length - 16);
  }

  let decrypted;
  try {
    const decipher = createDecipheriv('aes-256-gcm', aesKey, header.iv);
    decipher.setAuthTag(authTag);
    decrypted = Buffer.concat([decipher.update(ciphertext), decipher.final()]);
  } catch {
    throw new Error(
      'Failed to decrypt .crypt15 backup (authentication tag mismatch). Verify your 64-digit WhatsApp end-to-end backup key and that the file is not truncated.'
    );
  }

  let sqliteBytes = decrypted;
  if (!sqliteBytes.subarray(0, 16).equals(SQLITE_MAGIC)) {
    if (sqliteBytes.length >= 2 && sqliteBytes[0] === 0x1f && sqliteBytes[1] === 0x8b) {
      sqliteBytes = gunzipSync(sqliteBytes);
    } else if (!sqliteBytes.subarray(0, 4).equals(ZIP_MAGIC)) {
      try {
        sqliteBytes = inflateSync(sqliteBytes);
      } catch {
        throw new Error('Decrypted .crypt15 payload is neither raw SQLite nor valid zlib data.');
      }
    }
  }

  if (sqliteBytes.subarray(0, 4).equals(ZIP_MAGIC)) {
    const entries = listAndExtractZipEntries(sqliteBytes, { maxEntryBytes: MAX_SQLITE_ZIP_BYTES });
    const dbEntry = entries.find(e => path.basename(e.name).toLowerCase() === 'msgstore.db')
      || entries.find(e => e.name.toLowerCase().endsWith('.db'));
    if (!dbEntry) {
      throw new Error('Decrypted .crypt15 ZIP archive does not contain a .db SQLite database.');
    }
    sqliteBytes = dbEntry.read();
  }

  if (!sqliteBytes.subarray(0, 16).equals(SQLITE_MAGIC)) {
    throw new Error('Decrypted backup is not a valid SQLite database (missing SQLite format 3 header).');
  }

  return { sqliteBytes, header };
}

function mapAndroidMessageType(code) {
  switch (Number(code)) {
    case 0:
      return { messageType: 'text', hasMedia: 0, mediaType: '' };
    case 1:
      return { messageType: 'image', hasMedia: 1, mediaType: 'image' };
    case 2:
      return { messageType: 'audio', hasMedia: 1, mediaType: 'audio' };
    case 3:
    case 13:
      return { messageType: 'video', hasMedia: 1, mediaType: 'video' };
    case 4:
    case 14:
      return { messageType: 'contact', hasMedia: 0, mediaType: '' };
    case 5:
    case 16:
      return { messageType: 'location', hasMedia: 0, mediaType: '' };
    case 9:
      return { messageType: 'document', hasMedia: 1, mediaType: 'document' };
    case 20:
      return { messageType: 'sticker', hasMedia: 1, mediaType: 'sticker' };
    case 66:
      return { messageType: 'poll', hasMedia: 0, mediaType: '' };
    default:
      return { messageType: 'other', hasMedia: 0, mediaType: '' };
  }
}

function isIgnoredJid(jid) {
  const s = String(jid || '').trim();
  return !s || s === 'status@broadcast' || s.includes('status@broadcast') || s.endsWith('@broadcast');
}

function normalizeAndroidTimestamp(ts) {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return 0;
  return n > 1e12 ? Math.floor(n / 1000) : Math.floor(n);
}

function getTableSet(db) {
  const rows = db.prepare("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')").all();
  return new Set(rows.map(r => String(r.name)));
}

function getColumnSet(db, tableName) {
  const rows = db.prepare(`PRAGMA table_info(${tableName})`).all();
  return new Set(rows.map(r => String(r.name)));
}

function loadWaContactNames(waDbPath, keyHex) {
  const names = new Map();
  if (!waDbPath || !existsSync(waDbPath)) return names;
  let tempPath = null;
  let db = null;
  try {
    let openPath = waDbPath;
    const raw = readFileSync(waDbPath);
    if (!raw.subarray(0, 16).equals(SQLITE_MAGIC)) {
      if (!keyHex) return names;
      const { sqliteBytes } = decryptCrypt15Buffer(raw, keyHex);
      tempPath = path.join(tmpdir(), `hermes_wa_contacts_${randomBytes(8).toString('hex')}.db`);
      writeFileSync(tempPath, sqliteBytes, { mode: 0o600 });
      openPath = tempPath;
    }
    db = new DatabaseSync(openPath, { readOnly: true });
    const tables = getTableSet(db);
    if (tables.has('wa_contacts')) {
      const cols = getColumnSet(db, 'wa_contacts');
      const hasDisplay = cols.has('display_name');
      const hasWaName = cols.has('wa_name');
      if (cols.has('jid') && (hasDisplay || hasWaName)) {
        const sql = `SELECT jid, ${hasDisplay ? 'display_name' : "'' AS display_name"}, ${hasWaName ? 'wa_name' : "'' AS wa_name"} FROM wa_contacts WHERE jid IS NOT NULL`;
        for (const row of db.prepare(sql).all()) {
          const jid = String(row.jid || '').trim();
          const label = String(row.display_name || row.wa_name || '').trim();
          if (jid && label) names.set(jid, label);
        }
      }
    }
  } catch {
    // Contact enrichment from wa.db is strictly best-effort
  } finally {
    if (db) {
      try { db.close(); } catch {}
    }
    if (tempPath) {
      try { unlinkSync(tempPath); } catch {}
    }
  }
  return names;
}

/**
 * Import an Android WhatsApp backup (`msgstore.db.crypt15` with 64-digit key,
 * or decrypted `msgstore.db`) non-destructively into a `WhatsAppHistoryStore`.
 */
export function importAndroidMsgstore({ store, backupPath, keyHex = '', waDbPath = '' } = {}) {
  if (!store) throw new Error('WhatsAppHistoryStore instance is required.');
  const resolvedPath = path.resolve(String(backupPath || '').trim());
  if (!resolvedPath || !existsSync(resolvedPath)) {
    throw new Error(`Android backup file not found: ${resolvedPath}`);
  }

  let tempDbPath = null;
  let srcDb = null;
  let headerMeta = null;

  try {
    const headBuf = Buffer.alloc(16);
    const fullBytes = readFileSync(resolvedPath);
    fullBytes.copy(headBuf, 0, 0, Math.min(16, fullBytes.length));

    let sqlitePath = resolvedPath;
    if (!headBuf.equals(SQLITE_MAGIC)) {
      const keyValue = keyHex;
      if (!keyValue) {
        throw new Error(
          'Encrypted WhatsApp backup detected (.crypt15). Supply your 64-digit hex end-to-end backup key to decrypt locally.'
        );
      }
      const { sqliteBytes, header } = decryptCrypt15Buffer(fullBytes, keyValue);
      headerMeta = { appVersion: header.appVersion, jidSuffix: header.jidSuffix };
      tempDbPath = path.join(tmpdir(), `hermes_msgstore_${randomBytes(8).toString('hex')}.db`);
      writeFileSync(tempDbPath, sqliteBytes, { mode: 0o600 });
      sqlitePath = tempDbPath;
    }

    const contactNames = loadWaContactNames(waDbPath, keyHex);
    srcDb = new DatabaseSync(sqlitePath, { readOnly: true });
    const tables = getTableSet(srcDb);
    const now = Math.floor(Date.now() / 1000);

    let importedChats = 0;
    let importedMessages = 0;
    let totalScanned = 0;
    let schemaKind = 'modern';

    if (tables.has('message') && tables.has('chat') && tables.has('jid')) {
      schemaKind = 'modern';
      // 1. Load JID directory
      const jidCols = getColumnSet(srcDb, 'jid');
      const jidByRowId = new Map();
      const jidSql = jidCols.has('raw_string')
        ? 'SELECT _id, raw_string FROM jid WHERE raw_string IS NOT NULL'
        : "SELECT _id, (COALESCE(user, '') || '@' || COALESCE(server, '')) AS raw_string FROM jid";
      for (const row of srcDb.prepare(jidSql).all()) {
        const raw = String(row.raw_string || '').trim();
        if (raw) jidByRowId.set(Number(row._id), raw);
      }

      // Optional LID -> phone JID mapping
      const lidToPhone = new Map();
      if (tables.has('jid_map')) {
        try {
          const mapCols = getColumnSet(srcDb, 'jid_map');
          if (mapCols.has('lid_row_id') && mapCols.has('jid_row_id')) {
            for (const row of srcDb.prepare('SELECT lid_row_id, jid_row_id FROM jid_map').all()) {
              const lid = jidByRowId.get(Number(row.lid_row_id));
              const phone = jidByRowId.get(Number(row.jid_row_id));
              if (lid && phone) lidToPhone.set(lid, phone);
            }
          }
        } catch {}
      }

      const resolveJid = (rowId) => {
        const raw = jidByRowId.get(Number(rowId)) || '';
        return lidToPhone.get(raw) || raw;
      };

      // 2. Load chats
      const chatCols = getColumnSet(srcDb, 'chat');
      const chatByRowId = new Map();
      const chatRows = srcDb.prepare(
        `SELECT _id, jid_row_id, ${chatCols.has('subject') ? 'subject' : "'' AS subject"} FROM chat`
      ).all();

      store.db.exec('BEGIN IMMEDIATE;');
      try {
        for (const row of chatRows) {
          const chatId = resolveJid(row.jid_row_id);
          if (isIgnoredJid(chatId)) continue;
          const isGroup = chatId.endsWith('@g.us');
          const subject = String(row.subject || '').trim();
          const name = subject || (!isGroup ? (contactNames.get(chatId) || '') : '');
          chatByRowId.set(Number(row._id), { chatId, name, isGroup });
          store._stmtUpsertChat.run(chatId, name, isGroup ? 1 : 0, 0, now);
          importedChats += 1;
        }
        for (const [jid, name] of contactNames.entries()) {
          if (!isIgnoredJid(jid)) {
            store._stmtUpsertContact.run(jid, '', '', name, now);
          }
        }
        store.db.exec('COMMIT;');
      } catch (err) {
        try { store.db.exec('ROLLBACK;'); } catch {}
        throw err;
      }

      // 3. Stream messages with optional media/quoted joins
      const msgCols = getColumnSet(srcDb, 'message');
      const hasMediaTable = tables.has('message_media');
      const mediaCols = hasMediaTable ? getColumnSet(srcDb, 'message_media') : new Set();
      const hasQuotedTable = tables.has('message_quoted');
      const quotedCols = hasQuotedTable ? getColumnSet(srcDb, 'message_quoted') : new Set();

      const selectParts = [
        'm._id AS row_id',
        'm.chat_row_id AS chat_row_id',
        msgCols.has('from_me') ? 'm.from_me AS from_me' : '0 AS from_me',
        msgCols.has('key_id') ? 'm.key_id AS key_id' : "'' AS key_id",
        msgCols.has('sender_jid_row_id') ? 'm.sender_jid_row_id AS sender_jid_row_id' : 'NULL AS sender_jid_row_id',
        msgCols.has('timestamp') ? 'm.timestamp AS timestamp' : '0 AS timestamp',
        msgCols.has('message_type') ? 'm.message_type AS message_type' : '0 AS message_type',
        msgCols.has('text_data') ? 'm.text_data AS text_data' : "'' AS text_data",
        hasMediaTable && mediaCols.has('mime_type') ? 'mm.mime_type AS media_mime' : "'' AS media_mime",
        hasMediaTable && mediaCols.has('file_name') ? 'mm.file_name AS media_file_name' : "'' AS media_file_name",
        hasMediaTable && mediaCols.has('media_caption') ? 'mm.media_caption AS media_caption' : "'' AS media_caption",
        hasQuotedTable && quotedCols.has('key_id') ? 'mq.key_id AS quoted_key_id' : "'' AS quoted_key_id",
        hasQuotedTable && quotedCols.has('text_data') ? 'mq.text_data AS quoted_text' : "'' AS quoted_text",
      ];
      const joins = [];
      if (hasMediaTable && mediaCols.has('message_row_id')) {
        joins.push('LEFT JOIN message_media mm ON mm.message_row_id = m._id');
      }
      if (hasQuotedTable && quotedCols.has('message_row_id')) {
        joins.push('LEFT JOIN message_quoted mq ON mq.message_row_id = m._id');
      }

      const msgSql = `SELECT ${selectParts.join(', ')} FROM message m ${joins.join(' ')} WHERE m.chat_row_id IS NOT NULL ORDER BY m._id ASC`;
      const msgStmt = srcDb.prepare(msgSql);

      const BATCH_SIZE = 5000;
      let batchCount = 0;
      store.db.exec('BEGIN IMMEDIATE;');
      try {
        for (const row of msgStmt.iterate()) {
          totalScanned += 1;
          const chat = chatByRowId.get(Number(row.chat_row_id));
          if (!chat) continue;

          const mapped = mapAndroidMessageType(row.message_type);
          const textBody = String(row.text_data || row.media_caption || '').trim();
          const mediaFileName = String(row.media_file_name || '').trim();
          let body = textBody;
          if (!body) {
            if (mapped.messageType === 'sticker') body = '[sticker]';
            else if (mapped.messageType === 'location') body = '[location]';
            else if (mapped.messageType === 'contact') body = '[contact]';
            else if (mapped.hasMedia && mediaFileName) body = mediaFileName;
            else if (!mapped.hasMedia) continue; // skip empty system/revoked housekeeping rows
          }

          const timestamp = normalizeAndroidTimestamp(row.timestamp);
          if (timestamp <= 0) continue;

          const messageId = String(row.key_id || '').trim() || `android-${row.row_id}`;
          const fromMe = Number(row.from_me) === 1 ? 1 : 0;
          const rawSender = row.sender_jid_row_id != null ? resolveJid(row.sender_jid_row_id) : '';
          const senderId = fromMe ? 'me' : (rawSender || (chat.isGroup ? '' : chat.chatId));
          const senderName = fromMe ? '' : (contactNames.get(senderId) || '');

          const res = store._stmtInsertMsg.run(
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
            String(row.media_mime || ''),
            mediaFileName,
            String(row.quoted_key_id || ''),
            String(row.quoted_text || '').slice(0, 500),
            null,
          );
          if (res.changes > 0) importedMessages += 1;
          batchCount += 1;
          if (batchCount >= BATCH_SIZE) {
            store.db.exec('COMMIT;');
            store.db.exec('BEGIN IMMEDIATE;');
            batchCount = 0;
          }
        }
        store.db.exec('COMMIT;');
      } catch (err) {
        try { store.db.exec('ROLLBACK;'); } catch {}
        throw err;
      }
    } else if (tables.has('messages')) {
      schemaKind = 'legacy';
      const msgCols = getColumnSet(srcDb, 'messages');
      if (tables.has('chat_list')) {
        const clCols = getColumnSet(srcDb, 'chat_list');
        if (clCols.has('key_remote_jid')) {
          store.db.exec('BEGIN IMMEDIATE;');
          try {
            const clRows = srcDb.prepare(
              `SELECT key_remote_jid, ${clCols.has('subject') ? 'subject' : "'' AS subject"} FROM chat_list WHERE key_remote_jid IS NOT NULL`
            ).all();
            for (const row of clRows) {
              const chatId = String(row.key_remote_jid || '').trim();
              if (isIgnoredJid(chatId)) continue;
              const isGroup = chatId.endsWith('@g.us');
              const name = String(row.subject || '').trim() || (!isGroup ? (contactNames.get(chatId) || '') : '');
              store._stmtUpsertChat.run(chatId, name, isGroup ? 1 : 0, 0, now);
              importedChats += 1;
            }
            store.db.exec('COMMIT;');
          } catch (err) {
            try { store.db.exec('ROLLBACK;'); } catch {}
            throw err;
          }
        }
      }

      const legacySql = `
        SELECT _id, key_remote_jid, key_from_me, key_id,
               ${msgCols.has('data') ? 'data' : "'' AS data"},
               ${msgCols.has('timestamp') ? 'timestamp' : '0 AS timestamp'},
               ${msgCols.has('remote_resource') ? 'remote_resource' : "'' AS remote_resource"},
               ${msgCols.has('media_wa_type') ? 'media_wa_type' : '0 AS media_wa_type'},
               ${msgCols.has('media_caption') ? 'media_caption' : "'' AS media_caption"},
               ${msgCols.has('media_mime_type') ? 'media_mime_type' : "'' AS media_mime_type"},
               ${msgCols.has('media_name') ? 'media_name' : "'' AS media_name"}
        FROM messages
        WHERE key_remote_jid IS NOT NULL
        ORDER BY _id ASC
      `;
      const BATCH_SIZE = 5000;
      let batchCount = 0;
      store.db.exec('BEGIN IMMEDIATE;');
      try {
        for (const row of srcDb.prepare(legacySql).iterate()) {
          totalScanned += 1;
          const chatId = String(row.key_remote_jid || '').trim();
          if (isIgnoredJid(chatId)) continue;
          const mapped = mapAndroidMessageType(row.media_wa_type);
          const body = String(row.data || row.media_caption || '').trim();
          if (!body && !mapped.hasMedia) continue;
          const timestamp = normalizeAndroidTimestamp(row.timestamp);
          if (timestamp <= 0) continue;
          const fromMe = Number(row.key_from_me) === 1 ? 1 : 0;
          const messageId = String(row.key_id || '').trim() || `android-legacy-${row._id}`;
          const senderId = fromMe ? 'me' : String(row.remote_resource || (chatId.endsWith('@g.us') ? '' : chatId)).trim();
          const senderName = fromMe ? '' : (contactNames.get(senderId) || '');
          store._stmtUpsertChat.run(chatId, '', chatId.endsWith('@g.us') ? 1 : 0, 0, now);
          const res = store._stmtInsertMsg.run(
            chatId,
            messageId,
            senderId,
            senderName,
            fromMe,
            timestamp,
            body || String(row.media_name || ''),
            mapped.messageType === 'other' ? 'text' : mapped.messageType,
            mapped.hasMedia,
            mapped.mediaType,
            String(row.media_mime_type || ''),
            String(row.media_name || ''),
            '',
            '',
            null,
          );
          if (res.changes > 0) importedMessages += 1;
          batchCount += 1;
          if (batchCount >= BATCH_SIZE) {
            store.db.exec('COMMIT;');
            store.db.exec('BEGIN IMMEDIATE;');
            batchCount = 0;
          }
        }
        store.db.exec('COMMIT;');
      } catch (err) {
        try { store.db.exec('ROLLBACK;'); } catch {}
        throw err;
      }
    } else {
      throw new Error('Unrecognized Android WhatsApp SQLite schema: missing both `message` and `messages` tables.');
    }

    // Recompute exact counters and date bounds across all chats
    store.recomputeAllChatStats(now);
    store.setMeta('android_backup_last_import_ts', String(now));
    store.setMeta('android_backup_last_imported_messages', String(importedMessages));

    const bounds = store.db.prepare(
      'SELECT MIN(timestamp) AS min_ts, MAX(timestamp) AS max_ts, COUNT(*) AS cnt FROM messages WHERE timestamp > 0'
    ).get();
    return {
      schemaKind,
      header: headerMeta,
      importedChats,
      importedMessages,
      totalScanned,
      archiveStats: store.stats(),
      earliestTimestamp: bounds?.min_ts || 0,
      latestTimestamp: bounds?.max_ts || 0,
    };
  } finally {
    if (srcDb) {
      try { srcDb.close(); } catch {}
    }
    if (tempDbPath) {
      try { unlinkSync(tempDbPath); } catch {}
    }
  }
}

/**
 * Infer a human-readable WhatsApp chat or group name from standard Android/iOS
 * export filenames such as:
 *   - `WhatsApp Chat with #Muzikgasm.zip`
 *   - `WhatsApp Chat - #Muzikgasm.zip`
 *   - `WhatsApp Chat with Aarav.txt`
 */
export function inferChatNameFromExportFilename(filePath) {
  const base = path.basename(String(filePath || ''), path.extname(String(filePath || ''))).trim();
  if (!base) return '';
  const stripped = base
    .replace(/^WhatsApp\s+Chat\s+(?:with|-|–)\s+/i, '')
    .replace(/\s*\(\d+\)$/, '')
    .trim();
  return stripped || base;
}

/**
 * Read a `.txt` or `.zip` WhatsApp chat export file into UTF-8 text (pure Node).
 */
export function readExportTextFromPath(filePath) {
  const resolved = path.resolve(String(filePath || '').trim());
  if (!existsSync(resolved)) {
    throw new Error(`WhatsApp export file not found: ${resolved}`);
  }
  const ext = path.extname(resolved).toLowerCase();
  if (ext === '.txt') {
    const raw = readFileSync(resolved);
    if (raw.length > MAX_EXPORT_TEXT_BYTES) {
      throw new Error('WhatsApp chat export exceeds 50 MB limit.');
    }
    return raw.toString('utf8');
  }
  if (ext === '.zip') {
    const raw = readFileSync(resolved);
    const entries = listAndExtractZipEntries(raw, { maxEntryBytes: MAX_EXPORT_TEXT_BYTES });
    const txtEntries = entries.filter(e => e.name.toLowerCase().endsWith('.txt'));
    if (txtEntries.length === 0) {
      throw new Error('No .txt chat transcript found inside ZIP archive.');
    }
    const chosen = txtEntries.find(e => path.basename(e.name).toLowerCase() === '_chat.txt') || txtEntries[0];
    return chosen.read().toString('utf8');
  }
  throw new Error(`Unsupported WhatsApp export extension "${ext}": expected .txt or .zip.`);
}
