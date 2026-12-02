import re
import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from pydantic.alias_generators import to_camel

ContentType = Literal["shayari", "quote", "joke", "muhavara", "paheli"]
ItemSort = Literal["latest", "popular", "oldest"]
ItemStatus = Literal["published", "hidden"]

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{0,63}$")
_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


class _Camel(BaseModel):
    """JSON keys are camelCase, which is what the Flutter app parses."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


# ---- public responses ----

class CategoryOut(_Camel):
    id: str
    title: str
    hindi_title: str
    type: ContentType
    emoji: str
    gradient: list[str]
    is_adult: bool
    is_devotional: bool
    item_count: int


class CategoryListOut(_Camel):
    data: list[CategoryOut]
    total: int


class ItemOut(_Camel):
    id: str
    category_id: str
    type: ContentType
    text: str
    author: str | None
    answer: str | None
    is_adult: bool
    likes: int


class ItemPageOut(_Camel):
    data: list[ItemOut]
    page: int
    page_size: int
    total: int
    total_pages: int
    has_more: bool
    next_page: int | None


class ItemListOut(_Camel):
    data: list[ItemOut]
    total: int


class TruthDareOut(_Camel):
    truths: list[str]
    dares: list[str]


# ---- admin input ----

def _check_slug(v: str) -> str:
    if not _SLUG_RE.match(v):
        raise ValueError("lowercase letters, digits and '-' only (max 64)")
    return v


class CategoryIn(_Camel):
    title: str = Field(min_length=1, max_length=100)
    hindi_title: str = Field(min_length=1, max_length=100)
    type: ContentType
    emoji: str = Field(min_length=1, max_length=16)
    gradient: list[str] = Field(min_length=2, max_length=5)
    is_adult: bool = False
    is_devotional: bool = False
    sort_order: int = 0
    is_active: bool = True

    @field_validator("gradient")
    @classmethod
    def _hex(cls, v: list[str]) -> list[str]:
        for c in v:
            if not _HEX_RE.match(c):
                raise ValueError("every colour must look like #RRGGBB")
        return [c.upper() for c in v]


class ItemIn(_Camel):
    id: str | None = Field(default=None, max_length=64)
    category_id: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=2000)
    author: str | None = Field(default=None, max_length=100)
    answer: str | None = Field(default=None, max_length=1000)
    is_adult: bool | None = None  # None = take the category's flag
    is_featured: bool = False
    featured_rank: int = 0
    likes: int = Field(default=0, ge=0)

    @field_validator("id")
    @classmethod
    def _slug(cls, v: str | None) -> str | None:
        return None if v is None else _check_slug(v)


class ItemsIn(_Camel):
    items: list[ItemIn] = Field(min_length=1, max_length=100)


class ItemPatch(_Camel):
    text: str | None = Field(default=None, min_length=1, max_length=2000)
    author: str | None = Field(default=None, max_length=100)
    answer: str | None = Field(default=None, max_length=1000)
    is_adult: bool | None = None
    is_featured: bool | None = None
    featured_rank: int | None = None
    likes: int | None = Field(default=None, ge=0)
    status: ItemStatus | None = None


class ItemsCreatedOut(_Camel):
    created: int
    ids: list[str]


class TruthDareIn(_Camel):
    truths: list[str] = Field(default_factory=list, max_length=500)
    dares: list[str] = Field(default_factory=list, max_length=500)

    @field_validator("truths", "dares")
    @classmethod
    def _clean(cls, v: list[str]) -> list[str]:
        out = [s.strip() for s in v if s and s.strip()]
        if any(len(s) > 300 for s in out):
            raise ValueError("a prompt can be at most 300 characters")
        return out


class AddedOut(_Camel):
    added: int


# ---- accounts and coins ----

GameId = Literal["coin_flip", "seven_up_down", "khazana"]
SpendPurpose = Literal["love_calculator", "adult_unlock"]
Passkey = Annotated[str, Field(pattern=r"^[0-9]{4}$")]
RequestId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")]
PersonName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


class CoinConfigOut(_Camel):
    welcome_coins: int
    daily_bonus_coins: int
    ad_reward_coins: int
    love_calculator_cost: int
    adult_unlock_cost: int
    bets: list[int]
    min_age: int
    games: dict[str, dict[str, int]]  # game -> pick -> coins back per coin staked (best case for khazana)


class SignupIn(_Camel):
    phone: str = Field(min_length=10, max_length=20)
    passkey: Passkey
    name: PersonName
    age: int = Field(ge=1, le=120)


class LoginIn(_Camel):
    phone: str = Field(min_length=10, max_length=20)
    passkey: Passkey


class PasskeyIn(_Camel):
    passkey: Passkey


class ProfileIn(_Camel):
    name: PersonName


class UserOut(_Camel):
    id: uuid.UUID
    phone: str
    name: str
    age: int
    created_at: datetime


class WalletOut(_Camel):
    balance: int
    streak: int
    best_streak: int
    played: int
    won: int
    lost: int
    coins_won: int
    coins_lost: int
    can_claim_daily_bonus: bool


class AccountOut(_Camel):
    user: UserOut
    wallet: WalletOut


class SessionOut(AccountOut):
    session_token: str  # send as X-User-Token


class SpendIn(_Camel):
    request_id: RequestId
    purpose: SpendPurpose


class PlayIn(_Camel):
    request_id: RequestId
    game: GameId
    bet: int
    pick: str = Field(min_length=1, max_length=16)


class RoundOut(_Camel):
    id: uuid.UUID
    game: GameId
    bet: int
    pick: str
    outcome: str
    details: dict
    result: Literal["win", "lose", "draw"]
    delta: int
    played_at: datetime


class PlayOut(_Camel):
    round: RoundOut
    wallet: WalletOut


class TxnOut(_Camel):
    id: int
    kind: str
    amount: int
    balance_after: int
    created_at: datetime
    round: RoundOut | None


class TxnPageOut(_Camel):
    data: list[TxnOut]
    page: int
    page_size: int
    total: int
    total_pages: int
    has_more: bool


class AdStartOut(_Camel):
    nonce: str  # -> ServerSideVerificationOptions.customData
    user_id: str  # -> ServerSideVerificationOptions.userId
    coins: int


class AdStatusOut(_Camel):
    status: Literal["pending", "credited"]
    coins: int
    wallet: WalletOut
