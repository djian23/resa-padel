"""Resa Padel : site de réservation de terrains de padel.

Les disponibilités sont lues en direct sur l'API publique Anybuddy (voir anybuddy_dispo.py),
affichées avec la remise Resa Padel, et les clients envoient une demande de réservation
que l'admin confirme ou refuse depuis /admin.
"""

import csv
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path

from werkzeug.security import check_password_hash, generate_password_hash
from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, session, url_for

import anybuddy_dispo as ab
import whatsapp as wa

BASE = Path(__file__).parent
DATA = BASE / "data"
DB_PATH = Path(os.environ.get("DATABASE_PATH", DATA / "resa_padel.db"))

DISCOUNT = float(os.environ.get("DISCOUNT_PERCENT", "25"))  # remise affichée au client
COST_DISCOUNT = float(os.environ.get("COST_DISCOUNT_PERCENT", "50"))  # remise obtenue via le Discord
DAYS_AHEAD = int(os.environ.get("DAYS_AHEAD", "14"))  # jours réservables
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
SITE_URL = os.environ.get("SITE_URL", "").rstrip("/")
CACHE_TTL = 300  # 5 min, comme demandé par la doc Anybuddy

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "1" if SITE_URL.startswith("https") else "0") == "1",
    PERMANENT_SESSION_LIFETIME=timedelta(days=90),
)
DEV_SHOW_CODE = os.environ.get("DEV_SHOW_CODE") == "1" and not wa.configured()  # tests uniquement

STATUSES = {"en_attente": "En attente", "confirmee": "Confirmée", "refusee": "Refusée", "annulee": "Annulée"}


# --------------------------------------------------------------------------- clubs


def _norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def load_clubs():
    """Clubs proposés sur le site.

    data/clubs_resa.json (prioritaire) : les clubs de la liste du Discord, générés par
    `python3 scripts/import_clubs.py`. Sinon, data/clubs_padel_france.csv : tous les clubs padel
    partenaires Anybuddy en France (`python3 anybuddy_dispo.py --list-clubs -o data/clubs_padel_france.csv`).
    """
    clubs = {}
    resa = DATA / "clubs_resa.json"
    if resa.exists():
        for r in json.loads(resa.read_text(encoding="utf-8")):
            clubs[r["id"]] = {
                "id": r["id"], "name": r["name"], "city": r.get("city") or "", "postal_code": r.get("postal_code") or "",
                "departement": r.get("departement") or "", "region": r.get("region") or "",
                "lat": r.get("lat"), "lon": r.get("lon"),
            }
    else:
        with open(DATA / "clubs_padel_france.csv", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                clubs[r["club_id"]] = {
                    "id": r["club_id"], "name": (r["club"] or r["club_id"]).strip(), "city": r["ville"] or "",
                    "postal_code": r["code_postal"] or "", "departement": (r["code_postal"] or "")[:2], "region": "",
                    "lat": float(r["lat"]) if r["lat"] else None, "lon": float(r["lon"]) if r["lon"] else None,
                }
    for c in clubs.values():
        c["search"] = _norm(f"{c['name']} {c['city']} {c['postal_code']} {c['departement']} {c['region']}")
    return clubs


CLUBS = load_clubs()


# --------------------------------------------------------------------------- cache API

_cache, _cache_lock = {}, threading.Lock()


def cached(key, fn):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
    value = fn()
    with _cache_lock:
        _cache[key] = (now, value)
    return value


def client_price(cents):
    """Prix client en euros, arrondi à l'euro."""
    return int(round(cents / 100 * (1 - DISCOUNT / 100)))


def club_slots(club_id, day):
    """Créneaux libres d'un club pour un jour, groupés par heure."""

    _, courts, _ = cached(("details", club_id), lambda: ab.center_details(club_id))
    raw = cached((club_id, day.isoformat()), lambda: ab.availabilities(club_id, day, day, "padel"))
    now = datetime.now()
    hours = []
    for slot in raw:
        start = slot["startDateTime"]
        if datetime.fromisoformat(start) <= now:
            continue
        options = {}
        for s in slot.get("services", []):
            price = s.get("discountPrice") or s.get("price") or 0
            if not price:
                continue
            court = courts.get(s["id"], "Terrain")
            single = "single" in court.lower()  # terrain pour 2 joueurs
            opt = options.setdefault((s.get("duration"), single), {
                "duration": s.get("duration"), "single": single, "price": None, "original": None, "courts": []})
            opt["courts"].append({"id": s["id"], "name": court})
            if opt["price"] is None or client_price(price) < opt["price"]:
                opt["price"], opt["original"] = client_price(price), int(round(price / 100))
                opt["courts"].insert(0, opt["courts"].pop())  # le terrain le moins cher en premier
        if options:
            hours.append({"time": start[11:16], "options": sorted(options.values(), key=lambda o: (o["single"], o["duration"]))})
    return hours


def slot_is_available(club_id, day, hhmm, duration, service_id):
    """Revérifie en direct (sans cache) qu'un créneau est toujours libre. Renvoie le prix Anybuddy en centimes."""
    for slot in ab.availabilities(club_id, day, day, "padel"):
        if slot["startDateTime"][11:16] != hhmm:
            continue
        for s in slot.get("services", []):
            if s["id"] == service_id and s.get("duration") == duration:
                return s.get("discountPrice") or s.get("price") or 0
    return None


# --------------------------------------------------------------------------- base de données


def db():
    if "db" not in g:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_):
    conn = g.pop("db", None)
    if conn:
        conn.close()


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS demandes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token TEXT UNIQUE NOT NULL,
                created_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'en_attente',
                club_id TEXT NOT NULL,
                club_name TEXT NOT NULL,
                day TEXT NOT NULL,
                time TEXT NOT NULL,
                duration INTEGER NOT NULL,
                service_id TEXT NOT NULL,
                court_name TEXT,
                price_anybuddy INTEGER,
                price_client INTEGER NOT NULL,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                email TEXT,
                note TEXT,
                admin_message TEXT,
                updated_at TEXT
            )"""
        )
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT UNIQUE,
                name TEXT,
                email TEXT,
                password_hash TEXT,
                created_at TEXT NOT NULL,
                last_login TEXT
            );
            CREATE TABLE IF NOT EXISTS otps (
                phone TEXT PRIMARY KEY,
                code_hash TEXT NOT NULL,
                expires_at REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                sent_at REAL NOT NULL,
                sent_count INTEGER NOT NULL DEFAULT 1,
                window_start REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS favorites (
                user_id INTEGER NOT NULL,
                club_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (user_id, club_id)
            );
            """
        )
        ucols = {r[1]: r for r in conn.execute("PRAGMA table_info(users)")}
        if ucols["phone"][3] or "password_hash" not in ucols:  # ancienne table : téléphone obligatoire
            conn.executescript(
                """
                CREATE TABLE users_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, phone TEXT UNIQUE, name TEXT, email TEXT,
                    password_hash TEXT, created_at TEXT NOT NULL, last_login TEXT);
                INSERT INTO users_new (id, phone, name, email, created_at, last_login)
                    SELECT id, phone, name, NULLIF(lower(email), ''), created_at, last_login FROM users;
                DROP TABLE users;
                ALTER TABLE users_new RENAME TO users;
                """
            )
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_email ON users(email) WHERE email IS NOT NULL")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(demandes)")}
        if "user_id" not in cols:
            conn.execute("ALTER TABLE demandes ADD COLUMN user_id INTEGER")
        if "phone_norm" not in cols:
            conn.execute("ALTER TABLE demandes ADD COLUMN phone_norm TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS demandes_user ON demandes(user_id)")


init_db()


# --------------------------------------------------------------------------- notifications


def notify_discord(content=None, embeds=None):
    if not DISCORD_WEBHOOK_URL:
        return
    payload = {"allowed_mentions": {"parse": []}}
    if content:
        payload["content"] = content[:1900]
    if embeds:
        payload["embeds"] = embeds

    def send():
        try:
            req = urllib.request.Request(
                DISCORD_WEBHOOK_URL,
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json", "User-Agent": "ResaPadel/1.0"},
            )
            urllib.request.urlopen(req, timeout=10).close()
        except Exception as e:  # une notif ratée ne doit pas casser la demande
            app.logger.warning("Webhook Discord en échec : %s", e)

    threading.Thread(target=send, daemon=True).start()


def fmt_heure(hhmm):
    """'21:00' → '21h', '21:30' → '21h30'"""
    h, m = hhmm.split(":")
    return f"{int(h)}h" + (m if m != "00" else "")


def resa_embed(d, club_city=""):
    """Notification Discord au format du formulaire de réservation (une case par champ, prête à copier)."""
    start = datetime.fromisoformat(f"{d['day']}T{d['time']}")
    end = start + timedelta(minutes=d["duration"])

    def box(v):  # valeur dans une case grise, comme le formulaire
        v = str(v or "—").replace("`", "'")
        return f"```{v[:1000]}```"

    simple = "single" in (d["court_name"] or "").lower()
    fields = [
        ("Terrain (Simple ou Double)", "Simple" if simple else "Double"),
        ("Date", start.strftime("%d/%m/%Y")),
        ("Horaire et durée", f"{fmt_heure(d['time'])}-{fmt_heure(end.strftime('%H:%M'))}"),
        ("Nom de l'enseigne Padel", d["club_name"]),
        ("Prénom pour la réservation", d["name"]),
    ]
    return {
        "title": f"🎾 Nouvelle réservation — {d['club_name']}" + (f" ({club_city})" if club_city else ""),
        "url": (SITE_URL or request.url_root.rstrip("/")) + url_for("admin"),
        "color": 0xF0B232,
        "fields": [{"name": n, "value": box(v), "inline": False} for n, v in fields],
    }


def notify_client(d):
    """Prévient le client sur WhatsApp quand sa demande est confirmée ou refusée (en arrière-plan)."""
    phone = d["phone_norm"] or wa.normalize_phone(d["phone"])
    if not phone or wa.provider() != "baileys":
        return False
    link = (SITE_URL or request.url_root.rstrip("/")) + url_for("demande", token=d["token"])
    when = f"{fmt_jour(d['day'])} à {d['time']} ({fmt_duree(d['duration'])})"
    first = (d["name"] or "").split(" ")[0]
    if d["status"] == "confirmee":
        text = (f"✅ *C'est réservé{', ' + first if first else ''} !*\n\n🎾 {d['club_name']}\n📅 {when}"
                + (f"\n🏟️ {d['court_name']}" if d["court_name"] else "")
                + (f"\n💶 {d['price_client']} €" if d["price_client"] else "")
                + (f"\n\n📝 {d['admin_message']}" if d["admin_message"] else "")
                + f"\n\nTous les détails : {link}\nBon match !")
    else:
        text = (f"😕 Désolé{' ' + first if first else ''}, on n'a pas pu obtenir ton créneau du {when} "
                f"au {d['club_name']}."
                + (f"\n\n📝 {d['admin_message']}" if d["admin_message"] else "")
                + f"\n\nChoisis un autre horaire : {link}")

    def send():
        try:
            wa.send_text(phone, text)
        except Exception as e:
            app.logger.warning("Notif WhatsApp client #%s : %s", d["id"], e)

    threading.Thread(target=send, daemon=True).start()
    return True


# --------------------------------------------------------------------------- helpers


def available_days():
    today = date.today()
    return [today + timedelta(days=i) for i in range(DAYS_AHEAD)]


JOURS = ["lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim."]
MOIS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]


@app.template_filter("jour")
def fmt_jour(d):
    if isinstance(d, str):
        d = date.fromisoformat(d)
    return f"{JOURS[d.weekday()]} {d.day} {MOIS[d.month - 1]}"


@app.template_filter("duree")
def fmt_duree(m):
    m = int(m)
    return f"{m // 60}h{m % 60:02d}" if m % 60 else f"{m // 60}h"


@app.template_global()
def margin(d):
    """Marge estimée sur une demande, en euros : prix client - coût Discord."""
    if not d["price_anybuddy"]:
        return None
    return d["price_client"] - round(d["price_anybuddy"] / 100 * (1 - COST_DISCOUNT / 100))


@app.template_global()
def anybuddy_link(d):
    return ab.booking_link(d["club_id"], "padel", f"{d['day']}T{d['time']}", d["duration"], d["service_id"])


@app.context_processor
def inject():
    return {"discount": int(DISCOUNT) if DISCOUNT.is_integer() else DISCOUNT, "statuses": STATUSES,
            "user": g.get("user"), "pretty_phone": wa.pretty_phone}


def parse_day(value):
    try:
        d = date.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return d if d in available_days() else None


def get_setting(key, default=None):
    row = db().execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key, value):
    db().execute(
        "INSERT INTO settings (key, value, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, value, datetime.now().isoformat(timespec="seconds")),
    )


def admin_password_ok(pw):
    """Mot de passe admin : celui défini depuis /admin/securite (haché en base) s'il existe,
    sinon la variable ADMIN_PASSWORD. ADMIN_PASSWORD_RESET=1 force la variable (secours en cas d'oubli)."""
    stored = get_setting("admin_password_hash")
    if stored and os.environ.get("ADMIN_PASSWORD_RESET") != "1":
        return check_password_hash(stored, pw)
    return bool(ADMIN_PASSWORD) and secrets.compare_digest(pw.encode(), ADMIN_PASSWORD.encode())


def admin_session_version():
    return get_setting("admin_version", "1")


def admin_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        # une session admin ouverte avant un changement de mot de passe n'est plus valable
        if not session.get("admin") or session.get("admin_v") != admin_session_version():
            session.pop("admin", None)
            return redirect(url_for("admin_login", next=request.path))
        return fn(*a, **kw)

    return wrapper


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


def check_csrf():
    sent = request.form.get("csrf") or request.headers.get("X-CSRF", "")
    if not secrets.compare_digest(sent, session.get("csrf", "")):
        abort(400, "Jeton de sécurité invalide, recharge la page.")


# --------------------------------------------------------------------------- comptes clients

OTP_TTL = 10 * 60  # validité du code
OTP_MAX_ATTEMPTS = 5
OTP_RESEND_DELAY = 45  # secondes entre deux envois
OTP_MAX_PER_HOUR = 5
_ip_hits, _ip_lock = {}, threading.Lock()


def _code_hash(phone, code):
    return hmac.new(app.secret_key.encode(), f"{phone}:{code}".encode(), hashlib.sha256).hexdigest()


def client_ip():
    """IP du visiteur. Derrière le proxy Railway, c'est la DERNIÈRE entrée de X-Forwarded-For
    (ajoutée par le proxy) : les précédentes peuvent être inventées par le client."""
    if os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("TRUST_PROXY") == "1":
        xff = [x.strip() for x in request.headers.get("X-Forwarded-For", "").split(",") if x.strip()]
        if xff:
            return xff[-1]
    return request.remote_addr or ""


def _ip_allowed(limit=20, window=3600):
    ip = client_ip()
    now = time.time()
    with _ip_lock:
        hits = [t for t in _ip_hits.get(ip, []) if now - t < window]
        if len(hits) >= limit:
            _ip_hits[ip] = hits
            return False
        hits.append(now)
        _ip_hits[ip] = hits
    return True


@app.before_request
def load_user():
    g.user = None
    uid = session.get("uid")
    if uid:
        g.user = db().execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        if not g.user:
            session.pop("uid", None)


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not g.user:
            return redirect(url_for("connexion", next=request.full_path.rstrip("?")))
        return fn(*a, **kw)

    return wrapper


def user_favorites():
    if not g.user:
        return set()
    return {r[0] for r in db().execute("SELECT club_id FROM favorites WHERE user_id = ?", (g.user["id"],))}


def safe_next(value, default="/"):
    return value if value and value.startswith("/") and not value.startswith("//") else default


@app.route("/api/auth/send", methods=["POST"])
def auth_send():
    check_csrf()
    phone = wa.normalize_phone((request.get_json(silent=True) or {}).get("phone"))
    if not phone:
        return jsonify({"error": "Numéro invalide. Exemple : 06 12 34 56 78"}), 400
    return _send_otp(phone)


def _send_otp(phone, masked=False):
    if not _ip_allowed():
        return jsonify({"error": "Trop de tentatives. Réessaie dans une heure."}), 429
    now = time.time()
    row = db().execute("SELECT * FROM otps WHERE phone = ?", (phone,)).fetchone()
    count, window = 1, now
    if row:
        if now - row["sent_at"] < OTP_RESEND_DELAY:
            wait = int(OTP_RESEND_DELAY - (now - row["sent_at"])) + 1
            return jsonify({"error": f"Attends {wait} s avant de redemander un code."}), 429
        if now - row["window_start"] < 3600:
            count, window = row["sent_count"] + 1, row["window_start"]
            if count > OTP_MAX_PER_HOUR:
                return jsonify({"error": "Trop de codes demandés. Réessaie dans une heure."}), 429
    code = f"{secrets.randbelow(10**6):06d}"
    try:
        wa.send_code(phone, code)
    except wa.SendError as e:
        return jsonify({"error": str(e)}), 502
    db().execute(
        """INSERT INTO otps (phone, code_hash, expires_at, attempts, sent_at, sent_count, window_start)
           VALUES (?,?,?,0,?,?,?)
           ON CONFLICT(phone) DO UPDATE SET code_hash=excluded.code_hash, expires_at=excluded.expires_at,
             attempts=0, sent_at=excluded.sent_at, sent_count=excluded.sent_count, window_start=excluded.window_start""",
        (phone, _code_hash(phone, code), now + OTP_TTL, now, count, window),
    )
    db().commit()
    known = db().execute("SELECT name FROM users WHERE phone = ?", (phone,)).fetchone()
    pretty = wa.pretty_phone(phone)
    if masked:  # ne pas révéler le numéro complet d'un compte à partir de son e-mail
        pretty = pretty[:-5] + "•• ••"
    res = {"ok": True, "phone": pretty, "new_user": not (known and known["name"])}
    if DEV_SHOW_CODE:
        res["dev_code"] = code
    return jsonify(res)


def _check_otp(phone, code):
    """Vérifie un code reçu par WhatsApp. Renvoie None si OK, sinon une réponse d'erreur."""
    row = phone and db().execute("SELECT * FROM otps WHERE phone = ?", (phone,)).fetchone()
    if not row or row["expires_at"] < time.time():
        return jsonify({"error": "Code expiré. Demande un nouveau code."}), 400
    if row["attempts"] >= OTP_MAX_ATTEMPTS:
        return jsonify({"error": "Trop d'essais. Demande un nouveau code."}), 429
    if not hmac.compare_digest(row["code_hash"], _code_hash(phone, code)):
        db().execute("UPDATE otps SET attempts = attempts + 1 WHERE phone = ?", (phone,))
        db().commit()
        left = OTP_MAX_ATTEMPTS - row["attempts"] - 1
        return jsonify({"error": f"Code incorrect. {left} essai{'s' if left > 1 else ''} restant{'s' if left > 1 else ''}."}), 400
    db().execute("DELETE FROM otps WHERE phone = ?", (phone,))
    return None


def _login(user_id):
    db().execute("UPDATE users SET last_login = ? WHERE id = ?", (datetime.now().isoformat(timespec="seconds"), user_id))
    db().commit()
    session.clear()
    session.permanent = True
    session["uid"] = user_id
    u = db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return jsonify({"ok": True, "name": u["name"], "has_phone": bool(u["phone"]),
                    "phone": wa.pretty_phone(u["phone"]) if u["phone"] else None, "csrf": csrf_token()})


def _attach_phone(user_id, phone):
    """Rattache un numéro vérifié à un compte. Fusionne un compte « téléphone seul » existant."""
    other = db().execute("SELECT * FROM users WHERE phone = ? AND id != ?", (phone, user_id)).fetchone()
    if other:
        if other["email"]:
            return "Ce numéro est déjà utilisé par un autre compte."
        for table in ("demandes",):
            db().execute(f"UPDATE {table} SET user_id = ? WHERE user_id = ?", (user_id, other["id"]))
        db().execute("INSERT OR IGNORE INTO favorites (user_id, club_id, created_at) "
                     "SELECT ?, club_id, created_at FROM favorites WHERE user_id = ?", (user_id, other["id"]))
        db().execute("DELETE FROM favorites WHERE user_id = ?", (other["id"],))
        db().execute("DELETE FROM users WHERE id = ?", (other["id"],))
    db().execute("UPDATE users SET phone = ? WHERE id = ?", (phone, user_id))
    db().execute("UPDATE demandes SET user_id = ? WHERE user_id IS NULL AND phone_norm = ?", (user_id, phone))
    return None


@app.route("/api/auth/verify", methods=["POST"])
def auth_verify():
    """Connexion par téléphone, ou (link=true) ajout d'un numéro au compte connecté."""
    check_csrf()
    body = request.get_json(silent=True) or {}
    phone = wa.normalize_phone(body.get("phone"))
    name = str(body.get("name", "")).strip()[:100]
    link = bool(body.get("link")) and g.user is not None
    existing = phone and db().execute("SELECT * FROM users WHERE phone = ?", (phone,)).fetchone()
    if not link and not existing and not name:
        # on vérifie le nom avant de consommer le code
        if phone and db().execute("SELECT 1 FROM otps WHERE phone = ?", (phone,)).fetchone():
            return jsonify({"error": "Indique ton prénom et ton nom.", "need_name": True}), 400
    err = _check_otp(phone, re.sub(r"\D", "", str(body.get("code", ""))))
    if err:
        return err

    if link:
        problem = _attach_phone(g.user["id"], phone)
        if problem:
            db().commit()
            return jsonify({"error": problem}), 409
        db().commit()
        return _login(g.user["id"])

    now = datetime.now().isoformat(timespec="seconds")
    if not existing:
        cur = db().execute("INSERT INTO users (phone, name, created_at) VALUES (?,?,?)", (phone, name, now))
        uid = cur.lastrowid
    else:
        uid = existing["id"]
        if name and not existing["name"]:
            db().execute("UPDATE users SET name = ? WHERE id = ?", (name, uid))
    # rattache les demandes faites avec ce numéro avant la création du compte
    db().execute("UPDATE demandes SET user_id = ? WHERE user_id IS NULL AND phone_norm = ?", (uid, phone))
    db().commit()
    return _login(uid)


# --- e-mail + mot de passe

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_fail, _fail_lock = {}, threading.Lock()


def _too_many_failures(key, limit=8, window=900):
    now = time.time()
    with _fail_lock:
        hits = [t for t in _fail.get(key, []) if now - t < window]
        _fail[key] = hits
        return len(hits) >= limit


def _record_failure(key):
    with _fail_lock:
        _fail.setdefault(key, []).append(time.time())


def _password_problem(pw):
    if len(pw) < 8:
        return "Le mot de passe doit faire au moins 8 caractères."
    if len(pw) > 200:
        return "Mot de passe trop long."
    return None


@app.route("/api/auth/register", methods=["POST"])
def auth_register():
    check_csrf()
    b = request.get_json(silent=True) or {}
    email = str(b.get("email", "")).strip().lower()[:200]
    pw, name = str(b.get("password", "")), str(b.get("name", "")).strip()[:100]
    if not name:
        return jsonify({"error": "Indique ton prénom et ton nom."}), 400
    if not EMAIL_RE.match(email):
        return jsonify({"error": "Adresse e-mail invalide."}), 400
    if (p := _password_problem(pw)):
        return jsonify({"error": p}), 400
    if not _ip_allowed(limit=10):
        return jsonify({"error": "Trop de comptes créés. Réessaie plus tard."}), 429
    if db().execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        return jsonify({"error": "Un compte existe déjà avec cet e-mail. Connecte-toi."}), 409
    cur = db().execute("INSERT INTO users (email, password_hash, name, created_at) VALUES (?,?,?,?)",
                       (email, generate_password_hash(pw), name, datetime.now().isoformat(timespec="seconds")))
    db().commit()
    return _login(cur.lastrowid)


@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    check_csrf()
    b = request.get_json(silent=True) or {}
    email, pw = str(b.get("email", "")).strip().lower()[:200], str(b.get("password", ""))
    ip = client_ip()
    if _too_many_failures("e:" + email) or _too_many_failures("ip:" + ip, limit=30):
        return jsonify({"error": "Trop de tentatives. Réessaie dans 15 minutes."}), 429
    u = db().execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if not u or not u["password_hash"] or not check_password_hash(u["password_hash"], pw):
        _record_failure("e:" + email)
        _record_failure("ip:" + ip)
        time.sleep(0.5)
        if u and not u["password_hash"]:
            return jsonify({"error": "Ce compte n'a pas de mot de passe : connecte-toi par téléphone."}), 400
        return jsonify({"error": "E-mail ou mot de passe incorrect."}), 400
    return _login(u["id"])


@app.route("/api/auth/reset/send", methods=["POST"])
def auth_reset_send():
    """Mot de passe oublié : code envoyé par WhatsApp au numéro du compte."""
    check_csrf()
    email = str((request.get_json(silent=True) or {}).get("email", "")).strip().lower()
    u = db().execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if not u or not u["phone"]:
        return jsonify({"error": "Aucun numéro n'est associé à ce compte : écris-nous pour récupérer ton accès."}), 400
    return _send_otp(u["phone"], masked=True)


@app.route("/api/auth/reset/verify", methods=["POST"])
def auth_reset_verify():
    check_csrf()
    b = request.get_json(silent=True) or {}
    email, pw = str(b.get("email", "")).strip().lower(), str(b.get("password", ""))
    u = db().execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if not u or not u["phone"]:
        return jsonify({"error": "Compte introuvable."}), 400
    if (p := _password_problem(pw)):
        return jsonify({"error": p}), 400
    err = _check_otp(u["phone"], re.sub(r"\D", "", str(b.get("code", ""))))
    if err:
        return err
    db().execute("UPDATE users SET password_hash = ? WHERE id = ?", (generate_password_hash(pw), u["id"]))
    db().commit()
    return _login(u["id"])


@app.route("/compte", methods=["GET", "POST"])
@login_required
def compte():
    u = g.user
    if request.method == "POST":
        check_csrf()
        f = request.form
        action = f.get("action")
        if action == "profil":
            name = f.get("name", "").strip()[:100]
            email = f.get("email", "").strip().lower()[:200] or None
            if not name:
                flash("Le nom ne peut pas être vide.")
            elif email and not EMAIL_RE.match(email):
                flash("Adresse e-mail invalide.")
            elif email and db().execute("SELECT 1 FROM users WHERE email = ? AND id != ?", (email, u["id"])).fetchone():
                flash("Cet e-mail est déjà utilisé par un autre compte.")
            elif not email and not u["phone"]:
                flash("Garde au moins un e-mail ou un numéro pour pouvoir te reconnecter.")
            else:
                db().execute("UPDATE users SET name = ?, email = ? WHERE id = ?", (name, email, u["id"]))
                db().commit()
                flash("Profil mis à jour.")
        elif action == "password":
            pw, old = f.get("password", ""), f.get("old_password", "")
            if u["password_hash"] and not check_password_hash(u["password_hash"], old):
                flash("Mot de passe actuel incorrect.")
            elif not (u["email"] or f.get("email")):
                flash("Ajoute d'abord un e-mail pour pouvoir te connecter avec un mot de passe.")
            elif (p := _password_problem(pw)):
                flash(p)
            else:
                db().execute("UPDATE users SET password_hash = ? WHERE id = ?", (generate_password_hash(pw), u["id"]))
                db().commit()
                flash("Mot de passe enregistré.")
        return redirect(url_for("compte"))
    return render_template("compte.html")


@app.route("/connexion")
def connexion():
    nxt = safe_next(request.args.get("next"), url_for("mes_resas"))
    if g.user:
        return redirect(nxt)
    return render_template("connexion.html", next=nxt)


@app.route("/deconnexion", methods=["POST"])
def deconnexion():
    check_csrf()
    session.pop("uid", None)
    return redirect(url_for("index"))


@app.route("/api/favoris/<club_id>", methods=["POST"])
def toggle_favori(club_id):
    check_csrf()
    if not g.user:
        return jsonify({"error": "login"}), 401
    if club_id not in CLUBS:
        abort(404)
    uid = g.user["id"]
    if db().execute("DELETE FROM favorites WHERE user_id = ? AND club_id = ?", (uid, club_id)).rowcount:
        fav = False
    else:
        db().execute("INSERT INTO favorites (user_id, club_id, created_at) VALUES (?,?,?)",
                     (uid, club_id, datetime.now().isoformat(timespec="seconds")))
        fav = True
    db().commit()
    return jsonify({"favorite": fav})


def demande_bucket(d, now=None):
    """Classe une demande dans un onglet de « Mes résas »."""
    now = now or datetime.now()
    start = datetime.fromisoformat(f"{d['day']}T{d['time']}")
    end = start + timedelta(minutes=d["duration"])
    if d["status"] in ("refusee", "annulee"):
        return "annulees"
    if d["status"] == "en_attente":
        return "attente" if start > now else "annulees"  # demande jamais traitée = expirée
    return "a_venir" if end > now else "historique"


@app.route("/mes-resas")
@login_required
def mes_resas():
    rows = db().execute("SELECT * FROM demandes WHERE user_id = ? ORDER BY day, time", (g.user["id"],)).fetchall()
    now = datetime.now()
    tabs = {"a_venir": [], "attente": [], "historique": [], "annulees": []}
    for d in rows:
        tabs[demande_bucket(d, now)].append(d)
    tabs["historique"].reverse()
    tabs["annulees"].reverse()
    played = tabs["historique"]
    saved = sum(round(d["price_anybuddy"] / 100) - d["price_client"]
                for d in tabs["historique"] + tabs["a_venir"] if d["price_anybuddy"])
    hours = sum(d["duration"] for d in played) / 60
    tab = request.args.get("onglet") or next((k for k in ("a_venir", "attente") if tabs[k]), "a_venir")
    fav_clubs = [CLUBS[c] for c in user_favorites() if c in CLUBS]
    return render_template("mes_resas.html", tabs=tabs, tab=tab, saved=saved, played=len(played),
                           hours=hours, fav_clubs=sorted(fav_clubs, key=lambda c: c["name"]))


def own_demande(token):
    d = db().execute("SELECT * FROM demandes WHERE token = ?", (token,)).fetchone() or abort(404)
    return d


@app.route("/demande/<token>/annuler", methods=["POST"])
def annuler_demande(token):
    check_csrf()
    d = own_demande(token)
    if d["status"] != "en_attente":
        flash("Cette demande ne peut plus être annulée en ligne. Contacte-nous.")
    else:
        db().execute("UPDATE demandes SET status = 'annulee', admin_message = COALESCE(admin_message, ?), updated_at = ? "
                     "WHERE id = ?", ("Annulée par le client.", datetime.now().isoformat(timespec="seconds"), d["id"]))
        db().commit()
        notify_discord(f"↩️ Demande #{d['id']} annulée par le client ({d['name']}) — {d['club_name']}, "
                       f"{fmt_jour(d['day'])} à {d['time']}")
        flash("Demande annulée.")
    return redirect(safe_next(request.form.get("next"), url_for("demande", token=token)))


@app.route("/demande/<token>/agenda.ics")
def demande_ics(token):
    d = own_demande(token)
    start = datetime.fromisoformat(f"{d['day']}T{d['time']}")
    end = start + timedelta(minutes=d["duration"])
    c = CLUBS.get(d["club_id"], {})
    fmt = "%Y%m%dT%H%M%S"

    def esc(v):
        return str(v or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")

    desc = f"Réservation Resa Padel · {fmt_duree(d['duration'])}"
    if d["court_name"]:
        desc += f" · {d['court_name']}"
    if d["admin_message"]:
        desc += f"\n{d['admin_message']}"
    ics = "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Resa Padel//FR", "CALSCALE:GREGORIAN", "BEGIN:VEVENT",
        f"UID:{d['token']}@resapadel", f"DTSTAMP:{datetime.utcnow().strftime(fmt)}Z",
        f"DTSTART;TZID=Europe/Paris:{start.strftime(fmt)}", f"DTEND;TZID=Europe/Paris:{end.strftime(fmt)}",
        f"SUMMARY:{esc('Padel · ' + d['club_name'])}",
        f"LOCATION:{esc(' '.join(x for x in (d['club_name'], c.get('postal_code'), c.get('city')) if x))}",
        f"DESCRIPTION:{esc(desc)}",
        "BEGIN:VALARM", "TRIGGER:-PT2H", "ACTION:DISPLAY", "DESCRIPTION:Match de padel dans 2h", "END:VALARM",
        "END:VEVENT", "END:VCALENDAR", "",
    ])
    return app.response_class(ics, mimetype="text/calendar",
                              headers={"Content-Disposition": f'attachment; filename="padel-{d["day"]}.ics"'})


@app.template_global()
def maps_link(club_id):
    c = CLUBS.get(club_id)
    if c and c.get("lat") is not None:
        return f"https://www.google.com/maps/dir/?api=1&destination={c['lat']},{c['lon']}"
    q = urllib.parse.quote(" ".join(x for x in ((c or {}).get("name"), (c or {}).get("city")) if x))
    return f"https://www.google.com/maps/search/?api=1&query={q}"


@app.template_global()
def rebook_link(d):
    """Même club, même heure, même jour de la semaine prochain disponible."""
    day = date.fromisoformat(d["day"])
    today = date.today()
    while day <= today:
        day += timedelta(days=7)
    if day >= today + timedelta(days=DAYS_AHEAD):
        day = today + timedelta(days=(day.weekday() - today.weekday()) % 7 or 7)
    return url_for("club", club_id=d["club_id"], date=day.isoformat(), time=d["time"], duree=d["duration"])


# --------------------------------------------------------------------------- pages client


@app.route("/")
def index():
    favs = [CLUBS[c] for c in user_favorites() if c in CLUBS]
    return render_template("index.html", club_count=len(CLUBS), fav_clubs=sorted(favs, key=lambda c: c["name"]))


@app.route("/api/clubs")
def api_clubs():
    q = _norm(request.args.get("q", ""))
    try:
        lat, lon = float(request.args["lat"]), float(request.args["lon"])
    except (KeyError, ValueError):
        lat = lon = None
    res, favs = [], user_favorites()
    dept = q.upper() if re.fullmatch(r"\d{2,3}|2[ab]|be", q) else None  # « 75 », « 2A », « BE »
    for c in CLUBS.values():
        if dept:
            if c["departement"].upper() != dept and not (len(q) > 2 and c["postal_code"].startswith(q)):
                continue
        elif q and not all(w in c["search"] for w in q.split()):
            continue
        item = {k: c[k] for k in ("id", "name", "city", "postal_code")}
        if c["id"] in favs:
            item["fav"] = True
        if lat is not None and c["lat"] is not None:
            # distance approximative (équirectangulaire), suffisante pour trier
            x = math.radians(c["lon"] - lon) * math.cos(math.radians((c["lat"] + lat) / 2))
            y = math.radians(c["lat"] - lat)
            item["km"] = round(6371 * math.hypot(x, y), 1)
        res.append(item)
    res.sort(key=lambda c: (not c.get("fav") if not q and lat is None else False, c.get("km", 0), c["name"]))
    return jsonify(res[:50])


@app.route("/club/<club_id>")
def club(club_id):
    c = CLUBS.get(club_id) or abort(404)
    return render_template("club.html", club=c, days=available_days(), is_fav=c["id"] in user_favorites())


@app.route("/api/club/<club_id>/slots")
def api_slots(club_id):
    if club_id not in CLUBS:
        abort(404)
    day = parse_day(request.args.get("date")) or abort(400)
    try:
        return jsonify(club_slots(club_id, day))
    except Exception as e:
        app.logger.warning("Dispos %s %s : %s", club_id, day, e)
        return jsonify({"error": "Impossible de récupérer les disponibilités, réessaie dans un instant."}), 502


@app.route("/demande", methods=["POST"])
def create_demande():
    check_csrf()
    f = request.form
    c = CLUBS.get(f.get("club_id")) or abort(400)
    day = parse_day(f.get("day")) or abort(400)
    hhmm = f.get("time", "")
    if not re.fullmatch(r"\d{2}:\d{2}", hhmm):
        abort(400)
    try:
        duration = int(f.get("duration", ""))
    except ValueError:
        abort(400)
    service_id = f.get("service_id", "")
    if not g.user or not g.user["phone"]:  # un numéro vérifié est obligatoire pour réserver
        flash("Connecte-toi et ajoute ton numéro pour envoyer ta demande.")
        return redirect(url_for("compte") if g.user else
                        url_for("connexion", next=url_for("club", club_id=c["id"], date=day.isoformat())))
    name = (f.get("name", "").strip() or g.user["name"] or "")[:100]
    phone = wa.pretty_phone(g.user["phone"])
    email, note = (f.get("email", "").strip() or g.user["email"] or "")[:200], f.get("note", "").strip()[:1000]
    if not name:
        flash("Indique ton nom.")
        return redirect(url_for("club", club_id=c["id"], date=day.isoformat()))
    if name != g.user["name"] or (email and email != g.user["email"]):
        db().execute("UPDATE users SET name = ?, email = COALESCE(NULLIF(?, ''), email) WHERE id = ?",
                     (name, email, g.user["id"]))

    try:
        price = slot_is_available(c["id"], day, hhmm, duration, service_id)
    except Exception:
        price = -1  # API injoignable : on accepte la demande, l'admin vérifiera
    if price is None:
        flash("Ce créneau vient d'être pris. Choisis-en un autre.")
        _cache.pop((c["id"], day.isoformat()), None)
        return redirect(url_for("club", club_id=c["id"], date=day.isoformat()))

    _, courts, _ = cached(("details", c["id"]), lambda: ab.center_details(c["id"]))
    token = secrets.token_urlsafe(16)
    now = datetime.now().isoformat(timespec="seconds")
    db().execute(
        """INSERT INTO demandes (token, created_at, club_id, club_name, day, time, duration, service_id,
           court_name, price_anybuddy, price_client, name, phone, email, note, user_id, phone_norm)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (token, now, c["id"], c["name"], day.isoformat(), hhmm, duration, service_id,
         courts.get(service_id), price if price and price > 0 else None,
         client_price(price) if price and price > 0 else 0, name, phone, email, note, g.user["id"], g.user["phone"]),
    )
    db().commit()

    d = db().execute("SELECT * FROM demandes WHERE token = ?", (token,)).fetchone()
    notify_discord(embeds=[resa_embed(d, c["city"])])
    return redirect(url_for("demande", token=token))


@app.route("/demande/<token>")
def demande(token):
    d = db().execute("SELECT * FROM demandes WHERE token = ?", (token,)).fetchone() or abort(404)
    return render_template("demande.html", d=d, bucket=demande_bucket(d))


# --------------------------------------------------------------------------- admin


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        check_csrf()
        ip = client_ip()
        if _too_many_failures("admin:" + ip, limit=5) or _too_many_failures("admin:*", limit=30):
            flash("Trop de tentatives. Réessaie dans 15 minutes.")
            return render_template("login.html"), 429
        if admin_password_ok(request.form.get("password", "")):
            csrf = session.get("csrf")
            session.clear() if not g.user else None  # nouvelle session (garde le client connecté s'il y en a un)
            session["admin"] = True
            session["admin_v"] = admin_session_version()
            if csrf:
                session["csrf"] = csrf
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/admin") and not nxt.startswith("//") else url_for("admin"))
        _record_failure("admin:" + ip)
        _record_failure("admin:*")
        app.logger.warning("Échec de connexion admin depuis %s", ip)
        time.sleep(1)
        flash("Mot de passe incorrect." if (ADMIN_PASSWORD or get_setting("admin_password_hash"))
              else "ADMIN_PASSWORD n'est pas configuré sur le serveur.")
    return render_template("login.html")


ADMIN_PW_MIN = 12


@app.route("/admin/securite", methods=["GET", "POST"])
@admin_required
def admin_securite():
    if request.method == "POST":
        check_csrf()
        f = request.form
        current, new, confirm = f.get("current", ""), f.get("new", ""), f.get("confirm", "")
        ip = client_ip()
        if _too_many_failures("admin-change:" + ip, limit=5):
            flash("Trop de tentatives. Réessaie dans 15 minutes.")
        elif not admin_password_ok(current):
            _record_failure("admin-change:" + ip)
            time.sleep(1)
            flash("Mot de passe actuel incorrect.")
        elif len(new) < ADMIN_PW_MIN:
            flash(f"Le nouveau mot de passe doit faire au moins {ADMIN_PW_MIN} caractères.")
        elif len(new) > 200:
            flash("Mot de passe trop long.")
        elif new != confirm:
            flash("Les deux nouveaux mots de passe ne sont pas identiques.")
        elif new == current:
            flash("Le nouveau mot de passe doit être différent de l'actuel.")
        elif len(set(new)) < 6:
            flash("Mot de passe trop simple : varie les caractères.")
        else:
            version = str(int(admin_session_version()) + 1)
            set_setting("admin_password_hash", generate_password_hash(new))
            set_setting("admin_version", version)
            db().commit()
            session["admin_v"] = version  # cette session reste connectée, les autres sont déconnectées
            app.logger.warning("Mot de passe admin modifié depuis %s", ip)
            notify_discord("🔐 Le mot de passe admin de Resa Padel vient d'être modifié.")
            flash("Mot de passe admin modifié. Les autres sessions admin ont été déconnectées.")
            return redirect(url_for("admin_securite"))
        return redirect(url_for("admin_securite"))
    stored = get_setting("admin_password_hash")
    changed = db().execute("SELECT updated_at FROM settings WHERE key = 'admin_password_hash'").fetchone()
    return render_template("admin_securite.html", custom=bool(stored), changed_at=changed["updated_at"] if changed else None,
                           reset_mode=os.environ.get("ADMIN_PASSWORD_RESET") == "1", min_len=ADMIN_PW_MIN)


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    check_csrf()
    session.pop("admin", None)
    session.pop("admin_v", None)
    return redirect(url_for("index"))


@app.route("/admin")
@admin_required
def admin():
    status = request.args.get("status", "en_attente")
    q = "SELECT * FROM demandes" + ("" if status == "toutes" else " WHERE status = ?") + " ORDER BY day, time, id"
    rows = db().execute(q, () if status == "toutes" else (status,)).fetchall()
    counts = dict(db().execute("SELECT status, COUNT(*) FROM demandes GROUP BY status").fetchall())
    return render_template("admin.html", rows=rows, status=status, counts=counts)


@app.route("/admin/demande/<int:did>", methods=["POST"])
@admin_required
def admin_update(did):
    check_csrf()
    status = request.form.get("status")
    if status not in STATUSES:
        abort(400)
    db().execute(
        "UPDATE demandes SET status = ?, admin_message = ?, updated_at = ? WHERE id = ?",
        (status, request.form.get("admin_message", "").strip()[:1000] or None,
         datetime.now().isoformat(timespec="seconds"), did),
    )
    db().commit()
    msg = f"Demande #{did} : {STATUSES[status].lower()}."
    if status in ("confirmee", "refusee") and request.form.get("notify", "1") == "1":
        d = db().execute("SELECT * FROM demandes WHERE id = ?", (did,)).fetchone()
        if notify_client(d):
            msg += " Client prévenu sur WhatsApp."
    flash(msg)
    return redirect(request.referrer or url_for("admin"))


@app.route("/admin/whatsapp")
@admin_required
def admin_whatsapp():
    return render_template("admin_whatsapp.html", provider=wa.provider())


@app.route("/admin/whatsapp/status")
@admin_required
def admin_whatsapp_status():
    if wa.provider() != "baileys":
        return jsonify({"provider": wa.provider()})
    try:
        status, body = wa.bot_request("GET", "/status", timeout=8)
    except Exception as e:
        return jsonify({"provider": "baileys", "error": f"Bot injoignable : {e}"})
    return jsonify({"provider": "baileys", **body}) if status == 200 else jsonify({"provider": "baileys", "error": body.get("error")})


@app.route("/admin/whatsapp/<action>", methods=["POST"])
@admin_required
def admin_whatsapp_action(action):
    check_csrf()
    if wa.provider() != "baileys" or action not in ("pair", "logout", "test"):
        abort(400)
    try:
        if action == "pair":
            phone = wa.normalize_phone(request.form.get("phone"))
            if not phone:
                return jsonify({"error": "Numéro invalide."}), 400
            status, body = wa.bot_request("POST", "/pair", {"phone": phone})
        elif action == "logout":
            status, body = wa.bot_request("POST", "/logout", {})
        else:
            phone = wa.normalize_phone(request.form.get("phone"))
            if not phone:
                return jsonify({"error": "Numéro invalide."}), 400
            wa.send_text(phone, "🎾 Message de test Resa Padel : le bot WhatsApp fonctionne !")
            status, body = 200, {"ok": True}
    except wa.SendError as e:
        return jsonify({"error": str(e)}), 502
    except Exception as e:
        return jsonify({"error": f"Bot injoignable : {e}"}), 502
    return jsonify(body), status


@app.route("/admin/demande/<int:did>/check")
@admin_required
def admin_check(did):
    d = db().execute("SELECT * FROM demandes WHERE id = ?", (did,)).fetchone() or abort(404)
    try:
        price = slot_is_available(d["club_id"], date.fromisoformat(d["day"]), d["time"], d["duration"], d["service_id"])
    except Exception as e:
        return jsonify({"ok": None, "message": f"API injoignable : {e}"})
    return jsonify({"ok": price is not None,
                    "message": "Toujours disponible" if price is not None else "Plus disponible"})


if __name__ == "__main__":
    app.run(debug=True, port=int(os.environ.get("PORT", 5000)))
