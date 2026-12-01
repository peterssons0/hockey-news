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

PRIORITY_TEAMS = [
    "Skellefteå", "Djurgården", "Frölunda", "Färjestad", "Luleå", "Brynäs", "AIK"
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

SKIP_NOISE_WORDS = [
    "nhl", "ahl", "tre kronor", "jvm", "damkronorna", "sdhl",
    "sänkte", "besegrade", "vann mot", "förlorade", "inför matchen",
    "podden", "studio", "betyg", "intervju", "porträtt", "krönika",
    "säger i stor intervju", "berättar om hur",
    "kärleken", "hittat kärleken", "flickvän", "flickvännen", "pojkvän",
    "pojkvännen", "dejtar", "förlovad", "bröllop", "bebis",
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


def is_interesting_article(title, summary):
    combined = f"{title} {summary}".lower()
    if any(w in combined for w in SKIP_NOISE_WORDS):
        return False
    if any(w in title.lower() for w in SKIP_TRANSFER_COACH_WORDS):
        return False
    return (
        any(club.lower() in combined for club in ALL_CLUBS)
        or "shl" in combined
        or "hockeyallsvenskan" in combined
        or "power ranking" in combined
        or "maktranking" in combined
    )


def score_article(title, summary):
    combined = f"{title} {summary}".lower()
    score = 1
    for team in PRIORITY_TEAMS:
        if team.lower() in combined:
            score += 2
    if any(w in combined for w in ["besked", "tvingas", "chock", "avstängd", "skada", "kris", "slutspel", "toppmöte", "beslut"]):
        score += 2
    if any(w in combined for w in ["power ranking", "maktranking"]):
        score += 3
    return score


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


def rewrite_with_ai(source, title, summary, link):
    cleaned = clean_text(summary)
    fallback = f"{cleaned}\n{link}"
    if not GROQ_API_KEY:
        print("Varning: GROQ_API_KEY saknas, använder fallback.")
        return fallback

    prompt = (
        "Du är redaktör för en hockeychatt på Discord om SHL och HockeyAllsvenskan. "
        "Om artikeln främst handlar om privatliv, kärleksliv, relationer eller kändisskvaller utan tydlig sportslig/hockeymässig relevans (som form, spel, tabell, trupp, skada eller match), svara ENDAST med ordet SKIP.\n\n"
        "Annars skriver du ett snabbt, kaxigt och lättläst snackisinlägg på svenska utan rubrik och utan länk i 2–3 korta meningar "
        "med naturlig snacketon och glimt i ögat. Avsluta inte med någon standardfras som 'vad säger ni i chatten' eller liknande, "
        "och undvik klyschor och många emojis. Hitta inte på fakta som inte står i underlaget.\n\n"
        f"Källa: {source}\n"
        f"Rubrik: {title}\n"
        f"Underlag: {cleaned}"
    )

    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": "openai/gpt-oss-120b",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.7,
    }

    try:
        r = requests.post(url, headers=headers, json=payload, timeout=20)
        if not r.ok:
            print(f"Groq HTTP {r.status_code}: {r.text[:300]}")
            return fallback
        data = r.json()
        text = data["choices"][0]["message"]["content"].strip()
        if text.strip().upper() == "SKIP":
            return None
        text = re.sub(r"^\*\*.*?\*\*\s*\n+", "", text)
        return f"{text}\n{link}"
    except Exception as exc:
        print(f"Groq-fel, använder fallback: {exc}")
        return fallback


def post_to_channel(message_text):
    if not WEBHOOK_URL:
        print("Varning: DISCORD_NEWS_WEBHOOK_URL saknas!")
        return
    payload = {
        "content": message_text,
    }
    r = requests.post(WEBHOOK_URL, json=payload, timeout=15)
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

            if not first_run and is_interesting_article(title, summary):
                candidates.append({
                    "source": feed_info["source"],
                    "title": title,
                    "link": link,
                    "summary": summary,
                    "score": score_article(title, summary),
                })

    if first_run:
        print("Första körningen klar: befintliga artiklar sparade som baslinje.")
    elif last_message_is_bot():
        print("Senaste meddelandet i kanalen är redan från bot/webhook – väntar på svar innan nästa post.")
    elif state["count"] < MAX_POSTS_PER_DAY and candidates:
        candidates.sort(key=lambda x: x["score"], reverse=True)
        posted = False
        for best in candidates:
            msg = rewrite_with_ai(best["source"], best["title"], best["summary"], best["link"])
            if not msg:
                print(f"AI hoppade över snackis/ej hockey: {best['title']}")
                continue
            post_to_channel(msg)
            state["count"] += 1
            posted = True
            print(f"Postade ({state['count']}/{MAX_POSTS_PER_DAY}): {best['title']}")
            break
        if not posted:
            print("Kandidater fanns men alla ratades av AI-filtret.")
    else:
        print("Inget nytt att posta idag eller dagstaket nått.")

    if state_changed or state["count"] > 0:
        save_state(state)


if __name__ == "__main__":
    run()
