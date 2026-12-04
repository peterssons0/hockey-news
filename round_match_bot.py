import os
import re
import html
import json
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
GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
SEEN_MATCHES_FILE = "seen_round_matches.json"
STOCKHOLM_TZ = ZoneInfo("Europe/Stockholm")

LEAGUES = [
    {
        "name": "SHL",
        "color": 15105570,
        "schedule_url": "https://stats.swehockey.se/ScheduleAndResults/Schedule/20961",
        "standings_url": "https://stats.swehockey.se/ScheduleAndResults/Standings/20961",
        "scoring_url": "https://stats.swehockey.se/Players/Statistics/ScoringLeaders/20961",
    },
    {
        "name": "HockeyAllsvenskan",
        "color": 3447003,
        "schedule_url": "https://stats.swehockey.se/ScheduleAndResults/Schedule/20962",
        "standings_url": "https://stats.swehockey.se/ScheduleAndResults/Standings/20962",
        "scoring_url": "https://stats.swehockey.se/Players/Statistics/ScoringLeaders/20962",
    },
]

RSS_FEEDS = [
    {"source": "HockeyNews", "url": "https://hockeynews.se/rss"},
    {"source": "Hockeysverige", "url": "https://hockeysverige.se/feed/"},
    {"source": "Expressen Hockey", "url": "https://feeds.expressen.se/sport/hockey/"},
    {"source": "Sportbladet Hockey", "url": "https://rss.aftonbladet.se/rss2/small/pages/sections/sportbladet/hockey/"},
    {"source": "SVT Sport", "url": "https://www.svt.se/sport/ishockey/rss.xml"},
]

PROFILE_CLUBS = [
    "skellefteå", "frölunda", "färjestad", "luleå", "brynäs",
    "djurgården", "hv71", "leksand", "rögl", "växjö", "linköping",
    "malmö", "timrå", "örebro", "björklöven", "modo", "aik",
    "södertälje", "kalmar", "karlskoga", "mora", "oskarshamn", "västerås", "visby"
]

INTERESTING_KEYWORDS = [
    "comeback", "tillbaka", "skada", "skadad", "avstängd", "nyförvärv",
    "värvar", "kedja", "målvakt", "boxplay", "svit",
    "förlustsvit", "vinstsvit", "press", "krav", "säger", "utspel",
    "tränare", "lämnar", "sparkas", "kapten", "måltorka", "petad", "form", "derby",
    "uppställning", "lineup", "vaktar", "kassen"
]

NON_SPORT_EXCLUDE_TERMS = [
    "sdhl", "damkronorna", "sde", "damernas", "damlag", "damhockey", "u18", "jvm",
    "hyreslättnad", "kommunen", "kommunfullmäktige", "arenaavtal", "bokslut",
    "årsredovisning", "konkurs", "likvidation", "fann kärleken", "bröllop", "bebislycka"
]

BETTING_EXCLUDE_TERMS = [
    "speltips", "systemförslag", "expertens", "svenska spel", "spelvärde",
    "spelvärd", "rekar", "odds", "stryktipset", "bomben", "lången", "annons"
]

TEAM_ABBR_MAP = {
    "skellefteå": ["skellefteå", "saik"],
    "luleå": ["luleå", "lhf"],
    "frölunda": ["frölunda", "fhc"],
    "färjestad": ["färjestad", "fbk"],
    "brynäs": ["brynäs", "bif"],
    "björklöven": ["björklöven", "löven", "ifb"],
    "hv71": ["hv71", "hv"],
    "linköping": ["linköping", "lhc"],
    "malmö": ["malmö", "mif"],
    "rögle": ["rögle", "rbk"],
    "timrå": ["timrå", "tik"],
    "växjö": ["växjö", "vlh"],
    "örebro": ["örebro", "öhk"],
    "djurgården": ["djurgården", "djurgårdens", "dif"],
    "leksand": ["leksand", "leksands", "lif"],
    "modo": ["modo"],
    "aik": ["aik"],
    "södertälje": ["södertälje", "ssk"],
    "karlskoga": ["karlskoga", "bik"],
    "mora": ["mora", "mik"],
    "västerås": ["västerås", "vik"],
    "nybro": ["nybro", "nyb"],
    "kalmar": ["kalmar", "khc"],
    "almtuna": ["almtuna", "ais"],
    "östersund": ["östersund", "öik"],
    "oskarshamn": ["oskarshamn", "iko"],
    "vimmerby": ["vimmerby", "vh"],
    "visby": ["visby/roma", "visby", "vr"],
}


def now_stockholm():
    return datetime.now(STOCKHOLM_TZ)


def today_str():
    return now_stockholm().strftime("%Y-%m-%d")


def parse_match_dt(match_date_str, clock_str):
    try:
        dt = datetime.strptime(f"{match_date_str} {clock_str}", "%Y-%m-%d %H:%M")
        return dt.replace(tzinfo=STOCKHOLM_TZ)
    except Exception:
        return None


def clean_text(raw):
    txt = html.unescape(re.sub(r"<[^>]+>", " ", str(raw or "")))
    txt = re.sub(r"\s*The post\s+.*?\s+appeared first on\s+.*$", "", txt, flags=re.I)
    txt = re.sub(r"\bANNONS\s*:.*?(?=\s+[A-ZÅÄÖ][a-zåäö]{2,}|\s*$)", "", txt, flags=re.I)
    txt = re.sub(r"\.\.\.+", "…", txt)
    txt = re.sub(r"\s+([.,!?])", r"\1", txt)
    return re.sub(r"\s+", " ", txt).strip()


def clean_generated_text(text):
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(
        r"\b(Enligt|Uppgifter till|Rapporter från)\s+(Expressen Hockey|Expressen|Hockeysverige|Sportbladet Hockey|Sportbladet|Aftonbladet|HockeyNews|SVT Sport)\s*,?\s*",
        "",
        text,
        flags=re.I,
    )
    text = re.sub(r"\b(Expressen Hockey|Hockeysverige|Sportbladet Hockey|Sportbladet|HockeyNews|SVT Sport)\b", "", text, flags=re.I)
    text = re.sub(r"\bLeksands\b(?!\s+(IF|målvakt|back|forward|tränare|kapten|powerplay|boxplay|defensiv|offensiv|form|fans|supportrar|lag))", "Leksand", text)
    text = re.sub(r"\bÖstersunds\b(?!\s+(IK|målvakt|back|forward|tränare|kapten|lag))", "Östersund", text)
    text = re.sub(r"\bnedsläppszonen\b", "kvalstrecket", text, flags=re.I)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def short_team_name(team_name):
    if not team_name:
        return ""
    low = team_name.lower()
    special = {
        "djurgården": "Djurgården",
        "björklöven": "Björklöven",
        "skellefteå": "Skellefteå AIK",
        "leksand": "Leksand",
        "östersund": "Östersund",
        "modo": "MoDo",
        "södertälje": "Södertälje",
        "oskarshamn": "Oskarshamn",
        "karlskoga": "BIK Karlskoga",
        "nybro": "Nybro",
        "visby": "Visby/Roma",
    }
    for k, v in special.items():
        if k in low:
            return v
    cleaned = re.sub(
        r"\b(if|hc|ik|sk|hk|hf|bk|vikings|lakers|hockey)\b",
        "",
        team_name,
        flags=re.I,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or team_name


def load_seen_matches():
    if os.path.exists(SEEN_MATCHES_FILE):
        try:
            with open(SEEN_MATCHES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {
                    "matches": list(dict.fromkeys(data.get("matches", []))),
                    "rounds_posted": list(dict.fromkeys(data.get("rounds_posted", []))),
                    "updated": data.get("updated", today_str()),
                }
        except Exception as exc:
            print(f"Varning: kunde inte läsa {SEEN_MATCHES_FILE}, återställer state: {exc}")
    return {"matches": [], "rounds_posted": [], "updated": today_str()}


def save_seen_matches(state):
    payload = {
        "matches": state["matches"][-400:],
        "rounds_posted": state.get("rounds_posted", [])[-120:],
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
    low = team_name.lower().strip()
    for key, terms in TEAM_ABBR_MAP.items():
        if key in low or low in terms:
            return terms
    cleaned = re.sub(
        r"\b(hc|if|ik|sk|hk|hf|bk|vikings|lakers|hockey|roma)\b",
        "",
        low,
    ).strip()
    if not cleaned:
        return [low]
    terms = {cleaned}
    parts = [p for p in re.split(r"[\s/]+", cleaned) if len(p) >= 3]
    terms.update(parts)
    return list(terms)


def text_mentions_team(text, team_name):
    for term in team_search_terms(team_name):
        if re.search(rf"(?<!\w){re.escape(term)}(?!\w)", text.lower()):
            return True
    return False


def parse_valid_score(cell_str):
    m = re.match(r"^(\d{1,2})\s*[-–]\s*(\d{1,2})$", cell_str.strip())
    if not m:
        return None
    hg, ag = int(m.group(1)), int(m.group(2))
    if hg > 25 or ag > 25:
        return None
    return hg, ag


def fetch_league_schedule_data(league_cfg):
    upcoming = []
    played = []
    now_dt = now_stockholm()
    headers = {"User-Agent": "Mozilla/5.0"}

    try:
        try:
            from curl_cffi import requests as cffi_requests
            r = cffi_requests.get(league_cfg["schedule_url"], impersonate="chrome", timeout=20)
            r.raise_for_status()
            html_text = r.text
        except Exception:
            r = requests.get(league_cfg["schedule_url"], headers=headers, timeout=20)
            r.raise_for_status()
            html_text = r.text

        soup = BeautifulSoup(html_text, "html.parser")
        current_date = ""
        seen_keys = set()

        for tr in soup.select("tr"):
            if tr.find("tr"):
                continue
            cells = [clean_text(td.get_text(" ", strip=True)) for td in tr.find_all("td", recursive=False)]
            if not cells:
                continue

            d_m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", cells[0])
            if d_m:
                current_date = d_m.group(1)

            if len(cells) < 2 or not current_date:
                continue

            time_val = ""
            game_val = ""
            score_pair = None

            for c in cells:
                if re.match(r"^\d{1,2}:\d{2}$", c) and not time_val:
                    time_val = c
                elif (
                    not game_val
                    and (" - " in c or " – " in c or " vs " in c)
                    and not re.match(r"^\d+\s*[-–]\s*\d+", c)
                ):
                    game_val = c
                elif score_pair is None:
                    parsed = parse_valid_score(c)
                    if parsed is not None:
                        score_pair = parsed

            if not game_val:
                continue

            home, away = split_game_teams(game_val)
            if not home or not away:
                continue

            clock = time_val.zfill(5) if time_val else "19:00"
            sort_dt = f"{current_date} {clock}"

            if score_pair is not None:
                played.append({
                    "date": current_date,
                    "sort_dt": sort_dt,
                    "home": home,
                    "away": away,
                    "hg": score_pair[0],
                    "ag": score_pair[1],
                })
                continue

            match_dt = parse_match_dt(current_date, clock)
            if not match_dt or match_dt <= now_dt:
                continue

            key = hashlib.md5(
                f"{league_cfg['name']}|{home}|{away}|{sort_dt}".lower().encode("utf-8")
            ).hexdigest()

            if key not in seen_keys:
                seen_keys.add(key)
                upcoming.append({
                    "key": key,
                    "league": league_cfg["name"],
                    "home": home,
                    "away": away,
                    "match_date": current_date,
                    "start_time": sort_dt,
                    "sort_dt": sort_dt,
                })

        upcoming.sort(key=lambda m: m["sort_dt"])
        played.sort(key=lambda m: m["sort_dt"])
        print(f"Hämtade {len(upcoming)} kommande och {len(played)} spelade matcher för {league_cfg['name']}.")
    except Exception as exc:
        print(f"Kunde inte hämta matcher för {league_cfg['name']}: {exc}")

    return upcoming, played


def summarize_team_form_and_splits(team_name, played_matches, limit=5):
    """Räknar ut lagets senaste 5 resultat samt hemma- och bortafacit under säsongen."""
    team_games = [
        g for g in played_matches
        if text_mentions_team(g["home"], team_name) or text_mentions_team(g["away"], team_name)
    ]
    if not team_games:
        return "", "", ""

    recent = team_games[-limit:]
    letters = []
    for g in recent:
        is_home = text_mentions_team(g["home"], team_name)
        gf = g["hg"] if is_home else g["ag"]
        ga = g["ag"] if is_home else g["hg"]
        letters.append("V" if gf > ga else "F")

    last = recent[-1]
    is_home_last = text_mentions_team(last["home"], team_name)
    opp = short_team_name(last["away"] if is_home_last else last["home"])
    gf_l = last["hg"] if is_home_last else last["ag"]
    ga_l = last["ag"] if is_home_last else last["hg"]
    last_verb = "vinst" if gf_l > ga_l else "förlust"
    form_str = f"{'-'.join(letters)} (senast {gf_l}–{ga_l} {last_verb} mot {opp})"

    home_games = [g for g in team_games if text_mentions_team(g["home"], team_name)]
    away_games = [g for g in team_games if text_mentions_team(g["away"], team_name)]
    hw = sum(1 for g in home_games if g["hg"] > g["ag"])
    hl = len(home_games) - hw
    aw = sum(1 for g in away_games if g["ag"] > g["hg"])
    al = len(away_games) - aw

    home_rec = f"Hemma: {hw}V–{hl}F" if home_games else ""
    away_rec = f"Borta: {aw}V–{al}F" if away_games else ""
    return form_str, home_rec, away_rec


def summarize_head_to_head(home_team, away_team, played_matches):
    h2h = [
        g for g in played_matches
        if (text_mentions_team(g["home"], home_team) and text_mentions_team(g["away"], away_team))
        or (text_mentions_team(g["home"], away_team) and text_mentions_team(g["away"], home_team))
    ]
    if not h2h:
        return ""
    parts = [
        f"{short_team_name(g['home'])}–{short_team_name(g['away'])} {g['hg']}–{g['ag']} ({g['date']})"
        for g in h2h[-2:]
    ]
    return ", ".join(parts)


def fetch_team_standings(standings_url):
    stats_by_row = []
    headers = {"User-Agent": "Mozilla/5.0"}

    try:
        try:
            from curl_cffi import requests as cffi_requests
            r = cffi_requests.get(standings_url, impersonate="chrome", timeout=20)
            r.raise_for_status()
            html_text = r.text
        except Exception:
            r = requests.get(standings_url, headers=headers, timeout=20)
            r.raise_for_status()
            html_text = r.text

        soup = BeautifulSoup(html_text, "html.parser")

        for table in soup.select("table"):
            pts_idx = None
            gp_idx = None
            for tr in table.select("tr"):
                row_cells = [
                    clean_text(cell.get_text(" ", strip=True))
                    for cell in tr.select("th, td")
                ]
                if len(row_cells) < 5:
                    continue

                lower_cells = [c.lower() for c in row_cells]
                if any(h in ("pts", "poäng", "gp", "sp", "games played") for h in lower_cells):
                    for i, h in enumerate(lower_cells):
                        if h in ("pts", "poäng", "points"):
                            pts_idx = i
                        elif h in ("gp", "sp", "games played"):
                            gp_idx = i
                    continue

                if not re.match(r"^\d{1,2}$", row_cells[0]):
                    continue

                team_val = row_cells[1]
                if not team_val or not re.search(r"[A-Za-zÅÄÖåäö]{3,}", team_val):
                    continue

                rank_val = int(row_cells[0])
                after = row_cells[2:]
                goals_val = next((c.replace(" ", "") for c in after if re.match(r"^\d+\s*:\s*\d+$", c)), "")

                gp_val = None
                if gp_idx is not None and gp_idx < len(row_cells) and re.match(r"^\d+$", row_cells[gp_idx]):
                    gp_val = int(row_cells[gp_idx])

                pts_val = None
                if pts_idx is not None and pts_idx < len(row_cells) and re.match(r"^\d+$", row_cells[pts_idx]):
                    pts_val = int(row_cells[pts_idx])

                stats_by_row.append({
                    "team": team_val,
                    "rank": rank_val,
                    "gp": gp_val,
                    "pts": pts_val,
                    "goals": goals_val,
                })
    except Exception as exc:
        print(f"Kunde inte hämta tabell från {standings_url}: {exc}")

    return stats_by_row


def get_team_stat_obj(team_name, standings_rows):
    for row in standings_rows:
        if text_mentions_team(row["team"], team_name) or text_mentions_team(team_name, row["team"]):
            rank = row["rank"]
            parts = [f"Plats {rank}"]
            if row.get("gp") is not None:
                parts.append(f"{row['gp']} matcher")
            if row.get("pts") is not None:
                parts.append(f"{row['pts']} poäng")
            if row.get("goals"):
                parts.append(f"mål {row['goals']}")
            return {
                "found": True,
                "rank": rank,
                "gp": row.get("gp"),
                "pts": row.get("pts"),
                "goals": row.get("goals", ""),
                "summary": " • ".join(parts),
            }
    return {"found": False, "rank": None, "gp": None, "pts": None, "goals": "", "summary": ""}


def fetch_scoring_leaders(scoring_url):
    players = []
    headers = {"User-Agent": "Mozilla/5.0"}

    try:
        try:
            from curl_cffi import requests as cffi_requests
            r = cffi_requests.get(scoring_url, impersonate="chrome", timeout=20)
            r.raise_for_status()
            html_text = r.text
        except Exception:
            r = requests.get(scoring_url, headers=headers, timeout=20)
            r.raise_for_status()
            html_text = r.text

        soup = BeautifulSoup(html_text, "html.parser")

        for tr in soup.select("table tr"):
            cells = [clean_text(td.get_text(" ", strip=True)) for td in tr.select("td")]
            if len(cells) < 6 or not re.match(r"^\d+$", cells[0]):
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
        print(f"Kunde inte hämta poängliga från {scoring_url}: {exc}")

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
        out.append(f"{nice_name} ({p['tp']}p, {p['g']}+{p['a']})")
    return out


def fetch_article_body(url: str) -> str:
    if not url:
        return ""
    skip_phrases = (
        "annons", "prenumerera", "logga in", "skapa konto", "cookies",
        "nyhetsbrev", "följ oss", "läs också", "relaterade artiklar",
        "svenska spel", "odds", "18+", "speltips", "systemförslag",
        "expertens", "spelvärd", "hockeyettan"
    )
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        if not r.ok:
            return ""
        soup = BeautifulSoup(r.text, "html.parser")
        container = soup.find("article") or soup
        paragraphs = []
        for p in container.find_all("p"):
            txt = clean_text(p.get_text(" ", strip=True))
            low = txt.lower()
            if len(txt) < 45:
                continue
            if any(sp in low for sp in skip_phrases):
                continue
            paragraphs.append(txt)
            if len(" ".join(paragraphs)) >= 500:
                break
        return " ".join(paragraphs)[:550]
    except Exception:
        return ""


def load_recent_articles():
    articles = []
    for feed_info in RSS_FEEDS:
        try:
            feed = feedparser.parse(feed_info["url"])
        except Exception:
            continue
        for entry in feed.entries[:60]:
            title = clean_text(entry.get("title", ""))
            summary = clean_text(entry.get("summary", ""))
            link = entry.get("link", "")
            if "✓" in summary or "✓" in title:
                continue
            combined = f"{title} {summary}".lower()
            if any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", combined) for w in NON_SPORT_EXCLUDE_TERMS):
                continue
            if any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", combined) for w in BETTING_EXCLUDE_TERMS):
                continue
            if title or summary:
                kw_hits = sum(1 for kw in INTERESTING_KEYWORDS if kw in combined)
                articles.append({
                    "source": feed_info["source"],
                    "title": title,
                    "summary": summary[:320],
                    "link": link,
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
    top_articles = matched[:3]
    enriched = []
    for a in top_articles:
        body = fetch_article_body(a.get("link", ""))
        detail = body if len(body) > len(a["summary"]) else a["summary"]
        if any(b in detail.lower() for b in BETTING_EXCLUDE_TERMS):
            detail = a["summary"]
        enriched.append({
            "source": a["source"],
            "title": a["title"],
            "summary": detail[:550],
        })
    return enriched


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


def _pick_groq_model(preferred_model: str) -> str:
    blocked_substrings = ("guard", "whisper", "playai", "tts", "embedding", "orpheus")
    if not GROQ_API_KEY:
        return preferred_model
    try:
        r = requests.get(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            timeout=10,
        )
        if not r.ok:
            return preferred_model
        raw_models = [m.get("id", "") for m in r.json().get("data", []) if m.get("id")]
        chat_models = [
            m for m in raw_models
            if not any(b in m.lower() for b in blocked_substrings)
        ]
        if not chat_models:
            return preferred_model
        if preferred_model in chat_models:
            return preferred_model

        def model_rank(name: str) -> int:
            low = name.lower()
            if any(k in low for k in ("120b", "70b", "72b", "qwq", "deepseek-r1")):
                return 0
            if any(k in low for k in ("32b", "27b", "24b", "20b", "17b", "versatile", "large")):
                return 1
            return 2

        chat_models.sort(key=model_rank)
        return chat_models[0]
    except Exception:
        return preferred_model


def generate_match_narrative(home_short, away_short, league, facts_str):
    """Genererar en fyllig, välskriven inför-text (3–4 meningar, 65–95 ord) grundad strikt i fakta."""
    if not GROQ_API_KEY:
        return ""

    prompt = (
        f"Du är hockeyredaktör. Skriv en välformulerad, engagerande och 100 % faktatrogen inför-matchen-text "
        f"på **3–4 meningar (ca 70–95 ord)** inför {home_short} – {away_short} i {league}.\n\n"
        "STRIKTA REGLER:\n"
        "- Rabbla INTE bara upp siffrorna från fälten – väv ihop dem till en levande sportslig analys (vad som står på spel i tabellen, hemma-/bortastyrka, formtrend, revanschlusta från tidigare möte eller aktuella nyheter).\n"
        "- Använd ENBART fakta som finns under FAKTA nedan. Hitta ALDRIG på skador, spelare eller statistik.\n"
        "- Nämn inga spelare eller 'poängkungar' om inte konkreta spelarnamn står under FAKTA.\n"
        "- Nämn inga tidningar, sajter eller icke-sportsliga nyheter.\n"
        "- Inga rubriker och inga punktlistor – bara ett välskrivet, sammanhängande stycke.\n\n"
        f"FAKTA:\n{facts_str}"
    )

    model_name = _pick_groq_model("openai/gpt-oss-120b")
    try:
        r = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {GROQ_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "model": model_name,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.3,
            },
            timeout=20,
        )
        if not r.ok:
            return ""
        text = r.json()["choices"][0]["message"]["content"].strip()
        return clean_generated_text(text)
    except Exception:
        return ""


def build_match_embed(
    match, league_color, quotes, home_stat_obj, away_stat_obj,
    home_leaders, away_leaders, home_form, away_form,
    home_rec, away_rec, h2h_str
):
    home_short = short_team_name(match["home"])
    away_short = short_team_name(match["away"])
    league = match["league"]

    facts_lines = [
        f"- Hemmalag {home_short}: {home_stat_obj['summary'] or 'tabellinfo saknas'}"
        + (f", {home_rec}" if home_rec else "")
        + (f", form {home_form}" if home_form else ""),
        f"- Bortalag {away_short}: {away_stat_obj['summary'] or 'tabellinfo saknas'}"
        + (f", {away_rec}" if away_rec else "")
        + (f", form {away_form}" if away_form else ""),
    ]
    if h2h_str:
        facts_lines.append(f"- Tidigare möten denna säsong: {h2h_str}")
    if home_leaders:
        facts_lines.append(f"- Poängbästa spelare {home_short}: {', '.join(home_leaders)}")
    if away_leaders:
        facts_lines.append(f"- Poängbästa spelare {away_short}: {', '.join(away_leaders)}")
    if quotes:
        for q in quotes[:2]:
            facts_lines.append(f"- Aktuell sportnyhet: {q['title']} – {q['summary'][:220]}")

    facts_str = "\n".join(facts_lines)
    narrative = generate_match_narrative(home_short, away_short, league, facts_str)

    home_lines = [home_stat_obj["summary"] or "Tabellinfo saknas"]
    if home_rec:
        home_lines.append(f"🏟️ {home_rec}")
    if home_form:
        home_lines.append(f"📈 Form: {home_form}")
    if home_leaders:
        home_lines.append(f"⭐ {', '.join(home_leaders)}")

    away_lines = [away_stat_obj["summary"] or "Tabellinfo saknas"]
    if away_rec:
        away_lines.append(f"🚌 {away_rec}")
    if away_form:
        away_lines.append(f"📈 Form: {away_form}")
    if away_leaders:
        away_lines.append(f"⭐ {', '.join(away_leaders)}")

    fields = [
        {"name": f"🏠 {home_short}", "value": "\n".join(home_lines), "inline": True},
        {"name": f"✈️ {away_short}", "value": "\n".join(away_lines), "inline": True},
    ]

    if h2h_str:
        fields.append({"name": "⚔️ Tidigare möten", "value": h2h_str, "inline": False})

    embed = {
        "author": {"name": f"🏒 OMGÅNGENS MATCH • {league.upper()}"},
        "title": f"{home_short} – {away_short}",
        "color": league_color,
        "fields": fields,
        "footer": {"text": f"Nedsläpp {match['start_time']} • Swehockey & hockeynyheter"},
    }

    if narrative:
        embed["description"] = narrative

    return embed


def post_embed_to_channel(embed):
    webhook = (MATCH_WEBHOOK_URL or "").strip()
    if not webhook:
        print("Varning: ingen webhook satt för matchanalys.")
        return False
    try:
        r = requests.post(webhook, json={"embeds": [embed]}, timeout=15)
        if not r.ok:
            print(f"Discord HTTP {r.status_code}: {r.text[:400]}")
            return False
        return True
    except Exception as exc:
        print(f"Kunde inte posta matchanalys till Discord: {exc}")
        return False


def hours_until_match(start_time_str):
    naive_dt = datetime.strptime(start_time_str, "%Y-%m-%d %H:%M")
    match_dt = naive_dt.replace(tzinfo=STOCKHOLM_TZ)
    return (match_dt - now_stockholm()).total_seconds() / 3600.0


def run():
    state = load_seen_matches()
    seen_set = set(state["matches"])
    rounds_posted_set = set(state.get("rounds_posted", []))
    articles = load_recent_articles()

    for league_cfg in LEAGUES:
        league_name = league_cfg["name"]
        matches, played = fetch_league_schedule_data(league_cfg)
        unseen = [m for m in matches if m["key"] not in seen_set]
        if not unseen:
            print(f"[{league_name}] Ingen ny match att posta.")
            continue

        nearest_date = unseen[0]["match_date"]
        round_token = f"{league_name}|{nearest_date}"
        if round_token in rounds_posted_set:
            print(f"[{league_name}] Omgången {nearest_date} är redan postad.")
            continue

        round_candidates = [m for m in unseen if m["match_date"] == nearest_date]
        ranked = sorted(
            round_candidates,
            key=lambda m: (-score_interesting_match(m, articles), m["sort_dt"]),
        )
        best_match = ranked[0]

        hrs_left = hours_until_match(best_match["start_time"])
        if hrs_left > 11.0:
            print(
                f"[{league_name}] Nästa match är {best_match['home']} – {best_match['away']} "
                f"({best_match['start_time']}), {hrs_left:.1f}h kvar – väntar till senare."
            )
            continue

        standings_rows = fetch_team_standings(league_cfg["standings_url"])
        scoring_players = fetch_scoring_leaders(league_cfg["scoring_url"])

        home_stat_obj = get_team_stat_obj(best_match["home"], standings_rows)
        away_stat_obj = get_team_stat_obj(best_match["away"], standings_rows)
        home_leaders = find_team_top_players(best_match["home"], scoring_players, limit=2)
        away_leaders = find_team_top_players(best_match["away"], scoring_players, limit=2)
        home_form, home_rec, _ = summarize_team_form_and_splits(best_match["home"], played, limit=5)
        away_form, _, away_rec = summarize_team_form_and_splits(best_match["away"], played, limit=5)
        h2h_str = summarize_head_to_head(best_match["home"], best_match["away"], played)

        quotes = find_matching_quotes(best_match["home"], best_match["away"], articles)

        embed = build_match_embed(
            best_match, league_cfg["color"], quotes,
            home_stat_obj, away_stat_obj,
            home_leaders, away_leaders,
            home_form, away_form,
            home_rec, away_rec, h2h_str
        )
        if post_embed_to_channel(embed):
            state["matches"].append(best_match["key"])
            state["rounds_posted"].append(round_token)
            seen_set.add(best_match["key"])
            rounds_posted_set.add(round_token)
            save_seen_matches(state)
            print(
                f"[{league_name}] Postade omgångens match ({best_match['start_time']}): "
                f"{best_match['home']} mot {best_match['away']}"
            )


if __name__ == "__main__":
    run()
