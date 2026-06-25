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

API_KEY = os.getenv("API_FOOTBALL_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

API_BASE_URL = "https://v3.football.api-sports.io"
HEADERS = {"x-apisports-key": API_KEY}

# ── Live ──────────────────────────────────────────────────────────────────────
LIVE_DANGER_THRESHOLD = float(os.getenv("LIVE_DANGER_THRESHOLD", "6.5"))
LIVE_MIN_MINUTE = int(os.getenv("LIVE_MIN_MINUTE", "25"))
LIVE_ESCALATION_DELTA = float(os.getenv("LIVE_ESCALATION_DELTA", "1.5"))
LIVE_SCAN_INTERVAL = int(os.getenv("LIVE_SCAN_INTERVAL", "180"))  # secondes

# ── Pré-match ─────────────────────────────────────────────────────────────────
PREMATCH_LOOKAHEAD_H = int(os.getenv("PREMATCH_LOOKAHEAD_H", "2"))  # heures avant KO
PREMATCH_SCAN_INTERVAL = int(os.getenv("PREMATCH_SCAN_INTERVAL", "600"))  # secondes

# ── Divers ────────────────────────────────────────────────────────────────────
HISTORY_FILE = Path(__file__).parent / "historique.csv"
DEFAULT_MISE = float(os.getenv("DEFAULT_MISE", "10"))

_raw_filter = os.getenv("LEAGUES_FILTER", "")
LEAGUES_FILTER: list[str] = (
    [l.strip() for l in _raw_filter.split(",") if l.strip()]
    if _raw_filter.strip()
    else []
)

# ─── Colonnes CSV ─────────────────────────────────────────────────────────────

CSV_COLUMNS = [
    "type_alerte",  # LIVE / PREMATCH
    "date",
    "heure",
    "competition",
    "pays",
    "equipe_domicile",
    "equipe_exterieur",
    "minute",  # minute match pour LIVE, vide pour PREMATCH
    "score_match",  # ex. "0-0" pour LIVE, vide pour PREMATCH
    "tirs_cadres_total",
    "tirs_totaux",
    "corners",
    "possession_domicile",
    "score_danger",  # indice de dangerosité 0-10
    "xg_total",  # Expected Goals si dispo via API, sinon vide
    "pari_recommande",
    "cote_cible",
    "confiance",
    "analyse_complete",
    "fixture_id",
    # ↓ À remplir manuellement dans Excel / Google Sheets après le match
    "resultat",  # GAGNE / PERDU (laisser vide si non joué)
    "mise",  # montant misé en € (pré-rempli avec DEFAULT_MISE)
    "cote_utilisee",  # cote réellement prise chez le bookmaker
    "gain_net",  # calculé auto si cote_utilisee + résultat remplis
]

# ─── Couleurs console ─────────────────────────────────────────────────────────

RESET = "\033[0m"
RED = "\033[91m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
BLUE = "\033[94m"
MAGENTA = "\033[95m"
BOLD = "\033[1m"
DIM = "\033[2m"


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
            key = stat["type"]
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
            key = stat["type"]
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
    resp = _api_get(
        "/teams/statistics",
        {
            "team": team_id,
            "league": league_id,
            "season": season,
        },
    )
    if isinstance(resp, dict):
        return resp
    if isinstance(resp, list) and resp:
        return resp[0]
    return {}


def get_head_to_head(home_id: int, away_id: int, last: int = 10) -> list[dict]:
    """Retourne les N derniers H2H entre deux équipes."""
    resp = _api_get(
        "/fixtures/headtohead",
        {
            "h2h": f"{home_id}-{away_id}",
            "last": last,
        },
    )
    return resp if isinstance(resp, list) else []


def get_league_topscorers(league_id: int, season: int) -> list[dict]:
    """Retourne les top buteurs/passeurs de la ligue (1 seul appel API)."""
    resp = _api_get("/players/topscorers", {"league": league_id, "season": season})
    return resp if isinstance(resp, list) else []


def get_fixture_injuries(fixture_id: int) -> list[dict]:
    """Retourne les blessés et suspendus pour ce match (si disponibles)."""
    resp = _api_get("/injuries", {"fixture": fixture_id})
    return resp if isinstance(resp, list) else []


def get_fixture_lineups(fixture_id: int) -> list[dict]:
    """Retourne les compos (publiées ~1h avant le KO, vide avant)."""
    resp = _api_get("/fixtures/lineups", {"fixture": fixture_id})
    return resp if isinstance(resp, list) else []


def extract_season_metrics(ts: dict) -> dict:
    """
    Extrait les métriques clés depuis la réponse /teams/statistics.
    Retourne un dict plat utilisable dans le prompt IA.
    """

    def nav(*keys: str, default: str = "N/A") -> str:
        node: dict | None = ts
        for k in keys:
            if not isinstance(node, dict):
                return default
            node = node.get(k)  # type: ignore
        return str(node) if node is not None else default

    # Répartition temporelle des buts marqués (xG prédictif)
    timing_raw = ts.get("goals", {}).get("for", {}).get("minute", {})
    timing_lines: list[str] = []
    for period in ["0-15", "16-30", "31-45", "46-60", "61-75", "76-90", "91-105"]:
        pct = (
            timing_raw.get(period, {}).get("percentage")
            if timing_raw.get(period)
            else None
        )
        total = (
            timing_raw.get(period, {}).get("total", 0) if timing_raw.get(period) else 0
        )
        if pct and total:
            timing_lines.append(f"  {period}' : {total} buts ({pct})")

    return {
        "avg_goals_for": nav("goals", "for", "average", "total"),
        "avg_goals_against": nav("goals", "against", "average", "total"),
        "avg_goals_for_home": nav("goals", "for", "average", "home"),
        "avg_goals_for_away": nav("goals", "for", "average", "away"),
        "avg_shots_total": nav("shots", "total", "average", "total"),
        "avg_shots_on": nav("shots", "on", "average", "total"),
        "avg_corners": nav("cards", "yellow", "total"),  # approx
        "clean_sheet_total": nav("clean_sheet", "total"),
        "clean_sheet_pct": nav("clean_sheet", "total"),
        "failed_to_score": nav("failed_to_score", "total"),
        "form": nav("form"),
        "biggest_win_home": nav("biggest", "wins", "home"),
        "biggest_win_away": nav("biggest", "wins", "away"),
        "total_matches": nav("fixtures", "played", "total"),
        "wins_total": nav("fixtures", "wins", "total"),
        "draws_total": nav("fixtures", "draws", "total"),
        "loses_total": nav("fixtures", "loses", "total"),
        "btts_pct": nav("goals", "for", "total", "total"),  # will compute in prompt
        "goal_timing": "\n".join(timing_lines) if timing_lines else "  N/A",
    }


def analyze_h2h_patterns(matches: list[dict], home_id: int, away_id: int) -> dict:
    """
    Calcule les patterns statistiques sur les N derniers H2H.
    Retourne un dict avec les taux clés.
    """
    if not matches:
        return {}

    total = len(matches)
    home_wins = draws = away_wins = 0
    btts_count = over25_count = 0
    total_goals = 0
    first_half_goals = 0
    results_lines: list[str] = []

    for m in matches:
        gh = m["goals"].get("home") or 0
        ga = m["goals"].get("away") or 0
        th = m["teams"]["home"].get("id")
        ta = m["teams"]["away"].get("id")
        date = m["fixture"].get("date", "")[:10]
        th_name = m["teams"]["home"]["name"]
        ta_name = m["teams"]["away"]["name"]

        results_lines.append(f"  {date}  {th_name} {gh}-{ga} {ta_name}")

        total_goals += gh + ga
        if gh > 0 and ga > 0:
            btts_count += 1
        if gh + ga > 2:
            over25_count += 1

        # Score à la mi-temps (si dispo)
        ht_h = (m.get("score", {}).get("halftime", {}) or {}).get("home") or 0
        ht_a = (m.get("score", {}).get("halftime", {}) or {}).get("away") or 0
        first_half_goals += ht_h + ht_a

        # Résultat du point de vue du home_id actuel
        if th == home_id:
            if gh > ga:
                home_wins += 1
            elif gh == ga:
                draws += 1
            else:
                away_wins += 1
        elif ta == home_id:
            if ga > gh:
                home_wins += 1
            elif gh == ga:
                draws += 1
            else:
                away_wins += 1

    avg_goals = round(total_goals / total, 2)
    avg_fh = round(first_half_goals / total, 2)

    return {
        "total": total,
        "home_wins": home_wins,
        "draws": draws,
        "away_wins": away_wins,
        "btts_pct": round(btts_count / total * 100),
        "over25_pct": round(over25_count / total * 100),
        "avg_goals": avg_goals,
        "avg_fh_goals": avg_fh,
        "results_block": "\n".join(results_lines[:10]),
    }


def format_top_scorers(
    topscorers: list[dict], team_id: int, max_players: int = 4
) -> str:
    """Filtre les top scorers d'une équipe et les formate pour le prompt."""
    players: list[tuple[str, int, int]] = []
    for entry in topscorers:
        stats = entry.get("statistics", [{}])[0]
        if stats.get("team", {}).get("id") == team_id:
            name = entry.get("player", {}).get("name", "?")
            goals = stats.get("goals", {}).get("total") or 0
            assists = stats.get("goals", {}).get("assists") or 0
            players.append((name, goals, assists))
    players.sort(key=lambda x: x[1], reverse=True)
    if not players:
        return "  Aucun joueur trouvé dans le top scorers de la ligue."
    return "\n".join(
        f"  {n}: {g} buts, {a} passes déc." for n, g, a in players[:max_players]
    )


def format_injuries(injuries: list[dict], team_id: int) -> str:
    """Formate la liste des blessés/suspendus pour une équipe."""
    team_injuries = [i for i in injuries if i.get("team", {}).get("id") == team_id]
    if not team_injuries:
        return "  Aucun absent signalé."
    lines = []
    for i in team_injuries[:5]:
        name = i.get("player", {}).get("name", "?")
        reason = i.get("player", {}).get("reason", "?")
        lines.append(f"  ⛔ {name} ({reason})")
    return "\n".join(lines)


def format_lineups(lineups: list[dict], team_id: int) -> str:
    """Formate la compo probable si disponible."""
    for lineup in lineups:
        if lineup.get("team", {}).get("id") == team_id:
            formation = lineup.get("formation", "?")
            starters = lineup.get("startXI", [])
            names = [p.get("player", {}).get("name", "?") for p in starters]
            if names:
                return f"  Formation : {formation}\n  " + ", ".join(names)
    return "  Compo non encore publiée."


# ─── Score de dangerosité ─────────────────────────────────────────────────────


def _danger_bar(score: float) -> str:
    """Barre de progression visuelle pour Telegram (10 blocs)."""
    filled = min(round(score), 10)
    bar = "█" * filled + "░" * (10 - filled)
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
    shots_on = float(stats.get("Shots on Goal", 0) or 0)
    shots_total = float(stats.get("Total Shots", 0) or 0)
    corners = float(stats.get("Corner Kicks", 0) or 0)
    saves = float(stats.get("Goalkeeper Saves", 0) or 0)

    pts = (
        min(shots_on / 12, 1.0) * 5.0
        + min(shots_total / 20, 1.0) * 2.0
        + min(corners / 10, 1.0) * 2.0
        + min(saves / 6, 1.0) * 1.0
    )
    score = round(min(pts, 10.0), 1)

    if score >= 8.5:
        label, color = "🔥 EXTRÊME", RED
    elif score >= 6.5:
        label, color = "🔴 Élevé", RED
    elif score >= 4.5:
        label, color = "🟠 Moyen", YELLOW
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
    home = fixture["teams"]["home"]["name"]
    away = fixture["teams"]["away"]["name"]
    league = fixture["league"]["name"]
    country = fixture["league"]["country"]
    minute = fixture["fixture"]["status"]["elapsed"]
    gh = fixture["goals"]["home"] or 0
    ga = fixture["goals"]["away"] or 0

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
        prompt = build_live_prompt(
            fixture, home_stats, away_stats, danger_score, xg_total
        )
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
        print(
            f"  🤖  ANALYSE IA LIVE — {fixture['teams']['home']['name']} vs {fixture['teams']['away']['name']}"
        )
        print(f"{sep}{RESET}")
        print(f"{MAGENTA}{rec}{RESET}")
        print(f"{MAGENTA}{BOLD}{sep}{RESET}\n")
        return rec
    except Exception as e:
        print(f"{YELLOW}[IA] Erreur analyse live : {e}{RESET}")
        return ""


# ─── Module IA — Pré-match ────────────────────────────────────────────────────


def _extract_season_avg(
    team_stats: dict, key_path: list[str], default: str = "N/A"
) -> str:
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
    home_metrics: dict,
    away_metrics: dict,
    h2h_patterns: dict,
    scorers_home_txt: str,
    scorers_away_txt: str,
    injuries_home_txt: str,
    injuries_away_txt: str,
    lineup_home_txt: str,
    lineup_away_txt: str,
) -> str:
    home = fixture["teams"]["home"]["name"]
    away = fixture["teams"]["away"]["name"]
    league = fixture["league"]["name"]
    country = fixture["league"]["country"]
    ko_raw = fixture["fixture"].get("date", "")

    h = home_metrics
    a = away_metrics
    p = h2h_patterns

    h2h_block = p.get("results_block", "  Aucun historique disponible")
    h2h_stats = (
        (
            f"  {p.get('total', 0)} matchs analysés : "
            f"{p.get('home_wins', 0)}V {p.get('draws', 0)}N {p.get('away_wins', 0)}D (point de vue {home})\n"
            f"  BTTS : {p.get('btts_pct', 'N/A')}%  |  Over 2.5 : {p.get('over25_pct', 'N/A')}%\n"
            f"  Moy. buts/match : {p.get('avg_goals', 'N/A')}  |  Moy. buts 1ère MT : {p.get('avg_fh_goals', 'N/A')}"
        )
        if p
        else "  Aucune donnée H2H disponible."
    )

    return f"""Tu es un expert en analyse pré-match pour paris sportifs professionnels.
Toutes tes prédictions sont BASÉES SUR LES DONNÉES FOURNIES, pas sur des généralités.

═══════════════════════════════════════════════════════
MATCH : {home} (DOM.) vs {away} (EXT.)
COMPÉTITION : {league} ({country})  |  COUP D'ENVOI : {ko_raw}
═══════════════════════════════════════════════════════

── STATISTIQUES DE SAISON ──────────────────────────────
                          {home:<28} {away:<28}
Buts marqués (moy/match): {h.get("avg_goals_for", "N/A"):<28} {a.get("avg_goals_for", "N/A"):<28}
Buts encaissés (moy/mt) : {h.get("avg_goals_against", "N/A"):<28} {a.get("avg_goals_against", "N/A"):<28}
Buts à domicile (moy/mt): {h.get("avg_goals_for_home", "N/A"):<28} {a.get("avg_goals_for_away", "N/A"):<28}
Tirs totaux (moy/match)  : {h.get("avg_shots_total", "N/A"):<28} {a.get("avg_shots_total", "N/A"):<28}
Tirs cadrés (moy/match)  : {h.get("avg_shots_on", "N/A"):<28} {a.get("avg_shots_on", "N/A"):<28}
Clean sheets (total)     : {h.get("clean_sheet_total", "N/A"):<28} {a.get("clean_sheet_total", "N/A"):<28}
Matchs sans marquer      : {h.get("failed_to_score", "N/A"):<28} {a.get("failed_to_score", "N/A"):<28}
Forme (5 derniers)       : {h.get("form", "N/A")[-5:] if h.get("form", "N/A") != "N/A" else "N/A":<28} {a.get("form", "N/A")[-5:] if a.get("form", "N/A") != "N/A" else "N/A":<28}
Bilan saison (V/N/D)     : {h.get("wins_total", "?")}V/{h.get("draws_total", "?")}N/{h.get("loses_total", "?")}D{"":<15} {a.get("wins_total", "?")}V/{a.get("draws_total", "?")}N/{a.get("loses_total", "?")}D

── RÉPARTITION TEMPORELLE DES BUTS MARQUÉS ─────────────
{home} :
{h.get("goal_timing", "  N/A")}
{away} :
{a.get("goal_timing", "  N/A")}

── TOP BUTEURS & PASSEURS ──────────────────────────────
{home} :
{scorers_home_txt}
{away} :
{scorers_away_txt}

── ABSENCES (BLESSÉS / SUSPENDUS) ─────────────────────
{home} :
{injuries_home_txt}
{away} :
{injuries_away_txt}

── COMPOSITIONS PROBABLES ──────────────────────────────
{home} :
{lineup_home_txt}
{away} :
{lineup_away_txt}

── HISTORIQUE H2H (10 derniers matchs) ─────────────────
{h2h_block}
── PATTERNS H2H ────────────────────────────────────────
{h2h_stats}

═══════════════════════════════════════════════════════
MISSION : Génère une analyse pré-match COMPLÈTE et DÉTAILLÉE.
Utilise UNIQUEMENT les données ci-dessus. Réponds en français.
Respecte SCRUPULEUSEMENT ce format de sortie (une ligne par marché) :

## MARCHÉS RÉSULTATS
1N2 : [prédiction] | Cote : [fourchette] | ★★★★☆
Double Chance : [prédiction (1N, N2 ou 12)] | Cote : [fourchette] | ★★★★★
DNB : [équipe gagnante si pas de nul] | Cote : [fourchette] | ★★★★☆
Score Exact : [X-X le plus probable] | Cote : [fourchette] | ★★★☆☆
Score Multichance : [X-X / X-X / X-X] | Cote : [fourchette] | ★★★☆☆
Résultat+Buts : [ex. Dom. Gagne + Over 2.5] | Cote : [fourchette] | ★★★☆☆
Résultat+BTTS : [ex. Dom. Gagne + BTTS Oui] | Cote : [fourchette] | ★★★☆☆
DC+Buts : [ex. 1N + Over 2.5] | Cote : [fourchette] | ★★★☆☆
DC+BTTS : [ex. 1N + BTTS Oui] | Cote : [fourchette] | ★★★☆☆
Gagne sans concéder : [équipe] | Cote : [fourchette] | ★★★☆☆
Gagne 1ère MT : [équipe ou Nul] | Cote : [fourchette] | ★★★☆☆
Gagne 2 MT : [équipe] | Cote : [fourchette] | ★★☆☆☆

## MARCHÉS BUTEURS
Buteur Simple : [Nom Prénom (équipe)] | Cote : [fourchette] | ★★★★☆
1er Buteur : [Nom Prénom (équipe)] | Cote : [fourchette] | ★★★☆☆
Dernier Buteur : [Nom Prénom (équipe)] | Cote : [fourchette] | ★★☆☆☆
Joueur Décisif : [Nom Prénom — Buteur ou Passeur] | Cote : [fourchette] | ★★★★☆
DC Buteurs : [Joueur A ou Joueur B] | Cote : [fourchette] | ★★★★★
Buteur+Équipe Gagne : [Joueur + Équipe gagne] | Cote : [fourchette] | ★★★★☆
Type de But : [Tête / Penalty / Coup Franc / Hors surface — le plus probable] | Cote : [fourchette] | ★★★☆☆

## MARCHÉS TIRS
Tirs Totaux Match : [Over/Under X.5] | Cote : [fourchette] | ★★★★☆
Tirs Cadrés Match : [Over/Under X.5] | Cote : [fourchette] | ★★★★☆
Tirs Totaux Dom. : [Over/Under X.5] | Cote : [fourchette] | ★★★☆☆
Tirs Totaux Ext. : [Over/Under X.5] | Cote : [fourchette] | ★★★☆☆
Plus de Tirs Cadrés : [équipe dominante] | Cote : [fourchette] | ★★★★☆

## MARCHÉS MI-TEMPS
1ère MT Résultat : [1 / X / 2 ou DC] | Cote : [fourchette] | ★★★★☆
MT/Fin de Match : [ex. X/1 ou 1/1] | Cote : [fourchette] | ★★★☆☆
Score Exact 1ère MT : [X-X] | Cote : [fourchette] | ★★☆☆☆
Buts 1ère MT : [Over/Under X.5] | Cote : [fourchette] | ★★★☆☆
Plus de Buts : [1ère MT ou 2ème MT] | Cote : [fourchette] | ★★★★☆
CS 1ère MT Dom. : [Oui / Non] | Cote : [fourchette] | ★★★☆☆

## MARCHÉS TIMING
Équipe 1er But : [équipe la plus probable] | Cote : [fourchette] | ★★★★☆
Minute 1er But : [0-15 / 16-30 / 31-45 / 46-60 / 61-75 / 76-90] | Cote : [fourchette] | ★★★☆☆
Dernier But : [équipe ou période] | Cote : [fourchette] | ★★★☆☆

## TOP 3 PICKS
1. [Marché exact] — [Raison en 1 phrase basée sur les stats] | ★★★★★
2. [Marché exact] — [Raison en 1 phrase] | ★★★★☆
3. [Marché exact] — [Raison en 1 phrase] | ★★★★☆
═══════════════════════════════════════════════════════
"""


def analyze_prematch_with_openai(
    fixture: dict,
    home_ts: dict,
    away_ts: dict,
    h2h: list[dict],
    top_scorers: list[dict],
    injuries: list[dict],
    lineups: list[dict],
) -> str:
    if not OPENAI_API_KEY:
        return ""
    try:
        from openai import OpenAI
    except ImportError:
        return ""

    home = fixture["teams"]["home"]["name"]
    away = fixture["teams"]["away"]["name"]
    home_id = fixture["teams"]["home"]["id"]
    away_id = fixture["teams"]["away"]["id"]

    print(
        f"\n  {BLUE}{BOLD}⚙️  Analyse IA pré-match complète : {home} vs {away}...{RESET}"
    )

    home_metrics = extract_season_metrics(home_ts)
    away_metrics = extract_season_metrics(away_ts)
    h2h_patterns = analyze_h2h_patterns(h2h, home_id, away_id)

    scorers_home = format_top_scorers(top_scorers, home_id)
    scorers_away = format_top_scorers(top_scorers, away_id)
    injuries_home = format_injuries(injuries, home_id)
    injuries_away = format_injuries(injuries, away_id)
    lineup_home = format_lineups(lineups, home_id)
    lineup_away = format_lineups(lineups, away_id)

    try:
        client = OpenAI(api_key=OPENAI_API_KEY)
        prompt = build_prematch_prompt(
            fixture,
            home_metrics,
            away_metrics,
            h2h_patterns,
            scorers_home,
            scorers_away,
            injuries_home,
            injuries_away,
            lineup_home,
            lineup_away,
        )
        response = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Tu es un analyste de paris sportifs professionnel de haut niveau. "
                        "Tu fournis des analyses pré-match ultra-détaillées couvrant TOUS les marchés demandés. "
                        "Tu respectes STRICTEMENT le format de sortie (## sections + une ligne par marché). "
                        "Tu bases tes prédictions sur les statistiques fournies, pas sur des généralités. "
                        "Tu réponds toujours en français."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.3,
            max_tokens=2000,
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

    print(
        f"  {CYAN}🔄 Migration CSV : ajout de {len(new_cols)} colonne(s) : {', '.join(new_cols)}{RESET}"
    )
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
    now = datetime.now()
    home = fixture["teams"]["home"]["name"]
    away = fixture["teams"]["away"]["name"]
    league = fixture["league"]["name"]
    country = fixture["league"]["country"]
    minute = fixture["fixture"]["status"].get("elapsed") or ""
    fixture_id = fixture["fixture"]["id"]
    gh = fixture["goals"].get("home") or 0
    ga = fixture["goals"].get("away") or 0
    score_str = f"{gh}-{ga}" if type_alerte == "LIVE" else ""

    pari = _extract_field(ai_text, "PARI RECOMMANDÉ")
    cote = _extract_field(ai_text, "COTE CIBLE")
    confiance = _extract_field(ai_text, "CONFIANCE")

    row = {
        "type_alerte": type_alerte,
        "date": now.strftime("%Y-%m-%d"),
        "heure": now.strftime("%H:%M"),
        "competition": league,
        "pays": country,
        "equipe_domicile": home,
        "equipe_exterieur": away,
        "minute": minute,
        "score_match": score_str,
        "tirs_cadres_total": stats.get("Shots on Goal", ""),
        "tirs_totaux": stats.get("Total Shots", ""),
        "corners": stats.get("Corner Kicks", ""),
        "possession_domicile": stats.get("Ball Possession", ""),
        "score_danger": danger_score,
        "xg_total": xg_total if xg_total is not None else "",
        "pari_recommande": pari,
        "cote_cible": cote,
        "confiance": confiance,
        "analyse_complete": ai_text.replace("\n", " | "),
        "fixture_id": fixture_id,
        "resultat": "",
        "mise": DEFAULT_MISE,
        "cote_utilisee": "",
        "gain_net": "",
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

    total = len(rows)
    notes = [
        r for r in rows if r.get("resultat", "").strip().upper() in ("GAGNE", "PERDU")
    ]
    gagnes = [r for r in notes if r.get("resultat", "").strip().upper() == "GAGNE"]
    perdus = [r for r in notes if r.get("resultat", "").strip().upper() == "PERDU"]
    taux = (len(gagnes) / len(notes) * 100) if notes else None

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
    print(
        f"  Paris notés          : {len(notes)}  ({len(gagnes)} ✅ gagnés / {len(perdus)} ❌ perdus)"
    )

    if taux is not None:
        c = GREEN if taux >= 55 else (YELLOW if taux >= 40 else RED)
        print(f"  Taux de réussite     : {c}{BOLD}{taux:.1f}%{RESET}")
    else:
        print(f"  Taux de réussite     : {DIM}— (aucun résultat saisi){RESET}")

    if roi is not None:
        c = GREEN if roi >= 0 else RED
        print(
            f"  ROI                  : {c}{BOLD}{roi:+.1f}%{RESET}  {DIM}(sur {total_mise:.0f} € misés){RESET}"
        )
    else:
        print(
            f"  ROI                  : {DIM}— (renseignez cote_utilisee dans le CSV){RESET}"
        )

    print(f"{CYAN}{BOLD}{sep}{RESET}")
    if not notes:
        print(
            f"  {DIM}→ Ouvrez historique.csv et remplissez 'resultat' (GAGNE ou PERDU).{RESET}"
        )
    print()


# ─── Notifications Telegram ──────────────────────────────────────────────────


def _tg_send(message: str) -> bool:
    """Envoie un message Telegram. Retourne True si succès."""
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        resp = requests.post(
            url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": message,
                "parse_mode": "Markdown",
            },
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
    home = fixture["teams"]["home"]["name"]
    away = fixture["teams"]["away"]["name"]
    league = fixture["league"]["name"]
    country = fixture["league"]["country"]
    minute = fixture["fixture"]["status"]["elapsed"]
    gh = fixture["goals"]["home"] or 0
    ga = fixture["goals"]["away"] or 0
    shots = stats.get("Shots on Goal", 0)
    total = stats.get("Total Shots", "?")
    corners = stats.get("Corner Kicks", "?")
    poss = stats.get("Ball Possession", "?")

    pari = _extract_field(ai_text, "PARI RECOMMANDÉ") or "—"
    cote = _extract_field(ai_text, "COTE CIBLE") or "—"
    confiance = _extract_field(ai_text, "CONFIANCE") or "—"
    args_lines = [l.strip() for l in ai_text.splitlines() if l.strip().startswith("•")]
    args_block = "\n".join(args_lines[:3]) if args_lines else "—"

    header = (
        "📈 *ESCALADE — DANGER MONTE* 🆙"
        if is_escalation
        else "🚨 *ALERTE PARIS LIVE* 🚨"
    )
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


def _extract_section(text: str, section: str) -> str:
    """
    Extrait le contenu entre ## section et le prochain ## ou fin de texte.
    Retourne les lignes de marchés (sans l'en-tête ## lui-même).
    """
    lines = text.splitlines()
    in_block = False
    result: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## ") and section.upper() in stripped.upper():
            in_block = True
            continue
        if in_block:
            if stripped.startswith("## "):
                break
            if stripped:
                result.append(stripped)
    return "\n".join(result)


def _extract_top3(text: str) -> str:
    """Extrait le bloc TOP 3 PICKS."""
    return _extract_section(text, "TOP 3")


def send_telegram_prematch(fixture: dict, ai_text: str) -> None:
    """
    Envoie 2 messages Telegram structurés pour l'analyse pré-match.
    Message 1 : Marchés Résultats + Buteurs
    Message 2 : Marchés Tirs + Mi-temps + Timing + Top 3 Picks
    """
    home = fixture["teams"]["home"]["name"]
    away = fixture["teams"]["away"]["name"]
    league = fixture["league"]["name"]
    country = fixture["league"]["country"]
    ko_raw = fixture["fixture"].get("date", "")

    try:
        ko_dt = datetime.fromisoformat(ko_raw.replace("Z", "+00:00"))
        ko_str = ko_dt.strftime("%H:%M")
    except Exception:
        ko_str = ko_raw[11:16] if len(ko_raw) >= 16 else "?"

    header = (
        f"📋 *ANALYSE PRÉ-MATCH*\n"
        f"⚽ *{home}* vs *{away}*\n"
        f"🏆 {league} ({country})  |  ⏰ *{ko_str}*\n"
        f"{'─' * 32}\n"
    )

    # ── Message 1 : Résultats + Buteurs ──────────────────────────────────────
    resultats = _extract_section(ai_text, "RÉSULTATS") or "_Données insuffisantes_"
    buteurs = _extract_section(ai_text, "BUTEURS") or "_Données insuffisantes_"

    msg1 = (
        f"{header}"
        f"\n🏆 *MARCHÉS RÉSULTATS*\n"
        f"{resultats}\n"
        f"\n⚽ *MARCHÉS BUTEURS*\n"
        f"{buteurs}"
    )

    # ── Message 2 : Tirs + Mi-temps + Timing + Top picks ─────────────────────
    tirs = _extract_section(ai_text, "TIRS") or "_Données insuffisantes_"
    mitemps = _extract_section(ai_text, "MI-TEMPS") or "_Données insuffisantes_"
    timing = _extract_section(ai_text, "TIMING") or "_Données insuffisantes_"
    top3 = _extract_top3(ai_text) or "_Voir détails ci-dessus_"

    msg2 = (
        f"{header}"
        f"\n🎯 *MARCHÉS TIRS*\n"
        f"{tirs}\n"
        f"\n🕐 *MARCHÉS MI-TEMPS*\n"
        f"{mitemps}\n"
        f"\n⏱️ *MARCHÉS TIMING*\n"
        f"{timing}\n"
        f"\n{'─' * 32}\n"
        f"🏆 *TOP 3 PICKS DU MATCH*\n"
        f"{top3}"
    )

    sent = 0
    if _tg_send(msg1):
        sent += 1
    time.sleep(0.5)  # évite le rate-limit Telegram
    if _tg_send(msg2):
        sent += 1

    if sent > 0:
        print(
            f"  {GREEN}📱 Bulletin pré-match Telegram ({sent}/2 msgs) : {home} vs {away}{RESET}"
        )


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
    gh = fixture["goals"]["home"]
    ga = fixture["goals"]["away"]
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
    skipped = len(all_fixtures) - len(fixtures)
    if LEAGUES_FILTER:
        print(
            f"  {len(all_fixtures)} match(s) total — "
            f"{BOLD}{len(fixtures)}{RESET} dans les ligues filtrées "
            f"{DIM}({skipped} ignorés){RESET}"
        )
    else:
        print(f"  {len(fixtures)} match(s) en cours")

    if not fixtures:
        print(f"{YELLOW}  Aucun match dans les ligues filtrées.{RESET}")
        return

    alerts_fired = 0

    for fx in fixtures:
        summary = display_match_summary(fx)
        minute = fx["fixture"]["status"]["elapsed"] or 0
        fixture_id = fx["fixture"]["id"]

        if minute < LIVE_MIN_MINUTE:
            print(f"    {DIM}[début]  {summary}{RESET}")
            continue

        stats_raw = get_fixture_statistics_raw(fixture_id)
        stats = parse_statistics(stats_raw)
        home_s, away_s = get_team_statistics_split(stats_raw)
        xg_total = extract_xg(stats_raw)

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
                should_alert = True
                is_escalation = True

        xg_str = f"  xG:{xg_total}" if xg_total else ""
        marker = (
            f"{RED}{BOLD}[ALERTE 🚨]{RESET}"
            if should_alert
            else f"{YELLOW}[suivi]{RESET}"
            if danger_score >= LIVE_DANGER_THRESHOLD * 0.7
            else f"{GREEN}[ok]{RESET}"
        )
        print(
            f"    {marker}  {summary}  🌡️{danger_color}{BOLD}{danger_score}{RESET}{DIM}{xg_str}{RESET}"
        )

        if should_alert:
            ai_text = analyze_live_with_openai(
                fx, home_s, away_s, danger_score, xg_total
            )
            save_to_history("LIVE", fx, stats, ai_text, danger_score, xg_total)
            send_telegram_live_alert(
                fx, stats, ai_text, danger_score, danger_label, xg_total, is_escalation
            )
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
        if status not in ("NS", "TBD"):  # NS = Not Started
            continue
        ko_raw = fx["fixture"].get("date", "")
        if not ko_raw:
            continue
        try:
            ko_dt = datetime.fromisoformat(ko_raw.replace("Z", "+00:00")).replace(
                tzinfo=None
            )
        except ValueError:
            continue
        if now <= ko_dt <= window_end:
            upcoming.append((fx, ko_dt))

    if not upcoming:
        print(f"  {DIM}Aucun match dans les prochaines {PREMATCH_LOOKAHEAD_H}h.{RESET}")
        return

    print(
        f"  {BOLD}{len(upcoming)} match(s) à venir dans {PREMATCH_LOOKAHEAD_H}h :{RESET}"
    )

    season = current_season()
    analyzed_count = 0

    # Top scorers ligue : 1 seul appel pour tous les matchs de la fenêtre
    league_topscorers_cache: dict[int, list[dict]] = {}

    for fx, ko_dt in upcoming:
        fixture_id = fx["fixture"]["id"]
        home = fx["teams"]["home"]["name"]
        away = fx["teams"]["away"]["name"]
        minutes_to_ko = int((ko_dt - now).total_seconds() / 60)

        if fixture_id in prematch_analyzed:
            print(
                f"    {DIM}[déjà analysé]  {home} vs {away} (dans {minutes_to_ko} min){RESET}"
            )
            continue

        print(
            f"    {BLUE}[analyse]  {home} vs {away} (dans {minutes_to_ko} min){RESET}"
        )

        league_id = fx["league"]["id"]
        home_id = fx["teams"]["home"]["id"]
        away_id = fx["teams"]["away"]["id"]

        home_ts = get_team_season_stats(home_id, league_id, season)
        away_ts = get_team_season_stats(away_id, league_id, season)
        h2h = get_head_to_head(home_id, away_id, last=10)
        injuries = get_fixture_injuries(fixture_id)
        lineups = get_fixture_lineups(fixture_id)

        # Cache top scorers par ligue (1 appel maxi par ligue)
        if league_id not in league_topscorers_cache:
            league_topscorers_cache[league_id] = get_league_topscorers(
                league_id, season
            )
        top_scorers = league_topscorers_cache[league_id]

        ai_text = analyze_prematch_with_openai(
            fx, home_ts, away_ts, h2h, top_scorers, injuries, lineups
        )

        save_to_history("PREMATCH", fx, {}, ai_text, danger_score=0.0, xg_total=None)
        send_telegram_prematch(fx, ai_text)

        prematch_analyzed.add(fixture_id)
        analyzed_count += 1

    if analyzed_count == 0:
        print(f"  {GREEN}Pas de nouveau match à analyser.{RESET}")
    else:
        print(
            f"\n  {BLUE}{BOLD}{analyzed_count} bulletin(s) pré-match envoyé(s).{RESET}"
        )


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
    ko_time = (datetime.now() + timedelta(hours=1, minutes=45)).strftime(
        "%Y-%m-%dT%H:%M:%S+00:00"
    )
    fake_prematch: dict = {
        "fixture": {
            "id": 999998,
            "date": ko_time,
            "status": {"short": "NS", "elapsed": None},
        },
        "league": {"id": 61, "name": "Ligue 1", "country": "France"},
        "teams": {
            "home": {"id": 85, "name": "Paris Saint Germain"},
            "away": {"id": 91, "name": "Olympique de Marseille"},
        },
        "goals": {"home": None, "away": None},
    }

    fake_home_ts = {
        "goals": {
            "for": {"average": {"total": "2.1"}},
            "against": {"average": {"total": "0.8"}},
        },
        "shots": {"on": {"average": {"total": "6.2"}}},
        "form": "WWDWW",
    }
    fake_away_ts = {
        "goals": {
            "for": {"average": {"total": "1.5"}},
            "against": {"average": {"total": "1.2"}},
        },
        "shots": {"on": {"average": {"total": "4.8"}}},
        "form": "WLDWL",
    }
    fake_h2h: list[dict] = [
        {
            "fixture": {"date": "2024-10-27"},
            "teams": {"home": {"name": "PSG"}, "away": {"name": "OM"}},
            "goals": {"home": 3, "away": 0},
        },
        {
            "fixture": {"date": "2024-04-21"},
            "teams": {"home": {"name": "OM"}, "away": {"name": "PSG"}},
            "goals": {"home": 0, "away": 2},
        },
    ]

    fake_top_scorers: list[dict] = [
        {
            "player": {"name": "Kylian Mbappé"},
            "statistics": [{"team": {"id": 85}, "goals": {"total": 22, "assists": 8}}],
        },
        {
            "player": {"name": "Bradley Barcola"},
            "statistics": [{"team": {"id": 85}, "goals": {"total": 9, "assists": 5}}],
        },
        {
            "player": {"name": "Vitinha"},
            "statistics": [{"team": {"id": 85}, "goals": {"total": 5, "assists": 7}}],
        },
        {
            "player": {"name": "Pierre-Emerick Aubameyang"},
            "statistics": [{"team": {"id": 91}, "goals": {"total": 13, "assists": 4}}],
        },
        {
            "player": {"name": "Ismaïla Sarr"},
            "statistics": [{"team": {"id": 91}, "goals": {"total": 7, "assists": 3}}],
        },
        {
            "player": {"name": "Amine Harit"},
            "statistics": [{"team": {"id": 91}, "goals": {"total": 4, "assists": 6}}],
        },
    ]
    fake_injuries: list[dict] = [
        {
            "team": {"id": 85},
            "player": {"name": "Lucas Hernandez", "reason": "Blessure genou"},
        },
        {
            "team": {"id": 91},
            "player": {"name": "Leonardo Balerdi", "reason": "Suspension"},
        },
    ]

    print(f"  Match : PSG vs OM  (KO dans ~1h45)\n")
    pm_ai = analyze_prematch_with_openai(
        fake_prematch,
        fake_home_ts,
        fake_away_ts,
        fake_h2h,
        fake_top_scorers,
        fake_injuries,
        [],
    )
    save_to_history("PREMATCH", fake_prematch, {}, pm_ai, 0.0, None)
    send_telegram_prematch(fake_prematch, pm_ai)

    # ── Simulation Live ───────────────────────────────────────────────────────
    print(f"\n{RED}{BOLD}  ② SIMULATION ALERTE LIVE{RESET}")
    fake_live: dict = {
        "fixture": {"id": 999999, "status": {"elapsed": 76, "long": "Second Half"}},
        "league": {"id": 61, "name": "Ligue 1", "country": "France"},
        "teams": {
            "home": {"id": 85, "name": "Paris Saint Germain"},
            "away": {"id": 91, "name": "Olympique de Marseille"},
        },
        "goals": {"home": 0, "away": 0},
    }
    fake_stats: dict = {
        "Shots on Goal": 9,
        "Total Shots": 16,
        "Ball Possession": "54%",
        "Corner Kicks": 7,
        "Fouls": 18,
        "Offsides": 3,
        "Shots insidebox": 11,
        "Goalkeeper Saves": 4,
        "Passes accurate": 312,
        "Yellow Cards": 2,
    }
    fake_home_s: dict = {
        k: fake_stats[k] // 2
        for k in ["Shots on Goal", "Total Shots", "Corner Kicks", "Goalkeeper Saves"]
    }
    fake_away_s: dict = {
        k: fake_stats[k] // 2
        for k in ["Shots on Goal", "Total Shots", "Corner Kicks", "Goalkeeper Saves"]
    }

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
    print(
        f"  🌡️  Dangerosité       : {danger_color}{BOLD}{danger_score}/10  {danger_label}{RESET}"
    )
    print(f"{RED}{BOLD}{line}{RESET}")

    live_ai = analyze_live_with_openai(
        fake_live, fake_home_s, fake_away_s, danger_score, fake_xg
    )
    save_to_history("LIVE", fake_live, fake_stats, live_ai, danger_score, fake_xg)
    send_telegram_live_alert(
        fake_live, fake_stats, live_ai, danger_score, danger_label, fake_xg, False
    )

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
    print(
        f"  Live : seuil dangerosité ≥ {LIVE_DANGER_THRESHOLD}  |  min {LIVE_MIN_MINUTE}'  |  scan {LIVE_SCAN_INTERVAL // 60} min"
    )
    print(
        f"  Pré-match : analyse {PREMATCH_LOOKAHEAD_H}h avant KO  |  vérif. {PREMATCH_SCAN_INTERVAL // 60} min"
    )
    print(f"  Appuyez sur Ctrl+C pour arrêter.\n")

    migrate_csv()
    print_performance_stats()
    send_telegram_startup()

    prematch_analyzed: set[int] = set()
    live_alerted: dict[int, float] = {}

    last_live_scan = 0.0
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
        next_live = max(0, LIVE_SCAN_INTERVAL - (time.time() - last_live_scan))
        next_prematch = max(
            0, PREMATCH_SCAN_INTERVAL - (time.time() - last_prematch_scan)
        )
        sleep_for = min(next_live, next_prematch)

        if sleep_for > 0:
            next_l = int(next_live // 60)
            next_p = int(next_prematch // 60)
            print(
                f"  {DIM}Prochain scan live dans {next_l} min  |  pré-match dans {next_p} min{RESET}"
            )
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
