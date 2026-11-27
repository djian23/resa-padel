#!/usr/bin/env python3
"""Récupère les créneaux disponibles sur Anybuddy (https://www.anybuddyapp.com).

Utilise l'API publique en lecture seule documentée sur
https://api.anybuddyapp.com/doc/disponibilites

Exemples :
    python3 anybuddy_dispo.py --city paris
    python3 anybuddy_dispo.py --city lyon --date 2026-12-05 --days 3 --from 18:00 --to 22:00
    python3 anybuddy_dispo.py --center 4padel-paris-20 --format csv > dispo.csv
"""

import argparse
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

API = "https://api.anybuddyapp.com"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"


def get(path, params=None, retries=4):
    url = f"{API}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params, safe=":,")
    headers = {"User-Agent": UA, "Accept": "application/json"}
    key = os.environ.get("ANYBUDDY_API_KEY")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429, 500, 502, 503) and attempt < retries - 1:
                time.sleep(2 ** attempt * 2)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt < retries - 1:
                time.sleep(2 ** attempt * 2)
                continue
            raise


def find_centers(city=None, query=None, activity="padel"):
    """Liste les clubs. Pagination via `page` (le lien `next` de l'API est cassé)."""
    centers, page = [], 1
    while True:
        params = {"activity": activity, "limit": 50, "page": page}
        if city:
            params["city"] = city
        if query:
            params["query"] = query
        d = get("/v2/centers", params)
        centers += [c for c in d["data"] if not c.get("isDeleted")]
        if not d["paging"].get("hasNextPage") or page >= d["paging"].get("totalPages", page):
            break
        page += 1
    return centers


def center_details(center_id):
    """Renvoie (nom du club, {serviceId: nom de la piste})."""
    d = get(f"/v1/centers/{center_id}")
    resources = {r["id"]: r.get("name") for r in d.get("resources", [])}
    courts, counter = {}, {}
    for s in d.get("services", []):
        counter[s.get("serviceTypeId")] = counter.get(s.get("serviceTypeId"), 0) + 1
        # Certains clubs ne nomment pas leurs terrains : on les numérote.
        courts[s["id"]] = (
            s.get("name") or resources.get(s.get("resourceId")) or f"Terrain {counter[s.get('serviceTypeId')]}"
        )
    return d.get("name", center_id), courts


def availabilities(center_id, day_from, day_to, activity="padel"):
    d = get(
        f"/v2/centers/{center_id}/availabilities",
        {
            "date.from": f"{day_from.isoformat()}T00:00",
            "date.to": f"{day_to.isoformat()}T23:59",
            "activities": activity,
            "partySize": 0,
        },
    )
    return d.get("data", [])


def booking_link(center_id, sport, start, duration, service_id):
    dt = datetime.fromisoformat(start)
    q = urllib.parse.urlencode(
        {"date": dt.date().isoformat(), "time": dt.strftime("%H:%M"), "duration": duration, "serviceId": service_id}
    )
    return f"https://www.anybuddyapp.com/fr/club/{center_id}/{sport}?{q}"


def main():
    p = argparse.ArgumentParser(description="Scrape les disponibilités Anybuddy")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--city", help="ville (ex: paris)")
    g.add_argument("--center", action="append", help="id de club (répétable), ex: 4padel-paris-20")
    p.add_argument("--query", help="filtre texte sur le nom du club")
    p.add_argument("--sport", default="padel", help="padel, tennis, squash, badminton... (défaut: padel)")
    p.add_argument("--date", default=date.today().isoformat(), help="premier jour YYYY-MM-DD (défaut: aujourd'hui)")
    p.add_argument("--days", type=int, default=1, help="nombre de jours (défaut: 1)")
    p.add_argument("--from", dest="hfrom", default="00:00", help="heure de début min HH:MM")
    p.add_argument("--to", dest="hto", default="23:59", help="heure de début max HH:MM")
    p.add_argument("--duration", type=int, action="append", help="durée en minutes (répétable), ex: 90")
    p.add_argument("--format", choices=["table", "csv", "json"], default="table")
    p.add_argument("--delay", type=float, default=1.0, help="pause entre clubs en secondes (défaut: 1)")
    a = p.parse_args()

    if not a.city and not a.center and not a.query:
        a.city = "paris"

    day_from = date.fromisoformat(a.date)
    day_to = day_from + timedelta(days=a.days - 1)

    if a.center:
        center_ids = a.center
    else:
        center_ids = [c["id"] for c in find_centers(a.city, a.query, a.sport)]
        print(f"{len(center_ids)} club(s) trouvé(s)", file=sys.stderr)

    rows = []
    for i, cid in enumerate(center_ids):
        if i:
            time.sleep(a.delay)
        try:
            name, courts = center_details(cid)
            slots = availabilities(cid, day_from, day_to, a.sport)
        except Exception as e:  # un club en erreur ne doit pas bloquer les autres
            print(f"[{cid}] erreur ({e}), ignoré", file=sys.stderr)
            continue
        n = 0
        for slot in slots:
            start = slot["startDateTime"]
            if not (a.hfrom <= start[11:16] <= a.hto):
                continue
            for s in slot.get("services", []):
                if a.duration and s.get("duration") not in a.duration:
                    continue
                n += 1
                rows.append(
                    {
                        "club_id": cid,
                        "club": name,
                        "date": start[:10],
                        "heure": start[11:16],
                        "duree_min": s.get("duration"),
                        "piste": courts.get(s["id"], s["id"]),
                        "prix_eur": round((s.get("discountPrice") or s.get("price") or 0) / 100, 2),
                        "lien": booking_link(cid, a.sport, start, s.get("duration"), s["id"]),
                    }
                )
        print(f"[{cid}] {n} créneau(x)", file=sys.stderr)

    rows.sort(key=lambda r: (r["date"], r["heure"], r["club"], r["piste"] or ""))

    if a.format == "json":
        json.dump(rows, sys.stdout, ensure_ascii=False, indent=2)
        print()
    elif a.format == "csv":
        w = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]) if rows else ["club"])
        w.writeheader()
        w.writerows(rows)
    else:
        for r in rows:
            print(f"{r['date']} {r['heure']}  {r['duree_min']:>3} min  {r['prix_eur']:>6.2f} €  {r['club']} — {r['piste']}")
        print(f"\n{len(rows)} créneau(x)", file=sys.stderr)


if __name__ == "__main__":
    main()
