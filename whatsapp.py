"""Envoi de messages WhatsApp : codes de connexion et notifications aux clients.

Deux moyens d'envoi, au choix :

1. Bot Baileys (dossier wa-bot/, numéro WhatsApp classique lié par QR code) :
    WA_BOT_URL                URL interne du bot, ex. http://wa-bot.railway.internal:3001
    WA_BOT_SECRET             même secret que celui du bot

2. API officielle WhatsApp Cloud (Meta) :
    WHATSAPP_TOKEN            jeton d'accès permanent (utilisateur système Meta Business)
    WHATSAPP_PHONE_NUMBER_ID  id du numéro expéditeur (WhatsApp Manager → API Setup)
    WHATSAPP_TEMPLATE         nom du modèle "Authentication" approuvé (défaut : code_connexion)
    WHATSAPP_TEMPLATE_LANG    langue du modèle (défaut : fr)

Sans aucun des deux, on est en mode développement : le code est écrit dans les logs du serveur.
"""

import json
import logging
import os
import re
import urllib.error
import urllib.request

log = logging.getLogger("resa_padel.whatsapp")

API_VERSION = "v21.0"


def provider():
    if os.environ.get("WA_BOT_URL") and os.environ.get("WA_BOT_SECRET"):
        return "baileys"
    if os.environ.get("WHATSAPP_TOKEN") and os.environ.get("WHATSAPP_PHONE_NUMBER_ID"):
        return "meta"
    return None


def configured():
    return provider() is not None


def bot_request(method, path, body=None, timeout=20):
    """Appel au bot Baileys. Renvoie (status, json)."""
    req = urllib.request.Request(
        os.environ["WA_BOT_URL"].rstrip("/") + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"Authorization": f"Bearer {os.environ['WA_BOT_SECRET']}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except Exception:
            return e.code, {"error": f"HTTP {e.code}"}


def normalize_phone(raw):
    """Renvoie le numéro au format international sans '+' (ex. 33612345678), ou None s'il est invalide.

    Accepte : 06 12 34 56 78, 0612345678, +33 6 12 34 56 78, 0033612345678, +32 470 12 34 56…
    """
    raw = (raw or "").strip()
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+"):
        pass
    elif digits.startswith("00"):
        digits = digits[2:]
    elif len(digits) == 10 and digits.startswith("0"):  # numéro français
        digits = "33" + digits[1:]
    if digits.startswith("330"):  # +33 0 6… tapé par erreur
        digits = "33" + digits[3:]
    if not 10 <= len(digits) <= 15:
        return None
    if digits.startswith("33") and (len(digits) != 11 or digits[2] not in "123456789"):
        return None
    return digits


def pretty_phone(digits):
    """33612345678 → +33 6 12 34 56 78"""
    if digits and digits.startswith("33") and len(digits) == 11:
        d = digits[2:]
        return "+33 " + d[0] + " " + " ".join(d[i:i + 2] for i in range(1, 9, 2))
    return "+" + (digits or "")


class SendError(Exception):
    pass


def send_text(phone, text):
    """Message libre (bot Baileys uniquement). Lève SendError en cas d'échec."""
    if provider() != "baileys":
        log.info("[WhatsApp non configuré] message pour +%s : %s", phone, text)
        return False
    try:
        status, body = bot_request("POST", "/send", {"to": phone, "text": text})
    except Exception as e:
        log.error("Bot WhatsApp injoignable : %s", e)
        raise SendError("L'envoi WhatsApp a échoué, réessaie dans un instant.") from e
    if status == 404:
        raise SendError("Ce numéro ne semble pas avoir WhatsApp.")
    if status == 429:
        raise SendError("Trop de messages envoyés, réessaie dans quelques minutes.")
    if status != 200:
        log.error("Bot WhatsApp HTTP %s : %s", status, body)
        raise SendError("L'envoi WhatsApp a échoué, réessaie dans un instant.")
    return True


def send_code(phone, code):
    """Envoie le code de connexion."""
    p = provider()
    if p is None:
        log.warning("[MODE DEV] WhatsApp non configuré. Code pour +%s : %s", phone, code)
        return
    if p == "baileys":
        send_text(phone, f"🎾 *Resa Padel*\n\nTon code de connexion : *{code}*\n\n"
                         "Il expire dans 10 minutes. Ne le partage avec personne.")
        return
    token = os.environ["WHATSAPP_TOKEN"]
    number_id = os.environ["WHATSAPP_PHONE_NUMBER_ID"]
    payload = {
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "template",
        "template": {
            "name": os.environ.get("WHATSAPP_TEMPLATE", "code_connexion"),
            "language": {"code": os.environ.get("WHATSAPP_TEMPLATE_LANG", "fr")},
            "components": [
                {"type": "body", "parameters": [{"type": "text", "text": code}]},
                {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": code}]},
            ],
        },
    }
    req = urllib.request.Request(
        f"https://graph.facebook.com/{API_VERSION}/{number_id}/messages",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=15).close()
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:500]
        log.error("WhatsApp HTTP %s : %s", e.code, body)
        # 131026 = numéro sans WhatsApp / injoignable
        if "131026" in body:
            raise SendError("Ce numéro ne semble pas avoir WhatsApp.") from e
        raise SendError("L'envoi WhatsApp a échoué, réessaie dans un instant.") from e
    except Exception as e:
        log.error("WhatsApp injoignable : %s", e)
        raise SendError("L'envoi WhatsApp a échoué, réessaie dans un instant.") from e
