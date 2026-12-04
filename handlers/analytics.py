"""
handlers/analytics.py
Earnings screens of the admin panel (owner only).

  Panel -> 💰 Monetization -> 📈 Earnings
      summary         Today / 7 days / 30 days / All time earned + eCPM
      📅 Daily        last 14 days        🗓 Monthly   last 12 months
      🏆 Top Links    most opened links   📊 Traffic   views, ads, clicks, users ...
      🤖 By Bot       the main bot and every Autoposter channel's own bot, each with its own earnings
      🌐 By Network   Monetag vs TADS vs Adsun vs Adexium: impressions, clicks, revenue, CPM

Where the numbers come from
  * earnings, ads shown, clicks   Monetag postback (estimated_price) - counted per day from the moment
                                  this feature is deployed. Monetag's own dashboard has the final payout.
                                  TADS webhook: ads shown + clicks; revenue only if TADS sends a price, else "n/a".
                                  Adsun Reward URL: verified ads watched (a_imp); revenue only if Adsun sends a price, else "n/a".
                                  Adexium: no server callback; ads watched (x_imp) are counted when the Mini App reports a finished ad (revenue: see Adexium dashboard).
  * 🌐 By Network                 the same numbers split per ad network (Monetag / TADS / Adsun / Adexium) with the CPM of each
  * views, ad gates, verified...  counted per day by the bot (collection daily_stats)
  * new users, links, files       computed from the existing data, so their history is complete
"""
import datetime as dt
import html
import logging

from database import db
from handlers.admin import action, show
from utils import ads
from utils.helpers import owner_only
from utils.keyboards import grid, kb, ub
from utils.ui import table as _table

log = logging.getLogger(__name__)
TZ_NAME = "Asia/Kolkata"


# ------------------------------------------------------------------ formatting
def _n(x) -> str:
    x = int(x or 0)
    if x < 1000:
        return str(x)
    if x < 10000:
        return f"{x / 1000:.1f}k"
    if x < 1_000_000:
        return f"{x / 1000:.0f}k"
    return f"{x / 1_000_000:.1f}M"


def _m(x) -> str:
    x = float(x or 0)
    if x < 1000:
        return f"${x:,.2f}"
    return f"${x / 1000:.1f}k"


# ------------------------------------------------------------------ data
def _today() -> dt.date:
    return dt.datetime.now(db.LIMIT_TZ).date()


def _since_ts(day: dt.date) -> float:
    return dt.datetime.combine(day, dt.time.min, tzinfo=db.LIMIT_TZ).timestamp()


async def _per_period(col, field: str, since: float, fmt: str) -> dict:
    """{'2026-11-14': count} grouped in IST from a unix-time field (users.joined, links.created, files.date)."""
    pipe = [
        {"$match": {field: {"$gte": since}}},
        {"$group": {"_id": {"$dateToString": {"format": fmt, "timezone": TZ_NAME,
                                              "date": {"$toDate": {"$multiply": [f"${field}", 1000]}}}},
                    "n": {"$sum": 1}}},
    ]
    try:
        return {d["_id"]: d["n"] async for d in col.aggregate(pipe)}
    except Exception:
        log.exception("Analytics aggregation failed")
        return {}


EARN = ("rev", "imp", "clk", "valued", "t_rev", "t_imp", "t_clk", "a_rev", "a_imp", "a_clk", "x_rev", "x_imp", "x_clk")   # earning numbers (t_* = TADS, a_* = Adsun, x_* = Adexium, the others Monetag): counted per UTC day; the rest per IST day


def _today_utc() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


def _range_utc(n: int):
    t = _today_utc()
    return [t - dt.timedelta(days=i) for i in range(n)]


async def _daily_docs(first: str = "") -> dict:
    q = {"_id": {"$gte": first}} if first else {}
    docs = {d["_id"]: d async for d in db.stats_col.find(q)}
    async for e in db.earn_col.find(q):                    # days tracked in UTC replace the old IST earning numbers
        x = docs.setdefault(e["_id"], {"_id": e["_id"]})
        for f in EARN:
            x[f] = e.get(f, 0) or 0
    return docs


def _sum(docs: dict, days, field: str):
    if field in EARN:                                      # "today", "7 days"... for earnings are UTC days
        days = _range_utc(len(days))
    return sum(docs.get(str(d), {}).get(field, 0) or 0 for d in days)


def _revs(docs: dict, days) -> float:
    """Revenue of ALL networks (TADS / Adsun only count when they really send a price)."""
    return _sum(docs, days, "rev") + _sum(docs, days, "t_rev") + _sum(docs, days, "a_rev") + _sum(docs, days, "x_rev")


def _imps(docs: dict, days) -> float:
    return _sum(docs, days, "imp") + _sum(docs, days, "t_imp") + _sum(docs, days, "a_imp") + _sum(docs, days, "x_imp")


def _sum_map(m: dict, days) -> int:
    return sum(m.get(str(d), 0) for d in days)


def _range(n: int):
    t = _today()
    return [t - dt.timedelta(days=i) for i in range(n)]


# ------------------------------------------------------------------ screens
def _kb(active: str = ""):
    return kb(grid([("📅 Daily", "adm:an:d"), ("🗓 Monthly", "adm:an:m"),
                    ("🏆 Top Links", "adm:an:t"), ("📊 Traffic", "adm:an:x"), ("🤖 By Bot", "adm:an:b"),
                    ("🌐 By Network", "adm:an:n"),
                    ("🔄 Refresh", f"adm:an:{active}" if active else "adm:an"), ("📺 Ads", "adm:ads")]),
              ub("🔙 Back", "adm:monet"))


@action("an")
@owner_only
async def a_an(update, context, args):
    view = args[0] if args else ""
    if view == "d":
        await _daily(update)
    elif view == "m":
        await _monthly(update)
    elif view == "t":
        await _top(update)
    elif view == "x":
        await _traffic(update)
    elif view == "b":
        await _by_bot(update, context)
    elif view == "n":
        await _by_network(update)
    else:
        await _summary(update)


async def _summary(update):
    d30 = _range(30)
    docs = await _daily_docs(str(d30[-1]))
    all_docs = await _daily_docs()
    tot_rev = sum((d.get("rev", 0) or 0) + (d.get("t_rev", 0) or 0) + (d.get("a_rev", 0) or 0) + (d.get("x_rev", 0) or 0) for d in all_docs.values())
    tot_imp = sum((d.get("imp", 0) or 0) + (d.get("t_imp", 0) or 0) + (d.get("a_imp", 0) or 0) + (d.get("x_imp", 0) or 0) for d in all_docs.values())
    rev30, imp30 = _revs(docs, d30), _sum(docs, d30, "imp")      # eCPM = Monetag only (TADS / Adsun send no price)
    views30 = _sum(docs, d30, "views")
    ecpm = _m(_sum(docs, d30, "rev") / imp30 * 1000) if imp30 else "—"
    per_view = _m(rev30 / views30) if views30 else "—"
    rows = [["TODAY", _m(_revs(docs, _range(1)))],
            ["7 DAYS", _m(_revs(docs, _range(7)))],
            ["30 DAYS", _m(rev30)],
            ["ALL TIME", _m(tot_rev)]]

    note = ""
    if not (ads.zone() or await db.ap_channels_col.count_documents({"bot.zone": {"$exists": True, "$ne": ""}})) \
            or not ads.mini_app_ready():
        note = "\n⚠️ ADS ARE NOT SET UP YET."
    elif tot_imp and not tot_rev:
        note = "\n⚠️ NO PRICE RECEIVED YET. CHECK THE POSTBACK URL IN 📺 ADS."
    elif not tot_imp:
        note = "\nℹ️ NO AD POSTBACKS YET."

    await show(
        update,
        "📈 <b>EARNINGS</b>\n\n"
        + _table(rows, [10, 10]) +
        f"🎯 eCPM ▸ <b>{ecpm}</b> · PER VIEW ▸ <b>{per_view}</b>\n"
        "<i>MONETAG ESTIMATE · DAYS CHANGE AT 12:00 UTC (5:30 AM IST), LIKE MONETAG.</i>"
        "\n<i>ALL BOTS TOGETHER (MAIN + CHANNEL BOTS). 🤖 BY BOT SHOWS EACH ONE.</i>" + note,
        _kb(),
    )


async def _traffic(update):
    d30 = _range(30)
    docs = await _daily_docs(str(d30[-1]))
    since = _since_ts(d30[-1])
    users30 = await _per_period(db.users_col, "joined", since, "%Y-%m-%d")
    links30 = await _per_period(db.links_col, "created", since, "%Y-%m-%d")
    files30 = await _per_period(db.files_col, "date", since, "%Y-%m-%d")
    all_docs = await _daily_docs()
    tot = {k: sum(d.get(k, 0) or 0 for d in all_docs.values())
           for k in ("imp", "clk", "views", "gates", "verified", "fallback", "blocked", "t_imp", "t_clk", "a_imp", "x_imp")}
    st = await ads.get_stats()                              # lifetime ad counters (older than daily tracking)
    views_all = 0
    try:
        async for r in db.links_col.aggregate([{"$group": {"_id": None, "v": {"$sum": "$views"}}}]):
            views_all = r["v"]
    except Exception:
        pass
    n_users, n_links, n_files = (await db.users_col.count_documents({}), await db.links_col.count_documents({}),
                                 await db.files_col.count_documents({}))
    cols = [_range(1), _range(7), d30]

    def row(label, f_docs, all_val):
        return [label] + [_n(f_docs(c)) for c in cols] + [_n(all_val)]

    rows = [["", "TODAY", "7D", "30D", "ALL"],
            row("VIEWS", lambda c: _sum(docs, c, "views"), max(views_all, tot["views"])),
            row("ADS", lambda c: _imps(docs, c), tot["imp"] + tot["t_imp"] + tot["a_imp"] + tot["x_imp"]),
            row("CLICKS", lambda c: _sum(docs, c, "clk") + _sum(docs, c, "t_clk"), tot["clk"] + tot["t_clk"]),
            row("GATES", lambda c: _sum(docs, c, "gates"), tot["gates"]),
            row("VERIFIED", lambda c: _sum(docs, c, "verified"), max(st.get("verified", 0), tot["verified"])),
            row("FREE", lambda c: _sum(docs, c, "fallback"), max(st.get("fallback", 0), tot["fallback"])),
            row("BLOCKED", lambda c: _sum(docs, c, "blocked"), max(st.get("blocked", 0), tot["blocked"])),
            row("USERS", lambda c: _sum_map(users30, c), n_users),
            row("LINKS", lambda c: _sum_map(links30, c), n_links),
            row("FILES", lambda c: _sum_map(files30, c), n_files)]
    await show(update, "📊 <b>TRAFFIC</b>\n\n" + _table(rows, [9, 7, 6, 6, 6]), _kb("x"))


def _ai(d: dict) -> int:
    """Ads shown of one bot, all networks (Monetag imp + TADS t_imp + Adsun a_imp + Adexium x_imp)."""
    return int(d.get("imp", 0) or 0) + int(d.get("t_imp", 0) or 0) + int(d.get("a_imp", 0) or 0) + int(d.get("x_imp", 0) or 0)


async def _by_bot(update, context):
    """Earnings of every bot on its own: the main bot and each Autoposter channel's own bot (last 30 UTC days)."""
    rows = [["BOT", "EARNED", "ADS", "VIEWS", "USERS"]]
    m = await db.bot_stat_sum("main", 30)
    rows.append(["MAIN", _m(m.get("rev")), _n(_ai(m)), _n(m.get("views")), _n(await db.users_col.count_documents({}))])
    total = float(m.get("rev", 0) or 0)
    for ch in await db.ap_bot_channels():
        c = await db.bot_stat_sum(ch["_id"], 30)
        total += float(c.get("rev", 0) or 0)
        name = "@" + (db.chan_bot(ch).get("username") or "?")
        rows.append([name[:12], _m(c.get("rev")), _n(_ai(c)), _n(c.get("views")),
                     _n(await db.bot_user_count(ch["_id"]))])
    await show(update,
               "🤖 <b>EARNINGS BY BOT (30 DAYS)</b>\n\n" + _table(rows, [13, 8, 7, 7, 7]) +
               f"TOTAL ▸ <b>{_m(total)}</b>\n<i>EACH BOT USES ITS OWN MONETAG ZONE. A CHANNEL BOT WITHOUT A ZONE COUNTS UNDER MAIN. "
               "UTC DAYS.</i>", _kb("b"))


def _net_rows(docs: dict, days) -> list:
    """[[network, impressions, clicks, revenue, CPM]] for the given days. TADS / Adsun revenue / CPM = n/a when they sent no price;
    Adsun has no click callback (clicks = n/a)."""
    m_imp, m_clk, m_rev = _sum(docs, days, "imp"), _sum(docs, days, "clk"), _sum(docs, days, "rev")
    t_imp, t_clk, t_rev = _sum(docs, days, "t_imp"), _sum(docs, days, "t_clk"), _sum(docs, days, "t_rev")
    a_imp, a_rev = _sum(docs, days, "a_imp"), _sum(docs, days, "a_rev")
    x_imp, x_rev = _sum(docs, days, "x_imp"), _sum(docs, days, "x_rev")
    return [["MONETAG", _n(m_imp), _n(m_clk), _m(m_rev), _m(m_rev / m_imp * 1000) if m_imp and m_rev else "n/a"],
            ["TADS", _n(t_imp), _n(t_clk), _m(t_rev) if t_rev else "n/a", _m(t_rev / t_imp * 1000) if t_imp and t_rev else "n/a"],
            ["ADSUN", _n(a_imp), "n/a", _m(a_rev) if a_rev else "n/a", _m(a_rev / a_imp * 1000) if a_imp and a_rev else "n/a"],
            ["ADEXIUM", _n(x_imp), "n/a", _m(x_rev) if x_rev else "n/a", _m(x_rev / x_imp * 1000) if x_imp and x_rev else "n/a"]]


async def _by_network(update):
    """Monetag vs TADS vs Adsun vs Adexium: ads shown, clicks, revenue and CPM (per 1000 ads). Days = UTC, like the earnings."""
    d30 = _range(30)
    docs = await _daily_docs(str(d30[-1]))
    head_row = ["NETWORK", "ADS", "CLICKS", "EARNED", "CPM"]
    w = [8, 6, 7, 8, 8]
    await show(update,
               "🌐 <b>EARNINGS BY NETWORK</b>\n\n<b>TODAY</b>\n" + _table([head_row] + _net_rows(docs, _range(1)), w)
               + "<b>30 DAYS</b>\n" + _table([head_row] + _net_rows(docs, d30), w) +
               "<i>CPM = EARNINGS PER 1000 ADS. TADS: ADS AND CLICKS COME FROM ITS WEBHOOK; ADSUN: ADS COME FROM ITS REWARD URL "
               "(NO CLICKS); ADEXIUM: ADS = FINISHED ADS REPORTED BY THE MINI APP (NO CLICKS, NO PRICE). EARNED / CPM SHOW n/a WHEN A NETWORK SENDS NO PRICE (SEE ITS DASHBOARD). UTC DAYS.</i>", _kb("n"))


async def _daily(update):
    days = _range(14)
    docs = await _daily_docs(str(days[-1]))
    since = _since_ts(days[-1])
    users = await _per_period(db.users_col, "joined", since, "%Y-%m-%d")
    rows = [["DATE", "EARNED", "VIEWS", "ADS", "USERS"]]
    for d in days:
        x = docs.get(str(d), {})
        rows.append([d.strftime("%d %b"), _m((x.get("rev") or 0) + (x.get("t_rev") or 0) + (x.get("a_rev") or 0) + (x.get("x_rev") or 0)), _n(x.get("views")),
                     _n((x.get("imp") or 0) + (x.get("t_imp") or 0) + (x.get("a_imp") or 0) + (x.get("x_imp") or 0)),
                     _n(users.get(str(d), 0))])
    await show(update, "📅 <b>LAST 14 DAYS</b>\n\n" + _table(rows, [7, 8, 7, 7, 7]), _kb("d"))


async def _monthly(update):
    t = _today()
    months = []
    y, m = t.year, t.month
    for _ in range(12):
        months.append(f"{y}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    first = months[-1] + "-01"
    docs = await _daily_docs(first)
    since = _since_ts(dt.date.fromisoformat(first))
    users = await _per_period(db.users_col, "joined", since, "%Y-%m")
    agg = {}
    for day, x in docs.items():
        a = agg.setdefault(day[:7], {"rev": 0, "views": 0, "imp": 0, "t_rev": 0, "t_imp": 0, "a_rev": 0, "a_imp": 0, "x_rev": 0, "x_imp": 0})
        for k in a:
            a[k] += x.get(k, 0) or 0
    rows = [["MONTH", "EARNED", "VIEWS", "ADS", "USERS"]]
    for mo in months:
        a = agg.get(mo, {})
        label = dt.date.fromisoformat(mo + "-01").strftime("%b %y")
        rows.append([label, _m((a.get("rev") or 0) + (a.get("t_rev") or 0) + (a.get("a_rev") or 0) + (a.get("x_rev") or 0)), _n(a.get("views")),
                     _n((a.get("imp") or 0) + (a.get("t_imp") or 0) + (a.get("a_imp") or 0) + (a.get("x_imp") or 0)), _n(users.get(mo, 0))])
    await show(update, "🗓 <b>LAST 12 MONTHS</b>\n\n" + _table(rows, [7, 8, 7, 7, 7]), _kb("m"))


async def _top(update):
    top = await db.links_col.find({"views": {"$gt": 0}}).sort("views", -1).limit(10).to_list(10)
    if not top:
        text = "🏆 <b>TOP LINKS</b>\n\nNO LINK HAS BEEN OPENED YET."
    else:
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}
        lines = [f"{medal.get(i, f'{i}.')} {html.escape((l.get('label') or 'Link')[:30])} ▸ <b>{_n(l.get('views'))}</b>"
                 for i, l in enumerate(top, 1)]
        text = "🏆 <b>TOP LINKS</b>\n\n" + "\n".join(lines)
    await show(update, text, _kb("t"))
