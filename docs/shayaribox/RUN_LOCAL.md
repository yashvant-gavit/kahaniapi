# ShayariBox API: run locally

The ShayariBox APIs are part of the Kahani backend (same server, same port). Code: `app/shayaribox/`.

## Folder layout (kept apart from Kahani)

```
app/shayaribox/
  api/          routes: content.py (categories, items, featured), games.py (truth-dare), admin.py, common.py
  services/     content.py, games.py (all DB logic)
  schemas.py    request/response models (camelCase JSON)
  models.py     tables sb_categories, sb_items, sb_truth_dare
  data/         seed_data.py (starter content)
  seed.py       python -m app.shayaribox.seed  (idempotent)
  smoke_test.py python -m app.shayaribox.smoke_test (local only)
  dev_sqlite.py python -m app.shayaribox.dev_sqlite (SQLite dev DB without Docker)
alembic/versions/0009_shayaribox.py
tests/test_shayaribox.py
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
```
```bash
pip install -r requirements-dev.txt
python -m app.shayaribox.dev_sqlite     # creates the Kahani tables, then runs migration 0009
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

## Flutter app

Environment and all base URLs: `lib/core/config/app_config.dart` (`_defaultEnvironment`, or `--dart-define=APP_ENV=prod`).
Android emulator uses `10.0.2.2:8000`, iOS simulator `localhost:8000`, a physical device `--dart-define=DEV_LAN_HOST=192.168.x.x`.
