/**
 * Bot WhatsApp de Resa Padel (Baileys).
 *
 * Garde une session WhatsApp ouverte (comme WhatsApp Web) et expose une petite API HTTP
 * réservée au site (en-tête Authorization: Bearer WA_BOT_SECRET) :
 *
 *   GET  /status   → { connected, me, qr }   (qr = image data-URL à scanner tant que le numéro n'est pas lié)
 *   POST /pair     { phone }      → { code }  (code d'appairage, alternative au QR)
 *   POST /send     { to, text }   → { ok }    (404 si le numéro n'a pas WhatsApp)
 *   POST /logout                  → délie le numéro
 *
 * Variables : WA_BOT_SECRET (obligatoire), PORT (3001), AUTH_DIR (./auth : à mettre sur un volume persistant).
 *
 * ⚠️ Baileys n'est pas une API officielle : utilise une puce dédiée, pas ton numéro perso.
 */
import crypto from 'node:crypto';
import http from 'node:http';
import fs from 'node:fs/promises';
import { setTimeout as sleep } from 'node:timers/promises';
import makeWASocket, { Browsers, DisconnectReason, fetchLatestBaileysVersion, useMultiFileAuthState } from 'baileys';
import pino from 'pino';
import QRCode from 'qrcode';

const PORT = Number(process.env.PORT || 3001);
const SECRET = process.env.WA_BOT_SECRET || '';
const AUTH_DIR = process.env.AUTH_DIR || './auth';
const HOST = process.env.HOST || '0.0.0.0';
if (!SECRET) {
  console.error('WA_BOT_SECRET est obligatoire.');
  process.exit(1);
}

const logger = pino({ level: process.env.LOG_LEVEL || 'warn' });
const state = { sock: null, connected: false, me: null, qr: null, qrImage: null, retries: 0, starting: false };

async function start() {
  if (state.starting) return;
  state.starting = true;
  try {
    const { state: auth, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
    const { version } = await fetchLatestBaileysVersion().catch(() => ({ version: undefined }));
    const sock = makeWASocket({
      auth,
      version,
      logger,
      browser: Browsers.macOS('Resa Padel'),
      markOnlineOnConnect: false, // le téléphone continue de recevoir les notifications
      syncFullHistory: false,
    });
    state.sock = sock;
    sock.ev.on('creds.update', saveCreds);
    sock.ev.on('connection.update', async ({ connection, lastDisconnect, qr }) => {
      if (qr) {
        state.qr = qr;
        state.qrImage = await QRCode.toDataURL(qr, { margin: 1, width: 320 });
        console.log('QR code prêt : ouvre /admin/whatsapp sur le site pour le scanner.');
      }
      if (connection === 'open') {
        state.connected = true;
        state.qr = state.qrImage = null;
        state.retries = 0;
        state.me = sock.user?.id?.split(':')[0]?.split('@')[0] || null;
        console.log(`WhatsApp connecté (+${state.me}).`);
      }
      if (connection === 'close') {
        state.connected = false;
        const code = lastDisconnect?.error?.output?.statusCode;
        if (code === DisconnectReason.loggedOut) {
          console.warn('Numéro délié : nouvelle liaison nécessaire.');
          await fs.rm(AUTH_DIR, { recursive: true, force: true });
          state.me = null;
        }
        const delay = Math.min(30000, 1000 * 2 ** state.retries++);
        console.warn(`Connexion fermée (code ${code}), reconnexion dans ${delay / 1000}s.`);
        setTimeout(() => { state.starting = false; start(); }, delay);
        return;
      }
    });
  } catch (e) {
    console.error('Démarrage WhatsApp échoué :', e);
    setTimeout(() => { state.starting = false; start(); }, 10000);
    return;
  }
  state.starting = false;
}

// ---------------------------------------------------------------- envoi (file d'attente + limites anti-ban)

const perRecipient = new Map(); // numéro → [timestamps]
const sentGlobal = [];
const RECIPIENT_MAX_PER_HOUR = Number(process.env.RECIPIENT_MAX_PER_HOUR || 8);
const GLOBAL_MAX_PER_MINUTE = Number(process.env.GLOBAL_MAX_PER_MINUTE || 20);
let queue = Promise.resolve();

function allowed(to) {
  const now = Date.now();
  const list = (perRecipient.get(to) || []).filter(t => now - t < 3600e3);
  while (sentGlobal.length && now - sentGlobal[0] > 60e3) sentGlobal.shift();
  if (list.length >= RECIPIENT_MAX_PER_HOUR || sentGlobal.length >= GLOBAL_MAX_PER_MINUTE) return false;
  list.push(now); perRecipient.set(to, list); sentGlobal.push(now);
  return true;
}

class HttpError extends Error { constructor(status, msg) { super(msg); this.status = status; } }

async function sendText(to, text) {
  const digits = String(to || '').replace(/\D/g, '');
  if (digits.length < 10 || digits.length > 15) throw new HttpError(400, 'numéro invalide');
  if (!text || String(text).length > 2000) throw new HttpError(400, 'texte invalide');
  if (!state.connected || !state.sock) throw new HttpError(503, 'WhatsApp non connecté');
  if (!allowed(digits)) throw new HttpError(429, "trop de messages, réessaie plus tard");

  const job = queue.then(async () => {
    const sock = state.sock;
    const [res] = await sock.onWhatsApp(digits);
    if (!res?.exists) throw new HttpError(404, "ce numéro n'a pas WhatsApp");
    const jid = res.jid;
    // comportement « humain » : petit délai + indicateur de saisie
    await sock.sendPresenceUpdate('composing', jid).catch(() => {});
    await sleep(600 + Math.random() * 900);
    await sock.sendPresenceUpdate('paused', jid).catch(() => {});
    await sock.sendMessage(jid, { text: String(text) });
    await sleep(800 + Math.random() * 1200); // espace les envois
  });
  queue = job.catch(() => {});
  return job;
}

// ---------------------------------------------------------------- HTTP

function json(res, status, body) {
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8' });
  res.end(JSON.stringify(body));
}

async function readBody(req) {
  let raw = '';
  for await (const chunk of req) { raw += chunk; if (raw.length > 10000) throw new HttpError(413, 'trop gros'); }
  try { return raw ? JSON.parse(raw) : {}; } catch { throw new HttpError(400, 'JSON invalide'); }
}

function authorized(req) {
  const h = req.headers.authorization || '';
  const a = Buffer.from(h), b = Buffer.from(`Bearer ${SECRET}`);
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}

http.createServer(async (req, res) => {
  try {
    const url = new URL(req.url, 'http://x');
    if (url.pathname === '/health') return json(res, 200, { ok: true });
    if (!authorized(req)) return json(res, 401, { error: 'non autorisé' });

    if (req.method === 'GET' && url.pathname === '/status') {
      return json(res, 200, { connected: state.connected, me: state.me, qr: state.connected ? null : state.qrImage });
    }
    if (req.method === 'POST' && url.pathname === '/send') {
      const { to, text } = await readBody(req);
      await sendText(to, text);
      return json(res, 200, { ok: true });
    }
    if (req.method === 'POST' && url.pathname === '/pair') {
      const { phone } = await readBody(req);
      if (state.connected) throw new HttpError(409, 'déjà connecté');
      if (!state.sock) throw new HttpError(503, 'pas prêt');
      const code = await state.sock.requestPairingCode(String(phone || '').replace(/\D/g, ''));
      return json(res, 200, { code });
    }
    if (req.method === 'POST' && url.pathname === '/logout') {
      await state.sock?.logout().catch(() => {});
      return json(res, 200, { ok: true });
    }
    json(res, 404, { error: 'introuvable' });
  } catch (e) {
    if (!(e instanceof HttpError)) console.error(e);
    json(res, e.status || 500, { error: e.status ? e.message : 'erreur interne' });
  }
}).listen(PORT, HOST, () => console.log(`Bot WhatsApp à l'écoute sur ${HOST}:${PORT}`));

start();
