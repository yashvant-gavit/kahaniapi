# ShayariBox API: local test report

Date: 2026-11-30 · Server: `uvicorn app.main:app` on `http://localhost:8000`, SQLite (`local_dev.db`), seeded with
`python -m app.shayaribox.seed` · Token from the token API `POST /v1/devices/register`.
**Production was not touched:** no request with side effects was sent to `138.252.101.242:8282` (only read-only
`GET /openapi.json`, `GET /health` and one `GET /v1/shayaribox/categories` that returned 404, so prod has no ShayariBox routes yet).
`smoke_test.py` refuses any non-local host.

## Summary

| Check | Result |
| --- | --- |
| HTTP smoke test, every endpoint (`python -m app.shayaribox.smoke_test`) | **74 / 74 PASS** |
| New pytest suite `tests/test_shayaribox.py` | **6 / 6 PASS** |
| Full Kahani pytest suite (regression) | **77 passed, 52 skipped**: same 71 + 52 skipped as before the change, plus the 6 new tests |
| Migration `0009` (alembic upgrade on SQLite, `--sql` render for Postgres, `alembic check` = no drift) | PASS |
| Seed idempotent (second run adds 0 rows) | PASS |
| Flutter `flutter test` (incl. new `api_client_test.dart`) | **34 / 34 PASS** |
| Flutter app stack (ApiClient + token store + repositories + JSON parsing) against the live local server | PASS |
| Android emulator, debug APK, DEV env (`10.0.2.2:8000`), fresh install | PASS: 1 register, then categories + featured + feed loaded from the API (feed shows 1/6, seed would show 1/1) |
| `flutter analyze` | no new issues (the old warnings in generated/tool files are unchanged) |

Not run: iOS simulator (Xcode is not installed on this machine). The iOS path is the same Dart code; only `Info.plist`
(ATS + local network text) changed, and it passes `plutil -lint`. Postgres: Docker is not installed; the migration was
rendered for Postgres but not executed on it.

## Bug found and fixed during testing

- Flutter `DeviceTokenStore`: the `whenComplete` callback returned the in-flight Future, which waited for itself, so the
  first API call hung. Fixed (block body), covered by `api_client_test.dart`.
- Featured order was reversed against the app's seed order; the seed now sets `featuredRank` from the category order.

## Per-case results (output of `smoke_test.py`)

| Endpoint | Case | Result | Notes |
| --- | --- | --- | --- |
| `POST /v1/devices/register` | new device -> 200 + token | PASS |  |
| `POST /v1/devices/register` | same device again -> 200 (idempotent) | PASS |  |
| `POST /v1/devices/register` | device_id < 8 chars -> 422 | PASS |  |
| `GET /v1/shayaribox/categories` | no token -> 401 Token missing | PASS |  |
| `GET /v1/shayaribox/categories` | garbage token -> 401 Token invalid | PASS |  |
| `GET /v1/shayaribox/categories` | expired token -> 401 Token invalid | PASS |  |
| `GET /v1/shayaribox/categories` | wrong-secret token -> 401 | PASS |  |
| `GET /v1/shayaribox/categories` | unknown device -> 401 Device not found | PASS |  |
| `GET /v1/shayaribox/categories` | missing 'Bearer ' prefix -> 401 | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | no token -> 401 Token missing | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | garbage token -> 401 Token invalid | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | expired token -> 401 Token invalid | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | wrong-secret token -> 401 | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | unknown device -> 401 Device not found | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | missing 'Bearer ' prefix -> 401 | PASS |  |
| `GET /v1/shayaribox/items/featured` | no token -> 401 Token missing | PASS |  |
| `GET /v1/shayaribox/items/featured` | garbage token -> 401 Token invalid | PASS |  |
| `GET /v1/shayaribox/items/featured` | expired token -> 401 Token invalid | PASS |  |
| `GET /v1/shayaribox/items/featured` | wrong-secret token -> 401 | PASS |  |
| `GET /v1/shayaribox/items/featured` | unknown device -> 401 Device not found | PASS |  |
| `GET /v1/shayaribox/items/featured` | missing 'Bearer ' prefix -> 401 | PASS |  |
| `GET /v1/shayaribox/games/truth-dare` | no token -> 401 Token missing | PASS |  |
| `GET /v1/shayaribox/games/truth-dare` | garbage token -> 401 Token invalid | PASS |  |
| `GET /v1/shayaribox/games/truth-dare` | expired token -> 401 Token invalid | PASS |  |
| `GET /v1/shayaribox/games/truth-dare` | wrong-secret token -> 401 | PASS |  |
| `GET /v1/shayaribox/games/truth-dare` | unknown device -> 401 Device not found | PASS |  |
| `GET /v1/shayaribox/games/truth-dare` | missing 'Bearer ' prefix -> 401 | PASS |  |
| `GET /v1/shayaribox/categories` | 200, every field + type matches the app model | PASS | 16 categories |
| `GET /v1/shayaribox/categories` | Content-Type is JSON UTF-8 | PASS |  |
| `GET /v1/shayaribox/categories` | filter type=paheli | PASS | 1 result(s) |
| `GET /v1/shayaribox/categories` | includeAdult=false hides 18+ | PASS |  |
| `GET /v1/shayaribox/categories` | includeAdult default true (app needs adultCategories) | PASS |  |
| `GET /v1/shayaribox/categories` | invalid type -> 422 | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | first page: 200, page meta + item fields | PASS | total=6 totalPages=2 |
| `GET /v1/shayaribox/categories/{categoryId}/items` | last page: hasMore=false, nextPage=null | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | pages do not overlap | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | page out of range -> 200, data=[], hasMore=false | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | the app's own request (page=1&pageSize=20) | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | page=0 -> 422 | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | pageSize=0 -> 422 | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | pageSize=51 -> 422 | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | page=abc -> 422 | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | sort=random -> 422 | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | sort=popular orders by likes desc | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | sort=oldest is latest reversed | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | unknown category -> 404 category_not_found | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | paheli items carry an answer | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | muhavara items carry a meaning | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | shayari items: answer = null | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | 18+ category items have isAdult=true | PASS |  |
| `GET /v1/shayaribox/items/featured` | 200, item fields | PASS | 16 items |
| `GET /v1/shayaribox/items/featured` | includeAdult=false | PASS |  |
| `GET /v1/shayaribox/items/featured` | limit=3 | PASS |  |
| `GET /v1/shayaribox/items/featured` | limit=0 / 51 -> 422 | PASS |  |
| `GET /v1/shayaribox/games/truth-dare` | 200, truths[] + dares[] of strings | PASS | 50 truths, 50 dares |
| `admin` | no X-Admin-Key -> 403 | PASS |  |
| `admin` | wrong X-Admin-Key -> 403 | PASS |  |
| `admin` | PUT category -> 200 | PASS |  |
| `admin` | PUT category bad colour -> 422 | PASS |  |
| `GET /v1/shayaribox/categories/{categoryId}/items` | empty category -> data=[], total=0, totalPages=0, hasMore=false | PASS |  |
| `admin` | POST items -> 201 | PASS |  |
| `admin` | POST duplicate id -> 409 | PASS |  |
| `admin` | POST unknown category -> 404 | PASS |  |
| `admin` | POST empty list -> 422 | PASS |  |
| `admin` | PATCH item hidden -> 200 and gone from feed | PASS |  |
| `admin` | PATCH unknown item -> 404 | PASS |  |
| `admin` | inactive category -> 404 for items, not listed | PASS |  |
| `admin` | inactive category not counted | PASS |  |
| `admin` | POST truth-dare existing text -> added 0 | PASS |  |
| `Kahani (regression)` | GET /health | PASS |  |
| `Kahani (regression)` | GET /v1/devices/me | PASS |  |
| `Kahani (regression)` | GET /v1/feed | PASS |  |
| `Kahani (regression)` | GET /v1/config | PASS |  |
| `Kahani (regression)` | GET /openapi.json lists both | PASS |  |

74/74 passed
