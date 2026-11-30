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

MATCH_WEBHOOK_URL = (
    os.environ.get("DISCORD_MATCH_WEBHOOK_URL")
    or os.environ.get("DISCORD_NEWS_WEBHOOK_URL")
)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
SEEN_MATCHES_FILE = "seen_round_matches.json"

SHL_SCHEDULE_URL = "https://stats.swehockey.se/ScheduleAndResults/Schedule/20961"
SHL_STANDINGS_URL = "https://stats.swehockey.se/ScheduleAndResults/Standings/20961"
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


def text_mentions_team(text, team_name):
    for term in team_search_terms(team_name):
        if re.search(rf"(?<!\w){re.escape(term)}(?!\w)", text.lower()):
            return True
    return False


def fetch_shl_matches():
    matches = []
    now_str = now_stockholm().strftime("%Y-%m-%d %H:%M")
    headers = {"User-Agent": "Mozilla/5.0"}

    try:
        r = requests.get(SHL_SCHEDULE_URL, headers=headers, timeout=20)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")

        current_date = ""
        seen_keys = set()

        for el in soup.select("h2, h3, th, tr"):
            if el.name in ("h2", "h3", "th"):
                txt = clean_text(el.get_text(" ", strip=True))
                d_m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", txt)
                if d_m:
                    current_date = d_m.group(1)
                continue

            row_text = clean_text(el.get_text(" ", strip=True))
            d_m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", row_text)
            if d_m:
                current_date = d_m.group(1)

            cells = [clean_text(td.get_text(" ", strip=True)) for td in el.select("td")]
            if len(cells) < 2 or not current_date:
                continue

            time_val = ""
            game_val = ""
            result_val = ""

            for c in cells:
                if re.match(r"^\d{1,2}:\d{2}$", c) and not time_val:
                    time_val = c
                elif (
                    not game_val
                    and (" - " in c or " – " in c or " vs " in c)
                    and not re.match(r"^\d+\s*-\s*\d+", c)
                ):
                    game_val = c
                elif re.match(r"^\d+\s*-\s*\d+", c):
                    result_val = c

            if not game_val or result_val:
                continue

            home, away = split_game_teams(game_val)
            if not home or not away:
                continue

            clock = time_val.zfill(5) if time_val else "19:00"
            sort_dt = f"{current_date} {clock}"
            if sort_dt < now_str:
                continue

            key = hashlib.md5(
                f"{LEAGUE_NAME}|{home}|{away}|{sort_dt}".lower().encode("utf-8")
            ).hexdigest()

            if key not in seen_keys:
                seen_keys.add(key)
                matches.append({
                    "key": key,
                    "league": LEAGUE_NAME,
                    "home": home,
                    "away": away,
                    "match_date": current_date,
                    "start_time": sort_dt,
                    "sort_dt": sort_dt,
                })

        matches.sort(key=lambda m: m["sort_dt"])
        print(f"Hämtade {len(matches)} kommande SHL-matcher från {SHL_SCHEDULE_URL}.")
    except Exception as exc:
        print(f"Kunde inte hämta SHL-matcher: {exc}")

    return matches


def fetch_team_standings():
    stats_by_row = []
    headers = {"User-Agent": "Mozilla/5.0"}

    try:
        r = requests.get(SHL_STANDINGS_URL, headers=headers, timeout=20)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")

        for table in soup.select("table"):
            header_cells = [
                clean_text(th.get_text(" ", strip=True)).lower()
                for th in table.select("tr th")
            ]

            gp_idx = None
            pts_idx = None
            team_idx = None
            rank_idx = None

            for idx, h in enumerate(header_cells):
                if h in ("#", "pos", "rank", "nr"):
                    rank_idx = idx
                elif h in ("team", "lag", "club", "förening"):
                    team_idx = idx
                elif h in ("gp", "sp", "m", "games", "matcher"):
                    gp_idx = idx
                elif h in ("pts", "p", "poäng", "points"):
                    pts_idx = idx

            for tr in table.select("tr"):
                cells = [clean_text(td.get_text(" ", strip=True)) for td in tr.select("td")]
                if len(cells) < 3:
                    continue

                if team_idx is not None and team_idx < len(cells):
                    team_val = cells[team_idx]
                else:
                    team_val = next(
                        (c for c in cells if re.search(r"[A-Za-zÅÄÖåäö]{2,}", c) and not re.match(r"^\d+:\d+$", c)),
                        "",
                    )

                if not team_val or re.match(r"^\d+$", team_val):
                    continue

                rank_val = (
                    cells[rank_idx]
                    if rank_idx is not None and rank_idx < len(cells) and re.match(r"^\d+$", cells[rank_idx])
                    else (cells[0] if re.match(r"^\d+$", cells[0]) else "")
                )

                gp_val = (
                    cells[gp_idx]
                    if gp_idx is not None and gp_idx < len(cells) and re.match(r"^-?\d+$", cells[gp_idx])
                    else ""
                )

                pts_val = (
                    cells[pts_idx]
                    if pts_idx is not None and pts_idx < len(cells) and re.match(r"^-?\d+$", cells[pts_idx])
                    else ""
                )

                gf_ga = next((c for c in cells if re.match(r"^\d+\s*[-:]\s*\d+$", c)), "")

                stats_by_row.append({
                    "team": team_val,
                    "rank": rank_val,
                    "gp": gp_val,
                    "gf_ga": gf_ga,
                    "pts": pts_val,
                    "raw_cells": cells,
                })
    except Exception as exc:
        print(f"Kunde inte hämta SHL-tabell: {exc}")

    return stats_by_row


def find_team_stat(team_name, standings_rows):
    for row in standings_rows:
        if text_mentions_team(row["team"], team_name) or text_mentions_team(team_name, row["team"]):
            parts = []
            if row["rank"]:
                parts.append(f"plats {row['rank']}")
            if row["pts"]:
                parts.append(f"{row['pts']} poäng")
            if row["gp"]:
                parts.append(f"{row['gp']} matcher")
            if row["gf_ga"]:
                parts.append(f"mål {row['gf_ga'].replace(' ', '')}")
            if parts:
                return ", ".join(parts)
            return f"tabellrad: {' | '.join(row['raw_cells'])}"
    return "ingen tabellrad hittad"


def load_recent_articles():
    articles = []
    for feed_info in RSS_FEEDS:
        try:
            feed = feedparser.parse(feed_info["url"])
        except Exception:
            continue
        for entry in feed.entries[:45]:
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


def find_matching_quotes(home, away, articles):
    quotes = []
    for art in articles:
        text = art["combined_l"]
        if text_mentions_team(text, home) or text_mentions_team(text, away):
            quotes.append({
                "source": art["source"],
                "title": art["title"],
                "summary": art["summary"],
            })
            if len(quotes) >= 5:
                break
    return quotes


def score_interesting_match(match, articles):
    home_hits = sum(1 for a in articles if text_mentions_team(a["combined_l"], match["home"]))
    away_hits = sum(1 for a in articles if text_mentions_team(a["combined_l"], match["away"]))
    buzz_score = min(home_hits, 4) + min(away_hits, 4)
    both_active = 3 if (home_hits > 0 and away_hits > 0) else 0

    match_teams_l = f"{match['home']} {match['away']}".lower()
    profile_hits = sum(1 for kw in PROFILE_CLUBS if kw in match_teams_l)

    return buzz_score + both_active + profile_hits


def clean_article_snippet(summary, title):
    text = clean_text(summary or title)
    # Ta bort klickrubriks-prefix som 'Glädjebeskedet: "Jag siktar på spel": '
    text = re.sub(r'^[^:"]{2,35}:\s*"[^"]+"\s*:\s*', "", text)
    text = re.sub(r"^[^:]{2,30}:\s*", "", text)
    return text.strip()


def build_fallback_text(match, quotes, home_stat, away_stat):
    lines = [
        f"**Omgångens match: {match['home']} – {match['away']} ({match['start_time']})** 🏒",
        "",
        "**Läget i tabellen**",
        (
            f"Det är ingen brist på nerv när {match['home']} ({home_stat}) och {match['away']} "
            f"({away_stat}) drabbar samman i SHL. Båda lagen jagar viktiga kliv i tabellen, och i den "
            f"här typen av matcher känns varje vunnen närkamp och varje poäng extra tungt."
        ),
    ]

    if quotes:
        snippet = clean_article_snippet(quotes[0]["summary"], quotes[0]["title"])
        lines.extend([
            "",
            "**Snack & kuriosa**",
            (
                f"{snippet} Det är klart att sådana besked sätter färg på snacket inför nedsläpp – "
                f"särskilt när tempot skruvas upp direkt från första tekning."
            ),
        ])

    lines.extend([
        "",
        "**Matchen i matchen**",
        (
            f"Här handlar det mycket om {match['home']}s förmåga att sätta press och skapa tryck tidigt "
            f"mot ett {match['away']} som gärna vill styra tempot på sina egna villkor. Håller lagen "
            f"ihop defensiven utan onödiga utvisningar kan det avgöras på små detaljer i special teams "
            f"under slutakten."
        ),
    ])
    return "\n".join(lines)


def generate_match_reflection(match, quotes, home_stat, away_stat):
    fallback = build_fallback_text(match, quotes, home_stat, away_stat)

    if not GEMINI_API_KEY:
        print("Varning: GEMINI_API_KEY saknas, använder fallback.")
        return fallback

    quotes_block = (
        "\n".join(f"- ({q['source']}) {q['title']}: {q['summary']}" for q in quotes)
        if quotes
        else "Inga specifika nyheter eller citat för dessa lag hittades i RSS-flödena."
    )

    prompt = (
        "Skriv en levande, avslappnad och välskriven inför-matchen-text på svenska för en hockeychatt på Discord. "
        "Skriv som en hockeykunnig kompis i chatten med naturligt flyt, värme och glimt i ögat – absolut inte styltigt, "
        "krystat eller som en uppradning av klyschor. "
        "Börja med en kort fetstilt rubrik (`**...**`) med lagnamn och matchtid, och använd sedan 3 korta delrubriker i fetstil: "
        "**Läget i tabellen**, **Snack & kuriosa** och **Matchen i matchen**. "
        "Under varje delrubrik skriver du 3–4 flytande meningar med naturliga övergångar (totalt cirka 170–230 ord). "
        "Använd inte stela fraser som 'Inför nedsläpp kretsar mycket av uppsnacket kring det här' eller 'Den typen av besked brukar ge...'. "
        "Baka istället in nyheterna och siffrorna sömlöst i berättelsen, lyft fram en konkret kamp under **Matchen i matchen** "
        "(till exempel fart/omställningar, målvakts-/boxplay-duell eller presspel) och lägg in en liten skämtsam vinkel där det passar. "
        "Använd 1–2 sparsamma emojis och inga länkar. "
        "Håll dig strikt till fakta och citat som faktiskt finns i underlaget nedan – hitta inte på resultat, citat eller skador.\n\n"
        f"Liga: {match['league']}\n"
        f"Match: {match['home']} mot {match['away']}\n"
        f"Tid: {match['start_time']}\n"
        f"Statistik {match['home']}: {home_stat}\n"
        f"Statistik {match['away']}: {away_stat}\n\n"
        f"Aktuellt nyhets- och intervjuunderlag:\n{quotes_block}"
    )

    models_to_try = ["gemini-3.8-flash", "gemini-2.5-flash"]
    payload = {"contents": [{"parts": [{"text": prompt}]}]}

    for model_name in models_to_try:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model_name}:generateContent?key={GEMINI_API_KEY}"
        )
        for attempt in range(2):
            if attempt > 0:
                time.sleep(2)
            try:
                r = requests.post(url, json=payload, timeout=25)
                if r.status_code in (429, 503):
                    print(f"{model_name} HTTP {r.status_code} (försök {attempt + 1})")
                    continue
                if not r.ok:
                    print(f"{model_name} HTTP {r.status_code}: {r.text[:200]}")
                    break
                data = r.json()
                text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                text = re.sub(r"https?://\S+", "", text).strip()
                print(f"Genererade text med {model_name}.")
                return text
            except Exception as exc:
                print(f"{model_name}-fel (försök {attempt + 1}): {exc}")

    print("Alla Gemini-försök misslyckades, använder förbättrad fallback.")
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
    standings_rows = fetch_team_standings()

    ranked = sorted(
        round_candidates,
        key=lambda m: (-score_interesting_match(m, articles), m["sort_dt"]),
    )
    best_match = ranked[0]

    home_stat = find_team_stat(best_match["home"], standings_rows)
    away_stat = find_team_stat(best_match["away"], standings_rows)
    print(f"Statistik {best_match['home']}: {home_stat}")
    print(f"Statistik {best_match['away']}: {away_stat}")

    quotes = find_matching_quotes(best_match["home"], best_match["away"], articles)

    msg = generate_match_reflection(best_match, quotes, home_stat, away_stat)
    post_to_channel(msg)

    state["matches"].append(best_match["key"])
    state["rounds_posted"].append(nearest_date)
    save_seen_matches(state)
    print(f"Postade omgångens SHL-match ({best_match['start_time']}): {best_match['home']} mot {best_match['away']}")


if __name__ == "__main__":
    run()
