import asyncio
import hashlib
import hmac
import json
import os

os.environ["DB_PATH"] = ":memory:"
import main  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from main import match_providers, plan  # noqa: E402

main.PROVIDERS.update({"Netflix": 8, "Netflix basic with Ads": 1796, "Amazon Prime Video": 119,
                       "Amazon Prime Video with Ads": 2100, "JioHotstar": 2336, "Zee5": 232, "Sony Liv": 237})


def test_match_providers():
    assert match_providers("prime") == (["Amazon Prime Video"], [])
    assert match_providers("hotstar") == (["JioHotstar"], [])
    assert match_providers("netflix, Prime,hotstar") == (["Netflix", "Amazon Prime Video", "JioHotstar"], [])
    assert match_providers("sony liv") == (["Sony Liv"], [])
    assert match_providers("xyzzy") == ([], ["xyzzy"])
    assert match_providers("tv")[0] == []  # too short to match anything


def test_plan_coverage():
    avail = {"A": {"Netflix", "Zee5"}, "B": {"Netflix"}, "C": {"Zee5"}, "D": {"Netflix", "Sony Liv"}}
    picks, pause, nowhere = plan(avail, set())
    assert picks == [("Netflix", ["A", "B", "D"]), ("Zee5", ["C"])]
    assert pause == [] and nowhere == []


def test_plan_tie_prefers_existing_sub_then_alpha():
    avail = {"A": {"Netflix", "Zee5"}}
    assert plan(avail, {"Zee5"})[0] == [("Zee5", ["A"])]
    assert plan(avail, set())[0] == [("Netflix", ["A"])]  # alphabetical


def test_plan_pause_and_nowhere():
    avail = {"A": {"Netflix"}, "B": set()}
    picks, pause, nowhere = plan(avail, {"Netflix", "JioHotstar", "Zee5"})
    assert picks == [("Netflix", ["A"])]
    assert pause == ["JioHotstar", "Zee5"]
    assert nowhere == ["B"]


def test_plan_empty():
    assert plan({}, {"Netflix"}) == ([], ["Netflix"], [])


# ---------- full flow, no network ----------

AVAIL = {1: ["Netflix"], 2: ["Zee5"], 3: ["Amazon Prime Video"], 4: ["Netflix"],
         5: ["Netflix"], 6: ["Amazon Prime Video"], 7: [], 8: ["Netflix", "Zee5"]}
CALLS = []


async def fake_tmdb(path, params=None):
    CALLS.append((path, params))
    if path.startswith("/genre/"):
        return {"genres": [{"id": 35, "name": "Comedy"}, {"id": 53, "name": "Thriller"}]}
    if path.startswith("/watch/providers/"):
        return {"results": [{"provider_name": n, "provider_id": i} for n, i in main.PROVIDERS.items()]}
    if path == "/search/tv":
        return {"results": [{"id": 1, "name": "Panchayat", "genre_ids": [35, 18], "original_language": "hi"}]}
    if path in ("/discover/movie", "/discover/tv"):
        ids = range(1, 5) if params["page"] == 1 else range(5, 9)
        key = "title" if path.endswith("movie") else "name"
        return {"results": [{"id": i, key: f"Movie {i}", "release_date": "2020-01-01", "vote_average": 7.0}
                            for i in ids]}
    if path.endswith("/watch/providers"):
        i = int(path.split("/")[2])
        return {"results": {"IN": {"link": f"https://tmdb.example/{i}",
                                   "flatrate": [{"provider_name": n} for n in AVAIL[i]]}}}
    raise AssertionError(path)


async def fake_llm(text):
    on = "essay" not in text
    return {**main.POPULAR, "on_topic": on, "genres": ["comedy"], "max_minutes": 120}


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(main, "db", main.init_db(":memory:"))
    monkeypatch.setattr(main, "tmdb", fake_tmdb)
    monkeypatch.setattr(main, "llm_parse", fake_llm)
    CALLS.clear()


def say(text, phone="u1"):
    return asyncio.run(main.handle(phone, text))


def test_full_flow():
    assert "JioHotstar" in say("subs netflix, prime, hotstar")
    r1 = say("light comedy under 2 hours")
    assert [l for l in r1.splitlines() if l[:2] in ("1.", "2.", "3.")] == [
        "1. *Movie 1 (2020)* ⭐7.0", "2. *Movie 3 (2020)* ⭐7.0", "3. *Movie 4 (2020)* ⭐7.0"]
    assert "Zee5" not in r1 and "https://tmdb.example/1" in r1
    disc = next(p for path, p in CALLS if path == "/discover/movie")
    assert disc["with_watch_providers"] == "8|119|2336"
    assert disc["with_genres"] == "35" and disc["with_runtime.lte"] == 120
    assert disc["with_watch_monetization_types"] == "flatrate" and disc["watch_region"] == "IN"
    assert disc["vote_average.gte"] == 6

    assert "Movie 1 (2020)" in say("save 1")
    assert "1. Movie 1 (2020)" in say("list")
    assert say("plan") == ("✅ Keep Netflix: Movie 1 (2020)\n"
                           "❌ Pause Amazon Prime Video: nothing on your list\n"
                           "❌ Pause JioHotstar: nothing on your list")

    r2 = say("light comedy under 2 hours")
    for t in ("Movie 1 ", "Movie 3 ", "Movie 4 "):
        assert t not in r2  # never repeat a title
    assert "Movie 5 (2020)" in r2 and "Movie 8 (2020)" in r2


def test_similar_to_uses_seed_genres_and_language(monkeypatch):
    async def like(text):
        return {**main.POPULAR, "kind": "tv", "similar_to": "Panchayat"}
    monkeypatch.setattr(main, "llm_parse", like)
    r = say("show like Panchayat")
    disc = next(p for path, p in CALLS if path == "/discover/tv")
    assert disc["with_genres"] == "35,18" and disc["with_original_language"] == "hi"
    assert "Movie 1 " not in r  # the seed itself is never a pick
    assert "1. *Movie 2 (2020)*" in r  # no subs set, so any provider counts


def test_save_without_picks():
    assert "picks first" in say("save 2")


def test_off_topic_gets_help():
    assert say("write my essay") == main.HELP
    assert say("hi") == main.HELP


def test_llm_down_falls_back_to_popular(monkeypatch):
    async def boom(text):
        raise RuntimeError("ollama down")
    monkeypatch.setattr(main, "llm_parse", boom)
    r = say("anything")
    assert "1. *Movie 1 (2020)*" in r
    assert "with_genres" not in next(p for path, p in CALLS if path == "/discover/movie")


def test_tmdb_down_never_crashes(monkeypatch):
    async def boom(path, params=None):
        raise RuntimeError("tmdb down")
    monkeypatch.setattr(main, "tmdb", boom)
    monkeypatch.setattr(main, "PROVIDERS", {})
    assert say("comedy") == main.OOPS
    assert say("hi") == main.HELP  # help never needs TMDB


# ---------- webhook ----------

def wa_body(msg_id, text="hi"):
    return json.dumps({"entry": [{"changes": [{"value": {"messages": [
        {"id": msg_id, "from": "919999999999", "type": "text", "text": {"body": text}}]}}]}]}).encode()


def signed(body, secret="s3cret"):
    return {"X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
            "Content-Type": "application/json"}


@pytest.fixture
def client(monkeypatch):
    sent = []

    async def fake_send(to, text):
        sent.append((to, text))
    monkeypatch.setattr(main, "send", fake_send)
    monkeypatch.setenv("WA_APP_SECRET", "s3cret")
    monkeypatch.setenv("WA_VERIFY_TOKEN", "vt")
    with TestClient(main.app) as c:
        c.sent = sent
        yield c


def test_webhook_rejects_bad_or_missing_signature(client, monkeypatch):
    body = wa_body("m1")
    assert client.post("/webhook", content=body).status_code == 401
    assert client.post("/webhook", content=body, headers=signed(body, "wrong")).status_code == 401
    monkeypatch.delenv("WA_APP_SECRET")
    assert client.post("/webhook", content=body, headers=signed(body)).status_code == 401
    assert client.sent == []


def test_webhook_valid_and_dedupes(client):
    body = wa_body("m1", "help")
    assert client.post("/webhook", content=body, headers=signed(body)).status_code == 200
    assert client.post("/webhook", content=body, headers=signed(body)).status_code == 200  # Meta retry
    assert client.sent == [("919999999999", main.HELP)]


def test_webhook_verify(client, monkeypatch):
    ok = {"hub.mode": "subscribe", "hub.verify_token": "vt", "hub.challenge": "42"}
    assert client.get("/webhook", params=ok).text == "42"
    assert client.get("/webhook", params={**ok, "hub.verify_token": "no"}).status_code == 403
    monkeypatch.delenv("WA_VERIFY_TOKEN")
    assert client.get("/webhook", params=ok).status_code == 403
