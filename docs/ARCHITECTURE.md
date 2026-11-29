# Architecture (Phase 1)

```
Mobile app ──HTTPS──> FastAPI (app/main.py) ──> PostgreSQL
                          │                        ▲
                          └─> Claude API           │
Redis <── arq worker (cron) ───────────────────────┘
              ├─ 02:00 IST  job_generate_daily  (kal ka shayari/quotes: Haiku; series ke naye episodes: Sonnet)
              └─ 08:00 IST  job_send_push       (FCM, aaj ki shayari)
```

## Tables
| Table | Kaam |
|---|---|
| devices | device_id, fcm_token, timezone, streak, bonus_credits |
| contents | shayari/quote (type, mood, body, status, daily_date, counters, score, body_hash unique = dedupe) |
| events | view/like/unlike/share/copy/read (tracking log) |
| likes | 1 like per device per content (counter inflate nahi hoga) |
| favourites | saved content |
| generations | user-input generation log: quota + audit |
| ad_rewards | rewarded-ad attempt: nonce, status pending/credited, transaction_id (unique), credits |
| entitlements | ad-free premium (Google Play): product, kind, purchase_token (unique), active, access_until |
| episode_unlocks | kis device ne kaun sa episode ad dekhkar kholi |
| ad_events | app se aaye ad impression/click/failed/paid (revenue) |
| videos | bani hui video status: content, style, status, file, size |
| series | kahani series: title, synopsis, mood, total_episodes, generated_count, next_episode_date, **bible** (kirdaar, setting, outline) |
| series_follows | kaun si series kaun follow karta hai + last_read_episode |

Episode = `contents` ki row (`type=kahani`, `source=ai_series`, `series_id`, `episode_no`, `daily_date` = release date,
`meta.summary` = agle episode ki continuity ke liye saar). Isliye like/share/favourite/read-time sab episodes par bhi chalte hain.
Series ke episodes shayari feed / `/daily` mein nahi aate.

`contents.status`: draft, published, rejected, private (user_generated, sirf owner ko dikhta hai).
`contents.source`: ai_daily (public feed), user_generated.

## Endpoints
- `POST /v1/devices/register`, `GET|PATCH /v1/devices/me`, `POST /v1/devices/checkin`
- `GET /v1/feed?mood=&cursor=&limit=`, `GET /v1/daily`
- `GET /v1/series?mood=&following=`, `GET /v1/series/{id}`, `GET /v1/series/{id}/episodes`
- `PUT|DELETE /v1/series/{id}/follow`, `POST /v1/series/{id}/progress` (padhne par auto-follow)
- `GET /v1/content/{id}` (episode / apni story / shayari ka poora text; push deep-link ke liye)
- `POST /v1/ads/rewarded/start`, `GET /v1/ads/rewarded/{nonce}`, `GET /v1/ads/admob/ssv` (Google ka callback)
- `GET /v1/config` (ads on/off, ad unit ids, gating, products), `POST /v1/ads/events`
- `POST /v1/premium/verify`, `GET /v1/premium/status`
- `GET /v1/video/styles`, `POST /v1/video/render`, `GET /v1/video/{id}`, files: `/media/videos/<id>.mp4`
- `POST /v1/events` (batch)
- `GET /v1/favourites`, `PUT|DELETE /v1/favourites/{id}`
- `GET /v1/generate/quota`, `POST /v1/generate/name-shayari`, `POST /v1/generate/my-words`, `POST /v1/generate/story`
- `GET /v1/admin/contents`, `POST /v1/admin/contents/{id}/status`, `POST /v1/admin/daily/generate`, `GET|POST /v1/admin/series`, `POST /v1/admin/series/{id}/next-episode`, `POST /v1/admin/series/{id}/status`, `GET /v1/admin/ads/summary`, `GET /v1/admin/video/health` (header `X-Admin-Key`)

## Kahani series (Sonnet 5.5)
1. **Bible:** Sonnet ek baar title, synopsis, setting, 3-5 kirdaar aur har episode ka 1-line outline banata hai.
2. **Episode:** har episode ke prompt mein bible + ab tak ke saare episodes ka saar + pichhle episode ka aakhri hissa jaata hai,
   isliye naam/ghatnayein consistent rehti hain. Beech ke episode cliffhanger par, aakhri episode sukhad ant par.
3. **Schedule:** raat ke job mein `active_series_target` (default 3) series chalu rakhi jaati hain (kam mood wali pehle),
   aur har active series ka agla episode `cadence_days` (default 1) ke hisaab se kal ki date par release hota hai.
   Episode fail ho to agli raat dobara try hota hai. 7 episode poore hone par series `completed`.
4. **Retention:** series follow karo ya episode padho -> follower. Subah 8 baje followers ko "naya episode" push.
5. **Kahani generator:** `POST /v1/generate/story` - user ke vichaar par ek chhoti kahani, sirf us device ko dikhti hai.
   Alag free limit (`FREE_STORIES_PER_DAY`, default 1); `bonus_credits` dono mein chalte hain.

Kahani mein hinsa ki ijazat hai (jaise pauranik yuddh), par gaali/ashleel/self-harm ab bhi block hain.

## AdMob rewarded ads (server-side verification)
1. App ad dikhane se pehle `POST /v1/ads/rewarded/start` -> `{nonce, user_id, rewards_left_today}`.
2. App `ServerSideVerificationOptions` mein `userId = user_id`, `customData = nonce` set karke ad dikhata hai.
3. Ad poora hone par Google `GET /v1/ads/admob/ssv?...&signature=...&key_id=...` call karta hai.
   Hum `&signature=` se pehle ka raw query string ECDSA/SHA-256 se Google ki public key (gstatic, cache) se verify karte hain.
   Galat signature -> 403. Sahi signature -> hamesha 200.
4. `custom_data` (nonce) se pending row mili aur `user_id` match hua -> `devices.bonus_credits += REWARDED_CREDITS`, ek hi baar
   (nonce + `transaction_id` unique; Google retry kare to `duplicate`).
5. App `GET /v1/ads/rewarded/{nonce}` ko ~2 sec par poll karta hai jab tak `status == credited`; response mein naya quota bhi hota hai.

Suraksha: nonce server ka banaya hota hai (fake user_id se credit nahi), roz ki limit `MAX_REWARDED_PER_DAY` (default 5),
nonce `REWARDED_NONCE_TTL_MINUTES` (60) mein expire, optional ad-unit allow-list `ADMOB_AD_UNIT_IDS`.
Dev mein public URL ke bina test: `POST /v1/admin/ads/simulate-reward?nonce=...` (ENV=prod par band).

## Episode gating
Har series ke pehle `FREE_EPISODES_PER_SERIES` (2) episode free. Baaki `locked: true` aate hain aur **body khaali** rehti hai
(`/v1/content/{id}`, favourites, sab jagah). Unlock: `POST /v1/ads/rewarded/start {"purpose":"unlock","content_id":"..."}` ->
ad -> wahi SSV callback -> `episode_unlocks` mein row (bonus_credits nahi milte). Premium users ke liye sab khula.

## Native ads
Server batata hai ad kahan lagana hai: `GET /v1/feed` ke jawab mein `ad_slots` = is page ke wo index jinke **pehle** native ad dikhana hai
(`NATIVE_AD_FIRST_AFTER`, `NATIVE_AD_EVERY` se, absolute index par, isliye pages ke beech consistent). Premium / `ADS_ENABLED=false`
par khaali. Ad unit ids aur frequency `GET /v1/config` se aate hain, badalne ke liye app update nahi chahiye.
App `POST /v1/ads/events` se impression/click/failed/paid bhejta hai; `GET /v1/admin/ads/summary` mein count aur revenue.

## Ad-free premium (Google Play Billing)
1. App BillingClient se kharidta hai (subscription ya lifetime) aur `purchase token` `POST /v1/premium/verify` par bhejta hai.
2. Server Google Play Developer API se verify karta hai (subscriptions v2 / products), `entitlements` mein rakhta hai, acknowledge karta hai.
3. Access: ACTIVE ya CANCELED (expiry tak), IN_GRACE_PERIOD par `PLAY_GRACE_ACCESS_DAYS` (2) din; ON_HOLD / PAUSED / EXPIRED par nahi.
4. Roz 03:00 IST worker expiring/grace/hold subscriptions dobara check karta hai (renew/cancel apne aap).
5. Restore: naya phone/reinstall -> `queryPurchasesAsync` ka token phir `verify` par; token us device par chala jaata hai (ek purchase = ek device).
Premium = koi ad nahi, saare episode khule, bade daily limits, video par watermark nahi.

## Video status (.mp4)
Shayari/quote -> 9:16 (720x1280), 10 sec, H.264, **bina audio**. Pillow Devanagari text ke layers banata hai (bundled Noto Sans / Tiro
fonts, Raqm shaping), ek ffmpeg call gradient background ko dheere pan karti hai aur lines ko ek-ek karke fade-in karti hai. 8 styles (har mood ke 2).
`POST /v1/video/render` turant `queued` lautata hai; app `GET /v1/video/{id}` poll karta hai jab tak `ready` + `url`; app .mp4 download karke share karta hai.
Same content+style dobara maange to wahi video, quota nahi katta. Fail ho to quota wapas. Files `VIDEO_RETENTION_DAYS` (7) baad worker hata deta hai
(dobara maangne par fir bante hain). Render process ke andar hota hai (semaphore se `VIDEO_MAX_CONCURRENT`=2), isliye worker ke bina bhi chalta hai.
Zaroorat: `ffmpeg`. Check: `GET /v1/admin/video/health`.

## Photo backgrounds (`services/photos.py`)
- Library, not live search: worker job `job_refresh_photos` (05:00 IST) downloads a few new photos per theme from Pexels/Pixabay into `MEDIA_DIR/photos` (not served publicly) and records provenance in `photos`.
- Quality gate (`process_download`): portrait 1.3-2.2 aspect, min size, not near-black/white, max side 2800px, re-encoded JPEG. Candidate text gate (`blocked_reason`): IP/brands, unsafe words, people (configurable).
- Render: `video._photo_background` crops 9:16, tints, adds an adaptive scrim; ffmpeg `zoompan` (2x source) gives a smooth slow zoom limited by the photo's real resolution. Missing/corrupt photo -> gradient fallback and the photo row is auto-rejected.
- `videos.photo_id/credit/credit_url` snapshot the credit shown to the user. Cache key of a video = device + content + style + watermark + photo theme.

## News cards (`services/news.py`, `services/news_card.py`)
- Provider: GNews top-headlines (`_fetch_gnews`), list cached `NEWS_CACHE_MINUTES`; a stale list is served if the provider fails. Provider `image` is ignored on purpose.
- `is_sensitive` drops crime/violence/death stories. `write_text` = Haiku rewrite (headline <=8 words, one-line summary, 3 photo keywords; keywords with people/brand words are dropped; LLM failure -> clipped source text).
- Photo: `photos.find_for_query` (keywords -> Pexels/Pixabay, quality gate, stored in the library with theme `news`, `variant` per story so a feed does not repeat one photo). No photo -> dark gradient card.
- `render_card` (pure Pillow): cover-fit photo, scrim that strengthens with photo brightness, headline (auto-fit, balanced lines), summary, source line, photo credit, category chip. Formats portrait/square/story.
- `news_cards` has one row per (article URL hash, format); parallel requests race on the unique key and the loser reuses the winner's row. Nightly cleanup deletes old rows + files.

## Safety layers
1. Input moderation (rules): self-harm -> `status: support` + Tele-MANAS 14416, abuse/sexual/violence -> `blocked`. Quota kharch nahi hota.
2. LLM system prompt: devanagari, original, koi asli shayar ki line nahi, user text sirf data (prompt injection se bachav).
3. Output moderation (rules) + dedupe; fail hone par retry, fir 503.
4. Sad mood: prompt mein self-harm ko glorify karna mana; output mein bhi check.

## Feed ranking
`score = (3*likes + 5*shares + 2*copies + 1) / (views + 20) + read-time bonus + freshness`.
For You = score + mood affinity (device ke like/share/copy se, max +0.1). Pichle dino mein dekha hua content skip.
Aaj ke din ka order stable rehta hai, isliye offset cursor chalta hai.

## Known limits / agle kadam
- Ranking ka formula shuruaati hai; 1-2 hafte ka data aane par weights tune karna.
- Moderation word lists chhoti hain; real traffic se badhani hongi.
- `/devices/register` par abhi rate limit nahi (Redis se lagana, ya nginx `limit_req`).
- Device-ID only: uninstall par data jata hai. Baad mein phone/Google login + `merge` endpoint.
- Rewarded ads: SSV callback ready. Baaki: native ads, ad-free (baad mein).
- Series: episodes ki cover image, "pehle episode free, baaki ad dekhkar" jaisa gating, series ka admin review UI.
- Video (.mp4 URL), admin UI: Phase 2.

## Cartoon story videos
`app/services/cartoon/`: `script.py` (validated JSON script, locked character looks, prompt builders) -> `images.py` (Gemini/OpenAI providers behind one protocol) -> `tts.py` (ElevenLabs with timestamps / edge-tts) -> `captions.py` (word chunks + Pillow PNG layers) -> `music.py` -> `render.py` (ffmpeg) -> `pipeline.py` (stages, resume from work-folder files, refund on failure, stale-job detection) -> `runner.py` (arq if Redis answers, else in-process). API: `app/api/cartoon.py`. Job state lives in `cartoon_videos`; work files in `media/cartoon_work/<id>` (private, deleted on success); outputs in `media/cartoons`.

## Photo / video restyling
`app/services/stylize/`: `validate.py` (streamed upload, magic-byte sniff, decode test, duration cap) -> `presets.py` (style looks, no trademarks) -> `pipeline.py` (image: one provider call; video: key frames, frame 1 anchors the rest, resumable per frame, refund on failure) -> `render.py` (Pillow/ffmpeg, always `-an`). `app/services/jobrunner.py` is the shared arq-or-in-process starter (cartoon uses it too). Files live in `media/stylize_in|out|work`, none of them mounted publicly; API `app/api/stylize.py` serves them to the owner only.
