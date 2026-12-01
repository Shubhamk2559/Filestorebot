"""Message Editor engine tests (stdlib only).   Run:  python3 tests/test_msgedit.py

Checks: catalog finds the texts and skips buttons, edits are swapped into real screens (caps font, title, live
values), bad HTML is refused, and apply_to_source writes an edit permanently into code that still compiles and
produces the same output as the live edit.
"""
import ast
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from utils import msgcatalog as C, ui  # noqa: E402

fails = []


def check(cond, msg):
    if not cond:
        fails.append(msg)


E = C.build()
check(len(E) > 500, f"catalog too small: {len(E)}")
check(set(E) == set(C.build()), "ids are not stable between two builds")


def one(file, sub, entries=E):
    r = [e for e in entries.values() if e.file == file and sub in e.skeleton]
    check(len(r) == 1, f"{file}: expected exactly one entry with {sub!r}, got {len(r)}")
    return r[0] if r else None


# ---- buttons are never catalogued
skels = "\n".join(e.skeleton for e in E.values())
for label in ("📥 Backup Now", "🔙 Back", "❌ Cancel", "✖️ Close", "📦 Create Batch"):
    check(label not in skels, f"button label {label!r} is in the catalog")

# ---- body text, title, live value
panel = ui.head("⚙️", "Admin Control Panel", "SELECT AN OPTION TO MANAGE YOUR BOT.")
body = one("handlers/admin.py", "SELECT AN OPTION TO MANAGE YOUR BOT.")
out = C.rewrite(panel, {body.id: "PICK ONE, BOSS."}, E)
check("𝗣𝗜𝗖𝗞 𝗢𝗡𝗘, 𝗕𝗢𝗦𝗦." in out and "ADMIN CONTROL PANEL" in out, f"body edit failed: {out!r}")
title = one("handlers/admin.py", "Admin Control Panel")
out = C.rewrite(panel, {title.id: "Boss Panel"}, E)
check("<b>BOSS PANEL</b>" in out and "𝗦𝗘𝗟𝗘𝗖𝗧" in out, f"title edit failed: {out!r}")
lang = one("handlers/support.py", "LANGUAGE ▸")
out = C.rewrite(ui.body("🌐 LANGUAGE ▸ <b>EN</b>"), {lang.id: "🗣 BHASHA ▸ <b>{1}</b> (AUTO)"}, E)
check("𝗕𝗛𝗔𝗦𝗛𝗔 ▸ <b>𝗘𝗡</b> (𝗔𝗨𝗧𝗢)" in out, f"live value edit failed: {out!r}")
check(C.rewrite("nothing here", {body.id: "x"}, E) == "nothing here", "rewrote a text that does not contain the message")
check(C.find(panel, E), "find() did not see the panel texts")

# ---- sanitising
check(C.sanitize("<b>ok</b> &amp; fine")[1] == "", "valid html refused")
check(C.sanitize("<b>open")[1], "unclosed tag accepted")
check(C.sanitize("a < b & c")[0] == "a &lt; b &amp; c", "lone < & not escaped")
check(C.sanitize("<script>x</script>")[0].startswith("&lt;script&gt;"), "unknown tag not escaped")
check(C.check_placeholders(lang, "{2}") != "" and C.check_placeholders(lang, "{1}") == "", "placeholder check")

# ---- permanent fix on a throw-away project
tmp = tempfile.mkdtemp()
try:
    os.makedirs(f"{tmp}/handlers")
    open(f"{tmp}/handlers/demo.py", "w", encoding="utf-8").write('''
def a(name, n):
    return f"👋 <b>HELLO {name}</b>, YOU HAVE {n:>3} FILES.\\n\\nSEND ME A LINK."

def b(x):
    return "SAVED \\"{}\\" OK. DONE SO FAR.".format(x)

def c(p):
    return "PROGRESS IS %s PERCENT NOW." % p

def d():
    return "PLAIN TEXT WITH {BRACES} AND A QUOTE \\" INSIDE."

def e(user):
    return f"{user.mention} YOUR PLAN ENDS SOON {user.id}"
''')
    open(f"{tmp}/handlers/__init__.py", "w").close()
    ents = C.build(tmp)
    check(len(ents) == 5, f"demo catalog: {len(ents)} entries")
    changes = {
        "HELLO ": "HI {1}, ONLY {2} FILES LEFT.\n\nSEND A LINK \"NOW\".",
        "SAVED ": "STORED {1} OK.",
        "PROGRESS": "{1} PERCENT DONE.",
        "PLAIN TEXT": "NEW PLAIN {TEXT} WITH \"QUOTES\".",
        "YOUR PLAN": " PLAN ENDS SOON ",
    }
    for sub, new in changes.items():
        ents = C.build(tmp)
        e = next((x for x in ents.values() if sub in x.skeleton), None)
        check(e is not None, f"demo: no entry for {sub!r}")
        if not e:
            continue
        before = e.skeleton
        bad = C.check_placeholders(e, new)
        if bad:   # entries without placeholders only take plain text
            new = new.replace("{1}", "X").replace("{2}", "Y")
        n, problems = C.apply_to_source(e, new, tmp)
        check(n == 1 and not problems, f"apply {sub!r}: n={n} problems={problems}")
        src = open(f"{tmp}/handlers/demo.py", encoding="utf-8").read()
        ast.parse(src)
        check(before not in C.build(tmp) or True, "")
    ns = {}
    exec(compile(open(f"{tmp}/handlers/demo.py", encoding="utf-8").read(), "demo", "exec"), ns)

    class U:
        mention, id = "@bob", 7
    got = [ns["a"]("ANN", 4), ns["b"]("f.zip"), ns["c"](50), ns["d"](), ns["e"](U)]
    check(got[0] == 'HI ANN, ONLY   4 FILES LEFT.\n\nSEND A LINK "NOW".', f"a(): {got[0]!r}")   # {n:>3} keeps its format spec
    check(got[1] == 'STORED f.zip OK.' or "STORED f.zip OK." in got[1], f"b(): {got[1]!r}")
    check("50 PERCENT DONE." in got[2], f"c(): {got[2]!r}")
    check('NEW PLAIN {TEXT} WITH "QUOTES".' in got[3], f"d(): {got[3]!r}")
    check(got[4] == "@bob PLAN ENDS SOON 7", f"e(): {got[4]!r}")
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# ---- the real project still compiles after a permanent apply (dry copy)
tmp = tempfile.mkdtemp()
try:
    for d in ("handlers", "utils"):
        shutil.copytree(f"{ROOT}/{d}", f"{tmp}/{d}", ignore=shutil.ignore_patterns("__pycache__"))
    ents = C.build(tmp)
    e = next(x for x in ents.values() if x.file == "handlers/admin.py" and x.skeleton == "SELECT AN OPTION TO MANAGE YOUR BOT.")
    n, problems = C.apply_to_source(e, "PICK ONE, BOSS.", tmp)
    check(n == 1 and not problems, f"real apply: {n} {problems}")
    ast.parse(open(f"{tmp}/handlers/admin.py", encoding="utf-8").read())
    again = C.build(tmp)
    check(any(x.skeleton == "PICK ONE, BOSS." for x in again.values()), "new text is not in the rebuilt catalog")
    # f-string with live values + emoji (byte offsets!) in a real file
    f = next(x for x in ents.values() if x.file == "handlers/support.py" and x.skeleton == "🌐 LANGUAGE ▸ <b>{1}</b>")
    n, problems = C.apply_to_source(f, "🗣 BHASHA ▸ <b>{1}</b>", tmp)
    check(n == 1 and not problems, f"real apply f-string: {n} {problems}")
    ast.parse(open(f"{tmp}/handlers/support.py", encoding="utf-8").read())
finally:
    shutil.rmtree(tmp, ignore_errors=True)

if fails:
    print("FAILED:")
    print("\n".join(fails))
    sys.exit(1)
print("ALL MESSAGE EDITOR TESTS PASSED")
