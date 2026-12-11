// SPDX-FileCopyrightText: 2026 Hushh Labs
// SPDX-License-Identifier: Apache-2.0
import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';

import { WhatsAppHistoryStore } from './history_store.js';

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
