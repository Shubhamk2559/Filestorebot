"""
utils/ads.py - Rewarded-ad gate (Monetag + TADS.me + Adsun.io + Adexium), shown as a Telegram Mini App. ONE ZONE / WIDGET / BLOCK PER BOT.

Four ad networks (each has its OWN page in Panel -> Monetization -> Ads, its own secret and its own numbers)
  * monetag  SDK + server postback (GET /monetag/postback)          - verified by the postback
  * tads     fullscreen REWARDED widget + webhook (/tads/webhook)   - verified by the webhook (no zone: widget id)
  * adsun    https://api.adsun.io/sdk.js REWARD block + Reward URL (GET|POST /adsun/reward) - verified by that callback
  * adexium  https://cdn.tgads.space/assets/js/adexium-widget.min.js, requestRewardedAd() + `adPlaybackCompleted` event
             (Adexium has NO server callback for a rewarded view: it is confirmed by the Mini App report, timed on OUR server)
  Per-ad rotation: pick_network() gives the first ad of the day by panel weight, every next ad of that user the NEXT network
  in the fixed cycle Monetag -> TADS -> Adsun -> Adexium -> Monetag (also inside a multi-ad link). Networks that are OFF / have no id are
  skipped; only one network configured = that one. No-fill on one network = automatic switch to the next one that was not
  tried yet inside the same session. All networks no-fill = the old no-fill fallback (FALLBACK_DAILY).
  Per-user daily AD CAP (all networks together) and a minimum gap between two ad gates (Panel -> Monetization -> Ads).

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
import random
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
from utils.ui import head, hl

log = logging.getLogger(__name__)

SESSION_TTL = 30 * 60        # seconds a gate stays valid
INIT_DATA_MAX_AGE = 2 * 3600  # Telegram initData freshness
MAX_ATTEMPTS = 4             # ad attempts per session (user closing ads early and a network switch also count; 3 networks + 1 retry)
MIN_AD_SECONDS = 4           # an ad that "finished" faster than this did not really play
ATTEMPT_GAP = 1              # minimum seconds between two attempts
FALLBACK_DAILY = 3           # max no-fill fallbacks per user per day
NOFILL = {"empty feed", "timeout", "network error", "ad is not ready", "failed to open pop",
          "failed to verify the ad show", "empty zone id",
          "ads_not_found"}           # TADS onAdsNotFound / "No ads to show" / Adsun onBannerNotFound, onNonStopShow, onTooLongSession, onError / Adexium noAdFound
NETS = ("monetag", "tads", "adsun", "adexium")     # fixed rotation order
TADS_JS = "https://w.tads.me/widget.js"
ADSUN_JS = "https://api.adsun.io/sdk.js"
ADEXIUM_JS = "https://cdn.tgads.space/assets/js/adexium-widget.min.js"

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


def _widget_ok(w) -> str:
    """A TADS widget id as the dashboard shows it (digits, or a short key). '' = not set / invalid."""
    w = str(w or "").strip()
    return w if re.fullmatch(r"[A-Za-z0-9_-]{1,40}", w) else ""


def _block_ok(b) -> str:
    """An Adsun block id as the panel shows it (digits, e.g. 50001). '' = not set / invalid."""
    b = str(b or "").strip()
    return b if re.fullmatch(r"[A-Za-z0-9_-]{1,40}", b) else ""


def _wid_ok(w) -> str:
    """An Adexium Placement ID (WID) as the publisher cabinet shows it (UUID-like). '' = not set / invalid."""
    w = str(w or "").strip()
    return w if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", w) else ""


def zone() -> str:
    """The MAIN bot's Monetag zone id ('' = not set)."""
    return _zone_ok(S.get("ads_zone"))


def tads_widget() -> str:
    """The MAIN TADS widget id ('' = not set)."""
    return _widget_ok(S.get("tads_widget"))


def adsun_block() -> str:
    """The MAIN Adsun REWARD block id ('' = not set)."""
    return _block_ok(S.get("adsun_block"))


def adexium_wid() -> str:
    """The MAIN Adexium Placement ID / WID ('' = not set)."""
    return _wid_ok(S.get("adexium_widget"))


def _int(v, default: int, lo: int = 0, hi: int = 100000) -> int:
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def daily_cap() -> int:
    """Ads per user per day, both networks together (0 = off)."""
    return _int(S.get("ads_daily_cap"), 5)


def min_gap() -> int:
    """Minutes between two ad gates of one user (0 = off)."""
    return _int(S.get("ads_min_gap"), 10, hi=1440)


def weights() -> dict:
    """Panel weights of the FIRST ad of the day (relative numbers, default 50 / 50 / 50 = a third each)."""
    return {"monetag": _int(S.get("ads_w_monetag"), 50, hi=100), "tads": _int(S.get("ads_w_tads"), 50, hi=100),
            "adsun": _int(S.get("ads_w_adsun"), 50, hi=100),
            "adexium": _int(S.get("ads_w_adexium"), 50, hi=100)}


def sdk_url() -> str:
    return _sdk_ok(S.get("ads_sdk_url")) or "https://libtl.com/sdk.js"


async def resolve(chan=None) -> dict:
    """Which zone / widget / block serves the bot of channel `chan` (None = main bot)?
    -> {"zone", "sdk", "tads" (widget id), "adsun" (block id), "adexium" (WID), "nets" (usable networks, in fixed order), "zk" (whose zone /
    postback: "main" or the channel id), "pv" (Monetag server verification required)}.
    A channel bot with its OWN zone / widget / block uses it; without one it uses the main one (and the main postback / webhook).
    "nets" only holds networks that are switched ON in the panel AND have a zone / widget / block id."""
    z, sdk, zk, pv, w, ab, ax = zone(), sdk_url(), "main", bool(S.get("ads_postback")), tads_widget(), adsun_block(), adexium_wid()
    if chan is not None:
        b = db.chan_bot(await db.ap_get_channel(chan))
        if _zone_ok(b.get("zone")):
            z, sdk, zk, pv = _zone_ok(b.get("zone")), _sdk_ok(b.get("sdk")) or sdk_url(), chan, b.get("verify", True) is not False
        w = _widget_ok(b.get("tads")) or w
        ab = _block_ok(b.get("adsun")) or ab
        ax = _wid_ok(b.get("adexium")) or ax
    nets = []
    if z and S.get("monetag_enabled") is not False:
        nets.append("monetag")
    if w and S.get("tads_enabled") is not False:
        nets.append("tads")
    if ab and S.get("adsun_enabled") is not False:
        nets.append("adsun")
    if ax and S.get("adexium_enabled") is not False:
        nets.append("adexium")
    return {"zone": z, "sdk": sdk, "tads": w, "adsun": ab, "adexium": ax, "nets": nets, "zk": zk, "pv": pv}


def mini_app_ready() -> bool:
    return config.BASE_URL.startswith("https://")


async def ensure_secret() -> str:
    sec = S.get("ads_secret")
    if not sec:
        sec = secrets.token_urlsafe(18)
        await S.set("ads_secret", sec)
    return sec


async def ensure_tads_secret() -> str:
    sec = S.get("tads_secret")
    if not sec:
        sec = secrets.token_urlsafe(18)
        await S.set("tads_secret", sec)
    return sec


async def ensure_adsun_secret() -> str:
    sec = S.get("adsun_secret")
    if not sec:
        sec = secrets.token_urlsafe(18)
        await S.set("adsun_secret", sec)
    return sec


async def adsun_reward_url() -> str:
    """The Reward URL to paste in Adsun (Publisher -> Platforms -> your Mini App -> block -> Reward URL).
    [userId] / [blockId] / [timestamp] are Adsun's own placeholders, Adsun fills them in on every call."""
    return f"{config.BASE_URL}/adsun/reward?userid=[userId]&block=[blockId]&ts=[timestamp]&secret={await ensure_adsun_secret()}"


async def tads_webhook_url() -> str:
    """The Webhook URL to paste in TADS (Publisher -> Widgets -> widget -> Webhook URL)."""
    return f"{config.BASE_URL}/tads/webhook?secret={await ensure_tads_secret()}"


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


NET_FIELDS = {"monetag": ("imp", "clk", "rev"), "tads": ("t_imp", "t_clk", "t_rev"), "adsun": ("a_imp", "a_clk", "a_rev"),
              "adexium": ("x_imp", "x_clk", "x_rev")}


async def net_totals(net: str) -> dict:
    """Earning numbers of ONE network (UTC days, like the dashboards): {"today", "d30", "all"} -> {"imp", "clk", "rev"}.
    Monetag = imp / clk / rev, TADS = t_*, Adsun = a_*, Adexium = x_* (all bots together). Never raises."""
    fi, fc, fr = NET_FIELDS[net]
    out = {k: {"imp": 0, "clk": 0, "rev": 0.0} for k in ("today", "d30", "all")}
    try:
        now = dt.datetime.now(dt.timezone.utc).date()
        t0, t30 = str(now), str(now - dt.timedelta(days=29))
        async for d in db.earn_col.find({}):
            day = str(d.get("_id"))
            for key, ok in (("today", day == t0), ("d30", day >= t30), ("all", True)):
                if ok:
                    out[key]["imp"] += int(d.get(fi, 0) or 0)
                    out[key]["clk"] += int(d.get(fc, 0) or 0)
                    out[key]["rev"] += float(d.get(fr, 0) or 0)
    except Exception:
        log.exception("net_totals failed")
    return out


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


# ------------------------------------------------------------------ rotation / daily cap / gap (all in MongoDB: safe with many workers)
def _keep_until() -> dt.datetime:
    return db._next_midnight() + dt.timedelta(days=1)        # TTL index (expire_at) cleans the counters up


async def ads_today(uid: int) -> int:
    """Verified ads this user watched today (both networks together; no-fill fallbacks are not counted)."""
    d = await db.usage_col.find_one({"_id": f"ad:{uid}:{db._today()}"}, {"used": 1})
    return int((d or {}).get("used", 0))


async def last_ad(uid: int) -> dict:
    """{"net", "t"} of the last verified ad of this user TODAY ({} = none yet today)."""
    d = await db.usage_col.find_one({"_id": f"lastnet:{uid}"}) or {}
    return d if d.get("day") == db._today() else {}


async def count_ad(uid: int, net: str):
    """One REAL (verified) ad is done: +1 on today's counter, remember its network and time. Atomic ($inc / $set + upsert)."""
    day, exp = db._today(), _keep_until()
    await db.usage_col.update_one({"_id": f"ad:{uid}:{day}"}, {"$inc": {"used": 1}, "$set": {"expire_at": exp}}, upsert=True)
    await db.usage_col.update_one({"_id": f"lastnet:{uid}"},
                                  {"$set": {"net": net, "day": day, "t": time.time(), "expire_at": exp}}, upsert=True)


def other_net(nets, cur: str) -> str:
    """The network that comes after `cur` in the fixed cycle Monetag -> TADS -> Adsun -> Adexium -> Monetag, skipping networks that are
    not usable. With two networks that is simply "the other one". One network only = that one. `cur` unknown = the first."""
    order = [n for n in NETS if n in (nets or [])] + [n for n in (nets or []) if n not in NETS]
    if not order:
        return cur or ""
    if cur not in order:
        return order[0]
    return order[(order.index(cur) + 1) % len(order)]


next_net = other_net      # clearer name for the 3-network cycle


async def pick_network(uid: int, bk=None, nets=None) -> str:
    """Network of the NEXT ad of this user: always the NEXT one in the cycle after his last ad today (Monetag -> TADS -> Adsun -> Adexium);
    the first ad of the day is picked at random by the panel weights. Only one network usable = that one. "" = none."""
    if nets is None:
        nets = (await resolve(bk))["nets"]
    if not nets:
        return ""
    if len(nets) == 1:
        return nets[0]
    last = (await last_ad(uid)).get("net")
    if last in nets:
        return other_net(nets, last)
    w = weights()
    ws = [w.get(n, 0) for n in nets]
    return random.choices(nets, weights=ws)[0] if sum(ws) > 0 else random.choice(nets)


async def gate(bot, chat_id: int, link: dict, web: bool = False):
    """Send the 'watch ad' Mini App button FROM THE BOT THE USER IS TALKING TO (main bot or the channel's own bot).
    True = gate sent (don't deliver yet), False = deliver right away.
    web=True (user is ALREADY inside the Mini App, utils/player_home.py): nothing is sent to the chat. Returns
    None = no ad needed (deliver right away) | {"state": "msg", "title", "text"} (ad limit / wait) | {"state": "ad", "sid"}."""
    if not S.get("ads_enabled"):
        return None if web else False
    if await premium.is_active(chat_id):
        return None if web else False                    # Premium members never see an ad
    need = await db.link_ads(link)                       # channel-wise (live): how many ads (0 = none)
    if need <= 0:
        return None if web else False
    if web:
        return await _gate_web(bot, chat_id, link, need)
    admin = is_admin(chat_id)
    if admin and not S.get("ads_admin_test"):
        return False   # admins skip ads (turn on "Test as admin" in Panel -> Ads to see the gate yourself)
    bk = chanbots.runtime.chan_of(bot)                   # None = main bot
    cfg = await resolve(bk)
    if not cfg["nets"] or not mini_app_ready():
        who = "THE MAIN BOT" if bk is None else f"THE BOT OF CHANNEL <code>{bk}</code>"
        await notify_owner(bot, f"ads_cfg:{bk}",
                           "⚠️ <b>ADS NOT CONFIGURED</b>\n\n"
                           f"{f'NO AD NETWORK IS ON FOR {who} (MONETAG ZONE ID / TADS WIDGET ID / ADSUN BLOCK ID / ADEXIUM WID)' if not cfg['nets'] else 'BASE_URL IS NOT A PUBLIC HTTPS URL'}.\n"
                           "FILES GO OUT WITHOUT ADS UNTIL YOU FIX IT IN PANEL ▸ MONETIZATION ▸ ADS.", every=300)
        return False

    # ---- per-user daily ad cap (both networks together) and the minimum gap between two ad gates. Admins testing ads are exempt.
    if not admin:
        cap, gap = daily_cap(), min_gap()
        if cap > 0 and await ads_today(chat_id) + need > cap:
            await _limit_msg(bot, chat_id, "Ad Limit Reached", "YOU HAVE REACHED TODAY'S AD LIMIT.",
                             "COME BACK TOMORROW" + (" OR GO 💎 PREMIUM FOR NO ADS." if premium.ready() else "."))
            return True
        if gap > 0:
            wait = (await last_ad(chat_id)).get("t", 0) + gap * 60 - time.time()
            if wait > 0:
                await _limit_msg(bot, chat_id, "Please Wait", f"NEXT AD IN <b>{int(wait // 60) + 1}</b> MIN.",
                                 "TRY THIS LINK AGAIN THEN" + (" OR GO 💎 PREMIUM FOR NO ADS." if premium.ready() else "."))
                return True

    # one open gate per user: close the previous one (with the bot that sent it)
    async for old in db.ads_col.find({"uid": chat_id, "status": "open"}, {"msg_id": 1, "bk": 1}):
        ob = _bot_of(old.get("bk"), bot)
        if old.get("msg_id") and ob is not None:
            try:
                await ob.delete_message(chat_id, old["msg_id"])
            except TelegramError:
                pass
    await db.ads_col.update_many({"uid": chat_id, "status": "open"}, {"$set": {"status": "expired"}})

    net = await pick_network(chat_id, bk, cfg["nets"])   # THIS ad's network: other than the last one (first of the day: by weight)
    sid = secrets.token_hex(12)
    now = time.time()
    await db.ads_col.insert_one({
        "_id": sid, "uid": chat_id, "token": link["_id"], "status": "open", "created": now,
        "exp": now + SESSION_TTL, "expire_at": _utcnow() + dt.timedelta(seconds=SESSION_TTL + 600),
        "need": need, "done_n": 0,
        "attempts": 0, "fails": 0, "outcome_n": 0, "attempt_started": 0.0,
        "ad_seen": False, "shown": False, "fallback": False, "blocked": None, "probe_at": 0.0,
        "bk": bk, "zk": cfg["zk"], "zone": cfg["zone"], "sdk": cfg["sdk"], "pv": cfg["pv"],   # which bot / whose zone / how it is verified
        "net": net, "nets": cfg["nets"], "tads": cfg["tads"], "adsun": cfg["adsun"], "adexium": cfg["adexium"], "switches": 0, "nf_nets": [],   # which network shows THIS ad
    })
    try:
        msg = await call(
            bot.send_message, chat_id,
            f"🎬 <b>WATCH {'AN AD' if need == 1 else f'{need} ADS'} TO UNLOCK</b>\n\n"
            "TAP THE BUTTON AND WATCH TILL THE END. YOUR FILES ARRIVE HERE.\n"
            "⚠️ TURN OFF ANY <b>AD BLOCKER / PRIVATE DNS</b> FIRST."
            + ("\n\n💎 OR GO <b>PREMIUM</b>: NO ADS, FILES ARRIVE AT ONCE." if premium.ready() else ""),
            reply_markup=M([[B("🎬 WATCH AD & GET FILES", url=f"{config.MINIAPP_LINK}?startapp={sid}")
                             if (config.MINIAPP_LINK and bk is None) else
                             B("🎬 WATCH AD & GET FILES", web_app=WebAppInfo(url=f"{config.BASE_URL}/ad?s={sid}"))]]
                           + premium.row() + SUP.row(link["_id"])),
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


async def _gate_web(bot, chat_id: int, link: dict, need: int):
    """gate() for a user who is ALREADY inside the Mini App: same checks and the same one-time session, but the 'watch ad' step
    happens on the next screen of the Mini App (no chat message). The files are still delivered into the bot chat after the ad."""
    admin = is_admin(chat_id)
    if admin and not S.get("ads_admin_test"):
        return None
    bk = chanbots.runtime.chan_of(bot)                   # always None (main bot) here
    cfg = await resolve(bk)
    if not cfg["nets"] or not mini_app_ready():
        await notify_owner(bot, f"ads_cfg:{bk}",
                           "⚠️ <b>ADS NOT CONFIGURED</b>\n\n"
                           f"{'NO AD NETWORK IS ON' if not cfg['nets'] else 'BASE_URL IS NOT A PUBLIC HTTPS URL'}.\n"
                           "FILES GO OUT WITHOUT ADS UNTIL YOU FIX IT IN PANEL ▸ MONETIZATION ▸ ADS.", every=300)
        return None
    if not admin:
        cap, gap = daily_cap(), min_gap()
        if cap > 0 and await ads_today(chat_id) + need > cap:
            return {"state": "msg", "title": "Ad limit reached",
                    "text": "You have reached today's ad limit. Come back tomorrow" + (" or go Premium for no ads." if premium.ready() else ".")}
        if gap > 0:
            wait = (await last_ad(chat_id)).get("t", 0) + gap * 60 - time.time()
            if wait > 0:
                return {"state": "msg", "title": "Please wait",
                        "text": f"Next ad in {int(wait // 60) + 1} min. Open this link again then."}
    async for old in db.ads_col.find({"uid": chat_id, "status": "open"}, {"msg_id": 1, "bk": 1}):   # one open gate per user
        ob = _bot_of(old.get("bk"), bot)
        if old.get("msg_id") and ob is not None:
            try:
                await ob.delete_message(chat_id, old["msg_id"])
            except TelegramError:
                pass
    await db.ads_col.update_many({"uid": chat_id, "status": "open"}, {"$set": {"status": "expired"}})
    net = await pick_network(chat_id, bk, cfg["nets"])
    sid = secrets.token_hex(12)
    now = time.time()
    await db.ads_col.insert_one({
        "_id": sid, "uid": chat_id, "token": link["_id"], "status": "open", "created": now, "mini": True,
        "exp": now + SESSION_TTL, "expire_at": _utcnow() + dt.timedelta(seconds=SESSION_TTL + 600),
        "need": need, "done_n": 0,
        "attempts": 0, "fails": 0, "outcome_n": 0, "attempt_started": 0.0,
        "ad_seen": False, "shown": False, "fallback": False, "blocked": None, "probe_at": 0.0,
        "bk": bk, "zk": cfg["zk"], "zone": cfg["zone"], "sdk": cfg["sdk"], "pv": cfg["pv"],
        "net": net, "nets": cfg["nets"], "tads": cfg["tads"], "adsun": cfg["adsun"], "adexium": cfg["adexium"], "switches": 0, "nf_nets": [],
    })
    await db.stat_inc(gates=1)
    await db.bot_stat_inc(chanbots.MAIN if bk is None else bk, gates=1)
    return {"state": "ad", "sid": sid}


async def _limit_msg(bot, chat_id: int, title: str, line1: str, line2: str):
    """'Daily ad limit' / 'wait for the next ad' message (with the Premium button when Premium is on sale). Never raises."""
    row = premium.row()
    try:
        await call(bot.send_message, chat_id, head("🚫", title, line1 + "\n" + hl(line2)), parse_mode=ParseMode.HTML,
                   reply_markup=M(row) if row else None)
    except TelegramError as e:
        log.warning("Ad limit message not sent: %s", e)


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
    if s.get("net") == "adexium":
        return True                                                # Adexium has no server callback: `shown` (timed on the server) is the proof
    if s.get("net") in ("tads", "adsun"):
        return bool(s.get("ad_seen"))                              # TADS / Adsun: only their webhook / Reward URL can confirm the ad (never the client)
    need_pb = s["pv"] if "pv" in s else S.get("ads_postback")     # server verification of THIS session's zone
    return bool(s.get("ad_seen")) if need_pb else True


def _net_id(s, net: str) -> str:
    """The zone / widget / block id of network `net` in this session ('' = that network is not set for this session)."""
    return (s.get("tads") if net == "tads" else s.get("adsun") if net == "adsun"
            else s.get("adexium") if net == "adexium" else s.get("zone")) or ""


def _cfg_of(s) -> dict:
    """What the Mini App needs, taken from the session (the zone of the bot that sent the button)."""
    return {"zone": s.get("zone") or "", "sdk": s.get("sdk") or sdk_url(), "tries": int(S.get("ads_tries") or 3),
            "strict": bool(S.get("ads_block_adblock")), "postback": bool(s.get("pv", S.get("ads_postback"))),
            "probes": PROBES,
            "net": s.get("net") or "monetag", "widget": s.get("tads") or "", "tads_js": TADS_JS,   # network of the CURRENT ad
            "block": s.get("adsun") or "", "adsun_js": ADSUN_JS,
            "wid": s.get("adexium") or "", "adexium_js": ADEXIUM_JS}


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
    net = s.get("net") or "monetag"
    if not _net_id(s, net):
        return _reply(ok=False, state="closed")
    await db.ads_col.update_one({"_id": s["_id"]}, {"$inc": {"attempts": 1},
                                                    "$set": {"attempt_started": now, "shown": False, "ad_seen": False}})
    return _reply(ok=True, ymid=s["_id"], n=s["attempts"] + 1, **_cfg_of(s))     # the page follows the server's current network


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
    if s.get("net") == "adexium":                           # no Adexium callback exists: count the watched ad here (once per attempt)
        key = chanbots.MAIN if s.get("bk") is None else s["bk"]
        await db.earn_inc(x_imp=1)
        await db.bot_stat_inc(key, x_imp=1)
        if time.time() - (S.get("adexium_last_event") or 0) > 60:
            await S.set("adexium_last_event", time.time())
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
    """The SDK could not show an ad. No-fill on one network -> automatic switch to the next network that was not tried yet (same
    session, the user sees no error). Only when EVERY network had no fill can the user get files without an ad (and only if the
    panel allows it)."""
    body, s = await _auth(request)
    if _closed(s):
        return _reply(state="closed")
    if s["outcome_n"] >= s["attempts"]:
        return _reply(state="no_attempt")
    reason = str(body.get("reason", "")).strip().lower()[:60]
    strict = bool(S.get("ads_block_adblock"))
    net = s.get("net") or "monetag"
    r = await db.ads_col.update_one({"_id": s["_id"], "outcome_n": s["outcome_n"]},
                                    {"$set": {"outcome_n": s["attempts"]}})
    if not r.modified_count:                                # the same outcome was reported twice: count it once
        return _reply(state="no_attempt")

    if reason == "sdk_blocked" and strict:                  # the SDK host is unreachable -> blocked by DNS / blocker
        await bump("blocked", s.get("bk"))
        return _reply(state="blocked")                      # no ad, no files

    if reason != "sdk_blocked" and reason not in NOFILL:    # user closed / skipped the ad -> not a no-fill
        return _reply(state="retry", fails=s["fails"])

    fails = s["fails"] + 1
    nf = list(s.get("nf_nets") or [])
    if net not in nf:
        nf.append(net)
    avail = list(s.get("nets") or [net])
    other = next((n for n in (other_net(avail, net), *avail) if n not in nf), None)   # next in the cycle first
    await db.ads_col.update_one({"_id": s["_id"]}, {"$set": {"fails": fails, "nf_nets": nf}})

    if other:                                               # no fill here -> try the next untried network (counts as an attempt)
        sw = await db.ads_col.update_one({"_id": s["_id"], "status": "open", "net": net},
                                         {"$set": {"net": other}, "$inc": {"switches": 1}})
        if not sw.modified_count:                           # another call switched it already
            return _reply(state="retry", fails=fails)
        await bump("switched", s.get("bk"))
        return _reply(state="switch", fails=fails, **_cfg_of({**s, "net": other}))
    both = len(avail) > 1                                   # every network had no fill in this session
    if not both and fails < min(int(S.get("ads_tries") or 3), MAX_ATTEMPTS):    # one network only: not enough tries yet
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
    net = s.get("net") or "monetag"
    if not s.get("fallback") and done_n + 1 < need:        # more ads to watch: reset the session for the next one
        nxt_net = other_net(s.get("nets") or [net], net)   # EVERY ad of a multi-ad link comes from the NEXT network in the cycle
        nxt = await db.ads_col.find_one_and_update(
            {"_id": s["_id"], "status": "open", "done_n": done_n},
            {"$set": {"attempts": 0, "fails": 0, "outcome_n": 0, "attempt_started": 0.0, "ad_seen": False,
                      "shown": False, "net": nxt_net, "nf_nets": [], "switches": 0, "exp": time.time() + SESSION_TTL,
                      "expire_at": _utcnow() + dt.timedelta(seconds=SESSION_TTL + 600)},
             "$inc": {"done_n": 1}})
        if nxt:
            await bump("verified", bk)
            await count_ad(s["uid"], net)                  # a real ad was watched: daily cap counter + last network
        return _reply(ok=True, state="next", done=done_n + 1, need=need, **_cfg_of({**s, "net": nxt_net}))
    taken = await db.ads_col.find_one_and_update({"_id": s["_id"], "status": "open"},
                                                 {"$set": {"status": "done", "done_at": time.time()}})
    if not taken:                                           # lost a race with a second claim: files go out once
        return _reply(ok=True, state="done")
    await bump("fallback" if s.get("fallback") else "verified", bk)
    if not s.get("fallback"):
        await count_ad(s["uid"], net)                      # no-fill fallbacks are not counted as ads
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


DUP_KEYS = ("secret", "ymid", "zone_id", "sub_zone_id", "event_type", "reward_event_type", "telegram_id", "estimated_price")


async def _is_duplicate(q, keys=DUP_KEYS) -> bool:
    key = hashlib.sha1("|".join(str(q.get(k, "")) for k in keys).encode()).hexdigest()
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


# ------------------------------------------------------------------ TADS webhook (server to server)
TADS_PRICE_KEYS = ("price", "revenue", "payout", "estimated_price")   # TADS may not send money at all -> revenue stays "n/a"


def _flat(d: dict) -> dict:
    """Webhook fields as strings; one level of nested objects is flattened ({"data": {"telegram_id": 1}} -> telegram_id)."""
    out = {}
    for k, v in (d or {}).items():
        if isinstance(v, dict):
            for k2, v2 in v.items():
                if isinstance(v2, (str, int, float)) and not isinstance(v2, bool):
                    out.setdefault(str(k2), str(v2))
        elif isinstance(v, (str, int, float)) and not isinstance(v, bool):
            out[str(k)] = str(v)
    return out


async def _tads_fields(request) -> dict:
    data = _flat(dict(request.query))
    if request.method == "POST":
        body = None
        try:
            body = await request.json()
        except Exception:
            try:
                body = dict(await request.post())
            except Exception:
                body = None
        if isinstance(body, dict):
            for k, v in _flat(body).items():
                data.setdefault(k, v)                       # the URL query (secret) is never overridden by the body
    return data


def _attempt_live(s: dict, now: float) -> bool:
    """An ad attempt of this session is running (or just ended and waits for its confirmation) and the ad played long enough."""
    if not s.get("attempts") or not s.get("attempt_started"):
        return False
    if now - s["attempt_started"] < MIN_AD_SECONDS:         # an ad that 'finished' faster did not really play
        return False
    running = s.get("outcome_n", 0) < s["attempts"]
    waiting = bool(s.get("shown")) and not s.get("ad_seen")
    return running or waiting


async def tads_webhook(request):
    """GET/POST /tads/webhook?secret=<tads_secret>. The body carries telegram_id and widget_id. A view confirms the user's OPEN
    session when: uid == telegram_id, net == tads, widget matches, status open, an attempt is running and it lasted >= MIN_AD_SECONDS."""
    q = dict(request.query)
    sec, main = str(q.get("secret", "")), S.get("tads_secret") or ""
    if not sec or not main or len(sec) > 100 or not hmac.compare_digest(sec.encode(), main.encode()):
        raise web.HTTPForbidden(text="bad secret")
    data = await _tads_fields(request)
    now = time.time()
    if now - (S.get("tads_last_webhook") or 0) > 60:
        await S.set("tads_last_webhook", now)
    tid = (data.get("telegram_id") or data.get("user_id") or "").strip()[:20]
    wid = _widget_ok(data.get("widget_id") or data.get("widgetId"))
    kind = (data.get("event_type") or data.get("event") or data.get("type") or "").lower()
    click = "click" in kind
    dup_view = {k: v for k, v in data.items() if k != "secret"}
    if await _is_duplicate({**dup_view, "net": "tads"}, keys=tuple(sorted(dup_view)) + ("net",)):
        return web.Response(text="ok")                      # TADS retries / double-sends -> count once

    s = None
    if tid.isdigit():
        s = await db.ads_col.find_one({"uid": int(tid), "status": "open", "net": "tads"})   # one open gate per user
    key = chanbots.MAIN if not s or s.get("bk") is None else s["bk"]          # the bot this view belongs to (its own numbers)
    inc = {"t_clk" if click else "t_imp": 1}
    price = next((p for p in (_price(data.get(k)) for k in TADS_PRICE_KEYS) if p), 0.0)
    if price and not click:
        inc["t_rev"] = price                                # only when TADS really sends money; otherwise revenue = n/a
    await db.earn_inc(**inc)
    await db.bot_stat_inc(key, **inc)

    if click or not s or not wid or str(s.get("tads") or "") != wid:        # only a VIEW of THIS widget confirms a session
        return web.Response(text="ok")
    if s.get("exp", 0) < now or not _attempt_live(s, now):
        return web.Response(text="ok")
    r = await db.ads_col.update_one(
        {"_id": s["_id"], "status": "open", "net": "tads", "attempt_started": s["attempt_started"]},   # still the SAME attempt
        {"$set": {"ad_seen": True, "ad_value": "tads", "ad_seen_at": now}})
    if r.modified_count:
        ev = _seen.get(s["_id"])
        if ev:
            ev.set()                                        # wake the Mini App's waiting status call right now
    return web.Response(text="ok")


# ------------------------------------------------------------------ Adsun Reward URL (server to server)
ADSUN_PRICE_KEYS = ("price", "revenue", "payout", "estimated_price")   # Adsun may not send money at all -> revenue stays "n/a"


async def adsun_reward(request):
    """GET/POST /adsun/reward?userid=[userId]&block=[blockId]&ts=[timestamp]&secret=<adsun_secret>   (Adsun calls it only after a
    server-verified FULL watch of a REWARD block). A call confirms the user's OPEN session when: uid == userid, net == adsun,
    block == the session's block, status open, an attempt is running and it lasted >= MIN_AD_SECONDS. The secret may also come
    as `key` (Adsun's Node example). Same ts + userid + block inside DUP_WINDOW = a retry, counted / confirmed once."""
    q = dict(request.query)
    sec, main = str(q.get("secret") or q.get("key") or ""), S.get("adsun_secret") or ""
    if not sec or not main or len(sec) > 100 or not hmac.compare_digest(sec.encode(), main.encode()):
        raise web.HTTPForbidden(text="bad secret")
    data = await _tads_fields(request)                      # query + json / form body, one level of nesting flattened
    now = time.time()
    if now - (S.get("adsun_last_reward") or 0) > 60:
        await S.set("adsun_last_reward", now)
    tid = (data.get("userid") or data.get("userId") or data.get("user_id") or data.get("telegram_id") or "").strip()[:20]
    blk = _block_ok(data.get("block") or data.get("blockid") or data.get("blockId") or data.get("block_id"))
    dup_view = {k: v for k, v in data.items() if k not in ("secret", "key")}
    if await _is_duplicate({**dup_view, "net": "adsun"}, keys=tuple(sorted(dup_view)) + ("net",)):
        return web.Response(text="ok")                      # Adsun retries on 5xx / network errors -> count once

    s = None
    if tid.isdigit():
        s = await db.ads_col.find_one({"uid": int(tid), "status": "open", "net": "adsun"})   # one open gate per user
    key = chanbots.MAIN if not s or s.get("bk") is None else s["bk"]          # the bot this view belongs to (its own numbers)
    inc = {"a_imp": 1}                                      # a reward call = one fully watched, verified ad
    price = next((p for p in (_price(data.get(k)) for k in ADSUN_PRICE_KEYS) if p), 0.0)
    if price:
        inc["a_rev"] = price                                # only when Adsun really sends money; otherwise revenue = n/a
    await db.earn_inc(**inc)
    await db.bot_stat_inc(key, **inc)

    if not s or not blk or str(s.get("adsun") or "") != blk:                  # only a reward of THIS block confirms a session
        return web.Response(text="ok")
    if s.get("exp", 0) < now or not _attempt_live(s, now):
        return web.Response(text="ok")
    r = await db.ads_col.update_one(
        {"_id": s["_id"], "status": "open", "net": "adsun", "attempt_started": s["attempt_started"]},   # still the SAME attempt
        {"$set": {"ad_seen": True, "ad_value": "adsun", "ad_seen_at": now}})
    if r.modified_count:
        ev = _seen.get(s["_id"])
        if ev:
            ev.set()                                        # wake the Mini App's waiting status call right now
    return web.Response(text="ok")


async def page(request):
    sid = request.query.get("s", "")[:64]
    if not sid:                                   # no ad session: this is the Player homepage (paste box, features, direct links)
        from utils import player_home             # lazy: player_home imports utils.home / premium
        return await player_home.page(request)
    s = await db.ads_col.find_one({"_id": sid}, {"zone": 1, "sdk": 1, "pv": 1, "net": 1, "tads": 1, "adsun": 1, "adexium": 1, "mini": 1}) if sid else None
    mb = main_bot(request.app.get("bot"))
    boot = {**_cfg_of(s or {}), "support": SUP.url() or "",
            "bot": (mb.username if (s or {}).get("mini") and mb is not None and getattr(mb, "username", None) else "")}   # zone / SDK of the bot that sent this button (baked in: no init round trip)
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
    app.router.add_get("/tads/webhook", tads_webhook)      # TADS dashboard -> widget -> Webhook URL (GET or POST)
    app.router.add_post("/tads/webhook", tads_webhook)
    app.router.add_get("/adsun/reward", adsun_reward)       # Adsun panel -> block -> Reward URL (GET or POST)
    app.router.add_post("/adsun/reward", adsun_reward)
