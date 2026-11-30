import os
import re
import html
import json
import time
import hashlib
from datetime import datetime, timezone
import requests
import feedparser
from bs4 import BeautifulSoup

MATCH_WEBHOOK_URL = (
    os.environ.get("DISCORD_MATCH_WEBHOOK_URL")
    or os.environ.get("DISCORD_NEWS_WEBHOOK_URL")
)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
SEEN_MATCHES_FILE = "seen_round_matches.json"

SWEHOCKEY_SCHEDULES = [
    {"league": "SHL", "season_id": "20961"},
    {"league": "HockeyAllsvenskan", "season_id": "20962"},
]

RSS_FEEDS = [
    {"source": "Hockeysverige", "url": "https://hockeysverige.se/feed/"},
    {"source": "Expressen Hockey", "url": "https://feeds.expressen.se/sport/hockey/"},
]

PRIORITY_TEAMS = [
    "Skellefteå AIK", "Djurgården", "Frölunda", "Färjestad", "Luleå", "Brynäs", "AIK"
]


def today_str():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def clean_text(raw):
    txt = html.unescape(re.sub(r"<[^>]+>", " ", raw or ""))
    txt = re.sub(r"\s*The post\s+.*?\s+appeared first on\s+.*$", "", txt, flags=re.I)
    txt = re.sub(r"\.\.\.+", "…", txt)
    return re.sub(r"\s+", " ", txt).strip()


def load_seen_matches():
    if os.path.exists(SEEN_MATCHES_FILE):
        with open(SEEN_MATCHES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return {
                "matches": list(dict.fromkeys(data.get("matches", []))),
                "updated": data.get("updated", today_str()),
            }
    return {"matches": [], "updated": today_str()}


def save_seen_matches(state):
    payload = {
        "matches": state["matches"][-300:],
        "updated": today_str(),
    }
    with open(SEEN_MATCHES_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


def split_game_teams(game_str):
    for sep in [" - ", " – ", " vs "]:
        if sep in game_str:
            parts = game_str.split(sep, 1)
            home = clean_text(parts[0])
            away = clean_text(parts[1])
            if home and away and home.lower() != away.lower():
                return home, away
    return None, None


def is_upcoming_match(date_str, result_str):
    if re.search(r"\d+\s*-\s*\d+", result_str or ""):
        return False
    m = re.match(r"^(\d{4}-\d{2}-\d{2})$", (date_str or "").strip())
    if m:
        return m.group(1) >= today_str()
    return True


def parse_start_sort_key(start_time):
    m = re.search(r"(\d{4}-\d{2}-\d{2})(?:\s+(\d{1,2}):(\d{2}))?", start_time or "")
    if m:
        date_part = m.group(1)
        hh = int(m.group(2)) if m.group(2) else 23
        mm = int(m.group(3)) if m.group(3) else 59
        return f"{date_part} {hh:02d}:{mm:02d}"
    return "9999-12-31 23:59"


def fetch_matches():
    matches = []
    headers = {"User-Agent": "Mozilla/5.0"}

    for item in SWEHOCKEY_SCHEDULES:
        url = f"https://stats.swehockey.se/ScheduleAndResults/Schedule/{item['season_id']}"
        try:
            r = requests.get(url, headers=headers, timeout=25)
            r.raise_for_status()
            soup = BeautifulSoup(r.text, "html.parser")

            found_count = 0
            for tr in soup.select("table tr"):
                cells = [clean_text(td.get_text(" ", strip=True)) for td in tr.select("td")]
                if len(cells) < 3:
                    continue

                date_val = ""
                time_val = ""
                game_val = ""
                result_val = ""

                for c in cells:
                    if re.match(r"^\d{4}-\d{2}-\d{2}$", c) and not date_val:
                        date_val = c
                    elif re.match(r"^\d{1,2}:\d{2}$", c) and not time_val:
                        time_val = c
                    elif not game_val and (" - " in c or " – " in c or " vs " in c) and not re.match(r"^\d+\s*-\s*\d+", c):
                        game_val = c
                    elif re.match(r"^\d+\s*-\s*\d+", c):
                        result_val = c

                if not game_val:
                    continue
                if not is_upcoming_match(date_val, result_val):
                    continue

                home, away = split_game_teams(game_val)
                if not home or not away:
                    continue

                start_time = f"{date_val} {time_val}".strip()
                key = hashlib.md5(f"{item['league']}|{home}|{away}|{start_time}".lower().encode("utf-8")).hexdigest()

                matches.append({
                    "key": key,
                    "league": item["league"],
                    "home": home,
                    "away": away,
                    "start_time": start_time,
                    "url": url,
                })
                found_count += 1

            print(f"Hämtade {found_count} kommande matcher från {url}")
        except Exception as exc:
            print(f"Kunde inte hämta schema från {url}: {exc}")

    return matches


def fetch_matching_quotes(home, away):
    home_l = home.lower()
    away_l = away.lower()
    quotes = []

    for feed_info in RSS_FEEDS:
        try:
            feed = feedparser.parse(feed_info["url"])
        except Exception:
            continue
        for entry in feed.entries[:25]:
            title = clean_text(entry.get("title", ""))
            summary = clean_text(entry.get("summary", ""))
            combined = f"{title} {summary}".lower()
            if home_l in combined or away_l in combined:
                if any(k in combined for k in ["tränare", "intervju", "säger", "inför", "besked", "skada", "läget"]):
                    quotes.append(f"[{feed_info['source']}] {title}: {summary}")
                    if len(quotes) >= 3:
                        return quotes
    return quotes


def score_match(match):
    text = f"{match['home']} {match['away']} {match['league']}".lower()
    score = 1
    for team in PRIORITY_TEAMS:
        if team.lower() in text:
            score += 3
    return score


def generate_match_reflection(match, quotes):
    base_line = f"{match['home']} mot {match['away']}"
    if match["start_time"]:
        base_line += f" ({match['start_time']})"
    fallback = f"{base_line} – det här är en match där det första målet och disciplinen i egen zon lär sätta tonen."
    if match["url"]:
        fallback = f"{fallback}\n{match['url']}"

    if not GEMINI_API_KEY:
        print("Varning: GEMINI_API_KEY saknas, använder fallback.")
        return fallback

    quotes_block = "\n".join(quotes) if quotes else "Inga aktuella tränar- eller spelarintervjuer hittades i flödena."

    prompt = (
        "Skriv en utvecklad, skarp och lättläst inför-matchen-analys och reflektion på svenska för en hockeychatt på Discord. "
        "Skriv utan rubrik och utan länk i 5–7 meningar uppdelat på 1–2 korta stycken med naturlig snacketon och glimt i ögat. "
        "Lyft vad som står på spel, nyckelfaktorer på isen och väv in eventuella uttalanden från tränare eller spelare om det finns i underlaget nedan. "
        "Avsluta inte med någon tjatig standardfras. Hitta inte på fakta eller citat som inte finns i underlaget.\n\n"
        f"Liga: {match['league']}\n"
        f"Match: {match['home']} vs {match['away']}\n"
        f"Tid: {match['start_time'] or 'Ej angiven'}\n\n"
        f"Försnack / intervjuer från flöden:\n{quotes_block}"
    )

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-3.8-flash:generateContent?key={GEMINI_API_KEY}"
    )
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    retry_delays = [2, 5]

    for attempt, delay in enumerate([0] + retry_delays):
        if delay:
            time.sleep(delay)
        try:
            r = requests.post(url, json=payload, timeout=25)
            if r.status_code in (429, 503):
                print(f"Gemini HTTP {r.status_code} (försök {attempt + 1})")
                continue
            if not r.ok:
                print(f"Gemini HTTP {r.status_code}: {r.text[:300]}")
                return fallback
            data = r.json()
            text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            text = re.sub(r"^\*\*.*?\*\*\s*\n+", "", text)
            if match["url"]:
                return f"{text}\n{match['url']}"
            return text
        except Exception as exc:
            print(f"Gemini-fel (försök {attempt + 1}): {exc}")

    return fallback


def post_to_channel(content):
    if not MATCH_WEBHOOK_URL:
        print("Varning: ingen webhook satt för matchanalys.")
        return
    r = requests.post(MATCH_WEBHOOK_URL, json={"content": content}, timeout=15)
    r.raise_for_status()


def run():
    state = load_seen_matches()
    seen_set = set(state["matches"])
    matches = fetch_matches()

    candidates = []
    for m in matches:
        if m["key"] in seen_set:
            continue
        candidates.append((score_match(m), m))

    if not candidates:
        print("Ingen ny match att posta för omgången just nu.")
        return

    candidates.sort(key=lambda item: (-item[0], parse_start_sort_key(item[1]["start_time"])))
    _, best_match = candidates[0]

    quotes = fetch_matching_quotes(best_match["home"], best_match["away"])
    msg = generate_match_reflection(best_match, quotes)
    post_to_channel(msg)

    state["matches"].append(best_match["key"])
    save_seen_matches(state)
    print(f"Postade omgångens match: {best_match['home']} vs {best_match['away']}")


if __name__ == "__main__":
    run()
