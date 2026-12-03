"""
tests/test_ads_rotation.py - 2nd ad network (TADS) + per-ad ALTERNATE rotation + auto fallback + daily AD CAP + min gap.
Reuses the in-memory Mongo / Telegram stubs of test_channel_opts.py. Run:  python tests/test_ads_rotation.py
"""
import asyncio, os, secrets, time, types, unicodedata
from unittest.mock import AsyncMock, MagicMock

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, "test_channel_opts.py"), encoding="utf-8").read()
exec(compile(src.split("fails = []")[0], "test_channel_opts_preamble", "exec"))   # stubs + fake Mongo + imports

import copy  # noqa: E402

db.pb_col = Col(); db.ads_col = Col(); db.usage_col = Col(); db.earn_col = Col(); db.stats_col = Col()
from utils import ads, chanbots  # noqa: E402
import config  # noqa: E402

fails = []
def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        fails.append(msg)


class PB:
    """postback_seen with the real find_one_and_update(upsert=True) behaviour: returns the PREVIOUS doc."""
    def __init__(self): self.d = {}
    async def find_one_and_update(self, flt, upd, **kw):
        old = self.d.get(flt["_id"])
        self.d[flt["_id"]] = {**(old or {}), **upd["$set"]}
        return copy.deepcopy(old)


UID, OTHER, ADMIN = 555, 556, 42
config.BASE_URL = "https://x.example"
ads.mini_app_ready = lambda: True
ads._reply = lambda **kw: kw
ads.web.Response = lambda **kw: types.SimpleNamespace(**kw)
ads.web.HTTPForbidden = type("HTTPForbidden", (Exception,), {})
S._data.update(ads_enabled=True, ads_zone="1111", ads_secret="mainsec", ads_postback=True, ads_block_adblock=False,
               ads_tries=3, ads_nofill_free=False, tads_widget="9001", tads_secret="tsec",
               ads_w_monetag=50, ads_w_tads=50, ads_daily_cap=5, ads_min_gap=10)

chans = {-1001: {"_id": -1001, "title": "A", "bot": {"token": "7:" + "A" * 35, "username": "abot", "zone": "2222",
                                                      "secret": "asec", "tads": "7777"}},
         -1002: {"_id": -1002, "title": "B", "bot": {"token": "8:" + "B" * 35, "username": "bbot"}}}
async def get_ch(cid): return chans.get(cid)
db.ap_get_channel = get_ch
EARN, BSTAT = [], []
async def earn(**f): EARN.append(f)
async def bstat(key, **f): BSTAT.append((key, f))
async def noop(*a, **k): return None
db.earn_inc, db.bot_stat_inc, db.stat_inc = earn, bstat, noop
NEED = [1]
async def need(l): return NEED[0]
db.link_ads = need

def mk_bot():
    b = MagicMock(); b.token, b.username, b.id = config.BOT_TOKEN, "mainbot", 1
    b.send_message = AsyncMock(return_value=MagicMock(message_id=9)); b.delete_message = AsyncMock()
    return b
bot = mk_bot()
delivered = []
async def fake_deliver(b, s): delivered.append(s["uid"])
ads._deliver_after_ad = fake_deliver

def plain(t):
    """Panel / bot texts use a 'small bold font' (math bold letters): back to plain ASCII for the checks."""
    return unicodedata.normalize("NFKC", t or "")

def wreq(q, body=None, method="POST"):
    r = MagicMock(); r.query = q; r.method = method
    async def j():
        if body is None: raise ValueError("no json")
        return body
    r.json = j
    return r

async def mk_session(**over):
    await db.ads_col.update_many({"uid": UID, "status": "open"}, {"$set": {"status": "expired"}})
    sid = secrets.token_hex(12)
    doc = {"_id": sid, "uid": UID, "token": "TOK", "status": "open", "created": time.time(), "exp": time.time() + 1800,
           "need": 1, "done_n": 0, "attempts": 1, "fails": 0, "outcome_n": 0, "attempt_started": time.time() - 10,
           "ad_seen": False, "shown": False, "fallback": False, "blocked": False, "probe_at": time.time(), "bk": None,
           "zk": "main", "zone": "1111", "sdk": "https://s", "pv": True, "net": "tads", "nets": ["monetag", "tads"],
           "tads": "9001", "switches": 0, "nf_nets": []}
    doc.update(over)
    await db.ads_col.insert_one(doc)
    return sid

async def doc(sid): return await db.ads_col.find_one({"_id": sid})

def use(sid, body=None):
    async def fake_auth(request):
        return (body or {}), await db.ads_col.find_one({"_id": sid})
    ads._auth = fake_auth

async def reset_user(uid=UID):
    for k in list(db.usage_col.d):
        if str(uid) in k:
            del db.usage_col.d[k]
    await db.ads_col.update_many({"uid": uid, "status": "open"}, {"$set": {"status": "expired"}})

async def open_gates(uid=UID):
    return [d for d in db.ads_col.d.values() if d["uid"] == uid and d["status"] == "open"]


async def main():
    print("1) which networks are usable (resolve)")
    r = await ads.resolve(None); check(r["nets"] == ["monetag", "tads"], "main: both networks")
    S._data["tads_widget"] = ""
    r = await ads.resolve(None); check(r["nets"] == ["monetag"], "no TADS widget id -> only Monetag (old behaviour)")
    S._data["tads_widget"] = "9001"; S._data["tads_enabled"] = False
    r = await ads.resolve(None); check(r["nets"] == ["monetag"], "TADS switched OFF -> only Monetag")
    S._data["tads_enabled"] = True; S._data["monetag_enabled"] = False
    r = await ads.resolve(None); check(r["nets"] == ["tads"], "Monetag switched OFF -> only TADS")
    S._data["monetag_enabled"] = True
    r = await ads.resolve(-1001); check(r["tads"] == "7777" and r["zone"] == "2222", "channel bot: its OWN widget + zone")
    r = await ads.resolve(-1002); check(r["tads"] == "9001" and r["zone"] == "1111", "channel bot without own ids: main widget + zone")

    print("2) pick_network: first by weight, then ALWAYS the other one")
    await reset_user()
    S._data.update(ads_w_monetag=100, ads_w_tads=0)
    check(all([await ads.pick_network(UID, None) == "monetag" for _ in range(20)]), "weight 100/0 -> first ad Monetag")
    S._data.update(ads_w_monetag=0, ads_w_tads=100)
    check(all([await ads.pick_network(UID, None) == "tads" for _ in range(20)]), "weight 0/100 -> first ad TADS")
    S._data.update(ads_w_monetag=50, ads_w_tads=50)
    seen = {await ads.pick_network(UID, None) for _ in range(60)}
    check(seen == {"monetag", "tads"}, "50/50 -> both can come first")
    seq = []
    for _ in range(8):
        n = await ads.pick_network(UID, None); seq.append(n); await ads.count_ad(UID, n)
    check(all(a != b for a, b in zip(seq, seq[1:])), f"8 ads in a row alternate: {seq}")
    await ads.count_ad(UID, "monetag"); check(await ads.pick_network(UID, None) == "tads", "after Monetag -> TADS")
    await ads.count_ad(UID, "tads"); check(await ads.pick_network(UID, None) == "monetag", "after TADS -> Monetag")
    check(await ads.pick_network(OTHER, None) in ("monetag", "tads"), "another user starts fresh (weights)")
    check(await ads.pick_network(UID, None, ["tads"]) == "tads" and await ads.pick_network(UID, None, ["monetag"]) == "monetag",
          "only ONE network usable -> that one, every time")
    check(await ads.pick_network(UID, None, []) == "", "no network -> ''")
    check(ads.other_net(["monetag", "tads"], "monetag") == "tads" and ads.other_net(["monetag"], "monetag") == "monetag", "other_net")
    d = db.usage_col.d[f"lastnet:{UID}"]; check(d.get("expire_at") is not None, "last-network doc has expire_at (TTL index)")
    d = db.usage_col.d[f"ad:{UID}:{db._today()}"]; check(d["used"] == 10 and d.get("expire_at"), "today's ad counter + expire_at")
    d["day"] = "2000-01-01"; db.usage_col.d[f"lastnet:{UID}"]["day"] = "2000-01-01"
    check((await ads.last_ad(UID)) == {}, "a last-network record of yesterday is ignored")

    print("3) gate stores net / nets / widget in the session")
    await reset_user()
    S._data.update(ads_w_monetag=0, ads_w_tads=100, ads_daily_cap=0, ads_min_gap=0)
    ok = await ads.gate(bot, UID, {"_id": "TOK", "ids": [1]})
    s = (await open_gates())[0]
    check(ok and s["net"] == "tads" and s["nets"] == ["monetag", "tads"] and s["tads"] == "9001" and s["zone"] == "1111"
          and s["switches"] == 0 and s["nf_nets"] == [], "session: net, nets, tads widget, zone")
    p = await ads.page(wreq({"s": s["_id"]}))
    check('"net": "tads"' in p.text and '"widget": "9001"' in p.text, "Mini App page carries the network + widget id")
    check("w.tads.me/widget.js" in p.text and "window.tads.init" in p.text and "onAdsNotFound" in p.text
          and "onShowReward" in p.text and 'type:"fullscreen"' in p.text, "page: TADS fullscreen rewarded widget code")

    print("4) multi-ad link: every ad from the OTHER network (api_claim next)")
    await reset_user()
    S._data.update(ads_w_monetag=100, ads_w_tads=0)
    NEED[0] = 3
    await ads.gate(bot, UID, {"_id": "TOK", "ids": [1]})
    s = (await open_gates())[0]; sid = s["_id"]
    nets = [s["net"]]
    for i in range(2):
        await db.ads_col.update_one({"_id": sid}, {"$set": {"shown": True, "ad_seen": True}})
        use(sid)
        r = await ads.api_claim(MagicMock(app={"bot": bot}))
        check(r["ok"] and r["state"] == "next" and r["net"] != nets[-1], f"ad {i + 1} done -> next ad is {r.get('net')}")
        nets.append(r["net"])
    check(nets == ["monetag", "tads", "monetag"], f"3-ad link: {nets}")
    await db.ads_col.update_one({"_id": sid}, {"$set": {"shown": True, "ad_seen": True}})
    r = await ads.api_claim(MagicMock(app={"bot": bot}))
    await asyncio.sleep(0.02)
    check(r["state"] == "done" and delivered.count(UID) == 1, "after the 3rd ad: files delivered once")
    check(await ads.ads_today(UID) == 3, "3 verified ads counted on the daily counter")
    check((await ads.last_ad(UID))["net"] == "monetag", "last network = network of the last verified ad")
    ses = await doc(sid); check(ses["status"] == "done", "session consumed")
    r = await ads.api_claim(MagicMock(app={"bot": bot})); check(r["state"] == "done" and delivered.count(UID) == 1, "second claim: nothing more is sent")
    NEED[0] = 1

    print("5) daily AD CAP (both networks together)")
    await reset_user(); bot.send_message.reset_mock()
    S._data.update(ads_daily_cap=3, ads_min_gap=0)
    for n in ("monetag", "tads"):
        await ads.count_ad(UID, n)
    ok = await ads.gate(bot, UID, {"_id": "TOK", "ids": [1]})
    check(ok and len(await open_gates()) == 1, "2 of 3 used: gate still opens (1 + 2 <= 3)")
    await ads.count_ad(UID, "monetag")
    await db.ads_col.update_many({"uid": UID, "status": "open"}, {"$set": {"status": "expired"}})
    bot.send_message.reset_mock()
    ok = await ads.gate(bot, UID, {"_id": "TOK", "ids": [1]})
    txt = plain(bot.send_message.await_args.args[1]) if bot.send_message.await_args else ""
    check(ok is True and "AD LIMIT" in txt and "TOMORROW" in txt and not await open_gates(), "cap reached: message instead of an ad, returns True, no session")
    check(bot.send_message.await_args.kwargs.get("reply_markup") is None, "no Premium button while Premium is not on sale")
    real_ready, real_row = ads.premium.ready, ads.premium.row
    ads.premium.ready = lambda: True; ads.premium.row = lambda text=None: [[types.SimpleNamespace(text="PREMIUM")]]
    ok = await ads.gate(bot, UID, {"_id": "TOK", "ids": [1]})
    kw = bot.send_message.await_args.kwargs
    check(ok and "PREMIUM" in plain(bot.send_message.await_args.args[1]) and kw["reply_markup"].inline_keyboard[0][0].text == "PREMIUM",
          "Premium on sale: premium.row() under the message")
    ads.premium.ready, ads.premium.row = real_ready, real_row
    NEED[0] = 2
    await reset_user(); await ads.count_ad(UID, "tads"); await ads.count_ad(UID, "monetag")
    ok = await ads.gate(bot, UID, {"_id": "TOK", "ids": [1]})
    check(ok and not await open_gates(), "used 2 + need 2 > cap 3 -> blocked")
    NEED[0] = 1
    S._data["ads_daily_cap"] = 0
    ok = await ads.gate(bot, UID, {"_id": "TOK", "ids": [1]})
    check(ok and len(await open_gates()) == 1, "cap 0 = OFF")
    S._data["ads_daily_cap"] = 3
    check(await ads.ads_today(OTHER) == 0, "another user has his own counter")
    S._data["ads_admin_test"] = True; S._data["admins"] = [ADMIN]
    await ads.count_ad(ADMIN, "tads"); await ads.count_ad(ADMIN, "monetag"); await ads.count_ad(ADMIN, "tads")
    ok = await ads.gate(bot, ADMIN, {"_id": "TOK", "ids": [1]})
    check(ok and len(await open_gates(ADMIN)) == 1, "admin testing ads is exempt from the cap")
    S._data["ads_admin_test"] = False
    ok = await ads.gate(bot, ADMIN, {"_id": "TOK", "ids": [1]})
    check(ok is False, "admin without 'Test as admin': no ad at all (as before)")

    print("6) minimum gap between two ads")
    await reset_user(); S._data.update(ads_daily_cap=0, ads_min_gap=10)
    await ads.count_ad(UID, "tads")
    bot.send_message.reset_mock()
    ok = await ads.gate(bot, UID, {"_id": "TOK", "ids": [1]})
    txt = plain(bot.send_message.await_args.args[1]) if bot.send_message.await_args else ""
    check(ok is True and "NEXT AD IN" in txt and not await open_gates(), "ad 1 min ago -> wait message, no session")
    db.usage_col.d[f"lastnet:{UID}"]["t"] = time.time() - 11 * 60
    ok = await ads.gate(bot, UID, {"_id": "TOK", "ids": [1]})
    check(ok and len(await open_gates()) == 1 and (await open_gates())[0]["net"] == "monetag", "11 min later -> gate opens, other network (monetag)")
    await reset_user(); await ads.count_ad(UID, "tads"); S._data["ads_min_gap"] = 0
    ok = await ads.gate(bot, UID, {"_id": "TOK", "ids": [1]})
    check(ok and len(await open_gates()) == 1, "gap 0 = OFF")

    print("7) fallback: no-fill -> ONE switch to the other network, both no-fill -> old FALLBACK logic")
    S._data.update(ads_daily_cap=0, ads_min_gap=0, ads_nofill_free=False)
    check(ads.MAX_ATTEMPTS == 3, "MAX_ATTEMPTS = 3")
    for first, second, reasons in (("monetag", "tads", ("empty feed", "ads_not_found")), ("tads", "monetag", ("ads_not_found", "empty feed"))):
        sid = await mk_session(net=first, attempts=1, outcome_n=0)
        use(sid, {"reason": reasons[0]})
        r = await ads.api_fail(MagicMock())
        s = await doc(sid)
        check(r["state"] == "switch" and r["net"] == second and s["net"] == second and s["fails"] == 1 and s["status"] == "open",
              f"{first} no-fill -> switched to {second} in the same session, no error state")
        check(r.get("widget") == "9001" and r.get("zone") == "1111", "switch reply carries both ids")
        await db.ads_col.update_one({"_id": sid}, {"$set": {"attempts": 2}})        # the next attempt (counts as an attempt)
        use(sid, {"reason": reasons[1]})
        r = await ads.api_fail(MagicMock())
        check(r["state"] == "no_fallback", f"{second} no-fill too -> strict mode: no_fallback")
    S._data["ads_nofill_free"] = True
    sid = await mk_session(net="monetag", attempts=1)
    use(sid, {"reason": "empty feed"}); r = await ads.api_fail(MagicMock())
    await db.ads_col.update_one({"_id": sid}, {"$set": {"attempts": 2}})
    use(sid, {"reason": "ads_not_found"}); r = await ads.api_fail(MagicMock())
    s = await doc(sid)
    check(r["state"] == "ready" and r.get("fallback") and s["fallback"] is True, "both no-fill + nofill_free ON -> fallback files")
    check(await ads._fallback_used(UID) >= 1, "fallback counted per user per day")
    before = await ads.ads_today(UID)
    await db.ads_col.update_one({"_id": sid}, {"$set": {"shown": False}})
    use(sid); r = await ads.api_claim(MagicMock(app={"bot": bot})); await asyncio.sleep(0.02)
    check(r["state"] == "done" and await ads.ads_today(UID) == before, "fallback delivery does NOT count as an ad (cap counter)")
    S._data["ads_nofill_free"] = False
    sid = await mk_session(net="tads", attempts=1)
    use(sid, {"reason": "ad closed"}); r = await ads.api_fail(MagicMock())
    s = await doc(sid)
    check(r["state"] == "retry" and s["net"] == "tads" and s["fails"] == 0, "user closed the ad: no switch, no fail counted")
    sid = await mk_session(net="tads", attempts=1)
    use(sid, {"reason": "ads_not_found"}); await ads.api_fail(MagicMock())
    r = await ads.api_fail(MagicMock()); check(r["state"] == "no_attempt", "same outcome reported twice: counted once")
    sid = await mk_session(net="monetag", nets=["monetag"], tads="", attempts=1)       # only ONE network: old retry logic
    use(sid, {"reason": "empty feed"}); r = await ads.api_fail(MagicMock())
    check(r["state"] == "retry" and r["fails"] == 1, "single network: retry (no switch possible)")
    await db.ads_col.update_one({"_id": sid}, {"$set": {"attempts": 2}}); use(sid, {"reason": "timeout"}); r = await ads.api_fail(MagicMock())
    await db.ads_col.update_one({"_id": sid}, {"$set": {"attempts": 3}}); use(sid, {"reason": "timeout"}); r = await ads.api_fail(MagicMock())
    check(r["state"] == "no_fallback", "single network: 3 no-fills -> old fallback decision")

    print("8) attempts: counted, capped at MAX_ATTEMPTS, reply carries the network")
    sid = await mk_session(net="tads", attempts=0, attempt_started=0.0)
    use(sid, {"blocked": False}); r = await ads.api_attempt(MagicMock())
    check(r["ok"] and r["net"] == "tads" and r["widget"] == "9001" and r["n"] == 1, "attempt reply: net + widget")
    sid = await mk_session(net="tads", attempts=3, attempt_started=0.0)
    use(sid, {"blocked": False}); r = await ads.api_attempt(MagicMock())
    check(not r["ok"] and r["state"] == "too_many", "4th attempt refused")
    sid = await mk_session(net="tads", tads="", attempts=0, attempt_started=0.0)
    use(sid, {"blocked": False}); r = await ads.api_attempt(MagicMock())
    check(not r["ok"] and r["state"] == "closed", "TADS session without a widget id cannot start")

    print("9) MIN_AD_SECONDS applies to TADS too")
    sid = await mk_session(net="tads", attempts=1, outcome_n=0, attempt_started=time.time() - 1)
    use(sid); r = await ads.api_shown(MagicMock())
    check(r["state"] == "too_fast" and (await doc(sid))["shown"] is False, "reward callback after 1 s -> too_fast")
    sid = await mk_session(net="tads", attempts=1, outcome_n=0, attempt_started=time.time() - 8)
    use(sid); r = await ads.api_shown(MagicMock())
    check(r["state"] == "verifying", "after 8 s, webhook not here yet -> verifying (waits for the webhook)")
    check(not ads._verified(await doc(sid)), "TADS: never verified by the client alone (pv has no say)")
    await db.ads_col.update_one({"_id": sid}, {"$set": {"ad_seen": True}})
    check(ads._verified(await doc(sid)), "verified once the webhook set ad_seen")

    print("10) TADS webhook: matching rules")
    db.pb_col = PB()
    async def hook(q, body=None, method="POST"):
        return await ads.tads_webhook(wreq(q, body, method))
    def good(**kw): return {"telegram_id": str(UID), "widget_id": "9001", **kw}
    try:
        await hook({"secret": "nope"}, good()); bad = False
    except Exception:
        bad = True
    check(bad, "wrong secret -> 403")
    try:
        await hook({}, good()); bad = False
    except Exception:
        bad = True
    check(bad, "no secret -> 403")
    S._data["tads_secret"] = ""
    try:
        await hook({"secret": ""}, good()); bad = False
    except Exception:
        bad = True
    check(bad, "no secret configured -> 403 (never open)")
    S._data["tads_secret"] = "tsec"

    async def fresh(**over):
        db.pb_col = PB()
        base = dict(net="tads", attempts=1, outcome_n=0, attempt_started=time.time() - 10)
        base.update(over)
        return await mk_session(**base)
    sid = await fresh()
    r = await hook({"secret": "tsec"}, good())
    s = await doc(sid)
    check(r.text == "ok" and s["ad_seen"] is True and s["ad_value"] == "tads", "POST json body: telegram_id + widget_id -> ad_seen True")
    sid = await fresh()
    r = await hook({"secret": "tsec", "telegram_id": str(UID), "widget_id": "9001"}, None, "GET")
    check((await doc(sid))["ad_seen"] is True, "GET with the fields in the query works too")
    sid = await fresh()
    await hook({"secret": "tsec"}, {"data": {"telegram_id": UID, "widget_id": 9001}})
    check((await doc(sid))["ad_seen"] is True, "numbers / nested body are understood")
    sid = await fresh()
    await hook({"secret": "tsec"}, good(widget_id="1234"))
    check((await doc(sid))["ad_seen"] is False, "other widget id -> not matched")
    sid = await fresh()
    await hook({"secret": "tsec"}, good(telegram_id=str(OTHER)))
    check((await doc(sid))["ad_seen"] is False, "other user -> not matched")
    sid = await fresh()
    await hook({"secret": "tsec"}, {"widget_id": "9001"})
    check((await doc(sid))["ad_seen"] is False, "no telegram_id -> not matched")
    sid = await fresh(net="monetag")
    await hook({"secret": "tsec"}, good())
    check((await doc(sid))["ad_seen"] is False, "session net is monetag -> a TADS webhook never confirms it")
    sid = await fresh(status="done")
    await hook({"secret": "tsec"}, good())
    check((await doc(sid))["ad_seen"] is False, "closed session -> not matched")
    sid = await fresh(exp=time.time() - 5)
    await hook({"secret": "tsec"}, good())
    check((await doc(sid))["ad_seen"] is False, "expired session -> not matched")
    sid = await fresh(attempt_started=time.time() - 1)
    await hook({"secret": "tsec"}, good())
    check((await doc(sid))["ad_seen"] is False, "ad 'finished' in 1 s (< MIN_AD_SECONDS) -> not matched")
    sid = await fresh(attempts=0, attempt_started=0.0)
    await hook({"secret": "tsec"}, good())
    check((await doc(sid))["ad_seen"] is False, "no attempt running -> not matched")
    sid = await fresh(outcome_n=1)
    await hook({"secret": "tsec"}, good())
    check((await doc(sid))["ad_seen"] is False, "attempt already finished without a valid show -> not matched")
    sid = await fresh(outcome_n=1, shown=True)
    await hook({"secret": "tsec"}, good())
    check((await doc(sid))["ad_seen"] is True, "reward callback came first (shown), webhook after it -> matched")
    sid = await fresh()
    await hook({"secret": "tsec"}, good(event_type="click"))
    check((await doc(sid))["ad_seen"] is False, "a click never confirms the ad")

    print("11) TADS webhook: wakes the waiting status call, duplicates, stats")
    sid = await fresh()
    ads._seen[sid] = asyncio.Event()
    await hook({"secret": "tsec"}, good())
    check(ads._seen[sid].is_set(), "waiting /api/ad/status is woken by the event")
    ads._seen.clear()
    EARN.clear(); BSTAT.clear()
    sid = await fresh()
    await hook({"secret": "tsec"}, good()); await hook({"secret": "tsec"}, good()); await hook({"secret": "tsec"}, good())
    check(sum(e.get("t_imp", 0) for e in EARN) == 1, "same webhook 3x inside 30 s -> counted ONCE")
    check(not any("t_rev" in e for e in EARN), "no price in the webhook -> no revenue counted (n/a)")
    check(BSTAT and BSTAT[0][0] == "main" and BSTAT[0][1] == {"t_imp": 1}, "per-bot numbers (main)")
    await hook({"secret": "tsec"}, good(event_type="click"))
    check(sum(e.get("t_clk", 0) for e in EARN) == 1, "click counted in t_clk")
    await hook({"secret": "tsec"}, good(price="0.004", ad_id="x1"))
    check(abs(sum(e.get("t_rev", 0) for e in EARN) - 0.004) < 1e-9, "price in the webhook -> t_rev")
    old = ads._is_duplicate
    db.pb_col.d.clear()
    await hook({"secret": "tsec"}, good(ad_id="a")); await hook({"secret": "tsec"}, good(ad_id="b"))
    check(sum(e.get("t_imp", 0) for e in EARN) == 4, "different payloads are different views")
    sid = await mk_session(net="tads", bk=None, attempts=1, attempt_started=time.time() - 10)
    EARN.clear(); BSTAT.clear(); db.pb_col = PB()
    await db.ads_col.update_one({"_id": sid}, {"$set": {"bk": -1001, "tads": "7777"}})
    await hook({"secret": "tsec"}, good(widget_id="7777"))
    check(BSTAT and BSTAT[0][0] == -1001 and (await doc(sid))["ad_seen"] is True, "channel bot's own widget: matched, counted under that bot")

    print("12) Monetag postback still works (unchanged)")
    sid = await mk_session(net="monetag", attempts=1, shown=True, attempt_started=time.time() - 10)
    db.pb_col = PB()
    r = types.SimpleNamespace(query={"secret": "mainsec", "ymid": sid, "event_type": "impression", "telegram_id": str(UID),
                                     "estimated_price": "0.003", "zone_id": "1111"})
    await ads.postback(r)
    check((await doc(sid))["ad_seen"] is True and ads._verified(await doc(sid)), "Monetag postback verifies a Monetag session")
    check(any(e.get("rev") == 0.003 and e.get("imp") == 1 for e in EARN), "Monetag numbers stay in imp / rev (TADS uses t_*)")

    print("13) one open gate per user, one-time claim still hold")
    await reset_user(); S._data.update(ads_daily_cap=0, ads_min_gap=0)
    await ads.gate(bot, UID, {"_id": "TOK", "ids": [1]}); await ads.gate(bot, UID, {"_id": "TOK", "ids": [1]})
    check(len(await open_gates()) == 1, "second gate closes the first (one open gate per user)")

    print()
    print("ALL OK" if not fails else f"{len(fails)} FAILED")
    if fails:
        raise SystemExit(1)


asyncio.run(main())
