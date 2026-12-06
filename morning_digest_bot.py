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
    {"source": "Hockeysverige", "url": "https://hockeysverige.se/feed/", "default_league": ""},
    {"source": "Expressen Hockey", "url": "https://feeds.expressen.se/sport/hockey/", "default_league": ""},
    {"source": "HockeyNews", "url": "https://hockeynews.se/rss", "default_league": ""},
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

HARD_EXCLUDE = [
    "nhl", "ahl", "stanley cup", "tre kronor", "jvm", "u20", "u18",
    "damkronorna", "sdhl", "fann kärleken", "kärlekslycka",
    "lagfesten", "bröllop", "bebislycka", "sillyrummet", "silly-svepet",
    "krönika", "betyg", "podden", "studio",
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
            data = json.load(f)
            data.setdefault("last_posted_for_date", "")
            data.setdefault("sent_links", [])
            return data
    return {"last_posted_for_date": "", "sent_links": []}


def save_state(state):
    state["sent_links"] = state.get("sent_links", [])[-150:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def clean_text(raw):
    txt = html.unescape(re.sub(r"<[^>]+>", " ", str(raw or "")))
    txt = re.sub(r"\s*The post\s+.*?\s+appeared first on\s+.*$", "", txt, flags=re.I)
    txt = re.sub(r"\s*ANNONS:.*$", "", txt, flags=re.I)
    txt = re.sub(r"\.\.\.+", "…", txt)
    txt = re.sub(r"\s+([.,!?])", r"\1", txt)
    txt = re.sub(r"\bNu är det ([A-ZÅÄÖ][a-zåäö]+)", r"Nu är \1", txt)
    txt = re.sub(r"\bNu är den ([A-ZÅÄÖ][a-zåäö]+)", r"Nu är \1", txt)
    return re.sub(r"\s+", " ", txt).strip()


def is_filtered_out(title, summary, link):
    """Filtrerar bort låsta plus-artiklar (✓), speltips/rekar, samlingsartiklar och tunna texter."""
    combined = f"{title} {summary}"
    lowered = f"{combined} {link}".lower()
    if "✓" in combined or "✔" in combined:
        return True
    if title.count("•") >= 2:
        return True
    if any(w in lowered for w in [
        "systemförslag", "stryktipset", "powerplay-tips",
        "bomben-tips", "svenska spel", "speltips", "oddset",
        "/speltips/", "bara kan sluta på ett sätt enligt mig",
        "kvällens rek", "dagens dubbel", "målsnålt", "över/under",
        "sillyrummet", "silly-svepet",
    ]):
        return True
    if len(summary.strip()) < 50:
        return True
    return False


def entry_stockholm_dt(entry):
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    ts = calendar.timegm(parsed)
    return datetime.fromtimestamp(ts, tz=ZoneInfo("UTC")).astimezone(STOCKHOLM_TZ)


def detect_league_and_relevance(title, summary, link, tags_text, default_league):
    combined_text = f"{title} {summary}".lower()
    meta_text = f"{combined_text} {link} {tags_text}".lower()

    if any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", combined_text) for w in HARD_EXCLUDE):
        return False, ""

    is_ha = (
        default_league == "HockeyAllsvenskan"
        or "hockeyallsvenskan" in meta_text
        or any(re.search(rf"\b{re.escape(c.lower())}\b", combined_text) for c in HA_CLUBS)
    )
    is_shl = (
        default_league == "SHL"
        or re.search(r"\bshl\b", meta_text) is not None
        or any(re.search(rf"\b{re.escape(c.lower())}\b", combined_text) for c in SHL_CLUBS)
    )

    if is_ha and not is_shl:
        return True, "HockeyAllsvenskan"
    if is_shl:
        return True, "SHL"
    return False, ""


def collect_recent_articles(sent_links, hours_back=28):
    cutoff = now_stockholm() - timedelta(hours=hours_back)
    articles = []
    seen_titles = set()
    sent_set = set(sent_links)

    for feed_info in RSS_FEEDS:
        try:
            feed = feedparser.parse(feed_info["url"])
        except Exception as exc:
            print(f"Kunde inte läsa {feed_info['source']}: {exc}")
            continue

        for entry in feed.entries[:100]:
            pub_dt = entry_stockholm_dt(entry)
            if not pub_dt or pub_dt < cutoff:
                continue

            title = clean_text(entry.get("title", ""))
            summary = clean_text(entry.get("summary", ""))
            link = entry.get("link", "").strip()
            tags_text = " ".join(t.get("term", "") for t in entry.get("tags", []))
            if not title or not link or link in sent_set:
                continue

            if is_filtered_out(title, summary, link):
                continue

            sig = re.sub(r"[^a-zåäö0-9]", "", title.lower())[:35]
            if sig in seen_titles:
                continue

            relevant, league = detect_league_and_relevance(
                title, summary, link, tags_text, feed_info.get("default_league", "")
            )
            if relevant:
                seen_titles.add(sig)
                articles.append({
                    "source": feed_info["source"],
                    "league": league,
                    "title": title,
                    "summary": summary,
                    "link": link,
                })

    return articles


def preserve_original_proper_nouns(text, orig_title, orig_summary):
    """Återställer egennamn från originalet och harmoniserar stavning om rubrik och ingress skiljer sig."""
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


def _pick_groq_model(preferred_model: str) -> str:
    blocked_substrings = ("guard", "whisper", "playai", "tts", "embedding")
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
        for candidate in chat_models:
            if any(k in candidate.lower() for k in ("120b", "70b", "qwen", "llama")):
                return candidate
        return chat_models[0]
    except Exception:
        return preferred_model


def select_and_proofread_with_ai(articles):
    if not GROQ_API_KEY:
        print("Varning: GROQ_API_KEY saknas!")
        return []

    pool = articles[:35]
    articles_block = "\n\n".join(
        f"[{i}] [{a['league']}] ({a['source']}) Rubrik: {a['title']}\nIngress: {a['summary'][:380]}"
        for i, a in enumerate(pool)
    )

    prompt = f"""Du är sportredaktör för en svensk hockey-Discord som ENDAST följer SHL och HockeyAllsvenskan.
Välj ut **2 till 4 unika, rena sportnyheter** från listan nedan (hellre 2–3 helt säkra nyheter än att fylla ut med svaga) och sammanfatta varje vald nyhet på 100 % faktatrogen, felfri svenska.

STRIKTA URVALSREGLER:
1. **ALDRIG SAMMA HÄNDELSE TVÅ GÅNGER:** Om flera artiklar handlar om samma match, samma tränare eller samma spelare, välj ENDAST den bästa och hoppa över resten. Sätt ett unikt `topic_key` (t.ex. `"djurgarden_tranare"`, `"aik_match"`).
2. **NOLL SKVALLER, SPELTIPS, KRÖNIKOR ELLER NHL-NYHETER:** Hoppa över artiklar om privatliv, spelare som redan spelar i NHL/utomlands utan ny SHL/HA-övergång, speltips, krönikor eller poddar.
3. **SPRIDNING:** Blanda klubbar och försök få med minst 1–2 artiklar märkta `[HockeyAllsvenskan]` när det finns bra nyheter därifrån.

STRIKTA FAKTA- & SPRÅKREGLER (NOLL TOLERANS FÖR FEL):
- Skriv **2 korta, raka meningar** per nyhet baserat **ENBART** på det som uttryckligen står i rubrik och ingress.
- **LÄGG ALDRIG TILL NÅGOT EGET:** Gissa aldrig matchresultat, målskyttar, tabellplaceringar, skadetider eller orsaker som inte står i källtexten.
- **BLANDA ALDRIG IHOP LAG ELLER SPELARE:** Dubbelkolla att rätt klubb kopplas till rätt händelse (t.ex. vem som vann och vem som förlorade).
- **RÖR ALDRIG NAMNSTAVNINGAR:** Behåll exakt samma stavning på alla spelar- och klubbnamn som i originaltexten.

Svara ENDAST med giltig JSON i exakt detta format:
{{
  "items": [
    {{"index": 0, "topic_key": "djurgarden_tranare", "title": "Rubrik", "summary": "Kort och faktatrogen sammanfattning"}},
    {{"index": 4, "topic_key": "aik_skada", "title": "Rubrik", "summary": "Kort och faktatrogen sammanfattning"}}
  ]
}}

Artiklar:
{articles_block}
"""

    model_name = _pick_groq_model("openai/gpt-oss-120b")
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model_name,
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
        used_idx = set()
        used_topics = set()
        for item in raw_items:
            idx = item.get("index")
            topic = str(item.get("topic_key", "")).strip().lower()
            if isinstance(idx, int) and 0 <= idx < len(pool) and idx not in used_idx:
                if topic and topic in used_topics:
                    continue
                used_idx.add(idx)
                if topic:
                    used_topics.add(topic)
                orig = pool[idx]
                raw_title = item.get("title") or orig["title"]
                raw_summary = item.get("summary") or orig["summary"]
                title = preserve_original_proper_nouns(
                    clean_text(raw_title), orig["title"], orig["summary"]
                ).rstrip(".")
                summary = preserve_original_proper_nouns(
                    clean_text(raw_summary), orig["title"], orig["summary"]
                )
                chosen.append({
                    "title": title,
                    "summary": summary,
                    "league": orig["league"],
                    "link": orig["link"],
                })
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


def post_digest_embed(digest_text, today_date):
    if not WEBHOOK_URL:
        print("Varning: DISCORD_NEWS_WEBHOOK_URL saknas!")
        return

    date_label = f"{today_date.day} {SWEDISH_MONTHS[today_date.month]}"
    if len(digest_text) > 3900:
        digest_text = digest_text[:3897].rsplit(" ", 1)[0] + "…"

    embed = {
        "author": {"name": "☕ MORGONKOLLEN"},
        "title": f"Senaste dygnets viktigaste nyheter – {date_label}",
        "description": digest_text,
        "color": 3447003,
        "footer": {"text": "Hockeysverige, Expressen Hockey & HockeyNews"},
    }

    r = requests.post(WEBHOOK_URL, json={"embeds": [embed]}, timeout=15)
    r.raise_for_status()


def run():
    state = load_state()
    now = now_stockholm()
    today = now.date()
    today_str = today.strftime("%Y-%m-%d")

    is_manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    if not is_manual and now.hour >= 12:
        print(f"Klockan är {now.strftime('%H:%M')} (efter 12:00) – hoppar över försenad morgonkoll.")
        return

    if state.get("last_posted_for_date") == today_str:
        print(f"Morgonbriefing för {today_str} är redan postad.")
        return

    articles = collect_recent_articles(state.get("sent_links", []), hours_back=26)
    print(f"Hittade {len(articles)} relevanta artiklar senaste 26 timmarna.")

    used_links = []
    if not articles:
        digest = "God morgon! Det var helt lugnt på SHL- och HockeyAllsvenskan-fronten senaste dygnet."
    else:
        chosen = select_best_articles_with_ai(articles)
        if not chosen:
            print("AI returnerade tomt – använder de 2 första artiklarna som backup.")
            chosen = [
                {
                    "title": a["title"].rstrip("."),
                    "summary": trim_to_sentences(a["summary"], max_chars=260),
                    "link": a["link"],
                }
                for a in articles[:2]
            ]
        used_links = [c["link"] for c in chosen if c.get("link")]
        digest = format_digest(chosen)

    post_digest_embed(digest, today)
    state["last_posted_for_date"] = today_str
    state["sent_links"] = state.get("sent_links", []) + used_links
    save_state(state)
    print(f"Postade morgonbriefing ({len(used_links)} nyheter)!")


if __name__ == "__main__":
    run()
