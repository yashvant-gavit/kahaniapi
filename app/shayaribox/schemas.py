import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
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
