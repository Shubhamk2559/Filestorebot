"""
handlers/blogverify.py - 🔗 Shortener + Blog verification.

Panel -> 💰 Monetization -> 🔗 Blog Verify (owner only)
  🔔 Turn ON / OFF     (the .env kill switch VERIFY_METHOD_ENABLED=false overrides it)
  ⏱ Validity           how long a verified user keeps access (empty / 0 = VERIFY_VALIDITY_HOURS from .env)
  📖 Tutorial          link of the "How to verify" button
  🧪 Test              show the verification to admins too
  🩺 Test APIs         checks the blog API (key accepted?) and the shortener (returns a short link?)
  📈 Stats             generated / completed / pending / expired / completion rate

Users: callbacks  bv:c:<session>  (✅ I've completed it, check)  and  bv:r:<session>  (🔁 Try again - new token + new short link)
The whole logic lives in utils/blogverify.py; this file is only screens and Telegram messages.
"""
import logging
import re

from telegram.error import TelegramError

import config
from database import db
from database.db import settings as S
from handlers import start
from handlers.admin import action, ask, done, show, state, warn
from utils import blogverify as BV
from utils.helpers import call, is_admin, owner_only
from utils.keyboards import grid, kb, ub
from utils.ui import esc, head, hl, note, onoff

log = logging.getLogger(__name__)


# ------------------------------------------------------------------ panel
def _pct(x: float) -> str:
    return f"{x:.0f}%"


@action("bv")
@owner_only
async def a_bv(update, context, args):
    a, msg = (args[0] if args else ""), ""
    if a == "t":
        if not S.get("bv_enabled") and not BV.configured():
            msg = "⚠️ SET THESE .ENV VARIABLES FIRST: " + ", ".join(BV.missing())
        else:
            await S.set("bv_enabled", not S.get("bv_enabled"))
    elif a == "tst":
        await S.set("bv_admin_test", not S.get("bv_admin_test"))
    elif a == "val":
        await ask(update, context, "bv_val",
                  head("⏱", "Validity", f"NOW ▸ <b>{BV.fmt_hours(BV.validity_hours())}</b>\n\n"
                                        "SEND THE HOURS A VERIFIED USER KEEPS ACCESS (EXAMPLE <code>24</code> OR <code>0.5</code>).\n"
                                        "SEND <code>0</code> FOR THE .ENV DEFAULT."))
        return
    elif a == "tut":
        await ask(update, context, "bv_tut",
                  head("📖", "Tutorial Link", f"NOW ▸ <code>{esc(BV.tutorial_url()) or 'NOT SET'}</code>\n\n"
                                              "SEND AN <b>HTTPS LINK</b> FOR THE “HOW TO VERIFY” BUTTON, OR <code>-</code> TO REMOVE IT."))
        return
    elif a == "stat":
        await show_stats(update)
        return
    elif a == "test":
        await show(update, head("🩺", "Test APIs", await _test_apis()),
                   kb(grid([("🔄 Again", "adm:bv:test"), ("🔙 Back", "adm:bv")])))
        return
    await show_main(update, msg)


async def show_main(update, msg: str = ""):
    on, warns = S.get("bv_enabled"), []
    miss = BV.missing()
    if miss:
        warns.append("MISSING IN .ENV ▸ " + ", ".join(miss))
    if not config.VERIFY_METHOD_ENABLED:
        warns.append("VERIFY_METHOD_ENABLED=false IN .ENV: THE METHOD IS OFF WHATEVER THIS SWITCH SAYS.")
    if S.get("bv_admin_test"):
        warns.append("TEST MODE: ADMINS SEE THE VERIFICATION TOO.")
    text = (note(msg) + head("🔗", "Blog Verify",
            "USERS VERIFY THROUGH YOUR SHORTENER AND THE BLOG PAGE BEFORE THEY GET FILES. A VERIFIED USER SKIPS THE MONETAG AD. "
            "IF THE BLOG OR SHORTENER IS DOWN, THE MONETAG GATE RUNS INSTEAD.\n\n"
            f"STATUS ▸ <b>{onoff(BV.enabled())}</b>\n"
            f"VALIDITY ▸ <b>{BV.fmt_hours(BV.validity_hours())}</b>   TOKEN LINK ▸ <b>{config.TOKEN_TTL_MINUTES} MIN</b>\n"
            f"TUTORIAL ▸ <b>{'SET' if BV.tutorial_url() else 'NOT SET'}</b>   API ▸ <b>{'READY' if BV.configured() else 'NOT READY'}</b>")
            + "".join(f"\n⚠️ {w}" for w in warns))
    await show(update, text,
               kb([[ub("🔕 Turn OFF" if on else "🔔 Turn ON", "adm:bv:t")]]
                  + grid([("⏱ Validity", "adm:bv:val"), ("📖 Tutorial", "adm:bv:tut"),
                          (f"🧪 Test: {onoff(S.get('bv_admin_test'))}", "adm:bv:tst"), ("🩺 Test APIs", "adm:bv:test"),
                          ("📈 Stats", "adm:bv:stat")]),
                  ub("🔙 Back", "adm:monet")))


async def _test_apis() -> str:
    if not BV.configured():
        return "⚠️ MISSING IN .ENV ▸ " + ", ".join(BV.missing())
    blog = await BV.blog_probe()
    try:
        short = f"✅ <code>{esc(await BV.shorten(BV.verify_url('test'), retries=1))}</code>"
    except BV.ApiError as e:
        short = f"❌ {esc(e.kind.upper())}{' ' + str(e.status) if e.status else ''}"
    return f"BLOG API ▸ {'✅' if blog == 'OK' else '❌'} {esc(blog)}\nSHORTENER ▸ {short}"


async def show_stats(update):
    s = await BV.get_stats()

    def line(label, d):
        return (f"<b>{label}</b> ▸ GENERATED <b>{d['generated']}</b> · DONE <b>{d['completed']}</b> · "
                f"PENDING <b>{d['pending']}</b> · EXPIRED <b>{d['expired']}</b> · RATE <b>{_pct(d['rate'])}</b>")
    await show(update,
               head("📈", "Blog Verify Stats",
                    "\n".join(line(n, s[k]) for n, k in (("TODAY", "today"), ("7 DAYS", "d7"), ("30 DAYS", "d30"), ("ALL", "all")))
                    + f"\n\n✅ VERIFIED NOW ▸ <b>{s['verified_now']}</b>\n"
                      f"🛟 FALLBACKS TO ADS ▸ <b>{s['fallback']}</b>   ⚠️ API ERRORS ▸ <b>{s['api_errors']}</b>\n"
                      f"⏳ RATE-LIMITED ▸ <b>{s['rate_limited']}</b>\n"
                      "<i>RATE = DONE / GENERATED. “PENDING” STILL HAS TIME LEFT.</i>"),
               kb(grid([("🔄 Refresh", "adm:bv:stat"), ("🔙 Back", "adm:bv")])))


@state("bv_val")
async def st_bv_val(update, context):
    t = (update.effective_message.text or "").strip().lower().rstrip("h").strip()
    if not re.fullmatch(r"\d+(\.\d+)?", t) or float(t) > 720 or 0 < float(t) < 0.25:
        await warn(update, "SEND HOURS BETWEEN 0.25 AND 720 (OR 0 FOR THE .ENV DEFAULT).")
        return
    await S.set("bv_validity_h", float(t))
    await done(update, context, f"✅ VALIDITY ▸ <b>{BV.fmt_hours(BV.validity_hours())}</b>", "bv")


@state("bv_tut")
async def st_bv_tut(update, context):
    t = (update.effective_message.text or "").strip()
    if t == "-":
        await S.set("bv_tutorial", "")
        await done(update, context, "✅ TUTORIAL BUTTON REMOVED.", "bv")
        return
    if not re.fullmatch(r"https://[^\s'\"<>]+", t):
        await warn(update, "SEND AN HTTPS LINK (OR <code>-</code> TO REMOVE).")
        return
    await S.set("bv_tutorial", t)
    await done(update, context, "✅ TUTORIAL LINK SAVED.", "bv")


# ------------------------------------------------------------------ user callbacks
async def callback(update, context):
    """bv:c:<sid> = check, bv:r:<sid> = try again. May run on ANY server: everything it needs is in MongoDB."""
    q, user = update.callback_query, update.callback_query.from_user
    parts = (q.data or "").split(":")
    if len(parts) < 3 or parts[1] not in ("c", "r"):
        await q.answer()
        return
    if not is_admin(user.id) and await db.is_banned(user.id):
        await q.answer("🚫 YOU ARE BANNED.", show_alert=True)
        return
    if parts[1] == "c":
        await _check(q, context, user, parts[2])
    else:
        await _retry(q, context, user, parts[2])


async def _alert(q, text: str):
    await q.answer(text, show_alert=True)


async def _check(q, context, user, sid: str):
    res = await BV.check(sid, user.id)
    state_ = res["state"]
    if state_ == "not_found":
        await _alert(q, "⚠️ THIS VERIFICATION IS NOT YOURS OR NO LONGER EXISTS. OPEN YOUR FILE LINK AGAIN.")
    elif state_ == "slow":
        await _alert(q, "⏳ WAIT A FEW SECONDS AND TAP AGAIN.")
    elif state_ == "error":
        await _alert(q, "⚠️ VERIFICATION SERVER IS BUSY. TRY AGAIN IN A MINUTE.")
    elif state_ == "mismatch":
        await _alert(q, "⚠️ THIS VERIFICATION DOES NOT MATCH YOUR ACCOUNT. OPEN YOUR FILE LINK AGAIN.")
    elif state_ == "pending":
        step = f" ▸ STEP {res['step']}/{res['total']}" if res.get("step") is not None and res.get("total") else ""
        await _alert(q, f"⏳ NOT COMPLETED YET{step}. FINISH ALL STEPS ON THE PAGE, THEN TAP AGAIN.")
    elif state_ == "expired":
        await q.answer()
        try:
            await q.edit_message_text(
                head("⌛", "Link Expired", hl("THIS VERIFICATION IS NOT COMPLETED OR HAS EXPIRED. TAP TRY AGAIN FOR A NEW LINK.")),
                reply_markup=kb([[ub("🔁 Try again", f"bv:r:{sid}")]]))
        except TelegramError:
            pass
    else:                                                  # completed (this tap won) | already (verified before)
        await _deliver(q, context, user, sid, res["doc"], first=state_ == "completed")


async def _deliver(q, context, user, sid: str, doc: dict, first: bool):
    if not await BV.claim_delivery(sid):                   # delivered already, or another server is sending right now
        await _alert(q, "✅ YOU ARE VERIFIED. YOUR FILES WERE SENT. OPEN THE FILE LINK AGAIN IF YOU NEED THEM.")
        return
    await q.answer()
    chat_id = q.message.chat_id
    try:
        await q.message.delete()
    except TelegramError:
        pass
    try:
        link = await db.get_link(doc["link"])
        if not link:
            await call(context.bot.send_message, chat_id, head("❌", "Invalid Link", "THIS LINK IS WRONG OR REVOKED."))
        else:
            await call(context.bot.send_message, chat_id,
                       head("✅", "Verified", f"ACCESS UNLOCKED FOR <b>{BV.fmt_hours(BV.validity_hours())}</b>. SENDING YOUR FILES..."))
            await start.deliver(context.bot, chat_id, link)
    except BaseException:
        await BV.finish_delivery(sid, False)               # let the user tap again (lease released)
        raise
    await BV.finish_delivery(sid, True)


async def _retry(q, context, user, sid: str):
    doc = await db.bv_col.find_one({"_id": sid})
    if not doc or doc.get("uid") != user.id:
        await _alert(q, "⚠️ THIS VERIFICATION IS NOT YOURS OR NO LONGER EXISTS. OPEN YOUR FILE LINK AGAIN.")
        return
    if doc["status"] == "completed":
        await _alert(q, "✅ YOU ARE ALREADY VERIFIED. OPEN YOUR FILE LINK AGAIN.")
        return
    try:
        sess = await BV.open_session(user.id, q.message.chat_id, doc["link"], doc.get("bk"), force_new=True)
    except BV.RateLimited as e:
        await BV.bump(rate_limited=1)
        await _alert(q, f"⏳ TOO MANY TRIES. TRY AGAIN IN {max(1, -(-e.wait // 60))} MIN.")
        return
    except Exception as e:
        if isinstance(e, BV.ApiError):
            log.warning("Blog verify retry failed (%s %s)", e.kind, e.status or "")
        else:
            log.exception("Blog verify retry failed unexpectedly")
        await BV.trip()
        await BV.bump(api_errors=1)
        await _alert(q, "⚠️ VERIFICATION SERVER IS BUSY. OPEN YOUR FILE LINK AGAIN IN A MINUTE.")
        return
    await q.answer()
    try:
        await q.message.delete()
    except TelegramError:
        pass
    await BV.send_prompt(context.bot, q.message.chat_id, doc["link"], sess)
