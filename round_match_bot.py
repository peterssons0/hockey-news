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
SHL_SCORING_URL = "https://stats.swehockey.se/Players/Statistics/ScoringLeaders/20961"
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

INTERESTING_KEYWORDS = [
    "comeback", "tillbaka", "skada", "skadad", "avstängd", "nyförvärv",
    "värvar", "kedja", "målvakt", "powerplay", "boxplay", "svit",
    "förlustsvit", "vinstsvit", "press", "krav", "säger", "utspel",
    "tränare", "lämnar", "sparkas", "kapten", "måltorka", "petad", "form"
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


def short_team_name(team_name):
    if not team_name:
        return ""
    if "djurgården" in team_name.lower():
        return "Djurgården"
    cleaned = re.sub(
        r"\b(if|hc|ik|sk|hk|hf|bk|hockey)\b",
        "",
        team_name,
        flags=re.I,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or team_name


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
    if "djurgården" in cleaned:
        return ["djurgården", "djurgårdens", "dif"]
    if "björklöven" in cleaned:
        return ["björklöven", "löven"]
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
            for tr in table.select("tr"):
                row_cells = [
                    clean_text(cell.get_text(" ", strip=True))
                    for cell in tr.select("th, td")
                ]
                if len(row_cells) < 6:
                    continue

                team_idx = None
                for idx, c in enumerate(row_cells[:4]):
                    if re.search(r"[A-Za-zÅÄÖåäö]{3,}", c) and c.lower() not in ("team", "lag", "club"):
                        team_idx = idx
                        break

                if team_idx is None:
                    continue

                team_val = row_cells[team_idx]
                rank_val = row_cells[0] if re.match(r"^\d+$", row_cells[0]) else ""
                after_team = row_cells[team_idx + 1:]

                goals_ratio = next((c for c in after_team if re.match(r"^\d+\s*:\s*\d+$", c)), "")
                ints = [c for c in after_team if re.match(r"^[+-]?\d+$", c)]

                gp_val = ints[0] if len(ints) >= 1 else ""
                pts_val = ints[-1] if len(ints) >= 2 else ""

                stats_by_row.append({
                    "team": team_val,
                    "rank": rank_val,
                    "gp": gp_val,
                    "pts": pts_val,
                    "goals": goals_ratio.replace(" ", ""),
                    "raw_cells": row_cells,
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
            if row["goals"]:
                parts.append(f"mål {row['goals']}")
            if parts:
                return ", ".join(parts)
            return f"tabellrad: {' | '.join(row['raw_cells'])}"
    return "ingen tabellrad hittad"


def fetch_scoring_leaders():
    players = []
    headers = {"User-Agent": "Mozilla/5.0"}

    try:
        r = requests.get(SHL_SCORING_URL, headers=headers, timeout=20)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")

        for tr in soup.select("table tr"):
            cells = [clean_text(td.get_text(" ", strip=True)) for td in tr.select("td")]
            if len(cells) < 6:
                continue
            if not re.match(r"^\d+$", cells[0]):
                continue

            name_val = cells[1]
            team_val = cells[2]
            nums = [c for c in cells[3:] if re.match(r"^\d+$", c)]
            # Typisk ordning i Swehockey scoring leaders: GP, G, A, TP
            if len(nums) >= 4 and len(name_val) >= 4:
                players.append({
                    "name": name_val,
                    "team": team_val,
                    "gp": nums[0],
                    "g": nums[1],
                    "a": nums[2],
                    "tp": nums[3],
                })
    except Exception as exc:
        print(f"Kunde inte hämta poängliga: {exc}")

    return players


def format_player_name(raw_name):
    # Swehockey listar ofta "Efternamn, Förnamn"
    if "," in raw_name:
        parts = [p.strip() for p in raw_name.split(",", 1)]
        if len(parts) == 2 and parts[0] and parts[1]:
            return f"{parts[1]} {parts[0]}"
    return raw_name


def find_team_top_players(team_name, players, limit=2):
    team_players = [
        p for p in players
        if text_mentions_team(p["team"], team_name) or text_mentions_team(team_name, p["team"])
    ]
    out = []
    for p in team_players[:limit]:
        nice_name = format_player_name(p["name"])
        out.append(f"{nice_name} ({p['tp']} p: {p['g']}+{p['a']} på {p['gp']} matcher)")
    return out


def load_recent_articles():
    articles = []
    for feed_info in RSS_FEEDS:
        try:
            feed = feedparser.parse(feed_info["url"])
        except Exception:
            continue
        for entry in feed.entries[:55]:
            title = clean_text(entry.get("title", ""))
            summary = clean_text(entry.get("summary", ""))
            if "✓" in summary or "✓" in title:
                continue
            if title or summary:
                combined = f"{title} {summary}".lower()
                kw_hits = sum(1 for kw in INTERESTING_KEYWORDS if kw in combined)
                articles.append({
                    "source": feed_info["source"],
                    "title": title,
                    "summary": summary[:320],
                    "combined_l": combined,
                    "kw_hits": kw_hits,
                })
    return articles


def find_matching_quotes(home, away, articles):
    matched = []
    for art in articles:
        text = art["combined_l"]
        if text_mentions_team(text, home) or text_mentions_team(text, away):
            matched.append(art)

    matched.sort(key=lambda a: (-a["kw_hits"], -len(a["summary"])))
    return [
        {
            "source": a["source"],
            "title": a["title"],
            "summary": a["summary"],
        }
        for a in matched[:4]
    ]


def score_interesting_match(match, articles):
    home_arts = [a for a in articles if text_mentions_team(a["combined_l"], match["home"])]
    away_arts = [a for a in articles if text_mentions_team(a["combined_l"], match["away"])]

    buzz_score = min(len(home_arts), 4) + min(len(away_arts), 4)
    both_active = 3 if (home_arts and away_arts) else 0
    detail_bonus = min(
        sum(a["kw_hits"] for a in home_arts[:3]) + sum(a["kw_hits"] for a in away_arts[:3]),
        6,
    )

    match_teams_l = f"{match['home']} {match['away']}".lower()
    profile_hits = sum(1 for kw in PROFILE_CLUBS if kw in match_teams_l)

    return buzz_score + both_active + detail_bonus + profile_hits


def clean_article_snippet(summary, title):
    text = clean_text(summary or title)
    text = re.sub(r'^[^:"]{2,35}:\s*"[^"]+"\s*:\s*', "", text)
    text = re.sub(r"^[^:]{2,30}:\s*", "", text)
    return text.strip()


def build_fallback_text(match, quotes, home_stat, away_stat, home_leaders, away_leaders):
    home_short = short_team_name(match["home"])
    away_short = short_team_name(match["away"])

    lines = [
        f"**Omgångens match: {home_short} – {away_short} ({match['start_time']})** 🏒",
        "",
        "**Läget i tabellen & formen**",
        (
            f"Det är laddat för en viktig värdemätare när {home_short} ({home_stat}) tar emot "
            f"{away_short} ({away_stat}) i SHL. Med de förutsättningarna i ryggen finns det noll "
            f"utrymme att spara på krutet – det lag som sätter tempot och vinner kampen framför "
            f"båda målen tidigt kommer ha ett rejält grepp om poängen."
        ),
    ]

    player_bits = []
    if home_leaders:
        player_bits.append(f"I {home_short} bär {home_leaders[0]} ett tungt offensivt lass")
    if away_leaders:
        player_bits.append(f"medan {away_short} lutar sig mycket mot {away_leaders[0]}")

    if player_bits or quotes:
        lines.extend(["", "**Formspelare & vilka som behöver steppa upp**"])
        body_parts = []
        if player_bits:
            body_parts.append(
                ", ".join(player_bits)
                + ". När poängkungarna ligger under hård punktmarkering krävs det att breddspelarna "
                + "kliver fram i de avgörande bytena."
            )
        if quotes:
            snip = clean_article_snippet(quotes[0]["summary"], quotes[0]["title"])
            body_parts.append(
                f"Dessutom sätter det här fart på snacket inför nedsläpp: {snip}"
            )
        lines.append(" ".join(body_parts))

    lines.extend([
        "",
        "**Matchen i matchen**",
        (
            f"Frågan är om {home_short}s spets lyckas bryta igenom {away_short}s defensiv i spel "
            f"fem mot fem, eller om matchen tippar över när utvisningarna börjar dugga tätt. "
            f"Får något av lagen träff i sitt första powerplay kan hela matchbilden vända på några minuter."
        ),
    ])
    return "\n".join(lines)


def generate_match_reflection(match, quotes, home_stat, away_stat, home_leaders, away_leaders):
    fallback = build_fallback_text(match, quotes, home_stat, away_stat, home_leaders, away_leaders)

    if not GEMINI_API_KEY:
        print("Varning: GEMINI_API_KEY saknas, använder fallback.")
        return fallback

    home_short = short_team_name(match["home"])
    away_short = short_team_name(match["away"])

    quotes_block = (
        "\n".join(f"- ({q['source']}) {q['title']}: {q['summary']}" for q in quotes)
        if quotes
        else "Inga specifika nyheter eller citat för dessa lag hittades i RSS-flödena."
    )

    leaders_home_str = ", ".join(home_leaders) if home_leaders else "Inga hämtade"
    leaders_away_str = ", ".join(away_leaders) if away_leaders else "Inga hämtade"

    prompt = (
        "Skriv en levande, engagerande och välskriven inför-matchen-analys på svenska för en hockeychatt på Discord. "
        "Skriv som en skarp hockeypolare som snackar med flyt, spets och glimt i ögat – undvik tråkiga klyschor. "
        "Använd korta lagnamn i löptexten (t.ex. Björklöven och Djurgården) och skriv ut matchtid och SHL. "
        "Börja med en kort fetstilt rubrik (`**...**`) och använd sedan 3 delrubriker i fetstil: "
        "**Läget i tabellen & formen**, **Formspelare & vilka som behöver steppa upp** och **Matchen i matchen**. "
        "Under varje delrubrik skriver du 3–4 flytande meningar (totalt cirka 200–260 ord). "
        "Lyft in lagens poängledare, nyhetsläget/comebacker och resonera kring vilka nyckelspelare eller lagdelar som måste steppa upp "
        "baserat på siffrorna och nyhetsunderlaget nedan. Använd 1–2 sparsamma emojis och inga länkar. "
        "Håll dig strikt till fakta, namn och siffror som faktiskt finns i underlaget nedan – hitta inte på skador eller statistik.\n\n"
        f"Match: {home_short} mot {away_short} ({match['start_time']})\n"
        f"Tabell {home_short}: {home_stat}\n"
        f"Tabell {away_short}: {away_stat}\n"
        f"Poängledare {home_short}: {leaders_home_str}\n"
        f"Poängledare {away_short}: {leaders_away_str}\n\n"
        f"Underlag från nyhetsflöden:\n{quotes_block}"
    )

    models_to_try = [
        "gemini-3.8-flash",
        "gemini-2.5-flash-lite",
        "gemini-2.0-flash",
    ]
    payload = {"contents": [{"parts": [{"text": prompt}]}]}

    for model_name in models_to_try:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model_name}:generateContent?key={GEMINI_API_KEY}"
        )
        for attempt in range(2):
            if attempt > 0:
                time.sleep(3)
            try:
                r = requests.post(url, json=payload, timeout=30)
                if r.status_code in (429, 503):
                    print(f"{model_name} HTTP {r.status_code} (försök {attempt + 1})")
                    continue
                if not r.ok:
                    print(f"{model_name} HTTP {r.status_code}")
                    break
                data = r.json()
                text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                text = re.sub(r"https?://\S+", "", text).strip()
                print(f"Genererade text med {model_name}.")
                return text
            except Exception as exc:
                print(f"{model_name}-fel (försök {attempt + 1}): {exc}")

    print("Alla Gemini-försök misslyckades, använder fallback.")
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
    scoring_players = fetch_scoring_leaders()

    ranked = sorted(
        round_candidates,
        key=lambda m: (-score_interesting_match(m, articles), m["sort_dt"]),
    )
    best_match = ranked[0]

    home_stat = find_team_stat(best_match["home"], standings_rows)
    away_stat = find_team_stat(best_match["away"], standings_rows)
    home_leaders = find_team_top_players(best_match["home"], scoring_players, limit=2)
    away_leaders = find_team_top_players(best_match["away"], scoring_players, limit=2)

    print(f"Statistik {best_match['home']}: {home_stat} | Topp: {home_leaders}")
    print(f"Statistik {best_match['away']}: {away_stat} | Topp: {away_leaders}")

    quotes = find_matching_quotes(best_match["home"], best_match["away"], articles)

    msg = generate_match_reflection(
        best_match, quotes, home_stat, away_stat, home_leaders, away_leaders
    )
    post_to_channel(msg)

    state["matches"].append(best_match["key"])
    state["rounds_posted"].append(nearest_date)
    save_seen_matches(state)
    print(f"Postade omgångens SHL-match ({best_match['start_time']}): {best_match['home']} mot {best_match['away']}")


if __name__ == "__main__":
    run()
