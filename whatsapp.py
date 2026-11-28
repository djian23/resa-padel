"""Envoi des codes de connexion par WhatsApp (API officielle WhatsApp Cloud de Meta).

Configuration (variables d'environnement) :
    WHATSAPP_TOKEN            jeton d'accès permanent (utilisateur système Meta Business)
    WHATSAPP_PHONE_NUMBER_ID  id du numéro expéditeur (WhatsApp Manager → API Setup)
    WHATSAPP_TEMPLATE         nom du modèle "Authentication" approuvé (défaut : code_connexion)
    WHATSAPP_TEMPLATE_LANG    langue du modèle (défaut : fr)

Sans WHATSAPP_TOKEN, on est en mode développement : le code est écrit dans les logs du serveur.
"""

import json
import logging
import os
import re
import urllib.error
import urllib.request

log = logging.getLogger("resa_padel.whatsapp")

API_VERSION = "v21.0"


def configured():
    return bool(os.environ.get("WHATSAPP_TOKEN") and os.environ.get("WHATSAPP_PHONE_NUMBER_ID"))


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


def send_code(phone, code):
    """Envoie le code via un modèle WhatsApp de type Authentication (avec bouton « Copier le code »)."""
    if not configured():
        log.warning("[MODE DEV] WhatsApp non configuré. Code pour +%s : %s", phone, code)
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
