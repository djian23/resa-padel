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
| `ADMIN_PASSWORD` | mot de passe de `/admin` (**obligatoire**) | — |
| `SECRET_KEY` | clé de session, une longue chaîne aléatoire (**obligatoire en prod**) | aléatoire à chaque démarrage |
| `DISCORD_WEBHOOK_URL` | webhook Discord qui reçoit chaque nouvelle demande | désactivé |
| `SITE_URL` | URL publique du site, pour le lien dans la notif Discord | URL de la requête |
| `DISCOUNT_PERCENT` | remise affichée au client | `25` |
| `COST_DISCOUNT_PERCENT` | remise que tu obtiens (sert au calcul de ta marge dans l'admin) | `50` |
| `DAYS_AHEAD` | nombre de jours réservables | `14` |
| `DATABASE_PATH` | fichier SQLite des demandes | `data/resa_padel.db` |
| `WHATSAPP_TOKEN` | jeton permanent de l'API WhatsApp Cloud (connexion des clients) | mode test |
| `WHATSAPP_PHONE_NUMBER_ID` | id du numéro WhatsApp expéditeur | — |
| `WHATSAPP_TEMPLATE` | nom du modèle de message « Authentication » | `code_connexion` |
| `WHATSAPP_TEMPLATE_LANG` | langue du modèle | `fr` |
| `DEV_SHOW_CODE` | `1` = affiche le code à l'écran tant que WhatsApp n'est pas configuré (tests uniquement) | désactivé |

Webhook Discord : sur ton serveur, *Paramètres du salon → Intégrations → Webhooks → Nouveau webhook → Copier l'URL*.

### Comptes clients et connexion WhatsApp

Les clients se connectent avec leur numéro : ils reçoivent un code à 6 chiffres sur WhatsApp (valable 10 min,
5 essais, 1 envoi toutes les 45 s, 5 par heure). Pas de mot de passe. La session dure 90 jours.
Il faut être connecté pour envoyer une demande : chaque numéro est donc vérifié.

Espace client (`/mes-resas`) : compteur d'économies, prochain match (ajout à l'agenda, itinéraire),
onglets À venir / En attente / Historique (bouton « Re-réserver ») / Refusées-annulées, clubs favoris (étoile
sur la page d'un club, affichés en haut de l'accueil). Le client peut annuler une demande en attente.

**Configurer WhatsApp (API officielle Meta, ~0,03 € par code envoyé en France) :**

1. Crée un compte Meta Business (business.facebook.com) et une app sur developers.facebook.com
   (type « Business »), ajoute le produit **WhatsApp**.
2. Ajoute et vérifie ton numéro expéditeur (un numéro qui n'est pas déjà utilisé sur l'appli WhatsApp).
   Note son **Phone number ID** → `WHATSAPP_PHONE_NUMBER_ID`.
3. Dans WhatsApp Manager → Modèles de message, crée un modèle catégorie **Authentication**, nommé
   `code_connexion`, langue **Français**, avec le bouton **Copier le code**. Attends l'approbation (souvent quelques minutes).
4. Paramètres Business → Utilisateurs système : crée un utilisateur système admin, donne-lui l'app,
   génère un jeton **permanent** avec les permissions `whatsapp_business_messaging` et
   `whatsapp_business_management` → `WHATSAPP_TOKEN`.
5. Ajoute un moyen de paiement dans le compte WhatsApp Business.

Sans ces variables, le code est écrit dans les logs du serveur (et affiché à l'écran si `DEV_SHOW_CODE=1`).

### Choisir les clubs proposés

Par défaut, tous les clubs padel partenaires Anybuddy en France (`data/clubs_padel_france.csv`).
Pour n'en proposer que certains, crée `data/clubs_resa.json` avec la liste de leurs ids Anybuddy :

```json
["coquelicot-padel-boissy-saint-leger", "4padel-paris-20"]
```

Pour rafraîchir la liste complète : `python3 anybuddy_dispo.py --list-clubs -o data/clubs_padel_france.csv`.

### Fonctionnement

- Les créneaux sont lus en direct sur l'API Anybuddy au moment où le client ouvre un jour, avec un cache de 5 min.
- À l'envoi d'une demande, le créneau est revérifié en direct ; s'il a été pris, le client est prévenu.
- Les demandes sont stockées en SQLite. Dans `/admin` : vérifier la dispo, voir ta marge, ouvrir le créneau
  sur Anybuddy, confirmer / refuser avec un message (code d'accès, terrain…).
- Le client garde un lien de suivi `/demande/<token>` qui se rafraîchit tout seul.

### Déploiement

`Procfile` fourni (`gunicorn`), compatible Railway, Render, Heroku… Sur ces plateformes le disque est
souvent éphémère : monte un volume et pointe `DATABASE_PATH` dessus, sinon les demandes sont perdues
à chaque redéploiement.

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
