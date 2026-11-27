#!/usr/bin/env python3
"""Récupère les créneaux disponibles sur Anybuddy (https://www.anybuddyapp.com).

Utilise l'API publique en lecture seule documentée sur
https://api.anybuddyapp.com/doc/disponibilites

Exemples :
    python3 anybuddy_dispo.py --format csv -o dispo_france.csv     # tous les clubs de France
    python3 anybuddy_dispo.py --list-clubs -o clubs.csv            # liste des clubs seulement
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
from concurrent.futures import ThreadPoolExecutor, as_completed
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


def scrape_center(center, a, day_from, day_to):
    """Renvoie la liste des créneaux d'un club (dicts prêts à exporter)."""
    cid = center["id"]
    slots = availabilities(cid, day_from, day_to, a.sport)
    slots = [x for x in slots if a.hfrom <= x["startDateTime"][11:16] <= a.hto]
    if not slots:
        return []  # pas besoin d'appeler le détail du club
    name, courts = center_details(cid)
    addr = center.get("address") or {}
    rows = []
    for slot in slots:
        start = slot["startDateTime"]
        for s in slot.get("services", []):
            if a.duration and s.get("duration") not in a.duration:
                continue
            rows.append(
                {
                    "club_id": cid,
                    "club": name.strip(),
                    "ville": addr.get("city"),
                    "code_postal": addr.get("postalCode"),
                    "date": start[:10],
                    "heure": start[11:16],
                    "duree_min": s.get("duration"),
                    "piste": courts.get(s["id"], s["id"]),
                    "prix_eur": round((s.get("discountPrice") or s.get("price") or 0) / 100, 2),
                    "lien": booking_link(cid, a.sport, start, s.get("duration"), s["id"]),
                }
            )
    return rows


def main():
    p = argparse.ArgumentParser(description="Scrape les disponibilités Anybuddy (par défaut : tous les clubs de France)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--city", help="limiter à une ville (ex: paris)")
    g.add_argument("--center", action="append", help="id de club (répétable), ex: 4padel-paris-20")
    p.add_argument("--query", help="filtre texte sur le nom du club")
    p.add_argument("--country", default="FR", help="code pays (FR, ES, BE, CH) ou 'all' (défaut: FR)")
    p.add_argument("--include-non-partners", action="store_true",
                   help="interroger aussi les clubs non partenaires (ils n'ont normalement aucun créneau)")
    p.add_argument("--sport", default="padel", help="padel, tennis, squash, badminton... (défaut: padel)")
    p.add_argument("--date", default=date.today().isoformat(), help="premier jour YYYY-MM-DD (défaut: aujourd'hui)")
    p.add_argument("--days", type=int, default=1, help="nombre de jours (défaut: 1)")
    p.add_argument("--from", dest="hfrom", default="00:00", help="heure de début min HH:MM")
    p.add_argument("--to", dest="hto", default="23:59", help="heure de début max HH:MM")
    p.add_argument("--duration", type=int, action="append", help="durée en minutes (répétable), ex: 90")
    p.add_argument("--format", choices=["table", "csv", "json"], default="table")
    p.add_argument("-o", "--output", help="fichier de sortie (défaut: écran)")
    p.add_argument("--workers", type=int, default=4, help="requêtes en parallèle (défaut: 4)")
    p.add_argument("--delay", type=float, default=0.5, help="pause après chaque club, par worker (défaut: 0.5 s)")
    p.add_argument("--list-clubs", action="store_true", help="liste seulement les clubs, sans les créneaux")
    a = p.parse_args()

    day_from = date.fromisoformat(a.date)
    day_to = day_from + timedelta(days=a.days - 1)

    if a.center:
        centers = [{"id": c} for c in a.center]
    else:
        centers = find_centers(a.city, a.query, a.sport)
        total = len(centers)
        if a.country.lower() != "all":
            centers = [c for c in centers if (c.get("address") or {}).get("country", "").upper() == a.country.upper()]
        if not a.include_non_partners:
            centers = [c for c in centers if c.get("isPartner")]
        print(f"{total} club(s) {a.sport} sur Anybuddy, {len(centers)} retenu(s) "
              f"(pays={a.country}, {'tous' if a.include_non_partners else 'partenaires seulement'})", file=sys.stderr)

    out = open(a.output, "w", newline="", encoding="utf-8") if a.output else sys.stdout

    if a.list_clubs:
        w = csv.writer(out)
        w.writerow(["club_id", "club", "ville", "code_postal", "pays", "partenaire", "lat", "lon"])
        for c in centers:
            ad, loc = c.get("address") or {}, c.get("location") or {}
            w.writerow([c["id"], c.get("name"), ad.get("city"), ad.get("postalCode"), ad.get("country"),
                        c.get("isPartner"), loc.get("lat"), loc.get("lon")])
        return

    def job(center):
        try:
            return center["id"], scrape_center(center, a, day_from, day_to), None
        except Exception as e:  # un club en erreur ne doit pas bloquer les autres
            return center["id"], [], e
        finally:
            time.sleep(a.delay)

    rows, errors, done = [], [], 0
    with ThreadPoolExecutor(max_workers=max(1, a.workers)) as ex:
        for fut in as_completed([ex.submit(job, c) for c in centers]):
            cid, r, err = fut.result()
            done += 1
            rows += r
            if err:
                errors.append(cid)
                print(f"\n[{cid}] erreur ({err}), ignoré", file=sys.stderr)
            if sys.stderr.isatty():
                print(f"\r{done}/{len(centers)} clubs, {len(rows)} créneaux", end="", file=sys.stderr)
            elif done % 50 == 0 or done == len(centers):
                print(f"{done}/{len(centers)} clubs, {len(rows)} créneaux", file=sys.stderr)
    print(f"\nTerminé : {len(rows)} créneau(x) dans {len({r['club_id'] for r in rows})} club(s), "
          f"{len(errors)} club(s) en erreur", file=sys.stderr)

    rows.sort(key=lambda r: (r["date"], r["heure"], r["club"], r["piste"] or ""))

    if a.format == "json":
        json.dump(rows, out, ensure_ascii=False, indent=2)
    elif a.format == "csv":
        w = csv.DictWriter(out, fieldnames=list(rows[0]) if rows else ["club"])
        w.writeheader()
        w.writerows(rows)
    else:
        for r in rows:
            print(f"{r['date']} {r['heure']}  {r['duree_min']:>3} min  {r['prix_eur']:>6.2f} €  "
                  f"{r['club']} ({r['ville']}) — {r['piste']}", file=out)


if __name__ == "__main__":
    main()
