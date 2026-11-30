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
                if len(row_cells) < 7:
                    continue
                if not re.match(r"^\d{1,2}$", row_cells[0]):
                    continue

                team_val = row_cells[1]
                if not team_val or not re.search(r"[A-Za-zÅÄÖåäö]{3,}", team_val):
                    continue

                rank_val = int(row_cells[0])
                after = row_cells[2:]

                # Swehockey standings-kolumner efter laget: GP, W, OTW, OTL, L, G (GF:GA), +/-, Pts
                goals_val = next((c.replace(" ", "") for c in after if re.match(r"^\d+\s*:\s*\d+$", c)), "")
                ints = [int(c) for c in after if re.match(r"^[+-]?\d+$", c)]

                gp_val = ints[0] if len(ints) >= 1 and 1 <= ints[0] <= 60 else None
                pts_val = ints[-1] if len(ints) >= 2 and 0 <= ints[-1] <= 160 else None

                stats_by_row.append({
                    "team": team_val,
                    "rank": rank_val,
                    "gp": gp_val,
                    "pts": pts_val,
                    "goals": goals_val,
                    "raw_cells": row_cells,
                })
    except Exception as exc:
        print(f"Kunde inte hämta SHL-tabell: {exc}")

    return stats_by_row


def get_team_stat_obj(team_name, standings_rows):
    for row in standings_rows:
        if text_mentions_team(row["team"], team_name) or text_mentions_team(team_name, row["team"]):
            parts = [f"plats {row['rank']}"]
            if row["pts"] is not None:
                parts.append(f"{row['pts']} poäng")
            if row["goals"]:
                parts.append(f"målskillnad {row['goals']}")
            return {
                "found": True,
                "rank": row["rank"],
                "pts": row["pts"],
                "goals": row["goals"],
                "summary": ", ".join(parts),
            }
    return {
        "found": False,
        "rank": None,
        "pts": None,
        "goals": "",
        "summary": "ingen tabellrad hittad",
    }


def fetch_scoring_leaders():
    players = []
    headers = {"User-Agent": "Mozilla/5.0"}

    try:
        r = requests.get(SHL_SCORING_URL, headers=headers, timeout=20)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")

        for tr in soup.select("table tr"):
            cells = [clean_text(td.get_text(" ", strip=True)) for td in tr.select("td")]
            if len(cells) < 7 or not re.match(r"^\d+$", cells[0]):
                continue

            name_val = cells[1]
            team_val = cells[2]
            nums = [int(c) for c in cells[3:] if re.match(r"^\d+$", c)]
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

    print(f"Hämtade {len(players)} spelare från poängligan.")
    return players


def format_player_name(raw_name):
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
    team_players.sort(key=lambda p: (-p["tp"], -p["g"], p["gp"]))
    out = []
    for p in team_players[:limit]:
        nice_name = format_player_name(p["name"])
        out.append(f"{nice_name} ({p['tp']} poäng, {p['g']}+{p['a']})")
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
    seen_topics = set()
    for art in articles:
        text = art["combined_l"]
        if text_mentions_team(text, home) or text_mentions_team(text, away):
            topic_sig = re.sub(r"[^a-zåäö\s]", "", art["title"].lower())[:26]
            if topic_sig in seen_topics:
                continue
            seen_topics.add(topic_sig)
            matched.append(art)

    matched.sort(key=lambda a: (-a["kw_hits"], -len(a["summary"])))
    return [
        {
            "source": a["source"],
            "title": a["title"],
            "summary": a["summary"],
        }
        for a in matched[:3]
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


def discover_available_models():
    if not GEMINI_API_KEY:
        return []
    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
    try:
        r = requests.get(url, timeout=15)
        if not r.ok:
            print(f"Kunde inte lista Gemini-modeller: HTTP {r.status_code}")
            return []
        data = r.json()
        available = []
        for m in data.get("models", []):
            methods = m.get("supportedGenerationMethods", [])
            name = m.get("name", "").replace("models/", "")
            if "generateContent" in methods and "flash" in name.lower():
                available.append(name)

        # Prioritera stabila flash-modeller först, sedan preview
        preferred_order = [
            "gemini-2.5-flash",
            "gemini-2.5-flash-lite",
            "gemini-2.0-flash",
            "gemini-3.8-flash",
        ]
        ordered = [m for m in preferred_order if m in available]
        for m in available:
            if m not in ordered:
                ordered.append(m)
        print(f"Tillgängliga Flash-modeller på nyckeln: {ordered[:5]}")
        return ordered[:5]
    except Exception as exc:
        print(f"Fel vid listning av Gemini-modeller: {exc}")
        return ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-3.8-flash"]


def build_clean_fallback(match, home_stat_obj, away_stat_obj, home_leaders, away_leaders):
    home_short = short_team_name(match["home"])
    away_short = short_team_name(match["away"])

    h_rank = home_stat_obj.get("rank")
    a_rank = away_stat_obj.get("rank")
    h_pts = home_stat_obj.get("pts")
    a_pts = away_stat_obj.get("pts")

    if h_rank is not None and a_rank is not None:
        pts_text = f" på {h_pts} respektive {a_pts} poäng" if (h_pts is not None and a_pts is not None) else ""
        p1 = (
            f"Det är precis den här typen av SHL-kvällar som avslöjar vad som faktiskt sitter i väggarna "
            f"hos en spelartrupp. {home_short} går in i omgången som {h_rank}:a och {away_short} som "
            f"{a_rank}:a{pts_text}, vilket gör att marginalerna är minimala från första nedsläpp. "
            f"I det här skedet av grundserien handlar det mindre om att bjuda på skönspel i mittzon och "
            f"mer om att vinna de tunga närkamperna längs sargerna och våga hålla i pucken under press."
        )
    else:
        p1 = (
            f"Det är laddat för en viktig SHL-kväll när {home_short} tar emot {away_short}. "
            f"När poängen börjar väga allt tyngre i tabellen blir ingången i matchen helt avgörande – "
            f"det lag som sätter standarden i första bytena tvingar motståndaren att jaga från start."
        )

    if home_leaders or away_leaders:
        sec_title = "**Spelarna i fokus & nyckelnamn**"
        lead_h = home_leaders[0] if home_leaders else f"{home_short}s toppkedja"
        lead_a = away_leaders[0] if away_leaders else f"{away_short}s spets"
        p2 = (
            f"Tittar man på spelarna som ska driva matchbilden framåt ligger mycket ansvar på {lead_h} "
            f"i hemmalaget, medan {away_short} lutar sig tungt mot {lead_a} när lägena väl dyker upp. "
            f"Samtidigt räcker det sällan med att en enda lina levererar i SHL: när motståndaren matchar "
            f"sina bästa defensiva backpar mot poängkungarna krävs det att breddspelarna kliver fram i "
            f"de avgörande sekvenserna och tar betalt när chanserna bjuds."
        )
    else:
        sec_title = "**Läget i truppen & snacket inför nedsläpp**"
        p2 = (
            f"Inför nedsläpp kretsar mycket kring hur båda lagen får ihop helheten över sextio minuter "
            f"och undviker de där kostsamma dipparna i andra perioden. För de ledande pjäserna i både "
            f"{home_short} och {away_short} handlar det om att kliva fram när det hettar till, sätta "
            f"tonen i forecheckingen och driva upp tempot i omställningarna."
        )

    p3 = (
        f"Mellan linjerna avgörs den här matchen i kampen om centrallinjen och disciplinen. "
        f"Lyckas {home_short} etablera långa anfall med backar som fyller på och trafikerar framför "
        f"{away_short}s målvakt, eller stänger gästerna ner ytorna och straffar hemmalaget i "
        f"spelvändningarna? Med jämna styrkeförhållanden kan ett enda powerplay i tredje perioden "
        f"bli det som tippar över hela kvällen."
    )

    return "\n".join([
        f"**Omgångens match: {home_short} – {away_short} ({match['start_time']})** 🏒",
        "",
        "**Läget i tabellen & formen**",
        p1,
        "",
        sec_title,
        p2,
        "",
        "**Matchen i matchen**",
        p3,
    ])


def generate_match_reflection(match, quotes, home_stat_obj, away_stat_obj, home_leaders, away_leaders):
    fallback = build_clean_fallback(match, home_stat_obj, away_stat_obj, home_leaders, away_leaders)

    if not GEMINI_API_KEY:
        print("Varning: GEMINI_API_KEY saknas, använder fallback.")
        return fallback

    home_short = short_team_name(match["home"])
    away_short = short_team_name(match["away"])

    quotes_block = (
        "\n".join(f"- ({q['source']}) {q['title']}: {q['summary']}" for q in quotes)
        if quotes
        else "Inga specifika nyheter hittades."
    )

    leaders_home_str = ", ".join(home_leaders) if home_leaders else "Inga hämtade"
    leaders_away_str = ", ".join(away_leaders) if away_leaders else "Inga hämtade"

    second_heading = (
        "**Spelarna i fokus & nyckelnamn**"
        if (home_leaders or away_leaders)
        else "**Läget i båset & snacket inför nedsläpp**"
    )

    prompt = (
        "Skriv en välskriven, skarp inför-matchen-krönika på svenska (cirka 290–330 ord) för en hockeychatt på Discord. "
        "Skriv med inspiration av en riktig svensk hockeyexpert som Sanny Lindström: taktisk blick för spelet mellan linjerna "
        "(centrallinjen, ingångar i zon, målvaktsspel, powerplay och psykologin i omklädningsrummet), bra flyt och auktoritet. "
        "REGLER:\n"
        "1. Skriv ALDRIG ut antal spelade matcher i parenteser som '(plats 13, 20 matcher)' – väv in tabellplacering, poäng och poängledare naturligt i meningarna.\n"
        "2. Om du nämner en nyhet eller tränarbyte från underlaget: skriv om det med egna ord i ett sammanhängande flöde, upprepa ALDRIG samma nyhet två gånger och klipp aldrig in halva citat.\n"
        "3. Börja med en fetstilt rubrik (`**...**`) med lagnamn och matchtid, följt av exakt dessa 3 delrubriker i fetstil: "
        f"**Läget i tabellen & formen**, {second_heading} och **Matchen i matchen**.\n"
        "4. Inga länkar och max 1–2 sparsamma emojis. Håll dig strikt till fakta i underlaget nedan.\n\n"
        f"Match: {home_short} mot {away_short} ({match['start_time']})\n"
        f"Tabell {home_short}: {home_stat_obj['summary']}\n"
        f"Tabell {away_short}: {away_stat_obj['summary']}\n"
        f"Poängledare {home_short}: {leaders_home_str}\n"
        f"Poängledare {away_short}: {leaders_away_str}\n\n"
        f"Nyhetsunderlag:\n{quotes_block}"
    )

    models_to_try = discover_available_models() or ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-3.8-flash"]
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
                    print(f"{model_name} HTTP {r.status_code}: {r.text[:160]}")
                    break
                data = r.json()
                text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                text = re.sub(r"https?://\S+", "", text).strip()
                print(f"Genererade text med {model_name}.")
                return text
            except Exception as exc:
                print(f"{model_name}-fel (försök {attempt + 1}): {exc}")

    print("Alla Gemini-försök misslyckades, använder ren fallback.")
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

    home_stat_obj = get_team_stat_obj(best_match["home"], standings_rows)
    away_stat_obj = get_team_stat_obj(best_match["away"], standings_rows)
    home_leaders = find_team_top_players(best_match["home"], scoring_players, limit=2)
    away_leaders = find_team_top_players(best_match["away"], scoring_players, limit=2)

    print(f"Statistik {best_match['home']}: {home_stat_obj['summary']} | Topp: {home_leaders}")
    print(f"Statistik {best_match['away']}: {away_stat_obj['summary']} | Topp: {away_leaders}")

    quotes = find_matching_quotes(best_match["home"], best_match["away"], articles)

    msg = generate_match_reflection(
        best_match, quotes, home_stat_obj, away_stat_obj, home_leaders, away_leaders
    )
    post_to_channel(msg)

    state["matches"].append(best_match["key"])
    state["rounds_posted"].append(nearest_date)
    save_seen_matches(state)
    print(f"Postade omgångens SHL-match ({best_match['start_time']}): {best_match['home']} mot {best_match['away']}")


if __name__ == "__main__":
    run()
