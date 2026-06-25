#!/usr/bin/env python3
"""
Football Betting Scanner — Pré-match + Live
• Pré-match : analyse IA 2h avant le coup d'envoi (forme, over/under, favori)
• Live      : alerte dès que l'indice de dangerosité s'enflamme (peu importe la minute)
"""

import csv
import os
import sys
import time
import requests
from datetime import datetime, timedelta
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

# ─── Configuration ────────────────────────────────────────────────────────────

API_KEY        = os.getenv("API_FOOTBALL_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL   = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

TELEGRAM_TOKEN   = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

API_BASE_URL = "https://v3.football.api-sports.io"
HEADERS      = {"x-apisports-key": API_KEY}

# ── Live ──────────────────────────────────────────────────────────────────────
LIVE_DANGER_THRESHOLD  = float(os.getenv("LIVE_DANGER_THRESHOLD",  "6.5"))
LIVE_MIN_MINUTE        = int(os.getenv("LIVE_MIN_MINUTE",           "25"))
LIVE_ESCALATION_DELTA  = float(os.getenv("LIVE_ESCALATION_DELTA",  "1.5"))
LIVE_SCAN_INTERVAL     = int(os.getenv("LIVE_SCAN_INTERVAL",        "180"))   # secondes

# ── Pré-match ─────────────────────────────────────────────────────────────────
PREMATCH_LOOKAHEAD_H   = int(os.getenv("PREMATCH_LOOKAHEAD_H",      "2"))     # heures avant KO
PREMATCH_SCAN_INTERVAL = int(os.getenv("PREMATCH_SCAN_INTERVAL",    "600"))   # secondes

# ── Divers ────────────────────────────────────────────────────────────────────
HISTORY_FILE = Path(__file__).parent / "historique.csv"
DEFAULT_MISE = float(os.getenv("DEFAULT_MISE", "10"))

_raw_filter = os.getenv("LEAGUES_FILTER", "")
LEAGUES_FILTER: list[str] = (
    [l.strip() for l in _raw_filter.split(",") if l.strip()]
    if _raw_filter.strip() else []
)

# ─── Colonnes CSV ─────────────────────────────────────────────────────────────

CSV_COLUMNS = [
    "type_alerte",        # LIVE / PREMATCH
    "date", "heure", "competition", "pays",
    "equipe_domicile", "equipe_exterieur",
    "minute",             # minute match pour LIVE, vide pour PREMATCH
    "score_match",        # ex. "0-0" pour LIVE, vide pour PREMATCH
    "tirs_cadres_total", "tirs_totaux", "corners", "possession_domicile",
    "score_danger",       # indice de dangerosité 0-10
    "xg_total",           # Expected Goals si dispo via API, sinon vide
    "pari_recommande", "cote_cible", "confiance",
    "analyse_complete", "fixture_id",
    # ↓ À remplir manuellement dans Excel / Google Sheets après le match
    "resultat",           # GAGNE / PERDU (laisser vide si non joué)
    "mise",               # montant misé en € (pré-rempli avec DEFAULT_MISE)
    "cote_utilisee",      # cote réellement prise chez le bookmaker
    "gain_net",           # calculé auto si cote_utilisee + résultat remplis
]

# ─── Couleurs console ─────────────────────────────────────────────────────────

RESET  = "\033[0m"
RED    = "\033[91m"
GREEN  = "\033[92m"
YELLOW = "\033[93m"
CYAN   = "\033[96m"
BLUE   = "\033[94m"
MAGENTA= "\033[95m"
BOLD   = "\033[1m"
DIM    = "\033[2m"


# ─── Utilitaires API ──────────────────────────────────────────────────────────

def _api_get(path: str, params: dict) -> list | dict:
    """Appel GET API-Football avec gestion d'erreur. Retourne response[] ou {}."""
    try:
        r = requests.get(
            f"{API_BASE_URL}{path}",
            headers=HEADERS,
            params=params,
            timeout=12,
        )
        r.raise_for_status()
        data = r.json()
        return data.get("response", [])
    except requests.exceptions.RequestException as e:
        print(f"{YELLOW}[API] Erreur {path} : {e}{RESET}")
        return []


def current_season() -> int:
    """Retourne l'année de saison courante (ex. 2024 pour saison 2024-25)."""
    now = datetime.now()
    return now.year if now.month >= 8 else now.year - 1


# ─── API — Matchs Live ────────────────────────────────────────────────────────

def get_live_fixtures() -> list[dict]:
    resp = _api_get("/fixtures", {"live": "all"})
    return resp if isinstance(resp, list) else []


def get_fixture_statistics_raw(fixture_id: int) -> list[dict]:
    resp = _api_get("/fixtures/statistics", {"fixture": fixture_id})
    return resp if isinstance(resp, list) else []


def parse_statistics(stats_response: list) -> dict:
    """Agrège les statistiques des deux équipes (somme)."""
    aggregated: dict[str, int | float] = {}
    for team_stats in stats_response:
        for stat in team_stats.get("statistics", []):
            key   = stat["type"]
            value = stat["value"]
            if isinstance(value, (int, float)):
                aggregated[key] = aggregated.get(key, 0) + float(value)
    return aggregated


def get_team_statistics_split(stats_response: list) -> tuple[dict, dict]:
    """Retourne les statistiques séparées par équipe (domicile, extérieur)."""
    teams: list[dict] = []
    for team_stats in stats_response:
        team_data: dict = {}
        for stat in team_stats.get("statistics", []):
            key   = stat["type"]
            value = stat["value"]
            if isinstance(value, (int, float)):
                team_data[key] = float(value)
            elif isinstance(value, str):
                team_data[key] = value
        teams.append(team_data)
    if len(teams) >= 2:
        return teams[0], teams[1]
    return {}, {}


def extract_xg(stats_response: list) -> float | None:
    """Extrait le xG total (domicile + extérieur) si disponible dans l'API."""
    total_xg = 0.0
    found = False
    for team_stats in stats_response:
        for stat in team_stats.get("statistics", []):
            if stat["type"] == "expected_goals":
                try:
                    total_xg += float(stat["value"] or 0)
                    found = True
                except (TypeError, ValueError):
                    pass
    return round(total_xg, 2) if found else None


# ─── API — Pré-match ──────────────────────────────────────────────────────────

def get_todays_fixtures() -> list[dict]:
    """Récupère tous les matchs du jour (planifiés ou en cours)."""
    today = datetime.now().strftime("%Y-%m-%d")
    resp = _api_get("/fixtures", {"date": today})
    return resp if isinstance(resp, list) else []


def get_team_season_stats(team_id: int, league_id: int, season: int) -> dict:
    """
    Retourne les stats de saison d'une équipe (buts, tirs, corners moyens…).
    Endpoint : /teams/statistics
    """
    resp = _api_get("/teams/statistics", {
        "team":   team_id,
        "league": league_id,
        "season": season,
    })
    if isinstance(resp, dict):
        return resp
    if isinstance(resp, list) and resp:
        return resp[0]
    return {}


def get_head_to_head(home_id: int, away_id: int, last: int = 5) -> list[dict]:
    """Retourne les N derniers H2H entre deux équipes."""
    resp = _api_get("/fixtures/headtohead", {
        "h2h":  f"{home_id}-{away_id}",
        "last": last,
    })
    return resp if isinstance(resp, list) else []


# ─── Score de dangerosité ─────────────────────────────────────────────────────

def _danger_bar(score: float) -> str:
    """Barre de progression visuelle pour Telegram (10 blocs)."""
    filled = min(round(score), 10)
    bar    = "█" * filled + "░" * (10 - filled)
    return f"`[{bar}]`"


def compute_danger_score(stats: dict) -> tuple[float, str, str]:
    """
    Calcule un indice de dangerosité 0–10 :
      - Tirs cadrés    50 % — probabilité de but directe
      - Tirs totaux    20 % — volume offensif
      - Corners        20 % — pression territoriale
      - Arrêts gardien 10 % — gardien sous pression
    Retourne (score, label, couleur_ansi).
    """
    shots_on    = float(stats.get("Shots on Goal",    0) or 0)
    shots_total = float(stats.get("Total Shots",      0) or 0)
    corners     = float(stats.get("Corner Kicks",     0) or 0)
    saves       = float(stats.get("Goalkeeper Saves", 0) or 0)

    pts = (
        min(shots_on    / 12, 1.0) * 5.0
        + min(shots_total / 20, 1.0) * 2.0
        + min(corners   / 10, 1.0) * 2.0
        + min(saves     / 6,  1.0) * 1.0
    )
    score = round(min(pts, 10.0), 1)

    if score >= 8.5:
        label, color = "🔥 EXTRÊME", RED
    elif score >= 6.5:
        label, color = "🔴 Élevé",  RED
    elif score >= 4.5:
        label, color = "🟠 Moyen",  YELLOW
    else:
        label, color = "🟡 Faible", YELLOW

    return score, label, color


# ─── Module IA — Live ─────────────────────────────────────────────────────────

def _s(team_stats: dict, key: str, default: str = "N/A") -> str:
    val = team_stats.get(key, default)
    return str(val) if val is not None else default


def build_live_prompt(
    fixture: dict,
    home_stats: dict,
    away_stats: dict,
    danger_score: float,
    xg_total: float | None,
) -> str:
    home    = fixture["teams"]["home"]["name"]
    away    = fixture["teams"]["away"]["name"]
    league  = fixture["league"]["name"]
    country = fixture["league"]["country"]
    minute  = fixture["fixture"]["status"]["elapsed"]
    gh      = fixture["goals"]["home"] or 0
    ga      = fixture["goals"]["away"] or 0

    xg_line = f"- xG total (si dispo) : {xg_total}" if xg_total is not None else ""

    return f"""Tu es un expert en paris sportifs en direct (live betting).

CONTEXTE DU MATCH :
- Compétition : {league} ({country})
- Match : {home} (dom.) vs {away} (ext.)
- Minute : {minute}'  |  Score : {gh} - {ga}
- Indice de dangerosité : {danger_score}/10
{xg_line}

STATISTIQUES EN DIRECT :
                          {home:<25} {away:<25}
Tirs cadrés :             {_s(home_stats, "Shots on Goal"):<25} {_s(away_stats, "Shots on Goal"):<25}
Tirs totaux :             {_s(home_stats, "Total Shots"):<25} {_s(away_stats, "Total Shots"):<25}
Possession (%) :          {_s(home_stats, "Ball Possession"):<25} {_s(away_stats, "Ball Possession"):<25}
Corners :                 {_s(home_stats, "Corner Kicks"):<25} {_s(away_stats, "Corner Kicks"):<25}
Arrêts gardien :          {_s(home_stats, "Goalkeeper Saves"):<25} {_s(away_stats, "Goalkeeper Saves"):<25}
Fautes :                  {_s(home_stats, "Fouls"):<25} {_s(away_stats, "Fouls"):<25}
Hors-jeux :               {_s(home_stats, "Offsides"):<25} {_s(away_stats, "Offsides"):<25}

MISSION :
Analyse et génère une recommandation de pari LIVE en français, format strict :

📌 PARI RECOMMANDÉ : [intitulé du pari]
📈 COTE CIBLE : [fourchette, ex. "1.40 – 1.70"]
💪 CONFIANCE : [Faible / Moyenne / Élevée]

🔍 ARGUMENTS POUR :
• [argument 1 basé sur les stats]
• [argument 2]
• [argument 3 si pertinent]

⚠️ RISQUES :
• [risque 1]
• [risque 2 si pertinent]

⏱️ TIMING : [conseil sur le moment idéal pour miser]
"""


def analyze_live_with_openai(
    fixture: dict,
    home_stats: dict,
    away_stats: dict,
    danger_score: float,
    xg_total: float | None,
) -> str:
    if not OPENAI_API_KEY:
        return ""
    try:
        from openai import OpenAI
    except ImportError:
        print(f"{YELLOW}[IA] Package openai non installé.{RESET}")
        return ""

    print(f"\n  {MAGENTA}{BOLD}⚙️  Analyse IA Live en cours...{RESET}")
    try:
        client = OpenAI(api_key=OPENAI_API_KEY)
        prompt = build_live_prompt(fixture, home_stats, away_stats, danger_score, xg_total)
        response = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Tu es un analyste de paris sportifs professionnel, "
                        "spécialisé dans le live betting football. "
                        "Tu analyses les statistiques en temps réel et fournis "
                        "des recommandations précises, prudentes et argumentées. "
                        "Tu réponds toujours en français."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.4,
            max_tokens=600,
        )
        rec = response.choices[0].message.content.strip()
        sep = "─" * 60
        print(f"\n{MAGENTA}{BOLD}{sep}")
        print(f"  🤖  ANALYSE IA LIVE — {fixture['teams']['home']['name']} vs {fixture['teams']['away']['name']}")
        print(f"{sep}{RESET}")
        print(f"{MAGENTA}{rec}{RESET}")
        print(f"{MAGENTA}{BOLD}{sep}{RESET}\n")
        return rec
    except Exception as e:
        print(f"{YELLOW}[IA] Erreur analyse live : {e}{RESET}")
        return ""


# ─── Module IA — Pré-match ────────────────────────────────────────────────────

def _extract_season_avg(team_stats: dict, key_path: list[str], default: str = "N/A") -> str:
    """Navigue dans le dict imbriqué de /teams/statistics."""
    node: dict | None = team_stats
    for k in key_path:
        if not isinstance(node, dict):
            return default
        node = node.get(k)
    if node is None:
        return default
    return str(node)


def build_prematch_prompt(
    fixture: dict,
    home_team_stats: dict,
    away_team_stats: dict,
    h2h: list[dict],
) -> str:
    home    = fixture["teams"]["home"]["name"]
    away    = fixture["teams"]["away"]["name"]
    league  = fixture["league"]["name"]
    country = fixture["league"]["country"]
    ko_time = fixture["fixture"].get("date", "")

    def avg(ts: dict, path: list[str]) -> str:
        return _extract_season_avg(ts, path)

    def h2h_summary(matches: list[dict]) -> str:
        lines: list[str] = []
        for m in matches[:5]:
            th = m["teams"]["home"]["name"]
            ta = m["teams"]["away"]["name"]
            gh = m["goals"]["home"]
            ga = m["goals"]["away"]
            date = m["fixture"]["date"][:10] if m["fixture"].get("date") else "?"
            lines.append(f"  {date}  {th} {gh}-{ga} {ta}")
        return "\n".join(lines) if lines else "  Aucun historique disponible"

    home_avg_scored   = avg(home_team_stats, ["goals", "for",     "average", "total"])
    home_avg_conceded = avg(home_team_stats, ["goals", "against", "average", "total"])
    home_avg_shots    = avg(home_team_stats, ["shots", "on",      "average", "total"])
    away_avg_scored   = avg(away_team_stats, ["goals", "for",     "average", "total"])
    away_avg_conceded = avg(away_team_stats, ["goals", "against", "average", "total"])
    away_avg_shots    = avg(away_team_stats, ["shots", "on",      "average", "total"])

    home_form = avg(home_team_stats, ["form"])
    away_form = avg(away_team_stats, ["form"])

    return f"""Tu es un expert en analyse pré-match pour paris sportifs.

MATCH À VENIR :
- Compétition : {league} ({country})
- {home} (dom.)  vs  {away} (ext.)
- Coup d'envoi : {ko_time}

STATISTIQUES DE SAISON (moyennes par match) :
                      {home:<28} {away:<28}
Buts marqués :        {home_avg_scored:<28} {away_avg_scored:<28}
Buts encaissés :      {home_avg_conceded:<28} {away_avg_conceded:<28}
Tirs cadrés moy. :    {home_avg_shots:<28} {away_avg_shots:<28}
Forme récente :       {home_form:<28} {away_form:<28}

HISTORIQUE CONFRONTATIONS DIRECTES (H2H) :
{h2h_summary(h2h)}

MISSION :
Analyse et génère un bulletin pré-match complet en français, format strict :

🏆 FAVORI : [équipe favorite et % de confiance estimé]
⚽ PRONO BUTS : [Over/Under 2.5 ou autre seuil pertinent + justification]
🎯 PRONO TIRS : [fourchette tirs attendus dom. / ext. sur la base de leurs moyennes]
📌 PARI RECOMMANDÉ : [intitulé du pari le plus solide]
📈 COTE CIBLE : [fourchette]
💪 CONFIANCE : [Faible / Moyenne / Élevée]

🔍 ARGUMENTS :
• [argument 1 basé sur les stats de saison]
• [argument 2 basé sur le H2H]
• [argument 3 si pertinent]

⚠️ RISQUES :
• [risque 1]
• [risque 2 si pertinent]
"""


def analyze_prematch_with_openai(fixture: dict, home_ts: dict, away_ts: dict, h2h: list[dict]) -> str:
    if not OPENAI_API_KEY:
        return ""
    try:
        from openai import OpenAI
    except ImportError:
        return ""

    home = fixture["teams"]["home"]["name"]
    away = fixture["teams"]["away"]["name"]
    print(f"\n  {BLUE}{BOLD}⚙️  Analyse IA pré-match : {home} vs {away}...{RESET}")
    try:
        client = OpenAI(api_key=OPENAI_API_KEY)
        prompt = build_prematch_prompt(fixture, home_ts, away_ts, h2h)
        response = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Tu es un analyste de paris sportifs professionnel. "
                        "Tu fais des analyses pré-match précises et argumentées, "
                        "basées sur les statistiques de saison et l'historique. "
                        "Tu réponds toujours en français."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.35,
            max_tokens=700,
        )
        rec = response.choices[0].message.content.strip()
        sep = "─" * 60
        print(f"\n{BLUE}{BOLD}{sep}")
        print(f"  📋  ANALYSE PRÉ-MATCH — {home} vs {away}")
        print(f"{sep}{RESET}")
        print(f"{BLUE}{rec}{RESET}")
        print(f"{BLUE}{BOLD}{sep}{RESET}\n")
        return rec
    except Exception as e:
        print(f"{YELLOW}[IA] Erreur analyse pré-match : {e}{RESET}")
        return ""


# ─── Historique CSV ───────────────────────────────────────────────────────────

def _extract_field(text: str, label: str) -> str:
    for line in text.splitlines():
        if label.lower() in line.lower():
            parts = line.split(":", 1)
            if len(parts) == 2:
                return parts[1].strip()
    return ""


def migrate_csv() -> None:
    """
    Met à jour l'en-tête CSV si des colonnes manquent (migration douce).
    Relit tout le fichier, ajoute les colonnes manquantes avec valeur vide,
    puis réécrit le fichier complet.
    """
    if not HISTORY_FILE.exists():
        return
    with open(HISTORY_FILE, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        existing_cols = reader.fieldnames or []
        rows = list(reader)

    new_cols = [c for c in CSV_COLUMNS if c not in existing_cols]
    if not new_cols:
        return

    print(f"  {CYAN}🔄 Migration CSV : ajout de {len(new_cols)} colonne(s) : {', '.join(new_cols)}{RESET}")
    for row in rows:
        for col in new_cols:
            row.setdefault(col, "")

    with open(HISTORY_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def ensure_csv_header() -> None:
    if not HISTORY_FILE.exists():
        with open(HISTORY_FILE, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
            writer.writeheader()
        print(f"  {GREEN}📁 Fichier historique créé : {HISTORY_FILE.name}{RESET}")


def save_to_history(
    type_alerte: str,
    fixture: dict,
    stats: dict,
    ai_text: str,
    danger_score: float = 0.0,
    xg_total: float | None = None,
) -> None:
    now        = datetime.now()
    home       = fixture["teams"]["home"]["name"]
    away       = fixture["teams"]["away"]["name"]
    league     = fixture["league"]["name"]
    country    = fixture["league"]["country"]
    minute     = fixture["fixture"]["status"].get("elapsed") or ""
    fixture_id = fixture["fixture"]["id"]
    gh         = fixture["goals"].get("home") or 0
    ga         = fixture["goals"].get("away") or 0
    score_str  = f"{gh}-{ga}" if type_alerte == "LIVE" else ""

    pari      = _extract_field(ai_text, "PARI RECOMMANDÉ")
    cote      = _extract_field(ai_text, "COTE CIBLE")
    confiance = _extract_field(ai_text, "CONFIANCE")

    row = {
        "type_alerte":         type_alerte,
        "date":                now.strftime("%Y-%m-%d"),
        "heure":               now.strftime("%H:%M"),
        "competition":         league,
        "pays":                country,
        "equipe_domicile":     home,
        "equipe_exterieur":    away,
        "minute":              minute,
        "score_match":         score_str,
        "tirs_cadres_total":   stats.get("Shots on Goal", ""),
        "tirs_totaux":         stats.get("Total Shots", ""),
        "corners":             stats.get("Corner Kicks", ""),
        "possession_domicile": stats.get("Ball Possession", ""),
        "score_danger":        danger_score,
        "xg_total":            xg_total if xg_total is not None else "",
        "pari_recommande":     pari,
        "cote_cible":          cote,
        "confiance":           confiance,
        "analyse_complete":    ai_text.replace("\n", " | "),
        "fixture_id":          fixture_id,
        "resultat":            "",
        "mise":                DEFAULT_MISE,
        "cote_utilisee":       "",
        "gain_net":            "",
    }

    ensure_csv_header()
    with open(HISTORY_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writerow(row)

    print(f"  {GREEN}💾 Enregistré dans {HISTORY_FILE.name} [{type_alerte}]{RESET}")


# ─── Statistiques de performance ─────────────────────────────────────────────

def print_performance_stats() -> None:
    if not HISTORY_FILE.exists():
        return
    with open(HISTORY_FILE, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return

    total      = len(rows)
    notes      = [r for r in rows if r.get("resultat", "").strip().upper() in ("GAGNE", "PERDU")]
    gagnes     = [r for r in notes if r.get("resultat", "").strip().upper() == "GAGNE"]
    perdus     = [r for r in notes if r.get("resultat", "").strip().upper() == "PERDU"]
    taux       = (len(gagnes) / len(notes) * 100) if notes else None

    total_mise = total_retour = 0.0
    for r in notes:
        try:
            mise = float(r.get("mise", "") or DEFAULT_MISE)
            cote = float(r.get("cote_utilisee", "") or 0)
        except ValueError:
            continue
        if cote <= 0:
            continue
        total_mise += mise
        if r["resultat"].strip().upper() == "GAGNE":
            total_retour += mise * cote

    roi = ((total_retour - total_mise) / total_mise * 100) if total_mise > 0 else None

    sep = "─" * 60
    print(f"\n{CYAN}{BOLD}{sep}")
    print(f"  📈  PERFORMANCES HISTORIQUES")
    print(f"{sep}{RESET}")
    print(f"  Alertes déclenchées  : {BOLD}{total}{RESET}")
    print(f"  Paris notés          : {len(notes)}  ({len(gagnes)} ✅ gagnés / {len(perdus)} ❌ perdus)")

    if taux is not None:
        c = GREEN if taux >= 55 else (YELLOW if taux >= 40 else RED)
        print(f"  Taux de réussite     : {c}{BOLD}{taux:.1f}%{RESET}")
    else:
        print(f"  Taux de réussite     : {DIM}— (aucun résultat saisi){RESET}")

    if roi is not None:
        c = GREEN if roi >= 0 else RED
        print(f"  ROI                  : {c}{BOLD}{roi:+.1f}%{RESET}  {DIM}(sur {total_mise:.0f} € misés){RESET}")
    else:
        print(f"  ROI                  : {DIM}— (renseignez cote_utilisee dans le CSV){RESET}")

    print(f"{CYAN}{BOLD}{sep}{RESET}")
    if not notes:
        print(f"  {DIM}→ Ouvrez historique.csv et remplissez 'resultat' (GAGNE ou PERDU).{RESET}")
    print()


# ─── Notifications Telegram ──────────────────────────────────────────────────

def _tg_send(message: str) -> bool:
    """Envoie un message Telegram. Retourne True si succès."""
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    try:
        url  = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        resp = requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "Markdown"},
            timeout=10,
        )
        resp.raise_for_status()
        return True
    except requests.exceptions.RequestException as e:
        print(f"  {YELLOW}[Telegram] Échec : {e}{RESET}")
        return False


def send_telegram_live_alert(
    fixture: dict,
    stats: dict,
    ai_text: str,
    danger_score: float,
    danger_label: str,
    xg_total: float | None,
    is_escalation: bool = False,
) -> None:
    home    = fixture["teams"]["home"]["name"]
    away    = fixture["teams"]["away"]["name"]
    league  = fixture["league"]["name"]
    country = fixture["league"]["country"]
    minute  = fixture["fixture"]["status"]["elapsed"]
    gh      = fixture["goals"]["home"] or 0
    ga      = fixture["goals"]["away"] or 0
    shots   = stats.get("Shots on Goal", 0)
    total   = stats.get("Total Shots", "?")
    corners = stats.get("Corner Kicks", "?")
    poss    = stats.get("Ball Possession", "?")

    pari      = _extract_field(ai_text, "PARI RECOMMANDÉ") or "—"
    cote      = _extract_field(ai_text, "COTE CIBLE")      or "—"
    confiance = _extract_field(ai_text, "CONFIANCE")       or "—"
    args_lines = [l.strip() for l in ai_text.splitlines() if l.strip().startswith("•")]
    args_block = "\n".join(args_lines[:3]) if args_lines else "—"

    header = "📈 *ESCALADE — DANGER MONTE* 🆙" if is_escalation else "🚨 *ALERTE PARIS LIVE* 🚨"
    xg_line = f"• xG total : *{xg_total}*\n" if xg_total is not None else ""

    message = (
        f"{header}\n"
        f"\n"
        f"⚽ *{home}* vs *{away}*\n"
        f"🏆 {league} ({country})\n"
        f"⏱️ Min *{minute}'*  |  Score : *{gh} – {ga}*\n"
        f"\n"
        f"🌡️ *Dangerosité : {danger_score}/10  {danger_label}*\n"
        f"{_danger_bar(danger_score)}\n"
        f"{xg_line}"
        f"\n"
        f"📊 *Stats en direct*\n"
        f"• Tirs cadrés : *{shots}*  |  Tirs totaux : {total}\n"
        f"• Corners : {corners}  |  Possession : {poss}\n"
        f"\n"
        f"🤖 *Analyse IA*\n"
        f"📌 {pari}\n"
        f"📈 Cote : {cote}  |  💪 Confiance : {confiance}\n"
        f"\n"
        f"🔍 {args_block}"
    )

    if _tg_send(message):
        print(f"  {GREEN}📱 Alerte LIVE Telegram envoyée{RESET}")


def send_telegram_prematch(fixture: dict, ai_text: str) -> None:
    home    = fixture["teams"]["home"]["name"]
    away    = fixture["teams"]["away"]["name"]
    league  = fixture["league"]["name"]
    country = fixture["league"]["country"]
    ko_raw  = fixture["fixture"].get("date", "")

    try:
        ko_dt   = datetime.fromisoformat(ko_raw.replace("Z", "+00:00"))
        ko_str  = ko_dt.strftime("%H:%M")
    except Exception:
        ko_str = ko_raw[:16] if ko_raw else "?"

    favori    = _extract_field(ai_text, "FAVORI")          or "—"
    prono_b   = _extract_field(ai_text, "PRONO BUTS")      or "—"
    prono_t   = _extract_field(ai_text, "PRONO TIRS")      or "—"
    pari      = _extract_field(ai_text, "PARI RECOMMANDÉ") or "—"
    cote      = _extract_field(ai_text, "COTE CIBLE")      or "—"
    confiance = _extract_field(ai_text, "CONFIANCE")       or "—"
    args_lines = [l.strip() for l in ai_text.splitlines() if l.strip().startswith("•")]
    args_block = "\n".join(args_lines[:3]) if args_lines else "—"

    message = (
        f"📋 *ANALYSE PRÉ-MATCH*\n"
        f"\n"
        f"⚽ *{home}* vs *{away}*\n"
        f"🏆 {league} ({country})\n"
        f"⏰ Coup d'envoi : *{ko_str}*\n"
        f"\n"
        f"🏆 Favori : {favori}\n"
        f"⚽ Buts : {prono_b}\n"
        f"🎯 Tirs : {prono_t}\n"
        f"\n"
        f"📌 *Pari : {pari}*\n"
        f"📈 Cote : {cote}  |  💪 Confiance : {confiance}\n"
        f"\n"
        f"🔍 Arguments :\n{args_block}"
    )

    if _tg_send(message):
        print(f"  {GREEN}📱 Bulletin pré-match Telegram envoyé : {home} vs {away}{RESET}")


def send_telegram_startup() -> None:
    leagues_txt = ", ".join(LEAGUES_FILTER) if LEAGUES_FILTER else "toutes les ligues"
    message = (
        f"✅ *Football Betting Scanner démarré*\n"
        f"\n"
        f"📋 *Mode Pré-match*\n"
        f"• Analyse IA {PREMATCH_LOOKAHEAD_H}h avant le coup d'envoi\n"
        f"• Vérification toutes les {PREMATCH_SCAN_INTERVAL // 60} min\n"
        f"\n"
        f"🚨 *Mode Live*\n"
        f"• Alerte si dangerosité ≥ {LIVE_DANGER_THRESHOLD}/10\n"
        f"• Dès la {LIVE_MIN_MINUTE}e minute, peu importe le score\n"
        f"• Scan toutes les {LIVE_SCAN_INTERVAL // 60} min\n"
        f"\n"
        f"🏆 Ligues : {leagues_txt}\n"
        f"\n"
        f"_Les alertes et bulletins arriveront ici automatiquement._"
    )
    if _tg_send(message):
        print(f"  {GREEN}📱 Message de démarrage Telegram envoyé{RESET}")


# ─── Logique d'alerte Live ────────────────────────────────────────────────────

def is_league_allowed(fixture: dict) -> bool:
    if not LEAGUES_FILTER:
        return True
    league_name = fixture["league"]["name"]
    return any(f.lower() in league_name.lower() for f in LEAGUES_FILTER)


def display_match_summary(fixture: dict) -> str:
    home = fixture["teams"]["home"]["name"]
    away = fixture["teams"]["away"]["name"]
    min_ = fixture["fixture"]["status"]["elapsed"]
    gh   = fixture["goals"]["home"]
    ga   = fixture["goals"]["away"]
    return f"{home} {gh}-{ga} {away} ({min_}')"


def run_live_scan(live_alerted: dict[int, float]) -> None:
    """
    Parcourt les matchs en direct.
    Déclenche une alerte si danger_score >= LIVE_DANGER_THRESHOLD,
    ou escalade si le score monte de LIVE_ESCALATION_DELTA depuis la dernière alerte.
    """
    now_str = datetime.now().strftime("%H:%M:%S")
    print(f"\n{CYAN}[{now_str}] 🔴 Scan LIVE...{RESET}")

    all_fixtures = get_live_fixtures()
    if not all_fixtures:
        print(f"{YELLOW}  Aucun match en direct.{RESET}")
        return

    fixtures = [fx for fx in all_fixtures if is_league_allowed(fx)]
    skipped  = len(all_fixtures) - len(fixtures)
    if LEAGUES_FILTER:
        print(f"  {len(all_fixtures)} match(s) total — "
              f"{BOLD}{len(fixtures)}{RESET} dans les ligues filtrées "
              f"{DIM}({skipped} ignorés){RESET}")
    else:
        print(f"  {len(fixtures)} match(s) en cours")

    if not fixtures:
        print(f"{YELLOW}  Aucun match dans les ligues filtrées.{RESET}")
        return

    alerts_fired = 0

    for fx in fixtures:
        summary    = display_match_summary(fx)
        minute     = fx["fixture"]["status"]["elapsed"] or 0
        fixture_id = fx["fixture"]["id"]

        if minute < LIVE_MIN_MINUTE:
            print(f"    {DIM}[début]  {summary}{RESET}")
            continue

        stats_raw    = get_fixture_statistics_raw(fixture_id)
        stats        = parse_statistics(stats_raw)
        home_s, away_s = get_team_statistics_split(stats_raw)
        xg_total     = extract_xg(stats_raw)

        danger_score, danger_label, danger_color = compute_danger_score(stats)
        last_alerted = live_alerted.get(fixture_id)

        should_alert = False
        is_escalation = False

        if last_alerted is None:
            # Première alerte si seuil atteint
            if danger_score >= LIVE_DANGER_THRESHOLD:
                should_alert = True
        else:
            # Escalade si score a significativement progressé
            if danger_score >= last_alerted + LIVE_ESCALATION_DELTA:
                should_alert   = True
                is_escalation  = True

        xg_str = f"  xG:{xg_total}" if xg_total else ""
        marker = (
            f"{RED}{BOLD}[ALERTE 🚨]{RESET}" if should_alert
            else f"{YELLOW}[suivi]{RESET}"   if danger_score >= LIVE_DANGER_THRESHOLD * 0.7
            else f"{GREEN}[ok]{RESET}"
        )
        print(f"    {marker}  {summary}  🌡️{danger_color}{BOLD}{danger_score}{RESET}{DIM}{xg_str}{RESET}")

        if should_alert:
            ai_text = analyze_live_with_openai(fx, home_s, away_s, danger_score, xg_total)
            save_to_history("LIVE", fx, stats, ai_text, danger_score, xg_total)
            send_telegram_live_alert(fx, stats, ai_text, danger_score, danger_label, xg_total, is_escalation)
            live_alerted[fixture_id] = danger_score
            alerts_fired += 1

    if alerts_fired == 0:
        print(f"  {GREEN}Aucune alerte live ce cycle.{RESET}")
    else:
        print(f"\n  {RED}{BOLD}{alerts_fired} alerte(s) live déclenchée(s) !{RESET}")


# ─── Logique Pré-match ────────────────────────────────────────────────────────

def run_prematch_check(prematch_analyzed: set[int]) -> None:
    """
    Vérifie les matchs dont le coup d'envoi est dans les prochaines PREMATCH_LOOKAHEAD_H heures.
    Pour chaque nouveau match non encore analysé : appelle l'IA et envoie un bulletin Telegram.
    """
    now_str = datetime.now().strftime("%H:%M:%S")
    print(f"\n{BLUE}[{now_str}] 📋 Vérification pré-match...{RESET}")

    all_today = get_todays_fixtures()
    if not all_today:
        print(f"  {DIM}Aucun match trouvé pour aujourd'hui.{RESET}")
        return

    now = datetime.now()
    window_end = now + timedelta(hours=PREMATCH_LOOKAHEAD_H)

    upcoming = []
    for fx in all_today:
        if not is_league_allowed(fx):
            continue
        status = fx["fixture"]["status"].get("short", "")
        if status not in ("NS", "TBD"):      # NS = Not Started
            continue
        ko_raw = fx["fixture"].get("date", "")
        if not ko_raw:
            continue
        try:
            ko_dt = datetime.fromisoformat(ko_raw.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            continue
        if now <= ko_dt <= window_end:
            upcoming.append((fx, ko_dt))

    if not upcoming:
        print(f"  {DIM}Aucun match dans les prochaines {PREMATCH_LOOKAHEAD_H}h.{RESET}")
        return

    print(f"  {BOLD}{len(upcoming)} match(s) à venir dans {PREMATCH_LOOKAHEAD_H}h :{RESET}")

    season = current_season()
    analyzed_count = 0

    for fx, ko_dt in upcoming:
        fixture_id = fx["fixture"]["id"]
        home       = fx["teams"]["home"]["name"]
        away       = fx["teams"]["away"]["name"]
        minutes_to_ko = int((ko_dt - now).total_seconds() / 60)

        if fixture_id in prematch_analyzed:
            print(f"    {DIM}[déjà analysé]  {home} vs {away} (dans {minutes_to_ko} min){RESET}")
            continue

        print(f"    {BLUE}[analyse]  {home} vs {away} (dans {minutes_to_ko} min){RESET}")

        league_id  = fx["league"]["id"]
        home_id    = fx["teams"]["home"]["id"]
        away_id    = fx["teams"]["away"]["id"]

        home_ts = get_team_season_stats(home_id, league_id, season)
        away_ts = get_team_season_stats(away_id, league_id, season)
        h2h     = get_head_to_head(home_id, away_id, last=5)

        ai_text = analyze_prematch_with_openai(fx, home_ts, away_ts, h2h)

        dummy_stats: dict = {}
        save_to_history("PREMATCH", fx, dummy_stats, ai_text, danger_score=0.0, xg_total=None)
        send_telegram_prematch(fx, ai_text)

        prematch_analyzed.add(fixture_id)
        analyzed_count += 1

    if analyzed_count == 0:
        print(f"  {GREEN}Pas de nouveau match à analyser.{RESET}")
    else:
        print(f"\n  {BLUE}{BOLD}{analyzed_count} bulletin(s) pré-match envoyé(s).{RESET}")


# ─── Mode Simulation ─────────────────────────────────────────────────────────

def run_simulation() -> None:
    """
    Teste le pipeline complet : pré-match fictif + alerte live fictive.
    Telegram, IA et CSV sont tous sollicités.
    """
    sep = "═" * 60
    print(f"\n{MAGENTA}{BOLD}{sep}")
    print(f"  🧪  MODE SIMULATION — TEST PIPELINE COMPLET")
    print(f"{sep}{RESET}")

    # ── Simulation Pré-match ──────────────────────────────────────────────────
    print(f"\n{BLUE}{BOLD}  ① SIMULATION PRÉ-MATCH{RESET}")
    ko_time = (datetime.now() + timedelta(hours=1, minutes=45)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    fake_prematch: dict = {
        "fixture": {"id": 999998, "date": ko_time, "status": {"short": "NS", "elapsed": None}},
        "league":  {"id": 61, "name": "Ligue 1", "country": "France"},
        "teams":   {
            "home": {"id": 85, "name": "Paris Saint Germain"},
            "away": {"id": 91, "name": "Olympique de Marseille"},
        },
        "goals": {"home": None, "away": None},
    }

    fake_home_ts = {
        "goals": {
            "for":     {"average": {"total": "2.1"}},
            "against": {"average": {"total": "0.8"}},
        },
        "shots": {"on": {"average": {"total": "6.2"}}},
        "form": "WWDWW",
    }
    fake_away_ts = {
        "goals": {
            "for":     {"average": {"total": "1.5"}},
            "against": {"average": {"total": "1.2"}},
        },
        "shots": {"on": {"average": {"total": "4.8"}}},
        "form": "WLDWL",
    }
    fake_h2h: list[dict] = [
        {"fixture": {"date": "2024-10-27"}, "teams": {"home": {"name": "PSG"}, "away": {"name": "OM"}}, "goals": {"home": 3, "away": 0}},
        {"fixture": {"date": "2024-04-21"}, "teams": {"home": {"name": "OM"}, "away": {"name": "PSG"}}, "goals": {"home": 0, "away": 2}},
    ]

    print(f"  Match : PSG vs OM  (KO dans ~1h45)\n")
    pm_ai = analyze_prematch_with_openai(fake_prematch, fake_home_ts, fake_away_ts, fake_h2h)
    save_to_history("PREMATCH", fake_prematch, {}, pm_ai, 0.0, None)
    send_telegram_prematch(fake_prematch, pm_ai)

    # ── Simulation Live ───────────────────────────────────────────────────────
    print(f"\n{RED}{BOLD}  ② SIMULATION ALERTE LIVE{RESET}")
    fake_live: dict = {
        "fixture": {"id": 999999, "status": {"elapsed": 76, "long": "Second Half"}},
        "league":  {"id": 61, "name": "Ligue 1", "country": "France"},
        "teams":   {
            "home": {"id": 85, "name": "Paris Saint Germain"},
            "away": {"id": 91, "name": "Olympique de Marseille"},
        },
        "goals": {"home": 0, "away": 0},
    }
    fake_stats: dict = {
        "Shots on Goal":      9,
        "Total Shots":       16,
        "Ball Possession":   "54%",
        "Corner Kicks":       7,
        "Fouls":             18,
        "Offsides":           3,
        "Shots insidebox":   11,
        "Goalkeeper Saves":   4,
        "Passes accurate":  312,
        "Yellow Cards":       2,
    }
    fake_home_s: dict = {k: fake_stats[k] // 2 for k in ["Shots on Goal", "Total Shots", "Corner Kicks", "Goalkeeper Saves"]}
    fake_away_s: dict = {k: fake_stats[k] // 2 for k in ["Shots on Goal", "Total Shots", "Corner Kicks", "Goalkeeper Saves"]}

    danger_score, danger_label, danger_color = compute_danger_score(fake_stats)
    fake_xg = 1.8

    line = "═" * 60
    print(f"\n{RED}{BOLD}{line}")
    print(f"  🚨  ALERTE PARIS LIVE  🚨")
    print(f"{line}{RESET}")
    print(f"  {BOLD}PSG  vs  Marseille{RESET}")
    print(f"  🏆  Ligue 1 (France)")
    print(f"  ⏱️   Minute          : {BOLD}76'{RESET}")
    print(f"  🎯  Score            : {BOLD}0 - 0{RESET}")
    print(f"  📊  Tirs cadrés      : {BOLD}{GREEN}9{RESET}")
    print(f"  📊  Tirs totaux      : 16")
    print(f"  ⚽  Possession        : 54%")
    print(f"  🔄  Corners           : 7")
    print(f"  📐  xG total          : {fake_xg}")
    print(f"  🌡️  Dangerosité       : {danger_color}{BOLD}{danger_score}/10  {danger_label}{RESET}")
    print(f"{RED}{BOLD}{line}{RESET}")

    live_ai = analyze_live_with_openai(fake_live, fake_home_s, fake_away_s, danger_score, fake_xg)
    save_to_history("LIVE", fake_live, fake_stats, live_ai, danger_score, fake_xg)
    send_telegram_live_alert(fake_live, fake_stats, live_ai, danger_score, danger_label, fake_xg, False)

    print(f"\n{MAGENTA}{BOLD}{sep}")
    print(f"  ✅  SIMULATION TERMINÉE")
    print(f"{sep}{RESET}")
    print(f"  Vérifiez :")
    print(f"  1. La console    → bulletins pré-match (bleu) + alerte live (rouge)")
    print(f"  2. Telegram      → 2 messages reçus (pré-match + live)")
    print(f"  3. historique.csv → 2 lignes ajoutées (fixture_id 999998 et 999999)\n")


# ─── Boucle principale ────────────────────────────────────────────────────────

def main() -> None:
    print(f"{BOLD}{CYAN}")
    print("╔══════════════════════════════════════════════════════╗")
    print("║   ⚽  FOOTBALL BETTING SCANNER — PRÉ-MATCH + LIVE   ║")
    print("║  Pré-match : analyse IA 2h avant le coup d'envoi    ║")
    print("║  Live : alerte dès que la dangerosité s'emballe     ║")
    print("╚══════════════════════════════════════════════════════╝")
    print(f"{RESET}")

    # Vérifications config
    if not API_KEY:
        print(f"{RED}[ERREUR] API_FOOTBALL_KEY manquant dans .env{RESET}")
        sys.exit(1)
    if OPENAI_API_KEY:
        print(f"  {GREEN}✓ OpenAI connecté — modèle : {OPENAI_MODEL}{RESET}")
    else:
        print(f"  {YELLOW}⚠️  OPENAI_API_KEY absent — analyses IA désactivées{RESET}")
    if TELEGRAM_TOKEN and TELEGRAM_CHAT_ID:
        print(f"  {GREEN}✓ Telegram connecté — notifications activées{RESET}")
    else:
        print(f"  {YELLOW}⚠️  Telegram non configuré — notifications désactivées{RESET}")

    leagues_txt = ", ".join(LEAGUES_FILTER) if LEAGUES_FILTER else "toutes les ligues"
    print(f"  {GREEN}✓ Ligues surveillées : {leagues_txt}{RESET}")
    print(f"  Live : seuil dangerosité ≥ {LIVE_DANGER_THRESHOLD}  |  min {LIVE_MIN_MINUTE}'  |  scan {LIVE_SCAN_INTERVAL//60} min")
    print(f"  Pré-match : analyse {PREMATCH_LOOKAHEAD_H}h avant KO  |  vérif. {PREMATCH_SCAN_INTERVAL//60} min")
    print(f"  Appuyez sur Ctrl+C pour arrêter.\n")

    migrate_csv()
    print_performance_stats()
    send_telegram_startup()

    prematch_analyzed: set[int]     = set()
    live_alerted:      dict[int, float] = {}

    last_live_scan     = 0.0
    last_prematch_scan = 0.0

    while True:
        now = time.time()

        if now - last_prematch_scan >= PREMATCH_SCAN_INTERVAL:
            run_prematch_check(prematch_analyzed)
            last_prematch_scan = time.time()

        if now - last_live_scan >= LIVE_SCAN_INTERVAL:
            run_live_scan(live_alerted)
            last_live_scan = time.time()

        # Intervalle le plus court entre les deux cycles
        next_live     = max(0, LIVE_SCAN_INTERVAL     - (time.time() - last_live_scan))
        next_prematch = max(0, PREMATCH_SCAN_INTERVAL - (time.time() - last_prematch_scan))
        sleep_for     = min(next_live, next_prematch)

        if sleep_for > 0:
            next_l = int(next_live     // 60)
            next_p = int(next_prematch // 60)
            print(f"  {DIM}Prochain scan live dans {next_l} min  |  pré-match dans {next_p} min{RESET}")
            time.sleep(sleep_for)


# ─── Point d'entrée ───────────────────────────────────────────────────────────

if __name__ == "__main__":
    if "--simulate" in sys.argv:
        run_simulation()
    else:
        try:
            main()
        except KeyboardInterrupt:
            print(f"\n{YELLOW}Scanner arrêté.{RESET}")
