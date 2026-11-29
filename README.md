# INSIA

INSIA est un assistant numérique destiné aux étudiants de l’INSA Lyon. Le
projet a pour objectif de centraliser les informations utiles à la vie
étudiante : emploi du temps, événements, tâches et, à terme, assistance par
IA.

> **Statut :** projet en développement. Le backend et le module calendrier
> constituent actuellement le premier périmètre fonctionnel.

## Fonctionnalités actuelles

- créer, consulter, modifier et supprimer des événements personnels ;
- filtrer les événements par période ;
- importer un calendrier au format iCalendar (`.ics`) ;
- synchroniser un calendrier iCalendar distant ;
- exposer les outils calendrier nécessaires à un assistant IA ;
- isoler les données par utilisateur via l’en-tête `X-Owner-ID`.

Les fonctionnalités d’orientation, de gestion des mails, de tâches et de
tableau de bord sont prévues mais ne sont pas encore considérées comme
disponibles.

## Architecture

```text
INSIA/
├── backend/       API FastAPI, logique métier, persistance et tests
├── frontend/      Interface web (en cours de développement)
├── docs/          Documentation technique et décisions d’implémentation
└── scripts/       Scripts utilitaires
```

Le backend utilise Python 3.14+, FastAPI et PostgreSQL. La gestion des
calendriers s’appuie sur le format iCalendar.

## Installation du backend

### Prérequis

- Python 3.14 ou supérieur ;
- PostgreSQL accessible localement ou sur le réseau ;
- `pip` ou [uv](https://docs.astral.sh/uv/).

### Configuration

Depuis la racine du dépôt :

```powershell
Copy-Item backend\.env.example backend\.env
```

Modifiez ensuite `backend\.env` avec les paramètres de votre environnement,
notamment `DATABASE_URL`.

### Environnement Python

Avec un environnement virtuel Python classique :

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r backend\requirements.txt
```

Avec `uv` :

```powershell
cd backend
uv sync
```

### Lancer l’API

Depuis le dossier `backend` :

```powershell
python -m uvicorn app.main:app --reload
```

L’API est alors disponible à l’adresse `http://127.0.0.1:8000`. La
documentation interactive est accessible sur
[`/docs`](http://127.0.0.1:8000/docs) et [`/redoc`](http://127.0.0.1:8000/redoc).

## Tester

Les tests du backend peuvent être lancés depuis le dossier `backend` :

```powershell
python -m pytest
```

Les tests du calendrier utilisent un dépôt en mémoire pour les scénarios
unitaires et API ; PostgreSQL n’est donc pas nécessaire pour cette suite.

## API calendrier

Toutes les routes calendrier nécessitent l’en-tête `X-Owner-ID` :

| Méthode  | Route                                   | Description                    |
|----------|-----------------------------------------|--------------------------------|
| `GET`    | `/api/calendar/events`                  | Lister les événements          |
| `POST`   | `/api/calendar/events`                  | Créer un événement             |
| `GET`    | `/api/calendar/events/{id}`             | Consulter un événement         |
| `PATCH`  | `/api/calendar/events/{id}`             | Modifier un événement          |
| `DELETE` | `/api/calendar/events/{id}`             | Supprimer un événement         |
| `POST`   | `/api/calendar/sources/{source}/import` | Importer un fichier iCalendar  |
| `POST`   | `/api/calendar/sources/{source}/sync`   | Synchroniser un flux iCalendar |

Exemple :

```powershell
curl.exe -H "X-Owner-ID: 1" http://127.0.0.1:8000/api/calendar/events
```

## Agent IA de gestion

L'assistant (`/assistant`, `POST /api/ai/chat`) est un agent connecté aux
modules de l'application (code dans `backend/app/agent/`). Il dispose de 27
outils : recherche globale, lecture du tableau de bord, navigation, CRUD
générique (tâches, événements associatifs, catégories d'emails, brouillons),
corbeille et restauration, emails (recherche, lecture intégrale, classement
intelligent, archivage, brouillons de réponse), analyses, statistiques,
permissions, historique, ainsi que les 7 outils calendrier existants.

- **Boîte mail en lecture seule** : la boîte INSA (`partage.insa-lyon.fr`) est
  lue en IMAP sans jamais être modifiée. Catégories, sous-catégories,
  priorités, étiquettes, archives et corbeille sont stockées dans INSIA.
- **Pas d'envoi d'email** : `send_email` crée uniquement un brouillon.
- **Permissions** : lecture directe ; création, modification et mise en
  corbeille selon `AGENT_ALLOW_WRITE`. Les suppressions définitives, les
  suppressions calendrier et les suppressions de plus de 20 éléments
  attendent une confirmation via le bouton « Confirmer » de l'assistant.
  Le modèle ne peut pas confirmer à la place de l'utilisateur.
- **Historique** : chaque action (succès, erreur, refus, attente) est journalisée
  (`GET /api/agent/history`).

| Méthode | Route | Rôle |
|---|---|---|
| `GET` | `/api/agent/tools` | Outils et niveau de permission |
| `POST` | `/api/agent/tools/{nom}` | Exécuter un outil (`{"arguments": {...}}`) |
| `GET` | `/api/agent/actions/pending` | Actions en attente de confirmation |
| `POST` | `/api/agent/actions/{id}/confirm` · `/cancel` | Confirmer / annuler |
| `GET/POST/PATCH/DELETE` | `/api/agent/tasks`, `/api/agent/association-events` | Données du tableau de bord |
| `GET` | `/api/agent/emails/overlay` | Couche INSIA appliquée à la liste des emails |

### Changements de cours reçus par email

`backend/app/agent/schedule_changes.py` analyse les nouveaux emails toutes les
`SCHEDULE_WATCH_INTERVAL_MINUTES` (15 par défaut, `0` pour désactiver) ou à la
demande (« Analyser mes derniers emails », ou « Mets à jour mon planning » dans
le chat). Le modèle extrait les annulations, reports, changements d'horaire, de
salle, d'enseignant ou de modalité, les remplacements et les séances
exceptionnelles, en s'appuyant sur le planning réel. Des règles dans le code
décident ensuite :

- **appliqué automatiquement** seulement si la modification est confirmée,
  concerne ton groupe et vise un seul cours à venir qui correspond à l'email ;
- **à confirmer** (bouton dans la notification) si c'est ambigu, contradictoire,
  peu sûr ou si le groupe ne peut pas être vérifié ;
- **ignoré** pour une proposition ou un sondage, un autre groupe ou un cours passé ;
  les copies transférées, les emails déjà traités et les modifications déjà
  présentes ne sont jamais appliqués deux fois ; l'email le plus récent l'emporte.

Un cours annulé reste dans le planning avec le préfixe `[ANNULÉ]`. Chaque
modification ajoute une note `[INSIA]` (email et citation) et garde un instantané
avant/après, ce qui permet de l'expliquer et de l'annuler. Après une
synchronisation ICS, qui réimporte l'emploi du temps officiel, les changements
sont réappliqués et les anciens créneaux en doublon sont supprimés. Si le
planning ne contient aucun cours importé, aucun email n'est consommé.
`STUDENT_PROFILE` (ex. `3TC, groupe B`) aide à savoir si un email te concerne.

### Tâches créées automatiquement depuis les emails

`backend/app/agent/email_tasks.py` analyse aussi les nouveaux emails (même
boucle, et boutons « Chercher des tâches dans mes emails » dans le tableau de
bord ou « Mes tâches ») pour créer les actions à faire : devoirs et rendus,
inscriptions, formulaires, documents à signer ou fournir, paiements, réponses
attendues, préparations. Chaque tâche reçoit une échéance, une priorité
(`Urgent` si l'échéance tombe dans moins de 48 h), une matière, des consignes,
ainsi que l'email source et la citation qui la justifie. Une tâche est créée
automatiquement seulement si l'action est obligatoire, te concerne, n'est pas
passée et n'existe pas déjà. Les rappels, les transferts et les nouveaux scans
ne créent jamais de doublon. Les cas incertains apparaissent en notification
avec les boutons « Créer la tâche » et « Ignorer ».

Tests de l'agent (base PostgreSQL dédiée, boîte mail simulée) :

```powershell
docker compose exec db createdb -U insia insia_test
docker run --rm --network insia_default -v ${PWD}/backend:/src -w /src `
  -e UV_PROJECT_ENVIRONMENT=/tmp/venv `
  -e TEST_DATABASE_URL=postgresql://insia:<mot_de_passe>@db:5432/insia_test `
  ghcr.io/astral-sh/uv:python3.14-bookworm-slim uv run --extra test python -m pytest
```

## Documentation et contribution

- [Documentation technique](docs/README-technical.md) : architecture cible, conventions,
  décisions d’implémentation et feuille de route ;
- [Catalogue des formations de l’INSA Lyon](https://www.insa-lyon.fr/fr/formation/catalogue).

Avant de proposer une modification, créez une branche dédiée, ajoutez ou
mettez à jour les tests concernés, puis ouvrez une pull request décrivant le
changement.

Ne commitez jamais de fichier `.env`, de mot de passe ou de clé secrète.
