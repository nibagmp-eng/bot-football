# Architecture — Football Betting Scanner

> Guide de référence pour comprendre, configurer et redéployer ce bot sur une nouvelle instance.

---

## Table des matières

1. [Vue d'ensemble](#1-vue-densemble)
2. [Flux de données](#2-flux-de-données)
3. [Structure des fichiers](#3-structure-des-fichiers)
4. [Dépendances et bibliothèques](#4-dépendances-et-bibliothèques)
5. [Configuration des secrets](#5-configuration-des-secrets)
6. [Paramètres avancés (optionnels)](#6-paramètres-avancés-optionnels)
7. [Logique du filtre de confiance](#7-logique-du-filtre-de-confiance)
8. [Score de dangerosité (mode Live)](#8-score-de-dangerosité-mode-live)
9. [Suivi ROI — historique.csv](#9-suivi-roi--historiquecsv)
10. [Déploiement sur une nouvelle instance](#10-déploiement-sur-une-nouvelle-instance)

---

## 1. Vue d'ensemble

Le bot fonctionne en deux modes parallèles dans la même boucle principale :

| Mode | Déclencheur | Ce qu'il fait |
|---|---|---|
| **Pré-match** | 2 h avant le coup d'envoi | Collecte stats + H2H + buteurs + blessés + compos → analyse IA → 2 messages Telegram |
| **Live** | Toutes les 3 min, matchs en cours | Calcule un score de dangerosité → alerte Telegram si seuil franchi |

---

## 2. Flux de données

### Mode Pré-match

```
API-Football (/fixtures)
    │
    ├─ Filtre : matchs dans les 2 prochaines heures
    ├─ Filtre : ligue(s) dans LEAGUES_FILTER
    │
    ├─▶ /teams/statistics   (stats saison domicile)
    ├─▶ /teams/statistics   (stats saison extérieur)
    ├─▶ /fixtures/headtohead (10 derniers H2H)
    ├─▶ /players/topscorers  (1 appel/ligue, mis en cache)
    ├─▶ /injuries            (blessés & suspendus du match)
    └─▶ /fixtures/lineups    (compos si publiées)
            │
            ▼
    extract_season_metrics()   → dict de ~18 métriques par équipe
    analyze_h2h_patterns()     → V/N/D, BTTS%, Over2.5%, moy. buts
    format_top_scorers()       → top 4 buteurs par équipe
    format_injuries()          → liste des absents
    format_lineups()           → formation + XI de départ
            │
            ▼
    build_prematch_prompt()    → prompt structuré ~2 000 tokens
            │
            ▼
    OpenAI API (gpt-4o-mini)
            │
            ▼  Réponse formatée en sections ## MARCHÉS ...
    _extract_section()         → filtre les lignes N/A / parasites
    _min_stars_in_top3()       → vérifie le niveau de confiance
            │
            ├─ [< ★★★★] → envoi annulé, log console "⏭️ ignoré"
            └─ [≥ ★★★★] → send_telegram_prematch()
                              ├─ Message 1 : Top 3 + Résultats + Buteurs
                              └─ Message 2 : Tirs + Mi-temps + Timing
            │
            ▼
    save_to_history()          → ligne dans historique.csv
```

### Mode Live

```
API-Football (/fixtures?live=all)
    │
    ├─ Filtre : ligue(s) dans LEAGUES_FILTER
    ├─ Filtre : minute ≥ LIVE_MIN_MINUTE (défaut 25')
    │
    ├─▶ /fixtures/statistics  (tirs, corners, possession, xG)
    │
    compute_danger_score()     → score 0–10 basé sur 7 signaux
            │
            ├─ [< LIVE_DANGER_THRESHOLD (6.5)] → ignoré
            ├─ [déjà alerté & score < seuil + ESCALATION_DELTA (1.5)] → ignoré
            └─ [≥ seuil] → OpenAI analyse live → send_telegram_live()
                                │
                                ▼
                          save_to_history()  → ligne dans historique.csv
```

---

## 3. Structure des fichiers

```
bot-football/
├── live-betting/
│   ├── main.py            ← Script principal (tout le bot)
│   ├── requirements.txt   ← Dépendances Python
│   ├── .env               ← Secrets (NE PAS commiter — voir .gitignore)
│   ├── .env.example       ← Template à remplir sur une nouvelle instance
│   └── historique.csv     ← Base de données ROI (auto-créé au premier lancement)
├── .gitignore             ← Exclut .env et historique.csv
├── ARCHITECTURE.md        ← Ce fichier
└── push.sh                ← Script utilitaire de déploiement Git (exclu du repo)
```

### Fonctions clés dans `main.py`

| Fonction | Rôle |
|---|---|
| `_api_get()` | Wrapper HTTP vers API-Football avec gestion d'erreurs |
| `get_team_season_stats()` | Stats de saison d'une équipe dans une ligue |
| `get_head_to_head()` | 10 derniers matchs entre deux équipes |
| `get_league_topscorers()` | Top buteurs d'une ligue (mis en cache par ligue) |
| `get_fixture_injuries()` | Blessés et suspendus d'un match |
| `get_fixture_lineups()` | Compositions publiées |
| `extract_season_metrics()` | Transforme les stats brutes en dict plat utilisable |
| `analyze_h2h_patterns()` | Calcule les patterns H2H (BTTS, Over2.5, timing) |
| `build_prematch_prompt()` | Construit le prompt IA complet (~2 000 tokens) |
| `analyze_prematch_with_openai()` | Orchestre l'appel OpenAI pré-match |
| `compute_danger_score()` | Calcule le score de dangerosité live (0–10) |
| `analyze_live_with_openai()` | Orchestre l'appel OpenAI live |
| `_extract_section()` | Parse une section `## MARCHÉS` de la réponse IA |
| `_min_stars_in_top3()` | Vérifie le niveau de confiance minimum |
| `send_telegram_prematch()` | Envoie 2 messages Telegram formatés |
| `send_telegram_live()` | Envoie l'alerte live Telegram |
| `save_to_history()` | Écrit une ligne dans historique.csv |
| `run_prematch_check()` | Boucle de vérification pré-match (toutes les 10 min) |
| `run_live_scan()` | Boucle de scan live (toutes les 3 min) |

---

## 4. Dépendances et bibliothèques

### Python 3.10+

```
requests>=2.31.0       # Appels HTTP vers API-Football et Telegram
python-dotenv>=1.0.0   # Chargement du fichier .env
openai>=1.30.0         # Analyse IA via GPT-4o-mini
```

### Bibliothèques standard (incluses dans Python, aucune installation)

```
csv, os, sys, time, re, datetime, pathlib
```

### Installation

```bash
cd live-betting
pip install -r requirements.txt
```

### Budget API-Football (plan gratuit)

Le plan gratuit accorde **100 requêtes/jour**. Consommation estimée par match analysé :

| Appel | Requêtes |
|---|---|
| `/teams/statistics` × 2 (dom. + ext.) | 2 |
| `/fixtures/headtohead` | 1 |
| `/players/topscorers` (mis en cache par ligue) | 1 (partagé) |
| `/injuries` | 1 |
| `/fixtures/lineups` | 1 |
| Scan live (`/fixtures?live=all` + `/fixtures/statistics`) | ~2 par cycle |
| **Total pré-match par match** | **~6** |

Avec 100 req/jour : environ **15 matchs pré-match** analysables + scans live continus.

---

## 5. Configuration des secrets

### Sur une nouvelle instance, créer `live-betting/.env` à partir du template :

```bash
cp live-betting/.env.example live-betting/.env
```

Puis renseigner chaque valeur :

---

### `API_FOOTBALL_KEY` — API-Football

- **Obtenir** : [dashboard.api-football.com/register](https://dashboard.api-football.com/register)
- Plan gratuit : 100 req/jour, sans CB
- Coller la clé dans `.env` : `API_FOOTBALL_KEY=votre_clé`

---

### `OPENAI_API_KEY` — OpenAI (analyse IA)

- **Obtenir** : [platform.openai.com/api-keys](https://platform.openai.com/api-keys)
- Modèle utilisé : `gpt-4o-mini` (configurable via `OPENAI_MODEL`)
- Coût estimé : ~$0.002 par analyse pré-match (2 000 tokens)
- Si vide : le bot tourne sans IA (pas d'analyse, pas d'envoi Telegram pré-match)

---

### `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` — Notifications

**Étape 1 — Créer le bot :**
1. Ouvrir Telegram → rechercher `@BotFather`
2. Envoyer `/newbot` → choisir un nom et un username
3. BotFather renvoie un token : `123456789:AAH...` → copier dans `TELEGRAM_BOT_TOKEN`

**Étape 2 — Récupérer votre Chat ID :**
1. Envoyer un message quelconque à votre nouveau bot
2. Ouvrir dans un navigateur :
   ```
   https://api.telegram.org/bot<VOTRE_TOKEN>/getUpdates
   ```
3. Dans la réponse JSON, trouver `"chat": {"id": XXXXXXX}` → copier dans `TELEGRAM_CHAT_ID`

---

### `LEAGUES_FILTER` — Filtre par compétition

```env
# Un seul compétition :
LEAGUES_FILTER=World Cup

# Plusieurs compétitions (séparées par des virgules) :
LEAGUES_FILTER=Premier League,Ligue 1,LaLiga

# Toutes les ligues (laisser vide) :
LEAGUES_FILTER=
```

La correspondance est **insensible à la casse et partielle** : `world cup` matchera `FIFA World Cup`.

Noms courants sur API-Football :
`Premier League` · `Ligue 1` · `LaLiga` · `Bundesliga` · `Serie A` · `Champions League` · `Europa League` · `World Cup`

---

### `DEFAULT_MISE` — Mise par défaut (optionnel)

```env
DEFAULT_MISE=10   # Montant en € pré-rempli dans historique.csv
```

---

## 6. Paramètres avancés (optionnels)

Ces variables ne sont pas dans `.env.example` mais sont toutes personnalisables :

```env
# Live
LIVE_DANGER_THRESHOLD=6.5   # Seuil minimum pour déclencher une alerte (0–10)
LIVE_MIN_MINUTE=25           # Minute à partir de laquelle le scan est actif
LIVE_ESCALATION_DELTA=1.5    # Gain de score requis pour une 2e alerte sur le même match
LIVE_SCAN_INTERVAL=180       # Intervalle entre deux scans live (secondes)

# Pré-match
PREMATCH_LOOKAHEAD_H=2       # Fenêtre d'analyse avant le coup d'envoi (heures)
PREMATCH_SCAN_INTERVAL=600   # Intervalle entre deux vérifications pré-match (secondes)

# IA
OPENAI_MODEL=gpt-4o-mini     # Modèle OpenAI utilisé
```

---

## 7. Logique du filtre de confiance

### Principe

Après l'analyse IA, la réponse contient un bloc `## TOP 3 PICKS` avec 3 paris notés en étoiles :

```
1. PSG gagne + Over 2.5 — Justification stats | ★★★★★
2. Mbappé Buteur Simple — Top scorer 22 buts  | ★★★★☆
3. PSG ou Nul + BTTS Oui — H2H BTTS 70%      | ★★★★☆
```

### Implémentation

```python
def _min_stars_in_top3(top3_text: str) -> int:
    stars = re.findall(r"(★+)", top3_text)
    counts = [len(s) for s in stars]
    return min(counts) if counts else 0
```

La fonction extrait **toutes** les séquences d'étoiles et retourne le **minimum**. Si le pick le moins bien noté est à ★★★★, le minimum est 4.

### Règle d'envoi

```python
if _min_stars_in_top3(top3) < 4:
    print(f"⏭️  Pré-match ignoré (picks < ★★★★)")
    return   # ← Aucun message Telegram envoyé
```

| Minimum Top 3 | Résultat |
|---|---|
| ★★★☆☆ ou moins | Ignoré — aucun Telegram |
| ★★★★☆ | Envoi des 2 messages |
| ★★★★★ | Envoi des 2 messages |

### Filtre de contenu (lignes parasites)

Avant l'envoi, `_extract_section()` supprime automatiquement toute ligne contenant :
`n/a` · `aucun` · `non disponible` · `non publiée` · `insuffisant`

---

## 8. Score de dangerosité (mode Live)

Le score (0–10) agrège 7 signaux pondérés en temps réel :

| Signal | Poids max | Logique |
|---|---|---|
| Tirs cadrés totaux | 2.5 pts | Linéaire de 0 à 12 tirs |
| xG total | 2.0 pts | Linéaire de 0 à 3.0 xG |
| Corners totaux | 1.5 pts | Linéaire de 0 à 10 corners |
| Tirs totaux | 1.5 pts | Linéaire de 0 à 20 tirs |
| Déséquilibre possession | 1.0 pt | Écart > 60/40 = pression marquée |
| Phase de match | 0.5 pt | Bonus si minute ≥ 70' |
| Score 0-0 après 60' | 0.5 pt | Favorise les matchs tendus sans but |

**Seuil de déclenchement** : ≥ 6.5 à partir de la 25e minute.
**Escalade** : une 2e alerte sur le même match nécessite +1.5 point supplémentaire.

---

## 9. Suivi ROI — historique.csv

Le fichier est créé automatiquement au premier lancement. Colonnes :

| Colonne | Rempli par | Description |
|---|---|---|
| `type_alerte` | Bot | `LIVE` ou `PREMATCH` |
| `date`, `heure` | Bot | Horodatage de l'alerte |
| `competition`, `pays` | Bot | Ligue et pays |
| `equipe_domicile`, `equipe_exterieur` | Bot | Noms des équipes |
| `minute` | Bot | Minute du match (Live uniquement) |
| `score_match` | Bot | Score au moment de l'alerte |
| `tirs_cadres_total`, `tirs_totaux`, `corners`, `possession_domicile` | Bot | Stats live |
| `score_danger` | Bot | Score de dangerosité (0–10) |
| `xg_total` | Bot | Expected Goals si disponibles |
| `pari_recommande` | Bot | Pari extrait de l'analyse IA |
| `cote_cible` | Bot | Fourchette de cote IA |
| `confiance` | Bot | Niveau de confiance IA |
| `analyse_complete` | Bot | Texte complet de l'analyse IA |
| `fixture_id` | Bot | ID API-Football du match |
| `resultat` | **Manuel** | `GAGNE` ou `PERDU` après le match |
| `mise` | Bot (défaut) | Montant misé (pré-rempli `DEFAULT_MISE`) |
| `cote_utilisee` | **Manuel** | Cote réellement prise chez le bookmaker |
| `gain_net` | **Calculé** | Automatique si `resultat` + `cote_utilisee` remplis |

Éditable directement dans Excel, Google Sheets ou LibreOffice Calc.

---

## 10. Déploiement sur une nouvelle instance

### Prérequis

- Python 3.10 ou supérieur
- Accès internet (API-Football, OpenAI, Telegram)
- Un compte API-Football (gratuit)
- Un compte OpenAI avec crédit (quelques centimes suffisent)
- Un bot Telegram créé via @BotFather

### Étapes

```bash
# 1. Cloner le dépôt
git clone https://github.com/nibagmp-eng/bot-football.git
cd bot-football

# 2. Installer les dépendances
cd live-betting
pip install -r requirements.txt

# 3. Configurer les secrets
cp .env.example .env
nano .env   # ou tout éditeur de texte

# 4. Lancer le bot
python3 main.py

# 5. Tester le pipeline complet sans attendre de vrais matchs
python3 main.py --simulate
```

### Sur Replit spécifiquement

1. Les secrets peuvent être gérés via le panneau **Secrets** de Replit (Variables d'environnement) au lieu du fichier `.env` — les deux fonctionnent.
2. Le workflow **"Live Betting Scanner"** lance automatiquement `cd live-betting && python3 main.py`.
3. Activer **Always On** dans les paramètres Replit pour que le bot tourne en permanence.

### Vérifier que tout fonctionne

```bash
python3 main.py --simulate
```

La simulation doit produire :
- ✅ Analyse IA pré-match visible dans la console (bleu)
- ✅ 2 messages Telegram reçus sur votre téléphone
- ✅ 1 alerte live Telegram reçue
- ✅ 2 lignes ajoutées dans `historique.csv`
