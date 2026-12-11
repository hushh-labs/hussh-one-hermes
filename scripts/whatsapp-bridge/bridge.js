#!/usr/bin/env node
/**
 * Hermes Agent WhatsApp Bridge
 *
 * Standalone Node.js process that connects to WhatsApp via Baileys
 * and exposes HTTP endpoints for the Python gateway adapter.
 *
 * Endpoints (matches gateway/platforms/whatsapp.py expectations):
 *   GET  /messages       - Long-poll for new incoming messages
 *   POST /send           - Send a message { chatId, message, replyTo?, mentions? }
 *   POST /edit           - Edit a sent message { chatId, messageId, message }
 *   POST /send-media     - Send media natively { chatId, filePath, mediaType?, caption?, fileName?, mentions? }
 *   POST /send-location  - Send location pin { chatId, latitude, longitude, name?, address? }
 *   POST /typing         - Send typing indicator { chatId }
 *   GET  /chat/:id       - Get chat info
 *   GET  /health         - Health check
 *
 * Usage:
 *   node bridge.js --port 3000 --session ~/.hermes/whatsapp/session
 */

import { makeWASocket, useMultiFileAuthState, DisconnectReason, DEFAULT_CONNECTION_CONFIG, fetchLatestBaileysVersion, fetchLatestWaWebVersion, downloadMediaMessage, getAggregateVotesInPollMessage, decryptPollVote, getKeyAuthor, jidNormalizedUser, proto } from '@whiskeysockets/baileys';
import express from 'express';
import { Boom } from '@hapi/boom';
import pino from 'pino';
import path from 'path';
import { mkdirSync, readFileSync, writeFileSync, existsSync, readdirSync, unlinkSync } from 'fs';
import { fileURLToPath } from 'url';
import { randomBytes, createHash } from 'crypto';
import { execFileSync } from 'child_process';
import { tmpdir } from 'os';
import qrcode from 'qrcode-terminal';
import { createInterface } from 'node:readline/promises';
import { attachPasskeyFlow, loadPasskeySigner } from './passkey_socket.js';
import { matchesAllowedSender, matchesAllowedUser, matchesInboundWhatsAppGroup, parseAllowedUsers } from './allowlist.js';
import { isSelfChatJid, shouldRejectNonOwnerSelfChatEvent, shouldRejectFromMeEvent } from './self_chat_gate.js';
import { WhatsAppHistoryStore } from './history_store.js';
import { installDesktopHistorySyncConfig, importAndroidMsgstore } from './android_backup_import.js';
import { createOutboundIdTracker } from './outbound_ids.js';
import { classifyOwnerMessageGate } from './owner_message_gate.js';
import { bridgeAuthProof, createBridgeAuthMiddleware } from './bridge_auth.js';
import { installStatusAck } from './status_ack.js';
import { createDecryptHealth, REPAIR_HINT } from './session_health.js';
import {
  addMentions,
  buildPollPayload,
  createCloseBackoff,
  createReconnectScheduler,
  createVersionSelector,
  installConsoleStamps,
  pairCloseFailure,
  buildLocationPayload,
  buildTextSendPayload,
  createBoundedMessageStore,
  createQuotedMediaCache,
  deliveryStatusEvent,
  extractBridgeEvent,
  getMessageContent,
  inboundReadReceiptKeys,
  inferMediaType,
  mediaPayloadForFile,
  normalizeWhatsAppId,
  parseWaVersionOverride,
  pollCreationMessageFromPayload,
  pollUpdateForAggregation,
  writeJsonLine,
} from './bridge_helpers.js';

// First statement: helpers capture console.log as a default at call time below.
installConsoleStamps();
// Enable Desktop-class multi-year historySyncConfig whenever fresh pairing sets requireFullSync.
installDesktopHistorySyncConfig(proto);

// Parse CLI args
const args = process.argv.slice(2);
function getArg(name, defaultVal) {
  const idx = args.indexOf(`--${name}`);
  return idx !== -1 && args[idx + 1] ? args[idx + 1] : defaultVal;
}

const WHATSAPP_DEBUG =
  typeof process !== 'undefined' &&
  process.env &&
  typeof process.env.WHATSAPP_DEBUG === 'string' &&
  ['1', 'true', 'yes', 'on'].includes(process.env.WHATSAPP_DEBUG.toLowerCase());

// Opt-in: when true (and WHATSAPP_MODE === 'bot'), fromMe inbound messages
// that are NOT echoes of our own /send or /send-media calls are forwarded
// to the Python adapter with `fromOwner: true`. This lets plugins detect
// "owner just typed in this customer chat" — needed for handover / sliding
// TTL flows. Default OFF: existing deployments see no behavior change.
//
// Heuristic limitation: we distinguish bot-API-sent from owner-typed by
// looking up `key.id` in `recentlySentIds` (populated when /send returns).
// On bridge restart that set is empty, so a few in-flight bot replies may
// briefly look like owner-typed until they age out. Acceptable; we don't
// persist the set.
const FORWARD_OWNER_MESSAGES =
  typeof process !== 'undefined' &&
  process.env &&
  typeof process.env.WHATSAPP_FORWARD_OWNER_MESSAGES === 'string' &&
  ['1', 'true', 'yes', 'on'].includes(process.env.WHATSAPP_FORWARD_OWNER_MESSAGES.toLowerCase());

const SEND_READ_RECEIPTS =
  typeof process !== 'undefined' &&
  process.env &&
  typeof process.env.WHATSAPP_SEND_READ_RECEIPTS === 'string' &&
  ['1', 'true', 'yes', 'on'].includes(process.env.WHATSAPP_SEND_READ_RECEIPTS.toLowerCase());

const PORT = parseInt(getArg('port', '8473'), 10);
const SESSION_DIR = getArg('session', path.join(process.env.HOME || '~', '.hermes', 'whatsapp', 'session'));
const HISTORY_DB_PATH = process.env.HERMES_WHATSAPP_HISTORY_DB
  || path.join(path.dirname(path.resolve(SESSION_DIR)), 'history.db');
const IMPORTS_DIR = path.join(path.dirname(path.resolve(HISTORY_DB_PATH)), 'imports');
const RESYNC_HISTORY = args.includes('--resync-history')
  || ['1', 'true', 'yes', 'on'].includes(String(process.env.WHATSAPP_RESYNC_HISTORY || '').toLowerCase());
// Cache directories: the Python gateway passes the profile-aware paths via
// env (HERMES_HOME-aware, new cache/ layout).  Fall back to the legacy
// hardcoded locations for bridges launched outside the gateway.
const IMAGE_CACHE_DIR = process.env.HERMES_IMAGE_CACHE_DIR
  || path.join(process.env.HOME || '~', '.hermes', 'image_cache');
const DOCUMENT_CACHE_DIR = process.env.HERMES_DOCUMENT_CACHE_DIR
  || path.join(process.env.HOME || '~', '.hermes', 'document_cache');
const AUDIO_CACHE_DIR = process.env.HERMES_AUDIO_CACHE_DIR
  || path.join(process.env.HOME || '~', '.hermes', 'audio_cache');

// Self-hash of this script file.  Reported in /health so the Python gateway
// can detect a running bridge that predates the current bridge.js and
// restart it instead of silently reusing stale code (stale-bridge trap:
// `hermes update` updates bridge.js on disk but a long-lived bridge process
// keeps serving the old behavior forever).
let SCRIPT_HASH = '';
try {
  // bridge_auth.js is in the hash: an adapter must never adopt a bridge whose auth code is stale.
  const entryPath = fileURLToPath(import.meta.url);
  const digest = createHash('sha256');
  for (const sourcePath of [
    entryPath,
    path.join(path.dirname(entryPath), 'bridge_auth.js'),
    path.join(path.dirname(entryPath), 'self_chat_gate.js'),
    path.join(path.dirname(entryPath), 'history_store.js'),
  ]) {
    if (!existsSync(sourcePath)) continue;
    digest.update(path.basename(sourcePath));
    digest.update('\0');
    digest.update(readFileSync(sourcePath));
    digest.update('\0');
  }
  SCRIPT_HASH = digest.digest('hex').slice(0, 16);
} catch {}
const PAIR_ONLY = args.includes('--pair-only');
// Exit status the gateway adapter reads as a non-retryable "pair with a passkey first" (PASSKEY_REQUIRED_EXIT in adapter.py).
const PASSKEY_REQUIRED_EXIT = 78;
const PAIR_JSON = args.includes('--pair-json');
const PASSKEY_BROWSER = getArg('passkey-browser', '');
let WA_VERSION_OVERRIDE = null;
try {
  WA_VERSION_OVERRIDE = parseWaVersionOverride(process.env.WHATSAPP_WEB_VERSION);
} catch (error) {
  emitPairEvent({ event: 'error', error: error.message });
  if (!PAIR_JSON) console.error(error.message);
  process.exit(1);
}
let passkeySigner;
try {
  passkeySigner = await loadPasskeySigner(PASSKEY_BROWSER, {
    pairOnly: PAIR_ONLY, pairJson: PAIR_JSON, isTTY: process.stdin.isTTY,
  });
} catch (error) {
  console.error(error.message);
  process.exit(1);
}
// Per-session secret the adapter spawned us with. Loopback binding does not identify the caller:
// any local process can POST /send on this port, so every API route demands this bearer and
// /auth-proof lets the adapter verify a listener knows the secret before handing it over.
const BRIDGE_TOKEN = process.env.HERMES_WHATSAPP_BRIDGE_TOKEN || '';
const WHATSAPP_MODE = getArg('mode', process.env.WHATSAPP_MODE || 'self-chat'); // "bot" or "self-chat"
const WHATSAPP_DM_POLICY = String(process.env.WHATSAPP_DM_POLICY || 'open').trim().toLowerCase();
const WHATSAPP_GROUP_POLICY = String(process.env.WHATSAPP_GROUP_POLICY || 'pairing').trim().toLowerCase();
const ALLOWED_USERS = parseAllowedUsers(process.env.WHATSAPP_ALLOWED_USERS || '');
// Group authorization is by group JID, not by every participant's JID.  The
// Python adapter still applies group policy and mention rules after intake.
const GROUP_ALLOWED_USERS = parseAllowedUsers(process.env.WHATSAPP_GROUP_ALLOWED_USERS || '');
// Inbound trigger allowlists for self-chat mode (orthogonal to passive read archiving):
const ALLOWED_GROUPS = String(process.env.WHATSAPP_ALLOWED_GROUPS || '')
  .split(',').map(g => g.trim()).filter(Boolean);
const CONTAINER_GROUPS = Array.from(new Set(
  `${process.env.WHATSAPP_CONTAINER_GROUPS || ''},${process.env.WHATSAPP_CAPSULE_GROUPS || ''}`
    .split(',').map(g => g.trim()).filter(Boolean)
));
let GROUP_TRIGGER_TOKENS = {};
try {
  const _rawTokens = process.env.WHATSAPP_GROUP_TRIGGER_TOKENS;
  if (_rawTokens) {
    const _parsed = JSON.parse(_rawTokens);
    if (_parsed && typeof _parsed === 'object') GROUP_TRIGGER_TOKENS = _parsed;
  }
} catch (err) {
  console.error('Failed to parse WHATSAPP_GROUP_TRIGGER_TOKENS (falling back to shared triggers):', err);
}
const _groupTriggerRegexCache = new Map();
function getGroupTriggerRegex(chatId) {
  if (_groupTriggerRegexCache.has(chatId)) return _groupTriggerRegexCache.get(chatId);
  const tokens = Array.isArray(GROUP_TRIGGER_TOKENS[chatId]) ? GROUP_TRIGGER_TOKENS[chatId] : null;
  let regex;
  if (tokens && tokens.length > 0) {
    const escaped = tokens.map(t => String(t).trim()).filter(Boolean).map(t => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
    regex = escaped.length > 0
      ? new RegExp(`(?:${escaped.join('|')})(?![\\w-])`, 'i')
      : /@One\b|@husshOne\b|@hussh-one\b/i;
  } else {
    regex = /@One\b|@husshOne\b|@hussh-one\b/i;
  }
  _groupTriggerRegexCache.set(chatId, regex);
  return regex;
}
const CAPSULE_RATE_MAX = parseInt(process.env.WHATSAPP_CAPSULE_RATE_MAX || '30', 10);
const CAPSULE_RATE_WINDOW_MS = parseInt(process.env.WHATSAPP_CAPSULE_RATE_WINDOW_MS || '60000', 10);
const _capsuleRateLog = new Map();
function capsuleRateLimited(chatId, senderId) {
  const key = `${chatId}|${senderId}`;
  const now = Date.now();
  const arr = (_capsuleRateLog.get(key) || []).filter(ts => now - ts < CAPSULE_RATE_WINDOW_MS);
  if (arr.length >= CAPSULE_RATE_MAX) {
    _capsuleRateLog.set(key, arr);
    return true;
  }
  arr.push(now);
  _capsuleRateLog.set(key, arr);
  if (_capsuleRateLog.size > 500) {
    for (const [k, v] of _capsuleRateLog) {
      const pruned = v.filter(ts => now - ts < CAPSULE_RATE_WINDOW_MS);
      if (pruned.length === 0) _capsuleRateLog.delete(k);
      else _capsuleRateLog.set(k, pruned);
    }
  }
  return false;
}
// Header composition belongs exclusively to the Python Hussh delivery layer.
// The bridge transports finalized payloads and never prepends a fallback header.
const DEFAULT_REPLY_PREFIX = '';
const REPLY_PREFIX = '';
const MAX_MESSAGE_LENGTH = parseInt(process.env.WHATSAPP_MAX_MESSAGE_LENGTH || '4096', 10);
const CHUNK_DELAY_MS = parseInt(process.env.WHATSAPP_CHUNK_DELAY_MS || '300', 10);
// Per-call timeout for sock.sendMessage(). Baileys occasionally hangs forever
// when uploading media to WhatsApp servers (and, less often, on text sends),
// which pins the bridge's HTTP handler until the upstream aiohttp timeout
// fires. Fail fast instead so the gateway can surface a real error and retry.
const SEND_TIMEOUT_MS = parseInt(process.env.WHATSAPP_SEND_TIMEOUT_MS || '60000', 10);

// --- Send queue: serialise all sock.sendMessage() calls across concurrent
//     HTTP handlers so a single Baileys socket never has overlapping sends.
//     Overlapping sends are the root cause of cross-chat contamination
//     (#33360) — the WhatsApp protocol-level routing can misdeliver when
//     two sendMessage() Promises race on the same socket. ---
let _sendQueue = Promise.resolve();

function enqueueSend(fn) {
  const task = _sendQueue.then(() => fn(), () => fn());
  _sendQueue = task.catch(() => {});
  return task;
}

function sleep(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

function sendWithTimeout(chatId, payload, options = {}, timeoutMs = SEND_TIMEOUT_MS) {
  let timer;
  const timeoutPromise = new Promise((_, reject) => {
    timer = setTimeout(
      () => reject(new Error(`sendMessage timed out after ${timeoutMs / 1000}s`)),
      timeoutMs,
    );
  });
  return enqueueSend(() =>
    Promise.race([sock.sendMessage(chatId, payload, options), timeoutPromise])
      .finally(() => clearTimeout(timer))
  );
}

function formatOutgoingMessage(message) {
  // In bot mode, messages come from a different number so the prefix is
  // redundant — the sender identity is already clear.  Only prepend in
  // self-chat mode where bot and user share the same number.
  if (WHATSAPP_MODE !== 'self-chat') return message;
  return REPLY_PREFIX ? `${REPLY_PREFIX}${message}` : message;
}

function splitLongMessage(message, maxLength = MAX_MESSAGE_LENGTH) {
  const text = String(message || '');
  if (!text) return [];
  if (!Number.isFinite(maxLength) || maxLength < 1 || text.length <= maxLength) {
    return [text];
  }

  const chunks = [];
  let remaining = text;
  while (remaining.length > maxLength) {
    let splitAt = remaining.lastIndexOf('\n', maxLength);
    if (splitAt < Math.floor(maxLength / 2)) {
      splitAt = remaining.lastIndexOf(' ', maxLength);
    }
    if (splitAt < 1) splitAt = maxLength;

    chunks.push(remaining.slice(0, splitAt).trimEnd());
    remaining = remaining.slice(splitAt).trimStart();
  }
  if (remaining) chunks.push(remaining);
  return chunks;
}

function rememberSentMessage(sent, payload) {
  if (!sent?.key?.id) return;
  if (sent.message) {
    messageStore.remember(sent);
    return;
  }
  const syntheticMessage = pollCreationMessageFromPayload(payload);
  if (syntheticMessage) {
    messageStore.remember({ ...sent, message: syntheticMessage });
  }
}

function trackSentMessageId(sent) {
  rememberSentId(sent?.key?.id);
}

function redactWhatsAppId(value) {
  const raw = String(value || '').trim();
  if (!raw) return '';
  const [userPart, domainPart = ''] = raw.split('@', 2);
  const bare = userPart.split(':', 1)[0];
  const digits = bare.replace(/\D/g, '');
  const suffix = digits ? digits.slice(-4) : bare.slice(-4);
  return `${suffix ? `…${suffix}` : '…'}${domainPart ? `@${domainPart}` : ''}`;
}

function emitDebugEvent(payload) {
  if (!WHATSAPP_DEBUG) return;
  try {
    writeJsonLine({ event: 'debug', ...payload });
  } catch {}
}

mkdirSync(SESSION_DIR, { recursive: true });
let historyStore = null;
try {
  historyStore = new WhatsAppHistoryStore(HISTORY_DB_PATH);
} catch (err) {
  console.warn('[bridge] Failed to initialize persistent history store (continuing without archive):', err.message);
}
// Pending waiters for on-demand fetchMessageHistory batches keyed by chatId
const _backfillWaiters = new Map();
function notifyBackfillWaiters(chatIds, insertedCount) {
  for (const cid of chatIds) {
    const list = _backfillWaiters.get(cid);
    if (!list || list.length === 0) continue;
    while (list.length > 0) {
      const resolve = list.shift();
      try { resolve({ arrived: true, inserted: insertedCount }); } catch {}
    }
    _backfillWaiters.delete(cid);
  }
}
function waitForBackfillArrival(chatId, timeoutMs = 20000) {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (outcome) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      const list = _backfillWaiters.get(chatId);
      if (list) {
        const idx = list.indexOf(finish);
        if (idx >= 0) list.splice(idx, 1);
        if (list.length === 0) _backfillWaiters.delete(chatId);
      }
      resolve(outcome);
    };
    const timer = setTimeout(() => finish({ arrived: false, inserted: 0 }), timeoutMs);
    if (!_backfillWaiters.has(chatId)) _backfillWaiters.set(chatId, []);
    _backfillWaiters.get(chatId).push(finish);
  });
}

// Build LID → phone reverse map from session files (lid-mapping-{phone}.json)
function buildLidMap() {
  const map = {};
  try {
    for (const f of readdirSync(SESSION_DIR)) {
      const m = f.match(/^lid-mapping-(\d+)\.json$/);
      if (!m) continue;
      const phone = m[1];
      const lid = JSON.parse(readFileSync(path.join(SESSION_DIR, f), 'utf8'));
      if (lid) map[String(lid)] = phone;
    }
  } catch {}
  return map;
}
let lidToPhone = buildLidMap();

const logger = pino({ level: 'warn' });

// Message queue for polling
const messageQueue = [];
const MAX_QUEUE_SIZE = 100;

// Track recently sent message IDs.  Two purposes:
//   1. Prevent echo-back loops with media in self-chat mode.
//   2. (When WHATSAPP_FORWARD_OWNER_MESSAGES=true) distinguish our own
//      bot-API outbound messages from owner-typed messages on the linked
//      device so we can forward only the latter.
// Capacity bounded (see outbound_ids.js) to keep memory flat under
// sustained sending.
const recentlySentIds = createOutboundIdTracker(512);
const recentlyProcessedPollUpdates = createOutboundIdTracker(512);
const messageStore = createBoundedMessageStore(512);
// Bounded cache of already-downloaded inbound media, so a later reply to an
// uncaptioned photo/video/document/voice note can still surface the original
// file — see createQuotedMediaCache's doc comment in bridge_helpers.js.
const quotedMediaCache = createQuotedMediaCache(512);

function normalizePollUpdateOptions(aggregation, pollUpdateMessage, meId) {
  const selected = [];
  for (const option of aggregation || []) {
    if ((option.voters || []).length > 0 && option.name && option.name !== 'Unknown') {
      selected.push(option.name);
    }
  }
  if (selected.length > 0) return selected;

  // Fallback for already-decrypted pollUpdateMessage payloads where Baileys did
  // not have the creation message available. This may only yield hashes, but
  // keeping them in metadata is still better than dropping the vote entirely.
  const raw = pollUpdateMessage?.vote?.selectedOptions || [];
  return raw.map(option => String(option)).filter(Boolean);
}

function pollAggregationSummary(aggregation) {
  return (aggregation || []).map(option => ({
    name: option?.name || '',
    voterCount: (option?.voters || []).length,
  }));
}

function logPollUpdateDiagnostic({ sourcePath, pollId, pollCreation, pollUpdates, selectedOptions, aggregation }) {
  const firstUpdate = pollUpdates?.[0] || {};
  try {
    writeJsonLine({
      event: 'poll_update_decode',
      sourcePath,
      pollId: pollId || '',
      pollCreationFound: !!pollCreation,
      updateKeys: Object.keys(firstUpdate),
      hasVote: !!firstUpdate.vote,
      selectedOptionsLength: selectedOptions?.length || 0,
      aggregation: pollAggregationSummary(aggregation),
    });
  } catch {}
}

function enqueuePollUpdateEvent({ key, update, selectedOptions, aggregation }) {
  const chatId = normalizeWhatsAppId(key?.remoteJid || update?.pollUpdates?.[0]?.pollUpdateMessageKey?.remoteJid || '');
  const senderId = normalizeWhatsAppId(
    key?.participant
    || update?.pollUpdates?.[0]?.pollUpdateMessageKey?.participant
    || chatId
  );
  const pollId = key?.id
    || update?.pollUpdates?.[0]?.pollCreationMessageKey?.id
    || update?.pollUpdates?.[0]?.pollUpdateMessageKey?.id
    || '';
  // Only surface votes on polls Hermes itself created (tracked when
  // /send-poll returns). Arbitrary human polls in a group chat must not
  // inject agent-visible messages on every vote.
  if (!pollId || !recentlySentIds.has(pollId)) {
    if (WHATSAPP_DEBUG) {
      try { writeJsonLine({ event: 'ignored', reason: 'foreign_poll_update', pollId }); } catch {}
    }
    return;
  }
  const chosenText = selectedOptions.length ? selectedOptions.join(', ') : `[Poll update${pollId ? `: ${pollId}` : ''}]`;
  const dedupeId = `poll:${pollId}:${senderId}:${selectedOptions.join('|')}`;
  if (recentlyProcessedPollUpdates.has(dedupeId)) return;
  recentlyProcessedPollUpdates.remember(dedupeId);
  const event = {
    messageId: `${pollId || 'poll'}:update:${Date.now()}`,
    chatId,
    senderId,
    senderName: senderId.replace(/@.*/, ''),
    chatName: chatId.replace(/@.*/, ''),
    isGroup: chatId.endsWith('@g.us'),
    body: chosenText,
    hasMedia: false,
    mediaType: 'poll_update',
    mime: '',
    fileName: '',
    nativeType: 'pollUpdateMessage',
    nativeMetadata: {
      pollUpdate: {
        pollId,
        selectedOptions,
        aggregation,
      },
    },
    mediaUrls: [],
    mentionedIds: [],
    quotedMessageId: pollId,
    quotedParticipant: '',
    quotedRemoteJid: chatId,
    quotedText: '',
    hasQuotedMessage: !!pollId,
    botIds: [],
    timestamp: Math.floor(Date.now() / 1000),
  };
  messageQueue.push(event);
  if (messageQueue.length > MAX_QUEUE_SIZE) {
    messageQueue.shift();
  }
}

function rememberSentId(id) {
  recentlySentIds.remember(id);
}

// Receipts get their own bound: one reply to a large group brings a receipt per member, and in the
// shared queue that burst evicted inbound messages still waiting for the next poll.
const deliveryQueue = [];

function enqueueDeliveryStatus(args) {
  const event = deliveryStatusEvent({ ...args, isOwnSend: id => recentlySentIds.has(id) });
  if (!event) return;
  deliveryQueue.push(event);
  if (deliveryQueue.length > MAX_QUEUE_SIZE) {
    deliveryQueue.shift();
  }
}

// Process-wide, not per socket: a desynced session stays desynced across reconnects (#163178).
const decryptHealth = createDecryptHealth({ onChange: reportDecryptHealth });

function reportDecryptHealth(change) {
  const health = decryptHealth.snapshot();
  if (change === 'failing') {
    console.error(`❌ WhatsApp cannot decrypt incoming messages: ${health.failedMessages} messages failed `
      + `(${health.lastError}) and none decrypted since. The Signal session is out of sync. ${REPAIR_HINT}`);
  } else {
    console.log('✅ WhatsApp decrypted an incoming message again; session healthy.');
  }
}

// The adapter has no /health poll while running, so every /messages response carries the current state:
// a lost response or a batch the adapter abandoned is corrected by the next poll.
function decryptHealthEvent() {
  const health = decryptHealth.snapshot();
  return { event: 'session_health', ...health, hint: health.state === 'failing' ? REPAIR_HINT : '' };
}

let sock = null;
let connectionState = 'disconnected';

function emitPairEvent(event) {
  if (!PAIR_JSON) return;
  try {
    writeJsonLine({ ts: Date.now(), ...event });
  } catch {}
}

const scheduleReconnect = createReconnectScheduler(() => startSocket());
const selectWAVersion = createVersionSelector({
  override: WA_VERSION_OVERRIDE,
  fetchers: [fetchLatestBaileysVersion, fetchLatestWaWebVersion],
  fallback: DEFAULT_CONNECTION_CONFIG.version,
});
const closeBackoff = createCloseBackoff();
// What the current socket presented, for close messages and /health.
let waVersion = { version: null, source: 'not connected yet' };
let versionRefusals = 0;
const describeWaVersion = () => `WhatsApp Web ${waVersion.version ? waVersion.version.join('.') : 'unknown'} (${waVersion.source})`;

async function confirmPasskeyCode(code, signal) {
  const terminal = createInterface({ input: process.stdin, output: process.stdout });
  try {
    const answer = await terminal.question(`Does the code ${code} match your phone? [y/N] `, { signal });
    if (answer.trim().toLowerCase() !== 'y') throw new Error('Owner declined passkey confirmation');
  } finally {
    terminal.close();
  }
}

async function startSocket() {
  const hasExistingCreds = existsSync(path.join(SESSION_DIR, 'creds.json'));
  const { state, saveCreds } = await useMultiFileAuthState(SESSION_DIR);
  waVersion = await selectWAVersion();
  const { version } = waVersion;
  if (!PAIR_JSON) console.log(`Connecting with ${describeWaVersion()}.`);
  const enableBootstrapSync = Boolean(
    historyStore && historyStore.shouldEnableBootstrapSync({
      explicitResync: RESYNC_HISTORY,
      hasExistingCreds,
    })
  );

  // Keep browser[0] outside Baileys' PLATFORM_MAP ('Mac OS'/'Windows') so WebSubPlatform
  // stays WEB_BROWSER (DARWIN/WIN32 triggers immediate 428 from WhatsApp Web servers),
  // while browser[1] === 'Desktop' still sets DeviceProps.platformType = DESKTOP.
  const browserProfile = enableBootstrapSync
    ? ['Hermes Desktop', 'Desktop', '14.4.1']
    : ['Hermes Agent', 'Chrome', '120.0'];

  sock = makeWASocket({
    ...(version ? { version } : {}),
    auth: state,
    logger,
    printQRInTerminal: false,
    browser: browserProfile,
    // Latched bootstrap sync: enabled once on fresh pair or explicit --resync-history,
    // latched off after completion or 408 trip so reconnects never flap.
    syncFullHistory: enableBootstrapSync,
    // Explicitly accept all history sync batches (including ON_DEMAND and FULL).
    shouldSyncHistoryMessage: () => true,
    markOnlineOnConnect: false,
    connectTimeoutMs: 60_000,
    defaultQueryTimeoutMs: 60_000,
    keepAliveIntervalMs: 15_000,
    retryRequestDelayMs: 1_000,
    // Successes are counted where libsignal decrypts, not from upserts (Baileys also upserts local notices).
    makeSignalRepository: (...args) => decryptHealth.wrapRepository(DEFAULT_CONNECTION_CONFIG.makeSignalRepository(...args)),
    // Required for Baileys 7.x: without this, incoming messages that need
    // E2EE session re-establishment are silently dropped (msg.message === null)
    getMessage: async (key) => {
      const stored = messageStore.get(key?.id);
      if (stored && stored.message) return stored.message;
      // This is enough for Baileys to complete the retry handshake.
      return { conversation: '' };
    },
  });

  sock.ev.on('creds.update', () => { saveCreds(); lidToPhone = buildLidMap(); });
  // Passive OS-independent history archiving (completely decoupled from inbound triggers).
  if (historyStore) {
    sock.ev.on('messaging-history.set', ({ chats = [], contacts = [], messages = [], isLatest, syncType }) => {
      try {
        const inserted = historyStore.recordBatch({ chats, contacts, messages });
        if (enableBootstrapSync && (isLatest || syncType === 2 || syncType === 3 || messages.length > 0)) {
          historyStore.markBootstrapSyncCompleted();
        }
        const touchedChats = new Set();
        for (const c of chats || []) {
          if (c?.id) touchedChats.add(String(c.id));
        }
        for (const m of messages || []) {
          if (m?.key?.remoteJid) touchedChats.add(String(m.key.remoteJid));
        }
        console.log(`[bridge] history sync batch: syncType=${syncType ?? 'unknown'} chats=${chats.length} messages=${messages.length} inserted=${inserted}`);
        if (touchedChats.size > 0) notifyBackfillWaiters(touchedChats, inserted);
      } catch (err) {
        console.warn('[bridge] history sync persist warning:', err.message);
      }
    });
    sock.ev.on('chats.upsert', (chats) => {
      try { historyStore.recordBatch({ chats }); } catch {}
    });
    sock.ev.on('chats.update', (chats) => {
      try { historyStore.recordBatch({ chats }); } catch {}
    });
    sock.ev.on('contacts.upsert', (contacts) => {
      try { historyStore.recordBatch({ contacts }); } catch {}
    });
    sock.ev.on('contacts.update', (contacts) => {
      try { historyStore.recordBatch({ contacts }); } catch {}
    });
    sock.ev.on('groups.upsert', (groups) => {
      try {
        historyStore.recordBatch({
          chats: (groups || []).map(g => ({ id: g.id, name: g.subject || '', participants: g.participants || [] })),
        });
      } catch {}
    });
    sock.ev.on('groups.update', (groups) => {
      try {
        historyStore.recordBatch({
          chats: (groups || []).map(g => ({ id: g.id, name: g.subject || '', participants: g.participants || [] })),
        });
      } catch {}
    });
  }
  // Before the socket opens: the offline backlog's first <status> stanza arrives right after login.
  installStatusAck(sock);

  attachPasskeyFlow(sock, { logger, signAssertion: passkeySigner, confirmCode: confirmPasskeyCode });
  sock.ev.on('connection.update', (update) => {
    if (update.passkeyRequired && passkeySigner) {
      if (!PAIR_JSON) console.log('Complete passkey verification in the browser window.');
    } else if (update.passkeyRequired && !PAIR_ONLY && (connectionState === 'connected' || state.creds.me?.id)) {
      // A paired gateway session keeps running, whether open or still logging in after a reconnect (rc13
      // acked and ignored this request before passkey support): exiting with PASSKEY_REQUIRED_EXIT would
      // park a working gateway as non-retryable. Pair-only still fails so setup never reports a pairing
      // the server questioned.
      console.warn('WhatsApp sent a passkey request to an already connected session; ignoring it.');
    } else if (update.passkeyRequired) {
      // The dashboard's pairing watcher only understands error events; no signer is ever loaded there.
      emitPairEvent({ event: 'error', error: 'passkey_required' });
      console.error('WhatsApp requires passkey verification. Pair with --passkey-browser and a local Chrome/Edge executable.');
      process.exit(PAIR_ONLY ? 1 : PASSKEY_REQUIRED_EXIT);
    }
    if (update.passkeyError) {
      // Name and message only: the cause (missing browser, cancelled prompt, declined code, failed query)
      // is what the user needs; assertion and credential bytes never reach the error text.
      const { name, message } = update.passkeyError;
      console.error(`WhatsApp passkey verification failed: ${name || 'Error'}: ${message || 'unknown error'}`);
      process.exit(1);
    }
    const { connection, lastDisconnect, qr } = update;

    if (qr) {
      if (PAIR_JSON) {
        emitPairEvent({ event: 'qr', qr });
      } else {
        console.log('\n📱 Scan this QR code with WhatsApp on your phone:\n');
        // The QR block is multi-line art; a stamp on its first row would skew it.
        qrcode.generate(qr, { small: true }, (code) => process.stdout.write(`${code}\n`));
        console.log('\nWaiting for scan...\n');
      }
    }

    if (connection === 'close') {
      const reason = new Boom(lastDisconnect?.error)?.output?.statusCode;
      connectionState = 'disconnected';
      if (reason === 408 && enableBootstrapSync && historyStore) {
        // Trip bootstrap circuit breaker so reconnects never flap on large accounts.
        historyStore.markBootstrapSync408Tripped();
      }

      if (reason === DisconnectReason.loggedOut) {
        emitPairEvent({ event: 'error', error: 'logged_out', reason });
        if (!PAIR_JSON) {
          console.log('❌ Logged out. Delete session and restart to re-authenticate.');
        }
        process.exit(1);
      } else if (PAIR_ONLY && pairCloseFailure(reason)) {
        const error = `${pairCloseFailure(reason, lastDisconnect?.error?.message)} Tried ${describeWaVersion()}.`;
        emitPairEvent({ event: 'error', error, reason });
        if (!PAIR_JSON) console.log(`❌ ${error}`);
        process.exit(1);
      } else {
        // 515 = restart requested (common after pairing). Always reconnect.
        emitPairEvent({ event: 'disconnected', reason });
        const { delayMs, refused, hint } = closeBackoff.onClose(reason);
        versionRefusals = refused;
        if (!PAIR_JSON) {
          if (reason === 515) {
            console.log('↻ WhatsApp requested restart (code 515). Reconnecting...');
          } else if (reason === 405) {
            // A refused build, not a logout: the session stays as it is.
            console.log(`⚠️  WhatsApp refused ${describeWaVersion()} (405, ${refused} in a row). `
              + `Reconnecting in ${Math.round(delayMs / 1000)}s...`);
            if (hint) {
              console.log('   The session is kept: a 405 is not a logout, so do not re-pair. ' + (WA_VERSION_OVERRIDE
                ? 'This build is pinned by whatsapp.web_version in config.yaml: update or remove the pin, then restart the gateway.'
                : 'Run `hermes update`, or pin a current build with whatsapp.web_version in config.yaml and restart the gateway.'));
            }
          } else {
            console.log(`⚠️  Connection closed (reason: ${reason}). Reconnecting in ${Math.round(delayMs / 1000)}s...`);
          }
        }
        scheduleReconnect(delayMs);
      }
    } else if (connection === 'open') {
      connectionState = 'connected';
      closeBackoff.onOpen();
      versionRefusals = 0;
      const connectedUser = sock?.user
        ? {
            id: sock.user.id || null,
            name: sock.user.name || sock.user.verifiedName || null,
          }
        : null;
      emitPairEvent({ event: 'connected', user: connectedUser });
      if (!PAIR_JSON) {
        console.log('✅ WhatsApp connected!');
      }
      if (PAIR_ONLY) {
        if (!PAIR_JSON) {
          console.log('✅ Pairing complete. Credentials saved.');
        }
        // Give Baileys a moment to flush creds, then exit cleanly
        setTimeout(() => process.exit(0), 2000);
      }
    }
  });

  sock.ev.on('message-receipt.update', (receipts) => {
    for (const { key, receipt } of receipts || []) enqueueDeliveryStatus({ key, receipt });
  });

  sock.ev.on('messages.update', async (updates) => {
    for (const { key, update } of updates || []) {
      if (update?.status !== undefined) enqueueDeliveryStatus({ key, update });
      if (!update?.pollUpdates) continue;
      const pollCreationId = key?.id || update.pollUpdates?.[0]?.pollCreationMessageKey?.id;
      const pollCreation = messageStore.get(pollCreationId);
      let aggregation = [];
      let pollUpdates = update.pollUpdates;
      try {
        if (pollCreation) {
          const meId = jidNormalizedUser(sock.user?.id || 'me');
          pollUpdates = update.pollUpdates.map(pollUpdate => (
            pollUpdateForAggregation({
              pollUpdateMessage: pollUpdate,
              pollUpdateMessageKey: pollUpdate.pollUpdateMessageKey,
              pollCreation,
              decryptPollVote,
              getKeyAuthor,
              meId,
              pollCreatorJids: [
                jidNormalizedUser(sock.user?.lid || ''),
                jidNormalizedUser(sock.user?.id || ''),
                getKeyAuthor(pollUpdate.pollCreationMessageKey || key, jidNormalizedUser(sock.user?.lid || '')),
                getKeyAuthor(pollUpdate.pollCreationMessageKey || key, jidNormalizedUser(sock.user?.id || '')),
              ],
              voterJids: [
                normalizeWhatsAppId(pollUpdate.pollUpdateMessageKey?.participant || ''),
                normalizeWhatsAppId(pollUpdate.pollUpdateMessageKey?.remoteJid || key?.remoteJid || ''),
              ],
            }) || pollUpdate
          ));
          aggregation = getAggregateVotesInPollMessage({
            message: pollCreation.message,
            pollUpdates,
          });
        }
      } catch (err) {
        console.warn('[bridge] failed to aggregate poll update:', err.message);
      }
      const selectedOptions = normalizePollUpdateOptions(aggregation, pollUpdates?.[0]);
      logPollUpdateDiagnostic({
        sourcePath: 'messages.update',
        pollId: pollCreationId,
        pollCreation,
        pollUpdates,
        selectedOptions,
        aggregation,
      });
      enqueuePollUpdateEvent({ key, update: { ...update, pollUpdates }, selectedOptions, aggregation });
    }
  });

  sock.ev.on('messages.upsert', async ({ messages, type }) => {
    // In self-chat mode, your own messages commonly arrive as 'append' rather
    // than 'notify'. Accept both and filter agent echo-backs below.
    if (type !== 'notify' && type !== 'append') return;

    const botIds = Array.from(new Set([
      normalizeWhatsAppId(sock.user?.id),
      normalizeWhatsAppId(sock.user?.lid),
    ].filter(Boolean)));

    for (const msg of messages) {
      decryptHealth.observe(msg);
      if (!msg.message) continue;

      const chatId = msg.key.remoteJid;
      // Always passively archive text + metadata BEFORE inbound trigger gates
      // (skipping status broadcasts). Archiving never triggers the LLM.
      if (historyStore) {
        try { historyStore.recordMessage(msg); } catch {}
      }
      const senderId = msg.key.participant || chatId;
      // Baileys v7 carries the other form of the sender here (group: key.participantAlt,
      // DM: key.remoteJidAlt). A LID sender's phone twin makes a phone allowlist match with no
      // lid-mapping file yet (#63415, #72529) and is the identity Python sees, so first
      // contacts key the same session they will once the mapping exists.
      const senderAltId = normalizeWhatsAppId(msg.key.participantAlt || msg.key.remoteJidAlt || '');
      const resolvedSenderId = senderAltId.endsWith('@s.whatsapp.net') ? senderAltId : senderId;
      const isGroup = chatId.endsWith('@g.us');
      const senderNumber = resolvedSenderId.replace(/@.*/, '');
      emitDebugEvent({
        stage: 'upsert',
        type,
        fromMe: !!msg.key.fromMe,
        chatId: redactWhatsAppId(chatId),
        senderId: redactWhatsAppId(senderId),
        messageKeys: Object.keys(msg.message || {}),
      });

      // Explicit opt-out / silence prefix (@none, @no, @off, @mute) suppresses agent triggering
      // while passive archiving above already preserved the message for owner read.
      const _preContent = getMessageContent(msg);
      const _preText = String(
        _preContent.conversation
        || _preContent.extendedTextMessage?.text
        || _preContent.imageMessage?.caption
        || _preContent.videoMessage?.caption
        || ''
      ).trim();
      if (/^@(none|no|off|mute)\b/i.test(_preText)) {
        emitDebugEvent({
          stage: 'ignored',
          reason: 'opt_out_prefix',
          chatId: redactWhatsAppId(chatId),
          senderId: redactWhatsAppId(senderId),
        });
        continue;
      }

      const isAllowlistedGroup = isGroup && ALLOWED_GROUPS.includes(chatId);
      const isContainerGroup = isGroup && CONTAINER_GROUPS.includes(chatId);
      const isSelfChat = isSelfChatJid({
        chatId,
        accountId: sock.user?.id,
        accountLid: sock.user?.lid,
        isGroup,
        isAllowlisted: isAllowlistedGroup || isContainerGroup,
      });

      // Handle fromMe messages based on mode
      let fromOwner = false;
      if (msg.key.fromMe) {
        if (chatId.includes('status')) {
          emitDebugEvent({ stage: 'ignored', reason: 'from_me_status', chatId: redactWhatsAppId(chatId) });
          continue;
        }

        if (WHATSAPP_MODE === 'bot') {
          if (isGroup) {
            emitDebugEvent({ stage: 'ignored', reason: 'from_me_group', chatId: redactWhatsAppId(chatId) });
            continue;
          }
          const decision = classifyOwnerMessageGate({
            fromMe: true,
            fromOwnerEnabled: FORWARD_OWNER_MESSAGES,
            recentlySent: recentlySentIds,
            allowlistMatches: (id) => matchesAllowedUser(id, ALLOWED_USERS, SESSION_DIR),
            messageId: msg.key.id,
            chatId,
          });
          if (decision.action === 'drop_echo') continue;
          if (decision.action === 'drop_disabled') continue;
          if (decision.action === 'drop_allowlist') {
            try {
              writeJsonLine({
                event: 'ignored',
                reason: 'allowlist_mismatch_owner_chat',
                chatId,
                senderId,
              });
            } catch {}
            continue;
          }
          fromOwner = true;
        } else {
          // Self-chat mode: strict guardrail blocks non-self 1:1 DMs and unallowlisted groups.
          if (shouldRejectFromMeEvent({
            mode: WHATSAPP_MODE,
            isGroup,
            isAllowlisted: isAllowlistedGroup || isContainerGroup,
            isSelfChat,
          })) {
            emitDebugEvent({
              stage: 'ignored',
              reason: !isGroup && !isSelfChat ? 'non_self_dm_from_me_blocked' : 'unallowlisted_group_from_me_blocked',
              chatId: redactWhatsAppId(chatId),
              senderId: redactWhatsAppId(senderId),
            });
            continue;
          }
          if (isGroup && (isAllowlistedGroup || isContainerGroup)) {
            const hasTrigger = _preText.startsWith('/') || getGroupTriggerRegex(chatId).test(_preText)
              || /@One\b|@OneTeam\b|@husshOne\b|@hussh-one\b/i.test(_preText);
            if (!hasTrigger) continue;
          }
        }
      }

      // Handle !fromMe messages (from other people) based on mode.
      if (!msg.key.fromMe) {
        if (WHATSAPP_MODE === 'self-chat') {
          if (isContainerGroup) {
            const hasTrigger = _preText.startsWith('/') || getGroupTriggerRegex(chatId).test(_preText);
            if (!hasTrigger) {
              emitDebugEvent({ stage: 'ignored', reason: 'container_group_requires_tag', chatId: redactWhatsAppId(chatId) });
              continue;
            }
            if (capsuleRateLimited(chatId, resolvedSenderId)) {
              emitDebugEvent({ stage: 'ignored', reason: 'container_rate_limited', chatId: redactWhatsAppId(chatId) });
              continue;
            }
          } else if (shouldRejectNonOwnerSelfChatEvent({
            mode: WHATSAPP_MODE,
            isAllowlisted: isAllowlistedGroup,
            isSelfChat,
            isCapsuleGroup: isContainerGroup,
          })) {
            try {
              writeJsonLine({
                event: 'ignored',
                reason: 'self_chat_mode_rejects_non_self',
                chatId: redactWhatsAppId(chatId),
                senderId: redactWhatsAppId(senderId),
              });
            } catch {}
            continue;
          } else if (!isSelfChat && ALLOWED_USERS.size > 0 && !matchesAllowedSender(senderId, senderAltId, ALLOWED_USERS, SESSION_DIR)) {
            emitDebugEvent({ stage: 'ignored', reason: 'allowlist_mismatch', chatId: redactWhatsAppId(chatId) });
            continue;
          }
        } else {
          const intakeAllowed = isGroup
            ? matchesInboundWhatsAppGroup({
                chatId,
                groupPolicy: WHATSAPP_GROUP_POLICY,
                groupAllowedUsers: GROUP_ALLOWED_USERS,
                sessionDir: SESSION_DIR,
              })
            : WHATSAPP_DM_POLICY === 'pairing'
              || matchesAllowedSender(senderId, senderAltId, ALLOWED_USERS, SESSION_DIR);
          if (!intakeAllowed) {
            try {
              writeJsonLine({
                event: 'ignored',
                reason: isGroup ? 'group_policy_rejected' : 'allowlist_mismatch',
                chatId,
                senderId,
                senderAltId,
              });
            } catch {}
            continue;
          }
        }
      }

      const messageContent = getMessageContent(msg);
      if (messageContent.pollUpdateMessage) {
        const pollUpdateMessage = messageContent.pollUpdateMessage;
        const pollKey = pollUpdateMessage.pollCreationMessageKey || {
          id: pollUpdateMessage.key?.id || msg.key.id,
          remoteJid: chatId,
          participant: senderId,
        };
        const pollCreation = messageStore.get(pollKey.id);
        let aggregation = [];
        let pollUpdates = [pollUpdateMessage];
        try {
          if (pollCreation) {
            const meId = jidNormalizedUser(sock.user?.id || 'me');
            const pollUpdate = pollUpdateForAggregation({
              pollUpdateMessage,
              pollUpdateMessageKey: msg.key,
              pollCreation,
              decryptPollVote,
              getKeyAuthor,
              meId,
              pollCreatorJids: [
                jidNormalizedUser(sock.user?.lid || ''),
                jidNormalizedUser(sock.user?.id || ''),
                getKeyAuthor(pollUpdateMessage.pollCreationMessageKey || pollKey, jidNormalizedUser(sock.user?.lid || '')),
                getKeyAuthor(pollUpdateMessage.pollCreationMessageKey || pollKey, jidNormalizedUser(sock.user?.id || '')),
              ],
              voterJids: [
                normalizeWhatsAppId(msg.key?.participant || ''),
                normalizeWhatsAppId(msg.key?.remoteJid || chatId || ''),
                normalizeWhatsAppId(senderId || ''),
              ],
            });
            if (pollUpdate) pollUpdates = [pollUpdate];
            aggregation = getAggregateVotesInPollMessage({
              message: pollCreation.message,
              pollUpdates,
            });
          }
        } catch (err) {
          console.warn('[bridge] failed to aggregate poll upsert:', err.message);
        }
        const selectedOptions = normalizePollUpdateOptions(aggregation, pollUpdates[0]);
        logPollUpdateDiagnostic({
          sourcePath: 'messages.upsert',
          pollId: pollKey.id,
          pollCreation,
          pollUpdates,
          selectedOptions,
          aggregation,
        });
        enqueuePollUpdateEvent({
          key: { ...pollKey, remoteJid: pollKey.remoteJid || chatId, participant: pollKey.participant || senderId },
          update: { pollUpdates },
          selectedOptions,
          aggregation,
        });
        continue;
      }

      const event = await extractBridgeEvent({
        msg,
        chatId,
        senderId: resolvedSenderId,
        senderNumber,
        botIds,
        isGroup,
        downloadMedia: async (mediaMsg) => downloadMediaMessage(mediaMsg, 'buffer', {}, { logger, reuploadRequest: sock.updateMediaMessage }),
        cacheDirs: {
          image: IMAGE_CACHE_DIR,
          document: DOCUMENT_CACHE_DIR,
          audio: AUDIO_CACHE_DIR,
        },
        lookupQuotedMedia: (quotedChatId, quotedMessageId) => quotedMediaCache.get(quotedChatId, quotedMessageId),
      });
      event.fromOwner = fromOwner;

      // Ignore Hermes' own reply messages in self-chat mode to avoid loops.
      if (msg.key.fromMe && ((REPLY_PREFIX && event.body.startsWith(REPLY_PREFIX)) || recentlySentIds.has(msg.key.id))) {
        if (WHATSAPP_DEBUG) {
          emitDebugEvent({
            stage: 'ignored',
            reason: 'agent_echo',
            chatId: redactWhatsAppId(chatId),
            messageId: msg.key.id,
          });
        }
        continue;
      }

      // Skip empty messages (but not a bare quote-reply whose own text/media
      // is empty when the quoted message resolved to cached media).
      if (!event.body && !event.hasMedia && !event.quotedMediaUrls.length) {
        emitDebugEvent({
          stage: 'ignored',
          reason: 'empty',
          chatId: redactWhatsAppId(chatId),
          messageKeys: Object.keys(msg.message || {}),
        });
        continue;
      }

      messageStore.remember(msg);
      // Remember this message's already-downloaded media/text so a later
      // reply to it (even uncaptioned media) can resolve the original
      // content instead of seeing only a stripped-down quoted-message stub.
      quotedMediaCache.remember(chatId, msg.key.id, {
        body: event.body,
        hasMedia: event.hasMedia,
        mediaType: event.mediaType,
        mediaUrls: event.mediaUrls,
      });
      messageQueue.push(event);
      emitDebugEvent({
        stage: 'queued',
        chatId: redactWhatsAppId(chatId),
        senderId: redactWhatsAppId(senderId),
        fromOwner: !!fromOwner,
        bodyLength: event.body.length,
        hasMedia: event.hasMedia,
        mediaType: event.mediaType,
        queueLength: messageQueue.length,
      });
      if (messageQueue.length > MAX_QUEUE_SIZE) {
        messageQueue.shift();
      }
    }
  });
}

// HTTP server
const app = express();

// Host-header validation — defends against DNS rebinding.
// The bridge binds loopback-only (127.0.0.1) but a victim browser on
// the same machine could be tricked into fetching from an attacker
// hostname that TTL-flips to 127.0.0.1. Reject any request whose Host
// header doesn't resolve to a loopback alias.
// See GHSA-ppp5-vxwm-4cf7.
const _ACCEPTED_HOST_VALUES = new Set([
  'localhost',
  '127.0.0.1',
  '[::1]',
  '::1',
]);

app.use((req, res, next) => {
  const raw = (req.headers.host || '').trim();
  if (!raw) {
    return res.status(400).json({ error: 'Missing Host header' });
  }
  // Strip port suffix: "localhost:3000" → "localhost"
  const hostOnly = (raw.includes(':')
    ? raw.substring(0, raw.lastIndexOf(':'))
    : raw
  ).replace(/^\[|\]$/g, '').toLowerCase();
  if (!_ACCEPTED_HOST_VALUES.has(hostOnly)) {
    return res.status(400).json({
      error: 'Invalid Host header. Bridge accepts loopback hosts only.',
    });
  }
  next();
});

// Challenge-response identity proof: the adapter sends a fresh nonce and no credential, and
// adopts this listener only when the returned HMAC shows it already holds the session secret.
// Registered BEFORE the bearer gate so the adapter never discloses the secret to an impostor
// that bound the port first (it could otherwise replay a reflected bearer as its own proof).
app.get('/auth-proof', (req, res) => {
  const challenge = req.headers['x-hermes-bridge-challenge'];
  if (typeof challenge !== 'string' || !challenge) {
    return res.status(400).json({ error: 'Missing bridge challenge' });
  }
  res.json({ authProof: bridgeAuthProof(BRIDGE_TOKEN, challenge) });
});

// Every other route (including /health and /messages — inbound text is as sensitive as outbound)
// requires `Authorization: Bearer <HERMES_WHATSAPP_BRIDGE_TOKEN>`. JSON bodies are parsed only
// after the gate so an unauthenticated caller cannot drive the body parser.
app.use(createBridgeAuthMiddleware(BRIDGE_TOKEN));
app.use('/archive/import-export', express.json({ limit: '30mb' }));
app.use(express.json());

// Poll for new messages (long-poll style)
app.get('/messages', (req, res) => {
  const msgs = messageQueue.splice(0, messageQueue.length).concat(deliveryQueue.splice(0, deliveryQueue.length));
  msgs.push(decryptHealthEvent());
  res.json(msgs);
});

// Send a message
app.post('/send', async (req, res) => {
  if (!sock || connectionState !== 'connected') {
    return res.status(503).json({ error: 'Not connected to WhatsApp' });
  }

  const { chatId, message, replyTo, mentions } = req.body;
  if (!chatId || !message) {
    return res.status(400).json({ error: 'chatId and message are required' });
  }

  try {
    const chunks = splitLongMessage(formatOutgoingMessage(message));
    const messageIds = [];
    for (let i = 0; i < chunks.length; i += 1) {
      const { content: payload, options } = buildTextSendPayload(chunks[i], {
        chatId,
        replyTo: i === 0 ? replyTo : undefined,
        mentions: i === 0 ? mentions : undefined,
        messageStore,
      });
      const sent = await sendWithTimeout(chatId, payload, options);
      trackSentMessageId(sent);
      messageStore.remember(sent);
      if (historyStore && sent?.key?.id) {
        try {
          historyStore.recordMessage({
            key: sent.key,
            message: sent.message || { conversation: chunks[i] },
            messageTimestamp: Math.floor(Date.now() / 1000),
          });
        } catch {}
      }
      if (sent?.key?.id) messageIds.push(sent.key.id);
      if (chunks.length > 1 && i < chunks.length - 1) {
        await sleep(CHUNK_DELAY_MS);
      }
    }

    res.json({
      success: true,
      messageId: messageIds[messageIds.length - 1],
      messageIds,
    });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Edit a previously sent message
app.post('/edit', async (req, res) => {
  if (!sock || connectionState !== 'connected') {
    return res.status(503).json({ error: 'Not connected to WhatsApp' });
  }

  const { chatId, messageId, message } = req.body;
  if (!chatId || !messageId || !message) {
    return res.status(400).json({ error: 'chatId, messageId, and message are required' });
  }

  try {
    const key = { id: messageId, fromMe: true, remoteJid: chatId };
    const chunks = splitLongMessage(formatOutgoingMessage(message));
    const messageIds = [];

    await sendWithTimeout(chatId, { text: chunks[0], edit: key });
    if (chunks.length > 1) {
      for (let i = 1; i < chunks.length; i += 1) {
        const sent = await sendWithTimeout(chatId, { text: chunks[i] });
        trackSentMessageId(sent);
        if (sent?.key?.id) messageIds.push(sent.key.id);
        if (i < chunks.length - 1) {
          await sleep(CHUNK_DELAY_MS);
        }
      }
    }

    res.json({ success: true, messageIds });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Send media (image, video, document) natively
app.post('/send-media', async (req, res) => {
  if (!sock || connectionState !== 'connected') {
    return res.status(503).json({ error: 'Not connected to WhatsApp' });
  }

  const { chatId, filePath, mediaType, caption, fileName, mentions } = req.body;
  if (!chatId || !filePath) {
    return res.status(400).json({ error: 'chatId and filePath are required' });
  }

  try {
    if (!existsSync(filePath)) {
      return res.status(404).json({ error: `File not found: ${filePath}` });
    }

    const buffer = readFileSync(filePath);
    const ext = filePath.toLowerCase().split('.').pop();
    const type = mediaType || inferMediaType(ext);
    let msgPayload;

    switch (type) {
      case 'image':
        if (ext === 'gif') {
          // WhatsApp's native animated-GIF UX is an MP4 video payload with
          // gifPlayback=true. Convert when ffmpeg is available; otherwise fall
          // back to a truthful image/gif send instead of mislabeling GIF bytes
          // as video/mp4.
          let tmpGifMp4 = null;
          try {
            tmpGifMp4 = path.join(tmpdir(), `hermes_gif_${randomBytes(6).toString('hex')}.mp4`);
            execFileSync(
              'ffmpeg',
              ['-y', '-i', filePath, '-movflags', 'faststart', '-pix_fmt', 'yuv420p', '-vf', 'scale=trunc(iw/2)*2:trunc(ih/2)*2', tmpGifMp4],
              { timeout: 30000, stdio: 'pipe' }
            );
            msgPayload = {
              video: readFileSync(tmpGifMp4),
              caption: caption || undefined,
              mimetype: 'video/mp4',
              gifPlayback: true,
            };
          } catch (gifErr) {
            console.warn('[bridge] gif conversion failed, sending as image/gif:', gifErr.message);
            msgPayload = mediaPayloadForFile({ buffer, filePath, mediaType: type, caption, fileName });
          } finally {
            try { if (tmpGifMp4 && existsSync(tmpGifMp4)) unlinkSync(tmpGifMp4); } catch (_) {}
          }
        } else {
          msgPayload = mediaPayloadForFile({ buffer, filePath, mediaType: type, caption, fileName });
        }
        break;
      case 'video':
        msgPayload = mediaPayloadForFile({ buffer, filePath, mediaType: type, caption, fileName });
        break;
      case 'audio': {
        // WhatsApp only renders a native voice bubble (ptt) when the file is ogg/opus.
        // If the caller passes mp3, wav, m4a etc. (e.g. from Edge TTS / NeuTTS),
        // silently convert to ogg/opus via ffmpeg so ptt is always honoured.
        let audioBuffer = buffer;
        let audioExt = ext;
        const needsConversion = !['ogg', 'opus'].includes(ext);
        let tmpPath = null;
        if (needsConversion) {
          tmpPath = path.join(tmpdir(), `hermes_voice_${randomBytes(6).toString('hex')}.ogg`);
          try {
            execFileSync(
              'ffmpeg',
              ['-y', '-i', filePath, '-ar', '48000', '-ac', '1', '-c:a', 'libopus', tmpPath],
              { timeout: 30000, stdio: 'pipe' }
            );
            audioBuffer = readFileSync(tmpPath);
            audioExt = 'ogg';
          } catch (convErr) {
            // ffmpeg not available or conversion failed — fall back to original format
            console.warn('[bridge] ffmpeg conversion failed, sending as file attachment:', convErr.message);
          } finally {
            try { if (tmpPath && existsSync(tmpPath)) unlinkSync(tmpPath); } catch (_) {}
          }
        }
        const audioMime = (audioExt === 'ogg' || audioExt === 'opus') ? 'audio/ogg; codecs=opus' : 'audio/mpeg';
        msgPayload = { audio: audioBuffer, mimetype: audioMime, ptt: audioExt === 'ogg' || audioExt === 'opus' };
        break;
      }
      case 'document':
      default:
        msgPayload = mediaPayloadForFile({ buffer, filePath, mediaType: 'document', caption, fileName });
        break;
    }

    msgPayload = addMentions(msgPayload, mentions);

    const sent = await sendWithTimeout(chatId, msgPayload);
    trackSentMessageId(sent);
    messageStore.remember(sent);
    res.json({ success: true, messageId: sent?.key?.id });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Send poll primitive. Approval UX is intentionally not wired here; gateway
// approvals need text fallback and explicit confirmation semantics above this
// low-level transport helper.
app.post('/send-poll', async (req, res) => {
  if (!sock || connectionState !== 'connected') {
    return res.status(503).json({ error: 'Not connected to WhatsApp' });
  }

  const { chatId, question, options, selectableCount } = req.body;
  if (!chatId || !question || !Array.isArray(options)) {
    return res.status(400).json({ error: 'chatId, question, and options are required' });
  }

  try {
    const payload = buildPollPayload({ question, options, selectableCount });
    const sent = await sendWithTimeout(chatId, payload);
    trackSentMessageId(sent);
    rememberSentMessage(sent, payload);
    res.json({ success: true, messageId: sent?.key?.id });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

// Send native WhatsApp location pin
app.post('/send-location', async (req, res) => {
  if (!sock || connectionState !== 'connected') {
    return res.status(503).json({ error: 'Not connected to WhatsApp' });
  }

  const { chatId, latitude, longitude, name, address } = req.body;
  if (!chatId || latitude === undefined || longitude === undefined) {
    return res.status(400).json({ error: 'chatId, latitude, and longitude are required' });
  }

  try {
    const payload = buildLocationPayload({ latitude, longitude, name, address });
    const sent = await sendWithTimeout(chatId, payload);
    trackSentMessageId(sent);
    messageStore.remember(sent);
    res.json({ success: true, messageId: sent?.key?.id });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

// Typing indicator
app.post('/typing', async (req, res) => {
  if (!sock || connectionState !== 'connected') {
    return res.status(503).json({ error: 'Not connected' });
  }

  const { chatId } = req.body;
  if (!chatId) return res.status(400).json({ error: 'chatId required' });

  try {
    await sock.sendPresenceUpdate('composing', chatId);
    res.json({ success: true });
  } catch (err) {
    res.json({ success: false });
  }
});

// Mark an inbound message as read only after the Python adapter has accepted
// it through the authoritative DM/group/mention intake policy.
app.post('/read', async (req, res) => {
  if (!sock || connectionState !== 'connected') {
    return res.status(503).json({ error: 'Not connected' });
  }

  const receiptKeys = inboundReadReceiptKeys({
    key: req.body?.key,
    enabled: SEND_READ_RECEIPTS,
  });
  if (receiptKeys.length === 0) {
    return res.json({ success: true, marked: false });
  }

  try {
    await sock.readMessages(receiptKeys);
    return res.json({ success: true, marked: true });
  } catch (err) {
    console.warn('[bridge] failed to send read receipt:', err.message);
    return res.status(500).json({ error: 'Failed to send read receipt' });
  }
});

// Chat info
app.get('/chat/:id', async (req, res) => {
  const chatId = req.params.id;
  const isGroup = chatId.endsWith('@g.us');

  if (isGroup && sock) {
    try {
      const metadata = await sock.groupMetadata(chatId);
      if (historyStore) {
        try {
          historyStore.upsertChat({
            chatId,
            name: metadata.subject || '',
            isGroup: true,
            participantCount: (metadata.participants || []).length,
          });
        } catch {}
      }
      return res.json({
        name: metadata.subject,
        isGroup: true,
        participants: metadata.participants.map(p => p.id),
      });
    } catch {
      // Fall through to default
    }
  }

  const archived = historyStore ? historyStore.resolveChat({ chatId }) : null;
  res.json({
    name: archived?.name || chatId.replace(/@.*/, ''),
    isGroup,
    participants: [],
  });
});

// List all known chats & participating groups (merges live group subjects into SQLite archive)
app.get('/chats', async (req, res) => {
  const query = String(req.query.q || '').trim();
  const limit = Math.max(1, Math.min(200, parseInt(String(req.query.limit || '50'), 10) || 50));
  if (sock && connectionState === 'connected' && historyStore) {
    try {
      const participating = await sock.groupFetchAllParticipating();
      const groupRows = Object.values(participating || {}).map(g => ({
        id: g.id,
        name: g.subject || '',
        participants: g.participants || [],
      }));
      if (groupRows.length > 0) {
        historyStore.recordBatch({ chats: groupRows });
      }
    } catch (err) {
      if (WHATSAPP_DEBUG) console.warn('[bridge] groupFetchAllParticipating warning:', err.message);
    }
  }
  const chats = historyStore ? historyStore.listChats({ query, limit }) : [];
  res.json({ success: true, chats });
});

// Paginated archived messages by chatId or chatName
app.get('/archive/messages', async (req, res) => {
  if (!historyStore) {
    return res.status(503).json({ error: 'History archive store is unavailable' });
  }
  const chatId = String(req.query.chatId || '').trim();
  const chatName = String(req.query.chatName || '').trim();
  const limit = Math.max(1, Math.min(200, parseInt(String(req.query.limit || '50'), 10) || 50));
  const beforeTs = req.query.beforeTs ? parseInt(String(req.query.beforeTs), 10) : null;
  const afterTs = req.query.afterTs ? parseInt(String(req.query.afterTs), 10) : null;
  const order = String(req.query.order || 'asc').toLowerCase() === 'desc' ? 'desc' : 'asc';

  let chat = historyStore.resolveChat({ chatId, chatName });
  if (!chat && chatName && sock && connectionState === 'connected') {
    try {
      const participating = await sock.groupFetchAllParticipating();
      historyStore.recordBatch({
        chats: Object.values(participating || {}).map(g => ({ id: g.id, name: g.subject || '', participants: g.participants || [] })),
      });
      chat = historyStore.resolveChat({ chatName });
    } catch {}
  }
  if (!chat) {
    return res.status(404).json({ error: `Chat not found: ${chatId || chatName}` });
  }
  const messages = historyStore.getMessages({ chatId: chat.chat_id, beforeTs, afterTs, limit, order });
  res.json({
    success: true,
    chat,
    messages,
    totalArchived: chat.message_count || 0,
    earliestTimestamp: chat.earliest_message_ts || 0,
    latestTimestamp: chat.last_message_ts || 0,
  });
});

// Full-text search across archived WhatsApp messages
app.get('/archive/search', (req, res) => {
  if (!historyStore) {
    return res.status(503).json({ error: 'History archive store is unavailable' });
  }
  const query = String(req.query.q || '').trim();
  if (!query) return res.status(400).json({ error: 'q query parameter is required' });
  const chatIdParam = String(req.query.chatId || '').trim();
  const chatNameParam = String(req.query.chatName || '').trim();
  let resolvedChatId = chatIdParam || null;
  if (!resolvedChatId && chatNameParam) {
    const chat = historyStore.resolveChat({ chatName: chatNameParam });
    if (!chat) return res.status(404).json({ error: `Chat not found: ${chatNameParam}` });
    resolvedChatId = chat.chat_id;
  }
  const limit = Math.max(1, Math.min(100, parseInt(String(req.query.limit || '30'), 10) || 30));
  const matches = historyStore.searchMessages({ query, chatId: resolvedChatId, limit });
  res.json({ success: true, query, chatId: resolvedChatId, matches });
});

// Optional one-time read-only seed from local WhatsApp Desktop storage into history.db
app.post('/archive/seed-desktop', (req, res) => {
  if (!historyStore) {
    return res.status(503).json({ error: 'History archive store is unavailable' });
  }
  const force = Boolean(req.body?.force);
  const result = historyStore.seedFromWhatsAppDesktop({ force });
  res.json({ success: !result.error, ...result, archive: historyStore.stats() });
});

// Import an official WhatsApp Chat Export (.txt text payload) into history.db
app.post('/archive/import-export', (req, res) => {
  if (!historyStore) {
    return res.status(503).json({ error: 'History archive store is unavailable' });
  }
  const chatId = String(req.body?.chatId || '').trim();
  const chatName = String(req.body?.chatName || '').trim();
  const text = String(req.body?.text || '');
  const ownerName = String(req.body?.ownerName || sock?.user?.name || '').trim();
  if (!text.trim()) {
    return res.status(400).json({ error: 'text payload is required' });
  }
  if (!chatId && !chatName) {
    return res.status(400).json({ error: 'chatId or chatName is required' });
  }
  try {
    const result = historyStore.importChatExport({ chatId, chatName, text, ownerName });
    res.json({ success: true, ...result });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

// Import a full Android WhatsApp backup (msgstore.db.crypt15 + 64-digit key, or decrypted msgstore.db)
app.post('/archive/import-android-backup', (req, res) => {
  if (!historyStore) {
    return res.status(503).json({ error: 'History archive store is unavailable' });
  }
  const backupPath = String(req.body?.backupPath || '').trim();
  const keyHex = String(req.body?.keyHex || '').trim();
  const waDbPath = String(req.body?.waDbPath || '').trim();
  if (!backupPath) {
    return res.status(400).json({ error: 'backupPath is required' });
  }
  try {
    const result = importAndroidMsgstore({ store: historyStore, backupPath, keyHex, waDbPath });
    res.json({ success: true, ...result });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

// Sweep drop folder (default ~/.hermes/whatsapp/imports) for .zip/.txt chat exports or msgstore.db
app.post('/archive/import-folder', (req, res) => {
  if (!historyStore) {
    return res.status(503).json({ error: 'History archive store is unavailable' });
  }
  const folderPath = String(req.body?.folderPath || IMPORTS_DIR).trim();
  const ownerName = String(req.body?.ownerName || sock?.user?.name || '').trim();
  const archiveProcessed = req.body?.archiveProcessed !== false;
  try {
    const result = historyStore.importExportFolder({ folderPath, ownerName, archiveProcessed });
    res.json({ success: true, ...result });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

// Non-destructively merge another Hermes history.db into this archive
app.post('/archive/merge-db', (req, res) => {
  if (!historyStore) {
    return res.status(503).json({ error: 'History archive store is unavailable' });
  }
  const sourceDbPath = String(req.body?.sourceDbPath || '').trim();
  if (!sourceDbPath) {
    return res.status(400).json({ error: 'sourceDbPath is required' });
  }
  try {
    const result = historyStore.mergeHistoryDb(sourceDbPath);
    res.json({ success: true, ...result });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

// Bounded on-demand peer history backfill via Baileys sock.fetchMessageHistory()
app.post('/archive/backfill', async (req, res) => {
  if (!historyStore) {
    return res.status(503).json({ error: 'History archive store is unavailable' });
  }
  if (!sock || connectionState !== 'connected') {
    return res.status(503).json({ error: 'Not connected to WhatsApp' });
  }
  if (typeof sock.fetchMessageHistory !== 'function') {
    return res.status(501).json({ error: 'Baileys socket does not support fetchMessageHistory' });
  }
  const chatId = String(req.body?.chatId || '').trim();
  const chatName = String(req.body?.chatName || '').trim();
  const pages = Math.max(1, Math.min(5, parseInt(String(req.body?.pages || '1'), 10) || 1));
  const countPerPage = Math.max(10, Math.min(50, parseInt(String(req.body?.countPerPage || '50'), 10) || 50));

  let chat = historyStore.resolveChat({ chatId, chatName });
  if (!chat && chatName) {
    try {
      const participating = await sock.groupFetchAllParticipating();
      historyStore.recordBatch({
        chats: Object.values(participating || {}).map(g => ({ id: g.id, name: g.subject || '', participants: g.participants || [] })),
      });
      chat = historyStore.resolveChat({ chatName });
    } catch {}
  }
  if (!chat) {
    return res.status(404).json({ error: `Chat not found: ${chatId || chatName}` });
  }

  // Optional single-chat read-only delta sync from macOS WhatsApp Desktop.
  // Opt-in only (syncDesktop=true) so default phone backfill never blocks the
  // bridge event loop on macOS Group Container TCC permission prompts.
  let desktopSyncedCount = 0;
  if (req.body?.syncDesktop) {
    try {
      const delta = historyStore.syncChatFromWhatsAppDesktop({ chatId: chat.chat_id });
      if (delta.importedMessages > 0) {
        desktopSyncedCount = delta.importedMessages;
      }
    } catch {}
  }

  let totalAdded = desktopSyncedCount;
  let pagesRequested = 0;
  let timedOut = false;
  let note = '';
  for (let i = 0; i < pages; i += 1) {
    let anchor = historyStore.getOldestAnchor(chat.chat_id);
    if (!anchor && historyStore.getMeta('desktop_seed_completed') !== '1') {
      const seed = historyStore.seedFromWhatsAppDesktop();
      if (seed.importedMessages > 0) {
        totalAdded += seed.importedMessages;
        desktopSyncedCount += seed.importedMessages;
        anchor = historyStore.getOldestAnchor(chat.chat_id);
      }
    }
    if (!anchor) {
      note = 'No anchor message archived yet for this chat. WhatsApp on-demand phone backfill requires at least one archived message anchor in the chat (existing links created before local archiving do not receive past messages until a new message arrives in that chat or WhatsApp is freshly re-linked).';
      break;
    }
    const oldestKey = {
      remoteJid: chat.chat_id,
      id: anchor.message_id,
      fromMe: Boolean(anchor.from_me),
      ...(chat.is_group && anchor.sender_id && anchor.sender_id !== 'me' ? { participant: anchor.sender_id } : {}),
    };
    const waiter = waitForBackfillArrival(chat.chat_id, 20000);
    try {
      const reqId = await sock.fetchMessageHistory(countPerPage, oldestKey, anchor.timestamp * 1000);
      pagesRequested += 1;
      console.log(`[bridge] on-demand backfill requested chat=${chat.chat_id} anchor=${anchor.message_id} ts=${anchor.timestamp} reqId=${reqId || 'ok'}`);
    } catch (err) {
      note = `Peer history request failed: ${err.message}`;
      break;
    }
    const outcome = await waiter;
    totalAdded += outcome.inserted;
    if (!outcome.arrived) {
      timedOut = true;
      note = 'Primary phone did not respond with older history within 20s. WhatsApp limits companion devices to recent synced history (~1 year) and keeps older messages only on the primary phone; scroll up in WhatsApp Desktop or import an exported WhatsApp chat (.txt/.zip) for full deep history.';
      break;
    }
    if (outcome.inserted === 0) {
      note = 'Primary device returned no older messages before the current archive boundary.';
      break;
    }
  }
  const refreshed = historyStore.resolveChat({ chatId: chat.chat_id }) || chat;
  res.json({
    success: true,
    chat: refreshed,
    pagesRequested,
    newlyArchivedCount: totalAdded,
    desktopSyncedCount,
    timedOut,
    totalArchived: refreshed.message_count || 0,
    earliestTimestamp: refreshed.earliest_message_ts || 0,
    note,
  });
});

// Lazy on-demand media download for ONE explicitly requested archived message
app.post('/archive/media', async (req, res) => {
  if (!historyStore) {
    return res.status(503).json({ error: 'History archive store is unavailable' });
  }
  if (!sock || connectionState !== 'connected') {
    return res.status(503).json({ error: 'Not connected to WhatsApp' });
  }
  const chatId = String(req.body?.chatId || '').trim();
  const messageId = String(req.body?.messageId || '').trim();
  if (!chatId || !messageId) {
    return res.status(400).json({ error: 'chatId and messageId are required' });
  }
  const row = historyStore.getRawMediaMessage(chatId, messageId);
  if (!row || !row.raw_media_json) {
    return res.status(404).json({ error: 'Archived media metadata not available for this message' });
  }
  try {
    const rawMsg = JSON.parse(row.raw_media_json);
    const buf = await downloadMediaMessage(rawMsg, 'buffer', {}, { logger, reuploadRequest: sock.updateMediaMessage });
    const mediaType = row.media_type || 'document';
    const mime = row.media_mime || 'application/octet-stream';
    let targetDir = DOCUMENT_CACHE_DIR;
    let ext = '.bin';
    if (mediaType === 'image') {
      targetDir = IMAGE_CACHE_DIR;
      ext = mime.includes('png') ? '.png' : mime.includes('webp') ? '.webp' : mime.includes('gif') ? '.gif' : '.jpg';
    } else if (mediaType === 'audio' || mediaType === 'ptt') {
      targetDir = AUDIO_CACHE_DIR;
      ext = mime.includes('mp4') ? '.m4a' : '.ogg';
    } else if (mediaType === 'video') {
      targetDir = DOCUMENT_CACHE_DIR;
      ext = mime.includes('mp4') ? '.mp4' : '.mkv';
    } else if (row.media_file_name) {
      const parsedExt = path.extname(row.media_file_name);
      if (parsedExt) ext = parsedExt;
    }
    mkdirSync(targetDir, { recursive: true });
    const safeName = row.media_file_name
      ? path.basename(row.media_file_name).replace(/[^a-zA-Z0-9._-]/g, '_')
      : `${mediaType}_${randomBytes(6).toString('hex')}${ext}`;
    const filePath = path.join(targetDir, `wa_${randomBytes(4).toString('hex')}_${safeName}`);
    writeFileSync(filePath, buf);
    res.json({ success: true, filePath, mediaType, mime, fileName: safeName });
  } catch (err) {
    res.status(500).json({ error: `Failed to download media: ${err.message}` });
  }
});

// Compatibility alias backed by persistent archive store
app.get('/fetch-history', (req, res) => {
  if (!historyStore) return res.json({ success: true, messages: [] });
  const chatId = String(req.query.chatId || '').trim();
  if (!chatId) return res.status(400).json({ error: 'chatId query parameter required' });
  const limit = Math.max(1, Math.min(200, parseInt(String(req.query.limit || '50'), 10) || 50));
  const messages = historyStore.getMessages({ chatId, limit, order: 'asc' });
  res.json({ success: true, messages });
});

// Health check
app.get('/health', (req, res) => {
  const decrypt = decryptHealth.snapshot();
  res.json({
    // ``status`` stays the transport state (adoption and startup wait on it); ``healthy`` also needs decrypting sessions.
    status: connectionState,
    healthy: connectionState === 'connected' && decrypt.state === 'ok',
    decrypt,
    queueLength: messageQueue.length,
    uptime: process.uptime(),
    scriptHash: SCRIPT_HASH,
    sendReadReceipts: SEND_READ_RECEIPTS,
    waVersion: waVersion.version ? waVersion.version.join('.') : null,
    waVersionSource: waVersion.source,
    versionRefusals,
    // path.resolve, not realpath: the adapter compares against os.path.abspath, which keeps symlinks.
    session: path.resolve(SESSION_DIR),
    capabilities: { outboundMentions: true, archiveRead: Boolean(historyStore), onDemandBackfill: true },
    ...(historyStore ? { archive: historyStore.stats() } : {}),
  });
});

// Start
if (PAIR_ONLY) {
  // Pair-only mode: just connect, show QR, save creds, exit. No HTTP server.
  if (PAIR_JSON) {
    emitPairEvent({ event: 'started', session: SESSION_DIR });
  } else {
    console.log('📱 WhatsApp pairing mode');
    console.log(`📁 Session: ${SESSION_DIR}`);
    console.log();
  }
  startSocket().catch((err) => {
    emitPairEvent({ event: 'error', error: err?.message || String(err) });
    if (!PAIR_JSON) {
      console.error(err);
    }
    process.exit(1);
  });
} else {
  if (!BRIDGE_TOKEN) {
    // Refusing beats serving: without a secret every local process could read and send as the user.
    console.error('HERMES_WHATSAPP_BRIDGE_TOKEN is required; start the bridge through `hermes gateway`.');
    process.exit(1);
  }
  const server = app.listen(PORT, '127.0.0.1', () => {
    console.log(`🌉 WhatsApp bridge listening on port ${PORT} (mode: ${WHATSAPP_MODE})`);
    console.log(`📁 Session stored in: ${SESSION_DIR}`);
    if (historyStore) {
      try { mkdirSync(IMPORTS_DIR, { recursive: true, mode: 0o700 }); } catch {}
      const sweepImports = () => {
        try {
          const res = historyStore.importExportFolder({
            folderPath: IMPORTS_DIR,
            ownerName: String(sock?.user?.name || '').trim(),
            archiveProcessed: true,
          });
          if (res.filesProcessed > 0) {
            console.log(
              `[bridge] Auto-imported ${res.importedMessages} message(s) from ${res.filesProcessed} export file(s) in ${IMPORTS_DIR}.`
            );
          }
        } catch (err) {
          console.warn('[bridge] Imports folder sweep warning:', err.message);
        }
      };
      setImmediate(() => {
        sweepImports();
        try {
          const seed = historyStore.seedFromWhatsAppDesktop();
          if (seed.importedMessages > 0) {
            console.log(
              `[bridge] Seeded ${seed.importedMessages} historical WhatsApp message(s) across ${seed.importedChats} chat(s) from local WhatsApp Desktop archive.`
            );
          } else if (seed.error) {
            console.warn('[bridge] Optional local WhatsApp Desktop archive seed skipped:', seed.error);
          }
        } catch (err) {
          console.warn('[bridge] Optional local WhatsApp Desktop archive seed skipped:', err.message);
        }
      });
      setInterval(sweepImports, 60_000).unref();
    }
    if (ALLOWED_USERS.size > 0) {
      console.log(`🔒 Allowed users: ${Array.from(ALLOWED_USERS).join(', ')}`);
    } else if (WHATSAPP_MODE === 'self-chat') {
      console.log(`🔒 Self-chat mode — only your own messages to yourself are processed.`);
    } else if (WHATSAPP_MODE === 'bot' && WHATSAPP_DM_POLICY === 'pairing') {
      console.log(`🤝 WHATSAPP_DM_POLICY=pairing — unknown DMs are forwarded for gateway pairing.`);
    } else {
      console.log(`🔒 No WHATSAPP_ALLOWED_USERS set — incoming messages are rejected.`);
      console.log(`   Set WHATSAPP_ALLOWED_USERS=<phone> to authorize specific users,`);
      console.log(`   or WHATSAPP_ALLOWED_USERS=* for an explicit open bot.`);
    }
    if (WHATSAPP_MODE === 'bot' && FORWARD_OWNER_MESSAGES) {
      console.log(`👤 WHATSAPP_FORWARD_OWNER_MESSAGES=true — owner-typed messages will be forwarded with fromOwner:true`);
    }
    console.log();
    scheduleReconnect(0);
  });
  // Without this handler an EADDRINUSE (an old bridge that has not released the port yet) crashes
  // with a bare stack trace; the adapter's reconnect loop retried blind. Fail loudly and fast.
  server.on('error', (err) => {
    if (err && err.code === 'EADDRINUSE') {
      console.error(`FATAL: port ${PORT} already in use on 127.0.0.1 — another bridge or process is listening there.`);
    } else {
      console.error(`FATAL: bridge HTTP server error: ${err && err.message ? err.message : err}`);
    }
    process.exit(1);
  });
}
