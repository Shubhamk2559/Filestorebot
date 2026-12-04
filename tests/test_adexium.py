"""
tests/test_adexium.py - 4th ad network ADEXIUM (rewarded interstitial, no server callback: confirmed by the Mini App report).
Reuses the in-memory Mongo / Telegram stubs of test_channel_opts.py. Run:  python tests/test_adexium.py
"""
import asyncio, os, secrets, time, types
from unittest.mock import AsyncMock, MagicMock

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, "test_channel_opts.py"), encoding="utf-8").read()
exec(compile(src.split("fails = []")[0], "test_channel_opts_preamble", "exec"))   # stubs + fake Mongo + imports

db.pb_col = Col(); db.ads_col = Col(); db.usage_col = Col(); db.earn_col = Col(); db.stats_col = Col()
from utils import ads  # noqa: E402
import config  # noqa: E402

fails = []
def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        fails.append(msg)

UID = 777
config.BASE_URL = "https://x.example"
ads.mini_app_ready = lambda: True
ads._reply = lambda **kw: kw
ads.web.Response = lambda **kw: types.SimpleNamespace(**kw)
S._data.update(ads_enabled=True, ads_zone="1111", ads_secret="mainsec", ads_postback=True, ads_block_adblock=False,
               ads_tries=3, ads_nofill_free=False, tads_widget="", adsun_block="", adexium_widget="wid-main-1",
               adexium_enabled=True, monetag_enabled=True, ads_daily_cap=0, ads_min_gap=0,
               ads_w_monetag=0, ads_w_tads=0, ads_w_adsun=0, ads_w_adexium=100)
chans = {-1001: {"_id": -1001, "title": "A", "bot": {"token": "7:" + "A" * 35, "username": "abot", "adexium": "wid-chan-9"}},
         -1002: {"_id": -1002, "title": "B", "bot": {"token": "8:" + "B" * 35, "username": "bbot"}}}
async def get_ch(cid): return chans.get(cid)
db.ap_get_channel = get_ch
EARN, BSTAT = [], []
async def earn(**f): EARN.append(f)
async def bstat(key, **f): BSTAT.append((key, f))
async def noop(*a, **k): return None
db.earn_inc, db.bot_stat_inc, db.stat_inc = earn, bstat, noop
async def need(l): return 1
db.link_ads = need
bot = MagicMock(); bot.token, bot.username, bot.id = config.BOT_TOKEN, "mainbot", 1
bot.send_message = AsyncMock(return_value=MagicMock(message_id=9)); bot.delete_message = AsyncMock()
delivered = []
async def fake_deliver(b, s): delivered.append(s["uid"])
ads._deliver_after_ad = fake_deliver


def wreq(q):
    r = MagicMock(); r.query = q; r.method = "GET"
    return r

async def mk_session(**over):
    sid = secrets.token_hex(12)
    d = {"_id": sid, "uid": UID, "token": "TOK", "status": "open", "created": time.time(), "exp": time.time() + 1800,
         "need": 1, "done_n": 0, "attempts": 1, "fails": 0, "outcome_n": 0, "attempt_started": time.time() - 10,
         "ad_seen": False, "shown": False, "fallback": False, "blocked": False, "probe_at": time.time(), "bk": None,
         "zk": "main", "zone": "1111", "sdk": "https://s", "pv": True, "net": "adexium", "nets": ["monetag", "adexium"],
         "tads": "", "adsun": "", "adexium": "wid-main-1", "switches": 0, "nf_nets": []}
    d.update(over)
    await db.ads_col.insert_one(d)
    return sid

def use(sid, body=None):
    async def fake_auth(request):
        return (body or {}), await db.ads_col.find_one({"_id": sid})
    ads._auth = fake_auth


async def main():
    print("1) which networks are usable (resolve)")
    r = await ads.resolve(None)
    check(r["nets"] == ["monetag", "adexium"] and r["adexium"] == "wid-main-1", "main: Monetag + Adexium, WID carried")
    S._data["adexium_widget"] = ""
    check((await ads.resolve(None))["nets"] == ["monetag"], "no WID -> Adexium is never used")
    S._data["adexium_widget"] = "wid-main-1"; S._data["adexium_enabled"] = False
    check((await ads.resolve(None))["nets"] == ["monetag"], "Adexium switched OFF -> skipped")
    S._data["adexium_enabled"] = True
    check((await ads.resolve(-1001))["adexium"] == "wid-chan-9", "channel bot: its OWN WID")
    check((await ads.resolve(-1002))["adexium"] == "wid-main-1", "channel bot without own WID: main WID")
    check(ads._wid_ok("0b1c-22_x") == "0b1c-22_x" and ads._wid_ok("bad id!") == "" and ads._wid_ok("") == "", "WID validation")

    print("2) rotation: Adexium is the 4th step of the cycle")
    check(ads.NETS == ("monetag", "tads", "adsun", "adexium"), "NETS order")
    allx = list(ads.NETS)
    check([ads.other_net(allx, c) for c in allx] == ["tads", "adsun", "adexium", "monetag"], "cycle goes through all four")
    check(ads.other_net(["monetag", "adexium"], "monetag") == "adexium" and ads.other_net(["monetag", "adexium"], "adexium") == "monetag",
          "unusable networks are skipped")
    check(all([await ads.pick_network(UID, None) == "adexium" for _ in range(20)]), "weight 0/0/0/100 -> first ad Adexium")

    print("3) gate + page carry the WID")
    ok = await ads.gate(bot, UID, {"_id": "TOK", "ids": [1]})
    s = [d for d in db.ads_col.d.values() if d["uid"] == UID and d["status"] == "open"][0]
    check(ok and s["net"] == "adexium" and s["adexium"] == "wid-main-1", "session: net adexium + WID")
    p = await ads.page(wreq({"s": s["_id"]}))
    check('"net": "adexium"' in p.text and '"wid": "wid-main-1"' in p.text and "cdn.tgads.space/assets/js/adexium-widget.min.js" in p.text,
          "page boot: network + WID + SDK url")
    check("new window.AdexiumWidget" in p.text and "requestRewardedAd" in p.text and "adPlaybackCompleted" in p.text
          and "showAdexium" in p.text and 'cfg.net==="adexium"' in p.text, "page: Adexium init / rewarded request / completed event")

    print("4) shown -> verified without any callback, counted once")
    sid = await mk_session(); use(sid)
    check(not ads._verified(await db.ads_col.find_one({"_id": sid})), "not verified before the Mini App reports a watched ad")
    EARN.clear(); BSTAT.clear()
    r = await ads.api_shown(None)
    check(r["state"] == "ready", "api_shown -> ready (Adexium needs no postback)")
    check(EARN == [{"x_imp": 1}] and BSTAT == [("main", {"x_imp": 1})], "x_imp counted once (all bots + this bot)")
    r = await ads.api_shown(None)
    check(r["state"] == "no_attempt" and len(EARN) == 1, "a repeated report is not counted twice")
    sid = await mk_session(attempt_started=time.time() - 1); use(sid); EARN.clear()
    r = await ads.api_shown(None)
    check(r["state"] == "too_fast" and not EARN, "ad 'finished' in 1 s -> too_fast, not counted, not verified")
    sid = await mk_session(bk=-1001); use(sid); EARN.clear(); BSTAT.clear()
    await ads.api_shown(None)
    check(BSTAT == [(-1001, {"x_imp": 1})], "channel-bot session counts for that channel bot")

    print("5) claim delivers the files once")
    sid = await mk_session(); use(sid); await ads.api_shown(None); delivered.clear()
    r = await ads.api_claim(types.SimpleNamespace(app={"bot": bot}))
    await asyncio.sleep(0.05)
    check(r["state"] == "done" and delivered == [UID], "claim -> files delivered")
    check(await ads.ads_today(UID) >= 1 and (await ads.last_ad(UID)).get("net") == "adexium", "counts toward the daily cap, last net = adexium")

    print("6) no-fill on Adexium -> next network; user closing the ad is no no-fill")
    sid = await mk_session(); use(sid, {"reason": "ads_not_found"})
    r = await ads.api_fail(None)
    check(r["state"] == "switch" and r["net"] == "monetag", "ads_not_found -> switch to Monetag")
    sid = await mk_session(); use(sid, {"reason": "ad closed"})
    r = await ads.api_fail(None)
    check(r["state"] == "retry", "'ad closed' -> retry on the same network")
    sid = await mk_session(); use(sid, {"reason": "network error"})
    check((await ads.api_fail(None))["state"] == "switch", "requestAdError ('network error') counts as no-fill")

    print("7) totals + config reply")
    import datetime as dt_
    class EC:
        def find(self, q):
            docs = [{"_id": str(dt_.datetime.now(dt_.timezone.utc).date()), "x_imp": 6, "imp": 2},
                    {"_id": "2020-01-01", "x_imp": 100}]
            async def gen():
                for d in docs: yield d
            return gen()
    db.earn_col = EC()
    t = await ads.net_totals("adexium")
    check(t["today"]["imp"] == 6 and t["all"]["imp"] == 106, "net_totals(adexium) reads x_*")
    cfg = ads._cfg_of({"net": "adexium", "adexium": "w1"})
    check(cfg["wid"] == "w1" and cfg["adexium_js"] == ads.ADEXIUM_JS, "_cfg_of carries WID + SDK url")

    print()
    print("ALL OK" if not fails else f"{len(fails)} FAILED")
    if fails:
        raise SystemExit(1)

asyncio.run(main())
