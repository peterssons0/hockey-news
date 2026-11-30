import os
import re
import html
import json
import time
import hashlib
from datetime import datetime
from zoneinfo import ZoneInfo
import requests
import feedparser
from swehockey.swehockey_scraper import SwehockeyScraper

MATCH_WEBHOOK_URL = (
    os.environ.get("DISCORD_MATCH_WEBHOOK_URL")
    or os.environ.get("DISCORD_NEWS_WEBHOOK_URL")
)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
SEEN_MATCHES_FILE = "seen_round_matches.json"

SHL_SEASON_ID = 20961
LEAGUE_NAME = "SHL"
STOCKHOLM_TZ = ZoneInfo("Europe/Stockholm")

RSS_FEEDS = [
    {"source": "Hockeysverige", "url": "https://hockeysverige.se/feed/"},
    {"source": "Expressen Hockey", "url": "https://feeds.expressen.se/sport/hockey/"},
]

PROFILE_CLUBS = [
    "skellefteå", "frölunda", "färjestad", "luleå", "brynäs",
    "djurgården", "hv71", "leksand", "rögl", "växjö", "linköping",
    "malmö", "timrå", "örebro", "björklöven"
]


def now_stockholm():
    return datetime.now(STOCKHOLM_TZ)


def today_str():
    return now_stockholm().strftime("%Y-%m-%d")


def clean_text(raw):
    txt = html.unescape(re.sub(r"<[^>]+>", " ", str(raw or "")))
    txt = re.sub(r"\s*The post\s+.*?\s+appeared first on\s+.*$", "", txt, flags=re.I)
    txt = re.sub(r"\.\.\.+", "…", txt)
    return re.sub(r"\s+", " ", txt).strip()


def load_seen_matches():
    if os.path.exists(SEEN_MATCHES_FILE):
        with open(SEEN_MATCHES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return {
                "matches": list(dict.fromkeys(data.get("matches", []))),
                "rounds_posted": list(dict.fromkeys(data.get("rounds_posted", []))),
                "updated": data.get("updated", today_str()),
            }
    return {"matches": [], "rounds_posted": [], "updated": today_str()}


def save_seen_matches(state):
    payload = {
        "matches": state["matches"][-300:],
        "rounds_posted": state.get("rounds_posted", [])[-60:],
        "updated": today_str(),
    }
    with open(SEEN_MATCHES_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


def fetch_shl_matches():
    matches = []
    now_str = now_stockholm().strftime("%Y-%m-%d %H:%M")

    try:
        scraper = SwehockeyScraper()
        df = scraper.getGames(SHL_SEASON_ID)
        df = scraper.cleanGames(df)

        for _, row in df.iterrows():
            date_val = clean_text(row.get("Date", ""))
            time_val = clean_text(row.get("Time", ""))
            home = clean_text(row.get("Home", ""))
            away = clean_text(row.get("Away", ""))
            result = clean_text(row.get("Result", ""))

            # Hoppa över redan spelade matcher
            if re.search(r"\d+\s*-\s*\d+", result):
                continue

            if not date_val or not home or not away:
                continue

            clock = time_val if re.match(r"^\d{1,2}:\d{2}$", time_val) else "19:00"
            sort_dt = f"{date_val} {clock.zfill(5)}"

            if sort_dt < now_str:
                continue

            key = hashlib.md5(
                f"{LEAGUE_NAME}|{home}|{away}|{sort_dt}".lower().encode("utf-8")
            ).hexdigest()

            matches.append({
                "key": key,
                "league": LEAGUE_NAME,
                "home": home,
                "away": away,
                "match_date": date_val,
                "start_time": sort_dt,
                "sort_dt": sort_dt,
            })

        matches.sort(key=lambda m: m["sort_dt"])
        print(f"Hämtade {len(matches)} kommande SHL-matcher via swehockey-scraper.")
    except Exception as exc:
        print(f"Fel vid hämtning från swehockey-scraper: {exc}")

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


def team_search_terms(team_name):
    cleaned = re.sub(
        r"\b(hc|if|ik|sk|hk|hf|bk|vikings|lakers|hockey)\b",
        "",
        team_name.lower(),
    ).strip()
    if not cleaned:
        return [team_name.lower()]
    terms = {cleaned}
    parts = [p for p in re.split(r"[\s/]+", cleaned) if len(p) >= 4 or p == "aik"]
    terms.update(parts)
    return list(terms)


def article_mentions_team(article_text, team_name):
    for term in team_search_terms(team_name):
        if re.search(rf"(?<!\w){re.escape(term)}(?!\w)", article_text):
            return True
    return False


def find_matching_quotes(home, away, articles):
    quotes = []
    for art in articles:
        text = art["combined_l"]
        if article_mentions_team(text, home) or article_mentions_team(text, away):
            quotes.append(f"[{art['source']}] {art['title']}: {art['summary']}")
            if len(quotes) >= 3:
                break
    return quotes


def score_interesting_match(match, articles):
    home_hits = sum(1 for a in articles if article_mentions_team(a["combined_l"], match["home"]))
    away_hits = sum(1 for a in articles if article_mentions_team(a["combined_l"], match["away"]))
    buzz_score = min(home_hits, 4) + min(away_hits, 4)
    both_active = 3 if (home_hits > 0 and away_hits > 0) else 0

    match_teams_l = f"{match['home']} {match['away']}".lower()
    profile_hits = sum(1 for kw in PROFILE_CLUBS if kw in match_teams_l)

    return buzz_score + both_active + profile_hits


def build_fallback_text(match, quotes):
    top_line = f"{match['home']} tar emot {match['away']} i SHL ({match['start_time']}). 🏒"
    if quotes:
        first_quote = quotes[0].split("]: ", 1)[-1]
        return (
            f"{top_line} Inför nedsläpp snackas det bland annat om detta: {first_quote} "
            f"Räkna med bra tryck direkt från första tekning."
        )
    return (
        f"{top_line} En spännande omgångsmatch där tempot i mittzon och spelet i numerärt "
        f"överläge lär fälla avgörandet."
    )


def generate_match_reflection(match, quotes):
    fallback = build_fallback_text(match, quotes)

    if not GEMINI_API_KEY:
        print("Varning: GEMINI_API_KEY saknas, använder fallback.")
        return fallback

    quotes_block = (
        "\n".join(quotes)
        if quotes
        else "Inga specifika artiklar eller citat för dessa lag hittades i RSS-flödena."
    )

    prompt = (
        "Skriv en skarp, levande och engagerande inför-matchen-analys på svenska för en hockeychatt på Discord. "
        "Skriv utan rubrik och utan länk i 5–7 meningar uppdelat på 1–2 korta stycken med naturlig snacketon och glimt i ögat. "
        "Använd 1–2 sparsamma, passande emojis (inte överdrivet). "
        "Använd EXAKT liga SHL och EXAKT lagen i matchen nedan – byt aldrig liga eller motståndare. "
        "Håll dig strikt till fakta och citat som faktiskt finns i underlaget nedan; hitta inte på resultat, skador, övergångar eller andra matcher.\n\n"
        f"Liga: {match['league']}\n"
        f"Match: {match['home']} mot {match['away']}\n"
        f"Tid: {match['start_time']}\n\n"
        f"Aktuellt underlag från flöden:\n{quotes_block}"
    )

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
    )
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    retry_delays = [2, 4]

    for attempt, delay in enumerate([0] + retry_delays):
        if delay:
            time.sleep(delay)
        try:
            r = requests.post(url, json=payload, timeout=20)
            if r.status_code in (429, 503):
                print(f"Gemini HTTP {r.status_code} (försök {attempt + 1})")
                continue
            if not r.ok:
                print(f"Gemini HTTP {r.status_code}: {r.text[:300]}")
                return fallback
            data = r.json()
            text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            text = re.sub(r"^\*\*.*?\*\*\s*\n+", "", text)
            text = re.sub(r"https?://\S+", "", text).strip()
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
    rounds_posted_set = set(state.get("rounds_posted", []))

    matches = fetch_shl_matches()
    unseen = [m for m in matches if m["key"] not in seen_set]
    if not unseen:
        print("Ingen ny SHL-match att posta just nu.")
        return

    # Välj den allra närmaste kommande matchdagen
    nearest_date = unseen[0]["match_date"]
    if nearest_date in rounds_posted_set:
        print(f"Match för SHL-omgången {nearest_date} är redan postad.")
        return

    round_candidates = [m for m in unseen if m["match_date"] == nearest_date]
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
    state["rounds_posted"].append(nearest_date)
    save_seen_matches(state)
    print(f"Postade omgångens SHL-match ({best_match['start_time']}): {best_match['home']} mot {best_match['away']}")


if __name__ == "__main__":
    run()
