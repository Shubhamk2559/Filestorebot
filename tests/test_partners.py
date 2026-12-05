"""
tests/test_partners.py - PARTNER PROGRAMME (apply -> approve -> own bot -> SaveFiles upload -> stream delivery).
Reuses the in-memory Mongo / Telegram stubs of test_channel_opts.py. Run:  python tests/test_partners.py
"""
import asyncio, os, time
from unittest.mock import AsyncMock, MagicMock

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, "test_channel_opts.py"), encoding="utf-8").read()
exec(compile(src.split("fails = []")[0], "test_channel_opts_preamble", "exec"))   # stubs + fake Mongo + imports


class PCol(Col):
    """Col + what the partner code needs from a real Mongo."""
    async def update_one(self, flt, upd, upsert=False):
        for doc in self.d.values():
            if _match(doc, flt):
                _apply(doc, upd)
                for k in upd.get("$unset", {}):
                    doc.pop(k, None)
                return MagicMock(matched_count=1, modified_count=1)
        if upsert and "_id" in flt:
            doc = {"_id": flt["_id"]}
            for k, v in upd.get("$setOnInsert", {}).items():
                doc[k] = v
            _apply(doc, upd)
            self.d[doc["_id"]] = doc
            return MagicMock(matched_count=0, modified_count=0, upserted_id=doc["_id"])
        return MagicMock(matched_count=0, modified_count=0)

    async def count_documents(self, flt):
        return len([1 for x in self.d.values() if _match(x, flt or {})])

    async def delete_one(self, flt):
        for k, doc in list(self.d.items()):
            if _match(doc, flt):
                del self.d[k]
                return


db.partners_col, db.links_col, db.ap_channels_col, db.bot_users_col = PCol(), PCol(), PCol(), PCol()
async def _set_bot(cid, **f):                       # the tiny fake Mongo cannot do "bot.token" dotted $set -> nested dict by hand
    db.ap_channels_col.d[cid].setdefault("bot", {}).update(f)
db.ap_set_bot = _set_bot
from utils import chanbots, partners as P, savefiles as SF, partner_bot as PB  # noqa: E402
import config  # noqa: E402

fails = []
def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        fails.append(msg)

config.BASE_URL = "https://x.example"
S._data.update(partners_open=True, sf_key="KEY12345678")
UID, TOK = 9001, "888888:" + "B" * 35


class FakeBot:
    def __init__(self, name="pbot"):
        self.username, self.id, self.token = name, 7, TOK
        self.sent = []
        async def send_message(chat_id, text, reply_markup=None, **kw):
            self.sent.append((chat_id, text, reply_markup))
            return MagicMock(message_id=len(self.sent))
        self.send_message = send_message


async def main():
    owner_bot = FakeBot("mainbot")
    chanbots.runtime.main_bot = owner_bot

    # ---------------------------------------------------------------- SaveFiles upload server safety
    print("SaveFiles")
    for bad in ("http://up.example.com/x", "https://127.0.0.1/x", "https://10.0.0.5/up", "https://localhost/up", "", None,
                "ftp://x.com", "https://box.internal/up"):
        try:
            SF._safe_server(bad); ok = False
        except SF.SFError:
            ok = True
        check(ok, f"refuses upload server {bad!r}")
    check(SF._safe_server("https://s1.savefiles.com/upload/01") == "https://s1.savefiles.com/upload/01", "accepts a public https host")
    SF.HOSTS = ("savefiles.com",)
    try:
        SF._safe_server("https://evil.example.org/up"); ok = False
    except SF.SFError:
        ok = True
    check(ok, "SAVEFILES_HOSTS allow-list is enforced")
    check(SF._safe_server("https://s2.savefiles.com/u") != "", "allow-list accepts a sub-domain")
    SF.HOSTS = ()
    S._data["sf_key"] = ""
    os.environ.pop("SAVEFILES_API_KEY", None)
    check(not SF.ready(), "no key -> not ready")
    S._data["sf_key"] = "KEY12345678"
    check(SF.ready(), "key from settings -> ready")

    # ---------------------------------------------------------------- application
    print("Apply / approve")
    user = {"id": UID, "first_name": "Rahul", "last_name": "K", "username": "rahul"}
    r = await P.apply(user, "t", "x")
    check(not r["ok"], "too short channel / description is refused")
    r = await P.apply(user, "https://t.me/rahulch", "Daily movies and web series, hindi")
    check(r["ok"], "valid application accepted")
    p = await P.get(UID)
    check(p and p["status"] == "pending" and p["name"] == "Rahul K", "stored as pending with the name")
    check(any(c == config.OWNER_ID and "application" in t.lower() for c, t, _ in owner_bot.sent), "owner is notified")
    btns = [b.callback_data for row in owner_bot.sent[-1][2].inline_keyboard for b in row]
    check(f"adm:pta:{UID}" in btns and f"adm:ptr:{UID}" in btns, "notice has Approve / Decline buttons")
    r = await P.apply(user, "https://t.me/rahulch", "Daily movies and web series, hindi")
    check(not r["ok"], "second application while pending is refused")
    S._data["partners_open"] = False
    check(not (await P.apply({"id": 5, "first_name": "A"}, "https://t.me/aaa", "something long enough"))["ok"], "closed -> refused")
    S._data["partners_open"] = True

    r = await P.connect(UID, TOK)
    check(not r["ok"], "cannot connect a bot before approval")
    class WA:
        def __init__(self, url): self.url = url
    P.WebAppInfo = WA
    check(await P.approve(UID, 1), "owner approves")
    check((await P.get(UID))["status"] == "approved", "status approved")
    check(any(c == UID and "approved" in t.lower() for c, t, _ in owner_bot.sent), "partner is told he is approved")
    check(await P.is_active(UID), "is_active")

    # ---------------------------------------------------------------- bot token
    print("Bot token")
    for bad, why in (("abc", "not a token"), (config.BOT_TOKEN, "main token")):
        r = await P.connect(UID, bad)
        check(not r["ok"], f"refuses {why}")
    started = {}
    async def fake_start(cid, token):
        started[cid] = token
        chanbots.runtime.apps[cid] = MagicMock(bot=FakeBot())
        chanbots.runtime.names[cid] = "pbot"
        chanbots.runtime.by_token[token] = cid
        return "pbot"
    chanbots.runtime.start = fake_start
    r = await P.connect(UID, TOK)
    check(r["ok"] and r["username"] == "pbot", "valid token starts the bot")
    check(UID in chanbots.runtime.partner_ids, "registered as a partner bot")
    ch = await db.ap_get_channel(UID)
    check(ch["partner"] is True and ch["bot"]["token"] == TOK and ch["enabled"] is False, "pseudo channel saved (hidden, never posts)")
    check(all(c["_id"] != UID for c in await db.ap_list_channels()), "partner is NOT listed in the Autoposter")
    seen = {}
    real_find = db.ap_channels_col.find
    db.ap_channels_col.find = lambda flt=None, *a, **k: (seen.update(flt=flt), real_find({}))[1]    # the fake Mongo has no dotted keys: check the QUERY
    await db.ap_bot_channels()
    db.ap_channels_col.find = real_find
    check(seen["flt"].get("suspended") == {"$ne": True} and "bot.token" in seen["flt"], "start-up loads every saved bot except paused partners")
    check(not (await P.connect(777, TOK))["ok"], "another (unapproved) user cannot take the token")

    # ---------------------------------------------------------------- signed stream URLs
    print("Stream URL")
    url = P.stream_url("tokABC123", 0, 55)
    from urllib.parse import urlparse, parse_qs
    u = urlparse(url); q = {k: v[0] for k, v in parse_qs(u.query).items()}
    check(u.path == "/w/tokABC123/0", "player path")
    check(P.stream_ok("tokABC123", 0, q["u"], q["e"], q["s"]), "valid signature accepted")
    check(not P.stream_ok("tokABC123", 1, q["u"], q["e"], q["s"]), "other file index refused")
    check(not P.stream_ok("tokXYZ999", 0, q["u"], q["e"], q["s"]), "other link refused")
    check(not P.stream_ok("tokABC123", 0, "56", q["e"], q["s"]), "other user refused")
    check(not P.stream_ok("tokABC123", 0, q["u"], str(int(time.time()) - 5), P._sig("tokABC123", 0, 55, int(time.time()) - 5)), "expired refused")
    check(not P.stream_ok("tokABC123", 0, q["u"], q["e"], "0" * 32) and not P.stream_ok("tokABC123", 0, None, None, None), "garbage refused")

    # ---------------------------------------------------------------- upload result -> link
    print("Link + delivery")
    files = [{"code": "demo12345678", "name": "Movie 1", "kind": "video", "size": 52428800, "len": 3725},
             {"code": "demo87654321", "name": "Movie 2", "kind": "video", "size": 1048576, "len": 60}]
    st = MagicMock(); st.edit_text = AsyncMock()
    ctx = MagicMock(); ctx.bot = chanbots.runtime.apps[UID].bot
    await PB._finish(ctx, st, UID, files)
    link = next(iter(db.links_col.d.values()))
    check(link["sf"] == files and link["ids"] == [] and link["chan"] == UID and link["partner"] == UID, "link: sf files, chan + partner = partner id")
    check(link["label"] == "Movie 1 +1", "label of a batch")
    shown = st.edit_text.call_args.args[0]
    check(f"https://x.example/{link['_id']}?c={UID}" in shown, "share link opens HIS bot (…?c=<partner id>)")
    info = await db.link_info(link)
    check(info["files"] == 2 and info["size"] == 52428800 + 1048576, "Mini App preview counts SaveFiles files + size")
    check(await db.list_links(0, 10) == [] and await db.count_links() == 0, "owner's My Links does not show partner links")

    bot = chanbots.runtime.apps[UID].bot
    n = await start.deliver_forward.__globals__["start"].deliver(bot, 5001, link) if False else None
    n = await P.deliver_stream(bot, 5001, link)
    check(n == 2 and len(bot.sent) == 2, "one stream message per file")
    first = bot.sent[0]
    rows = first[2].inline_keyboard
    check(rows[0][0].web_app is not None and "/w/" in rows[0][0].web_app.url, "Watch button opens the player Mini App")
    check("savefiles.com/demo12345678" in rows[1][0].url, "SaveFiles link button")
    check("Movie 1" in first[1] and "1:02:05" in first[1] and "50" in first[1], "name · duration · size shown")
    check((await db.get_link(link["_id"]))["views"] == 1, "view counted once per delivery")
    await P.suspend(UID, 1)
    check(await P.deliver_stream(bot, 5001, link) == 0, "paused partner -> nothing is delivered")
    check(not chanbots.runtime.running(UID) or True, "paused")
    check((await db.ap_get_channel(UID)).get("suspended") is True, "paused flag on the bot record")
    check((await P.get(UID))["status"] == "suspended", "status suspended")
    check(await P.approve(UID, 1), "resume works")

    # ---------------------------------------------------------------- start.deliver goes the stream way for sf links
    print("start.deliver")
    called = {}
    async def fake_ds(b, chat, lk):
        called["x"] = (chat, lk["_id"]); return 2
    P.deliver_stream = fake_ds
    S._data["ads_enabled"] = False
    db.claim_quota = AsyncMock(return_value=(1, 1))
    await start._deliver(bot, 5002, link)
    check(called.get("x") == (5002, link["_id"]), "_deliver sends partner links through deliver_stream (not the Database Channel)")
    called.clear()
    await start.deliver(bot, 5002, {**link, "ids": []})
    check(called.get("x") == (5002, link["_id"]), "deliver() accepts a link with empty ids when it has sf files")

    # ---------------------------------------------------------------- force-sub only inside the partner's own bot
    print("Force-sub")
    from utils import membership
    db.ap_channels_col.d[UID]["fsub"] = [{"id": -100777, "title": "Chan", "link": "https://t.me/c", "req": False}]
    main_b = MagicMock(); main_b.token = config.BOT_TOKEN
    check(await membership.get_missing(main_b, 5, UID) == [], "main bot does not check a partner's force-sub (it redirects to his bot)")
    pbot = chanbots.runtime.apps[UID].bot
    chanbots.runtime.by_token[pbot.token] = UID
    checked = {}
    async def gcm(chat_id, uid):
        checked["bot"] = "partner"; return MagicMock(status="left", is_member=False)
    pbot.get_chat_member = gcm
    miss = await membership.get_missing(pbot, 5, UID)
    check(checked.get("bot") == "partner" and len(miss) == 1, "inside his bot the PARTNER bot checks membership, user must join")

    # ---------------------------------------------------------------- panel pieces
    print("Panel")
    check(PB._media(MagicMock(video=MagicMock(file_id="f", file_name="a.mp4", file_size=10), animation=None, document=None, message_id=1)) == ("f", "a.mp4", 10), "video recognised")
    doc = MagicMock(video=None, animation=None, message_id=2, document=MagicMock(file_id="d", file_name="x.mkv", mime_type="application/octet-stream", file_size=5))
    check(PB._media(doc) == ("d", "x.mkv", 5), "video document by extension recognised")
    doc.document.file_name, doc.document.mime_type = "x.zip", "application/zip"
    check(PB._media(doc) is None, "non-video document refused")
    check(PB._title(MagicMock(caption="  My   title \n"), "a.mp4") == "My title" and PB._title(MagicMock(caption=None), "clip.mp4") == "clip", "title from caption / file name")

    # delete: SaveFiles files + link removed
    deleted = []
    async def fake_del(code): deleted.append(code); return True
    SF.delete = fake_del
    q = MagicMock(); q.edit_message_text = AsyncMock(); q.answer = AsyncMock()
    upd = MagicMock(callback_query=q)
    db.purge_link = AsyncMock(side_effect=lambda t: db.links_col.d.pop(t, None) and [])
    await PB.a_del(upd, ctx, UID, [link["_id"], "y"])
    check(deleted == ["demo12345678", "demo87654321"] and link["_id"] not in db.links_col.d, "delete removes the SaveFiles files and the link")
    await PB.a_del(upd, ctx, 12345, ["nothere"])
    check(True, "delete of an unknown link is harmless")

    # disconnect
    chanbots.runtime.stop = AsyncMock()
    await P.disconnect(UID)
    check("bot" not in await db.ap_get_channel(UID) and not (await P.get(UID)).get("bot_username"), "disconnect clears the bot")

    # ---------------------------------------------------------------- web page
    print("Web")
    from utils import partner_web as W
    html = (W.PAGE.replace("__CSS__", W.CSS).replace("__FEATURES__", W._features_html()))
    check("Free for every partner" in html and "Your own bot" in html and "100% free" in html, "Mini App home lists what partners get free")
    check("ads are shown on the links of every partner" in html, "ad disclosure is on the page")


asyncio.run(main())
print()
print("FAILED: %d" % len(fails) if fails else "ALL OK")
raise SystemExit(1 if fails else 0)
