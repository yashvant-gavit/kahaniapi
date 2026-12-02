# ShayariBox API: run locally

The ShayariBox APIs are part of the Kahani backend (same server, same port). Code: `app/shayaribox/`.

## Folder layout (kept apart from Kahani)

```
app/shayaribox/
  api/          routes: content.py, games.py (truth-dare), accounts.py, coins.py (wallet, bets, ads), admin.py, common.py
  services/     content.py, games.py, accounts.py, coins.py (ledger), coin_rules.py (game odds), coin_ads.py (all DB logic)
  config.py     ShayariBox settings (SB_* environment variables)
  schemas.py    request/response models (camelCase JSON)
  models.py     tables sb_categories, sb_items, sb_truth_dare, sb_users, sb_sessions, sb_game_rounds, sb_coin_txns, sb_ad_rewards
  data/         seed_data.py (starter content)
  seed.py       python -m app.shayaribox.seed  (idempotent)
  smoke_test.py python -m app.shayaribox.smoke_test (local only)
  dev_sqlite.py python -m app.shayaribox.dev_sqlite (SQLite dev DB without Docker)
alembic/versions/0009_shayaribox.py, 0010_shayaribox_coins.py
tests/test_shayaribox.py, tests/test_shayaribox_coins.py
```
Shared with Kahani, changed only by adding lines: `app/main.py` (include the router) and `alembic/env.py` (import the models).

## A. With Postgres (Docker), the normal way

```bash
cp .env.example .env                    # set JWT_SECRET and ADMIN_API_KEY
docker compose up -d db redis
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
alembic upgrade head                    # includes 0009 (sb_* tables)
python -m app.shayaribox.seed           # starter content
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## B. Without Docker (SQLite; how it was tested here)

`.env` (never commit it):
```
ENV=dev
DATABASE_URL=sqlite+aiosqlite:///./local_dev.db
JWT_SECRET=<openssl rand -hex 32>
ADMIN_API_KEY=<openssl rand -hex 16>
SB_AD_DEV_CREDIT=true                   # test ads never call Google's SSV, so let the app confirm them itself
```
```bash
pip install -r requirements-dev.txt
python -m app.shayaribox.dev_sqlite     # creates the Kahani tables, then runs migrations 0009+ (also upgrades an old DB)
python -m app.shayaribox.seed
uvicorn app.main:app --host 0.0.0.0 --port 8000
```
`--host 0.0.0.0` lets a phone on the same Wi-Fi reach it (`http://<your LAN IP>:8000`).

## Try it

```bash
TOKEN=$(curl -s -X POST localhost:8000/v1/devices/register -H 'Content-Type: application/json' \
  -d '{"device_id":"my-test-device-01"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["token"])')
curl -s localhost:8000/v1/shayaribox/categories -H "Authorization: Bearer $TOKEN"
curl -s "localhost:8000/v1/shayaribox/categories/love-shayari/items?page=1&pageSize=20" -H "Authorization: Bearer $TOKEN"
```
Swagger: http://localhost:8000/docs (tags `shayaribox`, `shayaribox-admin`).

## Tests

```bash
pytest                                   # whole suite incl. tests/test_shayaribox.py
python -m app.shayaribox.smoke_test      # against the running local server (needs .env in the cwd)
```

## Deploying to production (when you decide to)

`docker compose --profile app up -d --build` runs `alembic upgrade head` (creates the sb_* tables, Kahani tables untouched),
then once: `docker compose exec api python -m app.shayaribox.seed`. Then build the app with `--dart-define=APP_ENV=prod`.

### Accounts and coins: before going live

1. **HTTPS first.** Phone numbers and passkeys must not travel over plain HTTP. The app refuses login/signup in PROD
   until `prodBaseUrl` starts with `https://`.
2. `ENV=prod` and `SB_PASSKEY_PEPPER=<openssl rand -hex 32>` (signup/login answer 503 without it). Keep a backup.
3. AdMob: create the app and a rewarded ad unit, set its server-side verification URL to
   `https://<domain>/v1/shayaribox/ads/admob/ssv`, and set `SB_ADMOB_AD_UNIT_IDS` (without it every reward is rejected).
4. Rate-limit `/v1/shayaribox/auth/*` per IP in nginx. The per-account lock does not stop someone trying one passkey
   on many numbers.
5. `alembic upgrade head` (0010 only adds tables). It was tested on SQLite; its SQL was only generated for Postgres,
   so run the suite once with `TEST_DATABASE_URL=postgresql+asyncpg://...` before deploying.

There is no SMS OTP, so a phone number is not proven to belong to the user and a forgotten passkey cannot be reset.

## Flutter app

Environment and all base URLs: `lib/core/config/app_config.dart` (`_defaultEnvironment`, or `--dart-define=APP_ENV=prod`).
Android emulator uses `10.0.2.2:8000`, iOS simulator `localhost:8000`, a physical device `--dart-define=DEV_LAN_HOST=192.168.x.x`.
