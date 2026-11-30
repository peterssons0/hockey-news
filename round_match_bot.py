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
from bs4 import BeautifulSoup

try:
    from swehockey import swehockey_scraper as sh_scraper
except Exception:
    sh_scraper = None

MATCH_WEBHOOK_URL = (
    os.environ.get("DISCORD_MATCH_WEBHOOK_URL")
    or os.environ.get("DISCORD_NEWS_WEBHOOK_URL")
)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
SEEN_MATCHES_FILE = "seen_round_matches.json"

SHL_SEASON_ID = 20961
SHL_SCHEDULE_URL = f"https://stats.swehockey.se/ScheduleAndResults/Schedule/{SHL_SEASON_ID}"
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


def split_game_teams(game_str):
    for sep in [" - ", " – ", " vs "]:
        if sep in game_str:
            parts = game_str.split(sep, 1)
            home = clean_text(parts[0])
            away = clean_text(parts[1])
            if (
                2 <= len(home) <= 40
                and 2 <= len(away) <= 40
                and home.lower() != away.lower()
                and not re.search(r"\d{4}-\d{2}-\d{2}", home + away)
                and not re.search(r"\d+\s*-\s*\d+", home + away)
            ):
                return home, away
    return None, None


def extract_date_part(date_str):
    m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", date_str or "")
    return m.group(1) if m else ""


def build_sort_dt(date_str, time_str):
    date_part = extract_date_part(date_str)
    if not date_part:
        return "9999-12-31 23:59"
    t_match = re.search(r"\b(\d{1,2}):(\d{2})\b", time_str or "")
    if t_match:
        hh = int(t_match.group(1))
        mm = int(t_match.group(2))
        return f"{date_part} {hh:02d}:{mm:02d}"
    return f"{date_part} 23:59"


def add_match_if_upcoming(matches, home, away, date_str, time_str, result_str, now_str):
    if re.search(r"\d+\s*-\s*\d+", result_str or ""):
        return
    home = clean_text(home)
    away = clean_text(away)
    if not home or not away or home.lower() == away.lower():
        return

    match_date = extract_date_part(date_str)
    if not match_date:
        return

    sort_dt = build_sort_dt(match_date, time_str)
    if sort_dt < now_str:
        return

    key = hashlib.md5(
        f"{LEAGUE_NAME}|{home}|{away}|{sort_dt}".lower().encode("utf-8")
    ).hexdigest()

    if any(m["key"] == key for m in matches):
        return

    matches.append({
        "key": key,
        "league": LEAGUE_NAME,
        "home": home,
        "away": away,
        "match_date": match_date,
        "start_time": sort_dt,
        "sort_dt": sort_dt,
    })


def fetch_from_scraper_module(matches, now_str):
    if sh_scraper is None:
        return False

    get_games = getattr(sh_scraper, "getGames", None) or getattr(sh_scraper, "get_games", None)
    clean_games = getattr(sh_scraper, "cleanGames", None) or getattr(sh_scraper, "clean_games", None)
    if not callable(get_games):
        return False

    try:
        df = get_games([SHL_SEASON_ID])
    except TypeError:
        df = get_games(SHL_SEASON_ID)

    if callable(clean_games):
        try:
            df = clean_games(df)
        except Exception:
            pass

    if df is None or getattr(df, "empty", True):
        return False

    for _, row in df.iterrows():
        date_val = clean_text(row.get("Date", "") or row.get("date", ""))
        time_val = clean_text(row.get("Time", "") or row.get("time", ""))
        result_val = clean_text(row.get("Result", "") or row.get("result", ""))

        home = clean_text(row.get("Home", "") or row.get("home", "") or row.get("HomeTeam", ""))
        away = clean_text(row.get("Away", "") or row.get("away", "") or row.get("AwayTeam", ""))

        if not home or not away:
            game_val = clean_text(row.get("Game", "") or row.get("game", "") or row.get("Match", ""))
            home, away = split_game_teams(game_val)

        add_match_if_upcoming(matches, home, away, date_val, time_val, result_val, now_str)

    return len(matches) > 0


def fetch_from_swehockey_html(matches, now_str):
    headers = {"User-Agent": "Mozilla/5.0"}
    r = requests.get(SHL_SCHEDULE_URL, headers=headers, timeout=20)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")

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
            elif (
                not game_val
                and (" - " in c or " – " in c or " vs " in c)
                and not re.match(r"^\d+\s*-\s*\d+", c)
            ):
                game_val = c
            elif re.match(r"^\d+\s*-\s*\d+", c):
                result_val = c

        if not game_val:
            continue
        home, away = split_game_teams(game_val)
        add_match_if_upcoming(matches, home, away, date_val, time_val, result_val, now_str)


def fetch_shl_matches():
    matches = []
    now_str = now_stockholm().strftime("%Y-%m-%d %H:%M")

    used_scraper = False
    try:
        used_scraper = fetch_from_scraper_module(matches, now_str)
    except Exception as exc:
        print(f"swehockey-scraper föll tillbaka till direkt hämtning: {exc}")

    try:
        if not used_scraper:
            fetch_from_swehockey_html(matches, now_str)

        matches.sort(key=lambda m: m["sort_dt"])
        source_label = "swehockey-scraper" if used_scraper else SHL_SCHEDULE_URL
        print(f"Hämtade {len(matches)} kommande SHL-matcher via {source_label}.")
    except Exception as exc:
        print(f"Kunde inte hämta SHL-matcher: {exc}")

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
