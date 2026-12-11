#!/usr/bin/env node
// SPDX-FileCopyrightText: 2026 Hushh Labs
// SPDX-License-Identifier: Apache-2.0
/**
 * Standalone CLI runner for importing full WhatsApp history into history.db.
 *
 * Accepts any of:
 *   - Android encrypted backup: `msgstore.db.crypt15` (key passed via stdin/env/key-file, never logged)
 *   - Decrypted Android database: `msgstore.db`
 *   - Official WhatsApp per-chat export: `.zip` or `.txt`
 *   - Folder of exports (e.g. `~/.hermes/whatsapp/imports`)
 *   - Another Hermes `history.db` (via `--merge-db`)
 *
 * Usage:
 *   node import_cli.mjs --db ~/.hermes/whatsapp/history.db --input /path/to/msgstore.db.crypt15
 */

import { existsSync, readFileSync, statSync } from 'node:fs';
import path from 'node:path';
import { WhatsAppHistoryStore } from './history_store.js';
import {
  importAndroidMsgstore,
  inferChatNameFromExportFilename,
  readExportTextFromPath,
} from './android_backup_import.js';

const args = process.argv.slice(2);
function getArg(name, fallback = '') {
  const idx = args.indexOf(`--${name}`);
  return idx !== -1 && idx + 1 < args.length ? args[idx + 1] : fallback;
}

const dbPath = path.resolve(getArg('db', path.join(process.env.HOME || '~', '.hermes', 'whatsapp', 'history.db')));
const inputPath = path.resolve(getArg('input', ''));
const chatName = getArg('chat-name', '');
const chatId = getArg('chat-id', '');
const ownerName = getArg('owner-name', '');
const waDbPath = getArg('wa-db', '');
const keyFilePath = getArg('key-file', '');
const keyStdin = args.includes('--key-stdin');
const mergeDbFlag = args.includes('--merge-db');
const keepFiles = args.includes('--keep-files');

if (!getArg('input', '')) {
  console.error(JSON.stringify({ success: false, error: '--input <path> is required.' }));
  process.exit(2);
}

if (!existsSync(inputPath)) {
  console.error(JSON.stringify({ success: false, error: `Input path not found: ${inputPath}` }));
  process.exit(2);
}

// Read key safely from key-file or stdin (never in argv or env so process inspection cannot leak it)
let keyInput = '';
if (keyFilePath) {
  keyInput = readFileSync(path.resolve(keyFilePath));
} else if (keyStdin) {
  keyInput = readFileSync(0, 'utf8').trim();
}

const store = new WhatsAppHistoryStore(dbPath);
try {
  const st = statSync(inputPath);
  let result;
  if (st.isDirectory()) {
    result = {
      kind: 'folder',
      ...store.importExportFolder({
        folderPath: inputPath,
        ownerName,
        archiveProcessed: !keepFiles,
      }),
    };
  } else {
    const lower = inputPath.toLowerCase();
    if (mergeDbFlag) {
      result = { kind: 'merge_db', ...store.mergeHistoryDb(inputPath) };
    } else if (lower.endsWith('.crypt15') || lower.endsWith('.db') || lower.endsWith('.sqlite')) {
      result = {
        kind: 'android_msgstore',
        ...importAndroidMsgstore({
          store,
          backupPath: inputPath,
          keyHex: keyInput,
          waDbPath: waDbPath ? path.resolve(waDbPath) : '',
        }),
      };
    } else if (lower.endsWith('.zip') || lower.endsWith('.txt')) {
      const inferred = chatName || inferChatNameFromExportFilename(inputPath);
      const text = readExportTextFromPath(inputPath);
      result = {
        kind: 'chat_export',
        ...store.importChatExport({
          chatId,
          chatName: inferred,
          text,
          ownerName,
        }),
      };
    } else {
      throw new Error(
        `Unsupported file type "${path.basename(inputPath)}". Expected .crypt15, msgstore.db, .zip, .txt, or a folder.`
      );
    }
  }
  console.log(JSON.stringify({ success: true, ...result }));
} catch (err) {
  console.error(JSON.stringify({ success: false, error: err?.message || String(err) }));
  process.exit(1);
} finally {
  store.close();
}
