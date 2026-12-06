import os
import re
import html
import json
import hashlib
import calendar
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests
import feedparser

WEBHOOK_URL = os.environ.get("DISCORD_NEWS_WEBHOOK_URL")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
SEEN_FILE = "seen_articles.json"
STOCKHOLM_TZ = ZoneInfo("Europe/Stockholm")

MAX_POSTS_PER_DAY = 2
COOLDOWN_MINUTES = 150
LOOKBACK_HOURS = 14
ACTIVE_HOUR_START = 6
ACTIVE_HOUR_END = 22

RSS_FEEDS = [
    {"source": "Hockeysverige", "url": "https://hockeysverige.se/feed/"},
    {"source": "Expressen Hockey", "url": "https://feeds.expressen.se/sport/hockey/"},
    {"source": "HockeyNews", "url": "https://hockeynews.se/rss"},
]

SHL_CLUBS = [
    "Skellefteå", "Luleå", "Frölunda", "Färjestad", "Brynäs", "Björklöven",
    "HV71", "Linköping", "Malmö", "Rögle", "Timrå", "Växjö", "Örebro", "Djurgården",
]

HA_CLUBS = [
    "Leksand", "MoDo", "AIK", "Södertälje", "Karlskoga", "Mora",
    "Västerås", "Nybro", "Kalmar", "Almtuna", "Östersund", "Oskarshamn",
    "Vimmerby", "Visby/Roma", "Tingsryd",
]

SKIP_TRANSFER_COACH_WORDS = [
    "klar för", "värvar", "rykte", "ryktas", "lämnar", "bryter",
    "skilda vägar", "lånas ut", "lånar", "förlänger", "nytt kontrakt",
    "skriver på", "skrivit på", "sparkas", "sparkad", "entledigas",
    "entledigad", "ny huvudtränare", "ny tränare", "tränarbyte",
]

HARD_NOISE_WORDS = [
    "nhl", "ahl", "tre kronor", "jvm", "damkronorna", "sdhl", "u18",
    "sänkte", "besegrade", "vann mot", "förlorade", "inför matchen",
    "serieledare", "serieledning", "krossade", "överkörde",
    "fann kärleken", "kärlekslycka", "lagfesten", "bröllop", "bebislycka",
]


def now_stockholm():
    return datetime.now(STOCKHOLM_TZ)


def today_str():
    return now_stockholm().strftime("%Y-%m-%d")


def load_state():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return {
                "urls": set(data.get("urls", [])),
                "date": data.get("date", today_str()),
                "count": int(data.get("count", 0)),
                "last_post_at": data.get("last_post_at", ""),
            }
    return {
        "urls": set(),
        "date": today_str(),
        "count": 0,
        "last_post_at": "",
    }


def save_state(state):
    payload = {
        "urls": list(state["urls"])[-500:],
        "date": state["date"],
        "count": state["count"],
        "last_post_at": state.get("last_post_at", ""),
    }
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


def clean_text(raw):
    txt = html.unescape(re.sub(r"<[^>]+>", " ", str(raw or "")))
    txt = re.sub(r"\s*The post\s+.*?\s+appeared first on\s+.*$", "", txt, flags=re.I)
    txt = re.sub(r"\s*ANNONS:.*$", "", txt, flags=re.I)
    txt = re.sub(r"\.\.\.+", "…", txt)
    txt = re.sub(r"\s+([.,!?])", r"\1", txt)
    return re.sub(r"\s+", " ", txt).strip()


def clean_post_copy(text):
    text = re.sub(r"\s+i Allsvenskan\b", " i HockeyAllsvenskan", text)
    text = re.sub(r"\bAllsvenskan\b", "HockeyAllsvenskan", text)
    text = re.sub(r"\bHockeyAllsvenskanAllsvenskan\b", "HockeyAllsvenskan", text)
    text = re.sub(r"!+", ".", text)
    return re.sub(r"\s+", " ", text).strip()


def entry_stockholm_dt(entry):
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    ts = calendar.timegm(parsed)
    return datetime.fromtimestamp(ts, tz=ZoneInfo("UTC")).astimezone(STOCKHOLM_TZ)


def is_filtered_out(title, summary, link):
    combined = f"{title} {summary}"
    lowered = f"{combined} {link}".lower()
    if "✓" in combined or "✔" in combined:
        return True
    if any(w in lowered for w in [
        "systemförslag", "stryktipset", "powerplay-tips",
        "bomben-tips", "svenska spel", "speltips", "oddset",
        "/speltips/", "bara kan sluta på ett sätt enligt mig",
        "kvällens rek", "dagens dubbel", "målsnålt", "över/under",
    ]):
        return True
    if len(summary.strip()) < 45:
        return True
    return False


def detect_league_and_candidate(title, summary, link, tags_text):
    combined = f"{title} {summary}".lower()
    meta = f"{combined} {link} {tags_text}".lower()

    if any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", combined) for w in HARD_NOISE_WORDS):
        return False, ""
    if any(w in title.lower() for w in SKIP_TRANSFER_COACH_WORDS):
        return False, ""

    is_ha = (
        "hockeyallsvenskan" in meta
        or any(re.search(rf"\b{re.escape(c.lower())}\b", combined) for c in HA_CLUBS)
    )
    is_shl = (
        re.search(r"\bshl\b", meta) is not None
        or any(re.search(rf"\b{re.escape(c.lower())}\b", combined) for c in SHL_CLUBS)
    )

    if is_ha and not is_shl:
        return True, "HockeyAllsvenskan"
    if is_shl:
        return True, "SHL"
    return False, ""


def preserve_original_proper_nouns(text, orig_title, orig_summary):
    """Förhindrar att AI:n ändrar stavning på namn i underlaget."""
    title_caps = re.findall(r"\b[A-ZÅÄÖ][a-zåäöéü-]{2,}\b", orig_title)
    orig_caps = title_caps + re.findall(r"\b[A-ZÅÄÖ][a-zåäöéü-]{2,}\b", orig_summary)
    orig_set = set(orig_caps)

    def repl(match):
        word = match.group(0)
        for t_w in title_caps:
            if t_w != word and len(t_w) == len(word) and sum(a != b for a, b in zip(t_w, word)) == 1:
                return t_w
        if word in orig_set:
            return word
        for orig_w in orig_caps:
            if len(orig_w) == len(word) and sum(a != b for a, b in zip(orig_w, word)) == 1:
                return orig_w
        return word

    return re.sub(r"\b[A-ZÅÄÖ][a-zåäöéü-]{2,}\b", repl, text)


def cooldown_active(last_post_at_str, now_dt):
    if not last_post_at_str:
        return False
    try:
        last_dt = datetime.fromisoformat(last_post_at_str)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=STOCKHOLM_TZ)
        elapsed_minutes = (now_dt - last_dt).total_seconds() / 60.0
        if elapsed_minutes < COOLDOWN_MINUTES:
            print(f"Cooldown aktiv ({int(elapsed_minutes)}/{COOLDOWN_MINUTES} min sedan senaste post).")
            return True
    except Exception:
        pass
    return False


def pick_and_write_with_ai(candidates):
    if not GROQ_API_KEY:
        print("Varning: GROQ_API_KEY saknas!")
        return None

    pool = candidates[-15:]
    articles_block = "\n\n".join(
        f"[{i}] [{c['league']}] Källa: {c['source']}\nRubrik: {c['title']}\nIngress: {c['summary'][:360]}"
        for i, c in enumerate(pool)
    )

    shl_str = ", ".join(SHL_CLUBS)
    ha_str = ", ".join(HA_CLUBS)

    prompt = f"""Du är sportredaktör för en initierad svensk hockeychatt på Discord som följer SHL och HockeyAllsvenskan (säsongen 2026/2027).

AKTUELL SERIEINDELNING 2026/2027 (FÖLJ DENNA STRIKT):
- SHL-lag (14 st): {shl_str}
- HockeyAllsvenskan-lag (14 st): {ha_str}
(Björklöven spelar i SHL. Leksand och MoDo spelar i HockeyAllsvenskan.)

Välj ut DEN MEST INTRESSANTA OCH RELEVANTA hockeynyheten att posta – eller svara med chosen_index = -1 om INGEN artikel håller måttet.

VAD SOM RÄKNAS SOM VIKTIGT & LÄSVÄRT:
- Skadebesked, tunga avbräck eller viktiga comebacker.
- Avstängningar, disciplinärenden, domardebatt eller heta utspel mellan tränare/spelare.
- Formkriser, krismöten, taktiska förändringar, kedjeändringar eller power ranking / maktranking.
- Nyheter med tydligt snackvärde i SHL eller HockeyAllsvenskan (inte vanliga matchresultat eller tabellägen).

VAD DU ALLTID SKA RATTA BORT (sätt chosen_index = -1 om bara sådana finns):
- Privatliv, kärleksliv, relationer, festskvaller eller kändisartiklar.
- Speltips, oddsförslag eller rekar.
- Rena övergångar, nyförvärv, utlåningar eller tränarsparkningar (hanteras redan av en separat transferbot).
- Vanliga matchreferat/resultatnotiser eller tunna klickbeten utan verkligt snackvärde.

OM DU VÄLJER EN ARTIKEL:
- Skriv `post_text`: en kort, saklig och lättläst sammanfattning på svenska (1–2 korta meningar) utan klyschor, utan utropstecken och utan utfyllnadsfraser som "Det blir tufft för resten av ligan!".
- Skriv alltid fullständigt "HockeyAllsvenskan" (aldrig bara "Allsvenskan").
- **FAKTAREGLER:** Hitta inte på fakta, ändra inte tidsramar, gissa aldrig spelarpositioner om det inte står i underlaget och ändra aldrig stavningen på namn.

Svara ENDAST med giltig JSON i exakt detta format:
{{"chosen_index": 0, "reason": "kort motivering", "post_text": "Kort och saklig text..."}}
eller om ingen passar:
{{"chosen_index": -1, "reason": "Ingen sportsligt relevant nyhet", "post_text": ""}}

Artiklar:
{articles_block}
"""

    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": "openai/gpt-oss-120b",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
    }

    try:
        r = requests.post(url, headers=headers, json=payload, timeout=25)
        if not r.ok:
            print(f"Groq HTTP {r.status_code}: {r.text[:300]}")
            return None
        raw_text = r.json()["choices"][0]["message"]["content"]
        parsed = json.loads(raw_text)

        idx = int(parsed.get("chosen_index", -1))
        reason = parsed.get("reason", "")
        if idx < 0 or idx >= len(pool):
            print(f"AI valde ingen artikel ({reason}).")
            return None

        chosen = pool[idx]
        text = parsed.get("post_text", "").strip()
        text = re.sub(r"^\*\*.*?\*\*\s*\n+", "", text)
        text = preserve_original_proper_nouns(text, chosen["title"], chosen["summary"])
        text = clean_post_copy(text)
        if not text:
            return None

        embed = {
            "author": {"name": f"📰 {chosen['league'].upper()}"},
            "title": chosen["title"],
            "url": chosen["link"],
            "description": text,
            "color": 15105570 if chosen["league"] == "SHL" else 3447003,
            "footer": {"text": f"Källa: {chosen['source']}"},
        }

        print(f"AI valde [{idx}] [{chosen['league']}] '{chosen['title']}' – Skäl: {reason}")
        return {
            "url_id": chosen["url_id"],
            "title": chosen["title"],
            "embed": embed,
        }
    except Exception as exc:
        print(f"Groq-fel vid urval/omskrivning: {exc}")
        return None


def post_to_channel(embed):
    webhook = (WEBHOOK_URL or "").strip()
    if not webhook:
        print("Varning: DISCORD_NEWS_WEBHOOK_URL saknas!")
        return False
    try:
        r = requests.post(webhook, json={"embeds": [embed]}, timeout=15)
        r.raise_for_status()
        return True
    except Exception as exc:
        print(f"Kunde inte posta till Discord: {exc}")
        return False


def run():
    state = load_state()
    now_dt = now_stockholm()
    is_manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

    if not is_manual and not (ACTIVE_HOUR_START <= now_dt.hour < ACTIVE_HOUR_END):
        print(f"Utanför aktiv tid ({now_dt.strftime('%H:%M')}, aktivt {ACTIVE_HOUR_START:02d}:00–{ACTIVE_HOUR_END:02d}:00).")
        return

    current_day = now_dt.strftime("%Y-%m-%d")
    if state["date"] != current_day:
        state["date"] = current_day
        state["count"] = 0

    first_run = len(state["urls"]) == 0
    cutoff = now_dt - timedelta(hours=LOOKBACK_HOURS)
    per_source = {f["source"]: [] for f in RSS_FEEDS}
    seen_titles = set()
    state_changed = False

    for feed_info in RSS_FEEDS:
        try:
            feed = feedparser.parse(feed_info["url"])
        except Exception as exc:
            print(f"Kunde inte läsa RSS ({feed_info['source']}): {exc}")
            continue

        for entry in reversed(feed.entries[:50]):
            title = clean_text(entry.get("title", ""))
            link = entry.get("link", "").strip()
            summary = clean_text(entry.get("summary", ""))
            tags_text = " ".join(t.get("term", "") for t in entry.get("tags", []))
            if not title or not link:
                continue

            url_id = hashlib.md5(link.encode("utf-8")).hexdigest()
            if url_id in state["urls"]:
                continue

            if first_run:
                state["urls"].add(url_id)
                state_changed = True
                continue

            pub_dt = entry_stockholm_dt(entry)
            if pub_dt and pub_dt < cutoff:
                continue

            if is_filtered_out(title, summary, link):
                continue

            sig = re.sub(r"[^a-zåäö0-9]", "", title.lower())[:35]
            if sig in seen_titles:
                continue

            relevant, league = detect_league_and_candidate(title, summary, link, tags_text)
            if relevant:
                seen_titles.add(sig)
                per_source[feed_info["source"]].append({
                    "url_id": url_id,
                    "source": feed_info["source"],
                    "league": league,
                    "title": title,
                    "link": link,
                    "summary": summary,
                })

    candidates = []
    lists = list(per_source.values())
    max_len = max((len(lst) for lst in lists), default=0)
    for idx in range(max_len):
        for lst in lists:
            if idx < len(lst):
                candidates.append(lst[idx])

    if first_run:
        print("Första körningen klar: befintliga artiklar sparade som baslinje.")
    elif state["count"] >= MAX_POSTS_PER_DAY:
        print(f"Dagstaket ({MAX_POSTS_PER_DAY}) nått för idag.")
    elif cooldown_active(state.get("last_post_at", ""), now_dt):
        pass
    elif candidates:
        print(f"Hittade {len(candidates)} osedda snackiskandidater från senaste {LOOKBACK_HOURS} timmarna.")
        result = pick_and_write_with_ai(candidates)
        if result and post_to_channel(result["embed"]):
            state["urls"].add(result["url_id"])
            state["count"] += 1
            state["last_post_at"] = now_dt.isoformat()
            state_changed = True
            print(f"Postade ({state['count']}/{MAX_POSTS_PER_DAY}): {result['title']}")
    else:
        print("Inget nytt att posta idag.")

    if state_changed or state["count"] > 0:
        save_state(state)


if __name__ == "__main__":
    run()
