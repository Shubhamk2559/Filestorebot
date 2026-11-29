"""
utils/ads.py - Rewarded-ad gate (Monetag), shown as a Telegram Mini App. ONE ZONE PER BOT.

Flow
  1. user opens a file link (in the MAIN bot, or in the OWN bot of the Autoposter channel the post came from - utils/chanbots.py)
     and passes force-subscribe
  2. gate()  -> that bot sends a "Watch Ad & Get Files" button (a Mini App) bound to ONE one-time session
  3. Mini App (utils/ads_page.py) checks for ad blockers / ad-blocking DNS, loads the Monetag SDK with the zone of THIS bot,
     shows the ad
  4. Monetag calls  GET /monetag/postback  (server to server) -> the ad is confirmed on OUR server
  5. Mini App calls /api/ad/claim -> the session is consumed once -> files are delivered in the chat, BY THE SAME BOT

Per-bot setup
  * main bot:     zone id + postback secret in Panel -> Monetization -> Ads
  * channel bot:  its own zone id, SDK url and postback secret in Panel -> Autoposter -> channel -> 🤖 Bot
                  (no own zone -> the session uses the main zone and the main postback)
  * the session remembers which bot (bk) and whose zone / postback (zk) it belongs to
  * initData of the Mini App is HMAC-verified with the token of THE bot that sent the button
  * a postback only confirms sessions of its own zone owner (zk == owner of the secret)

Anti-bypass
  * every API call carries Telegram initData that is HMAC-verified with the bot token (user can't be spoofed)
  * a session belongs to one user, one link, works once, expires in 30 minutes
  * with server verification ON, only a Monetag postback (secret protected) can confirm an ad
  * ad-blocker / DNS-blocker detected -> no files, not even through the no-fill fallback
  * no-fill fallback: only after N failed tries (default 3), only with a clean environment,
    each attempt/outcome is timed and counted on the server, and capped per user per day
"""
import asyncio
import datetime as dt
import hmac
import hashlib
import json
import logging
import math
import os
import re
import secrets
import time
from urllib.parse import parse_qsl

from aiohttp import web
from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as M, WebAppInfo
from telegram.constants import ParseMode
from telegram.error import TelegramError

import config
from database import db
from database.db import settings as S
from utils.ads_page import PAGE
from utils import chanbots
from utils import premium
from utils import support as SUP
from utils.helpers import call, is_admin, main_bot, notify_owner

log = logging.getLogger(__name__)

SESSION_TTL = 30 * 60        # seconds a gate stays valid
INIT_DATA_MAX_AGE = 2 * 3600  # Telegram initData freshness
MAX_ATTEMPTS = 8             # ad attempts per session (user closing ads early also counts)
MIN_AD_SECONDS = 4           # an ad that "finished" faster than this did not really play
ATTEMPT_GAP = 1              # minimum seconds between two attempts
FALLBACK_DAILY = 3           # max no-fill fallbacks per user per day
NOFILL = {"empty feed", "timeout", "network error", "ad is not ready", "failed to open pop",
          "failed to verify the ad show", "empty zone id"}

# Domains that every ad blocker / ad-blocking DNS (AdGuard, NextDNS, Blokada, Pi-hole...) blocks.
PROBES = [
    "https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js",
    "https://googleads.g.doubleclick.net/pagead/id",
    "https://static.doubleclick.net/instream/ad_status.js",
    "https://securepubads.g.doubleclick.net/tag/js/gpt.js",
]

_tasks: set = set()
_rate: dict = {}
_seen: dict = {}   # session id -> asyncio.Event, set the moment the Monetag postback confirms the ad
_pb_seen_at: dict = {}   # channel id -> time of the last stored "last postback" (written at most once a minute)


# ------------------------------------------------------------------ settings helpers
def _zone_ok(z) -> str:
    z = str(z or "").strip()
    return z if re.fullmatch(r"\d{3,14}", z) else ""


def _sdk_ok(u) -> str:
    u = str(u or "").strip()
    return u if re.fullmatch(r"https://[^\s'\"<>]+", u) else ""


def zone() -> str:
    """The MAIN bot's Monetag zone id ('' = not set)."""
    return _zone_ok(S.get("ads_zone"))


def sdk_url() -> str:
    return _sdk_ok(S.get("ads_sdk_url")) or "https://libtl.com/sdk.js"


async def resolve(chan=None) -> dict:
    """Which zone serves the bot of channel `chan` (None = main bot)?
    -> {"zone", "sdk", "zk" (whose zone / postback: "main" or the channel id), "pv" (server verification required)}.
    A channel bot with its OWN zone uses it; without one it uses the main zone (and the main postback)."""
    if chan is not None:
        b = db.chan_bot(await db.ap_get_channel(chan))
        z = _zone_ok(b.get("zone"))
        if z:
            return {"zone": z, "sdk": _sdk_ok(b.get("sdk")) or sdk_url(), "zk": chan, "pv": b.get("verify", True) is not False}
    return {"zone": zone(), "sdk": sdk_url(), "zk": "main", "pv": bool(S.get("ads_postback"))}


def mini_app_ready() -> bool:
    return config.BASE_URL.startswith("https://")


async def ensure_secret() -> str:
    sec = S.get("ads_secret")
    if not sec:
        sec = secrets.token_urlsafe(18)
        await S.set("ads_secret", sec)
    return sec


async def postback_url(chan=None) -> str:
    """The Postback URL to paste in Monetag (SDK zone -> Postback URL). chan = channel id of a channel bot, None = main bot."""
    sec = await ensure_secret() if chan is None else await db.ap_bot_secret(chan)
    return (f"{config.BASE_URL}/monetag/postback?secret={sec}&ymid={{ymid}}&zone_id={{zone_id}}"
            "&sub_zone_id={sub_zone_id}&event_type={event_type}&reward_event_type={reward_event_type}"
            "&telegram_id={telegram_id}&estimated_price={estimated_price}")


async def bump(field: str, bk=None):
    """Count one event: lifetime (ad_stats), per day (Analytics) and for the bot it happened in (bk = channel id, None = main)."""
    await db.settings_col.update_one({"_id": "ad_stats"}, {"$inc": {field: 1}}, upsert=True)
    await db.stat_inc(**{field: 1})
    await db.bot_stat_inc(chanbots.MAIN if bk is None else bk, **{field: 1})


async def get_stats() -> dict:
    return await db.settings_col.find_one({"_id": "ad_stats"}) or {}


# ------------------------------------------------------------------ Telegram initData
def validate_init_data(init_data: str, token: str = None):
    """Return the Telegram user dict if initData is genuine and fresh, else None.
    token = the bot that sent the Mini App button. None = any of our bots (Premium page: it can be opened from every bot)."""
    try:
        parsed = dict(parse_qsl(init_data or "", keep_blank_values=True, strict_parsing=True))
        got = parsed.pop("hash", "")
        if not got:
            return None
        check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        ok = False
        for tk in ([token] if token else [config.BOT_TOKEN] + chanbots.runtime.tokens()):
            key = hmac.new(b"WebAppData", tk.encode(), hashlib.sha256).digest()
            if hmac.compare_digest(hmac.new(key, check.encode(), hashlib.sha256).hexdigest(), got):
                ok = True
                break
        if not ok:
            return None
        if time.time() - int(parsed.get("auth_date", "0")) > INIT_DATA_MAX_AGE:
            return None
        user = json.loads(parsed.get("user", "{}"))
        return user if isinstance(user, dict) and isinstance(user.get("id"), int) else None
    except Exception:
        return None


# ------------------------------------------------------------------ the gate (called from handlers/start.py)
def _utcnow():
    return dt.datetime.now(dt.timezone.utc)


def _bot_of(bk, default=None):
    """The Bot object of a session: the channel bot (bk = channel id) or the main bot (bk None). None = that bot is not running."""
    return chanbots.runtime.bot(bk) if bk is not None else main_bot(default)


async def gate(bot, chat_id: int, link: dict) -> bool:
    """Send the 'watch ad' Mini App button FROM THE BOT THE USER IS TALKING TO (main bot or the channel's own bot).
    True = gate sent (don't deliver yet), False = deliver right away."""
    if not S.get("ads_enabled"):
        return False
    if await premium.is_active(chat_id):
        return False                                     # Premium members never see an ad
    need = await db.link_ads(link)                       # channel-wise (live): how many ads (0 = none)
    if need <= 0:
        return False
    if is_admin(chat_id) and not S.get("ads_admin_test"):
        return False   # admins skip ads (turn on "Test as admin" in Panel -> Ads to see the gate yourself)
    bk = chanbots.runtime.chan_of(bot)                   # None = main bot
    cfg = await resolve(bk)
    if not cfg["zone"] or not mini_app_ready():
        who = "THE MAIN BOT" if bk is None else f"THE BOT OF CHANNEL <code>{bk}</code>"
        await notify_owner(bot, f"ads_cfg:{bk}",
                           "⚠️ <b>ADS NOT CONFIGURED</b>\n\n"
                           f"{f'NO MONETAG ZONE ID IS SET FOR {who}' if not cfg['zone'] else 'BASE_URL IS NOT A PUBLIC HTTPS URL'}.\n"
                           "FILES GO OUT WITHOUT ADS UNTIL YOU FIX IT IN PANEL ▸ MONETIZATION ▸ ADS.", every=300)
        return False

    # one open gate per user: close the previous one (with the bot that sent it)
    async for old in db.ads_col.find({"uid": chat_id, "status": "open"}, {"msg_id": 1, "bk": 1}):
        ob = _bot_of(old.get("bk"), bot)
        if old.get("msg_id") and ob is not None:
            try:
                await ob.delete_message(chat_id, old["msg_id"])
            except TelegramError:
                pass
    await db.ads_col.update_many({"uid": chat_id, "status": "open"}, {"$set": {"status": "expired"}})

    sid = secrets.token_hex(12)
    now = time.time()
    await db.ads_col.insert_one({
        "_id": sid, "uid": chat_id, "token": link["_id"], "status": "open", "created": now,
        "exp": now + SESSION_TTL, "expire_at": _utcnow() + dt.timedelta(seconds=SESSION_TTL + 600),
        "need": need, "done_n": 0,
        "attempts": 0, "fails": 0, "outcome_n": 0, "attempt_started": 0.0,
        "ad_seen": False, "shown": False, "fallback": False, "blocked": None, "probe_at": 0.0,
        "bk": bk, "zk": cfg["zk"], "zone": cfg["zone"], "sdk": cfg["sdk"], "pv": cfg["pv"],   # which bot / whose zone / how it is verified
    })
    try:
        msg = await call(
            bot.send_message, chat_id,
            f"🎬 <b>WATCH {'AN AD' if need == 1 else f'{need} ADS'} TO UNLOCK</b>\n\n"
            "TAP THE BUTTON AND WATCH TILL THE END. YOUR FILES ARRIVE HERE.\n"
            "⚠️ TURN OFF ANY <b>AD BLOCKER / PRIVATE DNS</b> FIRST."
            + ("\n\n💎 OR GO <b>PREMIUM</b>: NO ADS, FILES ARRIVE AT ONCE." if premium.ready() else ""),
            reply_markup=M([[B("🎬 WATCH AD & GET FILES",
                               web_app=WebAppInfo(url=f"{config.BASE_URL}/ad?s={sid}"))]] + premium.row() + SUP.row(link["_id"])),
            parse_mode=ParseMode.HTML)
        await db.ads_col.update_one({"_id": sid}, {"$set": {"msg_id": msg.message_id}})
        await db.stat_inc(gates=1)
        await db.bot_stat_inc(chanbots.MAIN if bk is None else bk, gates=1)
    except TelegramError as e:
        log.warning("Ad gate could not be sent: %s", e)
        await notify_owner(bot, f"ads_send:{bk}",
                           "⚠️ <b>AD GATE NOT SENT</b>\n\nFILES WERE DELIVERED WITHOUT AN AD.\n"
                           f"<code>{e}</code>\nMINI APP URL ▸ <code>{config.BASE_URL}/ad</code> (PUBLIC HTTPS REQUIRED)", every=300)
        await db.ads_col.update_one({"_id": sid}, {"$set": {"status": "expired"}})
        return False  # can't show the gate (user blocked bot / Telegram error) -> normal delivery path decides
    return True


# ------------------------------------------------------------------ Mini App API
def _limited(uid: int) -> bool:
    now = time.time()
    hits = [t for t in _rate.get(uid, []) if now - t < 60]
    hits.append(now)
    _rate[uid] = hits
    if len(_rate) > 20000:
        _rate.clear()
    return len(hits) > 240


async def _auth(request):
    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="bad json")
    s = await db.ads_col.find_one({"_id": str(body.get("sid", ""))[:64]})
    if not s:
        raise web.HTTPForbidden(text="not your session")
    bk = s.get("bk")
    token = config.BOT_TOKEN if bk is None else chanbots.runtime.token_of(bk)   # the Mini App was opened from THAT bot's button
    if not token:
        raise web.HTTPForbidden(text="bot is offline")
    user = validate_init_data(str(body.get("initData", "")), token)
    if not user:
        raise web.HTTPUnauthorized(text="bad init data")
    if _limited(user["id"]):
        raise web.HTTPTooManyRequests(text="slow down")
    if s["uid"] != user["id"]:
        raise web.HTTPForbidden(text="not your session")
    return body, s


def _reply(**kw):
    return web.json_response(kw, headers={"Cache-Control": "no-store"})


def _clean_probe(s) -> bool:
    """A fresh 'no ad blocker' report from the Mini App is on record."""
    return s.get("blocked") is False and time.time() - s.get("probe_at", 0) < 300


def _closed(s) -> bool:
    return s["status"] != "open" or s["exp"] < time.time()


def _verified(s) -> bool:
    """Has this user really earned the files? (computed on the server only)"""
    if s.get("fallback"):
        return True
    if not s.get("shown"):
        return False
    need_pb = s["pv"] if "pv" in s else S.get("ads_postback")     # server verification of THIS session's zone
    return bool(s.get("ad_seen")) if need_pb else True


def _cfg_of(s) -> dict:
    """What the Mini App needs, taken from the session (the zone of the bot that sent the button)."""
    return {"zone": s.get("zone") or "", "sdk": s.get("sdk") or sdk_url(), "tries": int(S.get("ads_tries") or 3),
            "strict": bool(S.get("ads_block_adblock")), "postback": bool(s.get("pv", S.get("ads_postback"))),
            "probes": PROBES}


async def api_init(request):
    body, s = await _auth(request)
    state = "closed" if _closed(s) else "open"
    if s["status"] == "done":
        state = "done"
    return _reply(state=state, **_cfg_of(s))


async def api_probe(request):
    body, s = await _auth(request)
    if _closed(s):
        return _reply(state="closed")
    blocked = bool(body.get("blocked"))
    await db.ads_col.update_one({"_id": s["_id"]},
                                {"$set": {"blocked": blocked, "probe_at": time.time(),
                                          "probe_detail": str(body.get("detail", ""))[:80]}})
    if blocked:
        await bump("blocked", s.get("bk"))
    return _reply(state="ok")


async def api_attempt(request):
    body, s = await _auth(request)
    if _closed(s):
        return _reply(ok=False, state="closed")
    now = time.time()
    if "blocked" in body:                                     # probe result sent together with the attempt (1 round trip less)
        blocked = bool(body.get("blocked"))
        await db.ads_col.update_one({"_id": s["_id"]},
                                    {"$set": {"blocked": blocked, "probe_at": now,
                                              "probe_detail": str(body.get("detail", ""))[:80]}})
        s["blocked"], s["probe_at"] = blocked, now
        if blocked:
            await bump("blocked", s.get("bk"))
    if S.get("ads_block_adblock") and not _clean_probe(s):
        return _reply(ok=False, state="blocked")          # no clean probe on record -> no ad, no files
    if s["attempts"] >= MAX_ATTEMPTS:
        return _reply(ok=False, state="too_many")
    if now - s.get("attempt_started", 0) < ATTEMPT_GAP:
        return _reply(ok=False, state="slow_down")
    if not s.get("zone"):
        return _reply(ok=False, state="closed")
    await db.ads_col.update_one({"_id": s["_id"]}, {"$inc": {"attempts": 1},
                                                    "$set": {"attempt_started": now, "shown": False, "ad_seen": False}})
    return _reply(ok=True, ymid=s["_id"], n=s["attempts"] + 1)


async def api_shown(request):
    """The SDK promise resolved (ad closed). Real confirmation = Monetag postback (if enabled)."""
    body, s = await _auth(request)
    if _closed(s):
        return _reply(state="closed")
    if s["outcome_n"] >= s["attempts"]:
        return _reply(state="no_attempt")
    elapsed = time.time() - s["attempt_started"]
    r = await db.ads_col.update_one({"_id": s["_id"], "outcome_n": s["outcome_n"]},
                                    {"$set": {"outcome_n": s["attempts"],
                                              "shown": elapsed >= MIN_AD_SECONDS}})
    if not r.modified_count:
        return _reply(state="no_attempt")
    if elapsed < MIN_AD_SECONDS:
        return _reply(state="too_fast")
    fresh = await db.ads_col.find_one({"_id": s["_id"]})
    return _reply(state="ready" if _verified(fresh) else "verifying")


async def api_status(request):
    """wait=1 -> hold the request open (up to ~6s) and answer the instant the postback confirms the ad."""
    body, s = await _auth(request)
    if _closed(s):
        return _reply(state="closed")
    if _verified(s):
        return _reply(state="ready")
    if not body.get("wait"):
        return _reply(state="verifying")
    ev = _seen.setdefault(s["_id"], asyncio.Event())
    try:
        for _ in range(4):                                    # DB re-check every 1.5s also covers a postback on another instance
            fresh = await db.ads_col.find_one({"_id": s["_id"]})
            if not fresh or _closed(fresh):
                return _reply(state="closed")
            if _verified(fresh):
                return _reply(state="ready")
            try:
                await asyncio.wait_for(ev.wait(), 1.5)
            except asyncio.TimeoutError:
                pass
            ev.clear()
        return _reply(state="verifying")
    finally:
        _seen.pop(s["_id"], None)


async def api_fail(request):
    """The SDK could not show an ad. Only when the no-fill limit is reached can the user get files without an ad
    (and only if the panel allows it)."""
    body, s = await _auth(request)
    if _closed(s):
        return _reply(state="closed")
    if s["outcome_n"] >= s["attempts"]:
        return _reply(state="no_attempt")
    reason = str(body.get("reason", "")).strip().lower()[:60]
    strict = bool(S.get("ads_block_adblock"))
    await db.ads_col.update_one({"_id": s["_id"], "outcome_n": s["outcome_n"]},
                                {"$set": {"outcome_n": s["attempts"]}})

    if reason == "sdk_blocked" and strict:                  # the SDK host is unreachable -> blocked by DNS / blocker
        await bump("blocked", s.get("bk"))
        return _reply(state="blocked")                      # no ad, no files

    if reason != "sdk_blocked" and reason not in NOFILL:    # user closed / skipped the ad -> not a no-fill
        return _reply(state="retry", fails=s["fails"])

    fails = s["fails"] + 1
    await db.ads_col.update_one({"_id": s["_id"]}, {"$set": {"fails": fails}})
    tries = int(S.get("ads_tries") or 3)
    if fails < tries:                                       # not enough tries yet
        return _reply(state="retry", fails=fails)

    # ---- fallback decision (all checked on the server)
    if not S.get("ads_nofill_free"):
        return _reply(state="no_fallback")                  # strict mode: no ad = no files, never
    if strict and not _clean_probe(s):
        return _reply(state="blocked")
    if await _fallback_used(s["uid"]) >= FALLBACK_DAILY:
        return _reply(state="no_fallback")
    await _fallback_inc(s["uid"])
    await db.ads_col.update_one({"_id": s["_id"]}, {"$set": {"fallback": True}})
    return _reply(state="ready", fallback=True)


async def _fallback_used(uid: int) -> int:
    d = await db.usage_col.find_one({"_id": f"fb:{uid}:{db._today()}"}, {"used": 1})
    return (d or {}).get("used", 0)


async def _fallback_inc(uid: int):
    await db.usage_col.update_one(
        {"_id": f"fb:{uid}:{db._today()}"},
        {"$inc": {"used": 1}, "$set": {"expire_at": db._next_midnight() + dt.timedelta(days=1)}},
        upsert=True)


async def api_claim(request):
    body, s = await _auth(request)
    if s["status"] == "done":
        return _reply(ok=True, state="done")
    if _closed(s):
        return _reply(ok=False, state="closed")
    if not _verified(s):
        return _reply(ok=False, state="not_verified")
    bk = s.get("bk")
    bot = _bot_of(bk, request.app["bot"])
    if bot is None:                                         # the channel bot was stopped meanwhile: nobody could deliver
        return _reply(ok=False, state="closed")
    need, done_n = int(s.get("need", 1)), int(s.get("done_n", 0))
    if not s.get("fallback") and done_n + 1 < need:        # more ads to watch: reset the session for the next one
        nxt = await db.ads_col.find_one_and_update(
            {"_id": s["_id"], "status": "open", "done_n": done_n},
            {"$set": {"attempts": 0, "fails": 0, "outcome_n": 0, "attempt_started": 0.0, "ad_seen": False,
                      "shown": False, "exp": time.time() + SESSION_TTL,
                      "expire_at": _utcnow() + dt.timedelta(seconds=SESSION_TTL + 600)},
             "$inc": {"done_n": 1}})
        if nxt:
            await bump("verified", bk)
        return _reply(ok=True, state="next", done=done_n + 1, need=need)
    taken = await db.ads_col.find_one_and_update({"_id": s["_id"], "status": "open"},
                                                 {"$set": {"status": "done", "done_at": time.time()}})
    if not taken:                                           # lost a race with a second claim: files go out once
        return _reply(ok=True, state="done")
    await bump("fallback" if s.get("fallback") else "verified", bk)
    task = asyncio.create_task(_deliver_after_ad(bot, s))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return _reply(ok=True, state="done")


async def _deliver_after_ad(bot, s):
    """Runs with the bot that showed the gate - the user talks to THAT bot, so the files must come from it."""
    from handlers import start  # lazy: handlers.start imports this module
    if s.get("msg_id"):
        try:
            await bot.delete_message(s["uid"], s["msg_id"])
        except TelegramError:
            pass
    link = await db.get_link(s["token"])
    if not link:
        await call(bot.send_message, s["uid"], "❌ <b>INVALID LINK</b>\n\nTHIS LINK IS WRONG OR REVOKED.")
        return
    try:
        await start.deliver(bot, s["uid"], link)
    except Exception:
        log.exception("Delivery after ad failed")


# ------------------------------------------------------------------ Monetag postback (server to server)
def _price(raw) -> float:
    """estimated_price from the postback (USD). Anything odd counts as 0."""
    try:
        v = float(str(raw or "").strip())
    except ValueError:
        return 0.0
    return v if math.isfinite(v) and 0 < v < 1000 else 0.0


DUP_WINDOW = 30   # seconds: an identical postback inside this window is a retry, not a new ad (an ad takes > MIN_AD_SECONDS)


async def _is_duplicate(q) -> bool:
    key = hashlib.sha1("|".join(q.get(k, "") for k in (
        "secret", "ymid", "zone_id", "sub_zone_id", "event_type", "reward_event_type", "telegram_id", "estimated_price"
    )).encode()).hexdigest()
    now = time.time()
    try:
        old = await db.pb_col.find_one_and_update(
            {"_id": key}, {"$set": {"t": now, "expire_at": dt.datetime.utcfromtimestamp(now + 300)}},
            upsert=True)                                   # returns the previous doc (None if new)
    except Exception:
        return False
    return bool(old) and now - (old.get("t") or 0) < DUP_WINDOW


async def _secret_owner(sec: str):
    """Whose postback secret is this? "main", a channel id (channel bot) or None (unknown secret)."""
    if not sec or len(sec) > 100:
        return None
    main = S.get("ads_secret") or ""
    if main and hmac.compare_digest(sec.encode(), main.encode()):
        return "main"
    return await db.ap_by_bot_secret(sec)


async def postback(request):
    q = request.query
    owner = await _secret_owner(q.get("secret", ""))
    if owner is None:
        raise web.HTTPForbidden(text="bad secret")
    sid = q.get("ymid", "")[:64]
    now = time.time()
    if owner == "main":
        if now - (S.get("ads_last_postback") or 0) > 60:
            await S.set("ads_last_postback", now)
    elif now - _pb_seen_at.get(owner, 0) > 60:
        _pb_seen_at[owner] = now
        await db.ap_set_bot(owner, last_pb=now)
    key = chanbots.MAIN if owner == "main" else owner       # the bot this postback belongs to (its own numbers)
    ev_type = q.get("event_type")
    if ev_type in ("impression", "click"):                 # Analytics: ads shown, clicks and Monetag's estimated revenue
        if await _is_duplicate(q):                         # Monetag retries / double-sends -> count once
            return web.Response(text="ok")
        inc = {"imp" if ev_type == "impression" else "clk": 1}
        price = _price(q.get("estimated_price"))
        if price and ev_type == "impression":              # revenue only on the impression, never again on its click
            inc["rev"] = price
        if ev_type == "impression" and q.get("reward_event_type") == "valued":
            inc["valued"] = 1
        await db.earn_inc(**inc)                           # all bots together, UTC day, like Monetag
        await db.bot_stat_inc(key, **inc)                  # this bot alone
    if q.get("event_type") in ("impression", "click") and re.fullmatch(r"[0-9a-f]{24}", sid):
        s = await db.ads_col.find_one({"_id": sid})
        tid = q.get("telegram_id", "")
        # a postback only confirms sessions of ITS OWN zone owner (a channel's secret can never unlock a main-zone session)
        if s and s.get("zk", "main") == owner and (not tid or tid == str(s["uid"])):
            await db.ads_col.update_one(
                {"_id": sid, "status": "open"},
                {"$set": {"ad_seen": True, "ad_value": q.get("reward_event_type", "")[:20],
                          "ad_seen_at": time.time()}})
            ev = _seen.get(sid)
            if ev:
                ev.set()                                   # wake the Mini App's waiting status call right now
    return web.Response(text="ok")   # always 2xx for a valid secret so Monetag doesn't keep retrying


async def page(request):
    sid = request.query.get("s", "")[:64]
    s = await db.ads_col.find_one({"_id": sid}, {"zone": 1, "sdk": 1, "pv": 1}) if sid else None
    boot = {**_cfg_of(s or {}), "support": SUP.url() or ""}   # zone / SDK of the bot that sent this button (baked in: no init round trip)
    return web.Response(text=PAGE.replace("__BOOT__", json.dumps(boot).replace("</", "<\\/")),
                        content_type="text/html", charset="utf-8", headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"})


GUIDE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "guide")
GUIDE_FILES = {"step1-settings.png", "step2-search.png", "step3-provider.png", "step4-off.png"}


async def guide_image(request):
    """Private-DNS how-to screenshots shown on the 'Ad blocker detected' screen. Served as-is (original, uncompressed)."""
    name = request.match_info["name"]
    path = os.path.join(GUIDE_DIR, name)
    if name not in GUIDE_FILES or not os.path.isfile(path):
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Content-Type": "image/png", "Cache-Control": "public, max-age=86400",
                                           "X-Content-Type-Options": "nosniff"})


def setup_routes(app: web.Application):
    app.router.add_get("/ad", page)
    app.router.add_get("/assets/guide/{name}", guide_image)
    app.router.add_post("/api/ad/init", api_init)
    app.router.add_post("/api/ad/probe", api_probe)
    app.router.add_post("/api/ad/attempt", api_attempt)
    app.router.add_post("/api/ad/shown", api_shown)
    app.router.add_post("/api/ad/status", api_status)
    app.router.add_post("/api/ad/fail", api_fail)
    app.router.add_post("/api/ad/claim", api_claim)
    app.router.add_get("/monetag/postback", postback)
