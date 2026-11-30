import os
import re
import html
import json
import hashlib
from datetime import datetime, timezone
import requests
import feedparser

MATCH_WEBHOOK_URL = (
    os.environ.get("DISCORD_MATCH_WEBHOOK_URL")
    or os.environ.get("DISCORD_NEWS_WEBHOOK_URL")
)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
MATCH_SCHEDULE_URL = os.environ.get("MATCH_SCHEDULE_URL", "").strip()
SEEN_MATCHES_FILE = "seen_round_matches.json"

RSS_FEEDS = [
    {"source": "Hockeysverige", "url": "https://hockeysverige.se/feed/"},
    {"source": "Expressen Hockey", "url": "https://feeds.expressen.se/sport/hockey/"},
]

PRIORITY_TEAMS = [
    "Skellefteå", "Djurgården", "Frölunda", "Färjestad", "Luleå", "Brynäs", "AIK"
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


def fetch_matches():
    if not MATCH_SCHEDULE_URL:
        print("MATCH_SCHEDULE_URL är inte satt – hoppar över matchhämtning.")
        return []
    try:
        r = requests.get(MATCH_SCHEDULE_URL, timeout=20)
        r.raise_for_status()
        data = r.json()
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("matches") or data.get("games") or data.get("events") or []
        return []
    except Exception as exc:
        print(f"Kunde inte hämta spelschema: {exc}")
        return []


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


def normalize_match(raw):
    home = str(raw.get("home") or raw.get("home_team") or "").strip()
    away = str(raw.get("away") or raw.get("away_team") or "").strip()
    start_time = str(raw.get("start_time") or raw.get("date") or raw.get("commence_time") or "").strip()
    league = str(raw.get("league") or "SHL / HockeyAllsvenskan").strip()
    round_num = str(raw.get("round") or "").strip()
    url = str(raw.get("url") or "").strip()

    if not home or not away:
        return None

    match_key = hashlib.md5(f"{home}|{away}|{start_time}".lower().encode("utf-8")).hexdigest()
    return {
        "key": match_key,
        "home": home,
        "away": away,
        "start_time": start_time,
        "league": league,
        "round": round_num,
        "url": url,
    }


def score_match(match):
    text = f"{match['home']} {match['away']} {match['league']}".lower()
    score = 1
    for team in PRIORITY_TEAMS:
        if team.lower() in text:
            score += 3
    if match["round"]:
        score += 1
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
        f"Omgång: {match['round'] or 'Okänd'}\n"
        f"Match: {match['home']} vs {match['away']}\n"
        f"Tid: {match['start_time'] or 'Ej angiven'}\n\n"
        f"Försnack / intervjuer från flöden:\n{quotes_block}"
    )

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
    )
    payload = {"contents": [{"parts": [{"text": prompt}]}]}

    try:
        r = requests.post(url, json=payload, timeout=25)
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
        print(f"Gemini-fel, använder fallback: {exc}")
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
    raw_matches = fetch_matches()

    candidates = []
    for raw in raw_matches:
        m = normalize_match(raw)
        if not m or m["key"] in seen_set:
            continue
        candidates.append((score_match(m), m))

    if not candidates:
        print("Ingen ny match att posta för omgången just nu.")
        return

    candidates.sort(key=lambda item: item[0], reverse=True)
    _, best_match = candidates[0]

    quotes = fetch_matching_quotes(best_match["home"], best_match["away"])
    msg = generate_match_reflection(best_match, quotes)
    post_to_channel(msg)

    state["matches"].append(best_match["key"])
    save_seen_matches(state)
    print(f"Postade omgångens match: {best_match['home']} vs {best_match['away']}")


if __name__ == "__main__":
    run()
