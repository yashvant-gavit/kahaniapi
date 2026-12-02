import asyncio
import random
from collections import Counter
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from app.core import db
from app.core.config import get_settings
from app.models import utcnow
from app.services import ads
from app.shayaribox.config import get_sb_settings
from app.shayaribox.models import SbAdReward, SbCoinTxn, SbGameRound, SbSession, SbUser
from app.shayaribox.services import accounts, coin_rules
from app.shayaribox.services.coin_rules import Outcome
from tests.conftest import register
from tests.test_ads import KEY_ID, PRIV, FakeKeys, signed_query

SB = "/v1/shayaribox"
PHONE, PASSKEY = "9000000001", "2580"  # made-up test values


async def signup(client, device="device-coins-0001", phone=PHONE, passkey=PASSKEY, name="Asha", age=25):
    h = await register(client, device)
    r = await client.post(f"{SB}/auth/signup", headers=h, json={
        "phone": phone, "passkey": passkey, "name": name, "age": age})
    if r.status_code != 201:
        return h, r
    return h | {"X-User-Token": r.json()["sessionToken"]}, r


async def sql(stmt):
    async with db.get_sessionmaker()() as s:
        res = await s.execute(stmt)
        await s.commit()
        return res


async def set_balance(n):
    await sql(update(SbUser).values(balance=n))


async def balance(client, h):
    return (await client.get(f"{SB}/me", headers=h)).json()["wallet"]["balance"]


def play_body(rid="round-0001", game="coin_flip", bet=10, pick="heads"):
    return {"requestId": rid, "game": game, "bet": bet, "pick": pick}


def force(monkeypatch, outcome: Outcome):
    monkeypatch.setattr(coin_rules, "resolve", lambda game, pick, rng=None: outcome)


# ---- accounts ----

async def test_signup_gives_welcome_coins_and_hides_the_passkey(client):
    h, r = await signup(client, name="  Asha  ")
    body = r.json()
    assert r.status_code == 201
    assert body["user"]["phone"] == "+91" + PHONE and body["user"]["name"] == "Asha" and body["user"]["age"] == 25
    assert body["wallet"]["balance"] == 100 and body["wallet"]["canClaimDailyBonus"] is True
    assert PASSKEY not in r.text.replace(body["user"]["id"], "") .replace(body["sessionToken"], "")
    stored = (await sql(select(SbUser.passkey_hash))).scalar_one()
    assert stored.startswith("scrypt1$") and PASSKEY not in stored.split("$")
    assert (await sql(select(SbSession.token_hash))).scalar_one() != body["sessionToken"]
    txns = (await client.get(f"{SB}/wallet/transactions", headers=h)).json()
    assert [(t["kind"], t["amount"], t["balanceAfter"]) for t in txns["data"]] == [("welcome", 100, 100)]


@pytest.mark.parametrize("field,value,status,code", [
    ("phone", "1234567890", 422, "invalid_phone"),
    ("phone", "९८७६५४३२१०", 422, "invalid_phone"),
    ("passkey", "1111", 422, "weak_passkey"),
    ("passkey", "1234", 422, "weak_passkey"),
    ("passkey", "9876", 422, "weak_passkey"),
    ("age", 17, 403, "underage"),
])
async def test_signup_rules(client, field, value, status, code):
    _, r = await signup(client, **{field: value})
    assert r.status_code == status and r.json()["detail"]["code"] == code
    assert (await sql(select(func.count()).select_from(SbUser))).scalar_one() == 0


async def test_signup_bad_input_and_same_number_in_any_format(client):
    for bad in ({"passkey": "12a4"}, {"passkey": "258"}, {"passkey": "२५८०"}, {"name": "   "}):
        assert (await signup(client, **bad))[1].status_code == 422, bad
    assert (await signup(client))[1].status_code == 201
    for same in (PHONE, "+91 " + PHONE, "0" + PHONE, "91-" + PHONE):
        _, r = await signup(client, device="device-coins-0002", phone=same)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "phone_taken", same


async def test_parallel_signups_make_one_account(client):
    h = await register(client, "device-coins-0001")
    body = {"phone": PHONE, "passkey": PASSKEY, "name": "A", "age": 30}
    rs = await asyncio.gather(*[client.post(f"{SB}/auth/signup", headers=h, json=body) for _ in range(3)])
    assert sorted(r.status_code for r in rs) == [201, 409, 409]
    assert (await sql(select(func.count()).select_from(SbCoinTxn))).scalar_one() == 1


async def test_login_logout_and_device_binding(client):
    h1, _ = await signup(client)
    other = await register(client, "device-coins-0002")
    # A stolen user token is useless on another device.
    r = await client.get(f"{SB}/me", headers=other | {"X-User-Token": h1["X-User-Token"]})
    assert r.status_code == 401 and r.json()["detail"]["code"] == "login_required"

    wrong = await client.post(f"{SB}/auth/login", headers=other, json={"phone": PHONE, "passkey": "1357"})
    nobody = await client.post(f"{SB}/auth/login", headers=other, json={"phone": "9000000099", "passkey": "1357"})
    assert wrong.status_code == nobody.status_code == 401 and wrong.json() == nobody.json()

    r = await client.post(f"{SB}/auth/login", headers=other, json={"phone": "+91" + PHONE, "passkey": PASSKEY})
    assert r.status_code == 200 and r.json()["wallet"]["balance"] == 100  # same coins on the new phone
    h2 = other | {"X-User-Token": r.json()["sessionToken"]}
    assert (await client.post(f"{SB}/auth/logout", headers=h2)).status_code == 204
    assert (await client.get(f"{SB}/me", headers=h2)).status_code == 401
    assert (await client.get(f"{SB}/me", headers=h1)).status_code == 200  # the first phone stays logged in
    await sql(update(SbSession).values(expires_at=utcnow() - timedelta(seconds=1)))
    assert (await client.get(f"{SB}/me", headers=h1)).status_code == 401


async def test_wrong_passkeys_lock_the_account_longer_each_time(client):
    h, _ = await signup(client)
    url, good = f"{SB}/auth/login", {"phone": PHONE, "passkey": PASSKEY}
    waits = []
    for _ in range(4):
        for _ in range(accounts.ATTEMPTS_PER_LOCK):
            assert (await client.post(url, headers=h, json=good | {"passkey": "1357"})).status_code == 401
        r = await client.post(url, headers=h, json=good)  # even the right passkey waits
        assert r.status_code == 429 and r.json()["detail"]["code"] == "account_locked"
        waits.append(round(r.json()["detail"]["retryAfterSeconds"] / 60))
        await sql(update(SbUser).values(locked_until=utcnow() - timedelta(seconds=1)))
    assert waits == [15, 60, 1440, 1440]
    assert (await client.post(url, headers=h, json=good)).status_code == 200
    assert (await sql(select(SbUser.failed_attempts))).scalar_one() == 0


async def test_pepper_is_part_of_the_hash_and_required_in_prod(client, monkeypatch):
    stored = await accounts.hash_passkey(PASSKEY)
    assert await accounts.passkey_matches(PASSKEY, stored) and not await accounts.passkey_matches("1357", stored)
    monkeypatch.setattr(get_sb_settings(), "passkey_pepper", "another")
    assert not await accounts.passkey_matches(PASSKEY, stored)
    monkeypatch.setattr(get_sb_settings(), "passkey_pepper", "")
    monkeypatch.setattr(get_settings(), "env", "prod")
    _, r = await signup(client)
    assert r.status_code == 503


async def test_rename_and_delete_account(client, monkeypatch):
    h, _ = await signup(client)
    r = await client.patch(f"{SB}/me", headers=h, json={"name": "Ravi"})
    assert r.json()["user"]["name"] == "Ravi"
    await client.post(f"{SB}/games/rounds", headers=h, json=play_body())
    await set_balance(0)
    await client.post(f"{SB}/ads/rewarded/start", headers=h)

    r = await client.post(f"{SB}/me/delete", headers=h, json={"passkey": "1357"})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "wrong_passkey"
    assert (await client.post(f"{SB}/me/delete", headers=h, json={"passkey": PASSKEY})).status_code == 204
    assert (await client.get(f"{SB}/me", headers=h)).status_code == 401
    for table in (SbSession, SbCoinTxn, SbGameRound, SbAdReward):
        assert (await sql(select(func.count()).select_from(table))).scalar_one() == 0, table
    row = (await sql(select(SbUser))).scalar_one()
    assert (row.phone, row.name, row.age, row.passkey_hash, row.balance) == (None, "", None, None, 0)
    # The number is free again, but deleting and signing up does not give welcome coins twice.
    h, r = await signup(client)
    assert r.status_code == 201 and r.json()["wallet"]["balance"] == 0


async def test_signup_limit_per_device(client):
    for i in range(3):
        assert (await signup(client, phone=f"900000010{i}"))[1].status_code == 201
    _, r = await signup(client, phone="9000000109")
    assert r.status_code == 429 and r.json()["detail"]["code"] == "signup_limit"


# ---- coins ----

async def test_every_coin_route_needs_login(client):
    h = await register(client)
    calls = [
        ("GET", "/me", None), ("GET", "/wallet/transactions", None), ("POST", "/wallet/daily-bonus", None),
        ("POST", "/wallet/spend", {"requestId": "spend-0001", "purpose": "love_calculator"}),
        ("POST", "/games/rounds", play_body()), ("POST", "/ads/rewarded/start", None),
        ("GET", "/ads/rewarded/x", None), ("POST", "/ads/rewarded/x/dev-complete", None),
    ]
    for method, path, body in calls:
        assert (await client.request(method, SB + path, json=body)).status_code == 401, path
        r = await client.request(method, SB + path, json=body, headers=h)
        assert r.status_code == 401 and r.json()["detail"]["code"] == "login_required", path
    cfg = (await client.get(f"{SB}/coins/config", headers=h)).json()
    assert cfg["loveCalculatorCost"] == 10 and cfg["adRewardCoins"] == 50 and cfg["bets"] == [10, 25, 50, 100]
    assert cfg["games"]["seven_up_down"] == {"down": 2, "seven": 5, "up": 2}


async def test_win_lose_draw_are_recorded_with_time_and_stats(client, monkeypatch):
    h, _ = await signup(client)
    force(monkeypatch, Outcome("heads", 2))
    r = (await client.post(f"{SB}/games/rounds", headers=h, json=play_body("round-0001", bet=25))).json()
    assert r["round"]["result"] == "win" and r["round"]["delta"] == 25 and r["wallet"]["balance"] == 125
    assert r["round"]["playedAt"].endswith(("Z", "+00:00"))
    r = (await client.post(f"{SB}/games/rounds", headers=h, json=play_body("round-0002", bet=25))).json()
    assert r["wallet"]["streak"] == r["wallet"]["bestStreak"] == 2
    force(monkeypatch, Outcome("x1", 1, {"boxes": [1, 0, 0, 0, 2, 3]}))
    r = (await client.post(f"{SB}/games/rounds", headers=h, json=play_body("round-0003", "khazana", 50, "1"))).json()
    assert r["round"]["result"] == "draw" and r["wallet"]["balance"] == 150 and r["wallet"]["streak"] == 2
    force(monkeypatch, Outcome("tails", 0))
    w = (await client.post(f"{SB}/games/rounds", headers=h, json=play_body("round-0004", bet=100))).json()["wallet"]
    assert (w["balance"], w["streak"], w["bestStreak"]) == (50, 0, 2)
    assert (w["played"], w["won"], w["lost"], w["coinsWon"], w["coinsLost"]) == (4, 2, 1, 50, 100)

    page = (await client.get(f"{SB}/wallet/transactions?pageSize=2", headers=h)).json()
    assert (page["total"], page["totalPages"], page["hasMore"]) == (5, 3, True)
    last = page["data"][0]
    assert (last["kind"], last["amount"], last["balanceAfter"]) == ("bet", -100, 50)
    assert (last["round"]["game"], last["round"]["bet"], last["round"]["pick"], last["round"]["outcome"]) == (
        "coin_flip", 100, "heads", "tails")
    end = (await client.get(f"{SB}/wallet/transactions?pageSize=2&page=3", headers=h)).json()
    assert end["hasMore"] is False and end["data"][0]["kind"] == "welcome" and end["data"][0]["round"] is None


async def test_bad_bets_are_rejected(client):
    h, _ = await signup(client)
    for body, code in [
        (play_body(bet=0), "invalid_bet"), (play_body(bet=-50), "invalid_bet"), (play_body(bet=11), "invalid_bet"),
        (play_body(pick="edge"), "invalid_pick"), (play_body(game="khazana", pick="7"), "invalid_pick"),
    ]:
        r = await client.post(f"{SB}/games/rounds", headers=h, json=body)
        assert r.status_code == 422 and r.json()["detail"]["code"] == code, body
    for body in (play_body(game="poker"), play_body(rid="short")):
        assert (await client.post(f"{SB}/games/rounds", headers=h, json=body)).status_code == 422
    await set_balance(5)
    r = await client.post(f"{SB}/games/rounds", headers=h, json=play_body())
    assert r.status_code == 409 and r.json()["detail"] == {
        "code": "insufficient_coins", "message": "Coins kam hain.", "needed": 10}
    assert await balance(client, h) == 5
    assert (await sql(select(func.count()).select_from(SbGameRound))).scalar_one() == 0


async def test_retry_returns_the_same_round(client):
    h, _ = await signup(client)
    first = (await client.post(f"{SB}/games/rounds", headers=h, json=play_body())).json()
    again = (await client.post(f"{SB}/games/rounds", headers=h, json=play_body())).json()
    assert again == first
    for other in (play_body(pick="tails"), play_body(bet=25)):
        r = await client.post(f"{SB}/games/rounds", headers=h, json=other)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "request_conflict"
    r = await client.post(f"{SB}/wallet/spend", headers=h, json={"requestId": "round-0001", "purpose": "adult_unlock"})
    assert r.json()["detail"]["code"] == "request_conflict"


async def test_parallel_requests_never_overspend(client, monkeypatch):
    h, _ = await signup(client)
    force(monkeypatch, Outcome("tails", 0))
    rs = await asyncio.gather(*[
        client.post(f"{SB}/games/rounds", headers=h, json=play_body(f"round-10{i:02d}", bet=25)) for i in range(8)])
    assert Counter(r.status_code for r in rs) == {200: 4, 409: 4}
    assert await balance(client, h) == 0
    # The same request sent many times at once is charged once.
    await set_balance(100)
    body = {"requestId": "spend-0001", "purpose": "love_calculator"}
    rs = await asyncio.gather(*[client.post(f"{SB}/wallet/spend", headers=h, json=body) for _ in range(5)])
    assert {r.status_code for r in rs} == {200}
    assert await balance(client, h) == 90


async def test_love_calculator_and_unlock_prices(client):
    h, _ = await signup(client)
    url = f"{SB}/wallet/spend"
    r = await client.post(url, headers=h, json={"requestId": "spend-0001", "purpose": "love_calculator"})
    assert r.json()["balance"] == 90
    r = await client.post(url, headers=h, json={"requestId": "spend-0002", "purpose": "adult_unlock"})
    assert r.status_code == 409 and r.json()["detail"]["needed"] == 100
    r = await client.post(url, headers=h, json={"requestId": "spend-0003", "purpose": "free_coins"})
    assert r.status_code == 422


async def test_daily_bonus_once_per_day(client):
    h, _ = await signup(client)
    rs = await asyncio.gather(*[client.post(f"{SB}/wallet/daily-bonus", headers=h) for _ in range(3)])
    assert sorted(r.status_code for r in rs) == [200, 409, 409]
    me = (await client.get(f"{SB}/me", headers=h)).json()["wallet"]
    assert me["balance"] == 150 and me["canClaimDailyBonus"] is False


async def test_ledger_always_matches_the_balance(client):
    h, _ = await signup(client)
    await client.post(f"{SB}/wallet/daily-bonus", headers=h)
    rng = random.Random(3)
    for i in range(30):
        game = rng.choice(list(coin_rules.GAMES))
        pick = rng.choice(list(coin_rules.GAMES[game]))
        await client.post(f"{SB}/games/rounds", headers=h, json=play_body(f"round-{i:04d}", game, 10, pick))
    total = (await sql(select(func.sum(SbCoinTxn.amount)))).scalar_one()
    last = (await sql(select(SbCoinTxn.balance_after).order_by(SbCoinTxn.pk.desc()).limit(1))).scalar_one()
    w = (await client.get(f"{SB}/me", headers=h)).json()["wallet"]
    assert total == last == w["balance"] == 150 + w["coinsWon"] - w["coinsLost"]


# ---- ads ----

@pytest.fixture
def google_keys(monkeypatch):
    monkeypatch.setattr(ads, "_keys", FakeKeys({KEY_ID: PRIV.public_key()}))


async def start_ad(client, h):
    await set_balance(0)
    r = await client.post(f"{SB}/ads/rewarded/start", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


async def test_ad_pays_exactly_50_once_after_googles_callback(client, google_keys):
    h, _ = await signup(client)
    ad = await start_ad(client, h)
    assert ad["coins"] == 50
    status = f"{SB}/ads/rewarded/{ad['nonce']}"
    assert (await client.get(status, headers=h)).json()["status"] == "pending"
    q = signed_query(ad["nonce"], ad["userId"])
    # A forged amount breaks the signature.
    forged = q.replace("reward_amount=1", "reward_amount=9")
    assert (await client.get(f"{SB}/ads/admob/ssv?{forged}")).status_code == 403
    rs = await asyncio.gather(*[client.get(f"{SB}/ads/admob/ssv?{q}") for _ in range(3)])
    assert sorted(r.json()["result"] for r in rs) == ["credited", "duplicate", "duplicate"]
    body = (await client.get(status, headers=h)).json()
    assert body["status"] == "credited" and body["wallet"]["balance"] == 50
    # A transaction id cannot pay a second reward.
    ad2 = await start_ad(client, h)
    r = await client.get(f"{SB}/ads/admob/ssv?" + signed_query(ad2["nonce"], ad2["userId"]))
    assert r.json()["result"] == "duplicate" and await balance(client, h) == 0
    # A Kahani callback cannot pay a ShayariBox reward.
    r = await client.get("/v1/ads/admob/ssv?" + signed_query(ad2["nonce"], ad2["userId"], txn="other"))
    assert r.json()["result"] == "unknown" and await balance(client, h) == 0


async def test_ad_callback_checks(client, google_keys, monkeypatch):
    h, _ = await signup(client)
    ad = await start_ad(client, h)
    ssv = f"{SB}/ads/admob/ssv?"

    async def result(*a, **k):
        return (await client.get(ssv + signed_query(*a, **k))).json()["result"]

    assert await result("nope", ad["userId"], txn="t1") == "unknown"
    assert await result(None, ad["userId"], txn="t2") == "ignored"
    assert await result(ad["nonce"], "00000000-0000-0000-0000-000000000000", txn="t3") == "mismatch"
    assert await result(ad["nonce"], None, txn="t4") == "mismatch"
    monkeypatch.setattr(get_sb_settings(), "admob_ad_unit_ids", "999")
    assert await result(ad["nonce"], ad["userId"], txn="t5") == "rejected"
    monkeypatch.setattr(get_sb_settings(), "admob_ad_unit_ids", "")
    monkeypatch.setattr(get_settings(), "env", "prod")  # production must list its own ad units
    assert await result(ad["nonce"], ad["userId"], txn="t6") == "rejected"
    monkeypatch.setattr(get_settings(), "env", "test")
    monkeypatch.setattr(get_sb_settings(), "ad_nonce_ttl_minutes", 0)
    assert await result(ad["nonce"], ad["userId"], txn="t7") == "expired"
    assert await balance(client, h) == 0


async def test_ads_only_when_short_of_coins_and_daily_limit(client, monkeypatch):
    h, _ = await signup(client)
    r = await client.post(f"{SB}/ads/rewarded/start", headers=h)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "enough_coins"
    monkeypatch.setattr(get_sb_settings(), "ad_dev_credit", True)
    monkeypatch.setattr(get_sb_settings(), "max_ads_per_day", 1)
    ad = await start_ad(client, h)
    assert (await client.post(f"{SB}/ads/rewarded/{ad['nonce']}/dev-complete", headers=h)).status_code == 200
    r = await client.post(f"{SB}/ads/rewarded/start", headers=h)
    assert r.status_code == 429 and r.json()["detail"]["code"] == "ad_limit"


async def test_dev_complete_is_off_by_default_and_always_off_in_prod(client, monkeypatch):
    h, _ = await signup(client)
    ad = await start_ad(client, h)
    url = f"{SB}/ads/rewarded/{ad['nonce']}/dev-complete"
    monkeypatch.setattr(get_sb_settings(), "ad_dev_credit", False)
    assert (await client.post(url, headers=h)).status_code == 404
    monkeypatch.setattr(get_sb_settings(), "ad_dev_credit", True)
    monkeypatch.setattr(get_settings(), "env", "prod")
    assert (await client.post(url, headers=h)).status_code == 404
    monkeypatch.setattr(get_settings(), "env", "test")
    other, _ = await signup(client, device="device-coins-0002", phone="9000000002")
    assert (await client.post(url, headers=other)).status_code == 404  # someone else's reward
    for _ in range(2):
        body = (await client.post(url, headers=h)).json()
        assert body["status"] == "credited" and body["wallet"]["balance"] == 50


# ---- rules ----

def test_rules_pay_what_they_promise():
    rng = random.Random(42)
    n = 20_000
    for game, picks in coin_rules.GAMES.items():
        for pick in picks:
            back = sum(coin_rules.resolve(game, pick, rng).multiplier for _ in range(n)) / n
            expected = {"coin_flip": 1.0, "khazana": 1.0, "seven_up_down": 5 / 6}[game]
            assert back == pytest.approx(expected, abs=0.06), (game, pick)
    for _ in range(200):
        o = coin_rules.resolve("seven_up_down", "seven", rng)
        total = sum(o.details["dice"])
        assert o.outcome == ("down" if total < 7 else "up" if total > 7 else "seven")
        assert o.multiplier == (5 if total == 7 else 0)
        k = coin_rules.resolve("khazana", "3", rng)
        assert sorted(k.details["boxes"]) == [0, 0, 0, 1, 2, 3] and k.multiplier == k.details["boxes"][2]
    assert [Outcome("", m).result for m in (0, 1, 2)] == ["lose", "draw", "win"]
    with pytest.raises(ValueError):
        coin_rules.resolve("coin_flip", "edge")
