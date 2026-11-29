from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

MOODS = ("romantic", "sad", "god", "love")
CONTENT_TYPES = ("shayari", "quote", "kahani", "video")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "dev"
    database_url: str = "postgresql+asyncpg://kahani:kahani@localhost:5432/kahani"
    redis_url: str = "redis://localhost:6379/0"

    jwt_secret: str = "change-me"
    jwt_expire_days: int = 365
    admin_api_key: str = "change-me-too"

    anthropic_api_key: str = ""
    model_fast: str = "claude-haiku-5-5"
    model_story: str = "claude-sonnet-5-5"

    free_generations_per_day: int = 3
    free_stories_per_day: int = 1  # Sonnet is costlier, so a smaller free limit

    # AdMob rewarded ads (server-side verification)
    rewarded_credits: int = 1  # bonus credits per verified ad
    max_rewarded_per_day: int = 5  # per device, IST day
    rewarded_nonce_ttl_minutes: int = 60
    admob_ad_unit_ids: str = ""  # comma-separated; empty = accept any ad unit (set it in production)
    admob_keys_url: str = "https://www.gstatic.com/admob/reward/verifier-keys.json"

    # Premium (ad-free) limits are higher than free limits
    premium_generations_per_day: int = 15
    premium_stories_per_day: int = 5
    premium_videos_per_day: int = 30
    free_videos_per_day: int = 2

    # Episode gating: first N episodes of every series are free; the rest need a rewarded ad (or premium)
    free_episodes_per_series: int = 2

    # Native ads (server-driven placement; the app only renders what the server says)
    ads_enabled: bool = True
    native_ad_first_after: int = 3  # first ad sits after this many feed items
    native_ad_every: int = 6  # then one ad every N items
    # AdMob unit ids the app should use (served via GET /v1/config so you can change them without an app update)
    admob_native_unit_android: str = ""
    admob_native_unit_ios: str = ""
    admob_rewarded_unit_android: str = ""
    admob_rewarded_unit_ios: str = ""

    # Google Play Billing (ad-free). Leave service account empty in dev to use the dev verifier.
    play_package_name: str = ""
    play_service_account_file: str = ""
    play_subscription_ids: str = ""  # comma-separated subscription product ids (e.g. adfree_monthly,adfree_yearly)
    play_lifetime_ids: str = ""  # comma-separated one-time product ids (e.g. adfree_lifetime)
    play_grace_access_days: int = 2  # keep access this long while Google reports the grace period

    # Video status (.mp4)
    media_dir: str = "media"
    public_base_url: str = "http://localhost:8000"  # used to build absolute video URLs
    video_width: int = 720
    video_height: int = 1280
    video_seconds: int = 10
    video_fps: int = 30
    video_max_concurrent: int = 2
    video_retention_days: int = 7
    video_watermark_text: str = ""  # shown on free users' videos; premium gets none. Empty = no watermark at all
    ffmpeg_path: str = "ffmpeg"

    # Stock photo backgrounds (Pexels / Pixabay). Without keys everything falls back to the gradient background.
    pexels_api_key: str = ""
    pixabay_api_key: str = ""
    photo_min_width: int = 1080  # portrait photos smaller than this are rejected (quality gate)
    photo_min_height: int = 1600
    pixabay_min_height: int = 1280  # Pixabay's free API tops out at 1280px; we only upscale it slightly
    photo_allow_people: bool = False  # False = best-effort filter: scenery/objects only (stock licences restrict showing people in a bad light)
    photo_fetch_per_theme: int = 8  # new photos downloaded per theme per daily run (Pixabay forbids mass downloads)
    video_credit_in_video: bool = True  # small "Photo: <name> / Pexels" line at the bottom (Pexels asks to credit photographers)

    # Trending news cards (headline text over a licensed stock photo)
    gnews_api_key: str = ""  # https://gnews.io  (free plan: 10 articles/request, 12h delay)
    news_country: str = "in"
    news_lang: str = "hi"
    news_cache_minutes: int = 30  # the provider's trending list is cached this long (protects the daily request quota)
    news_retention_days: int = 3  # card images older than this are deleted by the nightly job
    news_max_concurrent: int = 3  # cards generated in parallel (LLM call + photo download + render)

    # 3D cartoon story videos (AI images + TTS voice + captions + music -> 9:16 MP4). Providers are paid, bring your own keys.
    cartoon_enabled: bool = True
    free_cartoons_per_day: int = 1
    premium_cartoons_per_day: int = 5
    cartoon_max_concurrent: int = 1  # in-process mode only: videos rendered at the same time on this server
    cartoon_runner: str = "auto"  # auto = arq worker if Redis answers, else in-process | arq | inprocess
    cartoon_width: int = 720
    cartoon_height: int = 1280
    cartoon_fps: int = 30
    cartoon_scenes_min: int = 4
    cartoon_scenes_max: int = 6
    cartoon_music_volume: float = 0.10  # background music level under the voice (0..1)
    cartoon_retention_days: int = 3  # finished videos + work files are deleted after this many days
    cartoon_stale_minutes: int = 20  # a job with no progress for this long is marked failed (refunded)
    cartoon_animation: str = "kenburns"  # kenburns | i2v  (i2v = image-to-video vendor hook: not implemented, falls back to kenburns)
    music_dir: str = "app/assets/music"  # drop your own royalty-free .mp3/.wav tracks here; empty folder = generated ambient pad
    image_provider: str = "gemini"  # gemini | openai | none
    gemini_api_key: str = ""
    gemini_image_model: str = "gemini-nano-banana-2.1"
    gemini_image_aspect: str = "9:16"
    gemini_image_size: str = "1K"
    openai_api_key: str = ""
    openai_image_model: str = "gpt-image-2.5-flare"
    openai_image_size: str = "1024x1536"
    tts_provider: str = "elevenlabs"  # elevenlabs | edge
    elevenlabs_api_key: str = ""
    elevenlabs_voice_id: str = ""
    elevenlabs_model: str = "eleven_multilingual_v2"
    edge_tts_voice: str = "hi-IN-SwaraNeural"

    # --- photo / video -> cartoon restyling (POST /v1/stylize/jobs) ---
    stylize_enabled: bool = True
    free_stylize_per_day: int = 3  # photos
    premium_stylize_per_day: int = 20
    free_stylize_videos_per_day: int = 1  # a video costs ~20x a photo (one image call per key frame)
    premium_stylize_videos_per_day: int = 5
    stylize_max_image_mb: int = 10
    stylize_max_video_mb: int = 50
    stylize_video_max_seconds: float = 10.0
    stylize_min_video_seconds: float = 1.0
    stylize_max_side: int = 1280  # uploads are downscaled to this before they are sent to the provider (cost + privacy)
    stylize_video_key_fps: float = 2.0  # key frames per second that are really restyled; the rest is blended in ffmpeg
    stylize_video_max_frames: int = 20
    stylize_output_fps: int = 24
    stylize_interpolation: str = "blend"  # blend (cheap, soft dissolve) | mci (motion interpolation, slow, artefacts on fast motion)
    stylize_animate_seconds: float = 5.0  # photo -> short animated MP4 (Ken Burns), silent
    stylize_concurrency: int = 2  # parallel provider calls inside one job
    stylize_max_concurrent: int = 1  # jobs at once in one process
    stylize_runner: str = "auto"  # auto | arq | inprocess
    stylize_retention_days: int = 2  # originals AND results are deleted after this
    stylize_stale_minutes: int = 30

    # Series (kahani)
    active_series_target: int = 3  # worker keeps this many series running
    series_episodes_default: int = 7
    series_cadence_days: int = 1  # one new episode every N days

    daily_items_per_mood: int = 3
    auto_publish: bool = True
    daily_generate_hour_ist: int = 2
    daily_push_hour_ist: int = 8

    firebase_credentials_file: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
