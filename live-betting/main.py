#!/usr/bin/env python3
"""
Live Betting Scanner - Football
Détecte les matchs 0-0 après la 70e minute avec 7+ tirs cadrés.
Génère une recommandation de pari IA via OpenAI lors de chaque alerte.
"""

import csv
import os
import sys
import time
import requests
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

# ─── Configuration ────────────────────────────────────────────────────────────

API_KEY        = os.getenv("API_FOOTBALL_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL   = os.getenv("OPENAI_MODEL", "gpt-4o-mini")  # modèle économique par défaut

TELEGRAM_TOKEN   = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

API_BASE_URL = "https://v3.football.api-sports.io"
HEADERS = {"x-apisports-key": API_KEY}

MIN_MINUTE          = 70
MIN_SHOTS_ON_TARGET = 7
SCAN_INTERVAL       = 180  # secondes (3 min — quota gratuit 100 req/jour)

HISTORY_FILE = Path(__file__).parent / "historique.csv"
DEFAULT_MISE = float(os.getenv("DEFAULT_MISE", "10"))  # mise par défaut en euros

# Filtre ligues : liste séparée par virgules, vide = toutes les ligues
# Ex: LEAGUES_FILTER=Premier League,Ligue 1,LaLiga,Bundesliga,Serie A
_raw_filter = os.getenv("LEAGUES_FILTER", "")
LEAGUES_FILTER: list[str] = (
    [l.strip() for l in _raw_filter.split(",") if l.strip()]
    if _raw_filter.strip() else []
)

CSV_COLUMNS = [
    "date", "heure", "competition", "pays",
    "equipe_domicile", "equipe_exterieur",
    "minute", "tirs_cadres_total", "tirs_totaux",
    "corners", "possession_domicile",
    "pari_recommande", "cote_cible", "confiance",
    "analyse_complete", "fixture_id",
    # ↓ À remplir manuellement dans Excel / Google Sheets après le match
    "resultat",       # GAGNE  /  PERDU  (laisser vide si non joué)
    "score_danger",   # score de dangerosité 1-10 calculé automatiquement
    "mise",           # montant misé en € (pré-rempli avec DEFAULT_MISE)
    "cote_utilisee",  # cote réellement prise chez le bookmaker
    "gain_net",       # calculé auto si cote_utilisee et résultat sont remplis
]

# ─── Couleurs console ─────────────────────────────────────────────────────────

RESET  = "\033[0m"
RED    = "\033[91m"
GREEN  = "\033[92m"
YELLOW = "\033[93m"
CYAN   = "\033[96m"
MAGENTA= "\033[95m"
BOLD   = "\033[1m"
DIM    = "\033[2m"


# ─── Fonctions API-Football ───────────────────────────────────────────────────

def get_live_fixtures() -> list[dict]:
    """Récupère tous les matchs en cours."""
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures",
            headers=HEADERS,
            params={"live": "all"},
            timeout=10,
        )
        r.raise_for_status()
        return r.json().get("response", [])
    except requests.exceptions.RequestException as e:
        print(f"{RED}[ERREUR] Impossible de récupérer les matchs : {e}{RESET}")
        return []


def get_fixture_statistics(fixture_id: int) -> dict:
    """Récupère les statistiques détaillées d'un match."""
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures/statistics",
            headers=HEADERS,
            params={"fixture": fixture_id},
            timeout=10,
        )
        r.raise_for_status()
        return parse_statistics(r.json().get("response", []))
    except requests.exceptions.RequestException as e:
        print(f"{YELLOW}[ATTENTION] Stats indisponibles pour le match {fixture_id} : {e}{RESET}")
        return {}


def parse_statistics(stats_response: list) -> dict:
    """Agrège les statistiques des deux équipes en un seul dictionnaire."""
    aggregated: dict[str, int] = {}
    for team_stats in stats_response:
        for stat in team_stats.get("statistics", []):
            key   = stat["type"]
            value = stat["value"]
            if isinstance(value, (int, float)):
                aggregated[key] = aggregated.get(key, 0) + int(value)
    return aggregated


def get_team_statistics(stats_response: list) -> tuple[dict, dict]:
    """Retourne les statistiques séparées (équipe domicile, équipe extérieure)."""
    teams = []
    for team_stats in stats_response:
        team_data: dict = {}
        for stat in team_stats.get("statistics", []):
            key   = stat["type"]
            value = stat["value"]
            if isinstance(value, (int, float)):
                team_data[key] = int(value)
            elif isinstance(value, str):
                team_data[key] = value
        teams.append(team_data)
    if len(teams) >= 2:
        return teams[0], teams[1]
    return {}, {}


def get_fixture_stats_split(fixture_id: int) -> tuple[dict, dict]:
    """Récupère les stats séparées par équipe (pour le prompt IA)."""
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures/statistics",
            headers=HEADERS,
            params={"fixture": fixture_id},
            timeout=10,
        )
        r.raise_for_status()
        return get_team_statistics(r.json().get("response", []))
    except requests.exceptions.RequestException:
        return {}, {}


# ─── Module IA — Analyse OpenAI ───────────────────────────────────────────────

def build_ai_prompt(fixture: dict, home_stats: dict, away_stats: dict) -> str:
    """Construit le prompt envoyé à GPT pour analyse de pari."""
    home    = fixture["teams"]["home"]["name"]
    away    = fixture["teams"]["away"]["name"]
    league  = fixture["league"]["name"]
    country = fixture["league"]["country"]
    minute  = fixture["fixture"]["status"]["elapsed"]

    def s(team_stats: dict, key: str, default: str = "N/A") -> str:
        val = team_stats.get(key, default)
        return str(val) if val is not None else default

    prompt = f"""Tu es un expert en analyse de paris sportifs en direct (live betting).

CONTEXTE DU MATCH :
- Compétition : {league} ({country})
- Match : {home} (domicile) vs {away} (extérieur)
- Minute : {minute}'
- Score actuel : 0 - 0

STATISTIQUES DU MATCH :
                          {home:<25} {away:<25}
Tirs cadrés :             {s(home_stats, "Shots on Goal"):<25} {s(away_stats, "Shots on Goal"):<25}
Tirs totaux :             {s(home_stats, "Total Shots"):<25} {s(away_stats, "Total Shots"):<25}
Possession (%) :          {s(home_stats, "Ball Possession"):<25} {s(away_stats, "Ball Possession"):<25}
Corners :                 {s(home_stats, "Corner Kicks"):<25} {s(away_stats, "Corner Kicks"):<25}
Fautes :                  {s(home_stats, "Fouls"):<25} {s(away_stats, "Fouls"):<25}
Hors-jeux :               {s(home_stats, "Offsides"):<25} {s(away_stats, "Offsides"):<25}
Tirs hors cadre :         {s(home_stats, "Shots insidebox"):<25} {s(away_stats, "Shots insidebox"):<25}
Arrêts gardien :          {s(home_stats, "Goalkeeper Saves"):<25} {s(away_stats, "Goalkeeper Saves"):<25}
Passes réussies :         {s(home_stats, "Passes accurate"):<25} {s(away_stats, "Passes accurate"):<25}
Cartons jaunes :          {s(home_stats, "Yellow Cards"):<25} {s(away_stats, "Yellow Cards"):<25}

MISSION :
Analyse ces données et génère une recommandation de pari structurée en français.
Réponds UNIQUEMENT avec ce format, sans introduction ni conclusion :

📌 PARI RECOMMANDÉ : [intitulé du pari, ex. "Au moins 1 but (BTTS ou +0.5)"]
📈 COTE CIBLE : [fourchette de cote intéressante, ex. "1.40 – 1.60"]
💪 CONFIANCE : [Faible / Moyenne / Élevée]

🔍 ARGUMENTS POUR :
• [argument 1 basé sur les stats]
• [argument 2]
• [argument 3 si pertinent]

⚠️ RISQUES :
• [risque 1]
• [risque 2 si pertinent]

⏱️ TIMING : [conseil sur le moment idéal pour placer le pari]
"""
    return prompt


def analyze_with_openai(fixture: dict, fixture_id: int) -> str:
    """Appelle GPT pour générer une recommandation de pari, l'affiche et la retourne."""
    if not OPENAI_API_KEY:
        return ""

    try:
        from openai import OpenAI
    except ImportError:
        print(f"{YELLOW}[IA] Package openai non installé. Lancez : pip install openai{RESET}")
        return ""

    home_stats, away_stats = get_fixture_stats_split(fixture_id)

    print(f"\n  {MAGENTA}{BOLD}⚙️  Analyse IA en cours...{RESET}")

    try:
        client = OpenAI(api_key=OPENAI_API_KEY)
        prompt = build_ai_prompt(fixture, home_stats, away_stats)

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

        recommendation = response.choices[0].message.content.strip()
        ai_line = "─" * 60

        print(f"\n{MAGENTA}{BOLD}{ai_line}")
        print(f"  🤖  ANALYSE IA — {fixture['teams']['home']['name']} vs {fixture['teams']['away']['name']}")
        print(f"{ai_line}{RESET}")
        print(f"{MAGENTA}{recommendation}{RESET}")
        print(f"{MAGENTA}{BOLD}{ai_line}{RESET}\n")

        return recommendation

    except Exception as e:
        print(f"{YELLOW}[IA] Erreur lors de l'analyse : {e}{RESET}")
        return ""


# ─── Historique CSV ───────────────────────────────────────────────────────────

def _extract_field(text: str, label: str) -> str:
    """Extrait la valeur d'une ligne "LABEL : valeur" dans le texte IA."""
    for line in text.splitlines():
        if label.lower() in line.lower():
            parts = line.split(":", 1)
            if len(parts) == 2:
                return parts[1].strip()
    return ""


def ensure_csv_header() -> None:
    """Crée le fichier CSV avec l'en-tête si il n'existe pas encore."""
    if not HISTORY_FILE.exists():
        with open(HISTORY_FILE, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
            writer.writeheader()
        print(f"  {GREEN}📁 Fichier historique créé : {HISTORY_FILE.name}{RESET}")


def save_to_history(fixture: dict, stats: dict, ai_text: str, danger_score: float = 0.0) -> None:
    """Enregistre une alerte (+ analyse IA) dans historique.csv."""
    now        = datetime.now()
    home       = fixture["teams"]["home"]["name"]
    away       = fixture["teams"]["away"]["name"]
    league     = fixture["league"]["name"]
    country    = fixture["league"]["country"]
    minute     = fixture["fixture"]["status"]["elapsed"]
    fixture_id = fixture["fixture"]["id"]

    pari      = _extract_field(ai_text, "PARI RECOMMANDÉ")
    cote      = _extract_field(ai_text, "COTE CIBLE")
    confiance = _extract_field(ai_text, "CONFIANCE")

    row = {
        "date":                now.strftime("%Y-%m-%d"),
        "heure":               now.strftime("%H:%M"),
        "competition":         league,
        "pays":                country,
        "equipe_domicile":     home,
        "equipe_exterieur":    away,
        "minute":              minute,
        "tirs_cadres_total":   stats.get("Shots on Goal", ""),
        "tirs_totaux":         stats.get("Total Shots", ""),
        "corners":             stats.get("Corner Kicks", ""),
        "possession_domicile": stats.get("Ball Possession", ""),
        "pari_recommande":     pari,
        "cote_cible":          cote,
        "confiance":           confiance,
        "analyse_complete":    ai_text.replace("\n", " | "),
        "fixture_id":          fixture_id,
        "score_danger":        danger_score,
        "resultat":            "",
        "mise":                DEFAULT_MISE,
        "cote_utilisee":       "",
        "gain_net":            "",
    }

    ensure_csv_header()
    with open(HISTORY_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writerow(row)

    print(f"  {GREEN}💾 Alerte enregistrée dans {HISTORY_FILE.name}{RESET}")


# ─── Statistiques de performance ─────────────────────────────────────────────

def print_performance_stats() -> None:
    """
    Lit historique.csv et affiche :
      - Nombre total d'alertes
      - Nombre de paris notés (résultat renseigné)
      - Taux de réussite (%)
      - ROI (%) sur les paris avec cote_utilisee renseignée
    """
    if not HISTORY_FILE.exists():
        return

    rows: list[dict] = []
    with open(HISTORY_FILE, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    if not rows:
        return

    total_alertes = len(rows)
    notes   = [r for r in rows if r.get("resultat", "").strip().upper() in ("GAGNE", "PERDU")]
    gagnes  = [r for r in notes if r.get("resultat", "").strip().upper() == "GAGNE"]
    perdus  = [r for r in notes if r.get("resultat", "").strip().upper() == "PERDU"]

    taux = (len(gagnes) / len(notes) * 100) if notes else None

    # ROI — uniquement sur les lignes avec cote_utilisee + mise renseignées
    total_mise  = 0.0
    total_retour = 0.0
    for r in notes:
        try:
            mise  = float(r.get("mise", "") or DEFAULT_MISE)
            cote  = float(r.get("cote_utilisee", "") or 0)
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
    print(f"  Alertes déclenchées  : {BOLD}{total_alertes}{RESET}")
    print(f"  Paris notés          : {len(notes)}  ({len(gagnes)} ✅ gagnés / {len(perdus)} ❌ perdus)")

    if taux is not None:
        couleur = GREEN if taux >= 55 else (YELLOW if taux >= 40 else RED)
        print(f"  Taux de réussite     : {couleur}{BOLD}{taux:.1f}%{RESET}")
    else:
        print(f"  Taux de réussite     : {DIM}— (aucun résultat saisi){RESET}")

    if roi is not None:
        couleur = GREEN if roi >= 0 else RED
        print(f"  ROI                  : {couleur}{BOLD}{roi:+.1f}%{RESET}  {DIM}(sur {total_mise:.0f} € misés){RESET}")
    else:
        print(f"  ROI                  : {DIM}— (renseignez cote_utilisee dans le CSV){RESET}")

    print(f"{CYAN}{BOLD}{sep}{RESET}")
    if not notes:
        print(f"  {DIM}→ Ouvrez historique.csv et remplissez la colonne 'resultat'")
        print(f"    (GAGNE ou PERDU) après chaque match pour voir vos stats.{RESET}")
    print()


# ─── Notifications Telegram ──────────────────────────────────────────────────

def send_telegram_alert(
    fixture: dict, stats: dict, ai_text: str,
    danger_score: float = 0.0, danger_label: str = ""
) -> None:
    """Envoie une notification Telegram structurée sur téléphone."""
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return

    home    = fixture["teams"]["home"]["name"]
    away    = fixture["teams"]["away"]["name"]
    league  = fixture["league"]["name"]
    country = fixture["league"]["country"]
    minute  = fixture["fixture"]["status"]["elapsed"]
    shots   = stats.get("Shots on Goal", 0)
    total   = stats.get("Total Shots", "?")
    corners = stats.get("Corner Kicks", "?")
    poss    = stats.get("Ball Possession", "?")

    pari      = _extract_field(ai_text, "PARI RECOMMANDÉ") or "—"
    cote      = _extract_field(ai_text, "COTE CIBLE")      or "—"
    confiance = _extract_field(ai_text, "CONFIANCE")       or "—"

    args_lines = [
        l.strip() for l in ai_text.splitlines()
        if l.strip().startswith("•")
    ]
    args_block = "\n".join(args_lines[:3]) if args_lines else "—"

    danger_bar = _danger_bar(danger_score)

    message = (
        f"🚨 *ALERTE PARIS LIVE* 🚨\n"
        f"\n"
        f"⚽ *{home}* vs *{away}*\n"
        f"🏆 {league} ({country})\n"
        f"⏱️ Minute : *{minute}'*  |  Score : *0 – 0*\n"
        f"\n"
        f"🌡️ *Dangerosité : {danger_score}/10  {danger_label}*\n"
        f"{danger_bar}\n"
        f"\n"
        f"📊 *Statistiques*\n"
        f"• Tirs cadrés (total) : *{shots}*\n"
        f"• Tirs totaux : {total}\n"
        f"• Corners : {corners}\n"
        f"• Possession : {poss}\n"
        f"\n"
        f"🤖 *Analyse IA*\n"
        f"📌 Pari : {pari}\n"
        f"📈 Cote cible : {cote}\n"
        f"💪 Confiance : {confiance}\n"
        f"\n"
        f"🔍 Arguments :\n{args_block}"
    )

    try:
        url  = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        resp = requests.post(
            url,
            json={
                "chat_id":    TELEGRAM_CHAT_ID,
                "text":       message,
                "parse_mode": "Markdown",
            },
            timeout=10,
        )
        resp.raise_for_status()
        print(f"  {GREEN}📱 Notification Telegram envoyée{RESET}")
    except requests.exceptions.RequestException as e:
        print(f"  {YELLOW}[Telegram] Échec de l'envoi : {e}{RESET}")


# ─── Score de dangerosité ────────────────────────────────────────────────────

def _danger_bar(score: float) -> str:
    """Génère une barre de progression visuelle pour Telegram (10 blocs)."""
    filled = round(score)
    bar = "█" * filled + "░" * (10 - filled)
    return f"`[{bar}]`"


def compute_danger_score(stats: dict) -> tuple[float, str, str]:
    """
    Calcule un score de dangerosité de 1 à 10 basé sur :
      - Tirs cadrés  (poids 50 %)  — indicateur principal d'opportunité de but
      - Tirs totaux  (poids 20 %)  — volume offensif global
      - Corners      (poids 20 %)  — pression territoriale
      - Arrêts gardien (poids 10 %)— gardien sous pression directe
    Retourne (score, label, couleur_ansi).
    """
    shots_on    = int(stats.get("Shots on Goal",     0) or 0)
    shots_total = int(stats.get("Total Shots",       0) or 0)
    corners     = int(stats.get("Corner Kicks",      0) or 0)
    saves       = int(stats.get("Goalkeeper Saves",  0) or 0)

    pts_shots_on    = min(shots_on    / 12,  1.0) * 5.0
    pts_shots_total = min(shots_total / 20,  1.0) * 2.0
    pts_corners     = min(corners     / 10,  1.0) * 2.0
    pts_saves       = min(saves       / 6,   1.0) * 1.0

    score = round(min(pts_shots_on + pts_shots_total + pts_corners + pts_saves, 10.0), 1)

    if score >= 8.5:
        label, color = "🔥 EXTRÊME", RED
    elif score >= 6.5:
        label, color = "🔴 Élevé",   RED
    elif score >= 4.5:
        label, color = "🟠 Moyen",   YELLOW
    else:
        label, color = "🟡 Faible",  YELLOW

    return score, label, color


# ─── Logique d'alerte ─────────────────────────────────────────────────────────

def check_alert_condition(fixture: dict, stats: dict) -> bool:
    """
    Renvoie True si :
      - Score = 0-0
      - Minute >= MIN_MINUTE (70)
      - Tirs cadrés totaux >= MIN_SHOTS_ON_TARGET (7)
    """
    goals_home        = fixture["goals"]["home"] or 0
    goals_away        = fixture["goals"]["away"] or 0
    minute            = fixture["fixture"]["status"]["elapsed"] or 0
    shots_on_target   = stats.get("Shots on Goal", 0)

    return (
        goals_home == 0
        and goals_away == 0
        and minute >= MIN_MINUTE
        and shots_on_target >= MIN_SHOTS_ON_TARGET
    )


def display_alert(fixture: dict, stats: dict) -> None:
    """Affiche l'alerte principale, lance l'analyse IA et sauvegarde dans le CSV."""
    f           = fixture["fixture"]
    league      = fixture["league"]
    home        = fixture["teams"]["home"]["name"]
    away        = fixture["teams"]["away"]["name"]
    minute      = f["status"]["elapsed"]
    shots_on    = stats.get("Shots on Goal", 0)
    shots_total = stats.get("Total Shots", "N/A")
    possession  = stats.get("Ball Possession", "N/A")
    corners     = stats.get("Corner Kicks", "N/A")

    danger_score, danger_label, danger_color = compute_danger_score(stats)

    line = "═" * 60
    print(f"\n{RED}{BOLD}{line}")
    print(f"  🚨  ALERTE PARIS LIVE  🚨")
    print(f"{line}{RESET}")
    print(f"  {BOLD}{home}  vs  {away}{RESET}")
    print(f"  🏆  {league['name']}  ({league['country']})")
    print(f"  ⏱️   Minute          : {BOLD}{minute}'{RESET}")
    print(f"  🎯  Score            : {BOLD}0 - 0{RESET}")
    print(f"  📊  Tirs cadrés      : {BOLD}{GREEN}{shots_on}{RESET}")
    print(f"  📊  Tirs totaux      : {shots_total}")
    print(f"  ⚽  Possession        : {possession}")
    print(f"  🔄  Corners           : {corners}")
    print(f"  🆔  Fixture ID        : {f['id']}")
    print(f"  🌡️  Dangerosité       : {danger_color}{BOLD}{danger_score}/10  {danger_label}{RESET}")
    print(f"{RED}{BOLD}{line}{RESET}")

    ai_text = analyze_with_openai(fixture, f["id"])
    save_to_history(fixture, stats, ai_text, danger_score)
    send_telegram_alert(fixture, stats, ai_text, danger_score, danger_label)


def display_match_summary(fixture: dict) -> str:
    home   = fixture["teams"]["home"]["name"]
    away   = fixture["teams"]["away"]["name"]
    minute = fixture["fixture"]["status"]["elapsed"]
    gh     = fixture["goals"]["home"]
    ga     = fixture["goals"]["away"]
    return f"{home} {gh}-{ga} {away} ({minute}')"


# ─── Boucle principale ────────────────────────────────────────────────────────

def _send_telegram_startup_test() -> None:
    """Envoie un message de confirmation Telegram au démarrage du scanner."""
    leagues_txt = ", ".join(LEAGUES_FILTER) if LEAGUES_FILTER else "toutes les ligues"
    message = (
        f"✅ *Live Betting Scanner démarré*\n"
        f"\n"
        f"🔍 Conditions d'alerte :\n"
        f"• Score 0-0 après {MIN_MINUTE}'\n"
        f"• Tirs cadrés ≥ {MIN_SHOTS_ON_TARGET}\n"
        f"\n"
        f"🏆 Ligues surveillées : {leagues_txt}\n"
        f"⏱️ Scan toutes les {SCAN_INTERVAL // 60} min\n"
        f"\n"
        f"_Les alertes arriveront ici automatiquement._"
    )
    try:
        url  = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        resp = requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "Markdown"},
            timeout=10,
        )
        resp.raise_for_status()
        print(f"  {GREEN}📱 Message de test Telegram envoyé — vérifiez votre téléphone !{RESET}")
    except requests.exceptions.RequestException as e:
        print(f"  {YELLOW}[Telegram] Échec du test de démarrage : {e}{RESET}")


def is_league_allowed(fixture: dict) -> bool:
    """Renvoie True si la compétition est dans LEAGUES_FILTER (ou si le filtre est vide)."""
    if not LEAGUES_FILTER:
        return True
    league_name = fixture["league"]["name"]
    return any(f.lower() in league_name.lower() for f in LEAGUES_FILTER)


def run_scan() -> None:
    now = datetime.now().strftime("%H:%M:%S")
    print(f"\n{CYAN}[{now}] Scan des matchs en direct...{RESET}")

    all_fixtures = get_live_fixtures()
    if not all_fixtures:
        print(f"{YELLOW}  Aucun match en direct détecté.{RESET}")
        return

    fixtures = [f for f in all_fixtures if is_league_allowed(f)]
    skipped  = len(all_fixtures) - len(fixtures)

    if LEAGUES_FILTER:
        print(f"  {len(all_fixtures)} match(s) total — "
              f"{BOLD}{len(fixtures)}{RESET} dans les ligues filtrées"
              f"{DIM} ({skipped} ignorés){RESET}")
    else:
        print(f"  {len(fixtures)} match(s) en cours :")

    if not fixtures:
        print(f"{YELLOW}  Aucun match dans les ligues filtrées ce cycle.{RESET}")
        return

    alerts_found = 0
    for fixture in fixtures:
        summary    = display_match_summary(fixture)
        minute     = fixture["fixture"]["status"]["elapsed"] or 0
        goals_home = fixture["goals"]["home"] or 0
        goals_away = fixture["goals"]["away"] or 0

        if goals_home == 0 and goals_away == 0 and minute >= MIN_MINUTE:
            stats  = get_fixture_statistics(fixture["fixture"]["id"])
            shots  = stats.get("Shots on Goal", 0)
            marker = (
                f"{RED}[ALERTE 🚨]{RESET}"
                if shots >= MIN_SHOTS_ON_TARGET
                else f"{YELLOW}[suivi]{RESET}"
            )
            print(f"    {marker}  {summary}  — Tirs cadrés: {shots}")

            if check_alert_condition(fixture, stats):
                display_alert(fixture, stats)
                alerts_found += 1
        else:
            print(f"    {GREEN}[ok]{RESET}  {DIM}{summary}{RESET}")

    if alerts_found == 0:
        print(f"  {GREEN}Aucune alerte déclenchée ce cycle.{RESET}")
    else:
        print(f"\n  {RED}{BOLD}{alerts_found} alerte(s) déclenchée(s) !{RESET}")


def run_simulation() -> None:
    """
    Mode simulation : injecte un faux match qui déclenche toutes les conditions
    d'alerte et fait tourner le pipeline complet :
      console → analyse IA → historique.csv → Telegram.
    """
    sep = "═" * 60
    print(f"\n{MAGENTA}{BOLD}{sep}")
    print(f"  🧪  MODE SIMULATION — TEST PIPELINE COMPLET")
    print(f"{sep}{RESET}")
    print(f"  Un faux match va déclencher une alerte réelle.")
    print(f"  Telegram, IA et CSV seront tous sollicités.\n")

    fake_fixture: dict = {
        "fixture": {
            "id":     999999,
            "status": {"elapsed": 76, "long": "Second Half"},
        },
        "league": {
            "id":      61,
            "name":    "Ligue 1",
            "country": "France",
            "logo":    "",
            "flag":    "",
            "round":   "Regular Season - 34",
        },
        "teams": {
            "home": {"id": 85,  "name": "Paris Saint Germain", "winner": None},
            "away": {"id": 91,  "name": "Olympique de Marseille", "winner": None},
        },
        "goals": {"home": 0, "away": 0},
        "score": {
            "halftime":  {"home": 0, "away": 0},
            "fulltime":  {"home": None, "away": None},
        },
    }

    fake_stats: dict = {
        "Shots on Goal":       9,
        "Total Shots":        16,
        "Ball Possession":    "54%",
        "Corner Kicks":        7,
        "Fouls":              18,
        "Offsides":            3,
        "Shots insidebox":    11,
        "Goalkeeper Saves":    4,
        "Passes accurate":   312,
        "Yellow Cards":        2,
    }

    print(f"  {BOLD}Match simulé :{RESET}  PSG 0-0 Marseille (76')")
    print(f"  Tirs cadrés  : 9  |  Tirs totaux : 16  |  Corners : 7\n")

    display_alert(fake_fixture, fake_stats)

    print(f"\n{MAGENTA}{BOLD}{sep}")
    print(f"  ✅  SIMULATION TERMINÉE")
    print(f"{sep}{RESET}")
    print(f"  Vérifiez :")
    print(f"  1. La console  → alerte rouge + analyse IA en violet ci-dessus")
    print(f"  2. Telegram    → notification reçue sur votre téléphone")
    print(f"  3. historique.csv → nouvelle ligne ajoutée (fixture_id = 999999)\n")


def main() -> None:
    print(f"{BOLD}{CYAN}")
    print("╔══════════════════════════════════════════════════╗")
    print("║      LIVE BETTING SCANNER — FOOTBALL             ║")
    print("║  Alerte : 0-0 après 70'  +  7 tirs cadrés       ║")
    print("║  Analyse IA : OpenAI GPT                         ║")
    print("╚══════════════════════════════════════════════════╝")
    print(RESET)

    if not API_KEY:
        print(f"{RED}{BOLD}[ERREUR] Clé API_FOOTBALL_KEY manquante dans .env{RESET}")
        print("  → Ouvrez le fichier live-betting/.env et renseignez votre clé.")
        sys.exit(1)

    if OPENAI_API_KEY:
        print(f"  {GREEN}✓ OpenAI connecté — modèle : {OPENAI_MODEL}{RESET}")
    else:
        print(f"  {YELLOW}⚠  OPENAI_API_KEY absent — analyse IA désactivée{RESET}")
        print(f"  {DIM}  (Ajoutez votre clé dans live-betting/.env pour activer l'IA){RESET}")

    if TELEGRAM_TOKEN and TELEGRAM_CHAT_ID:
        print(f"  {GREEN}✓ Telegram connecté — notifications activées{RESET}")
        _send_telegram_startup_test()
    else:
        print(f"  {YELLOW}⚠  Telegram absent — notifications désactivées{RESET}")
        print(f"  {DIM}  (Ajoutez TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID dans .env){RESET}")

    if LEAGUES_FILTER:
        print(f"  {GREEN}✓ Filtre ligues actif :{RESET} {', '.join(LEAGUES_FILTER)}")
    else:
        print(f"  {DIM}  Filtre ligues : toutes (définir LEAGUES_FILTER dans .env pour filtrer){RESET}")

    print(f"\n  Scan toutes les {SCAN_INTERVAL // 60} min  |  Seuil : {MIN_MINUTE}'  |  Tirs cadrés min : {MIN_SHOTS_ON_TARGET}")
    print(f"  Mise par défaut : {DEFAULT_MISE:.0f} €  (modifiable via DEFAULT_MISE dans .env)")
    print(f"  Appuyez sur Ctrl+C pour arrêter.")

    print_performance_stats()

    try:
        while True:
            run_scan()
            print(f"\n  {DIM}Prochain scan dans {SCAN_INTERVAL // 60} minute(s)...{RESET}")
            time.sleep(SCAN_INTERVAL)
    except KeyboardInterrupt:
        print(f"\n{CYAN}Scanner arrêté proprement.{RESET}")


if __name__ == "__main__":
    if "--simulate" in sys.argv:
        load_dotenv()
        run_simulation()
    else:
        main()
