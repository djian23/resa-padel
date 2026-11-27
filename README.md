# resa-padel

Scraper des disponibilités de terrains sur [Anybuddy](https://www.anybuddyapp.com/fr).

Il utilise l'API en lecture seule d'Anybuddy ([doc](https://api.anybuddyapp.com/doc/disponibilites)) :

- `GET /v2/centers?city=…&activity=padel` : liste des clubs
- `GET /v1/centers/{id}` : détail d'un club (noms des pistes)
- `GET /v2/centers/{id}/availabilities?date.from=…&date.to=…&activities=padel` : créneaux libres

Python 3 seul, aucune dépendance.

## Utilisation

```bash
# Padel à Paris aujourd'hui
python3 anybuddy_dispo.py --city paris

# Lyon, 3 jours à partir du 5 décembre, entre 18h et 22h, créneaux de 90 min
python3 anybuddy_dispo.py --city lyon --date 2026-12-05 --days 3 --from 18:00 --to 22:00 --duration 90

# Clubs précis, export CSV (avec lien de réservation)
python3 anybuddy_dispo.py --center 4padel-paris-20 --center paris-padel --format csv > dispo.csv

# Autre sport
python3 anybuddy_dispo.py --city paris --sport tennis --format json
```

Options : `--city`, `--center` (répétable), `--query` (nom du club), `--sport`, `--date`, `--days`,
`--from` / `--to` (heure de début), `--duration` (répétable), `--format table|csv|json`, `--delay`.

Une clé API Anybuddy (gratuite, via https://www.anybuddyapp.com/fr/pro/integrations#acces) peut être passée
dans `ANYBUDDY_API_KEY` ; aujourd'hui les endpoints répondent aussi sans clé.

Bonnes pratiques demandées par Anybuddy : pas plus d'un appel par club et par minute, mise en cache de 5 minutes.
