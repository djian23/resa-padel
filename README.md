# resa-padel

Deux briques :

1. **Le site Resa Padel** (`app.py`) : les clients cherchent un club, voient les créneaux libres à -25 %
   et envoient une demande de réservation. Tu reçois la demande sur Discord, tu réserves, puis tu
   confirmes depuis `/admin` : le client voit la confirmation sur sa page de suivi.
2. **Le scraper** (`anybuddy_dispo.py`) : export en ligne de commande des disponibilités Anybuddy.

## Le site

### Lancer en local

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
ADMIN_PASSWORD=monmotdepasse .venv/bin/python app.py      # http://localhost:5000
```

### Variables d'environnement

| Variable | Rôle | Défaut |
|---|---|---|
| `ADMIN_PASSWORD` | mot de passe initial de `/admin` (ensuite, change-le depuis `/admin/securite`) | — |
| `ADMIN_PASSWORD_RESET` | `1` = secours si mot de passe oublié : `ADMIN_PASSWORD` redevient valable | — |
| `SECRET_KEY` | clé de session, une longue chaîne aléatoire (**obligatoire en prod**) | aléatoire à chaque démarrage |
| `DISCORD_WEBHOOK_URL` | webhook Discord qui reçoit chaque nouvelle demande | désactivé |
| `SITE_URL` | URL publique du site, pour le lien dans la notif Discord | URL de la requête |
| `DISCOUNT_PERCENT` | remise affichée au client | `25` |
| `COST_DISCOUNT_PERCENT` | remise que tu obtiens (sert au calcul de ta marge dans l'admin) | `50` |
| `DAYS_AHEAD` | nombre de jours réservables | `14` |
| `DATABASE_PATH` | fichier SQLite des demandes | `data/resa_padel.db` |
| `WA_BOT_URL` | URL du bot WhatsApp Baileys (`wa-bot/`) | mode test |
| `WA_BOT_SECRET` | clé partagée avec le bot | — |
| `WHATSAPP_TOKEN` | (alternative) jeton de l'API officielle WhatsApp Cloud | — |
| `WHATSAPP_PHONE_NUMBER_ID` | id du numéro WhatsApp expéditeur | — |
| `WHATSAPP_TEMPLATE` | nom du modèle de message « Authentication » | `code_connexion` |
| `WHATSAPP_TEMPLATE_LANG` | langue du modèle | `fr` |
| `DEV_SHOW_CODE` | `1` = affiche le code à l'écran tant que WhatsApp n'est pas configuré (tests uniquement) | désactivé |

Webhook Discord : sur ton serveur, *Paramètres du salon → Intégrations → Webhooks → Nouveau webhook → Copier l'URL*.

### Comptes clients et connexion WhatsApp

Deux façons de se connecter (onglets « Téléphone » / « E-mail ») :

- **Téléphone** : code à 6 chiffres reçu sur WhatsApp (valable 10 min, 5 essais, 1 envoi toutes les 45 s, 5 par heure).
- **E-mail + mot de passe** : création de compte, connexion (8 échecs max par 15 min), « mot de passe oublié »
  par code WhatsApp envoyé au numéro du compte.

La session dure 90 jours. **Un numéro vérifié est obligatoire pour réserver** : un client inscrit par e-mail
ajoute son numéro (code WhatsApp) au moment de sa première demande ou depuis `/compte`. Si ce numéro appartenait
à un compte « téléphone seul », les deux comptes sont fusionnés (demandes et favoris). Page `/compte` : nom,
e-mail, mot de passe, numéro.

Espace client (`/mes-resas`) : compteur d'économies, prochain match (ajout à l'agenda, itinéraire),
onglets À venir / En attente / Historique (bouton « Re-réserver ») / Refusées-annulées, clubs favoris (étoile
sur la page d'un club, affichés en haut de l'accueil). Le client peut annuler une demande en attente.

**Envoi WhatsApp : bot Baileys (`wa-bot/`)**

Un petit service Node garde une session WhatsApp ouverte sur un numéro classique (comme WhatsApp Web).
Il envoie les codes de connexion et prévient le client quand tu confirmes ou refuses sa demande.
Il n'est pas exposé sur Internet : seul le site lui parle, avec une clé secrète.

1. Prends une **puce dédiée** (jamais ton numéro perso) et installe WhatsApp (ou WhatsApp Business) dessus.
2. Lance le bot : `cd wa-bot && npm install && WA_BOT_SECRET=un-long-secret AUTH_DIR=./auth npm start`.
3. Côté site : `WA_BOT_URL=http://<hôte du bot>:3001` et `WA_BOT_SECRET=<le même secret>`.
4. Va sur `/admin/whatsapp` et scanne le QR code depuis le téléphone du bot
   (WhatsApp → Réglages → Appareils connectés → Connecter un appareil). La session est gardée dans `AUTH_DIR`.

⚠️ Baileys n'est pas une API officielle : WhatsApp peut bannir le numéro. Le bot limite les envois
(8 messages par destinataire et par heure, 20 par minute au total, délais « humains »), mais garde une puce
de secours et évite tout envoi en masse. Laisse le téléphone du bot allumé de temps en temps.

Variables du bot : `WA_BOT_SECRET` (obligatoire), `PORT` (3001), `AUTH_DIR` (`./auth`, **à mettre sur un volume**),
`RECIPIENT_MAX_PER_HOUR` (8), `GLOBAL_MAX_PER_MINUTE` (20).

*Alternative :* l'API officielle WhatsApp Cloud de Meta reste supportée (`WHATSAPP_TOKEN`,
`WHATSAPP_PHONE_NUMBER_ID`, modèle « Authentication » `code_connexion`), sans risque de ban mais avec
validation Meta et ~0,03 € par code. Elle n'envoie que les codes, pas les notifications.

Sans bot ni API Meta, le code est écrit dans les logs du serveur (et affiché à l'écran si `DEV_SHOW_CODE=1`).

### Choisir les clubs proposés

Le site propose les clubs de `data/clubs_resa.json`, généré à partir de la liste du Discord
(`data/clubs_discord.json` : nom, ville, région, département, lien Anybuddy) :

```bash
python3 scripts/import_clubs.py                  # ou : python3 scripts/import_clubs.py nouvelle_liste.json
```

Le script récupère l'id Anybuddy depuis chaque lien (ou depuis la table `MANUEL` du script pour les clubs sans lien),
vérifie sur l'API que le club existe, est partenaire et propose du padel, puis affiche les clubs écartés et pourquoi.
Redémarre le site après l'import. Sans `data/clubs_resa.json`, le site propose tous les clubs padel partenaires
de France (`data/clubs_padel_france.csv`).

Recherche sur l'accueil : nom du club, ville, code postal, région ou numéro de département (`75`, `2A`, `BE`).

### Fonctionnement

- Les créneaux sont lus en direct sur l'API Anybuddy au moment où le client ouvre un jour, avec un cache de 5 min.
- À l'envoi d'une demande, le créneau est revérifié en direct ; s'il a été pris, le client est prévenu.
- Les demandes sont stockées en SQLite. Dans `/admin` : vérifier la dispo, voir ta marge, ouvrir le créneau
  sur Anybuddy, confirmer / refuser avec un message (code d'accès, terrain…).
- Le client garde un lien de suivi `/demande/<token>` qui se rafraîchit tout seul.

### Déploiement (ex. Railway : 2 services depuis ce repo)

- **Site** : racine du repo, `Procfile` (`gunicorn`). Volume monté sur `/data`, `DATABASE_PATH=/data/resa_padel.db`.
- **Bot** : dossier racine `wa-bot`, commande `npm start`. Volume monté sur `/data`, `AUTH_DIR=/data/auth`.
  Pas de domaine public : le site l'appelle par le réseau privé (`WA_BOT_URL=http://<nom-du-service>.railway.internal:3001`).

Sans volume, les demandes (site) ou la liaison WhatsApp (bot) sont perdues à chaque redéploiement.

## Le scraper

Export des disponibilités de terrains sur [Anybuddy](https://www.anybuddyapp.com/fr).

Il utilise l'API en lecture seule d'Anybuddy ([doc](https://api.anybuddyapp.com/doc/disponibilites)) :

- `GET /v2/centers?city=…&activity=padel` : liste des clubs
- `GET /v1/centers/{id}` : détail d'un club (noms des pistes)
- `GET /v2/centers/{id}/availabilities?date.from=…&date.to=…&activities=padel` : créneaux libres

Python 3 seul, aucune dépendance.

## Utilisation

Par défaut, le script interroge **tous les clubs de France** référencés sur Anybuddy pour le sport choisi.
Les clubs non partenaires (référencés mais pas réservables via Anybuddy) et les clubs supprimés sont ignorés.
Un passage complet sur le padel en France (~580 clubs) prend environ 7 minutes.

```bash
# Tous les clubs de padel de France, aujourd'hui, en CSV
python3 anybuddy_dispo.py --format csv -o dispo_france.csv

# Liste des clubs seulement (sans les créneaux)
python3 anybuddy_dispo.py --list-clubs -o clubs.csv

# Padel à Paris aujourd'hui
python3 anybuddy_dispo.py --city paris

# Lyon, 3 jours à partir du 5 décembre, entre 18h et 22h, créneaux de 90 min
python3 anybuddy_dispo.py --city lyon --date 2026-12-05 --days 3 --from 18:00 --to 22:00 --duration 90

# Clubs précis, export CSV (avec lien de réservation)
python3 anybuddy_dispo.py --center 4padel-paris-20 --center paris-padel --format csv > dispo.csv

# Autre sport
python3 anybuddy_dispo.py --city paris --sport tennis --format json
```

Options : `--city`, `--center` (répétable), `--query` (nom du club), `--country FR|ES|BE|CH|all`,
`--include-non-partners`, `--sport`, `--date`, `--days`, `--from` / `--to` (heure de début),
`--duration` (répétable), `--format table|csv|json`, `-o fichier`, `--workers`, `--delay`, `--list-clubs`.

Colonnes : `club_id, club, ville, code_postal, date, heure, duree_min, piste, prix_eur, lien`.

Une clé API Anybuddy (gratuite, via https://www.anybuddyapp.com/fr/pro/integrations#acces) peut être passée
dans `ANYBUDDY_API_KEY` ; aujourd'hui les endpoints répondent aussi sans clé.

Bonnes pratiques demandées par Anybuddy : pas plus d'un appel par club et par minute, mise en cache de 5 minutes.
