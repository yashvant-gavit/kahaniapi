from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class SbSettings(BaseSettings):
    """ShayariBox-only settings. Environment variables use the SB_ prefix, e.g. SB_AD_REWARD_COINS=50."""

    model_config = SettingsConfigDict(env_file=".env", env_prefix="SB_", extra="ignore")

    # Coins
    welcome_coins: int = 100
    daily_bonus_coins: int = 50
    ad_reward_coins: int = 50
    love_calculator_cost: int = 10
    adult_unlock_cost: int = 100
    bets: list[int] = [10, 25, 50, 100]

    # Accounts
    min_age: int = 18  # accounts hold a phone number and can bet
    session_days: int = 180
    max_signups_per_device_per_day: int = 3
    # Mixed into every passkey hash, so a leaked database alone cannot be brute-forced (there are only 10,000 passkeys).
    # Required when ENV=prod. Never change it later: every stored passkey would stop working.
    passkey_pepper: str = ""

    # Rewarded ads
    max_ads_per_day: int = 20  # per user, IST day
    ad_max_balance: int = 100  # ads are only for users who run short: none at or above this balance
    ad_nonce_ttl_minutes: int = 60
    admob_ad_unit_ids: str = ""  # comma-separated numeric ids (the part after "/"). Required when ENV=prod
    # Google's test ads never call our SSV URL. With this on (and ENV != prod) the app can confirm them itself.
    ad_dev_credit: bool = False


@lru_cache
def get_sb_settings() -> SbSettings:
    return SbSettings()
