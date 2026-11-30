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

BIG_CLUB_KEYWORDS = [
    "skellefteå", "frölunda", "färjestad", "luleå", "brynäs",
    "djurgården", "aik", "hv71", "leksand", "rögl", "växjö", "linköping"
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


def extract_date_part(date_str):
    m = re.search(r"(\d{4}-\d{2}-\d{2})", date_str or "")
    return m.group(1) if m else ""


def build_sort_dt(date_str, time_str):
    date_part = extract_date_part(date_str)
    if not date_part:
        return "9999-12-31 23:59"
    t_match = re.search(r"(\d{1,2}):(\d{2})", time_str or "")
    if t_match:
        hh = int(t_match.group(1))
        mm = int(t_match.group(2))
        return f"{date_part} {hh:02d}:{mm:02d}"
    return f"{date_part} 23:59"


def is_upcoming_match(date_str, result_str):
    if re.search(r"\d+\s*-\s*\d+", result_str or ""):
        return False
    date_part = extract_date_part(date_str)
    if date_part:
        return date_part >= today_str()
    return True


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
                    d_m = re.search(r"\b\d{4}-\d{2}-\d{2}\b", c)
                    if d_m and not date_val:
                        date_val = d_m.group(0)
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

                match_date = extract_date_part(date_val)
                start_time = f"{match_date} {time_val}".strip() if match_date else time_val
                sort_dt = build_sort_dt(date_val, time_val)
                key = hashlib.md5(f"{item['league']}|{home}|{away}|{sort_dt}".lower().encode("utf-8")).hexdigest()

                matches.append({
                    "key": key,
                    "league": item["league"],
                    "home": home,
                    "away": away,
                    "match_date": match_date,
                    "start_time": start_time,
                    "sort_dt": sort_dt,
                    "url": url,
                })
                found_count += 1

            print(f"Hämtade {found_count} kommande matcher från {url}")
        except Exception as exc:
            print(f"Kunde inte hämta schema från {url}: {exc}")

    return matches


def load_recent_articles():
    articles = []
    for feed_info in RSS_FEEDS:
        try:
            feed = feedparser.parse(feed_info["url"])
        except Exception:
            continue
        for entry in feed.entries[:35]:
            title = clean_text(entry.get("title", ""))
            summary = clean_text(entry.get("summary", ""))
            if title or summary:
                articles.append({
                    "source": feed_info["source"],
                    "title": title,
                    "summary": summary,
                    "combined_l": f"{title} {summary}".lower(),
                })
    return articles


def team_short_tokens(team_name):
    cleaned = re.sub(r"\b(hc|if|ik|sk|hk|hf|bk|vikings|lakers)\b", "", team_name.lower())
    cleaned = re.sub(r"\baik\b", "aik", cleaned)
    parts = [p.strip() for p in re.split(r"[\s/]+", cleaned) if len(p.strip()) >= 3 or p.strip() == "aik"]
    return parts or [team_name.lower()]


def find_matching_quotes(home, away, articles):
    home_tokens = team_short_tokens(home)
    away_tokens = team_short_tokens(away)
    quotes = []

    for art in articles:
        text = art["combined_l"]
        hit_home = any(tok in text for tok in home_tokens)
        hit_away = any(tok in text for tok in away_tokens)
        if hit_home or hit_away:
            quotes.append(f"[{art['source']}] {art['title']}: {art['summary']}")
            if len(quotes) >= 4:
                break
    return quotes


def score_interesting_match(match, articles):
    home_tokens = team_short_tokens(match["home"])
    away_tokens = team_short_tokens(match["away"])

    home_hits = sum(1 for a in articles if any(t in a["combined_l"] for t in home_tokens))
    away_hits = sum(1 for a in articles if any(t in a["combined_l"] for t in away_tokens))
    buzz_score = min(home_hits, 4) + min(away_hits, 4)

    both_active = 3 if (home_hits > 0 and away_hits > 0) else 0
    big_club_hits = sum(
        1 for kw in BIG_CLUB_KEYWORDS
        if kw in match["home"].lower() or kw in match["away"].lower()
    )
    league_bonus = 2 if match["league"] == "SHL" else 1

    return buzz_score + both_active + big_club_hits + league_bonus


def build_fallback_text(match, quotes):
    when = match["start_time"] or match["match_date"] or "kommande omgång"
    top_line = f"{match['home']} tar emot {match['away']} i {match['league']} ({when})."
    if quotes:
        first_quote = quotes[0].split("]: ", 1)[-1]
        return (
            f"{top_line} Det finns gott om snack kring matchen – bland annat lyfts: {first_quote} "
            f"Räkna med högt tempo från start när lagen kliver ut på isen."
        )
    return (
        f"{top_line} Två lag som behöver sätta matchplanen direkt från nedsläpp, där special teams "
        f"och kampen om mittzonen kan avgöra hur jämnt det blir över sextio minuter."
    )


def generate_match_reflection(match, quotes):
    fallback_body = build_fallback_text(match, quotes)
    fallback = f"{fallback_body}\n{match['url']}" if match["url"] else fallback_body

    if not GEMINI_API_KEY:
        print("Varning: GEMINI_API_KEY saknas, använder fallback.")
        return fallback

    quotes_block = "\n".join(quotes) if quotes else "Inga specifika försnackscitat eller artiklar hittades i RSS-flödena."

    prompt = (
        "Skriv en skarp, levande och engagerande inför-matchen-analys på svenska för en hockeychatt på Discord. "
        "Skriv utan rubrik och utan länk i 5–7 meningar uppdelat på 1–2 korta stycken med naturlig snacketon och glimt i ögat. "
        "Förklara varför just den här matchen sticker ut i omgången, vad som står på spel och vilka matchbilder/nycklar som avgör. "
        "Väv bara in fakta eller citat som faktiskt finns i underlaget nedan – hitta inte på något.\n\n"
        f"Liga: {match['league']}\n"
        f"Match: {match['home']} vs {match['away']}\n"
        f"Tid: {match['start_time'] or 'Ej angiven'}\n\n"
        f"Aktuellt underlag från flöden:\n{quotes_block}"
    )

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-3.8-flash:generateContent?key={GEMINI_API_KEY}"
    )
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    retry_delays = [3, 7, 15]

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

    unseen = [m for m in matches if m["key"] not in seen_set]
    if not unseen:
        print("Ingen ny match att posta för omgången just nu.")
        return

    dated = [m["match_date"] for m in unseen if m.get("match_date")]
    if dated:
        next_round_date = min(dated)
        round_candidates = [m for m in unseen if m.get("match_date") == next_round_date]
    else:
        round_candidates = unseen

    articles = load_recent_articles()
    ranked = sorted(
        round_candidates,
        key=lambda m: (-score_interesting_match(m, articles), m["sort_dt"]),
    )
    best_match = ranked[0]

    quotes = find_matching_quotes(best_match["home"], best_match["away"], articles)
    msg = generate_match_reflection(best_match, quotes)
    post_to_channel(msg)

    state["matches"].append(best_match["key"])
    save_seen_matches(state)
    print(f"Postade mest intressanta match i nästa omgång ({best_match['match_date']}): {best_match['home']} vs {best_match['away']}")


if __name__ == "__main__":
    run()
