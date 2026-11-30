"""
utils/blogverify.py - 🔗 Shortener + Blog verification: an ADDITIONAL verification method next to the Monetag ad gate.

Flow
  1. user opens a file link and passes force-subscribe  ->  start.request_access()  ->  gate()
  2. gate(): blog API creates a token for THIS user  ->  <blog>/verify/<token>  ->  your shortener  ->  short link
  3. the user gets  [Verify Now] [How to verify] [I've completed it, check]
  4. the user finishes the shortener steps and the blog page task (reading / moving through the steps, no ad click anywhere)
  5. "check" -> blog API status. completed -> ONE atomic claim in MongoDB -> verified for N hours -> files are delivered
  6. blog / shortener down (timeout, retries, circuit breaker) -> gate() returns None and the OLD Monetag gate runs instead

State
  EVERYTHING lives in MongoDB (bv_tokens, bv_verified, bv_meta) - nothing in process memory. So it works with ONE polling server
  and with several servers sharing one database: any server can answer the "check" button.
    * one open session per user: a partial UNIQUE index (status = pending) makes MongoDB itself refuse a second one
    * pending -> completed is one conditional update: only the caller whose update modified the document continues
    * delivery has its own claim with a lease (dlv 0 -> 1 -> 2). A crash between claim and delivery lets the user retry after the
      lease ran out - in that rare case a duplicate delivery is possible. This is NOT an exactly-once guarantee.

Anti-abuse
  * token bound to ONE telegram_user_id (checked by the blog AND again here), single use, expires (TOKEN_TTL_MINUTES)
  * token creation: max RATE_MAX per user per hour and RATE_GAP seconds apart, counted in MongoDB (shared by all servers)
  * completion is only believed after the blog API says so (server side); the blog enforces the minimum time and the step order,
    and the bot refuses a "completed" that arrives sooner than the blog's own min_seconds
  * API keys are never logged: only exception CLASS names / HTTP codes appear in logs (aiohttp error texts can contain the URL)
"""
import asyncio
import datetime as dt
import json
import logging
import math
import random
import re
import secrets
import time
from urllib.parse import parse_qsl, urlsplit

import aiohttp
from pymongo.errors import DuplicateKeyError
from telegram.error import TelegramError

import config
from database import db
from database.db import settings as S
from utils import chanbots
from utils import premium
from utils import support as SUP
from utils.helpers import call, is_admin, main_bot
from utils.keyboards import kb, link as url_btn, ub
from utils.ui import head, hl

log = logging.getLogger(__name__)

TIMEOUT = 6              # seconds for ONE http call
RETRIES = 3              # tries per call (timeouts, network errors, 429 / 5xx only - never other 4xx)
BACKOFF = 0.5            # 0.5 s, 1 s, ... + jitter
DEADLINE = 25            # seconds for "create token + shorten" together
RETRY_STATUS = {429, 500, 502, 503, 504}
RATE_MAX = 5             # new verification links per user per hour
RATE_WINDOW = 3600
RATE_GAP = 10            # seconds between two new links of one user
CHECK_GAP = 3            # seconds between two "check" taps of one session (protects the blog API)
BREAKER_SECONDS = 60     # after a failed attempt every user goes straight to the old gate for this long
LEASE = 120              # seconds a delivery claim is reserved
KEEP_DAYS = 90
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")

_tasks: set = set()      # fire-and-forget tasks (the optional consume call); only a reference holder


class ApiError(Exception):
    """kind: timeout | network | http | rate_limited | bad_response | conflict.  Never carries a URL or a key."""

    def __init__(self, kind: str, status: int = 0, data=None):
        super().__init__(f"{kind} {status}".strip())
        self.kind, self.status, self.data = kind, status, data


class RateLimited(Exception):
    def __init__(self, wait: float):
        super().__init__("rate limited")
        self.wait = max(1, int(wait))


# ------------------------------------------------------------------ config
def _https(u: str) -> bool:
    return bool(re.fullmatch(r"https://[^\s'\"<>]+", u or ""))


def missing() -> list:
    """Names of the .env variables that are still empty / invalid."""
    out = []
    if not _https(config.BLOG_API_URL):
        out.append("BLOG_API_URL")
    if not config.BLOG_API_KEY:
        out.append("BLOG_API_KEY")
    if not _https(config.SHORTENER_API_URL):
        out.append("SHORTENER_API_URL")
    if not config.SHORTENER_API_KEY:
        out.append("SHORTENER_API_KEY")
    return out


def configured() -> bool:
    return not missing()


def enabled() -> bool:
    """On = .env kill switch not false AND the panel switch is ON AND every API variable is set."""
    return bool(config.VERIFY_METHOD_ENABLED and S.get("bv_enabled") and configured())


def validity_hours() -> float:
    try:
        v = float(S.get("bv_validity_h") or 0)
    except (TypeError, ValueError):
        v = 0
    return v if v > 0 else float(config.VERIFY_VALIDITY_HOURS)


def fmt_hours(h: float) -> str:
    return f"{h:g} H" if h >= 1 else f"{max(1, int(round(h * 60)))} MIN"


def tutorial_url() -> str:
    u = str(S.get("bv_tutorial") or "").strip()
    return u if _https(u) else ""


def verify_url(token: str) -> str:
    """The long URL that goes into the shortener. Built from OUR config - a URL returned by the API is never trusted."""
    base = config.BLOG_VERIFY_URL
    if not base:
        parts = urlsplit(config.BLOG_API_URL)
        base = f"{parts.scheme}://{parts.netloc}/verify"
    return f"{base}/{token}"


# ------------------------------------------------------------------ http (every network call goes through _request)
async def _http_json(method: str, url: str, headers=None, params=None, body=None, timeout: float = TIMEOUT,
                     redirects: bool = True):
    """ONE http round trip -> (status, parsed JSON or text). The single place that touches the network (tests replace it)."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
        async with session.request(method, url, headers=headers, params=params, json=body,
                                   allow_redirects=redirects) as resp:
            status, text = resp.status, await resp.text()
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text.strip()


async def _request(what: str, method: str, url: str, retries: int = None, **kw):
    """Timeout + retries with exponential backoff. 2xx -> (status, data). 4xx -> ApiError at once (our request is wrong, a retry
    cannot help). Timeouts, network errors, 429 and 5xx are retried. Logs only the class name / status, never the exception text."""
    tries = retries or RETRIES
    last = ApiError("network")
    for attempt in range(tries):
        try:
            status, data = await _http_json(method, url, **kw)
        except asyncio.TimeoutError:
            last = ApiError("timeout")
            log.warning("%s: timeout (try %d/%d)", what, attempt + 1, tries)
        except Exception as e:                       # str(e) of an aiohttp error can contain the URL (and the key in it)
            last = ApiError("network")
            log.warning("%s: %s (try %d/%d)", what, type(e).__name__, attempt + 1, tries)
        else:
            if 200 <= status < 300:
                return status, data
            if status in RETRY_STATUS:
                last = ApiError("rate_limited" if status == 429 else "http", status)
                log.warning("%s: HTTP %s (try %d/%d)", what, status, attempt + 1, tries)
            else:
                raise ApiError("http", status, data)
        if attempt < tries - 1:
            await asyncio.sleep(BACKOFF * (2 ** attempt) + random.random() * 0.25)
    raise last


# ------------------------------------------------------------------ blog API
def _blog(path: str) -> str:
    return config.BLOG_API_URL + path


def _blog_headers() -> dict:
    return {"X-API-Key": config.BLOG_API_KEY, "Accept": "application/json"}


def _parse_ts(value):
    """ISO-8601 string -> epoch seconds, None when unusable."""
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


async def blog_create(uid: int) -> dict:
    """POST /tokens -> {"token", "expires_at", "min_seconds", "steps_total"} (validated)."""
    _, data = await _request("blog create", "POST", _blog("/tokens"), headers=_blog_headers(), redirects=False,
                             body={"telegram_user_id": str(uid), "ttl_minutes": int(config.TOKEN_TTL_MINUTES)})
    if (not isinstance(data, dict) or not TOKEN_RE.match(str(data.get("token", "")))
            or str(data.get("telegram_user_id")) != str(uid) or data.get("status", "pending") != "pending"):
        raise ApiError("bad_response")
    return data


async def blog_status(token: str, uid: int) -> dict:
    if not TOKEN_RE.match(token or ""):
        raise ApiError("bad_response")                # never put an odd string into a URL
    _, data = await _request("blog status", "GET", _blog(f"/tokens/{token}"), headers=_blog_headers(), redirects=False,
                             params={"telegram_user_id": str(uid)})
    if not isinstance(data, dict):
        raise ApiError("bad_response")
    return data


async def blog_probe() -> str:
    """Panel 'Test APIs': an unknown token must answer 404 (= reachable and the key is accepted; creates nothing)."""
    try:
        await _request("blog probe", "GET", _blog("/tokens/" + "t" * 32), headers=_blog_headers(), redirects=False,
                       params={"telegram_user_id": "0"}, retries=1)
        return "UNEXPECTED ANSWER (200)"
    except ApiError as e:
        if e.status == 404:
            return "OK"
        if e.status in (401, 403):
            return f"KEY REFUSED (HTTP {e.status})"
        return f"ERROR ({e.kind}{' ' + str(e.status) if e.status else ''})"


# ------------------------------------------------------------------ shortener
def _pick_short(data):
    cand = ""
    if isinstance(data, str):
        cand = data.strip().splitlines()[0].strip() if data.strip() else ""
    elif isinstance(data, dict):
        for k in (config.SHORTENER_RESPONSE_FIELD, "shortenedUrl", "shortlink", "short_url", "shorturl", "result_url"):
            v = data.get(k) if k else None
            if isinstance(v, str) and v:
                cand = v.strip()
                break
    if re.fullmatch(r"https?://[^\s'\"<>]{4,2000}", cand):
        return cand
    raise ApiError("bad_response")


async def shorten(long_url: str, retries: int = None) -> str:
    """GPLinks style by default: GET <SHORTENER_API_URL>?<key param>=KEY&<url param>=LONG&format=json (all names are env settings)."""
    params = dict(parse_qsl(config.SHORTENER_EXTRA_PARAMS))
    params[config.SHORTENER_KEY_PARAM] = config.SHORTENER_API_KEY
    params[config.SHORTENER_URL_PARAM] = long_url
    _, data = await _request("shortener", "GET", config.SHORTENER_API_URL, params=params, retries=retries)
    return _pick_short(data)


# ------------------------------------------------------------------ shared small state (breaker, counters, owner notice)
async def is_down() -> bool:
    doc = await db.bvm_col.find_one({"_id": "health"})
    return bool(doc and doc.get("down_until", 0) > time.time())


async def trip():
    await db.bvm_col.update_one({"_id": "health"}, {"$set": {"down_until": time.time() + BREAKER_SECONDS}}, upsert=True)


async def bump(**fields):
    """All-time counters (fallbacks, API errors, rate limits). Never breaks the flow."""
    try:
        await db.bvm_col.update_one({"_id": "counters"}, {"$inc": fields}, upsert=True)
    except Exception:
        pass


async def notify(bot, key: str, text: str, every: int = 900):
    """Owner notice, at most once per `every` seconds ACROSS ALL SERVERS (the throttle lives in MongoDB)."""
    now = time.time()
    try:
        r = await db.bvm_col.update_one({"_id": f"n:{key}", "t": {"$lte": now - every}}, {"$set": {"t": now}}, upsert=True)
        if not (r.modified_count or r.upserted_id is not None):
            return
    except DuplicateKeyError:                         # the document exists and is still inside the throttle window
        return
    except Exception:
        return
    try:
        await main_bot(bot).send_message(config.OWNER_ID, text)
    except TelegramError:
        pass


# ------------------------------------------------------------------ verified users
def _utc(ts: float):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc)


async def is_verified(uid: int) -> bool:
    doc = await db.bvv_col.find_one({"_id": uid})
    return bool(doc and doc.get("until", 0) > time.time())


async def mark_verified(uid: int, sid: str) -> float:
    now = time.time()
    until = now + validity_hours() * 3600
    await db.bvv_col.update_one({"_id": uid}, {"$set": {"until": until, "via": sid, "at": now,
                                                        "expire_at": _utc(until + 3600)}}, upsert=True)
    return until


# ------------------------------------------------------------------ sessions
async def _reuse(uid, chat_id, link_token, bk):
    cur = await db.bv_col.find_one({"uid": uid, "status": "pending"})
    if cur and cur.get("short") and cur.get("exp", 0) > time.time():
        await db.bv_col.update_one({"_id": cur["_id"]}, {"$set": {"link": link_token, "chat_id": chat_id, "bk": bk}})
        cur.update(link=link_token, chat_id=chat_id, bk=bk, reused=True)
        return cur
    return None


async def open_session(uid: int, chat_id: int, link_token: str, bk, force_new: bool = False) -> dict:
    """The user's open verification (reused while it is still valid) or a brand new one.
    Raises RateLimited, or ApiError when the blog / shortener cannot be reached."""
    now = time.time()
    await db.bv_col.update_many({"uid": uid, "status": "pending", "exp": {"$lte": now}},
                                {"$set": {"status": "expired", "ended": now}})        # frees the one-pending-per-user slot
    if not force_new:
        cur = await _reuse(uid, chat_id, link_token, bk)
        if cur:
            return cur

    recent = await db.bv_col.find({"uid": uid, "created": {"$gte": now - RATE_WINDOW}}, {"created": 1}).to_list(50)
    created = sorted(d["created"] for d in recent)
    if created and now - created[-1] < RATE_GAP:
        raise RateLimited(RATE_GAP - (now - created[-1]) + 1)
    if len(created) >= RATE_MAX:
        raise RateLimited(created[0] + RATE_WINDOW - now + 1)

    async def _create():
        info = await blog_create(uid)
        return info, await shorten(verify_url(info["token"]))

    try:
        info, short = await asyncio.wait_for(_create(), DEADLINE)
    except asyncio.TimeoutError:
        raise ApiError("timeout")

    if force_new:
        await db.bv_col.update_many({"uid": uid, "status": "pending"}, {"$set": {"status": "expired", "ended": now}})
    exp = now + int(config.TOKEN_TTL_MINUTES) * 60
    be = _parse_ts(info.get("expires_at"))
    if be and be > now:
        exp = min(exp, be)                            # never outlive the token on the blog side
    try:
        min_s = max(0, min(3600, int(info.get("min_seconds") or 0)))
    except (TypeError, ValueError):
        min_s = 0
    doc = {"_id": secrets.token_urlsafe(9), "uid": uid, "chat_id": chat_id, "link": link_token, "bk": bk,
           "blog_token": info["token"], "short": short, "status": "pending", "created": now, "exp": exp,
           "min_s": min_s, "checks": 0, "last_check": 0.0, "dlv": 0, "lease": 0.0,
           "expire_at": _utc(now + KEEP_DAYS * 86400)}
    try:
        await db.bv_col.insert_one(doc)
    except DuplicateKeyError:                         # another server / a double tap created it a moment earlier
        cur = await _reuse(uid, chat_id, link_token, bk)
        if cur:
            return cur
        raise ApiError("conflict")
    return doc


async def send_prompt(bot, chat_id: int, link_token: str, sess: dict):
    """The verification message: [Verify Now] [How to verify] [I've completed it, check]."""
    rows = [[url_btn("✅ Verify Now", sess["short"])]]
    tut = tutorial_url()
    if tut:
        rows.append([url_btn("📖 How to verify", tut)])
    rows.append([ub("🔄 I've completed it, check", f"bv:c:{sess['_id']}")])
    rows += premium.row() + SUP.row(link_token)
    mins = max(1, int((sess["exp"] - time.time()) // 60))
    if sess.get("msg_id"):                             # a reused session: replace the old message
        try:
            await bot.delete_message(chat_id, sess["msg_id"])
        except TelegramError:
            pass
    msg = await call(
        bot.send_message, chat_id,
        head("🔐", "Verify To Get Your Files",
             "1️⃣ TAP <b>VERIFY NOW</b> AND FINISH THE STEPS.\n"
             "2️⃣ COME BACK HERE AND TAP <b>I'VE COMPLETED IT</b>.\n\n"
             f"✅ ONE VERIFICATION = <b>{fmt_hours(validity_hours())}</b> OF ACCESS.\n"
             + hl(f"THIS LINK WORKS FOR <b>{mins} MIN</b>. ON THE BLOG PAGE JUST READ AND MOVE TO THE NEXT STEP.")),
        reply_markup=kb(rows))
    await db.bv_col.update_one({"_id": sess["_id"]}, {"$set": {"msg_id": msg.message_id}})


async def gate(bot, chat_id: int, link: dict):
    """Called by start.request_access for a user who passed force-subscribe.
       "sent"  -> the verification message went out, do NOT deliver yet
       "ok"    -> the user is verified: deliver now and skip the Monetag ad
       None    -> not our business (method off, admin, ad-free channel) or the APIs are down: the OLD flow continues"""
    if not enabled():
        return None
    if is_admin(chat_id) and not S.get("bv_admin_test"):
        return None
    if await db.link_ads(link) <= 0:                    # a channel set to "no ads" is not gated by this method either
        return None
    if await is_verified(chat_id):
        return "ok"
    if await is_down():                                 # fail fast: no user waits for dead APIs
        await bump(fallback=1)
        return None
    try:
        sess = await open_session(chat_id, chat_id, link["_id"], chanbots.runtime.chan_of(bot))
    except RateLimited as e:
        await bump(rate_limited=1)
        await call(bot.send_message, chat_id,
                   head("⏳", "Too Many Tries", hl(f"TRY AGAIN IN <b>{max(1, math.ceil(e.wait / 60))} MIN</b>.")))
        return "sent"
    except Exception as e:
        if isinstance(e, ApiError):
            log.warning("Blog verify unavailable (%s %s): using the ad gate", e.kind, e.status or "")
        else:
            log.exception("Blog verify failed unexpectedly: using the ad gate")
        await trip()
        await bump(fallback=1, api_errors=1)
        await notify(bot, "api_down",
                     "⚠️ <b>BLOG VERIFY IS NOT WORKING</b>\n\nTHE BLOG OR SHORTENER API FAILED. USERS GET THE MONETAG GATE "
                     f"INSTEAD UNTIL IT RECOVERS.\nREASON ▸ <code>{getattr(e, 'kind', type(e).__name__)}</code> "
                     "(PANEL ▸ MONETIZATION ▸ BLOG VERIFY ▸ TEST APIS)")
        return None
    await send_prompt(bot, chat_id, link["_id"], sess)
    return "sent"


async def check(sid: str, uid: int) -> dict:
    """The 'I've completed it' button. -> {"state": ...}
       completed | already | pending | expired | slow | error | mismatch | not_found   (+ "doc" / step info)"""
    now = time.time()
    doc = await db.bv_col.find_one({"_id": sid})
    if not doc or doc.get("uid") != uid:
        return {"state": "not_found"}
    if doc["status"] == "completed":
        return {"state": "already", "doc": doc}
    if doc["status"] == "expired" or doc["exp"] <= now:
        await db.bv_col.update_one({"_id": sid, "status": "pending"}, {"$set": {"status": "expired", "ended": now}})
        return {"state": "expired", "doc": doc}

    r = await db.bv_col.update_one({"_id": sid, "status": "pending", "last_check": {"$lte": now - CHECK_GAP}},
                                   {"$set": {"last_check": now}, "$inc": {"checks": 1}})
    if not r.modified_count:
        return {"state": "slow"}

    try:
        data = await blog_status(doc["blog_token"], uid)
    except ApiError as e:
        if e.status == 404:                              # the blog does not know the token any more
            await db.bv_col.update_one({"_id": sid, "status": "pending"}, {"$set": {"status": "expired", "ended": now}})
            return {"state": "expired", "doc": doc}
        if e.status == 403:
            return {"state": "mismatch"}
        await bump(api_errors=1)
        return {"state": "error"}

    # the answer must be about THIS token and THIS user
    if str(data.get("telegram_user_id")) != str(uid) or data.get("token") not in (None, doc["blog_token"]):
        log.warning("Blog verify: status answer does not match session %s", sid)
        return {"state": "mismatch"}

    status = data.get("status")
    if status == "completed":
        if doc.get("min_s") and now - doc["created"] < doc["min_s"]:
            log.warning("Blog verify: 'completed' %.0fs after creation (< min %ss): ignored", now - doc["created"], doc["min_s"])
            return {"state": "pending"}
        won = await db.bv_col.update_one({"_id": sid, "status": "pending"},
                                         {"$set": {"status": "completed", "completed_at": now, "dlv": 0, "lease": 0.0}})
        if won.modified_count != 1:                      # another tap / another server was first
            return {"state": "already", "doc": {**doc, "status": "completed"}}
        await mark_verified(uid, sid)
        if config.BLOG_CONSUME:
            t = asyncio.create_task(_consume(doc["blog_token"], uid))
            _tasks.add(t)
            t.add_done_callback(_tasks.discard)
        return {"state": "completed", "doc": {**doc, "status": "completed"}}
    if status == "expired":
        await db.bv_col.update_one({"_id": sid, "status": "pending"}, {"$set": {"status": "expired", "ended": now}})
        return {"state": "expired", "doc": doc}
    if status == "pending":
        def _n(k):
            v = data.get(k)
            return v if isinstance(v, int) and 0 <= v <= 99 else None
        return {"state": "pending", "step": _n("steps_completed"), "total": _n("steps_total")}
    return {"state": "error"}


async def _consume(token: str, uid: int):
    """OPTIONAL blog endpoint POST /tokens/<token>/consume (best effort, one try, errors ignored)."""
    try:
        await _request("blog consume", "POST", _blog(f"/tokens/{token}/consume"), headers=_blog_headers(),
                       redirects=False, body={"telegram_user_id": str(uid)}, retries=1)
    except Exception:
        pass


# ------------------------------------------------------------------ delivery claim (dlv: 0 free, 1 sending + lease, 2 sent)
async def claim_delivery(sid: str) -> bool:
    now = time.time()
    for flt in ({"dlv": 0}, {"dlv": 1, "lease": {"$lt": now}}):      # free, or a lease that ran out (the sender crashed)
        r = await db.bv_col.update_one({"_id": sid, "status": "completed", **flt},
                                       {"$set": {"dlv": 1, "lease": now + LEASE}})
        if r.modified_count == 1:
            return True
    return False


async def finish_delivery(sid: str, ok: bool):
    await db.bv_col.update_one({"_id": sid, "status": "completed"}, {"$set": {"dlv": 2 if ok else 0, "lease": 0.0}})


# ------------------------------------------------------------------ stats
async def get_stats() -> dict:
    now = time.time()
    midnight = dt.datetime.combine(dt.datetime.now(db.LIMIT_TZ).date(), dt.time.min, tzinfo=db.LIMIT_TZ).timestamp()
    out = {}
    for name, since in (("today", midnight), ("d7", now - 7 * 86400), ("d30", now - 30 * 86400), ("all", 0)):
        base = {"created": {"$gte": since}}
        gen = await db.bv_col.count_documents(base)
        comp = await db.bv_col.count_documents({**base, "status": "completed"})
        exp = (await db.bv_col.count_documents({**base, "status": "expired"})
               + await db.bv_col.count_documents({**base, "status": "pending", "exp": {"$lte": now}}))
        pend = await db.bv_col.count_documents({**base, "status": "pending", "exp": {"$gt": now}})
        out[name] = {"generated": gen, "completed": comp, "expired": exp, "pending": pend,
                     "rate": (comp * 100.0 / gen) if gen else 0.0}
    c = await db.bvm_col.find_one({"_id": "counters"}) or {}
    out["fallback"], out["api_errors"], out["rate_limited"] = (int(c.get(k, 0)) for k in ("fallback", "api_errors", "rate_limited"))
    out["verified_now"] = await db.bvv_col.count_documents({"until": {"$gt": now}})
    return out
