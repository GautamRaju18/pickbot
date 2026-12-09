"""PickBot: WhatsApp bot that picks what to watch on the OTT apps you already pay for."""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse

# Tiny .env loader (stdlib only); real env vars win.
_env = Path(__file__).with_name(".env")
if _env.exists():
    for _line in _env.read_text().splitlines():
        _k, _sep, _v = _line.partition("=")
        if _sep and not _k.strip().startswith("#"):
            os.environ.setdefault(_k.strip(), _v.strip())

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("pickbot")
logging.getLogger("httpx").setLevel(logging.WARNING)  # per-request INFO lines drown the bot's own logs

REGION = os.environ.get("REGION", "IN")
KINDS = ("movie", "tv")
http = httpx.AsyncClient(timeout=20)

HELP = """🎬 *PickBot*: what to watch on the apps you already pay for.

• Tell me a mood: _tense thriller under 2 hours_, _show like Panchayat_, _Malayalam comedy with family_
• *subs netflix, prime, hotstar*: set your apps
• *save 1*: add a pick to your watch list
• *list*: see your watch list
• *plan*: fewest subscriptions to watch your whole list this month

Data from TMDB and JustWatch."""

OOPS = "Sorry, something went wrong on my side. Please try again in a minute 🙏"

# ---------- storage ----------

def init_db(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS users(phone TEXT PRIMARY KEY, subs TEXT NOT NULL DEFAULT '[]', last TEXT NOT NULL DEFAULT '[]');
        CREATE TABLE IF NOT EXISTS watchlist(phone TEXT, kind TEXT, id INTEGER, title TEXT, PRIMARY KEY(phone, kind, id));
        CREATE TABLE IF NOT EXISTS seen(phone TEXT, kind TEXT, id INTEGER, PRIMARY KEY(phone, kind, id));
        CREATE TABLE IF NOT EXISTS msgs(id TEXT PRIMARY KEY);
    """)
    return con


db = init_db(os.environ.get("DB_PATH", "pickbot.db"))

# ---------- catalog (TMDB) ----------

PROVIDERS: dict[str, int] = {}  # TMDB provider name -> id, for REGION
GENRES: dict[str, dict[str, int]] = {}  # kind -> lowercase genre name -> id


async def tmdb(path: str, params: dict | None = None) -> dict:
    r = await http.get(f"https://api.themoviedb.org/3{path}", params=params,
                       headers={"Authorization": f"Bearer {os.environ['TMDB_TOKEN']}"})
    r.raise_for_status()
    return r.json()


async def load_catalog():
    """Fetch provider and genre ids once per process; never hardcoded."""
    if PROVIDERS and GENRES:
        return
    res = await asyncio.gather(*(tmdb(f"/genre/{k}/list") for k in KINDS),
                               *(tmdb(f"/watch/providers/{k}", {"watch_region": REGION}) for k in KINDS))
    for k, g in zip(KINDS, res[:2]):
        GENRES[k] = {x["name"].lower(): x["id"] for x in g["genres"]}
    for p in res[2]["results"] + res[3]["results"]:
        PROVIDERS[p["provider_name"]] = p["provider_id"]
    log.info("catalog: %d providers, %d genres", len(PROVIDERS), sum(map(len, GENRES.values())))


async def where(kind: str, id: int) -> tuple[list[str], str | None]:
    """Flatrate providers in REGION for one title, plus TMDB's where-to-watch link."""
    d = (await tmdb(f"/{kind}/{id}/watch/providers"))["results"].get(REGION, {})
    return [p["provider_name"] for p in d.get("flatrate", [])], d.get("link")


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def match_providers(text: str) -> tuple[list[str], list[str]]:
    """Fuzzy-match each word to a provider name. Returns (matched names, unmatched words)."""
    found, missed = [], []
    for word in re.split(r"[\s,]+", text):
        w = norm(word)
        if not w:
            continue
        # Shortest containing name wins: "prime" -> "Amazon Prime Video", not "... with Ads".
        hits = sorted((n for n in PROVIDERS if len(w) >= 3 and w in norm(n)), key=len)
        if hits and hits[0] not in found:
            found.append(hits[0])
        elif not hits:
            missed.append(word)
    return found, missed

# ---------- LLM: message -> structured query ----------

PROMPT = """You classify WhatsApp messages for PickBot, a bot that ONLY recommends movies and TV shows on Indian streaming apps.
Return exactly one JSON object and nothing else:
{{"on_topic": true|false, "kind": "movie"|"tv", "genres": [], "max_minutes": null, "language": null, "similar_to": null}}
- on_topic: true only if the user wants a movie or show to watch. Anything else (homework, essays, code, chit-chat, news, questions about you) is false.
- kind: "tv" for shows/series, otherwise "movie".
- genres: at most 2, chosen only from: {genres}.
- max_minutes: runtime limit in minutes if given ("under 2 hours" = 120), else null.
- language: ISO 639-1 code of the wanted original language (Hindi=hi, Malayalam=ml, Tamil=ta, Telugu=te, Kannada=kn, Bengali=bn, Korean=ko), else null.
- similar_to: the title if the user asks for something like a title, else null.
Examples:
"tense thriller under 2 hours" -> {{"on_topic": true, "kind": "movie", "genres": ["Thriller"], "max_minutes": 120, "language": null, "similar_to": null}}
"show like Panchayat" -> {{"on_topic": true, "kind": "tv", "genres": [], "max_minutes": null, "language": null, "similar_to": "Panchayat"}}
"Malayalam comedy with family" -> {{"on_topic": true, "kind": "movie", "genres": ["Comedy", "Family"], "max_minutes": null, "language": "ml", "similar_to": null}}
"write my essay" -> {{"on_topic": false, "kind": "movie", "genres": [], "max_minutes": null, "language": null, "similar_to": null}}"""

POPULAR = {"on_topic": True, "kind": "movie", "genres": [], "max_minutes": None, "language": None, "similar_to": None}


async def llm_parse(text: str) -> dict:
    """Ask any OpenAI-compatible endpoint to turn the message into a query; validate its output."""
    names = sorted({g.title() for kind in GENRES.values() for g in kind})
    r = await http.post(
        os.environ.get("LLM_BASE_URL", "http://localhost:11434/v1").rstrip("/") + "/chat/completions",
        headers={"Authorization": f"Bearer {os.environ.get('LLM_API_KEY', 'ollama')}"},
        json={"model": os.environ.get("LLM_MODEL", "llama3.1:8b"), "temperature": 0,
              "messages": [{"role": "system", "content": PROMPT.format(genres=", ".join(names))},
                           {"role": "user", "content": text[:500]}]},
        timeout=60)
    r.raise_for_status()
    raw = json.loads(re.search(r"\{.*\}", r.json()["choices"][0]["message"]["content"], re.S).group())
    kind = "tv" if raw.get("kind") == "tv" else "movie"
    mins, lang, like = raw.get("max_minutes"), str(raw.get("language") or "").lower(), raw.get("similar_to")
    return {
        "on_topic": str(raw.get("on_topic")).lower() == "true",
        "kind": kind,
        "genres": [g.lower() for g in raw.get("genres") or [] if isinstance(g, str) and g.lower() in GENRES[kind]][:2],
        "max_minutes": int(mins) if isinstance(mins, (int, float)) and mins > 0 else None,
        "language": lang if re.fullmatch(r"[a-z]{2}", lang) else None,
        "similar_to": like.strip() if isinstance(like, str) and like.strip() else None,
    }

# ---------- recommend ----------

async def recommend(phone: str, q: dict, subs: list[str]) -> list[dict]:
    kind, seed = q["kind"], None
    genre_ids, lang = [GENRES[kind][g] for g in q["genres"]], q["language"]
    if q["similar_to"]:
        hits = (await tmdb(f"/search/{kind}", {"query": q["similar_to"]}))["results"]
        if not hits:
            return []
        # TMDB /recommendations for Indian titles is mostly old US/UK shows not streaming in IN
        # (Panchayat -> The Vicar of Dibley), so discover look-alikes by the seed's genres + language.
        seed = hits[0]
        genre_ids, lang = seed["genre_ids"][:2], seed["original_language"]
    params = {"watch_region": REGION, "with_watch_monetization_types": "flatrate",
              "sort_by": "popularity.desc", "vote_count.gte": 20, "vote_average.gte": 6}
    if subs:
        params["with_watch_providers"] = "|".join(str(PROVIDERS[s]) for s in subs if s in PROVIDERS)
    if genre_ids:
        params["with_genres"] = ",".join(map(str, genre_ids))
    if q["max_minutes"] and kind == "movie":
        params["with_runtime.lte"] = q["max_minutes"]
    if lang:
        params["with_original_language"] = lang
    # ponytail: pages 1-2 only, so ~40 titles per query before "nothing new"; page deeper when users hit it.
    pages = await asyncio.gather(*(tmdb(f"/discover/{kind}", {**params, "page": p}) for p in (1, 2)))
    results = [r for p in pages for r in p["results"]]
    seen = {i for (i,) in db.execute("SELECT id FROM seen WHERE phone=? AND kind=?", (phone, kind))}
    if seed:
        seen.add(seed["id"])
    cands = list({r["id"]: r for r in results if r["id"] not in seen}.values())[:12]
    provs = await asyncio.gather(*(where(kind, r["id"]) for r in cands))
    picks = []
    for r, (names, link) in zip(cands, provs):
        on = [n for n in names if not subs or n in subs]
        if on:
            year = (r.get("release_date") or r.get("first_air_date") or "")[:4]
            title = r.get("title") or r.get("name")
            picks.append({"kind": kind, "id": r["id"], "title": f"{title} ({year})" if year else title,
                          "rating": r.get("vote_average") or 0, "on": on, "link": link})
    return picks[:3]

# ---------- message handler ----------

async def handle(phone: str, text: str) -> str:
    """One message in, one reply out. Never raises."""
    try:
        return await _handle(phone, text.strip())
    except Exception:
        log.exception("handle failed for %s", phone)
        return OOPS


async def _handle(phone: str, text: str) -> str:
    low = text.lower()
    db.execute("INSERT OR IGNORE INTO users(phone) VALUES(?)", (phone,))
    subs, last = map(json.loads, db.execute("SELECT subs, last FROM users WHERE phone=?", (phone,)).fetchone())

    if low in ("", "hi", "hello", "hey", "help", "menu", "start"):
        return HELP
    await load_catalog()

    if m := re.fullmatch(r"subs?\b(.*)", low, re.S):
        if not m.group(1).strip():
            return f"Your apps: {', '.join(subs) or 'none yet'}.\nSet them with *subs netflix, prime, hotstar*"
        found, missed = match_providers(m.group(1))
        if not found:
            return "Couldn't match any app. Try: *subs netflix, prime, hotstar, zee5, sonyliv*"
        db.execute("UPDATE users SET subs=? WHERE phone=?", (json.dumps(found), phone))
        extra = f"\n(Didn't recognise: {', '.join(missed)})" if missed else ""
        return f"✅ Your apps: {', '.join(found)}{extra}\n\nNow tell me what you're in the mood for."

    if m := re.fullmatch(r"save\s*(\d+)", low):
        n = int(m.group(1))
        if not 1 <= n <= len(last):
            return "Ask me for picks first, then reply *save 1*, *save 2* or *save 3*."
        p = last[n - 1]
        db.execute("INSERT OR IGNORE INTO watchlist VALUES(?,?,?,?)", (phone, p["kind"], p["id"], p["title"]))
        return f"📌 Saved *{p['title']}*. Send *list* to see your list or *plan* to optimise subscriptions."

    if low == "list":
        rows = db.execute("SELECT title FROM watchlist WHERE phone=? ORDER BY rowid", (phone,)).fetchall()
        if not rows:
            return "Your watch list is empty. Ask for picks, then reply *save 1*."
        return "📋 Your watch list:\n" + "\n".join(f"{i}. {t}" for i, (t,) in enumerate(rows, 1)) + "\n\nSend *plan* to see which apps you need."

    if low == "plan":
        rows = db.execute("SELECT kind, id, title FROM watchlist WHERE phone=? ORDER BY rowid", (phone,)).fetchall()
        if not rows:
            return "Your watch list is empty. Ask for picks, then reply *save 1*."
        avail = await asyncio.gather(*(where(k, i) for k, i, _ in rows))
        picks, pause, nowhere = plan({t: set(a[0]) for (_, _, t), a in zip(rows, avail)}, set(subs))
        lines = [f"{'✅ Keep' if p in subs else '➕ Add for a month'} {p}: {', '.join(ts)}" for p, ts in picks]
        lines += [f"❌ Pause {p}: nothing on your list" for p in pause]
        if nowhere:
            lines.append(f"🚫 Not streaming anywhere: {', '.join(nowhere)}")
        return "\n".join(lines)

    # Anything else: a recommendation request. The LLM only classifies; it never writes the reply.
    try:
        q = await llm_parse(text)
    except Exception as e:
        log.warning("LLM unavailable (%r), falling back to popular picks", e)
        q = POPULAR
    if not q["on_topic"]:
        return HELP
    picks = await recommend(phone, q, subs)
    if not picks:
        return "I couldn't find anything new for that on your apps 😕 Try something broader, like _feel-good comedy_."
    db.executemany("INSERT OR IGNORE INTO seen VALUES(?,?,?)", [(phone, p["kind"], p["id"]) for p in picks])
    db.execute("UPDATE users SET last=? WHERE phone=?",
               (json.dumps([{k: p[k] for k in ("kind", "id", "title")} for p in picks]), phone))
    body = "\n\n".join(f"{i}. *{p['title']}* ⭐{p['rating']:.1f}\n📺 {', '.join(p['on'])}\n{p['link'] or ''}".rstrip()
                       for i, p in enumerate(picks, 1))
    tip = "" if subs else "\n\nTip: send *subs netflix, prime* so I only pick from your apps."
    return f"{body}\n\nReply *save 1* to add one to your watch list, or ask for something else.{tip}"

# ---------- subscription optimizer ----------

def plan(avail: dict[str, set[str]], subs: set[str]):
    """Greedy set cover: fewest providers covering every title that streams somewhere.
    Returns (picks=[(provider, [titles])], pause=[provider], nowhere=[title])."""
    left = {t for t, ps in avail.items() if ps}
    picks = []
    while left:
        cover: dict[str, list[str]] = {}
        for t in left:
            for p in avail[t]:
                cover.setdefault(p, []).append(t)
        # Cost-weighting goes here: rank by titles-covered per rupee instead of raw count (v2, needs prices).
        best = min(cover, key=lambda p: (-len(cover[p]), p not in subs, p))
        picks.append((best, sorted(cover[best])))
        left -= set(cover[best])
    chosen = {p for p, _ in picks}
    return picks, sorted(subs - chosen), sorted(t for t, ps in avail.items() if not ps)

# ---------- WhatsApp webhook ----------

async def send(to: str, text: str):
    try:
        r = await http.post(
            f"https://graph.facebook.com/{os.environ.get('GRAPH_VERSION', 'v27.0')}/{os.environ['WA_PHONE_ID']}/messages",
            headers={"Authorization": f"Bearer {os.environ['WA_TOKEN']}"},
            json={"messaging_product": "whatsapp", "to": to, "type": "text",
                  "text": {"body": text[:4096], "preview_url": False}})
        r.raise_for_status()
    except Exception:
        log.exception("send to %s failed", to)


async def reply(to: str, text: str):
    await send(to, await handle(to, text))


@asynccontextmanager
async def lifespan(_):
    try:
        await load_catalog()
    except Exception:
        log.exception("catalog load failed at startup; will retry on first message")
    yield
    await http.aclose()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/webhook")
def verify(request: Request):
    q, token = request.query_params, os.environ.get("WA_VERIFY_TOKEN")
    if token and q.get("hub.mode") == "subscribe" and hmac.compare_digest(
            q.get("hub.verify_token", "").encode(), token.encode()):
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(403)


@app.post("/webhook")
async def webhook(request: Request, bg: BackgroundTasks):
    body, secret = await request.body(), os.environ.get("WA_APP_SECRET")
    expected = "sha256=" + hmac.new((secret or "").encode(), body, hashlib.sha256).hexdigest()
    if not secret or not hmac.compare_digest(request.headers.get("x-hub-signature-256", "").encode(), expected.encode()):
        raise HTTPException(401)
    for entry in json.loads(body).get("entry", []):
        for change in entry.get("changes", []):
            for m in change.get("value", {}).get("messages", []):
                # Meta retries: the PK insert succeeds only the first time we see this id.
                if db.execute("INSERT OR IGNORE INTO msgs(id) VALUES(?)", (m["id"],)).rowcount:
                    bg.add_task(reply, m["from"], (m.get("text") or {}).get("body", "help"))
    return {"ok": True}


if __name__ == "__main__":
    print(asyncio.run(handle("local", " ".join(sys.argv[1:]) or "help")))
