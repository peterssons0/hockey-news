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


def format_match_count(gp_int):
    return "1 match" if gp_int == 1 else f"{gp_int} matcher"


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
            col_map = {}
            for tr in table.select("tr"):
                row_cells = [
                    clean_text(cell.get_text(" ", strip=True))
                    for cell in tr.select("th, td")
                ]
                if len(row_cells) < 5:
                    continue

                lower_cells = [c.lower() for c in row_cells]
                if any(h in ("gp", "sp", "pts", "poäng", "team", "lag") for h in lower_cells):
                    col_map = {}
                    for idx, h in enumerate(lower_cells):
                        if h in ("#", "pos", "rank", "nr"):
                            col_map["rank"] = idx
                        elif h in ("team", "lag", "club", "förening"):
                            col_map["team"] = idx
                        elif h in ("gp", "sp", "m", "games", "matcher"):
                            col_map["gp"] = idx
                        elif h in ("pts", "p", "poäng", "points"):
                            col_map["pts"] = idx
                        elif h in ("+/-", "diff", "goal diff", "målskillnad"):
                            col_map["diff"] = idx
                        elif h in ("g", "goals", "mål", "gf-ga", "g+/-"):
                            col_map["goals"] = idx
                    continue

                team_idx = col_map.get("team")
                if team_idx is None or team_idx >= len(row_cells):
                    for idx, c in enumerate(row_cells[:4]):
                        if re.search(r"[A-Za-zÅÄÖåäö]{3,}", c) and not re.match(r"^\d+[:\-]\d+$", c):
                            team_idx = idx
                            break
                if team_idx is None:
                    continue

                team_val = row_cells[team_idx]
                if not team_val or re.match(r"^\d+$", team_val):
                    continue

                rank_val = None
                rank_idx = col_map.get("rank", 0)
                if rank_idx < len(row_cells) and re.match(r"^\d{1,2}$", row_cells[rank_idx]):
                    r_int = int(row_cells[rank_idx])
                    if 1 <= r_int <= 16:
                        rank_val = r_int

                gp_val = None
                if "gp" in col_map and col_map["gp"] < len(row_cells) and re.match(r"^\d{1,2}$", row_cells[col_map["gp"]]):
                    g_int = int(row_cells[col_map["gp"]])
                    if 1 <= g_int <= 60:
                        gp_val = g_int

                pts_val = None
                if "pts" in col_map and col_map["pts"] < len(row_cells) and re.match(r"^\d{1,3}$", row_cells[col_map["pts"]]):
                    p_int = int(row_cells[col_map["pts"]])
                    if 0 <= p_int <= 160:
                        pts_val = p_int

                # Rimlighetskoll: om GP och Pts finns får Pts inte överstiga 3 * GP
                if gp_val is not None and pts_val is not None and pts_val > gp_val * 3:
                    pts_val = None

                goals_val = ""
                if "goals" in col_map and col_map["goals"] < len(row_cells):
                    cand = row_cells[col_map["goals"]].replace(" ", "")
                    if re.match(r"^\d+[:\-]\d+$", cand):
                        goals_val = cand
                if not goals_val:
                    for c in row_cells[team_idx + 1:]:
                        cand = c.replace(" ", "")
                        if re.match(r"^\d+[:\-]\d+$", cand):
                            goals_val = cand
                            break

                diff_val = ""
                if "diff" in col_map and col_map["diff"] < len(row_cells):
                    cand = row_cells[col_map["diff"]].replace(" ", "")
                    if re.match(r"^[+-]?\d{1,3}$", cand):
                        diff_val = cand

                stats_by_row.append({
                    "team": team_val,
                    "rank": rank_val,
                    "gp": gp_val,
                    "pts": pts_val,
                    "goals": goals_val,
                    "diff": diff_val,
                    "raw_cells": row_cells,
                })
    except Exception as exc:
        print(f"Kunde inte hämta SHL-tabell: {exc}")

    return stats_by_row


def get_team_stat_obj(team_name, standings_rows):
    for row in standings_rows:
        if text_mentions_team(row["team"], team_name) or text_mentions_team(team_name, row["team"]):
            parts = []
            if row["rank"] is not None:
                parts.append(f"plats {row['rank']}")
            if row["pts"] is not None and row["gp"] is not None:
                parts.append(f"{row['pts']} poäng på {format_match_count(row['gp'])}")
            elif row["pts"] is not None:
                parts.append(f"{row['pts']} poäng")
            elif row["gp"] is not None:
                parts.append(format_match_count(row["gp"]))
            if row["goals"]:
                parts.append(f"mål {row['goals']}")
            elif row["diff"]:
                parts.append(f"målskillnad {row['diff']}")

            summary = ", ".join(parts) if parts else "ingen detaljerad tabellrad"
            return {
                "found": True,
                "rank": row["rank"],
                "gp": row["gp"],
                "pts": row["pts"],
                "goals": row["goals"],
                "diff": row["diff"],
                "summary": summary,
            }
    return {
        "found": False,
        "rank": None,
        "gp": None,
        "pts": None,
        "goals": "",
        "diff": "",
        "summary": "ingen tabellrad hittad",
    }


def fetch_scoring_leaders():
    players = []
    headers = {"User-Agent": "Mozilla/5.0"}

    try:
        r = requests.get(SHL_SCORING_URL, headers=headers, timeout=20)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")

        for table in soup.select("table"):
            col_map = {}
            for tr in table.select("tr"):
                cells = [
                    clean_text(cell.get_text(" ", strip=True))
                    for cell in tr.select("th, td")
                ]
                if len(cells) < 5:
                    continue

                lower_cells = [c.lower() for c in cells]
                if any(h in ("player", "spelare", "name", "namn", "tp", "pts") for h in lower_cells):
                    col_map = {}
                    for idx, h in enumerate(lower_cells):
                        if h in ("player", "spelare", "name", "namn"):
                            col_map["name"] = idx
                        elif h in ("team", "lag", "club"):
                            col_map["team"] = idx
                        elif h in ("gp", "sp", "m"):
                            col_map["gp"] = idx
                        elif h in ("g", "mål"):
                            col_map["g"] = idx
                        elif h in ("a", "ass", "assist"):
                            col_map["a"] = idx
                        elif h in ("tp", "pts", "p", "poäng"):
                            col_map["tp"] = idx
                    continue

                if not re.match(r"^\d+$", cells[0]):
                    continue

                name_idx = col_map.get("name", 1)
                team_idx = col_map.get("team", 2)
                if name_idx >= len(cells) or team_idx >= len(cells):
                    continue

                name_val = cells[name_idx]
                team_val = cells[team_idx]
                if len(name_val) < 4 or len(team_val) < 2:
                    continue

                if all(k in col_map and col_map[k] < len(cells) for k in ("gp", "g", "a", "tp")):
                    gp_v = cells[col_map["gp"]]
                    g_v = cells[col_map["g"]]
                    a_v = cells[col_map["a"]]
                    tp_v = cells[col_map["tp"]]
                else:
                    nums = [c for c in cells[team_idx + 1:] if re.match(r"^\d+$", c)]
                    if len(nums) < 4:
                        continue
                    gp_v, g_v, a_v, tp_v = nums[0], nums[1], nums[2], nums[3]

                if all(v.isdigit() for v in (gp_v, g_v, a_v, tp_v)):
                    players.append({
                        "name": name_val,
                        "team": team_val,
                        "gp": int(gp_v),
                        "g": int(g_v),
                        "a": int(a_v),
                        "tp": int(tp_v),
                    })
    except Exception as exc:
        print(f"Kunde inte hämta poängliga: {exc}")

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
        out.append(
            f"{nice_name} ({p['tp']} poäng: {p['g']}+{p['a']} på {format_match_count(p['gp'])})"
        )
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
                    "summary": summary[:340],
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
    text = re.sub(r"^(Dessutom|Samtidigt|Vidare)\s+", "", text, flags=re.I)
    if text:
        text = text[0].upper() + text[1:]
    return text.strip()


def build_fallback_text(match, quotes, home_stat_obj, away_stat_obj, home_leaders, away_leaders):
    home_short = short_team_name(match["home"])
    away_short = short_team_name(match["away"])

    home_desc = f"{home_short} ({home_stat_obj['summary']})" if home_stat_obj["found"] else home_short
    away_desc = f"{away_short} ({away_stat_obj['summary']})" if away_stat_obj["found"] else away_short

    # Anpassad tabellanalys efter verklig placering om den finns
    h_rank = home_stat_obj.get("rank")
    a_rank = away_stat_obj.get("rank")
    if h_rank is not None and a_rank is not None:
        if h_rank >= 11 and a_rank >= 11:
            table_angle = (
                f"Det är tunga botten- och kvalstreckspoäng på spel när {home_desc} tar emot "
                f"{away_desc} i SHL. Med båda lagen på den nedre halvan finns det inget utrymme att "
                f"ge bort enkla mål – den som tar kommandot tidigt skaffar sig ett rejält andrum."
            )
        elif h_rank <= 6 and a_rank <= 6:
            table_angle = (
                f"Det luktar slutspelsnerv redan nu när toppkonkurrenterna {home_desc} och {away_desc} "
                f"strålar samman i SHL. Båda lagen jagar direktplats till kvartsfinal, och i den här typen "
                f"av toppmatcher straffas minsta slarv i mittzon direkt."
            )
        else:
            table_angle = (
                f"Det blir en spännande värdemätare i SHL när {home_desc} kliver ut på hemmais mot "
                f"{away_desc}. Skillnaden i tabelläge gör att hemmalaget vill sätta hög press direkt "
                f"från start medan gästerna jagar en skalp som kan ge rejäl medvind i tabellen."
            )
    else:
        table_angle = (
            f"Det är upplagt för en tät SHL-drabbning när {home_desc} ställs mot {away_desc}. "
            f"Båda lagen jagar viktiga poäng inför fortsättningen av grundserien, och tempot från "
            f"första nedsläpp lär sätta tonen för hela kvällen."
        )

    lines = [
        f"**Omgångens match: {home_short} – {away_short} ({match['start_time']})** 🏒",
        "",
        "**Läget i tabellen & formen**",
        table_angle,
    ]

    news_snippets = []
    for q in quotes[:2]:
        snip = clean_article_snippet(q["summary"], q["title"])
        if snip and snip not in news_snippets:
            news_snippets.append(snip)

    # Välj rubrik utifrån om vi faktiskt har spelardata eller om det är lag-/båssnack
    if home_leaders or away_leaders:
        lines.extend(["", "**Formspelare & vilka som behöver steppa upp**"])
        player_sentences = []
        if home_leaders and away_leaders:
            player_sentences.append(
                f"Offensivt bär {home_leaders[0]} ett tungt lass för {home_short}, medan {away_short} "
                f"lutar sig mycket mot {away_leaders[0]}."
            )
        elif home_leaders:
            player_sentences.append(
                f"I {home_short} är det framför allt {home_leaders[0]} som driver produktionen framåt."
            )
        elif away_leaders:
            player_sentences.append(
                f"Hos gästerna i {away_short} ligger mycket av det offensiva ansvaret på {away_leaders[0]}."
            )

        player_sentences.append(
            "När poängkungarna ligger under hård punktmarkering blir frågan vilka i andralinan och "
            "powerplay som kliver fram och avlastar när matchen står och väger."
        )
        if news_snippets:
            player_sentences.append(news_snippets[0])
        lines.append(" ".join(player_sentences))
    elif news_snippets:
        lines.extend(["", "**Läget i båset & snacket inför nedsläpp**"])
        snack_text = " ".join(news_snippets)
        lines.append(
            f"{snack_text} Den typen av besked brukar märkas direkt i första bytena – antingen "
            f"svetsar det ihop gruppen eller så tar det en period innan spelet sätter sig."
        )

    # Dynamisk Matchen i matchen utifrån målskillnad om den finns
    h_goals = home_stat_obj.get("goals", "")
    a_goals = away_stat_obj.get("goals", "")
    if ":" in h_goals and ":" in a_goals:
        h_gf, h_ga = [int(x) for x in h_goals.split(":", 1)]
        a_gf, a_ga = [int(x) for x in a_goals.split(":", 1)]
        matchup_text = (
            f"Med {h_gf}–{h_ga} i målskillnad för {home_short} mot {a_gf}–{a_ga} för {away_short} "
            f"blir balansen mellan risk och disciplin helt avgörande. Kan {home_short} tajta till "
            f"egen zon och utnyttja sina lägen i powerplay, eller är det {away_short} som straffar "
            f"hemmalaget när ytorna öppnar sig i tredje perioden?"
        )
    else:
        matchup_text = (
            f"Den stora duellen handlar om hur {home_short} hanterar sin ingång i matchen mot ett "
            f"{away_short} som lär vilja stänga mittzonen och ta vara på sina spelvändningar. "
            f"Håll ett extra öga på målvaktsspelet och special teams – i jämna SHL-matcher är det "
            f"ofta en enda utvisning i slutakten som fäller avgörandet."
        )

    lines.extend([
        "",
        "**Matchen i matchen**",
        matchup_text,
    ])
    return "\n".join(lines)


def generate_match_reflection(match, quotes, home_stat_obj, away_stat_obj, home_leaders, away_leaders):
    fallback = build_fallback_text(
        match, quotes, home_stat_obj, away_stat_obj, home_leaders, away_leaders
    )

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

    second_heading = (
        "**Formspelare & vilka som behöver steppa upp**"
        if (home_leaders or away_leaders)
        else "**Läget i båset & snacket inför nedsläpp**"
    )

    prompt = (
        "Skriv en levande, engagerande och välskriven inför-matchen-analys på svenska för en hockeychatt på Discord. "
        "Skriv som en skarp hockeypolare som snackar med flyt, spets och glimt i ögat – undvik tomma klyschor, "
        "styltiga övergångar och tidningsnotis-ton. "
        "Använd korta lagnamn i löptexten (t.ex. Björklöven och Djurgården) och skriv ut matchtid och SHL. "
        "Börja med en kort fetstilt rubrik (`**...**`) och använd sedan exakt dessa 3 delrubriker i fetstil: "
        f"**Läget i tabellen & formen**, {second_heading} och **Matchen i matchen**. "
        "Under varje delrubrik skriver du 3–4 flytande meningar (totalt cirka 190–250 ord). "
        "Baka in verifierade siffror, poängledare och nyhetsunderlag naturligt i texten utan att starta stycken med 'Dessutom...'. "
        "Använd 1–2 sparsamma emojis och inga länkar. "
        "Håll dig strikt till fakta, namn och siffror som faktiskt finns i underlaget nedan – hitta aldrig på skador, citat eller statistik.\n\n"
        f"Match: {home_short} mot {away_short} ({match['start_time']})\n"
        f"Tabell {home_short}: {home_stat_obj['summary']}\n"
        f"Tabell {away_short}: {away_stat_obj['summary']}\n"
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
