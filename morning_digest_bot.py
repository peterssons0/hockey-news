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

ALL_CLUBS = [
    "Skellefteå", "Luleå", "Frölunda", "Färjestad", "Brynäs", "Björklöven",
    "HV71", "Linköping", "Malmö", "Rögle", "Timrå", "Växjö", "Örebro", "Djurgården",
    "Leksand", "MoDo", "AIK", "Södertälje", "Karlskoga", "Mora",
    "Västerås", "Nybro", "Kalmar", "Almtuna", "Östersund", "Oskarshamn",
    "Vimmerby", "Visby/Roma",
]

HARD_EXCLUDE = [
    "nhl", "ahl", "tre kronor", "jvm", "damkronorna", "sdhl", "u18",
]

SWEDISH_MONTHS = {
    1: "januari", 2: "februari", 3: "mars", 4: "april",
    5: "maj", 6: "juni", 7: "juli", 8: "augusti",
    9: "september", 10: "oktober", 11: "november", 12: "december",
}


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


def generate_morning_digest(articles, target_date):
    if not GROQ_API_KEY:
        print("Varning: GROQ_API_KEY saknas!")
        return None

    # Skicka upp till 25 artiklar från gårdagen till AI:n
    pool = articles[:25]
    articles_block = "\n\n".join(
        f"[{i}] ({a['source']}) {a['title']}\nIngress: {a['summary']}"
        for i, a in enumerate(pool)
    )

    date_label = f"{target_date.day} {SWEDISH_MONTHS[target_date.month]}"

    prompt = f"""Du är redaktör för en svensk hockey-Discord som följer SHL och HockeyAllsvenskan (säsongen 2026/2027).
Det är morgon och du ska skriva en snygg, lättläst morgonsammanfattning ("Gårdagens viktigaste hockeynyheter" för {date_label}).

UPPGIFT:
1. Gå igenom alla gårdagens artiklar nedan.
2. Välj ut de **3 till 5 viktigaste och mest snackade händelserna** inom SHL och HockeyAllsvenskan (t.ex. tunga matchresultat/vändningar, skadebesked, avstängningar, het tränar-/spelardebatt, krismöten eller stora övergångar).
3. Ratta bort kändisskvaller, relationsnyheter och tunna klickbeten.
4. Skriv sammanfattningen på rappt, initierat och trevligt sportspråk på svenska:
   - Börja med en kort, pigg morgonhälsning på 1 mening (t.ex. "God morgon! Här är det viktigaste du behöver ha koll på från gårdagens hockey-Sverige:").
   - Lista sedan de 3–5 utvalda nyheterna som snygga punktlistor med **fetstilt nyckelord/rubrik** i början av varje punkt följt av 1–2 korta meningar som förklarar vad som hänt och varför det spelar roll.
   - Avsluta med 1 kort sammanfattande kommentar inför dagen.
   - Hitta inte på några siffror, resultat eller citat som inte står i underlaget. Inga länkar i texten.

Svara ENDAST med giltig JSON i exakt detta format:
{{"should_post": true, "digest_text": "Din färdigformaterade morgonsammanfattning här..."}}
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
        "temperature": 0.5,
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
        text = re.sub(r"https?://\S+", "", text).strip()
        return text or None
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
        "title": f"Gårdagens viktigaste hockeynyheter ({date_label})",
        "description": digest_text,
        "color": 3447003,
        "footer": {"text": "Sammanställt från Hockeysverige & Expressen Hockey"},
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
