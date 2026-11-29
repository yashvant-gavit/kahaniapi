# Kahani Backend (Phase 1)

Hindi shayari / quotes app ka backend. FastAPI + PostgreSQL + Redis (arq worker) + Claude (Haiku/Sonnet).

**Phase 1 mein hai:** device-ID token, mood feed + For You, daily content, naam wali shayari, "meri baat shayari mein",
like/share/copy/read tracking, favourites, streak, FCM token store + daily push, quota (rewarded-ad ke liye taiyaar),
moderation (self-harm par helpline), admin endpoints.
**Kahani:** series (roz ek episode, Sonnet 5.5, follow + push) aur kahani generator.
**AdMob:** rewarded-ad verification, native ad placement (`ad_slots`), ad-free premium (Google Play), episode gating, video status (.mp4).
**Baad mein:** login merge, admin UI. Details: `docs/ARCHITECTURE.md`.

## Local chalane ke steps (Windows)

Zaroorat: Python 3.12+, Docker Desktop.

```powershell
cd D:\Backend
copy .env.example .env            # phir .env mein JWT_SECRET / ADMIN_API_KEY badal lo
docker compose up -d db redis     # Postgres + Redis

python -m venv .venv
.venv\Scripts\activate
pip install -r requirements-dev.txt

alembic upgrade head              # tables banao
uvicorn app.main:app --reload     # API  -> http://localhost:8000/docs
```

Doosre terminal mein worker (daily content + push):

```powershell
.venv\Scripts\activate
arq app.workers.worker.WorkerSettings
```

**Pehle din ka content** (worker raat 2 baje kal ka banata hai, isliye pehli baar haath se chalao):

```powershell
curl -X POST "http://localhost:8000/v1/admin/daily/generate" -H "X-Admin-Key: <ADMIN_API_KEY>"
```

Series ka pehla episode turant dekhne ke liye:

```powershell
curl -X POST "http://localhost:8000/v1/admin/series" -H "X-Admin-Key: <ADMIN_API_KEY>" -H "Content-Type: application/json" -d '{"mood":"romantic","total_episodes":5}'
```

`ANTHROPIC_API_KEY` khaali ho to built-in **FakeLLM** chalta hai (nakli shayari, sirf testing ke liye).
Asli shayari ke liye key `.env` mein daalo.

## Tests

```powershell
pytest                      # SQLite, bina Docker ke
$env:TEST_DATABASE_URL="postgresql+asyncpg://kahani:kahani@localhost:5432/kahani_test"; pytest   # real Postgres
```

## Ubuntu server par deploy (baad mein)

```bash
git clone <repo> && cd Backend
cp .env.example .env && nano .env      # asli secrets, ANTHROPIC_API_KEY, FIREBASE_CREDENTIALS_FILE
docker compose --profile app up -d --build
```

API 8000 par chalega. Upar nginx + HTTPS (certbot) lagana. `db` aur `redis` ke ports server par bahar mat kholna.

## Mobile app ke liye flow

1. First launch: `POST /v1/devices/register {device_id, fcm_token}` -> `token` (har request mein `Authorization: Bearer`).
2. App open: `POST /v1/devices/checkin` (streak).
3. Home: `GET /v1/daily`, `GET /v1/feed?mood=sad&cursor=...` (mood khaali = For You).
4. Events: queue karke `POST /v1/events` (max 100): view, like, unlike, share, copy, read(value = ms).
5. Naam shayari: `POST /v1/generate/name-shayari`. `status` = `ok` | `blocked` | `support`.
   `support` par shayari ki jagah `message` (helpline) dikhao. 429 `quota_exceeded` par rewarded ad dikhao.
6. Kahani: `GET /v1/series` -> `GET /v1/series/{id}/episodes` -> `GET /v1/content/{episode_id}` (padhne ki screen) ->
   `POST /v1/series/{id}/progress`. Apni kahani: `POST /v1/generate/story` (429 `quota_exceeded` par rewarded ad).
7. Share card (text ko background par) app khud banayega.

## AdMob rewarded ad setup

1. AdMob console -> aapka rewarded ad unit -> **Server-side verification** -> enable.
2. **Callback URL:** `https://<aapka-domain>/v1/ads/admob/ssv` (public HTTPS zaroori hai; Ubuntu server + nginx/certbot ke baad).
3. `.env` mein `ADMOB_AD_UNIT_IDS=<ad unit ki sankhya>` daalo (ad unit `ca-app-pub-123/456` ho to `456`).
4. App: ad dikhane se pehle `POST /v1/ads/rewarded/start` -> `nonce`, `user_id`. Inhe `ServerSideVerificationOptions` mein
   `customData` aur `userId` ki tarah set karo. Ad ke baad `GET /v1/ads/rewarded/{nonce}` ko 2 sec par poll karo (max ~15 sec)
   jab tak `status == "credited"`. Test ads ke saath bhi callback aata hai.

Local test (public URL ke bina): `start` se nonce lo, phir
`curl.exe -X POST "http://localhost:8000/v1/admin/ads/simulate-reward?nonce=<nonce>" -H "X-Admin-Key: <ADMIN_API_KEY>"`.
Asli callback local par test karna ho to `cloudflared tunnel --url http://localhost:8000` jaisa tunnel use karo.

## Video status: ffmpeg zaroori hai

- **Windows:** `winget install Gyan.FFmpeg` (naya terminal kholo). Phir API chala kar `GET /v1/admin/video/health` (X-Admin-Key ke saath) -> `"ok": true` aana chahiye.
  ffmpeg PATH mein na ho to `.env` mein `FFMPEG_PATH=C:\ffmpeg\bin\ffmpeg.exe`.
- **Ubuntu / Docker:** Dockerfile mein ffmpeg install hai. Bina Docker: `sudo apt install ffmpeg`.
- Fonts project mein hi hain (`app/assets/fonts`, OFL license), system fonts ki zaroorat nahi.
- Videos `MEDIA_DIR` (default `media/`) mein jaate hain aur `/media/videos/<id>.mp4` se milte hain. Server par `PUBLIC_BASE_URL` apna domain rakho.
  Production mein nginx se `/media/` seedha serve karna behtar hai.

## Video ke liye photo backgrounds (Pexels / Pixabay)
Video ka background ab asli photo ho sakta hai (halka zoom + pan, upar Hindi text). Photos Pexels aur Pixabay (dono free) se aati hain.

1. Keys banao: Pexels https://www.pexels.com/api/ (turant milti hai) aur Pixabay https://pixabay.com/api/docs/ (login karke page par dikhti hai).
2. `.env` mein `PEXELS_API_KEY=...` aur `PIXABAY_API_KEY=...` daalo, API aur worker restart karo.
3. Library bharo (ek baar, ya roz worker 05:00 IST par khud karta hai):
   `POST /v1/admin/photos/fetch?theme=love&count=8` (header `X-Admin-Key`), sab themes ke liye `theme` hata do.
4. Dekho kya aaya: `GET /v1/admin/photos?theme=love`. Jo photo pasand na aaye: `POST /v1/admin/photos/<id>/status?status=rejected`.

Bina keys ke ya khaali library par video pehle jaisa gradient background hi banata hai, kuch toot'ta nahi.

**Copyright/licence ke niyam jo code mein hain**
- Photos hamare server par download hoti hain (Pixabay permanent hotlinking mana karta hai); har photo ke saath provider, page URL aur photographer save hota hai.
- Pexels photographer ka credit maangta hai: video ke neeche chhota "Photo: Naam / Pexels" likha aata hai (`VIDEO_CREDIT_IN_VIDEO=false` se band ho sakta hai) aur API response mein `credit` + `credit_url` aate hain, app ko wo video ke paas dikhana chahiye. App ke About/Credits screen par "Photos by Pexels / Pixabay" likho.
- Pixabay ki requests 24 ghante cache hoti hain aur roz sirf thodi photos (har theme ki `PHOTO_FETCH_PER_THEME`) download hoti hain, mass download nahi.
- Filter: known characters/brands/logos, hinsa/adult shabd, aur (default mein) insaani chehre wali photos (`PHOTO_ALLOW_PEOPLE=false`) hata di jaati hain. Ye provider ke alt-text/tags par chalta hai, 100% pakka nahi, isliye `/v1/admin/photos` se ek baar nazar daal lo.
- Quality: sirf portrait, kam se kam 1080x1600 (Pixabay free API ke liye 1280px, sirf cartoon/illustration), bahut andheri/safed photo reject. Photo ki asli resolution se zyada zoom nahi hota.
- Photos `/media/photos` se public serve nahi hoti, sirf videos (`/media/videos`).

Naye API options: `POST /v1/video/render` mein `background` (`photo` | `gradient`) aur `theme` (`romantic|sad|god|love|cartoon`), `GET /v1/video/themes`. Kahani episode (unlocked) ka bhi video ban sakta hai, usme episode ka chhota teaser aata hai.

## Trending news image card (headline + photo)
`GET /v1/news/trending` aaj ki top khabrein image cards ki tarah deta hai: chhota Hindi headline + ek line ka summary, photo ke upar halke dark gradient ke saath (bright photo par gradient apne aap gehra hota hai). Card ek `.jpg` URL hota hai (`image_url`), jo app download/share kar sakti hai.

1. Key: https://gnews.io par free account banao, `.env` mein `GNEWS_API_KEY=...` daalo. Photos ke liye Pexels key bhi chahiye (upar wala section), warna card simple dark background par banta hai.
2. `alembic upgrade head`, phir API + worker restart.
3. Endpoints (device token ke saath):
   - `GET /v1/news/trending?category=general&format=portrait&limit=3` -> list of cards
   - `GET /v1/news/top?response=image` -> sidhe image file; `response=json` -> card ka JSON
   - `GET /v1/news/categories`
   `format`: `portrait` 1080x1350, `square` 1080x1080, `story` 1080x1920.

**Kaise banta hai:** GNews top-headlines -> sensitive khabrein hata do (maut/hatya/hinsa/dange/aatank, Hindi + English) -> Claude Haiku headline (8 shabd tak) + summary apne shabdon mein likhta hai aur photo ke liye 3 English keywords deta hai -> keywords se Pexels/Pixabay ki license-wali photo -> Pillow card. Worker roz 07:00 IST par top-5 pehle se bana leta hai aur 3 din se purane cards hata deta hai.

**Copyright:** GNews ka `image` field jaan-boojhkar use nahi hota (wo publisher ki photo hai). Card par stock photo hoti hai, uska credit card par aur API (`credit`) mein hota hai, aur khabar ka source naam + original link (`source_url`) hamesha saath rehta hai. Headline model ki apni short rewriting hai, aur use sirf di gayi khabar ke tathya rakhne ko kaha gaya hai, phir bhi app mein "poori khabar padhein" link `source_url` par dena achha rahega.

**GNews free plan ki hadein:** 10 articles per request, data 12 ghante late (isliye "aaj ki" khabar kuch purani ho sakti hai), commercial use ke liye GNews ki terms aur paid plan check kar lo. List 30 minute cache hoti hai taaki daily quota na khatam ho.

## 3D cartoon story video (9:16 MP4)

`POST /v1/cartoon/videos` `{topic, language: hi|en, scenes: 4..6, music: true, animation: kenburns|i2v}` -> 202 + job id.
Poll `GET /v1/cartoon/videos/{id}` (status queued|running|ready|failed, stage script|images|voice|render, progress 0-100, `video_url`, `thumbnail_url`).
`POST /v1/cartoon/videos/{id}/retry` resumes a failed job (finished images/voices are reused).

Pipeline: Claude script (locked character looks) -> character sheet + one image per scene (Gemini or OpenAI) -> TTS per scene with word timings (ElevenLabs or edge-tts) -> ffmpeg (Ken Burns, synced Devanagari captions, ducked music) -> MP4.
Quota: `FREE_CARTOONS_PER_DAY` (a failed job is refunded). Health: `GET /v1/admin/cartoon/health`.
Keys + packages: see `.env.example`. Only extra package: `pip install edge-tts` (only for `TTS_PROVIDER=edge`).
Prompts never use brand names; music is generated or from your own `MUSIC_DIR`. Image/voice providers cost money per call.

## Photo / video -> cartoon (3D, anime, comic, clay)

`POST /v1/stylize/jobs` (multipart: `file`, `style` = 3d_pixar|anime_ghibli|comic_art|clay_3d, optional `custom_prompt`, `animate`=true for photos) -> 202 + job.
Poll `GET /v1/stylize/jobs/{id}`; when ready: `GET .../result` (PNG, or silent MP4 for a video), `GET .../animation` (photo + animate), `GET .../original` (the "before").
`POST .../retry` re-runs a failed job on the same upload (finished frames are reused). `DELETE .../{id}` removes the files at once. `GET /v1/stylize/styles` lists presets.

Accepts JPG/PNG/WEBP (<= 10 MB) and MP4/MOV (<= 10 s, <= 50 MB); the type is checked from the file bytes and the file must really decode.
Photo = 1 image call. Video = key frames (2/s, max 20) restyled with the first finished frame as a style anchor, then blended to 24 fps with ffmpeg (`-an`: no audio).
Privacy: originals/results are private (Authorization header needed, no /media URL), EXIF/GPS is dropped before the provider call, everything is deleted after `STYLIZE_RETENTION_DAYS`.
Needs `GEMINI_API_KEY` (IMAGE_PROVIDER=gemini), ffmpeg, `python-multipart`. Health: `GET /v1/admin/stylize/health`. Behind nginx set `client_max_body_size 60m;`.

## Ad-free premium (Google Play) setup

1. Play Console: subscriptions (jaise `adfree_monthly`, `adfree_yearly`) aur/ya one-time product `adfree_lifetime` banao.
2. Google Cloud mein service account banao, Play Console -> Users and permissions mein use invite karo (financial data + orders manage), JSON key download karo.
3. `.env`: `PLAY_PACKAGE_NAME`, `PLAY_SERVICE_ACCOUNT_FILE`, `PLAY_SUBSCRIPTION_IDS`, `PLAY_LIFETIME_IDS`.
4. App: kharidne ke baad `POST /v1/premium/verify {product_id, purchase_token}`; app start par bhi `queryPurchasesAsync` ke tokens bhejo (restore).
   App ko khud bhi `acknowledgePurchase` karna chahiye (3 din mein acknowledge na ho to Google refund kar deta hai).
5. Local test bina Google ke: `product_id` kuch bhi, token `dev-sub-123456789` ya `dev-lifetime-123456789` (ENV=prod par band).

## App ke liye naye flows

- App start: `GET /v1/config` (ads, premium, gating, products). Kharid ke baad dobara.
- Feed: `ad_slots` ke har index `i` par `items[i]` se pehle native ad dikhao.
- Episode `locked: true` ho to "ad dekho, khol do": `POST /v1/ads/rewarded/start {"purpose":"unlock","content_id":...}` -> ad -> `GET /v1/ads/rewarded/{nonce}` poll.
- Video: `POST /v1/video/render {content_id, style?}` -> `GET /v1/video/{id}` poll -> `url` download -> share.
