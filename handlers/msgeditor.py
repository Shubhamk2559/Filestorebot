"""
handlers/msgeditor.py
Panel -> ✏️ Messages  (owner only). Edit every text the bot sends - user messages and the panel itself.
Buttons are NOT part of this (their labels stay as they are).

  ✏️ Messages
      🟢 Editor ON/OFF   master switch: OFF = every message is original again (edits are kept)
      🕘 Recent          texts the bot just showed YOU (open a screen, come back, tap it here)
      📂 Browse          all texts, grouped by area (Start, Admin Panel, Autoposter, Premium ...)
      🔎 Search          find a text by a word
      ✏️ Edited          your edits (open / reset one)
      📡 Capture         for 10 minutes also remember the texts sent to USERS (so they show up in Recent)
      📄 Report          sends a report of everything you changed -> give it to Claude to make the edits permanent
      🗑 Reset All       all messages back to the original

The engine is utils/msgcatalog.py + utils/msgedit.py. Live values inside a text (names, numbers, links) are shown
as {1} {2} ... - keep them in the new text where the value should appear.
"""
import functools
import html
import io
import logging
import re
import time

from telegram import InputFile
from telegram.error import BadRequest, TelegramError

from database.db import settings as S
from handlers.admin import action, show, state, warn
from utils import keyboards as K
from utils import msgcatalog as C
from utils import msgedit as ME
from utils.helpers import is_owner, owner_only
from utils.keyboards import grid, kb, nm, pager, ub
from utils.ui import esc, head, hl, note

log = logging.getLogger(__name__)
PAGE = 8


def nofx(fn):
    """Editor screens always show the ORIGINAL texts (never the edited ones)."""
    @functools.wraps(fn)
    async def wrapper(*a, **kw):
        ME.BYPASS.set(True)
        return await fn(*a, **kw)
    return wrapper


def _pre(text: str, limit: int = 1100) -> str:
    t = text if len(text) <= limit else text[:limit] + "…"
    return "<pre>" + html.escape(t, quote=False) + "</pre>"


def _label(e) -> str:
    t = re.sub(r"<[^>]+>", "", e.skeleton)
    t = re.sub(r"\{\d+\}", "…", t)
    t = re.sub(r"\s+", " ", t).strip(" …▸:-")
    t = t[:34] + "…" if len(t) > 35 else t
    return ("✏️ " if e.id in ME.records() else "") + (t or e.skeleton[:30])


def _entries(ids):
    return [ME.ENTRIES[i] for i in ids if i in ME.ENTRIES]


# ===================================================================== main
def _main_text(msg: str = "") -> str:
    on = bool(S.get("msg_on"))
    n, st = len(ME.records()), len(ME.stale())
    cap = ME.capture_left()
    lines = [f"EDITOR ▸ <b>{'ON' if on else 'OFF'}</b>",
             f"EDITED ▸ <b>{n}</b>" + (f" (<b>{st}</b> OLD)" if st else "") + f"   ·   TEXTS FOUND ▸ <b>{len(ME.ENTRIES)}</b>",
             f"CAPTURE ▸ <b>{cap // 60 + 1} MIN LEFT</b>" if cap else "CAPTURE ▸ <b>OFF</b>"]
    if ME.LAST_ERROR["ts"] and time.time() - ME.LAST_ERROR["ts"] < 3600:
        lines.append(f"⚠️ TELEGRAM REFUSED AN EDITED TEXT {int((time.time() - ME.LAST_ERROR['ts']) // 60)} MIN AGO. "
                     "THE ORIGINAL WAS SENT INSTEAD.")
    body = ("EDIT ANY TEXT THE BOT SENDS - USER MESSAGES AND THIS PANEL. BUTTONS ARE NOT INCLUDED.\n\n"
            + "\n".join(lines) + "\n\n"
            + hl("EDITOR OFF = EVERY MESSAGE IS ORIGINAL AGAIN. YOUR EDITS ARE KEPT.") + "\n\n"
            "1. FIND THE MESSAGE (RECENT / BROWSE / SEARCH)\n2. EDIT IT\n3. TAP REPORT AND SEND THE FILE TO CLAUDE")
    return note(msg) + head("✏️", "Message Editor", body)


def _main_kb():
    on = bool(S.get("msg_on"))
    items = [(f"{'🟢' if on else '🔴'} Editor: {'ON' if on else 'OFF'}", "adm:mex"), ("🕘 Recent", "adm:mere"),
             ("📂 Browse", "adm:meb"), ("🔎 Search", "adm:mes"),
             (f"✏️ Edited ({len(ME.records())})", "adm:med"), ("📡 Capture 10 Min", "adm:mecap"),
             ("📄 Report", "adm:merp"), ("🗑 Reset All", "adm:mecl")]
    if ME.stale():
        items.append(("🧹 Clear Old Edits", "adm:mest"))
    return kb(grid(items), ub("🔙 Back", "adm:home"))


async def _main(update, msg=""):
    await show(update, _main_text(msg), _main_kb())


@action("me")
@owner_only
@nofx
async def a_me(update, context, args):
    await _main(update)


@action("mex")
@owner_only
@nofx
async def a_mex(update, context, args):
    on = not S.get("msg_on")
    await S.set("msg_on", on)
    await _main(update, "✅ EDITOR IS ON. YOUR EDITS ARE LIVE." if on else "⏸ EDITOR IS OFF. ALL MESSAGES ARE ORIGINAL.")


@action("mecap")
@owner_only
@nofx
async def a_mecap(update, context, args):
    ME.start_capture(10)
    await _main(update, "📡 CAPTURE ON FOR 10 MIN. TEXTS SENT TO USERS NOW SHOW UP IN RECENT.")


# ===================================================================== lists
async def _open_list(update, context, title, ids, back="adm:me", empty=""):
    context.user_data["me_list"] = {"t": title, "ids": list(ids), "back": back, "empty": empty}
    await _show_list(update, context, 0)


async def _show_list(update, context, page):
    lst = context.user_data.get("me_list")
    if not lst:
        await _main(update, "⚠️ LIST EXPIRED.")
        return
    ents = _entries(lst["ids"])
    pages = max(1, -(-len(ents) // PAGE))
    page = max(0, min(page, pages - 1))
    context.user_data["me_page"] = page
    rows = [[nm(_label(e), f"adm:mev:{e.id}")] for e in ents[page * PAGE:(page + 1) * PAGE]]
    pg = pager(page, pages, "adm:mel")
    if pg:
        rows.append(pg)
    desc = (f"{len(ents)} MESSAGES · PAGE {page + 1}/{pages}\nTAP ONE TO OPEN IT." if ents
            else (lst.get("empty") or "NOTHING HERE."))
    await show(update, head("✏️", lst["t"], desc), kb(rows, ub("🔙 Back", lst["back"])))


@action("mel")
@owner_only
@nofx
async def a_mel(update, context, args):
    await _show_list(update, context, int(args[0]) if args and args[0].isdigit() else 0)


@action("mere")
@owner_only
@nofx
async def a_mere(update, context, args):
    ids = list(reversed(ME.RECENT.keys()))
    await _open_list(update, context, "Recent", ids,
                     empty="NOTHING YET. OPEN ANY SCREEN OF THE PANEL, THEN COME BACK HERE.\n"
                           "FOR TEXTS SENT TO USERS TAP CAPTURE FIRST.")


@action("meb")
@owner_only
@nofx
async def a_meb(update, context, args):
    counts = {}
    for e in ME.ENTRIES.values():
        counts[e.group] = counts.get(e.group, 0) + 1
    names = [g for g in C.GROUP_ORDER if g in counts]
    context.user_data["me_groups"] = names
    items = [(f"{g} ({counts[g]})", f"adm:meg:{i}") for i, g in enumerate(names)]
    await show(update, head("📂", "Browse", "PICK AN AREA."), kb(grid(items), ub("🔙 Back", "adm:me")))


@action("meg")
@owner_only
@nofx
async def a_meg(update, context, args):
    names = context.user_data.get("me_groups") or []
    if not args or not args[0].isdigit() or int(args[0]) >= len(names):
        await a_meb(update, context, [])
        return
    g = names[int(args[0])]
    ents = sorted((e for e in ME.ENTRIES.values() if e.group == g), key=lambda e: (e.file, min(e.lines)))
    await _open_list(update, context, g.split(" ", 1)[1], [e.id for e in ents], back="adm:meb")


@action("med")
@owner_only
@nofx
async def a_med(update, context, args):
    ids = [i for i in ME.records() if i in ME.ENTRIES]
    await _open_list(update, context, "Edited", ids, empty="YOU HAVE NOT EDITED ANYTHING YET.")


@action("mes")
@owner_only
@nofx
async def a_mes(update, context, args):
    context.user_data["state"] = "me_search"
    await show(update, head("🔎", "Search", "SEND A WORD OR PART OF THE TEXT YOU WANT TO CHANGE."),
               kb([], ub("❌ Cancel", "adm:me")))


@state("me_search")
@nofx
async def s_search(update, context):
    if not is_owner(update.effective_user.id):
        return
    q = (update.effective_message.text or "").strip()
    if len(q) < 2:
        await warn(update, "SEND AT LEAST 2 LETTERS.")
        return
    context.user_data.pop("state", None)
    needle = q.lower()
    hits = [e for e in ME.ENTRIES.values() if needle in re.sub(r"<[^>]+>", "", e.skeleton).lower()]
    hits.sort(key=lambda e: (e.group, e.file, min(e.lines)))
    await _open_list(update, context, "Search", [e.id for e in hits[:80]],
                     empty=f"NOTHING FOUND FOR “{esc(q)}”.")


# ===================================================================== one message
def _view_text(e, msg: str = "") -> str:
    rec = ME.records().get(e.id)
    where = f"<code>{esc(e.file)}:{min(e.lines)}</code>" + (f" (+{len(e.lines) - 1} MORE PLACES)" if len(e.lines) > 1 else "")
    parts = [f"FILE ▸ {where}",
             f"STATUS ▸ <b>{'EDITED' if rec else 'ORIGINAL'}</b>   ·   SEEN ▸ <b>{ME.HITS.get(e.id, 0)}</b>"]
    if e.shared:
        parts.append("THE SAME TEXT ALSO EXISTS IN " + ", ".join(f"<code>{esc(f)}</code>" for f in sorted(e.shared - {e.file})) + ".")
    parts += ["", "ORIGINAL", _pre(e.skeleton)]
    if rec:
        parts += ["NEW", _pre(rec["t"])]
    if e.legend:
        parts.append("LIVE VALUES ▸ " + "  ".join(f"<code>{{{k}}}</code>={esc(v[:28])}" for k, v in e.legend.items()))
    return note(msg) + head("✏️", "Message", "\n".join(parts), of=e.group)


def _view_kb(e, context):
    rec = e.id in ME.records()
    items = [("✏️ Edit", f"adm:mee:{e.id}")]
    if rec:
        items += [("👁 Preview", f"adm:mepv:{e.id}"), ("♻️ Back To Original", f"adm:meu:{e.id}")]
    page = context.user_data.get("me_page", 0)
    back = f"adm:mel:{page}" if context.user_data.get("me_list") else "adm:me"
    return kb(grid(items), ub("🔙 Back", back))


async def _view(update, context, e, msg=""):
    await show(update, _view_text(e, msg), _view_kb(e, context))


def _entry(args):
    return ME.ENTRIES.get(args[0]) if args else None


@action("mev")
@owner_only
@nofx
async def a_mev(update, context, args):
    e = _entry(args)
    if not e:
        await _main(update, "⚠️ THIS TEXT NO LONGER EXISTS.")
        return
    await _view(update, context, e)


@action("mee")
@owner_only
@nofx
async def a_mee(update, context, args):
    e = _entry(args)
    if not e:
        await _main(update, "⚠️ THIS TEXT NO LONGER EXISTS.")
        return
    context.user_data["state"] = "me_edit"
    context.user_data["me_id"] = e.id
    cur = (ME.records().get(e.id) or {}).get("t", e.skeleton)
    ph = ("\n\nKEEP " + " ".join(f"{{{k}}}" for k in e.legend) + " WHERE THE LIVE VALUE SHOULD APPEAR "
          "(NAMES, NUMBERS, LINKS). THEY ARE FILLED IN AUTOMATICALLY." if e.legend else "")
    text = head("✏️", "Edit Message",
                "SEND THE NEW TEXT AS ONE MESSAGE." + ph + "\n\nCURRENT\n" + _pre(cur) +
                "\nFORMAT ▸ USE TELEGRAM BOLD / ITALIC / CODE, OR TYPE &lt;b&gt;…&lt;/b&gt;.\n"
                "ALL-CAPS WORDS BECOME THE BOT'S SMALL BOLD FONT.")
    await show(update, text, kb([], ub("❌ Cancel", f"adm:mev:{e.id}")))


_TAGS = r"b|strong|i|em|u|ins|s|strike|del|code|pre|blockquote|tg-spoiler"


def _html_from(msg) -> str:
    """Message -> Telegram HTML. Real formatting becomes tags; typed <b>…</b> is understood as well."""
    t = msg.text_html
    t = re.sub(rf"&lt;(/?)({_TAGS})&gt;", r"<\1\2>", t, flags=re.I)
    t = re.sub(r'&lt;a href=(?:&quot;|")(.*?)(?:&quot;|")&gt;', r'<a href="\1">', t)
    return t.replace("&quot;", '"').replace("&#x27;", "'").replace("&#39;", "'")


@state("me_edit")
@nofx
async def s_edit(update, context):
    if not is_owner(update.effective_user.id):
        return
    msg = update.effective_message
    e = ME.ENTRIES.get(context.user_data.get("me_id"))
    if not e:
        context.user_data.pop("state", None)
        await _main(update, "⚠️ SESSION EXPIRED.")
        return
    if not msg.text:
        await warn(update, "SEND THE NEW TEXT AS A TEXT MESSAGE.")
        return
    new = _html_from(msg).strip()
    bad = C.check_placeholders(e, new)
    if bad:
        await warn(update, bad)
        return
    new, bad = C.sanitize(new)
    if bad:
        await warn(update, bad)
        return
    if not re.sub(r"<[^>]+>|\s", "", new):
        await warn(update, "THE TEXT IS EMPTY.")
        return
    lead = e.skeleton[:len(e.skeleton) - len(e.skeleton.lstrip())]       # keep the spaces / line breaks around the text
    trail = e.skeleton[len(e.skeleton.rstrip()):]
    new = lead + new + trail
    if len(new) > 3500:
        await warn(update, "THE TEXT IS TOO LONG.")
        return
    await ME.set_override(e.id, new, update.effective_user.id)
    context.user_data.pop("state", None)
    await _view(update, context, e, "✅ SAVED. IT IS LIVE NOW." if S.get("msg_on") else "✅ SAVED. EDITOR IS OFF - TURN IT ON TO USE IT.")


@action("meu")
@owner_only
@nofx
async def a_meu(update, context, args):
    e = _entry(args)
    if e:
        await ME.clear_override(e.id)
        await _view(update, context, e, "♻️ BACK TO THE ORIGINAL TEXT.")
    else:
        await _main(update)


@action("mepv")
@owner_only
@nofx
async def a_mepv(update, context, args):
    e = _entry(args)
    rec = ME.records().get(e.id) if e else None
    if not rec:
        await _main(update)
        return
    caps = [f"‹{html.escape(e.legend[i + 1][:20], quote=False)}›" for i in range(len(e.legend))]
    text = C.render(e, rec["t"], caps, "".join(C.FONTSET) if re.search(r"[A-Z]{3}", rec["t"]) else "")
    try:
        await update.effective_chat.send_message(head("👁", "Preview", "HOW IT LOOKS WITH SAMPLE VALUES ‹…›.") + "\n\n" + text,
                                                 reply_markup=K.M([[ub("✖️ Close", "adm:close")]]))
    except BadRequest as ex:
        await update.effective_chat.send_message(f"⚠️ <code>{esc(ex)}</code>")


# ===================================================================== report / reset
@action("merp")
@owner_only
@nofx
async def a_merp(update, context, args):
    if not ME.records():
        await _main(update, "ℹ️ YOU HAVE NOT EDITED ANYTHING YET - NOTHING TO REPORT.")
        return
    txt, js = ME.build_report()
    stamp = time.strftime("%Y%m%d-%H%M", time.gmtime())
    chat = update.effective_chat
    try:
        await chat.send_document(InputFile(io.BytesIO(txt.encode("utf-8")), filename=f"message-edits-{stamp}.txt"),
                                 caption=f"📄 REPORT ▸ {len(ME.records())} EDITED MESSAGES (TO READ)")
        await chat.send_document(InputFile(io.BytesIO(js.encode("utf-8")), filename=f"message-edits-{stamp}.json"),
                                 caption="🧩 SAME REPORT AS DATA ▸ SEND THIS FILE TO CLAUDE TO MAKE THE EDITS PERMANENT")
    except TelegramError as e:
        await _main(update, f"⚠️ <code>{esc(e)}</code>")
        return
    await _main(update, "✅ REPORT SENT ABOVE.")


@action("mecl")
@owner_only
@nofx
async def a_mecl(update, context, args):
    n = len(ME.records())
    await show(update, head("🗑", "Reset All", hl(f"ALL {n} EDITED MESSAGES GO BACK TO THE ORIGINAL TEXT. THIS CANNOT BE UNDONE.")),
               K.confirm("adm:mecl2", "adm:me", "🗑 Yes, Reset", "🔙 No"))


@action("mecl2")
@owner_only
@nofx
async def a_mecl2(update, context, args):
    await ME.clear_all()
    await _main(update, "♻️ ALL MESSAGES ARE ORIGINAL AGAIN.")


@action("mest")
@owner_only
@nofx
async def a_mest(update, context, args):
    old = ME.stale()
    await ME.clear_override(*old)
    await _main(update, f"🧹 {len(old)} OLD EDITS REMOVED.")
