// SPDX-FileCopyrightText: 2026 Hushh Labs
// SPDX-License-Identifier: Apache-2.0
import test from 'node:test';
import assert from 'node:assert/strict';
import { createCipheriv, createHash, randomBytes } from 'node:crypto';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { deflateRawSync, deflateSync } from 'node:zlib';

import { WhatsAppHistoryStore } from './history_store.js';
import {
  decryptCrypt15Buffer,
  deriveCrypt15Key,
  importAndroidMsgstore,
  inferChatNameFromExportFilename,
  installDesktopHistorySyncConfig,
} from './android_backup_import.js';

function makeTempStore(t) {
  const dir = mkdtempSync(path.join(tmpdir(), 'wa-history-test-'));
  const dbPath = path.join(dir, 'history.db');
  const store = new WhatsAppHistoryStore(dbPath);
  t.after(() => {
    store.close();
    rmSync(dir, { recursive: true, force: true });
  });
  return { dir, dbPath, store };
}

test('creates mode-0600 SQLite store, skips status broadcasts, and indexes FTS5 search', (t) => {
  const { dbPath, store } = makeTempStore(t);

  if (process.platform !== 'win32') {
    const mode = statSync(dbPath).mode & 0o777;
    assert.equal(mode, 0o600);
  }

  store.upsertChat({ chatId: '120363000111222@g.us', name: 'muzikgasm', isGroup: true, participantCount: 12 });
  assert.equal(
    store.recordMessage({
      key: { remoteJid: 'status@broadcast', id: 'status-1', fromMe: false },
      message: { conversation: 'ignore status' },
      messageTimestamp: 1700000001,
    }),
    false,
  );

  assert.equal(
    store.recordMessage({
      key: { remoteJid: '120363000111222@g.us', id: 'm1', fromMe: false, participant: '15551234567@s.whatsapp.net' },
      pushName: 'Aarav',
      message: { conversation: 'Drop the synthwave playlist link here!' },
      messageTimestamp: 1700000100,
    }),
    true,
  );
  // Deduplicate identical message ID
  assert.equal(
    store.recordMessage({
      key: { remoteJid: '120363000111222@g.us', id: 'm1', fromMe: false, participant: '15551234567@s.whatsapp.net' },
      pushName: 'Aarav',
      message: { conversation: 'Drop the synthwave playlist link here!' },
      messageTimestamp: 1700000100,
    }),
    false,
  );

  assert.equal(
    store.recordMessage({
      key: { remoteJid: '120363000111222@g.us', id: 'm2', fromMe: true },
      message: { extendedTextMessage: { text: 'Uploading the vinyl mix tonight' } },
      messageTimestamp: 1700000200,
    }),
    true,
  );

  const chat = store.resolveChat({ chatName: 'MuzikGasm' });
  assert.equal(chat.chat_id, '120363000111222@g.us');
  assert.equal(chat.message_count, 2);
  assert.equal(chat.earliest_message_ts, 1700000100);
  assert.equal(chat.last_message_ts, 1700000200);

  const anchor = store.getOldestAnchor(chat.chat_id);
  assert.equal(anchor.message_id, 'm1');
  assert.equal(anchor.timestamp, 1700000100);

  const page = store.getMessages({ chatId: chat.chat_id, beforeTs: 1700000200, limit: 10 });
  assert.equal(page.length, 1);
  assert.equal(page[0].message_id, 'm1');

  const hits = store.searchMessages({ query: 'synthwave', chatId: chat.chat_id });
  assert.equal(hits.length, 1);
  assert.equal(hits[0].message_id, 'm1');
  assert.equal(hits[0].chat_name, 'muzikgasm');
});

test('bootstrap sync latch enables once on fresh pair, latches off after completion or 408, and resets on resync', (t) => {
  const { store } = makeTempStore(t);

  // Already-paired device stays off by default (uses on-demand backfill)
  assert.equal(store.shouldEnableBootstrapSync({ explicitResync: false, hasExistingCreds: true }), false);
  // Fresh pair gets one bootstrap sync
  assert.equal(store.shouldEnableBootstrapSync({ explicitResync: false, hasExistingCreds: false }), true);

  store.markBootstrapSyncCompleted();
  assert.equal(store.shouldEnableBootstrapSync({ explicitResync: false, hasExistingCreds: false }), false);

  // Explicit resync clears the latch for one run
  assert.equal(store.shouldEnableBootstrapSync({ explicitResync: true, hasExistingCreds: true }), true);
  // 408 trips circuit breaker so reconnects never flap
  store.markBootstrapSync408Tripped();
  assert.equal(store.shouldEnableBootstrapSync({ explicitResync: false, hasExistingCreds: false }), false);
});

test('imports Android and iOS WhatsApp chat exports idempotently and deduplicates against existing rows', (t) => {
  const { store } = makeTempStore(t);
  const chatId = '919819142552-1550226736@g.us';
  store.upsertChat({ chatId, name: '#Muzikgasm', isGroup: true, participantCount: 12 });

  const exportText = [
    '2/15/19, 10:32 AM - Messages and calls are end-to-end encrypted.',
    '2/16/19, 9:15 PM - Aarav: https://youtu.be/oldTrack2019',
    'second line comment on the 2019 track',
    '[2/25/25, 8:04:25\u202fPM] Kushal: https://youtu.be/kzQTc0-iBX8',
    '3/1/20, 11:00 AM - Riya: <Media omitted>',
  ].join('\n');

  const first = store.importChatExport({
    chatId,
    chatName: '#Muzikgasm',
    text: exportText,
    ownerName: 'Kushal',
  });
  assert.equal(first.totalParsed, 2);
  assert.equal(first.importedMessages, 2);
  assert.equal(first.totalArchived, 2);

  // Re-importing the exact same export is 100% idempotent
  const second = store.importChatExport({
    chatId,
    chatName: '#Muzikgasm',
    text: exportText,
    ownerName: 'Kushal',
  });
  assert.equal(second.importedMessages, 0);
  assert.equal(second.skippedDuplicates, 2);
  assert.equal(second.totalArchived, 2);

  const hits = store.searchMessages({ query: 'oldTrack2019', chatId });
  assert.equal(hits.length, 1);
  assert.equal(hits[0].sender_name, 'Aarav');
  assert.match(hits[0].body, /second line comment/);
});

function encodeVarint(value) {
  const bytes = [];
  let v = value >>> 0;
  while (true) {
    const b = v & 0x7f;
    v >>>= 7;
    if (v) bytes.push(b | 0x80);
    else {
      bytes.push(b);
      return Buffer.from(bytes);
    }
  }
}

function makeSyntheticCrypt15(sqliteBytes, keyHex, { includeMd5 = true, extraPaddingMeta = false } = {}) {
  const aesKey = deriveCrypt15Key(keyHex);
  const iv = randomBytes(16);
  // C15IV { bytes encryption_iv = 1; }
  const c15Iv = Buffer.concat([Buffer.from([0x0a, iv.length]), iv]);
  // BackupPrefix { C15IV e2ee_key_data = 3; BackupExpiry backup_metadata = 4; }
  const metaParts = [Buffer.from([0x0a, 0x09]), Buffer.from('2.26.4.12', 'utf8')];
  if (extraPaddingMeta) {
    // Push header over 128 bytes to exercise 2-byte protobuf varint header length
    const pad = Buffer.alloc(130, 0x41);
    metaParts.push(Buffer.from([0x1a]), encodeVarint(pad.length), pad);
  }
  const metaBuf = Buffer.concat(metaParts);
  const prefix = Buffer.concat([
    Buffer.from([0x1a]), encodeVarint(c15Iv.length), c15Iv,
    Buffer.from([0x22]), encodeVarint(metaBuf.length), metaBuf,
  ]);
  const sizeVarint = encodeVarint(prefix.length);
  const compressed = deflateSync(sqliteBytes);
  const cipher = createCipheriv('aes-256-gcm', aesKey, iv);
  const ct = Buffer.concat([cipher.update(compressed), cipher.final()]);
  const tag = cipher.getAuthTag();
  const body = Buffer.concat([sizeVarint, prefix, ct, tag]);
  if (!includeMd5) return body;
  const md5 = createHash('md5').update(body).digest();
  return Buffer.concat([body, md5]);
}

function makeSimpleZip(entries) {
  const locals = [];
  const centrals = [];
  let offset = 0;
  for (const { name, data, deflate = true } of entries) {
    const nameBuf = Buffer.from(name, 'utf8');
    const raw = Buffer.isBuffer(data) ? data : Buffer.from(data, 'utf8');
    const comp = deflate ? deflateRawSync(raw) : raw;
    const method = deflate ? 8 : 0;

    const local = Buffer.alloc(30);
    local.writeUInt32LE(0x04034b50, 0);
    local.writeUInt16LE(20, 4);
    local.writeUInt16LE(method, 8);
    local.writeUInt32LE(comp.length, 18);
    local.writeUInt32LE(raw.length, 22);
    local.writeUInt16LE(nameBuf.length, 26);
    locals.push(local, nameBuf, comp);

    const central = Buffer.alloc(46);
    central.writeUInt32LE(0x02014b50, 0);
    central.writeUInt16LE(20, 4);
    central.writeUInt16LE(20, 6);
    central.writeUInt16LE(method, 10);
    central.writeUInt32LE(comp.length, 20);
    central.writeUInt32LE(raw.length, 24);
    central.writeUInt16LE(nameBuf.length, 28);
    central.writeUInt32LE(offset, 42);
    centrals.push(central, nameBuf);
    offset += 30 + nameBuf.length + comp.length;
  }
  const cdBuf = Buffer.concat(centrals);
  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(0x06054b50, 0);
  eocd.writeUInt16LE(entries.length, 8);
  eocd.writeUInt16LE(entries.length, 10);
  eocd.writeUInt32LE(cdBuf.length, 12);
  eocd.writeUInt32LE(offset, 16);
  return Buffer.concat([...locals, cdBuf, eocd]);
}

test('installDesktopHistorySyncConfig upgrades requireFullSync props idempotently without altering non-full sync', () => {
  const seen = [];
  const fakeProto = {
    DeviceProps: {
      encode(msg) {
        seen.push(msg);
        return { finish: () => Buffer.alloc(0) };
      },
    },
  };
  assert.equal(installDesktopHistorySyncConfig(fakeProto), true);
  assert.equal(installDesktopHistorySyncConfig(fakeProto), true);

  fakeProto.DeviceProps.encode({ requireFullSync: true, historySyncConfig: { supportGroupHistory: false } });
  fakeProto.DeviceProps.encode({ requireFullSync: false, historySyncConfig: { supportGroupHistory: false } });

  assert.equal(seen[0].historySyncConfig.fullSyncDaysLimit, 3650);
  assert.equal(seen[0].historySyncConfig.fullSyncSizeMbLimit, 10240);
  assert.equal(seen[0].historySyncConfig.supportGroupHistory, true);
  assert.equal(seen[0].historySyncConfig.onDemandReady, true);
  assert.equal(seen[0].historySyncConfig.completeOnDemandReady, true);
  assert.equal(seen[1].historySyncConfig.supportGroupHistory, false);
});

test('decrypts Android .crypt15 backups (including >128-byte varint headers & multifile) and imports modern msgstore.db with exact key_id deduplication', (t) => {
  const { dir, store } = makeTempStore(t);
  const chatId = '919819142552-1550226736@g.us';

  // Pre-seed one message from 2025 already synced live by Baileys
  store.upsertChat({ chatId, name: '#Muzikgasm', isGroup: true });
  store.recordMessage({
    key: { remoteJid: chatId, id: 'EXISTING-2025-ID', fromMe: false, participant: '919991112222@s.whatsapp.net' },
    pushName: 'Aarav',
    message: { conversation: 'Already synced live in 2025' },
    messageTimestamp: 1740542665,
  });

  // Build realistic modern Android msgstore.db (jid + jid_map + chat + message + message_media + message_quoted)
  const msgstorePath = path.join(dir, 'msgstore.db');
  const mdb = new DatabaseSync(msgstorePath);
  mdb.exec(`
    CREATE TABLE jid (_id INTEGER PRIMARY KEY, raw_string TEXT);
    CREATE TABLE jid_map (lid_row_id INTEGER, jid_row_id INTEGER);
    CREATE TABLE chat (_id INTEGER PRIMARY KEY, jid_row_id INTEGER, subject TEXT);
    CREATE TABLE message (
      _id INTEGER PRIMARY KEY,
      chat_row_id INTEGER,
      from_me INTEGER,
      key_id TEXT,
      sender_jid_row_id INTEGER,
      timestamp INTEGER,
      message_type INTEGER,
      text_data TEXT
    );
    CREATE TABLE message_media (message_row_id INTEGER, mime_type TEXT, file_name TEXT, media_caption TEXT);
    CREATE TABLE message_quoted (message_row_id INTEGER, key_id TEXT, text_data TEXT);
  `);
  mdb.exec(`
    INSERT INTO jid VALUES (1, '919819142552-1550226736@g.us');
    INSERT INTO jid VALUES (2, '919991112222@s.whatsapp.net');
    INSERT INTO jid VALUES (3, '123456789@lid');
    INSERT INTO jid VALUES (4, 'status@broadcast');
    INSERT INTO jid_map VALUES (3, 2);
    INSERT INTO chat VALUES (10, 1, '#Muzikgasm');
    INSERT INTO chat VALUES (11, 4, 'Status');
    INSERT INTO message VALUES (100, 10, 0, 'OLD-2019-TRACK-1', 3, 1550230000000, 0, 'First 2019 synth track https://youtu.be/first2019');
    INSERT INTO message VALUES (101, 10, 1, 'OLD-2020-TRACK-2', NULL, 1583020000000, 0, 'Replying with the acoustic cut');
    INSERT INTO message VALUES (102, 10, 0, 'EXISTING-2025-ID', 2, 1740542665000, 0, 'Already synced live in 2025');
    INSERT INTO message VALUES (103, 11, 0, 'STATUS-IGNORED', 2, 1740542700000, 0, 'Should skip status');
    INSERT INTO message_quoted VALUES (101, 'OLD-2019-TRACK-1', 'First 2019 synth track');
  `);
  mdb.close();

  // Build companion wa.db for contact display names
  const waDbPath = path.join(dir, 'wa.db');
  const wdb = new DatabaseSync(waDbPath);
  wdb.exec('CREATE TABLE wa_contacts (jid TEXT, display_name TEXT, wa_name TEXT);');
  wdb.exec("INSERT INTO wa_contacts VALUES ('919991112222@s.whatsapp.net', 'Aarav Sharma', 'Aarav');");
  wdb.close();

  const keyHex = randomBytes(32).toString('hex');
  const rawSqlite = readFileSync(msgstorePath);
  const crypt15Buf = makeSyntheticCrypt15(rawSqlite, keyHex, { includeMd5: true, extraPaddingMeta: true });
  const crypt15Path = path.join(dir, 'msgstore.db.crypt15');
  writeFileSync(crypt15Path, crypt15Buf);

  // Wrong key must fail closed
  assert.throws(
    () => decryptCrypt15Buffer(crypt15Buf, '0'.repeat(64)),
    /authentication tag mismatch/i,
  );

  // Multifile backup (without trailing MD5) also decrypts cleanly
  const multifileBuf = makeSyntheticCrypt15(rawSqlite, keyHex, { includeMd5: false });
  const decMulti = decryptCrypt15Buffer(multifileBuf, keyHex);
  assert.equal(decMulti.sqliteBytes.subarray(0, 15).toString('ascii'), 'SQLite format 3');

  // Import encrypted .crypt15 with 64-digit key (including dashes/spaces formatting)
  const spacedKey = keyHex.match(/.{1,4}/g).join(' ');
  const res = importAndroidMsgstore({ store, backupPath: crypt15Path, keyHex: spacedKey, waDbPath });
  assert.equal(res.schemaKind, 'modern');
  assert.equal(res.header.appVersion, '2.26.4.12');
  // 2 net-new (2019 + 2020), EXISTING-2025-ID deduplicated, status skipped
  assert.equal(res.importedMessages, 2);

  const chat = store.resolveChat({ chatId });
  assert.equal(chat.message_count, 3);
  assert.equal(chat.earliest_message_ts, 1550230000);

  const hits = store.searchMessages({ query: 'first2019', chatId });
  assert.equal(hits.length, 1);
  assert.equal(hits[0].sender_id, '919991112222@s.whatsapp.net');
  assert.equal(hits[0].sender_name, 'Aarav Sharma');
});

test('merges another Hermes history.db and sweeps watched export drop folders idempotently', (t) => {
  const { dir, store } = makeTempStore(t);
  const chatId = '919819142552-1550226736@g.us';
  store.upsertChat({ chatId, name: '#Muzikgasm', isGroup: true });
  store.recordMessage({
    key: { remoteJid: chatId, id: 'LIVE-1', fromMe: true },
    message: { conversation: 'Live 2026 message' },
    messageTimestamp: 1796857996,
  });

  // 1. Merge another Hermes history.db (e.g. 3-year Desktop probe archive)
  const probeDbPath = path.join(dir, 'probe-history.db');
  const probeStore = new WhatsAppHistoryStore(probeDbPath);
  probeStore.upsertChat({ chatId, name: '#Muzikgasm', isGroup: true });
  probeStore.recordMessage({
    key: { remoteJid: chatId, id: 'PROBE-2023', fromMe: false, participant: '91999@s.whatsapp.net' },
    pushName: 'Riya',
    message: { conversation: 'Dec 2023 track from Desktop sync' },
    messageTimestamp: 1703667101,
  });
  probeStore.recordMessage({
    key: { remoteJid: chatId, id: 'LIVE-1', fromMe: true },
    message: { conversation: 'Live 2026 message' },
    messageTimestamp: 1796857996,
  });
  probeStore.close();

  const merged = store.mergeHistoryDb(probeDbPath);
  assert.equal(merged.importedMessages, 1);
  assert.equal(store.resolveChat({ chatId }).message_count, 2);

  // 2. Sweep watched drop folder containing a zipped per-chat export
  assert.equal(inferChatNameFromExportFilename('/tmp/WhatsApp Chat with #Muzikgasm.zip'), '#Muzikgasm');
  assert.equal(inferChatNameFromExportFilename('/tmp/WhatsApp Chat - K2MR (1).zip'), 'K2MR');

  const dropDir = path.join(dir, 'imports');
  mkdirSync(dropDir, { recursive: true });
  const zipBytes = makeSimpleZip([
    { name: '_chat.txt', data: '2/16/19, 9:15 PM - Aarav: Day one 2019 anthem\n' },
  ]);
  const dropZip = path.join(dropDir, 'WhatsApp Chat with #Muzikgasm.zip');
  writeFileSync(dropZip, zipBytes);

  const sweep = store.importExportFolder({ folderPath: dropDir, ownerName: 'Kushal', archiveProcessed: true });
  assert.equal(sweep.filesProcessed, 1);
  assert.equal(sweep.importedMessages, 1);
  assert.equal(existsSync(dropZip), false);
  assert.equal(existsSync(path.join(dropDir, 'processed', 'WhatsApp Chat with #Muzikgasm.zip')), true);
  assert.equal(store.resolveChat({ chatId }).message_count, 3);
  assert.equal(store.searchMessages({ query: 'anthem', chatId }).length, 1);
});
