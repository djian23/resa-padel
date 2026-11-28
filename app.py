"""Resa Padel : site de réservation de terrains de padel.

Les disponibilités sont lues en direct sur l'API publique Anybuddy (voir anybuddy_dispo.py),
affichées avec la remise Resa Padel, et les clients envoient une demande de réservation
que l'admin confirme ou refuse depuis /admin.
"""

import csv
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
import urllib.request
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path

from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, session, url_for

import anybuddy_dispo as ab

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
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True)

STATUSES = {"en_attente": "En attente", "confirmee": "Confirmée", "refusee": "Refusée", "annulee": "Annulée"}


# --------------------------------------------------------------------------- clubs


def _norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def load_clubs():
    """Clubs proposés sur le site.

    data/clubs_padel_france.csv : tous les clubs padel partenaires Anybuddy en France
    (généré par `python3 anybuddy_dispo.py --list-clubs -o data/clubs_padel_france.csv`).
    data/clubs_resa.json (optionnel) : liste d'ids Anybuddy à proposer. S'il existe,
    seuls ces clubs sont affichés.
    """
    clubs = {}
    with open(DATA / "clubs_padel_france.csv", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            clubs[r["club_id"]] = {
                "id": r["club_id"],
                "name": (r["club"] or r["club_id"]).strip(),
                "city": r["ville"] or "",
                "postal_code": r["code_postal"] or "",
                "lat": float(r["lat"]) if r["lat"] else None,
                "lon": float(r["lon"]) if r["lon"] else None,
            }
    allow = DATA / "clubs_resa.json"
    if allow.exists():
        ids = json.loads(allow.read_text(encoding="utf-8"))
        clubs = {i: clubs[i] for i in ids if i in clubs}
    for c in clubs.values():
        c["search"] = _norm(f"{c['name']} {c['city']} {c['postal_code']}")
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


init_db()


# --------------------------------------------------------------------------- notifications


def notify_discord(content):
    if not DISCORD_WEBHOOK_URL:
        return

    def send():
        try:
            req = urllib.request.Request(
                DISCORD_WEBHOOK_URL,
                data=json.dumps({"content": content[:1900]}).encode(),
                headers={"Content-Type": "application/json", "User-Agent": "ResaPadel/1.0"},
            )
            urllib.request.urlopen(req, timeout=10).close()
        except Exception as e:  # une notif ratée ne doit pas casser la demande
            app.logger.warning("Webhook Discord en échec : %s", e)

    threading.Thread(target=send, daemon=True).start()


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
    return {"discount": int(DISCOUNT) if DISCOUNT.is_integer() else DISCOUNT, "statuses": STATUSES}


def parse_day(value):
    try:
        d = date.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return d if d in available_days() else None


def admin_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not session.get("admin"):
            return redirect(url_for("admin_login", next=request.path))
        return fn(*a, **kw)

    return wrapper


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


def check_csrf():
    if not secrets.compare_digest(request.form.get("csrf", ""), session.get("csrf", "")):
        abort(400, "Jeton de sécurité invalide, recharge la page.")


# --------------------------------------------------------------------------- pages client


@app.route("/")
def index():
    return render_template("index.html", club_count=len(CLUBS))


@app.route("/api/clubs")
def api_clubs():
    q = _norm(request.args.get("q", ""))
    try:
        lat, lon = float(request.args["lat"]), float(request.args["lon"])
    except (KeyError, ValueError):
        lat = lon = None
    res = []
    for c in CLUBS.values():
        if q and not all(w in c["search"] for w in q.split()):
            continue
        item = {k: c[k] for k in ("id", "name", "city", "postal_code")}
        if lat is not None and c["lat"] is not None:
            # distance approximative (équirectangulaire), suffisante pour trier
            x = math.radians(c["lon"] - lon) * math.cos(math.radians((c["lat"] + lat) / 2))
            y = math.radians(c["lat"] - lat)
            item["km"] = round(6371 * math.hypot(x, y), 1)
        res.append(item)
    res.sort(key=lambda c: (c.get("km", 0), c["name"]))
    return jsonify(res[:50])


@app.route("/club/<club_id>")
def club(club_id):
    c = CLUBS.get(club_id) or abort(404)
    return render_template("club.html", club=c, days=available_days())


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
    name, phone = f.get("name", "").strip()[:100], f.get("phone", "").strip()[:30]
    email, note = f.get("email", "").strip()[:200], f.get("note", "").strip()[:1000]
    if not name or not re.fullmatch(r"[0-9+ .()-]{6,30}", phone):
        flash("Indique ton nom et un numéro de téléphone valide.")
        return redirect(url_for("club", club_id=c["id"], date=day.isoformat()))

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
           court_name, price_anybuddy, price_client, name, phone, email, note)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (token, now, c["id"], c["name"], day.isoformat(), hhmm, duration, service_id,
         courts.get(service_id), price if price and price > 0 else None,
         client_price(price) if price and price > 0 else 0, name, phone, email, note),
    )
    db().commit()

    admin_link = (SITE_URL or request.url_root.rstrip("/")) + url_for("admin")
    notify_discord(
        f"🎾 **Nouvelle demande** — {c['name']} ({c['city']})\n"
        f"📅 {fmt_jour(day)} à {hhmm} · {fmt_duree(duration)} · {courts.get(service_id) or 'terrain ?'}\n"
        f"💶 Client : {client_price(price) if price and price > 0 else '?'} € "
        f"(Anybuddy : {round(price / 100) if price and price > 0 else '?'} €)\n"
        f"👤 {name} · {phone}{' · ' + email if email else ''}\n"
        f"{('📝 ' + note + chr(10)) if note else ''}➡️ {admin_link}"
    )
    return redirect(url_for("demande", token=token))


@app.route("/demande/<token>")
def demande(token):
    d = db().execute("SELECT * FROM demandes WHERE token = ?", (token,)).fetchone() or abort(404)
    return render_template("demande.html", d=d)


# --------------------------------------------------------------------------- admin


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        check_csrf()
        if ADMIN_PASSWORD and secrets.compare_digest(request.form.get("password", ""), ADMIN_PASSWORD):
            session["admin"] = True
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/admin") else url_for("admin"))
        time.sleep(1)
        flash("Mot de passe incorrect." if ADMIN_PASSWORD else "ADMIN_PASSWORD n'est pas configuré sur le serveur.")
    return render_template("login.html")


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    check_csrf()
    session.pop("admin", None)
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
    flash(f"Demande #{did} : {STATUSES[status].lower()}.")
    return redirect(request.referrer or url_for("admin"))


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
