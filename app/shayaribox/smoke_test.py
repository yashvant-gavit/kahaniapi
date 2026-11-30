"""End-to-end check of every ShayariBox endpoint over real HTTP against a LOCAL server.

    python -m app.shayaribox.smoke_test                       # http://localhost:8000
    python -m app.shayaribox.smoke_test --base http://127.0.0.1:8000 --samples samples.json

Gets a token from the token API (POST /v1/devices/register), then tests success, errors, bad/expired tokens,
empty results and pagination. The admin cases write data, so the script refuses any non-local host
(it must never run against production). Needs the server's .env (JWT_SECRET, ADMIN_API_KEY) in the working dir.
Exit code 0 = all passed.
"""
import argparse
import json
import secrets
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx
import jwt

from app.core.config import get_settings

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "10.0.2.2"}
SB = "/v1/shayaribox"
ITEM_KEYS = {"id", "categoryId", "type", "text", "author", "answer", "isAdult", "likes"}
CATEGORY_KEYS = {"id", "title", "hindiTitle", "type", "emoji", "gradient", "isAdult", "isDevotional", "itemCount"}
PAGE_KEYS = {"data", "page", "pageSize", "total", "totalPages", "hasMore", "nextPage"}


class Runner:
    def __init__(self, base: str):
        self.c = httpx.Client(base_url=base, timeout=15)
        self.results: list[tuple[str, str, bool, str]] = []
        self.samples: dict[str, object] = {}

    def check(self, endpoint: str, case: str, ok: bool, note: str = "") -> bool:
        self.results.append((endpoint, case, bool(ok), note))
        return ok

    def get(self, path, **kw):
        return self.c.get(path, **kw)


def _item_ok(i: dict) -> bool:
    return (
        set(i) == ITEM_KEYS and isinstance(i["id"], str) and isinstance(i["categoryId"], str) and isinstance(i["text"], str)
        and i["type"] in ("shayari", "quote", "joke", "muhavara", "paheli") and isinstance(i["isAdult"], bool)
        and isinstance(i["likes"], int) and (i["author"] is None or isinstance(i["author"], str))
        and (i["answer"] is None or isinstance(i["answer"], str))
    )


def _category_ok(c: dict) -> bool:
    return (
        set(c) == CATEGORY_KEYS and all(isinstance(c[k], str) for k in ("id", "title", "hindiTitle", "emoji"))
        and isinstance(c["gradient"], list) and len(c["gradient"]) >= 2 and all(g.startswith("#") and len(g) == 7 for g in c["gradient"])
        and isinstance(c["isAdult"], bool) and isinstance(c["isDevotional"], bool) and isinstance(c["itemCount"], int)
    )


def run(base: str) -> Runner:
    s = get_settings()
    r = Runner(base)
    adm = {"X-Admin-Key": s.admin_api_key}

    # ---- token API ----
    ep = "POST /v1/devices/register"
    device_id = "sb-smoke-" + secrets.token_hex(8)
    res = r.c.post("/v1/devices/register", json={"device_id": device_id})
    body = res.json()
    r.check(ep, "new device -> 200 + token", res.status_code == 200 and isinstance(body.get("token"), str))
    r.samples["register"] = {**body, "token": body["token"][:20] + "..."}
    token = body["token"]
    h = {"Authorization": f"Bearer {token}"}
    res2 = r.c.post("/v1/devices/register", json={"device_id": device_id})
    r.check(ep, "same device again -> 200 (idempotent)", res2.status_code == 200)
    res3 = r.c.post("/v1/devices/register", json={"device_id": "short"})
    r.check(ep, "device_id < 8 chars -> 422", res3.status_code == 422)

    sub = jwt.decode(token, s.jwt_secret, algorithms=["HS256"])["sub"]
    expired = jwt.encode({"sub": sub, "exp": datetime.now(timezone.utc) - timedelta(seconds=5)}, s.jwt_secret, "HS256")
    forged = jwt.encode({"sub": sub, "exp": datetime.now(timezone.utc) + timedelta(days=1)}, "not-the-secret", "HS256")
    unknown = jwt.encode({"sub": "00000000-0000-0000-0000-000000000000", "exp": datetime.now(timezone.utc) + timedelta(days=1)},
                         s.jwt_secret, "HS256")

    # ---- auth on every public route ----
    for path in ("/categories", "/categories/love-shayari/items", "/items/featured", "/games/truth-dare"):
        ep = "GET " + SB + path.replace("love-shayari", "{categoryId}")
        a = r.get(SB + path)
        r.check(ep, "no token -> 401 Token missing", a.status_code == 401 and a.json() == {"detail": "Token missing"})
        a = r.get(SB + path, headers={"Authorization": "Bearer garbage"})
        r.check(ep, "garbage token -> 401 Token invalid", a.status_code == 401 and a.json() == {"detail": "Token invalid"})
        a = r.get(SB + path, headers={"Authorization": f"Bearer {expired}"})
        r.check(ep, "expired token -> 401 Token invalid", a.status_code == 401 and a.json() == {"detail": "Token invalid"})
        a = r.get(SB + path, headers={"Authorization": f"Bearer {forged}"})
        r.check(ep, "wrong-secret token -> 401", a.status_code == 401)
        a = r.get(SB + path, headers={"Authorization": f"Bearer {unknown}"})
        r.check(ep, "unknown device -> 401 Device not found", a.status_code == 401 and a.json() == {"detail": "Device not found"})
        a = r.get(SB + path, headers={"Authorization": token})
        r.check(ep, "missing 'Bearer ' prefix -> 401", a.status_code == 401)

    # ---- categories ----
    ep = f"GET {SB}/categories"
    res = r.get(SB + "/categories", headers=h)
    cats = res.json()
    r.check(ep, "200, every field + type matches the app model",
            res.status_code == 200 and cats["total"] == len(cats["data"]) > 0 and all(_category_ok(c) for c in cats["data"]),
            f"{cats.get('total')} categories")
    r.check(ep, "Content-Type is JSON UTF-8", res.headers["content-type"].startswith("application/json"))
    r.samples["categories"] = {"data": cats["data"][:2], "total": cats["total"]}
    q = r.get(SB + "/categories", headers=h, params={"type": "paheli"}).json()
    r.check(ep, "filter type=paheli", q["total"] >= 1 and all(c["type"] == "paheli" for c in q["data"]), f"{q['total']} result(s)")
    q = r.get(SB + "/categories", headers=h, params={"includeAdult": "false"}).json()
    r.check(ep, "includeAdult=false hides 18+", not any(c["isAdult"] for c in q["data"]) and q["total"] < cats["total"])
    r.check(ep, "includeAdult default true (app needs adultCategories)", any(c["isAdult"] for c in cats["data"]))
    r.check(ep, "invalid type -> 422", r.get(SB + "/categories", headers=h, params={"type": "poem"}).status_code == 422)

    # ---- items + pagination ----
    ep = f"GET {SB}/categories/{{categoryId}}/items"
    url = SB + "/categories/love-shayari/items"
    p1 = r.get(url, headers=h, params={"page": 1, "pageSize": 4})
    b1 = p1.json()
    r.check(ep, "first page: 200, page meta + item fields",
            p1.status_code == 200 and set(b1) == PAGE_KEYS and b1["page"] == 1 and b1["hasMore"] is True and b1["nextPage"] == 2
            and len(b1["data"]) == 4 and all(_item_ok(i) for i in b1["data"]),
            f"total={b1['total']} totalPages={b1['totalPages']}")
    r.samples["items_page1"] = {**b1, "data": b1["data"][:2]}
    last = b1["totalPages"]
    bl = r.get(url, headers=h, params={"page": last, "pageSize": 4}).json()
    r.check(ep, "last page: hasMore=false, nextPage=null",
            bl["hasMore"] is False and bl["nextPage"] is None and len(bl["data"]) == b1["total"] - 4 * (last - 1))
    r.samples["items_last_page"] = {**bl, "data": bl["data"][:1]}
    r.check(ep, "pages do not overlap", not {i["id"] for i in b1["data"]} & {i["id"] for i in bl["data"]})
    bo = r.get(url, headers=h, params={"page": last + 5, "pageSize": 4}).json()
    r.check(ep, "page out of range -> 200, data=[], hasMore=false",
            bo["data"] == [] and bo["hasMore"] is False and bo["nextPage"] is None and bo["total"] == b1["total"])
    r.samples["items_out_of_range"] = bo
    bd = r.get(url, headers=h, params={"page": 1, "pageSize": 20}).json()
    r.check(ep, "the app's own request (page=1&pageSize=20)", bd["pageSize"] == 20 and len(bd["data"]) == bd["total"])
    for params, label in (({"page": 0}, "page=0"), ({"pageSize": 0}, "pageSize=0"), ({"pageSize": 51}, "pageSize=51"),
                          ({"page": "abc"}, "page=abc"), ({"sort": "random"}, "sort=random")):
        r.check(ep, f"{label} -> 422", r.get(url, headers=h, params=params).status_code == 422)
    pop = r.get(url, headers=h, params={"sort": "popular"}).json()["data"]
    r.check(ep, "sort=popular orders by likes desc", [i["likes"] for i in pop] == sorted((i["likes"] for i in pop), reverse=True))
    old = r.get(url, headers=h, params={"sort": "oldest"}).json()["data"]
    r.check(ep, "sort=oldest is latest reversed", [i["id"] for i in old] == [i["id"] for i in bd["data"]][::-1])
    nf = r.get(SB + "/categories/does-not-exist/items", headers=h)
    r.check(ep, "unknown category -> 404 category_not_found",
            nf.status_code == 404 and nf.json()["detail"]["code"] == "category_not_found")
    r.samples["error_404"] = nf.json()
    pa = r.get(SB + "/categories/paheliyan/items", headers=h).json()["data"]
    r.check(ep, "paheli items carry an answer", pa and all(i["answer"] for i in pa))
    r.samples["paheli_item"] = pa[0]
    mu = r.get(SB + "/categories/muhavare/items", headers=h).json()["data"]
    r.check(ep, "muhavara items carry a meaning", mu and all(i["answer"] for i in mu))
    sh = bd["data"]
    r.check(ep, "shayari items: answer = null", all(i["answer"] is None for i in sh))
    adult = r.get(SB + "/categories/adult-shayari/items", headers=h).json()["data"]
    r.check(ep, "18+ category items have isAdult=true", adult and all(i["isAdult"] for i in adult))

    # ---- featured ----
    ep = f"GET {SB}/items/featured"
    f = r.get(SB + "/items/featured", headers=h)
    fb = f.json()
    r.check(ep, "200, item fields", f.status_code == 200 and fb["total"] == len(fb["data"]) > 0 and all(_item_ok(i) for i in fb["data"]),
            f"{fb['total']} items")
    r.samples["featured"] = {"data": fb["data"][:2], "total": fb["total"]}
    fs = r.get(SB + "/items/featured", headers=h, params={"includeAdult": "false"}).json()
    r.check(ep, "includeAdult=false", not any(i["isAdult"] for i in fs["data"]))
    r.check(ep, "limit=3", r.get(SB + "/items/featured", headers=h, params={"limit": 3}).json()["total"] == 3)
    r.check(ep, "limit=0 / 51 -> 422", all(r.get(SB + "/items/featured", headers=h, params={"limit": v}).status_code == 422 for v in (0, 51)))

    # ---- truth / dare ----
    ep = f"GET {SB}/games/truth-dare"
    t = r.get(SB + "/games/truth-dare", headers=h)
    tb = t.json()
    r.check(ep, "200, truths[] + dares[] of strings",
            t.status_code == 200 and set(tb) == {"truths", "dares"} and tb["truths"] and tb["dares"]
            and all(isinstance(x, str) for x in tb["truths"] + tb["dares"]),
            f"{len(tb['truths'])} truths, {len(tb['dares'])} dares")
    r.samples["truth_dare"] = {"truths": tb["truths"][:3], "dares": tb["dares"][:3]}

    # ---- admin (local data only) + empty states ----
    ep = "admin"
    slug = "smoke-" + secrets.token_hex(3)
    cat = {"title": "Smoke", "hindiTitle": "स्मोक", "type": "quote", "emoji": "🧪", "gradient": ["#112233", "#445566"]}
    r.check(ep, "no X-Admin-Key -> 403", r.c.put(f"{SB}/admin/categories/{slug}", json=cat).status_code == 403)
    r.check(ep, "wrong X-Admin-Key -> 403", r.c.put(f"{SB}/admin/categories/{slug}", json=cat, headers={"X-Admin-Key": "x"}).status_code == 403)
    pc = r.c.put(f"{SB}/admin/categories/{slug}", json=cat, headers=adm)
    r.check(ep, "PUT category -> 200", pc.status_code == 200 and pc.json()["itemCount"] == 0)
    r.check(ep, "PUT category bad colour -> 422",
            r.c.put(f"{SB}/admin/categories/{slug}", json={**cat, "gradient": ["red", "#000000"]}, headers=adm).status_code == 422)
    e = r.get(f"{SB}/categories/{slug}/items", headers=h).json()
    r.check("GET /v1/shayaribox/categories/{categoryId}/items", "empty category -> data=[], total=0, totalPages=0, hasMore=false",
            e == {"data": [], "page": 1, "pageSize": 20, "total": 0, "totalPages": 0, "hasMore": False, "nextPage": None})
    r.samples["items_empty"] = e
    pi = r.c.post(f"{SB}/admin/items", headers=adm, json={"items": [{"id": f"{slug}-1", "categoryId": slug, "text": "परीक्षण"}]})
    r.check(ep, "POST items -> 201", pi.status_code == 201 and pi.json() == {"created": 1, "ids": [f"{slug}-1"]})
    r.check(ep, "POST duplicate id -> 409",
            r.c.post(f"{SB}/admin/items", headers=adm, json={"items": [{"id": f"{slug}-1", "categoryId": slug, "text": "x"}]}).status_code == 409)
    r.check(ep, "POST unknown category -> 404",
            r.c.post(f"{SB}/admin/items", headers=adm, json={"items": [{"categoryId": "nope-none", "text": "x"}]}).status_code == 404)
    r.check(ep, "POST empty list -> 422", r.c.post(f"{SB}/admin/items", headers=adm, json={"items": []}).status_code == 422)
    pp = r.c.patch(f"{SB}/admin/items/{slug}-1", headers=adm, json={"status": "hidden"})
    r.check(ep, "PATCH item hidden -> 200 and gone from feed",
            pp.status_code == 200 and r.get(f"{SB}/categories/{slug}/items", headers=h).json()["total"] == 0)
    r.check(ep, "PATCH unknown item -> 404", r.c.patch(f"{SB}/admin/items/none-x", headers=adm, json={"likes": 1}).status_code == 404)
    r.c.put(f"{SB}/admin/categories/{slug}", json={**cat, "isActive": False}, headers=adm)
    r.check(ep, "inactive category -> 404 for items, not listed",
            r.get(f"{SB}/categories/{slug}/items", headers=h).status_code == 404
            and slug not in {c["id"] for c in r.get(SB + "/categories", headers=h).json()["data"]})
    e2 = r.get(SB + "/categories", headers=h, params={"type": "quote", "includeAdult": "false"}).json()
    r.check(ep, "inactive category not counted", all(c["id"] != slug for c in e2["data"]))
    pt = r.c.post(f"{SB}/admin/truth-dare", headers=adm, json={"truths": [tb["truths"][0]], "dares": []})
    r.check(ep, "POST truth-dare existing text -> added 0", pt.status_code == 201 and pt.json() == {"added": 0})

    # ---- existing Kahani routes still answer ----
    ep = "Kahani (regression)"
    r.check(ep, "GET /health", r.get("/health").json() == {"ok": True})
    r.check(ep, "GET /v1/devices/me", r.get("/v1/devices/me", headers=h).status_code == 200)
    r.check(ep, "GET /v1/feed", r.get("/v1/feed", headers=h).status_code == 200)
    r.check(ep, "GET /v1/config", r.get("/v1/config", headers=h).status_code == 200)
    r.check(ep, "GET /openapi.json lists both", "/v1/feed" in (o := r.get("/openapi.json").json())["paths"]
            and f"{SB}/categories" in o["paths"])
    return r


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8000")
    ap.add_argument("--samples", help="write the captured sample responses to this JSON file")
    args = ap.parse_args()
    if urlparse(args.base).hostname not in LOCAL_HOSTS:
        print(f"Refusing to run against {args.base}: this test writes data and is for local servers only.")
        return 2
    r = run(args.base)
    print("| Endpoint | Case | Result | Notes |\n| --- | --- | --- | --- |")
    for ep, case, ok, note in r.results:
        print(f"| `{ep}` | {case} | {'PASS' if ok else '**FAIL**'} | {note} |")
    failed = sum(1 for *_, ok, _ in r.results if not ok)
    print(f"\n{len(r.results) - failed}/{len(r.results)} passed")
    if args.samples:
        with open(args.samples, "w", encoding="utf-8") as fh:
            json.dump(r.samples, fh, ensure_ascii=False, indent=2)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
