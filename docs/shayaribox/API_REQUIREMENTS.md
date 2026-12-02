# ShayariBox API: requirement document

Status: implemented in `app/shayaribox/`, verified against a local run (see `TEST_REPORT.md`).
Every sample below is copied from a real response of the local server, not written by hand.

## 1. Sources studied

| Source | What it gave |
| --- | --- |
| Flutter app `lib/core/api/*`, `lib/features/content/**`, `lib/features/games/**` | Every network call the app makes and the JSON fields it parses |
| `content_seed_datasource.dart` | The 16 categories (ids, titles, colours, flags) and the item shape |
| `truth_dare_repository.dart`, `truth_dare.dart` | Truth/Dare payload |
| Kahani API on `http://138.252.101.242:8282/openapi.json` (read-only GET) | Token API, auth scheme, error style. Prod has no ShayariBox routes yet (`/v1/shayaribox/categories` → 404) |
| Kahani source (`app/core/security.py`, `app/api/*`) | Same code as prod; auth dependency `current_device` is reused |

## 2. Feature → API map

| App feature / screen | Code that calls it | API |
| --- | --- | --- |
| App start (any API call) | `ApiClient` (new `DeviceTokenStore`) | `POST /v1/devices/register` (existing Kahani token API) |
| Home: category grid, "Bhakti Corner"; Discover tab filters (Shayari, Quotes, Jokes, Muhavare, Paheliyan, Bhakti); 18+ section in Profile | `ContentProvider.load()` → `getCategories()` | `GET /v1/shayaribox/categories` |
| Category feed (infinite scroll, pull to refresh) | `ContentProvider.loadMore()` → `getItems(id, page)` | `GET /v1/shayaribox/categories/{categoryId}/items` |
| Home "Aaj ki Pasand" carousel | `ContentProvider.load()` → `getFeatured()` | `GET /v1/shayaribox/items/featured` |
| Games → Spin the Bottle (Truth / Dare) | `TruthDareRepository.load()` | `GET /v1/shayaribox/games/truth-dare` |
| Content team (no app screen) | admin only | `PUT/POST/PATCH /v1/shayaribox/admin/...` |

Features that need **no API** (checked in code, they are fully on-device):
favourites (Isar), creator/editor, love calculator maths + history (Isar; only its coin price uses the API), friendly
coin flip, dice, spin wheel, tap battle,
profile (SharedPreferences), themes, Explore poets (static `poets_data.dart` + Wikipedia web view).

## 3. Common rules

- Base URL: DEV `http://<host>:8000`, PROD `http://138.252.101.242:8282`. All ShayariBox routes start with `/v1/shayaribox`.
- Responses are `application/json; charset=utf-8`. JSON keys are camelCase (that is what the app already parses).
- **Auth:** every public ShayariBox route needs `Authorization: Bearer <token>`. The token comes from the existing Kahani
  token API (`POST /v1/devices/register`), HS256 JWT, valid `JWT_EXPIRE_DAYS` (365). Admin routes need `X-Admin-Key`.
- Only `status = published` items and `isActive = true` categories are ever returned.
- Item `type` always equals its category's `type`.

### Error format

| Status | When | Body |
| --- | --- | --- |
| 401 | no / malformed `Authorization` header | `{"detail": "Token missing"}` |
| 401 | bad signature, expired, garbage token | `{"detail": "Token invalid"}` |
| 401 | valid token, device row deleted | `{"detail": "Device not found"}` |
| 403 | admin route without / wrong `X-Admin-Key` | `{"detail": "Admin key required"}` |
| 404 | unknown or inactive category / item | `{"detail": {"code": "category_not_found", "message": "..."}}` |
| 409 | admin: item id already exists | `{"detail": {"code": "item_exists", "message": "..."}}` |
| 422 | invalid query / body (e.g. `page=0`, `pageSize=999`, `type=abc`) | FastAPI default: `{"detail": [{"type", "loc", "msg", "input", ...}]}` |

The 401/403/422 bodies are the existing Kahani behaviour (same dependency), so the app handles both APIs the same way.

## 4. Endpoints

### 4.0 `POST /v1/devices/register` (existing Kahani token API, unchanged)

- Purpose: get the Bearer token. Idempotent per `device_id` (same device, fresh token).
- Auth: none. Header `Content-Type: application/json`.
- Body:

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `device_id` | string, 8..128 | yes | app generates a random id once and stores it |
| `fcm_token` | string ≤512 \| null | no | ShayariBox sends nothing |
| `timezone` | string | no | default `Asia/Kolkata` |

- 200 response (`DeviceOut`): `token` string\|null (always set on register), `streak_count` int, `longest_streak` int,
  `notifications_enabled` bool, `timezone` string.
- 422 if `device_id` is shorter than 8 or missing.

```http
POST /v1/devices/register
Content-Type: application/json

{"device_id": "sb-3f9c0e2a7b5d4c1e9a8f6b2d0c4e7a19"}
```
Sample responses for every endpoint: section 7.

### 4.1 `GET /v1/shayaribox/categories`

- Screen: Home, Discover, Profile 18+ section.
- Not paginated: the full list is small (16 rows) and the app needs all of it at once for its client-side filters.
- Query:

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `type` | `shayari`\|`quote`\|`joke`\|`muhavara`\|`paheli` | none | filter |
| `includeAdult` | bool | `true` | the app hides 18+ itself until the age gate is passed, but needs the list (`adultCategories`) |

- Sort: `sortOrder` asc, then `id`.
- Response `200`:

| Field | Type | Nullable |
| --- | --- | --- |
| `data` | Category[] | no |
| `data[].id` | string (slug) | no |
| `data[].title` | string | no |
| `data[].hindiTitle` | string | no |
| `data[].type` | enum string | no |
| `data[].emoji` | string | no |
| `data[].gradient` | string[] (≥2, `#RRGGBB`) | no |
| `data[].isAdult` | bool | no |
| `data[].isDevotional` | bool | no |
| `data[].itemCount` | int (published items) | no |
| `total` | int | no |

- Empty state: `{"data": [], "total": 0}` with 200 (e.g. `type` with no categories). The app then keeps its seed list.

### 4.2 `GET /v1/shayaribox/categories/{categoryId}/items`

- Screen: category feed (`ContentFeedPage`), infinite scroll; next page is requested 2 cards before the end.
- Path: `categoryId` string slug (e.g. `love-shayari`).
- Query:

| Param | Type | Default | Notes |
| --- | --- | --- | --- |
| `page` | int ≥1 | 1 | 1-based |
| `pageSize` | int 1..50 | 20 | the app sends 20 |
| `sort` | `latest`\|`popular`\|`oldest` | `latest` | `latest` = newest first; `popular` = most likes |

- Response `200`:

| Field | Type | Nullable |
| --- | --- | --- |
| `data` | Item[] | no |
| `data[].id` | string | no |
| `data[].categoryId` | string | no |
| `data[].type` | enum string | no |
| `data[].text` | string (may contain `\n`) | no |
| `data[].author` | string | **yes** |
| `data[].answer` | string (muhavara meaning / paheli answer) | **yes** (null for other types) |
| `data[].isAdult` | bool | no |
| `data[].likes` | int | no |
| `page` | int | no |
| `pageSize` | int | no |
| `total` | int (all published items in the category) | no |
| `totalPages` | int (0 when empty) | no |
| `hasMore` | bool | no |
| `nextPage` | int | **yes** (null on the last page) |

- Out of range page (`page > totalPages`): 200, `data: []`, `hasMore: false`, `nextPage: null`.
- Empty category: 200, `data: []`, `total: 0`, `totalPages: 0`, `hasMore: false`.
- Unknown / inactive category: 404 `category_not_found`.

### 4.3 `GET /v1/shayaribox/items/featured`

- Screen: Home "Aaj ki Pasand" carousel.
- Not paginated (carousel, capped by `limit`).
- Query: `limit` int 1..50 (default 20); `includeAdult` bool (default `true`, the app filters 18+ on device).
- Sort: `featuredRank` asc, then newest.
- Response `200`: `{"data": Item[], "total": int}` (same Item shape as 4.2; `total` = number returned).
- Empty state: `{"data": [], "total": 0}`. The app falls back to seed featured items.

### 4.4 `GET /v1/shayaribox/games/truth-dare`

- Screen: Games → Spin the Bottle. The app merges these with its 20 built-in prompts each (duplicates dropped).
- Response `200`: `{"truths": string[], "dares": string[]}` (active prompts, `sortOrder` order). Empty → `[]` / `[]`.

### 4.5 Admin (content team, header `X-Admin-Key`)

| Method + path | Body | Result |
| --- | --- | --- |
| `PUT /v1/shayaribox/admin/categories/{id}` | `title, hindiTitle, type, emoji, gradient[], isAdult, isDevotional, sortOrder, isActive` | 200 Category (create or update) |
| `POST /v1/shayaribox/admin/items` | `{"items": [{id?, categoryId, text, author?, answer?, isAdult?, isFeatured?, featuredRank?, likes?}]}` (1..100) | 201 `{"created": n, "ids": [...]}`; 404 unknown category; 409 duplicate id |
| `PATCH /v1/shayaribox/admin/items/{id}` | any of `text, author, answer, isAdult, isFeatured, featuredRank, likes, status (published\|hidden)` | 200 Item |
| `POST /v1/shayaribox/admin/truth-dare` | `{"truths": [...], "dares": [...]}` | 201 `{"added": n}` (existing texts are skipped) |

Content is loaded the first time with `python -m app.shayaribox.seed` (idempotent: re-running adds nothing).

## 5. Data model (new tables, prefix `sb_`, migration `0009`)

| Table | Columns |
| --- | --- |
| `sb_categories` | `id` varchar(64) PK, `title`, `hindi_title`, `type`, `emoji`, `gradient` JSON, `is_adult`, `is_devotional`, `sort_order`, `is_active`, `created_at`, `updated_at` |
| `sb_items` | `pk` bigint PK, `id` varchar(64) unique, `category_id` FK, `type`, `text`, `author`?, `answer`?, `is_adult`, `is_featured`, `featured_rank`, `likes`, `status`, `created_at`, `updated_at` |
| `sb_truth_dare` | `pk`, `kind` (truth\|dare), `text`, `sort_order`, `is_active`, `created_at`; unique (`kind`, `text`) |

No Kahani table is changed. The only shared table is `devices` (read, through the existing token API).

## 6. Unclear or missing (decisions taken)

1. **No real ShayariBox data existed.** Prod has no ShayariBox routes and the app had one seed item per category.
   The seed script loads the 16 app categories (same ids/colours) plus original starter content
   (6 items per category, 8 for muhavare/paheliyan = 100 items; 50 truths, 50 dares). The content team should extend it with the admin routes.
2. **Auth was not defined for ShayariBox.** Decision: reuse the Kahani device token (required by the brief).
   The app now registers once and stores the token; on a 401 it registers again and retries once.
3. **Route prefix.** The old draft contract used `/v1/categories`. Decision: `/v1/shayaribox/...` so the two products
   never collide; the app's endpoint constants were updated.
4. **Search / sorting.** The app has no search box and no sort control. Only `sort` on items and `type` on categories are
   offered; no UI was added. Full-text search is left for when the app needs it.
5. **Likes are read-only.** The app shows a like count but has no like button that calls the API (favourites are local).
   No like endpoint was added.
6. **Featured selection** is a flag set by the content team (`isFeatured`, `featuredRank`), not an algorithm.
7. **Android release build** had no `INTERNET` permission in `main/AndroidManifest.xml` (only debug/profile had it),
   and both servers are plain HTTP. Added `INTERNET` + cleartext permission (Android) and ATS exception (iOS) so the
   app can reach them. Recommend HTTPS for prod; then cleartext can be removed.
8. Poets (Explore) stay static in the app; no API was asked for by the code.

## 7. Verified sample responses (captured from the local server by `app/shayaribox/smoke_test.py`)

Lists are cut to 1-3 entries; everything else is verbatim. Tokens are shortened.

### Token API

```json
{
  "token": "eyJhbGciOiJIUzI1NiIs...",
  "streak_count": 0,
  "longest_streak": 0,
  "notifications_enabled": true,
  "timezone": "Asia/Kolkata"
}
```
Validation error (`device_id` too short), 422:

```json
{"detail":[{"type":"string_too_short","loc":["body","device_id"],"msg":"String should have at least 8 characters","input":"abc","ctx":{"min_length":8}}]}
```
### Categories

```http
GET /v1/shayaribox/categories
Authorization: Bearer <token>
```
```json
{
  "data": [
    {
      "id": "love-shayari",
      "title": "Love Shayari",
      "hindiTitle": "प्यार भरी शायरी",
      "type": "shayari",
      "emoji": "💖",
      "gradient": [
        "#FF4E8A",
        "#FF8A5B"
      ],
      "isAdult": false,
      "isDevotional": false,
      "itemCount": 6
    },
    {
      "id": "sad-shayari",
      "title": "Sad Shayari",
      "hindiTitle": "दर्द भरी शायरी",
      "type": "shayari",
      "emoji": "💔",
      "gradient": [
        "#434B7A",
        "#7A5C9E"
      ],
      "isAdult": false,
      "isDevotional": false,
      "itemCount": 6
    }
  ],
  "total": 16
}
```
### Items, first page

```http
GET /v1/shayaribox/categories/love-shayari/items?page=1&pageSize=4
Authorization: Bearer <token>
```
```json
{
  "data": [
    {
      "id": "love-1",
      "categoryId": "love-shayari",
      "type": "shayari",
      "text": "तेरी मुस्कान से रोशन है मेरा हर सवेरा,\nतू साथ हो तो लगता है पूरा जहाँ मेरा।",
      "author": null,
      "answer": null,
      "isAdult": false,
      "likes": 1240
    },
    {
      "id": "love-2",
      "categoryId": "love-shayari",
      "type": "shayari",
      "text": "तुम्हारी बातों में कुछ ऐसा जादू है,\nकि दिल हर बार तुम्हें सुनने को बेक़ाबू है।",
      "author": null,
      "answer": null,
      "isAdult": false,
      "likes": 620
    }
  ],
  "page": 1,
  "pageSize": 4,
  "total": 6,
  "totalPages": 2,
  "hasMore": true,
  "nextPage": 2
}
```
### Items, last page

```http
GET /v1/shayaribox/categories/love-shayari/items?page=2&pageSize=4
Authorization: Bearer <token>
```
```json
{
  "data": [
    {
      "id": "love-5",
      "categoryId": "love-shayari",
      "type": "shayari",
      "text": "तू पास हो तो वक़्त ठहर-सा जाता है,\nतू दूर हो तो हर लम्हा सताता है।",
      "author": null,
      "answer": null,
      "isAdult": false,
      "likes": 248
    }
  ],
  "page": 2,
  "pageSize": 4,
  "total": 6,
  "totalPages": 2,
  "hasMore": false,
  "nextPage": null
}
```
### Items, page out of range

```http
GET /v1/shayaribox/categories/love-shayari/items?page=7&pageSize=4
Authorization: Bearer <token>
```
```json
{
  "data": [],
  "page": 7,
  "pageSize": 4,
  "total": 6,
  "totalPages": 2,
  "hasMore": false,
  "nextPage": null
}
```
### Items, empty category

```http
GET /v1/shayaribox/categories/<empty-category>/items
Authorization: Bearer <token>
```
```json
{
  "data": [],
  "page": 1,
  "pageSize": 20,
  "total": 0,
  "totalPages": 0,
  "hasMore": false,
  "nextPage": null
}
```
### Paheli item (answer set)

```http
GET /v1/shayaribox/categories/paheliyan/items
Authorization: Bearer <token>
```
```json
{
  "id": "paheli-1",
  "categoryId": "paheliyan",
  "type": "paheli",
  "text": "हरी थी मन भरी थी, लाख मोती जड़ी थी,\nराजा जी के बाग़ में दुशाला ओढ़े खड़ी थी। 🤔",
  "author": null,
  "answer": "भुट्टा (मक्का) 🌽",
  "isAdult": false,
  "likes": 1120
}
```
### Unknown category, 404

```http
GET /v1/shayaribox/categories/does-not-exist/items
Authorization: Bearer <token>
```
```json
{
  "detail": {
    "code": "category_not_found",
    "message": "Category 'does-not-exist' not found"
  }
}
```
### Featured

```http
GET /v1/shayaribox/items/featured
Authorization: Bearer <token>
```
```json
{
  "data": [
    {
      "id": "love-1",
      "categoryId": "love-shayari",
      "type": "shayari",
      "text": "तेरी मुस्कान से रोशन है मेरा हर सवेरा,\nतू साथ हो तो लगता है पूरा जहाँ मेरा।",
      "author": null,
      "answer": null,
      "isAdult": false,
      "likes": 1240
    },
    {
      "id": "sad-1",
      "categoryId": "sad-shayari",
      "type": "shayari",
      "text": "भीड़ में रहकर भी तन्हा रहना सीख लिया,\nतुझे खोकर हमने ख़ुद से मिलना सीख लिया।",
      "author": null,
      "answer": null,
      "isAdult": false,
      "likes": 980
    }
  ],
  "total": 16
}
```
### Truth / Dare

```http
GET /v1/shayaribox/games/truth-dare
Authorization: Bearer <token>
```
```json
{
  "truths": [
    "Tumhara sabse embarrassing moment kaunsa tha? 😳",
    "Tumhara pehla crush kaun tha?",
    "Aisa koi secret batao jo yahan kisi ko nahi pata 🤫"
  ],
  "dares": [
    "Apna favourite gaana 2 line gaao 🎤",
    "10 second ke liye apna best dance step dikhao 💃",
    "Apne left wale insaan ke liye ek shayari bolo ✍️"
  ]
}
```
### 401 responses

```json
{"detail": "Token missing"}
{"detail": "Token invalid"}
{"detail": "Device not found"}
```

## Accounts and coins (migration 0010)

The server owns every balance, price and game result; the app only shows them.
There is no offline fallback. Friendly Coin Flip (0 coins) never calls the API.

Every request needs the device `Authorization` header. Routes marked 🔑 also need
`X-User-Token: <sessionToken>` from signup/login. That token only works together
with the same device's token. The app keeps it in the Android Keystore / iOS
Keychain, never stores the passkey, and refuses these calls in PROD until the
base URL is `https://`.

| Method and path (`/v1/shayaribox` + …) | Body | Returns |
| --- | --- | --- |
| `GET /coins/config` | | prices, rewards, bets, payouts |
| `POST /auth/signup` | `phone, passkey, name, age` | `201` account + `sessionToken` (+100 coins) |
| `POST /auth/login` | `phone, passkey` | account + `sessionToken` |
| `POST /auth/logout` 🔑 | | `204` |
| `GET /me` 🔑 | | account |
| `PATCH /me` 🔑 | `name` | account |
| `POST /me/delete` 🔑 | `passkey` | `204`, erases personal data and history |
| `GET /wallet/transactions?page=1&pageSize=20` 🔑 | | coin history, newest first |
| `POST /wallet/daily-bonus` 🔑 | | wallet (+50, once per IST day) |
| `POST /wallet/spend` 🔑 | `requestId, purpose` | wallet |
| `POST /games/rounds` 🔑 | `requestId, game, bet, pick` | round + wallet |
| `POST /ads/rewarded/start` 🔑 | | `nonce, userId, coins` |
| `GET /ads/rewarded/{nonce}` 🔑 | | `status` (`pending`/`credited`), `coins`, wallet |
| `POST /ads/rewarded/{nonce}/dev-complete` 🔑 | | local testing only, `404` in production |
| `GET /ads/admob/ssv` | | called by Google (signed), no tokens |

- `phone`: Indian mobile number, stored as `+91XXXXXXXXXX`. `passkey`: 4 digits, not like
  `1111`, `1234` or `4321`. `age`: 18 or more.
- `purpose`: `love_calculator` (10 coins) or `adult_unlock` (100 coins).
- `requestId`: 8..64 characters of `A-Z a-z 0-9 _ -`, new for every action. Sending the
  same one again returns the first result and never charges twice.
- `bet`: 10, 25, 50 or 100.

| `game` | `pick` | Comes back (stake included) |
| --- | --- | --- |
| `coin_flip` | `heads`, `tails` | 2x |
| `seven_up_down` | `down` (2–6), `seven`, `up` (8–12) | 2x, 5x, 2x |
| `khazana` | `1`..`6` | one box each of 3x, 2x, 1x; three boxes of 0x |

```json
{
  "round": {
    "id": "…", "game": "seven_up_down", "bet": 10, "pick": "up", "outcome": "seven",
    "details": {"dice": [3, 4]}, "result": "lose", "delta": -10, "playedAt": "2026-12-01T12:48:40Z"
  },
  "wallet": {
    "balance": 215, "streak": 0, "bestStreak": 1, "played": 4, "won": 1, "lost": 2,
    "coinsWon": 100, "coinsLost": 35, "canClaimDailyBonus": true
  }
}
```

`result` is `win`, `lose` or `draw` (bet returned). An account is
`{"user": {id, phone, name, age, createdAt}, "wallet": {...}}`. A history entry is
`{id, kind, amount, balanceAfter, createdAt, round|null}` with `kind` = `welcome`,
`daily_bonus`, `ad_reward`, `bet`, `love_calculator` or `adult_unlock`.

**Ads:** the app calls `start`, shows the ad with `userId` and `nonce`, then polls the
status. Only Google's signed callback adds the 50 coins, once per ad. Ads are offered
below 100 coins, up to 20 a day.

**Errors** are `{"detail": {"code", "message", ...}}`:

| Status | `code` |
| --- | --- |
| 401 | `login_required`, `invalid_credentials` |
| 403 | `underage`, `wrong_passkey` |
| 404 | `reward_not_found` |
| 409 | `phone_taken`, `insufficient_coins` (+ `needed`), `bonus_claimed`, `request_conflict`, `enough_coins` |
| 422 | `invalid_phone`, `weak_passkey`, `invalid_bet`, `invalid_pick` |
| 429 | `account_locked` (+ `retryAfterSeconds`), `signup_limit`, `ad_limit` |
| 503 | `accounts_unavailable` (production without `SB_PASSKEY_PEPPER`) |

Five wrong passkeys lock the account for 15 minutes, the next five for 1 hour, then 24 hours each time.

This section is written from the schemas and checked by `tests/test_shayaribox_coins.py`.
Production checklist: `RUN_LOCAL.md`.
