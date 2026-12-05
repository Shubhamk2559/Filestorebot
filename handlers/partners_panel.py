"""
handlers/partners_panel.py - Panel -> 🤝 Partners (owner only).

  list by status (pending / active / paused / declined) -> one partner -> Approve / Decline / Pause / Resume
  🔑 SaveFiles Key   the API key of YOUR SaveFiles account (the message is deleted right after it is saved)
  🚪 Applications    open / close new applications from the Mini App

A new application also arrives as a message with Approve / Decline buttons (utils/partners.py).
"""
import logging
import re

from telegram.error import TelegramError

from database import db
from database.db import settings as S
from handlers.admin import action, ask, done, show, state, warn
from utils import chanbots
from utils import partners as P
from utils import savefiles as SF
from utils.helpers import owner_only
from utils.keyboards import kb, nm, pager, ub
from utils.ui import ago, esc, head, hl, note, onoff

log = logging.getLogger(__name__)
PAGE = 8
LABEL = {"pending": "⏳ Pending", "approved": "✅ Active", "suspended": "⏸ Paused", "rejected": "❌ Declined"}


def _mask(key: str) -> str:
    key = key or ""
    return "NOT SET" if not key else (key[:4] + "…" + key[-4:] if len(key) > 10 else "••••")


async def _counts() -> dict:
    out = {s: 0 for s in P.STATUSES}
    async for d in db.partners_col.aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}]):
        out[d["_id"]] = d["n"]
    return out


@action("pt")
@owner_only
async def a_pt(update, context, args):
    msg = ""
    if args and args[0] == "open":
        await S.set("partners_open", not S.get("partners_open"))
        msg = f"✅ APPLICATIONS ▸ <b>{'OPEN' if S.get('partners_open') else 'CLOSED'}</b>."
    c = await _counts()
    text = note(msg) + head("🤝", "Partners",
                            f"⏳ PENDING ▸ <b>{c['pending']}</b>\n✅ ACTIVE ▸ <b>{c['approved']}</b>\n"
                            f"⏸ PAUSED ▸ <b>{c['suspended']}</b>\n\n"
                            f"🚪 APPLICATIONS ▸ <b>{onoff(S.get('partners_open'))}</b>\n"
                            f"☁️ SAVEFILES ▸ <b>{'READY' if SF.ready() else 'KEY NOT SET'}</b>\n"
                            f"🌐 MINI APP ▸ <code>{esc(P.app_url() or 'BASE_URL IS NOT HTTPS')}</code>")
    rows = [[ub(f"⏳ Pending ({c['pending']})", "adm:ptl:pending:0"), ub(f"✅ Active ({c['approved']})", "adm:ptl:approved:0")],
            [ub(f"⏸ Paused ({c['suspended']})", "adm:ptl:suspended:0"), ub(f"❌ Declined ({c['rejected']})", "adm:ptl:rejected:0")],
            [ub("🔑 SaveFiles Key", "adm:ptk"), ub(f"🚪 Applications {onoff(S.get('partners_open'))}", "adm:pt:open")]]
    await show(update, text, kb(rows, ub("🔙 Back", "adm:monet")))


@action("ptl")
@owner_only
async def a_ptl(update, context, args):
    status = args[0] if args and args[0] in P.STATUSES else "pending"
    page = int(args[1]) if len(args) > 1 and args[1].isdigit() else 0
    total = await db.partners_col.count_documents({"status": status})
    docs = await db.partners_col.find({"status": status}).sort("created", -1).skip(page * PAGE).limit(PAGE).to_list(PAGE)
    pages = max(1, -(-total // PAGE))
    rows = [[nm(f"{d.get('name', d['_id'])[:24]} · {d['_id']}", f"adm:ptv:{d['_id']}")] for d in docs]
    pg = pager(page, pages, f"adm:ptl:{status}")
    if pg:
        rows.append(pg)
    text = head("🤝", LABEL[status].split(" ", 1)[1], f"TOTAL ▸ <b>{total}</b>" if total else "NOTHING HERE.")
    await show(update, text, kb(rows, ub("🔙 Back", "adm:pt")))


async def _view(update, uid: int, msg: str = ""):
    p = await P.get(uid)
    if not p:
        await show(update, head("⚠️", "Not Found", "THIS PARTNER NO LONGER EXISTS."), kb([], ub("🔙 Back", "adm:pt")))
        return
    st = p["status"]
    s = await P.stats(uid) if st in ("approved", "suspended") else {}
    bot = chanbots.runtime.username(uid) or p.get("bot_username")
    lines = [f"👤 <b>{esc(p.get('name'))}</b>{' · @' + esc(p['username']) if p.get('username') else ''} · <code>{uid}</code>",
             f"📢 {esc(p.get('channel'))}", f"<i>{esc(p.get('about'))}</i>", f"STATUS ▸ <b>{LABEL[st].upper()}</b> · {ago(p.get('created'))}"]
    if bot:
        lines.append(f"🤖 @{esc(bot)} · {'RUNNING' if chanbots.runtime.running(uid) else 'OFFLINE'}")
    if s:
        lines.append(f"🔗 {s['links']} LINKS · 🎬 {s['files']} FILES · 👁 {s['views']} VIEWS · 👥 {s['users']} USERS")
    rows = []
    if st in ("pending", "rejected"):
        rows.append([ub("✅ Approve", f"adm:pta:{uid}")] + ([ub("❌ Decline", f"adm:ptr:{uid}")] if st == "pending" else []))
    if st == "approved":
        rows.append([ub("⏸ Pause", f"adm:pts:{uid}")])
    if st == "suspended":
        rows.append([ub("▶️ Resume", f"adm:pta:{uid}")])
    await show(update, note(msg) + head("🤝", "Partner", "\n".join(lines)), kb(rows, ub("🔙 Back", f"adm:ptl:{st}:0")))


@action("ptv")
@owner_only
async def a_ptv(update, context, args):
    await _view(update, int(args[0]))


@action("pta")
@owner_only
async def a_pta(update, context, args):
    uid = int(args[0])
    ok = await P.approve(uid, update.effective_user.id)
    await _view(update, uid, "✅ APPROVED. THE PARTNER WAS NOTIFIED." if ok else "⚠️ NOTHING TO APPROVE.")


@action("ptr")
@owner_only
async def a_ptr(update, context, args):
    uid = int(args[0])
    ok = await P.reject(uid, update.effective_user.id)
    await _view(update, uid, "❌ DECLINED. THE USER WAS NOTIFIED." if ok else "⚠️ ALREADY DECIDED.")


@action("pts")
@owner_only
async def a_pts(update, context, args):
    uid = int(args[0])
    ok = await P.suspend(uid, update.effective_user.id)
    await _view(update, uid, "⏸ PAUSED. HIS BOT IS OFFLINE AND HIS LINKS STOP WORKING." if ok else "⚠️ NOT ACTIVE.")


@action("ptk")
@owner_only
async def a_ptk(update, context, args):
    env = "\n" + hl("SAVEFILES_API_KEY IN .ENV IS USED FIRST.") if SF.api_key() and not S.get("sf_key") else ""
    await ask(update, context, "pt_key",
              head("🔑", "SaveFiles Key", f"NOW ▸ <code>{_mask(SF.api_key())}</code>\n\n"
                                          "SEND YOUR <b>API KEY</b> (savefiles.com → ACCOUNT). THE MESSAGE IS DELETED AFTER SAVING." + env))


@state("pt_key")
async def st_pt_key(update, context):
    key = (update.effective_message.text or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.\-]{8,200}", key):
        await warn(update, "THAT DOES NOT LOOK LIKE AN API KEY.")
        return
    try:
        await update.effective_message.delete()                  # do not leave the key in the chat
    except TelegramError:
        pass
    old = S.get("sf_key")
    await S.set("sf_key", key)
    try:
        await SF._get("account/info")                            # a wrong key is refused here, not on the first partner upload
        text = f"✅ KEY SAVED AND WORKING ▸ <code>{_mask(key)}</code>"
    except SF.SFError as e:
        await S.set("sf_key", old or "")
        await warn(update, f"SAVEFILES REFUSED THE KEY ▸ <code>{esc(e)}</code>")
        return
    await done(update, context, text, "pt")
