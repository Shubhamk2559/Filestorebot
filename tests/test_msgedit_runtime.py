"""Message Editor runtime + report -> permanent apply (telegram / mongo replaced by stubs).  Run: python3 tests/test_msgedit_runtime.py"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
for k, v in dict(BOT_TOKEN="1:x", API_ID="1", API_HASH="x", MONGO_URI="mongodb://x", OWNER_ID="1").items():
    os.environ.setdefault(k, v)


class BadRequest(Exception):
    pass


class ExtBot:
    sent = []

    async def send_message(self, chat_id, text, *a, **kw):
        if "REFUSE" in text.translate({ord(v): k for k, v in __import__("utils.ui", fromlist=["x"])._FONT.items()}):
            raise BadRequest("Can't parse entities: unsupported start tag")
        ExtBot.sent.append(("send", chat_id, text))

    async def edit_message_text(self, text, *a, **kw):
        ExtBot.sent.append(("edit", kw.get("chat_id"), text))

    async def edit_message_caption(self, *a, **kw):
        ExtBot.sent.append(("cap", kw.get("chat_id"), kw.get("caption")))

    async def answer_callback_query(self, callback_query_id, text=None, *a, **kw):
        ExtBot.sent.append(("ans", None, text))

    async def send_photo(self, chat_id, photo, *a, **kw):
        ExtBot.sent.append(("photo", chat_id, kw.get("caption")))


tg = types.ModuleType("telegram"); err = types.ModuleType("telegram.error"); ext = types.ModuleType("telegram.ext")
err.BadRequest, ext.ExtBot = BadRequest, ExtBot
sys.modules.update({"telegram": tg, "telegram.error": err, "telegram.ext": ext})


class FakeSettings:
    def __init__(self):
        self.d = {"msg_on": True, "msg_overrides": {}, "admins": []}

    def get(self, k):
        return self.d.get(k)

    async def set(self, k, v):
        self.d[k] = v


db = types.ModuleType("database"); dbdb = types.ModuleType("database.db")
dbdb.settings = FakeSettings()
db.db = dbdb
sys.modules.update({"database": db, "database.db": dbdb})
helpers = types.ModuleType("utils.helpers")
helpers.is_admin = lambda uid: uid == 1
sys.modules["utils.helpers"] = helpers

from utils import msgcatalog as C, msgedit as ME, ui  # noqa: E402

fails = []


def check(c, m):
    if not c:
        fails.append(m)


async def main():
    S = dbdb.settings
    ME.load()
    ME.install()
    bot = ExtBot()
    panel = ui.styled(ui.head("⚙️", "Admin Control Panel", "SELECT AN OPTION TO MANAGE YOUR BOT."))
    e = next(x for x in ME.ENTRIES.values() if x.file == "handlers/admin.py" and x.skeleton == "SELECT AN OPTION TO MANAGE YOUR BOT.")
    t = next(x for x in ME.ENTRIES.values() if x.file == "handlers/admin.py" and x.skeleton == "Admin Control Panel")

    await bot.send_message(1, panel)
    check(ExtBot.sent[-1][2] == panel, "text changed although nothing is edited")
    check(e.id in ME.RECENT, "admin chat: text not tracked in Recent")

    await ME.set_override(e.id, "PICK ONE, BOSS.", 1)
    await ME.set_override(t.id, "Boss Panel", 1)
    await bot.send_message(1, panel)
    check("𝗣𝗜𝗖𝗞 𝗢𝗡𝗘" in ExtBot.sent[-1][2] and "BOSS PANEL" in ExtBot.sent[-1][2], f"send not edited: {ExtBot.sent[-1]}")
    await bot.edit_message_text(panel, chat_id=1, message_id=5)
    check("BOSS PANEL" in ExtBot.sent[-1][2], "edit_message_text not edited")
    await bot.send_photo(2, b"x", caption=panel)
    check("BOSS PANEL" in ExtBot.sent[-1][2], "photo caption not edited")
    await bot.edit_message_caption(chat_id=1, message_id=3, caption=panel)
    check("BOSS PANEL" in ExtBot.sent[-1][2], "edit_message_caption not edited")
    await bot.answer_callback_query("q", text="SELECT AN OPTION TO MANAGE YOUR BOT.", show_alert=True)
    check(ExtBot.sent[-1][2] == "PICK ONE, BOSS.", f"popup: {ExtBot.sent[-1]}")

    ME.BYPASS.set(True)
    await bot.send_message(1, panel)
    check(ExtBot.sent[-1][2] == panel, "bypass ignored")
    ME.BYPASS.set(False)

    await S.set("msg_on", False)
    await bot.send_message(1, panel)
    check(ExtBot.sent[-1][2] == panel, "editor OFF still edits")
    await S.set("msg_on", True)

    await ME.set_override(e.id, "REFUSE ME", 1)                   # Telegram refuses -> original goes out
    await bot.send_message(1, panel)
    check(ExtBot.sent[-1][2] == panel and ME.LAST_ERROR["ts"], "no fallback to the original text")
    await ME.set_override(e.id, "PICK ONE, BOSS.", 1)

    txt, js = ME.build_report()
    rep = json.loads(js)
    check(rep["count"] == 2 and "BEFORE:" in txt and "AFTER:" in txt and "handlers/admin.py" in txt, "report content")
    return js


js = asyncio.run(main())

# ---- report -> apply_report.py (dry run, then --write) on a copy of the project
tmp = tempfile.mkdtemp()
try:
    for d in ("handlers", "utils", "tools", "database"):
        shutil.copytree(f"{ROOT}/{d}", f"{tmp}/{d}", ignore=shutil.ignore_patterns("__pycache__"))
    open(f"{tmp}/report.json", "w", encoding="utf-8").write(js)
    r = subprocess.run([sys.executable, "tools/apply_report.py", "report.json"], cwd=tmp, capture_output=True, text=True)
    check(r.returncode == 0 and "would change: 2" in r.stdout, f"dry run: {r.stdout} {r.stderr}")
    r = subprocess.run([sys.executable, "tools/apply_report.py", "report.json", "--write"], cwd=tmp, capture_output=True, text=True)
    check(r.returncode == 0 and "written: 2" in r.stdout, f"write: {r.stdout} {r.stderr}")
    src = open(f"{tmp}/handlers/admin.py", encoding="utf-8").read()
    check("PICK ONE, BOSS." in src and "Boss Panel" in src, "new texts are not in the source")
    compile(src, "admin.py", "exec")
    r = subprocess.run([sys.executable, "tools/apply_report.py", "report.json", "--write"], cwd=tmp, capture_output=True, text=True)
    check("written: 0" in r.stdout, f"second run must be a no-op: {r.stdout}")
finally:
    shutil.rmtree(tmp, ignore_errors=True)

if fails:
    print("FAILED:\n" + "\n".join(fails))
    sys.exit(1)
print("ALL MESSAGE EDITOR RUNTIME TESTS PASSED")
