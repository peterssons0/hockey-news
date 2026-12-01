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
    txt = re.sub(r"\s+([.,!?])", r"\1", txt)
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
                    "summary": summary,
                    "link": link,
                })

    return articles


def select_and_proofread_with_ai(articles):
    if not GROQ_API_KEY:
        print("Varning: GROQ_API_KEY saknas!")
        return []

    pool = articles[:25]
    articles_block = "\n\n".join(
        f"[{i}] ({a['source']}) Rubrik: {a['title']}\nIngress: {a['summary'][:360]}"
        for i, a in enumerate(pool)
    )

    prompt = f"""Du är sportredaktör för en svensk hockey-Discord som följer SHL och HockeyAllsvenskan.
Din uppgift är att välja ut de **4 viktigaste nyhetsartiklarna** från listan nedan (eller 3 om färre är riktigt bra) och enbart rättstava uppenbara slarvfel i rubrik/ingress.

URVAL:
- Prioritera tunga skadebesked, avstängningar, tränarbyten, stora övergångar/slutförhandlingar, viktiga matchresultat eller het sportslig debatt.
- Undvik dubbletter om samma händelse (välj den artikel med tydligast ingress).
- Ratta bort kändisskvaller, relationsnyheter och tunna klickbeten.

KORREKTURREGEL (MYCKET VIKTIGT):
- Behåll originaltexten i rubrik och ingress i princip ordagrant.
- Du får ENDAST rätta rena stavfel, saknade ord eller grammatiska slarvfel från tidningen (t.ex. "Nu är den Mikael" -> "Nu är Mikael").
- Du får ALDRIG korta ner, omformulera, lägga till fakta, ändra tidsramar ("året ut" måste förbli "året ut") eller gissa spelarroller.

Svara ENDAST med giltig JSON i exakt detta format:
{{
  "items": [
    {{"index": 0, "title": "Rättstavad rubrik", "summary": "Rättstavad ingress"}},
    {{"index": 3, "title": "Rättstavad rubrik", "summary": "Rättstavad ingress"}}
  ]
}}
(Om färre än 2 vettiga artiklar finns, svara {{"items": []}}.)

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
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }

    try:
        r = requests.post(url, headers=headers, json=payload, timeout=25)
        if not r.ok:
            print(f"Groq HTTP {r.status_code}: {r.text[:300]}")
            return []
        parsed = json.loads(r.json()["choices"][0]["message"]["content"])
        raw_items = parsed.get("items", [])
        chosen = []
        used = set()
        for item in raw_items:
            idx = item.get("index")
            if isinstance(idx, int) and 0 <= idx < len(pool) and idx not in used:
                used.add(idx)
                orig = pool[idx]
                title = clean_text(item.get("title") or orig["title"]).rstrip(".")
                summary = clean_text(item.get("summary") or orig["summary"])
                chosen.append({"title": title, "summary": summary})
        return chosen[:4]
    except Exception as exc:
        print(f"Groq-fel vid urval/korrektur: {exc}")
        return []


def format_digest(chosen_items):
    blocks = []
    for item in chosen_items:
        title = item["title"]
        body = item["summary"]
        if len(body) > 360:
            body = body[:357].rsplit(" ", 1)[0] + "…"
        if body:
            blocks.append(f"• **{title}**\n{body}")
        else:
            blocks.append(f"• **{title}**")
    return "\n\n".join(blocks)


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

    chosen = select_and_proofread_with_ai(articles)
    if len(chosen) < 2:
        print("AI hittade för få tunga nyheter.")
        return

    digest = format_digest(chosen)
    post_digest_embed(digest, yesterday)
    state["last_posted_for_date"] = yesterday_str
    save_state(state)
    print(f"Postade morgonbriefing för {yesterday_str} ({len(chosen)} nyheter)!")


if __name__ == "__main__":
    run()
