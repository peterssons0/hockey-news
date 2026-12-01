import os
import re
import html
import json
import hashlib
from datetime import datetime, timezone
import requests
import feedparser

WEBHOOK_URL = os.environ.get("DISCORD_NEWS_WEBHOOK_URL")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
DISCORD_BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN")
DISCORD_CHANNEL_ID = os.environ.get("DISCORD_CHANNEL_ID")
SEEN_FILE = "seen_articles.json"

MAX_POSTS_PER_DAY = 3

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

SKIP_TRANSFER_COACH_WORDS = [
    "klar för", "värvar", "rykte", "ryktas", "lämnar", "bryter",
    "skilda vägar", "lånas ut", "lånar", "förlänger", "nytt kontrakt",
    "skriver på", "skrivit på", "sparkas", "sparkad", "entledigas",
    "entledigad", "ny huvudtränare", "ny tränare", "tränarbyte",
]

HARD_NOISE_WORDS = [
    "nhl", "ahl", "tre kronor", "jvm", "damkronorna", "sdhl",
    "sänkte", "besegrade", "vann mot", "förlorade", "inför matchen",
]


def today_str():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def load_state():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return {
                "urls": set(data.get("urls", [])),
                "date": data.get("date", today_str()),
                "count": int(data.get("count", 0)),
            }
    return {"urls": set(), "date": today_str(), "count": 0}


def save_state(state):
    payload = {
        "urls": list(state["urls"])[-500:],
        "date": state["date"],
        "count": state["count"],
    }
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


def clean_text(raw):
    txt = html.unescape(re.sub(r"<[^>]+>", " ", raw or ""))
    txt = re.sub(r"\s*The post\s+.*?\s+appeared first on\s+.*$", "", txt, flags=re.I)
    txt = re.sub(r"\.\.\.+", "…", txt)
    return re.sub(r"\s+", " ", txt).strip()


def is_basic_candidate(title, summary):
    combined = f"{title} {summary}".lower()
    if any(w in combined for w in HARD_NOISE_WORDS):
        return False
    if any(w in title.lower() for w in SKIP_TRANSFER_COACH_WORDS):
        return False
    return (
        any(club.lower() in combined for club in ALL_CLUBS)
        or "shl" in combined
        or "hockeyallsvenskan" in combined
    )


def last_message_is_bot():
    if not DISCORD_BOT_TOKEN or not DISCORD_CHANNEL_ID:
        return False
    url = f"https://discord.com/api/v10/channels/{DISCORD_CHANNEL_ID}/messages?limit=1"
    headers = {"Authorization": f"Bot {DISCORD_BOT_TOKEN}"}
    try:
        r = requests.get(url, headers=headers, timeout=15)
        if not r.ok:
            print(f"Kunde inte läsa senaste kanalmeddelandet ({r.status_code}).")
            return False
        messages = r.json()
        if not messages:
            return False
        author = messages[0].get("author", {})
        return bool(author.get("bot")) or "webhook_id" in messages[0]
    except Exception as exc:
        print(f"Fel vid koll av senaste kanalmeddelande: {exc}")
        return False


def pick_and_write_with_ai(candidates):
    if not GROQ_API_KEY:
        print("Varning: GROQ_API_KEY saknas!")
        return None

    pool = candidates[-12:]
    articles_block = "\n\n".join(
        f"[{i}] Källa: {c['source']}\nRubrik: {c['title']}\nIngress: {clean_text(c['summary'])}"
        for i, c in enumerate(pool)
    )

    prompt = f"""Du är sportredaktör för en initierad svensk hockeychatt på Discord som följer SHL och HockeyAllsvenskan (säsongen 2026/2027).

Nedan får du en lista med nya artiklar. Din uppgift är att välja ut DEN MEST INTRESSANTA OCH RELEVANTA hockeynyheten att posta – eller svara med chosen_index = -1 om INGEN artikel håller måttet.

VAD SOM RÄKNAS SOM VIKTIGT & LÄSVÄRT (välj en sådan):
- Skadebesked, tunga avbräck eller viktiga comebacker.
- Avstängningar, disciplinärenden, domardebatt eller heta utspel mellan tränare/spelare.
- Formkriser, krismöten, taktiska förändringar, kedjeändringar eller power ranking / maktranking.
- Nyheter om topplag, heta publiklag eller matcher/besked som har stor sportslig påverkan i SHL eller HockeyAllsvenskan.
- Behandla alla klubbar i SHL och HockeyAllsvenskan likvärdigt – styr helt efter nyhetsvärde och sportslig tyngd.

VAD DU ALLTID SKA RATTA BORT (välj ALDRIG dessa, sätt chosen_index = -1 om bara sådana finns):
- Privatliv, kärleksliv, relationer, festskvaller eller kändisartiklar (t.ex. "hittat kärleken", "wingade på lagfest").
- Rena övergångar, nyförvärv, utlåningar eller tränarsparkningar (de hanteras redan av en separat transferbot).
- Tunna klickbeten eller utfyllnadsartiklar utan verkligt sportsligt nyhetsvärde.

OM DU VÄLJER EN ARTIKEL:
- Skriv `post_text`: ett snabbt, kaxigt och lättläst snackisinlägg på svenska (2–3 korta meningar) med naturlig snacketon och glimt i ögat.
- Utan rubrik, utan länk, utan standardfraser som "vad säger ni i chatten" och utan klyschor eller många emojis.
- Hitta inte på fakta som inte står i underlaget.

Svara ENDAST med giltig JSON i exakt detta format:
{{"chosen_index": 0, "reason": "kort motivering", "post_text": "Din snackistext här..."}}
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
        "temperature": 0.4,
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
        if not text:
            return None

        print(f"AI valde [{idx}] '{chosen['title']}' – Skäl: {reason}")
        return {
            "title": chosen["title"],
            "message": f"{text}\n{chosen['link']}",
        }
    except Exception as exc:
        print(f"Groq-fel vid urval/omskrivning: {exc}")
        return None


def post_to_channel(message_text):
    if not WEBHOOK_URL:
        print("Varning: DISCORD_NEWS_WEBHOOK_URL saknas!")
        return
    r = requests.post(WEBHOOK_URL, json={"content": message_text}, timeout=15)
    r.raise_for_status()


def run():
    state = load_state()
    current_day = today_str()
    if state["date"] != current_day:
        state["date"] = current_day
        state["count"] = 0

    first_run = len(state["urls"]) == 0
    candidates = []
    state_changed = False

    for feed_info in RSS_FEEDS:
        feed = feedparser.parse(feed_info["url"])
        for entry in reversed(feed.entries[:25]):
            title = html.unescape(entry.get("title", "")).strip()
            link = entry.get("link", "").strip()
            summary = entry.get("summary", "")
            if not title or not link:
                continue

            url_id = hashlib.md5(link.encode("utf-8")).hexdigest()
            if url_id in state["urls"]:
                continue

            state["urls"].add(url_id)
            state_changed = True

            if not first_run and is_basic_candidate(title, summary):
                candidates.append({
                    "source": feed_info["source"],
                    "title": title,
                    "link": link,
                    "summary": summary,
                })

    if first_run:
        print("Första körningen klar: befintliga artiklar sparade som baslinje.")
    elif last_message_is_bot():
        print("Senaste meddelandet i kanalen är redan från bot/webhook – väntar på svar innan nästa post.")
    elif state["count"] < MAX_POSTS_PER_DAY and candidates:
        result = pick_and_write_with_ai(candidates)
        if result:
            post_to_channel(result["message"])
            state["count"] += 1
            print(f"Postade ({state['count']}/{MAX_POSTS_PER_DAY}): {result['title']}")
    else:
        print("Inget nytt att posta idag eller dagstaket nått.")

    if state_changed or state["count"] > 0:
        save_state(state)


if __name__ == "__main__":
    run()
