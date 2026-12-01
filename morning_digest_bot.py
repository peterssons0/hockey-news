import os
import re
import html
import json
import calendar
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests
import feedparser

WEBHOOK_URL = os.environ.get("DISCORD_NEWS_WEBHOOK_URL")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
STATE_FILE = "seen_digest.json"
STOCKHOLM_TZ = ZoneInfo("Europe/Stockholm")

RSS_FEEDS = [
    {"source": "Hockeysverige", "url": "https://hockeysverige.se/feed/"},
    {"source": "Expressen Hockey", "url": "https://feeds.expressen.se/sport/hockey/"},
]

SHL_CLUBS = [
    "Skellefteå", "Luleå", "Frölunda", "Färjestad", "Brynäs", "Björklöven",
    "HV71", "Linköping", "Malmö", "Rögle", "Timrå", "Växjö", "Örebro", "Djurgården",
]

HA_CLUBS = [
    "Leksand", "MoDo", "AIK", "Södertälje", "Karlskoga", "Mora",
    "Västerås", "Nybro", "Kalmar", "Almtuna", "Östersund", "Oskarshamn",
    "Vimmerby", "Visby/Roma",
]

ALL_CLUBS = SHL_CLUBS + HA_CLUBS

HARD_EXCLUDE = [
    "nhl", "ahl", "tre kronor", "jvm", "damkronorna", "sdhl", "u18",
]

SWEDISH_MONTHS = {
    1: "januari", 2: "februari", 3: "mars", 4: "april",
    5: "maj", 6: "juni", 7: "juli", 8: "augusti",
    9: "september", 10: "oktober", 11: "november", 12: "december",
}

SWEDISH_WEEKDAYS = [
    "måndag", "tisdag", "onsdag", "torsdag", "fredag", "lördag", "söndag"
]


def now_stockholm():
    return datetime.now(STOCKHOLM_TZ)


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"last_posted_for_date": ""}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def clean_text(raw):
    txt = html.unescape(re.sub(r"<[^>]+>", " ", str(raw or "")))
    txt = re.sub(r"\s*The post\s+.*?\s+appeared first on\s+.*$", "", txt, flags=re.I)
    txt = re.sub(r"\.\.\.+", "…", txt)
    return re.sub(r"\s+", " ", txt).strip()


def entry_stockholm_date(entry):
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    ts = calendar.timegm(parsed)
    dt = datetime.fromtimestamp(ts, tz=ZoneInfo("UTC")).astimezone(STOCKHOLM_TZ)
    return dt.date()


def is_relevant_league_article(title, summary):
    combined = f"{title} {summary}".lower()
    if any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", combined) for w in HARD_EXCLUDE):
        return False
    return (
        any(club.lower() in combined for club in ALL_CLUBS)
        or "shl" in combined
        or "hockeyallsvenskan" in combined
    )


def collect_yesterdays_articles(target_date):
    articles = []
    seen_titles = set()

    for feed_info in RSS_FEEDS:
        feed = feedparser.parse(feed_info["url"])
        for entry in feed.entries[:60]:
            pub_date = entry_stockholm_date(entry)
            if pub_date != target_date:
                continue

            title = clean_text(entry.get("title", ""))
            summary = clean_text(entry.get("summary", ""))
            link = entry.get("link", "").strip()
            if not title or not link:
                continue

            sig = re.sub(r"[^a-zåäö0-9]", "", title.lower())[:35]
            if sig in seen_titles:
                continue
            seen_titles.add(sig)

            if is_relevant_league_article(title, summary):
                articles.append({
                    "source": feed_info["source"],
                    "title": title,
                    "summary": summary[:320],
                    "link": link,
                })

    return articles


def sanitize_digest_text(text, source_corpus):
    text = re.sub(r"https?://\S+", "", text).strip()
    corpus_lower = source_corpus.lower()

    # Om modellen ändå hittade på en position eller ledarroll som inte nämns i källmaterialet, ersätt den
    role_replacements = [
        (r"\bFörsvararen\b", "försvar", "Han"),
        (r"\bförsvararen\b", "försvar", "han"),
        (r"\bBacken\b", "back", "Han"),
        (r"\bbacken\b", "back", "han"),
        (r"\bForwarden\b", "forward", "Han"),
        (r"\bforwarden\b", "forward", "han"),
        (r"\bMålvakten\b", "målvakt", "Spelaren"),
        (r"\bmålvakten\b", "målvakt", "spelaren"),
        (r"\bsom sportchef\b", "sportchef", ""),
        (r"\bsom ny sportchef\b", "sportchef", ""),
        (r"\bsom huvudtränare\b", "tränare", ""),
        (r"\bsom ny huvudtränare\b", "tränare", ""),
        (r"\bsom ny tränare\b", "tränare", ""),
    ]
    for pattern, root_word, replacement in role_replacements:
        if root_word not in corpus_lower:
            text = re.sub(pattern, replacement, text)

    text = re.sub(r" {2,}", " ", text)

    # Ta bort eventuella avslutande pepp-rader efter sista punkten
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    bullet_lines = [line for line in lines if line.startswith("•")]
    if bullet_lines:
        return "\n\n".join(bullet_lines)

    text = re.sub(r"\n(•\s)", r"\n\n\1", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def generate_morning_digest(articles, target_date):
    if not GROQ_API_KEY:
        print("Varning: GROQ_API_KEY saknas!")
        return None

    pool = articles[:25]
    articles_block = "\n\n".join(
        f"[{i}] ({a['source']}) {a['title']}\nIngress: {a['summary']}"
        for i, a in enumerate(pool)
    )

    today_dt = now_stockholm()
    weekday_name = SWEDISH_WEEKDAYS[today_dt.weekday()]
    date_label = f"{target_date.day} {SWEDISH_MONTHS[target_date.month]}"

    shl_str = ", ".join(SHL_CLUBS)
    ha_str = ", ".join(HA_CLUBS)

    prompt = f"""Du är sportredaktör för en initierad svensk hockey-Discord som följer SHL och HockeyAllsvenskan (säsongen 2026/2027).
Det är {weekday_name} morgon och du ska skriva en superkoncis, faktatrogen och lättläst morgonbriefing över gårdagens viktigaste hockeynyheter ({date_label}).

AKTUELL SERIEINDELNING 2026/2027 (FÖLJ DENNA STRIKT):
- SHL-lag (14 st): {shl_str}
- HockeyAllsvenskan-lag (14 st): {ha_str}
(Björklöven spelar i SHL. Leksand och MoDo spelar i HockeyAllsvenskan.)

UPPGIFT:
1. Välj ut de **3 till 4 viktigaste händelserna** från gårdagen (t.ex. tunga matchresultat, skadebesked, avstängningar, het debatt eller stora övergångar).
2. Ratta bort kändisskvaller, relationsnyheter och tunna klickbeten.
3. Formatera texten exakt så här (inga hälsningsfraser och INGEN avslutande pepp-mening som "Lycka till på isen"):
   - Endast punktlistor separerade med tomrad (`\\n\\n`).
   - Varje punkt ska följa mönstret:
     `• **Kort kärnfull rubrik (Liga)** – 1–2 korta, knivskarpa meningar.`

STRIKTA FAKTARELGER (FÅR ALDRIG BRYTAS):
- **Ändra aldrig tidsramar eller fakta:** Om källan säger "borta året ut", skriv "borta året ut" – skriv ALDRIG "missar resten av säsongen".
- **Skilj på rykte och klart:** Om en spelare bara förhandlar eller ryktas till en klubb, skriv det tydligt i rubriken (t.ex. `• **Björklöven i slutförhandlingar med Maxime Fortier (SHL)** – ...`), aldrig som att det redan är klart.
- **Gissa ALDRIG spelarpositioner eller ledarroller:** Skriv ALDRIG "försvararen", "backen", "forwarden", "målvakten", "sportchef" eller "huvudtränare" om titeln inte står bokstavligen i underlaget – skriv t.ex. "tar över i Djurgården" i stället för att gissa titel.
- **Stava namn exakt som i källan:** Ändra aldrig stavning på förnamn eller efternamn (t.ex. skriv "Tristen", inte "Tristan").
- **Ingen upprepning mellan rubrik och text:** Meningen efter tankstrecket ska tillföra ny detalj eller kontext ur ingressen, inte bara upprepa rubriken med andra ord.
- **Rätt liga:** Kontrollera alltid mot listorna ovan så inget lag hamnar i fel liga. Inga länkar i texten.

Svara ENDAST med giltig JSON i exakt detta format:
{{"should_post": true, "digest_text": "• **Rubrik 1 (SHL)** – Text...\\n\\n• **Rubrik 2 (HockeyAllsvenskan)** – Text..."}}
eller om det inte fanns minst 2 vettiga SHL/HA-nyheter igår:
{{"should_post": false, "digest_text": ""}}

Gårdagens artiklar ({date_label}):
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
        "temperature": 0.15,
        "response_format": {"type": "json_object"},
    }

    try:
        r = requests.post(url, headers=headers, json=payload, timeout=30)
        if not r.ok:
            print(f"Groq HTTP {r.status_code}: {r.text[:300]}")
            return None
        parsed = json.loads(r.json()["choices"][0]["message"]["content"])
        if not parsed.get("should_post"):
            print("AI bedömde att gårdagen hade för få tunga nyheter.")
            return None
        text = parsed.get("digest_text", "").strip()
        if not text:
            return None
        return sanitize_digest_text(text, articles_block)
    except Exception as exc:
        print(f"Groq-fel vid morgonbriefing: {exc}")
        return None


def post_digest_embed(digest_text, target_date):
    if not WEBHOOK_URL:
        print("Varning: DISCORD_NEWS_WEBHOOK_URL saknas!")
        return

    date_label = f"{target_date.day} {SWEDISH_MONTHS[target_date.month]}"
    if len(digest_text) > 3900:
        digest_text = digest_text[:3897].rsplit(" ", 1)[0] + "…"

    embed = {
        "author": {"name": "☕ MORGONKOLLEN • SHL & HockeyAllsvenskan"},
        "title": f"Gårdagens viktigaste nyheter – {date_label}",
        "description": digest_text,
        "color": 3447003,
        "footer": {"text": "Hockeysverige & Expressen Hockey"},
    }

    r = requests.post(WEBHOOK_URL, json={"embeds": [embed]}, timeout=15)
    r.raise_for_status()


def run():
    state = load_state()
    yesterday = (now_stockholm() - timedelta(days=1)).date()
    yesterday_str = yesterday.strftime("%Y-%m-%d")

    if state.get("last_posted_for_date") == yesterday_str:
        print(f"Morgonbriefing för {yesterday_str} är redan postad.")
        return

    articles = collect_yesterdays_articles(yesterday)
    print(f"Hittade {len(articles)} relevanta artiklar från {yesterday_str}.")

    if len(articles) < 2:
        print("För få artiklar från gårdagen för att skapa en morgonbriefing.")
        return

    digest = generate_morning_digest(articles, yesterday)
    if not digest:
        return

    post_digest_embed(digest, yesterday)
    state["last_posted_for_date"] = yesterday_str
    save_state(state)
    print(f"Postade morgonbriefing för {yesterday_str}!")


if __name__ == "__main__":
    run()
