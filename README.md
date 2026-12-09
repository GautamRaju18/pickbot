# PickBot

A WhatsApp bot for India that does two things:

1. **What to watch.** Describe a mood ("tense thriller under 2 hours", "show like Panchayat", "Malayalam comedy with family") and get 3 picks streaming on the apps you already pay for, each with a where-to-watch link. It never shows you the same title twice.
2. **Subscription optimizer.** Save picks to a watch list, then send `plan` to get the fewest subscriptions that cover the whole list this month: which apps to keep, add or pause, and which titles aren't streaming anywhere.

The code is a single file, `main.py` (FastAPI, httpx, sqlite3). The LLM only *classifies* each message into a JSON query and never writes reply text, which keeps the bot single-purpose as WhatsApp's January 2026 policy on general-purpose AI chatbots requires. Off-topic messages get the help menu.

| Message | Reply |
|---|---|
| `hi` / `help` | menu |
| `subs netflix, prime, hotstar` | fuzzy-matched to TMDB provider names and saved |
| anything else | 3 picks on your apps |
| `save 2` | adds pick 2 from the last reply to your watch list |
| `list` | your watch list |
| `plan` | ✅ keep / ➕ add / ❌ pause / 🚫 not streaming anywhere |

## Setup (WSL2 Ubuntu)

```bash
cd ~/pickbot                 # keep it on the Linux filesystem, not /mnt/c
uv sync                      # Python 3.12 + deps into .venv
cp .env.example .env         # fill in TMDB_TOKEN at minimum
ollama pull llama3.1:8b
```

If Ollama runs on Windows rather than inside WSL and `localhost:11434` isn't reachable, either enable mirrored networking (`networkingMode=mirrored` in `%UserProfile%\.wslconfig`) or set `LLM_BASE_URL=http://$(ip route | awk '/default/{print $3}'):11434/v1`.

## Try it without WhatsApp

```bash
uv run python main.py subs netflix, prime, hotstar
uv run python main.py "light comedy under 2 hours"
uv run python main.py save 1
uv run python main.py plan
```

Each run acts as the fake user `local` against the real TMDB API and your LLM, and stores state in `pickbot.db`.

## Tests

```bash
uv run pytest -q
```

The tests need no network: TMDB, the LLM and WhatsApp sends are monkeypatched.

## Run the webhook

```bash
uv run uvicorn main:app --host 127.0.0.1 --port 8000
cloudflared tunnel --url http://localhost:8000     # prints https://<random>.trycloudflare.com
# or: ngrok http 8000
```

A quick tunnel gets a new URL every run, so you'll have to update the callback URL in Meta each time. For a stable URL, use a named tunnel (`cloudflared tunnel create pickbot` + a DNS route) or a fixed ngrok domain.

## Meta app setup

1. **Create the app.** At developers.facebook.com → My Apps → Create App, choose the *Business* type and add the **WhatsApp** product.
2. **Test number.** On WhatsApp → API Setup, Meta gives you a test sender number. Copy its **Phone number ID** into `WA_PHONE_ID`. Under "To", add your own phone and confirm the OTP. A test number can only message verified recipients (up to 5).
3. **Temporary token.** The same page has a 24-hour access token. Put it in `WA_TOKEN` for the first try.
4. **App secret.** Go to App settings → Basic → App secret → Show and copy it into `WA_APP_SECRET`. The webhook rejects every POST if this is missing.
5. **Verify token.** Make up a random string (`python -c "import secrets;print(secrets.token_urlsafe())"`) and put it in `WA_VERIFY_TOKEN`. GET verification fails if it's unset.
6. **Webhook.** Start uvicorn and the tunnel. On WhatsApp → Configuration → Webhook → Edit, set the callback URL to `https://<tunnel-host>/webhook` and the verify token to the value of `WA_VERIFY_TOKEN`, then click *Verify and save*. Under webhook fields, **subscribe to `messages`**.
7. **Permanent token.** In business.facebook.com → Settings → Users → System users, add a system user with the Admin role. Use *Assign assets* to give it your app and your WhatsApp account. Then *Generate new token* for the app, with expiry *Never* and permissions `whatsapp_business_messaging` and `whatsapp_business_management`. Replace `WA_TOKEN` with it.
8. **Test.** Send `hi` from your phone to the test number.

The bot only replies to messages users send it, so free-form replies stay inside WhatsApp's 24-hour customer-service window and need no templates.

## Environment variables

| Var | Default | |
|---|---|---|
| `TMDB_TOKEN` | — | TMDB API Read Access Token (v4 bearer) |
| `REGION` | `IN` | watch-provider region |
| `LLM_BASE_URL` | `http://localhost:11434/v1` | any OpenAI-compatible endpoint (Ollama, Groq, OpenRouter) |
| `LLM_MODEL` | `llama3.1:8b` | |
| `LLM_API_KEY` | — | not needed for Ollama |
| `WA_PHONE_ID` | — | Phone number ID |
| `WA_TOKEN` | — | Cloud API access token |
| `WA_APP_SECRET` | — | for checking `X-Hub-Signature-256` |
| `WA_VERIFY_TOKEN` | — | for the GET handshake |
| `GRAPH_VERSION` | `v27.0` | |
| `DB_PATH` | `pickbot.db` | |

## How it works

- **Webhook:** checks the HMAC-SHA256 signature (`hmac.compare_digest`), inserts each message id into `msgs`, and only a first-time insert schedules a reply, so Meta's retries get answered once. It returns 200 immediately; the work runs in a `BackgroundTask`.
- **Recommend:** the LLM turns the message into `{on_topic, kind, genres, max_minutes, language, similar_to}`. For `similar_to`, the bot uses `/search` and then `/recommendations`; otherwise it fetches pages 1–2 of `/discover` filtered to your providers (flatrate, IN). It drops titles you've seen, checks up to 12 candidates' watch providers, and keeps 3 that are on your apps.
- **LLM down:** you get popular picks on your apps. **Any other error:** you get a friendly message and the error is logged. Help always works, even when TMDB is down.
- **Provider and genre IDs** come from TMDB once per process and are never hardcoded.
- **Plan:** a greedy set cover. On ties it prefers apps you already pay for, then alphabetical order.

## Attribution

Watch-provider data comes from TMDB and JustWatch, and the help text says so. This product uses the TMDB API but is not endorsed or certified by TMDB.

## Known limits

- Discover only reads pages 1–2 (about 40 titles per query). After that, a repeated query returns "nothing new". The fix is to page deeper.
- The provider and genre cache lives in memory until restart; restart to pick up new providers.
- The bot uses one sqlite file and one process. That's fine for an MVP; move to Postgres and a queue when you need more than one worker.

## Next (out of scope for v1)

Prices and cost-weighted plans (the hook is marked in `plan()`), short-form videos, group picks, payments, an analytics dashboard, Docker.
