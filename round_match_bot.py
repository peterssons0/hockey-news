import os
import re
import html
import json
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
SCHEDULE_PAGES_ENV = os.environ.get("MATCH_SCHEDULE_PAGES", "").strip()
SEEN_MATCHES_FILE = "seen_round_matches.json"

DEFAULT_SCHEDULE_PAGES = [
    {"league": "SHL", "url": "https://www.hockeytabeller.se/shl/schema"},
    {"league": "HockeyAllsvenskan", "url": "https://www.hockeytabeller.se/hockeyallsvenskan/schema"},
]

RSS_FEEDS = [
    {"source": "Hockeysverige", "url": "https://hockeysverige.se/feed/"},
    {"source": "Expressen Hockey", "url": "https://feeds.expressen.se/sport/hockey/"},
]

PRIORITY_TEAMS = [
    "Skellefteå", "Djurgården", "Frölunda", "Färjestad", "Luleå", "Brynäs", "AIK"
]

ALL_CLUBS = [
    "Skellefteå", "Luleå", "Frölunda", "Färjestad", "Brynäs", "Björklöven",
    "HV71", "Linköping", "Malmö", "Rögle", "Timrå", "Växjö", "Örebro", "Djurgården",
    "Leksand", "MoDo", "AIK", "Södertälje", "Karlskoga", "Mora",
    "Västerås", "Nybro", "Kalmar", "Almtuna", "Östersund", "Oskarshamn",
    "Vimmerby", "Visby/Roma",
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


def match_club_name(text):
    low = text.lower()
    for club in sorted(ALL_CLUBS, key=len, reverse=True):
        if club.lower() in low:
            return club
    return None


def parse_teams_from_line(line):
    for sep in [" - ", " – ", " vs ", " · "]:
        if sep in line:
            parts = line.split(sep, 1)
            home = clean_text(parts[0])
            away = clean_text(parts[1])
            if 2 <= len(home) <= 35 and 2 <= len(away) <= 35:
                combined = f"{home} {away}".lower()
                if any(club.lower() in combined for club in ALL_CLUBS):
                    return home, away
    return None, None


def get_schedule_sources():
    if SCHEDULE_PAGES_ENV:
        custom = []
        for u in SCHEDULE_PAGES_ENV.split(","):
            url = u.strip()
            if not url:
                continue
            league = "SHL" if "/shl/" in url.lower() else ("HockeyAllsvenskan" if "allsvenskan" in url.lower() else "Hockey")
            custom.append({"league": league, "url": url})
        return custom
    return DEFAULT_SCHEDULE_PAGES


def parse_json_matches(data, source_url, default_league):
    items = []
    if isinstance(data, list):
        raw_list = data
    elif isinstance(data, dict):
        raw_list = data.get("matches") or data.get("games") or data.get("events") or []
    else:
        return items

    for raw in raw_list:
        if not isinstance(raw, dict):
            continue
        home = clean_text(str(raw.get("home") or raw.get("home_team") or ""))
        away = clean_text(str(raw.get("away") or raw.get("away_team") or ""))
        if not home or not away:
            continue
        start_time = clean_text(str(raw.get("start_time") or raw.get("date") or raw.get("commence_time") or ""))
        league = clean_text(str(raw.get("league") or default_league))
        key = hashlib.md5(f"{league}|{home}|{away}|{start_time}".lower().encode("utf-8")).hexdigest()
        items.append({
            "key": key,
            "league": league,
            "home": home,
            "away": away,
            "start_time": start_time,
            "url": clean_text(str(raw.get("url") or source_url)),
        })
    return items


def parse_html_matches(html_text, source_url, default_league):
    items = []
    seen_keys = set()
    soup = BeautifulSoup(html_text, "html.parser")

    for tr in soup.select("table tr"):
        cells = [clean_text(td.get_text(" ", strip=True)) for td in tr.select("td")]
        if len(cells) < 2:
            continue
        joined = " ".join(cells)
        home, away = None, None
        for cell in cells:
            h, a = parse_teams_from_line(cell)
            if h and a:
                home, away = h, a
                break
        if not home or not away:
            home, away = parse_teams_from_line(joined)
        if not home or not away:
            continue
        time_match = re.search(r"\b\d{4}-\d{2}-\d{2}(?:\s+\d{1,2}:\d{2})?\b|\b\d{1,2}:\d{2}\b", joined)
        start_time = time_match.group(0) if time_match else ""
        key = hashlib.md5(f"{source_url}|{home}|{away}|{start_time}".lower().encode("utf-8")).hexdigest()
        if key not in seen_keys:
            seen_keys.add(key)
            items.append({
                "key": key,
                "league": default_league,
                "home": home,
                "away": away,
                "start_time": start_time,
                "url": source_url,
            })

    if not items:
        current_day = ""
        for el in soup.select("h1, h2, h3, h4, li, tr, div, p"):
            txt = clean_text(el.get_text(" ", strip=True))
            if not txt or len(txt) > 140:
                continue
            if re.search(r"\b(måndag|tisdag|onsdag|torsdag|fredag|lördag|söndag)\s+\d{1,2}\s+[a-zåäö]+\b", txt, re.I):
                current_day = txt
                continue

            h, a = parse_teams_from_line(txt)
            if not (h and a):
                clubs_found = []
                for c in ALL_CLUBS:
                    if re.search(rf"\b{re.escape(c)}\b", txt, re.I) and c not in clubs_found:
                        clubs_found.append(c)
                if len(clubs_found) >= 2:
                    h, a = clubs_found[0], clubs_found[1]

            if h and a and h != a:
                time_match = re.search(r"\b\d{1,2}:\d{2}\b", txt)
                clock = time_match.group(0) if time_match else ""
                start_time = f"{current_day} {clock}".strip() if current_day else clock
                key = hashlib.md5(f"{source_url}|{h}|{a}|{start_time}".lower().encode("utf-8")).hexdigest()
                if key not in seen_keys:
                    seen_keys.add(key)
                    items.append({
                        "key": key,
                        "league": default_league,
                        "home": h,
                        "away": a,
                        "start_time": start_time,
                        "url": source_url,
                    })

    return items


def fetch_matches():
    sources = get_schedule_sources()
    matches = []
    headers = {"User-Agent": "Mozilla/5.0"}

    for src in sources:
        url = src["url"]
        league = src["league"]
        try:
            r = requests.get(url, headers=headers, timeout=20)
            r.raise_for_status()
            content_type = r.headers.get("Content-Type", "").lower()
            if "application/json" in content_type:
                found = parse_json_matches(r.json(), url, league)
            else:
                try:
                    found = parse_json_matches(r.json(), url, league)
                except ValueError:
                    found = parse_html_matches(r.text, url, league)
            print(f"Hämtade {len(found)} matchrader från {url}")
            matches.extend(found)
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
    matches = fetch_matches()

    candidates = []
    for m in matches:
        if m["key"] in seen_set:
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
