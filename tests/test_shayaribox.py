from datetime import datetime, timedelta, timezone

import jwt

from app.core import db
from app.shayaribox.data import seed_data
from app.shayaribox.seed import seed
from tests.conftest import register

ADM = {"X-Admin-Key": "adm"}
SB = "/v1/shayaribox"


async def _seed():
    async with db.get_sessionmaker()() as s:
        return await seed(s)


async def test_auth_required_everywhere(client):
    for path in ("/categories", "/categories/love-shayari/items", "/items/featured", "/games/truth-dare"):
        r = await client.get(SB + path)
        assert r.status_code == 401 and r.json() == {"detail": "Token missing"}, path
        r = await client.get(SB + path, headers={"Authorization": "Bearer not-a-jwt"})
        assert r.status_code == 401 and r.json() == {"detail": "Token invalid"}, path
    h = await register(client)
    sub = jwt.decode(h["Authorization"][7:], "test-secret", algorithms=["HS256"])["sub"]
    expired = jwt.encode({"sub": sub, "exp": datetime.now(timezone.utc) - timedelta(minutes=1)}, "test-secret", "HS256")
    r = await client.get(SB + "/categories", headers={"Authorization": f"Bearer {expired}"})
    assert r.status_code == 401 and r.json() == {"detail": "Token invalid"}
    forged = jwt.encode({"sub": sub, "exp": datetime.now(timezone.utc) + timedelta(days=1)}, "wrong", "HS256")
    assert (await client.get(SB + "/categories", headers={"Authorization": f"Bearer {forged}"})).status_code == 401


async def test_empty_states(client):
    h = await register(client)
    assert (await client.get(SB + "/categories", headers=h)).json() == {"data": [], "total": 0}
    assert (await client.get(SB + "/items/featured", headers=h)).json() == {"data": [], "total": 0}
    assert (await client.get(SB + "/games/truth-dare", headers=h)).json() == {"truths": [], "dares": []}
    r = await client.get(SB + "/categories/love-shayari/items", headers=h)
    assert r.status_code == 404 and r.json()["detail"]["code"] == "category_not_found"


async def test_seed_idempotent_and_categories(client):
    first = await _seed()
    assert first["categories"] == len(seed_data.CATEGORIES)
    assert first["items"] == sum(len(v) for v in seed_data.ITEMS.values())
    assert first["prompts"] == len(seed_data.TRUTHS) + len(seed_data.DARES)
    assert await _seed() == {"categories": 0, "items": 0, "prompts": 0}

    h = await register(client)
    body = (await client.get(SB + "/categories", headers=h)).json()
    assert body["total"] == len(body["data"]) == len(seed_data.CATEGORIES)
    love = body["data"][0]
    assert love == {
        "id": "love-shayari", "title": "Love Shayari", "hindiTitle": "प्यार भरी शायरी", "type": "shayari",
        "emoji": "💖", "gradient": ["#FF4E8A", "#FF8A5B"], "isAdult": False, "isDevotional": False, "itemCount": 6,
    }
    quotes = (await client.get(SB + "/categories", headers=h, params={"type": "quote"})).json()
    assert quotes["total"] == 4 and {c["type"] for c in quotes["data"]} == {"quote"}
    safe = (await client.get(SB + "/categories", headers=h, params={"includeAdult": "false"})).json()
    assert safe["total"] == len(seed_data.CATEGORIES) - 2 and not any(c["isAdult"] for c in safe["data"])
    assert (await client.get(SB + "/categories", headers=h, params={"type": "poem"})).status_code == 422


async def test_items_pagination(client):
    await _seed()
    h = await register(client)
    url = SB + "/categories/love-shayari/items"
    p1 = (await client.get(url, headers=h, params={"page": 1, "pageSize": 4})).json()
    assert [p1[k] for k in ("page", "pageSize", "total", "totalPages", "hasMore", "nextPage")] == [1, 4, 6, 2, True, 2]
    assert p1["data"][0]["id"] == "love-1"  # the app's seed item is the newest
    item = p1["data"][0]
    assert set(item) == {"id", "categoryId", "type", "text", "author", "answer", "isAdult", "likes"}
    assert item["author"] is None and item["answer"] is None and item["likes"] == 1240
    p2 = (await client.get(url, headers=h, params={"page": 2, "pageSize": 4})).json()
    assert len(p2["data"]) == 2 and p2["hasMore"] is False and p2["nextPage"] is None
    assert not {i["id"] for i in p1["data"]} & {i["id"] for i in p2["data"]}
    out = (await client.get(url, headers=h, params={"page": 9, "pageSize": 4})).json()
    assert out["data"] == [] and out["hasMore"] is False and out["total"] == 6 and out["nextPage"] is None
    default = (await client.get(url, headers=h)).json()
    assert default["pageSize"] == 20 and len(default["data"]) == 6 and default["hasMore"] is False
    for bad in ({"page": 0}, {"pageSize": 0}, {"pageSize": 51}, {"sort": "random"}, {"page": "x"}):
        assert (await client.get(url, headers=h, params=bad)).status_code == 422, bad
    pop = (await client.get(url, headers=h, params={"sort": "popular"})).json()["data"]
    assert [i["likes"] for i in pop] == sorted((i["likes"] for i in pop), reverse=True)
    oldest = (await client.get(url, headers=h, params={"sort": "oldest"})).json()["data"]
    assert [i["id"] for i in oldest] == [i["id"] for i in default["data"]][::-1]
    pa = (await client.get(SB + "/categories/paheliyan/items", headers=h)).json()["data"]
    assert all(i["answer"] and i["type"] == "paheli" for i in pa)
    assert (await client.get(SB + "/categories/nope/items", headers=h)).status_code == 404


async def test_featured_and_truth_dare(client):
    await _seed()
    h = await register(client)
    f = (await client.get(SB + "/items/featured", headers=h)).json()
    assert f["total"] == len(f["data"]) == len(seed_data.CATEGORIES)
    assert [i["id"] for i in f["data"]] == list(seed_data.FIRST_ITEM_ID.values())  # app seed order
    assert any(i["isAdult"] for i in f["data"])
    safe = (await client.get(SB + "/items/featured", headers=h, params={"includeAdult": "false"})).json()
    assert not any(i["isAdult"] for i in safe["data"]) and safe["total"] == f["total"] - 2
    assert (await client.get(SB + "/items/featured", headers=h, params={"limit": 3})).json()["total"] == 3
    assert (await client.get(SB + "/items/featured", headers=h, params={"limit": 0})).status_code == 422
    td = (await client.get(SB + "/games/truth-dare", headers=h)).json()
    assert td["truths"] == seed_data.TRUTHS and td["dares"] == seed_data.DARES


async def test_admin(client):
    h = await register(client)
    cat = {"title": "Test", "hindiTitle": "टेस्ट", "type": "quote", "emoji": "✨", "gradient": ["#112233", "#aabbcc"]}
    assert (await client.put(SB + "/admin/categories/test-quotes", json=cat)).status_code == 403
    r = await client.put(SB + "/admin/categories/test-quotes", json=cat, headers=ADM)
    assert r.status_code == 200 and r.json()["gradient"] == ["#112233", "#AABBCC"] and r.json()["itemCount"] == 0
    assert (await client.put(SB + "/admin/categories/Bad_ID", json=cat, headers=ADM)).status_code == 422
    assert (await client.put(SB + "/admin/categories/x", json={**cat, "gradient": ["red", "#000000"]}, headers=ADM)).status_code == 422

    r = await client.post(SB + "/admin/items", headers=ADM, json={"items": [
        {"id": "tq-1", "categoryId": "test-quotes", "text": "एक", "isFeatured": True},
        {"categoryId": "test-quotes", "text": "दो", "author": "कबीर"},
    ]})
    assert r.status_code == 201 and r.json()["created"] == 2 and r.json()["ids"][0] == "tq-1"
    dup = await client.post(SB + "/admin/items", headers=ADM, json={"items": [{"id": "tq-1", "categoryId": "test-quotes", "text": "x"}]})
    assert dup.status_code == 409 and dup.json()["detail"]["code"] == "item_exists"
    miss = await client.post(SB + "/admin/items", headers=ADM, json={"items": [{"categoryId": "none", "text": "x"}]})
    assert miss.status_code == 404
    items = (await client.get(SB + "/categories/test-quotes/items", headers=h)).json()
    assert items["total"] == 2 and items["data"][0]["author"] == "कबीर" and items["data"][0]["type"] == "quote"

    r = await client.patch(SB + "/admin/items/tq-1", headers=ADM, json={"status": "hidden"})
    assert r.status_code == 200
    assert (await client.get(SB + "/categories/test-quotes/items", headers=h)).json()["total"] == 1
    assert (await client.get(SB + "/items/featured", headers=h)).json()["total"] == 0
    other = r.json()
    r = await client.patch(SB + f"/admin/items/{items['data'][0]['id']}", headers=ADM, json={"author": None, "likes": 7})
    assert r.json()["author"] is None and r.json()["likes"] == 7 and other["id"] == "tq-1"
    assert (await client.patch(SB + "/admin/items/none", headers=ADM, json={"likes": 1})).status_code == 404

    await client.put(SB + "/admin/categories/test-quotes", json={**cat, "isActive": False}, headers=ADM)
    assert (await client.get(SB + "/categories", headers=h)).json()["total"] == 0
    assert (await client.get(SB + "/categories/test-quotes/items", headers=h)).status_code == 404

    r = await client.post(SB + "/admin/truth-dare", headers=ADM, json={"truths": ["a", "a", " "], "dares": ["b"]})
    assert r.status_code == 201 and r.json() == {"added": 2}
    assert (await client.post(SB + "/admin/truth-dare", headers=ADM, json={"truths": ["a"]})).json() == {"added": 0}
    assert (await client.get(SB + "/games/truth-dare", headers=h)).json() == {"truths": ["a"], "dares": ["b"]}
