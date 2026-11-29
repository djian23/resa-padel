#!/usr/bin/env python3
"""Construit data/clubs_resa.json (les clubs proposés sur le site) à partir de la liste du Discord.

    python3 scripts/import_clubs.py                       # lit data/clubs_discord.json
    python3 scripts/import_clubs.py autre_liste.json

Entrée : liste de {"nom", "ville", "region", "departement", "lien"} où "lien" est l'URL Anybuddy du club.
Pour chaque club :
  - l'id Anybuddy est extrait du lien ;
  - sans lien, on utilise la table MANUEL ci-dessous (correspondances vérifiées à la main) ;
  - le club est vérifié sur l'API (existe, pas supprimé, partenaire, propose du padel).
Le rapport liste les clubs écartés et pourquoi.
"""

import csv
import json
import re
import sys
import time
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import anybuddy_dispo as ab  # noqa: E402

# Clubs sans lien dans la liste du Discord : nom → id Anybuddy (None = introuvable ou supprimé sur Anybuddy)
MANUEL = {
    "Padel33 Bordeaux": "squashbad33-bordeaux",
    "Tennis Club Latresne": "tennis-latresne",
    "Le Set Nantes": "le-set-le-bignon",
    "COMMUNE DE SAINT-SAUVES D’AUVERGNE": "commune-de-saint-sauves-dauvergne-saint-sauves-dauvergne",
    "2B Sports": "2b-sport-villeurbanne",
    "Tennis Padel Club Roissy En Brie AST": "roissy-en-brie-ast",
    "Tennis Club Saint Marc Orgeval": "tcsm-orgeval",
    "WRC PADEL Trappes": "wrc-trappes",
    "Royal Padel Club : Trianon Palace Versailles": "padel-versaille-versailles",
    "Tennis Club Amiens Métropole": "tcam-amiens",
    "Pearl Padel Gérardmer": "pearl-padel-gerardmer",
    "Senones TC": "senones-tc",
    "WTC Wissous Padel": "wtc-wissous",
    "Tennis Club La Teste Bassin D'Arcachon": "tennis-la-teste-bassin-arcachon",
    "Padel AC Roissy": "padel-ac-tremblay-en-france",
    "Tennis Padel Samauritain": "saint-maurice-l-exil-tennis",
    "ESCAPAD Paris Est": "escapad-champigny-sur-marne-champigny-sur-marne",  # probable (seul ESCAPAD d'IDF)
    # supprimés sur Anybuddy
    "ASPTT Nice Côte d'Azur": None,
    "Centre Sportif de Sergy": None,
    "Arcachon Tennis Club": None,
    # introuvables sur Anybuddy
    "Mairie de Montgenèvre": None,
    "Padel Ultra Fabron Nice": None,
    "ASPM Tennis et Padel": None,
    "Padel club Mèze": None,
    "Rennes Padel Shot": None,
    "Via Padel Rivesaltes": None,
    "Tennis Padel Club Soufflenheim": None,
    "Padel Au Tennis Club Seynod": None,
    "Tennis Club Palaiseau": None,
}


def main(src):
    entries = json.loads(Path(src).read_text(encoding="utf-8"))
    known = {}  # clubs déjà connus (évite un appel API par club)
    csv_path = ROOT / "data" / "clubs_padel_france.csv"
    if csv_path.exists():
        for r in csv.DictReader(open(csv_path, encoding="utf-8")):
            known[r["club_id"]] = r

    clubs, rejected, seen = [], [], set()
    for e in entries:
        m = re.search(r"/club/([^/?#]+)", e.get("lien") or "")
        cid = m.group(1) if m else MANUEL.get(e["nom"].strip(), "?")
        if cid == "?":
            rejected.append((e, "pas de lien et pas de correspondance manuelle"))
            continue
        if cid is None:
            rejected.append((e, "introuvable ou supprimé sur Anybuddy"))
            continue
        if cid in seen:
            continue
        seen.add(cid)

        rec = {"id": cid, "departement": e.get("departement", ""), "region": e.get("region", "")}
        if cid in known:
            k = known[cid]
            rec.update(name=k["club"].strip(), city=k["ville"], postal_code=k["code_postal"], country=k["pays"],
                       lat=float(k["lat"]) if k["lat"] else None, lon=float(k["lon"]) if k["lon"] else None)
        else:
            try:
                d = ab.get(f"/v1/centers/{cid}")
            except urllib.error.HTTPError as err:
                rejected.append((e, f"absent d'Anybuddy (HTTP {err.code})"))
                continue
            time.sleep(0.4)
            acts = {a["id"] for a in d.get("activities", [])}
            if not d.get("isPartner"):
                rejected.append((e, "non partenaire Anybuddy (pas réservable)"))
                continue
            if "padel" not in acts:
                rejected.append((e, "pas de padel sur Anybuddy (" + ", ".join(sorted(acts)) + ")"))
                continue
            addr, loc = d.get("address") or {}, d.get("location") or {}
            rec.update(name=d.get("name", cid).strip(), city=addr.get("city", ""), postal_code=addr.get("postalCode", ""),
                       country=addr.get("country", ""), lat=loc.get("lat"), lon=loc.get("lon"))
        if not rec["city"]:
            rec["city"] = e.get("ville", "")
        clubs.append(rec)

    clubs.sort(key=lambda c: (c["departement"], c["name"]))
    out = ROOT / "data" / "clubs_resa.json"
    out.write_text(json.dumps(clubs, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"{len(entries)} clubs dans la liste → {len(clubs)} proposés sur le site ({out.relative_to(ROOT)})")
    print(f"{len(rejected)} écartés :")
    for e, why in rejected:
        print(f"  - {e['nom']} ({e.get('ville')}, {e.get('departement')}) : {why}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else ROOT / "data" / "clubs_discord.json")
