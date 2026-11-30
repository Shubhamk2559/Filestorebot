"""
tests/test_blogverify.py - Shortener + Blog verification (utils/blogverify.py + handlers/blogverify.py).

Run:  python3 tests/test_blogverify.py
Offline: telegram / motor / aiohttp are stubs (preamble of test_channel_opts.py); the blog API and the shortener are mocked at
the single network function BV._http_json; Mongo is an in-memory fake that behaves like the real one where the feature depends
on it (conditional update_one + modified_count, upsert collision = DuplicateKeyError, the partial unique index of bv_tokens).

Covers: token creation + reuse, anti-abuse (rate limit, gap, user binding, min seconds), retries / backoff / timeouts, keys never
in logs, expiry, the atomic claim RACE (pending -> completed, delivery lease), fallback to the old gate + circuit breaker +
throttled owner notice, request_access wiring, the Telegram callbacks and the panel parsers, stats.
"""
import asyncio, copy, io, logging, os, sys, time
from unittest.mock import AsyncMock, MagicMock

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, "test_channel_opts.py"), encoding="utf-8").read()
exec(compile(src.split("fails = []")[0], "preamble", "exec"))


# ------------------------------------------------------------------ Mongo fake with the semantics the feature relies on
def m2(doc, flt):
    for k, cond in flt.items():
        v = doc.get(k)
        if isinstance(cond, dict):
            for op, x in cond.items():
                if op == "$lte" and not (v is not None and v <= x): return False
                if op == "$lt" and not (v is not None and v < x): return False
                if op == "$gte" and not (v is not None and v >= x): return False
                if op == "$gt" and not (v is not None and v > x): return False
                if op == "$ne" and v == x: return False
                if op == "$in" and v not in x: return False
                if op == "$exists" and (k in doc) != x: return False
        elif v != cond:
            return False
    return True


def ap2(doc, upd):
    for k, v in upd.get("$set", {}).items(): doc[k] = v
    for k, v in upd.get("$inc", {}).items(): doc[k] = doc.get(k, 0) + v


class Res:
    def __init__(self, n, up=None): self.modified_count, self.upserted_id = n, up


class RCol:
    def __init__(self, unique_pending=False):
        self.d, self.uniq = {}, unique_pending

    async def insert_one(self, doc):
        await asyncio.sleep(0)
        if doc["_id"] in self.d: raise DupKey()
        if self.uniq and doc.get("status") == "pending" and any(
                x.get("status") == "pending" and x.get("uid") == doc.get("uid") for x in self.d.values()):
            raise DupKey()                                          # the partial unique index "bv_one_pending"
        self.d[doc["_id"]] = copy.deepcopy(doc)

    async def find_one(self, flt=None, proj=None, **kw):
        await asyncio.sleep(0)
        for doc in self.d.values():
            if m2(doc, flt or {}): return copy.deepcopy(doc)

    def find(self, flt=None, proj=None, **kw):
        return _Cursor([copy.deepcopy(x) for x in self.d.values() if m2(x, flt or {})])

    async def update_one(self, flt, upd, upsert=False):
        await asyncio.sleep(0)
        for doc in self.d.values():
            if m2(doc, flt):
                before = copy.deepcopy(doc); ap2(doc, upd)
                return Res(1 if doc != before else 0)
        if upsert:
            if flt.get("_id") in self.d: raise DupKey()             # real Mongo: the filter missed, the insert collides on _id
            doc = {k: v for k, v in flt.items() if not isinstance(v, dict)}
            ap2(doc, upd); self.d[doc["_id"]] = doc
            return Res(0, doc["_id"])
        return Res(0)

    async def update_many(self, flt, upd):
        for doc in list(self.d.values()):
            if m2(doc, flt): ap2(doc, upd)

    async def count_documents(self, flt):
        return sum(1 for x in self.d.values() if m2(x, flt))


def fresh_db():
    db.bv_col, db.bvv_col, db.bvm_col = RCol(unique_pending=True), RCol(), RCol()
    for n in ("prem_col", "users_col", "links_col", "usage_col"):
        setattr(db, n, RCol())


fresh_db()

from utils import blogverify as BV  # noqa: E402
from handlers import blogverify as HB  # noqa: E402
from utils import ads as ADS  # noqa: E402

SKEY, BKEY = "SHORT-SECRET-KEY-123", "BLOG-SECRET-KEY-456"
config.BLOG_API_URL, config.BLOG_API_KEY = "https://instatime.online/api", BKEY
config.SHORTENER_API_URL, config.SHORTENER_API_KEY = "https://sh.test/api", SKEY
config.BLOG_VERIFY_URL = ""
config.TOKEN_TTL_MINUTES, config.VERIFY_VALIDITY_HOURS, config.VERIFY_METHOD_ENABLED = 30, 24, True
S._data.update(bv_enabled=True, bv_validity_h=0, bv_tutorial="https://t.me/howto", bv_admin_test=False, admins=[42])
BV.BACKOFF = 0
BV.RATE_GAP = 0
BV.CHECK_GAP = 0


# ------------------------------------------------------------------ mocked blog + shortener
class Net:
    blog = {}                  # token -> {"uid","status","steps"}
    calls = []
    blog_down = False
    short_down = False
    create_uid = None          # make the blog answer for another user
    create_token = None        # force an odd token
    min_seconds = 0
    status_uid = None          # make the status answer name another user
    status_http = None         # force an HTTP status on GET /tokens/<t>
    n = 0


async def fake_http(method, url, headers=None, params=None, body=None, timeout=6, redirects=True):
    await asyncio.sleep(0)
    Net.calls.append((method, url, dict(params or {}), body, dict(headers or {})))
    if url == config.SHORTENER_API_URL:
        if Net.short_down: raise ConnectionError(f"cannot reach {url}?api={SKEY}")
        if params.get("api") != SKEY: return 200, {"status": "error", "message": "bad key"}
        Net.n += 1
        return 200, {"status": "success", "shortenedUrl": f"https://sh.test/s{Net.n}"}
    if headers.get("X-API-Key") != BKEY: return 401, {"error": "unauthorized"}
    if Net.blog_down: raise ConnectionError(f"cannot reach {url} key {BKEY}")
    if method == "POST" and url.endswith("/tokens"):
        Net.n += 1
        tok = Net.create_token or f"tok{Net.n:03d}" + "x" * 29
        Net.blog[tok] = {"uid": body["telegram_user_id"], "status": "pending", "steps": 1}
        return 201, {"token": tok, "telegram_user_id": Net.create_uid or body["telegram_user_id"], "status": "pending",
                     "created_at": "2026-12-01T10:00:00Z", "expires_at": "2099-01-01T00:00:00Z", "steps_total": 3,
                     "min_seconds": Net.min_seconds}
    if method == "GET" and "/tokens/" in url:
        if Net.status_http: return Net.status_http, {"error": "x"}
        tok = url.rsplit("/", 1)[1]
        b = Net.blog.get(tok)
        if not b: return 404, {"error": "not_found"}
        return 200, {"token": tok, "telegram_user_id": Net.status_uid or b["uid"], "status": b["status"],
                     "steps_completed": b["steps"], "steps_total": 3}
    return 404, {}


BV._http_json = fake_http


def complete(sess): Net.blog[sess["blog_token"]]["status"] = "completed"


def mkbot():
    b = MagicMock()
    b.send_message = AsyncMock(return_value=MagicMock(message_id=7))
    b.delete_message = AsyncMock()
    return b


fails = []
def ok(cond, name):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond: fails.append(name)


async def raises(coro, exc):
    try:
        await coro
    except exc as e:
        return e
    return None


async def main():
    # ---------------------------------------------------------------- config switches
    ok(BV.enabled(), "enabled: panel ON + env complete")
    config.VERIFY_METHOD_ENABLED = False
    ok(not BV.enabled(), "env kill switch VERIFY_METHOD_ENABLED=false wins over the panel")
    config.VERIFY_METHOD_ENABLED = True
    k = config.BLOG_API_KEY; config.BLOG_API_KEY = ""
    ok(not BV.enabled() and BV.missing() == ["BLOG_API_KEY"], "missing key -> off and named")
    config.BLOG_API_KEY = k
    S._data["bv_enabled"] = False
    ok(not BV.enabled(), "panel OFF -> off")
    S._data["bv_enabled"] = True
    ok(BV.verify_url("abc") == "https://instatime.online/verify/abc", "verify url is built from OUR config")

    # ---------------------------------------------------------------- create + reuse
    s1 = await BV.open_session(1001, 1001, "LINK1", None)
    ok(s1["status"] == "pending" and s1["short"].startswith("https://sh.test/") and s1["uid"] == 1001, "session created")
    create = [c for c in Net.calls if c[0] == "POST"][0]
    ok(create[3] == {"telegram_user_id": "1001", "ttl_minutes": 30} and create[4]["X-API-Key"] == BKEY, "blog create body + X-API-Key")
    shorten_call = [c for c in Net.calls if c[1] == config.SHORTENER_API_URL][0]
    ok(shorten_call[2]["url"] == f"https://instatime.online/verify/{s1['blog_token']}" and shorten_call[2]["format"] == "json",
       "shortener receives <blog>/verify/<token>")
    n_calls = len(Net.calls)
    s1b = await BV.open_session(1001, 1001, "LINK2", None)
    ok(s1b["_id"] == s1["_id"] and s1b.get("reused") and len(Net.calls) == n_calls, "open session is reused: no new API call")
    ok((await db.bv_col.find_one({"_id": s1["_id"]}))["link"] == "LINK2", "reused session now delivers the latest link")
    ok(abs(s1["exp"] - s1["created"] - 1800) < 2, "session expires after TOKEN_TTL_MINUTES")

    # ---------------------------------------------------------------- blog answers are validated
    Net.create_uid = "999"
    e = await raises(BV.open_session(2001, 2001, "L", None), BV.ApiError)
    ok(e and e.kind == "bad_response" and not [d for d in db.bv_col.d.values() if d["uid"] == 2001], "blog token for ANOTHER user rejected")
    Net.create_uid, Net.create_token = None, "short"
    e = await raises(BV.open_session(2002, 2002, "L", None), BV.ApiError)
    ok(e and e.kind == "bad_response", "odd / short token rejected")
    Net.create_token = None

    # ---------------------------------------------------------------- rate limit
    BV.RATE_GAP = 10
    await BV.open_session(2003, 2003, "L", None)
    e = await raises(BV.open_session(2003, 2003, "L", None, force_new=True), BV.RateLimited)
    ok(e is not None and 1 <= e.wait <= 11, "two new tokens inside RATE_GAP -> RateLimited")
    ok(len([d for d in db.bv_col.d.values() if d["uid"] == 2003 and d["status"] == "pending"]) == 1, "rate-limited retry keeps the old session")
    BV.RATE_GAP = 0
    for _ in range(BV.RATE_MAX - 1):
        await BV.open_session(2003, 2003, "L", None, force_new=True)
    e = await raises(BV.open_session(2003, 2003, "L", None, force_new=True), BV.RateLimited)
    ok(e is not None and e.wait > 60, f"max {BV.RATE_MAX} tokens per user per hour")
    pend = [d for d in db.bv_col.d.values() if d["uid"] == 2003 and d["status"] == "pending"]
    ok(len(pend) == 1, "never more than ONE pending session per user")
    await BV.open_session(2004, 2004, "L", None)
    ok(True, "other users are not affected by the limit")

    # ---------------------------------------------------------------- retries / backoff / timeouts
    seq = []
    async def scripted(method, url, **kw):
        seq.append(1)
        a = script.pop(0)
        if isinstance(a, Exception): raise a
        return a
    real_http = BV._http_json
    BV._http_json = scripted
    script = [(503, {}), (502, {}), (200, {"ok": 1})]
    r = await BV._request("t", "GET", "https://x")
    ok(r[0] == 200 and len(seq) == 3, "5xx is retried with backoff, then succeeds (3 calls)")
    seq.clear(); script = [(400, {"error": "bad"})]
    e = await raises(BV._request("t", "GET", "https://x"), BV.ApiError)
    ok(e.status == 400 and len(seq) == 1, "4xx is NOT retried")
    seq.clear(); script = [asyncio.TimeoutError()] * 3
    e = await raises(BV._request("t", "GET", "https://x"), BV.ApiError)
    ok(e.kind == "timeout" and len(seq) == 3, "timeouts: 3 tries, then ApiError(timeout)")
    seq.clear(); script = [(429, {}), (429, {}), (429, {})]
    e = await raises(BV._request("t", "GET", "https://x"), BV.ApiError)
    ok(e.kind == "rate_limited" and len(seq) == 3, "429 retried, then rate_limited")
    seq.clear(); script = [ConnectionError("x")] * 3
    e = await raises(BV._request("t", "GET", "https://x", retries=1), BV.ApiError)
    ok(e.kind == "network" and len(seq) == 1, "retries=1 means one try")
    BV._http_json = real_http

    # ---------------------------------------------------------------- keys never in logs
    buf = io.StringIO(); h = logging.StreamHandler(buf); logging.getLogger().addHandler(h); logging.getLogger().setLevel(logging.DEBUG)
    Net.short_down = True
    e = await raises(BV.shorten("https://instatime.online/verify/x"), BV.ApiError)
    Net.short_down, Net.blog_down = False, True
    e2 = await raises(BV.blog_create(77), BV.ApiError)
    Net.blog_down = False
    logging.getLogger().removeHandler(h)
    logs = buf.getvalue()
    ok(e and e2 and "ConnectionError" in logs, "failures are logged by class name")
    ok(SKEY not in logs and BKEY not in logs and SKEY not in str(e) and BKEY not in str(e2), "API keys never appear in logs / error texts")

    # ---------------------------------------------------------------- check(): states
    s = await BV.open_session(3003, 3003, "LINKA", None)
    r = await BV.check(s["_id"], 3003)
    ok(r["state"] == "pending" and r["step"] == 1 and r["total"] == 3, "pending shows the step")
    ok((await BV.check(s["_id"], 9999))["state"] == "not_found", "another user cannot use my session")
    ok((await BV.check("nope", 3003))["state"] == "not_found", "unknown session")
    complete(s)
    r = await BV.check(s["_id"], 3003)
    ok(r["state"] == "completed" and await BV.is_verified(3003), "completed on the blog -> verified")
    ok((await BV.check(s["_id"], 3003))["state"] == "already", "second check -> already")
    ok((await db.bv_col.find_one({"_id": s["_id"]}))["status"] == "completed", "session stored as completed")

    s = await BV.open_session(3004, 3004, "L", None); complete(s)
    Net.status_uid = "12345"
    ok((await BV.check(s["_id"], 3004))["state"] == "mismatch" and not await BV.is_verified(3004),
       "status answer for ANOTHER user -> mismatch, not verified")
    Net.status_uid = None

    s = await BV.open_session(3005, 3005, "L", None)
    db.bv_col.d[s["_id"]]["exp"] = time.time() - 1
    ok((await BV.check(s["_id"], 3005))["state"] == "expired" and db.bv_col.d[s["_id"]]["status"] == "expired", "local expiry")
    ok(not await BV.is_verified(3005), "expired -> not verified")

    s = await BV.open_session(3006, 3006, "L", None)
    Net.blog[s["blog_token"]]["status"] = "expired"
    ok((await BV.check(s["_id"], 3006))["state"] == "expired", "blog says expired")
    s = await BV.open_session(3007, 3007, "L", None)
    del Net.blog[s["blog_token"]]
    ok((await BV.check(s["_id"], 3007))["state"] == "expired", "blog does not know the token (404) -> expired")
    s = await BV.open_session(3008, 3008, "L", None)
    Net.status_http = 500
    n = len(Net.calls)
    ok((await BV.check(s["_id"], 3008))["state"] == "error" and len(Net.calls) - n == 3, "blog 500 -> error after 3 tries")
    ok(db.bv_col.d[s["_id"]]["status"] == "pending", "blog error keeps the session pending")
    Net.status_http = 403
    ok((await BV.check(s["_id"], 3008))["state"] == "mismatch", "blog 403 -> mismatch")
    Net.status_http = None

    Net.min_seconds = 45
    s = await BV.open_session(3009, 3009, "L", None); complete(s); Net.min_seconds = 0
    ok(s["min_s"] == 45 and (await BV.check(s["_id"], 3009))["state"] == "pending" and not await BV.is_verified(3009),
       "'completed' sooner than the blog's own min_seconds is ignored")
    db.bv_col.d[s["_id"]]["created"] -= 60
    ok((await BV.check(s["_id"], 3009))["state"] == "completed", "...and accepted once the minimum time has passed")

    BV.CHECK_GAP = 3
    s = await BV.open_session(3010, 3010, "L", None)
    ok((await BV.check(s["_id"], 3010))["state"] == "pending" and (await BV.check(s["_id"], 3010))["state"] == "slow",
       "check taps are spaced (protects the blog API)")
    BV.CHECK_GAP = 0

    # ---------------------------------------------------------------- the RACE: three servers answer the same button at once
    s = await BV.open_session(4004, 4004, "L", None); complete(s)
    res = await asyncio.gather(*[BV.check(s["_id"], 4004) for _ in range(3)])
    states = sorted(r["state"] for r in res)
    ok(states == ["already", "already", "completed"], f"3 simultaneous checks -> exactly ONE winner ({states})")
    cl = await asyncio.gather(*[BV.claim_delivery(s["_id"]) for _ in range(3)])
    ok(sorted(cl) == [False, False, True], "3 simultaneous delivery claims -> exactly ONE gets it")
    await BV.finish_delivery(s["_id"], True)
    ok(not await BV.claim_delivery(s["_id"]), "after delivery nobody can claim again")
    db.bv_col.d[s["_id"]].update(dlv=1, lease=time.time() + 60)
    ok(not await BV.claim_delivery(s["_id"]), "a live lease blocks a second sender")
    db.bv_col.d[s["_id"]].update(dlv=1, lease=time.time() - 1)
    ok(await BV.claim_delivery(s["_id"]), "a lease that ran out (sender crashed) can be taken over")
    await BV.finish_delivery(s["_id"], False)
    ok(await BV.claim_delivery(s["_id"]), "failed delivery releases the claim for a retry")

    # ---------------------------------------------------------------- validity
    S._data["bv_validity_h"] = 0
    u = await BV.mark_verified(5000, "x")
    ok(abs(u - time.time() - 24 * 3600) < 5, "default validity = VERIFY_VALIDITY_HOURS (24 h)")
    S._data["bv_validity_h"] = 0.5
    u = await BV.mark_verified(5001, "x")
    ok(abs(u - time.time() - 1800) < 5 and BV.fmt_hours(0.5) == "30 MIN" and BV.fmt_hours(24) == "24 H", "panel validity overrides env")
    S._data["bv_validity_h"] = 0
    db.bvv_col.d[5000]["until"] = time.time() - 1
    ok(not await BV.is_verified(5000) and not await BV.is_verified(123456), "validity ends / unknown user not verified")

    # ---------------------------------------------------------------- gate()
    bot = mkbot()
    link = {"_id": "LNK", "ids": [1]}
    S._data["bv_enabled"] = False
    ok(await BV.gate(bot, 6001, link) is None, "gate: method OFF -> old flow")
    S._data["bv_enabled"] = True
    ok(await BV.gate(bot, 42, link) is None, "gate: admins skip it")
    S._data["bv_admin_test"] = True
    ok(await BV.gate(bot, 42, link) == "sent", "gate: admin test mode shows it")
    S._data["bv_admin_test"] = False
    db.ap_channels_col = RCol(); await db.ap_channels_col.insert_one({"_id": 777, "ads_n": 0})
    ok(await BV.gate(bot, 6001, {"_id": "A", "ids": [1], "chan": 777}) is None, "gate: ad-free channel is not gated")
    await BV.mark_verified(6002, "x")
    n = len(Net.calls)
    ok(await BV.gate(bot, 6002, link) == "ok" and len(Net.calls) == n, "gate: verified user -> ok, no API call")
    bot.send_message.reset_mock()
    ok(await BV.gate(bot, 6003, link) == "sent", "gate: new user -> verification message")
    kwargs = bot.send_message.await_args.kwargs
    rows = kwargs["reply_markup"].inline_keyboard
    btns = [b for r in rows for b in r]
    sess = [d for d in db.bv_col.d.values() if d["uid"] == 6003][0]
    ok(any(b.url == sess["short"] for b in btns), "message has [Verify Now] -> the SHORT link")
    ok(any(b.url == "https://t.me/howto" for b in btns), "message has [How to verify] (configured link)")
    ok(any(b.callback_data == f"bv:c:{sess['_id']}" for b in btns), "message has [I've completed it, check]")
    ok(all(len(b.callback_data.encode()) <= 64 for b in btns if b.callback_data), "callback data fits Telegram's 64 bytes")
    ok(db.bv_col.d[sess["_id"]].get("msg_id") == 7, "prompt message id stored")
    S._data["bv_tutorial"] = ""
    bot.send_message.reset_mock()
    await BV.gate(bot, 6003, link)
    btns = [b for r in bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard for b in r]
    ok(not any(b.url == "https://t.me/howto" for b in btns) and bot.delete_message.await_count == 1,
       "no tutorial link -> no button; a re-sent prompt replaces the old message")
    S._data["bv_tutorial"] = "https://t.me/howto"
    BV.RATE_GAP = 10
    await BV.open_session(6004, 6004, "L", None)
    db.bv_col.d[[k for k, d in db.bv_col.d.items() if d["uid"] == 6004][0]]["exp"] = time.time() - 1   # old one expired
    bot.send_message.reset_mock()
    ok(await BV.gate(bot, 6004, link) == "sent" and "TOO MANY TRIES" in bot.send_message.await_args.args[1], "gate: rate-limited user is told to wait (not sent to ads)")
    BV.RATE_GAP = 0

    # ---------------------------------------------------------------- fallback + breaker + throttled owner notice
    bot = mkbot()
    Net.blog_down = True
    c0 = dict(db.bvm_col.d["counters"])
    ok(await BV.gate(bot, 7001, link) is None, "blog down -> gate returns None (old Monetag gate runs)")
    c = db.bvm_col.d["counters"]
    ok(c["fallback"] - c0.get("fallback", 0) == 1 and c["api_errors"] - c0.get("api_errors", 0) == 1, "fallback + api error counted")
    owner_msgs = [x for x in bot.send_message.await_args_list if x.args and x.args[0] == config.OWNER_ID]
    ok(len(owner_msgs) == 1 and "BLOG VERIFY IS NOT WORKING" in owner_msgs[0].args[1], "owner is told once")
    n = len(Net.calls)
    ok(await BV.gate(bot, 7002, link) is None and len(Net.calls) == n, "breaker open: next user falls back instantly, no API call")
    db.bvm_col.d["health"]["down_until"] = 0
    ok(await BV.gate(bot, 7003, link) is None, "breaker expired, blog still down -> fallback again")
    owner_msgs = [x for x in bot.send_message.await_args_list if x.args and x.args[0] == config.OWNER_ID]
    ok(len(owner_msgs) == 1, "owner notice is throttled in MongoDB (not once per call / server)")
    Net.blog_down = False
    db.bvm_col.d["health"]["down_until"] = 0
    Net.short_down = True
    db.bvm_col.d["health"]["down_until"] = 0
    ok(await BV.gate(bot, 7004, link) is None, "shortener down -> fallback too")
    Net.short_down = False
    db.bvm_col.d["health"]["down_until"] = 0
    ok(await BV.gate(bot, 7005, link) == "sent", "everything recovered -> verification again")

    # ---------------------------------------------------------------- request_access wiring (start.py)
    import handlers.start as ST
    ST.deliver = AsyncMock(); ADS.gate = AsyncMock(return_value=False); ST.ads.gate = ADS.gate
    bot = mkbot(); ST._last_open.clear()
    await BV.mark_verified(8001, "x")
    await ST.request_access(bot, 8001, {"_id": "L1", "ids": [1]})
    ok(ST.deliver.await_count == 1 and ADS.gate.await_count == 0, "verified user: files delivered, Monetag ad skipped")
    ST.deliver.reset_mock(); ADS.gate.reset_mock()
    await ST.request_access(bot, 8002, {"_id": "L1", "ids": [1]})
    ok(ST.deliver.await_count == 0 and ADS.gate.await_count == 0, "unverified user: verification sent, nothing delivered, no ad gate")
    ST.deliver.reset_mock(); ADS.gate.reset_mock()
    Net.blog_down = True
    await ST.request_access(bot, 8003, {"_id": "L1", "ids": [1]})
    ok(ADS.gate.await_count == 1 and ST.deliver.await_count == 1, "blog down: the OLD Monetag gate runs (fallback)")
    Net.blog_down = False; db.bvm_col.d["health"]["down_until"] = 0
    ST.deliver.reset_mock(); ADS.gate.reset_mock()
    S._data["bv_enabled"] = False
    await ST.request_access(bot, 8004, {"_id": "L1", "ids": [1]})
    ok(ADS.gate.await_count == 1, "method OFF: the old flow is exactly as before")
    S._data["bv_enabled"] = True

    # ---------------------------------------------------------------- Telegram callbacks (bv:c / bv:r)
    HB.start.deliver = AsyncMock()
    await db.links_col.insert_one({"_id": "LINKX", "ids": [5]})

    def upd(uid, data):
        q = MagicMock(); q.data = data; q.from_user.id = uid
        q.answer = AsyncMock(); q.edit_message_text = AsyncMock()
        q.message.chat_id = uid; q.message.delete = AsyncMock()
        u = MagicMock(); u.callback_query = q
        ctx = MagicMock(); ctx.bot = mkbot()
        return u, ctx, q

    s = await BV.open_session(9001, 9001, "LINKX", None)
    u, ctx, q = upd(9001, f"bv:c:{s['_id']}")
    await HB.callback(u, ctx)
    ok(q.answer.await_args.kwargs.get("show_alert") and "NOT COMPLETED" in q.answer.await_args.args[0] and "1/3" in q.answer.await_args.args[0],
       "callback: pending -> popup with the step")
    ok(HB.start.deliver.await_count == 0, "callback: nothing delivered yet")
    complete(s)
    u, ctx, q = upd(9001, f"bv:c:{s['_id']}")
    await HB.callback(u, ctx)
    ok(HB.start.deliver.await_count == 1 and HB.start.deliver.await_args.args[2]["_id"] == "LINKX", "callback: completed -> files delivered")
    ok(db.bv_col.d[s["_id"]]["dlv"] == 2, "delivery marked as sent")
    u, ctx, q = upd(9001, f"bv:c:{s['_id']}")
    await HB.callback(u, ctx)
    ok(HB.start.deliver.await_count == 1 and "VERIFIED" in q.answer.await_args.args[0], "callback: tapping again does NOT deliver twice")

    s = await BV.open_session(9002, 9002, "LINKX", None); complete(s)
    HB.start.deliver.reset_mock()
    calls = [upd(9002, f"bv:c:{s['_id']}") for _ in range(3)]
    await asyncio.gather(*[HB.callback(u, c) for u, c, _ in calls])
    ok(HB.start.deliver.await_count == 1, "3 simultaneous taps (any servers) -> files delivered ONCE")

    s = await BV.open_session(9003, 9003, "LINKX", None); complete(s)
    HB.start.deliver = AsyncMock(side_effect=RuntimeError("telegram down"))
    u, ctx, q = upd(9003, f"bv:c:{s['_id']}")
    e = await raises(HB.callback(u, ctx), RuntimeError)
    ok(e is not None and db.bv_col.d[s["_id"]]["dlv"] == 0, "delivery crash releases the claim")
    HB.start.deliver = AsyncMock()
    u, ctx, q = upd(9003, f"bv:c:{s['_id']}")
    await HB.callback(u, ctx)
    ok(HB.start.deliver.await_count == 1, "...so the next tap delivers")

    s = await BV.open_session(9004, 9004, "LINKX", None)
    db.bv_col.d[s["_id"]]["exp"] = time.time() - 1
    u, ctx, q = upd(9004, f"bv:c:{s['_id']}")
    await HB.callback(u, ctx)
    kb_ = q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
    ok(kb_[0][0].callback_data == f"bv:r:{s['_id']}", "expired -> message with [Try again]")
    u, ctx, q = upd(9004, f"bv:r:{s['_id']}")
    await HB.callback(u, ctx)
    new = [d for d in db.bv_col.d.values() if d["uid"] == 9004 and d["status"] == "pending"]
    ok(len(new) == 1 and new[0]["_id"] != s["_id"] and new[0]["blog_token"] != s["blog_token"], "retry -> NEW token + NEW short link")
    ok(ctx.bot.send_message.await_count == 1, "retry sends the new verification message")
    u, ctx, q = upd(9999, f"bv:r:{s['_id']}")
    await HB.callback(u, ctx)
    ok("NOT YOURS" in q.answer.await_args.args[0], "retry of someone else's session refused")

    BV.RATE_GAP = 10
    u, ctx, q = upd(9004, f"bv:r:{new[0]['_id']}")
    await HB.callback(u, ctx)
    ok("TOO MANY TRIES" in q.answer.await_args.args[0], "retry spam is rate limited")
    BV.RATE_GAP = 0

    s = await BV.open_session(9005, 9005, "LINKX", None)
    db.users_col.d[9005] = {"_id": 9005, "banned": True}
    u, ctx, q = upd(9005, f"bv:c:{s['_id']}")
    await HB.callback(u, ctx)
    ok("BANNED" in q.answer.await_args.args[0], "banned users are refused")

    # ---------------------------------------------------------------- the buttons must be registered in the MAIN bot and in every CHANNEL bot
    root = os.path.dirname(HERE)
    ok('pattern=r"^bv:"' in open(os.path.join(root, "main.py"), encoding="utf-8").read(), "main bot registers the bv: callbacks")
    ok('pattern=r"^bv:"' in open(os.path.join(root, "utils", "chanbots.py"), encoding="utf-8").read(), "channel bots register the bv: callbacks")

    # ---------------------------------------------------------------- panel pieces
    ok("BLOG API ▸ ✅ OK" in await HB._test_apis() and "SHORTENER ▸ ✅" in await HB._test_apis(), "Test APIs: blog 404-probe + shortener")
    Net.short_down = True
    ok("SHORTENER ▸ ❌" in await HB._test_apis(), "Test APIs reports a dead shortener")
    Net.short_down = False
    S.set = AsyncMock()
    for text, want in (("0.5", 0.5), ("12h", 12.0), ("0", 0.0)):
        u = MagicMock(); u.effective_message.text = text; u.effective_message.reply_text = AsyncMock()
        await HB.st_bv_val(u, MagicMock(user_data={}))
        ok(S.set.await_args.args == ("bv_validity_h", want), f"validity input {text!r}")
    u = MagicMock(); u.effective_message.text = "abc"; u.effective_message.reply_text = AsyncMock(); S.set.reset_mock()
    await HB.st_bv_val(u, MagicMock(user_data={}))
    ok(S.set.await_count == 0, "bad validity input is refused")
    for text, want in (("https://t.me/x", "https://t.me/x"), ("-", "")):
        u = MagicMock(); u.effective_message.text = text; u.effective_message.reply_text = AsyncMock()
        await HB.st_bv_tut(u, MagicMock(user_data={}))
        ok(S.set.await_args.args == ("bv_tutorial", want), f"tutorial input {text!r}")
    u = MagicMock(); u.effective_message.text = "javascript:alert(1)"; u.effective_message.reply_text = AsyncMock(); S.set.reset_mock()
    await HB.st_bv_tut(u, MagicMock(user_data={}))
    ok(S.set.await_count == 0, "non-https tutorial link refused")

    # ---------------------------------------------------------------- stats
    st = await BV.get_stats()
    a = st["all"]
    ok(a["generated"] == len(db.bv_col.d) and a["completed"] == len([d for d in db.bv_col.d.values() if d["status"] == "completed"]),
       "stats: generated / completed match the database")
    ok(a["generated"] == a["completed"] + a["expired"] + a["pending"], "stats: completed + expired + pending = generated")
    ok(0 <= a["rate"] <= 100 and abs(a["rate"] - a["completed"] * 100 / a["generated"]) < 1e-9, "stats: completion rate")
    ok(st["today"]["generated"] >= 1 and st["fallback"] >= 1 and st["verified_now"] >= 1, "stats: today / fallbacks / verified now")
    await HB.show_stats(MagicMock(callback_query=MagicMock(edit_message_text=AsyncMock())))
    ok(True, "stats screen renders")

    # ---------------------------------------------------------------- owner notice throttle (Mongo semantics)
    bot = mkbot()
    await BV.notify(bot, "k1", "x", every=900); await BV.notify(bot, "k1", "x", every=900)
    ok(bot.send_message.await_count == 1, "notify: second call inside the window is dropped")
    db.bvm_col.d["n:k1"]["t"] -= 1000
    await BV.notify(bot, "k1", "x", every=900)
    ok(bot.send_message.await_count == 2, "notify: after the window it is sent again")


asyncio.run(main())
print("\nFAILED: %s" % fails if fails else "\nALL PASSED")
sys.exit(1 if fails else 0)
