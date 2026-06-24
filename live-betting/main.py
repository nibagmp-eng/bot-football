#!/usr/bin/env python3
"""
Live Betting Scanner - Football
Détecte les matchs 0-0 après la 70e minute avec 7+ tirs cadrés.
"""

import os
import sys
import time
import requests
from datetime import datetime
from dotenv import load_dotenv

load_dotenv()

# ─── Configuration ────────────────────────────────────────────────────────────

API_KEY = os.getenv("API_FOOTBALL_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")  # Réservé pour analyse IA future

API_BASE_URL = "https://v3.football.api-sports.io"
HEADERS = {
    "x-apisports-key": API_KEY
}

# Seuils d'alerte
MIN_MINUTE = 70
MIN_SHOTS_ON_TARGET = 7

# Intervalle entre chaque scan (secondes). Le plan gratuit = 100 req/jour.
SCAN_INTERVAL = 180  # 3 minutes

# ─── Couleurs console ─────────────────────────────────────────────────────────

RESET  = "\033[0m"
RED    = "\033[91m"
GREEN  = "\033[92m"
YELLOW = "\033[93m"
CYAN   = "\033[96m"
BOLD   = "\033[1m"


# ─── Fonctions API ────────────────────────────────────────────────────────────

def get_live_fixtures() -> list[dict]:
    """Récupère tous les matchs en cours."""
    try:
        r = requests.get(f"{API_BASE_URL}/fixtures", headers=HEADERS, params={"live": "all"}, timeout=10)
        r.raise_for_status()
        data = r.json()
        return data.get("response", [])
    except requests.exceptions.RequestException as e:
        print(f"{RED}[ERREUR] Impossible de récupérer les matchs : {e}{RESET}")
        return []


def get_fixture_statistics(fixture_id: int) -> dict:
    """Récupère les statistiques détaillées d'un match (tirs, possession, etc.)."""
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures/statistics",
            headers=HEADERS,
            params={"fixture": fixture_id},
            timeout=10
        )
        r.raise_for_status()
        data = r.json()
        return parse_statistics(data.get("response", []))
    except requests.exceptions.RequestException as e:
        print(f"{YELLOW}[ATTENTION] Stats indisponibles pour le match {fixture_id} : {e}{RESET}")
        return {}


def parse_statistics(stats_response: list) -> dict:
    """Transforme la réponse brute en dictionnaire { clé: valeur } agrégé."""
    aggregated: dict[str, int] = {}
    for team_stats in stats_response:
        for stat in team_stats.get("statistics", []):
            key = stat["type"]
            value = stat["value"]
            if isinstance(value, (int, float)):
                aggregated[key] = aggregated.get(key, 0) + int(value)
    return aggregated


# ─── Logique d'alerte ─────────────────────────────────────────────────────────

def check_alert_condition(fixture: dict, stats: dict) -> bool:
    """
    Renvoie True si toutes les conditions d'alerte sont réunies :
      - Score = 0-0
      - Minute >= 70
      - Tirs cadrés totaux >= 7
    """
    goals_home = fixture["goals"]["home"] or 0
    goals_away = fixture["goals"]["away"] or 0
    minute = fixture["fixture"]["status"]["elapsed"] or 0
    shots_on_target = stats.get("Shots on Goal", 0)

    return (
        goals_home == 0
        and goals_away == 0
        and minute >= MIN_MINUTE
        and shots_on_target >= MIN_SHOTS_ON_TARGET
    )


def display_alert(fixture: dict, stats: dict) -> None:
    """Affiche une alerte formatée dans la console."""
    f = fixture["fixture"]
    league = fixture["league"]
    home = fixture["teams"]["home"]["name"]
    away = fixture["teams"]["away"]["name"]
    minute = f["status"]["elapsed"]
    shots_on_target = stats.get("Shots on Goal", 0)
    shots_total = stats.get("Total Shots", "N/A")
    possession_home = stats.get("Ball Possession", "N/A")

    line = "═" * 60
    print(f"\n{RED}{BOLD}{line}")
    print(f"  🚨  ALERTE PARIS LIVE  🚨")
    print(f"{line}{RESET}")
    print(f"  {BOLD}{home}  vs  {away}{RESET}")
    print(f"  🏆  {league['name']}  ({league['country']})")
    print(f"  ⏱️   Minute : {BOLD}{minute}'{RESET}")
    print(f"  🎯  Score  : {BOLD}0 - 0{RESET}")
    print(f"  📊  Tirs cadrés (total) : {BOLD}{GREEN}{shots_on_target}{RESET}")
    print(f"  📊  Tirs totaux         : {shots_total}")
    print(f"  ⚽  Possession          : {possession_home}")
    print(f"  🆔  Fixture ID : {f['id']}")
    print(f"{RED}{BOLD}{line}{RESET}\n")


def display_match_summary(fixture: dict) -> str:
    """Retourne une ligne résumé pour les logs de scan."""
    home = fixture["teams"]["home"]["name"]
    away = fixture["teams"]["away"]["name"]
    minute = fixture["fixture"]["status"]["elapsed"]
    gh = fixture["goals"]["home"]
    ga = fixture["goals"]["away"]
    return f"{home} {gh}-{ga} {away} ({minute}')"


# ─── Boucle principale ────────────────────────────────────────────────────────

def run_scan() -> None:
    """Un cycle complet de scan sur tous les matchs en direct."""
    now = datetime.now().strftime("%H:%M:%S")
    print(f"\n{CYAN}[{now}] Scan des matchs en direct...{RESET}")

    fixtures = get_live_fixtures()

    if not fixtures:
        print(f"{YELLOW}  Aucun match en direct détecté.{RESET}")
        return

    print(f"  {len(fixtures)} match(s) en cours :")

    alerts_found = 0
    for fixture in fixtures:
        summary = display_match_summary(fixture)
        minute = fixture["fixture"]["status"]["elapsed"] or 0
        goals_home = fixture["goals"]["home"] or 0
        goals_away = fixture["goals"]["away"] or 0

        # Pré-filtre pour éviter les appels API inutiles
        if goals_home == 0 and goals_away == 0 and minute >= MIN_MINUTE:
            stats = get_fixture_statistics(fixture["fixture"]["id"])
            shots = stats.get("Shots on Goal", 0)
            marker = f"{RED}[ALERTE 🚨]{RESET}" if shots >= MIN_SHOTS_ON_TARGET else f"{YELLOW}[suivi]{RESET}"
            print(f"    {marker}  {summary}  — Tirs cadrés: {shots}")

            if check_alert_condition(fixture, stats):
                display_alert(fixture, stats)
                alerts_found += 1
        else:
            print(f"    {GREEN}[ok]{RESET}  {summary}")

    if alerts_found == 0:
        print(f"  {GREEN}Aucune alerte déclenchée ce cycle.{RESET}")
    else:
        print(f"\n  {RED}{BOLD}{alerts_found} alerte(s) déclenchée(s) !{RESET}")


def main() -> None:
    print(f"{BOLD}{CYAN}")
    print("╔══════════════════════════════════════════════╗")
    print("║      LIVE BETTING SCANNER — FOOTBALL         ║")
    print("║  Alerte : 0-0 après 70'  +  7 tirs cadrés   ║")
    print("╚══════════════════════════════════════════════╝")
    print(RESET)

    if not API_KEY:
        print(f"{RED}{BOLD}[ERREUR] Clé API_FOOTBALL_KEY manquante dans .env{RESET}")
        print("  → Copiez .env.example vers .env et renseignez votre clé API-Football.")
        sys.exit(1)

    if not OPENAI_API_KEY:
        print(f"{YELLOW}[INFO] OPENAI_API_KEY absent — analyse IA désactivée.{RESET}")

    print(f"  Scan toutes les {SCAN_INTERVAL // 60} min  |  Seuil : {MIN_MINUTE}'  |  Tirs cadrés min : {MIN_SHOTS_ON_TARGET}")
    print(f"  Appuyez sur Ctrl+C pour arrêter.\n")

    try:
        while True:
            run_scan()
            print(f"  Prochain scan dans {SCAN_INTERVAL // 60} minute(s)...")
            time.sleep(SCAN_INTERVAL)
    except KeyboardInterrupt:
        print(f"\n{CYAN}Scanner arrêté.{RESET}")


if __name__ == "__main__":
    main()
