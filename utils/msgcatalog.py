"""
utils/msgcatalog.py - engine of the Message Editor (stdlib + utils.ui only, no bot imports).

The bot's texts live inside the Python source as f-strings. Instead of moving them out by hand, the
catalog READS the source (ast) at start-up and finds every message text:

    f"{icon} <b>{title}</b>\\n\\nHELLO {name}"   ->   skeleton   " <b>{1}</b>\\n\\nHELLO "   (+ legend {1}=title)

Every entry has a stable id (sha1 of file + skeleton). The runtime hook (utils/msgedit.py) looks for the
skeleton inside every outgoing text and swaps in the owner's replacement. tools/apply_report.py uses the
same catalog to write an edit permanently into the source (so the code itself carries the new text).

Buttons are never catalogued (ub / nm / link / InlineKeyboardButton / callback tuples are skipped).
"""
import ast
import hashlib
import os
import re

from utils.ui import _FONT, _TITLE, small

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCAN_DIRS = ("handlers", "utils")
SKIP_FILES = {
    "utils/ui.py", "utils/keyboards.py", "utils/padding.py", "utils/msgcatalog.py", "utils/msgedit.py",
    "handlers/msgeditor.py", "utils/ads_page.py", "utils/premium_page.py", "utils/web.py", "utils/health.py",
    "utils/home.py", "utils/streamer.py", "utils/scheduler.py", "utils/mtproto.py",
}

# friendly group names (first matching prefix wins)
GROUPS = [
    ("handlers/start.py", "👋 Start & Delivery"), ("utils/membership.py", "👋 Start & Delivery"),
    ("utils/links.py", "👋 Start & Delivery"), ("handlers/upload.py", "📤 Upload"),
    ("handlers/admin.py", "⚙️ Admin Panel"), ("utils/helpers.py", "⚙️ Admin Panel"), ("utils/chats.py", "⚙️ Admin Panel"),
    ("utils/admin_web.py", "⚙️ Admin Panel"), ("handlers/broadcast.py", "📢 Broadcast"),
    ("handlers/autoposter.py", "📅 Autoposter"), ("utils/autoposter.py", "📅 Autoposter"),
    ("utils/chanbots.py", "📅 Autoposter"), ("utils/preview.py", "📅 Autoposter"), ("utils/framegrab.py", "📅 Autoposter"),
    ("handlers/support.py", "🛟 Support Bot"), ("utils/support.py", "🛟 Support Bot"), ("handlers/contact.py", "✉️ Contact"),
    ("handlers/premium.py", "💎 Premium"), ("utils/premium", "💎 Premium"), ("utils/ads.py", "📺 Ads"),
    ("handlers/analytics.py", "📈 Earnings"), ("handlers/backup.py", "💾 Backup"), ("utils/backup.py", "💾 Backup"),
    ("handlers/transfer.py", "🔄 Transfer"), ("utils/transfer.py", "🔄 Transfer"),
    ("handlers/usage.py", "🖥 VPS Usage"), ("utils/usage.py", "🖥 VPS Usage"),
    ("handlers/zipvault.py", "🗜 Vault Pack"), ("utils/zipvault.py", "🗜 Vault Pack"), ("utils/batch.py", "🗜 Vault Pack"),
    ("utils/zipscan.py", "🗜 Vault Pack"), ("utils/progress.py", "🗜 Vault Pack"),
]
GROUP_ORDER = ["👋 Start & Delivery", "📤 Upload", "⚙️ Admin Panel", "📢 Broadcast", "📅 Autoposter", "🛟 Support Bot",
               "✉️ Contact", "💎 Premium", "📺 Ads", "📈 Earnings", "💾 Backup", "🔄 Transfer", "🖥 VPS Usage",
               "🗜 Vault Pack", "🧩 Other"]


def group_of(rel: str) -> str:
    for prefix, name in GROUPS:
        if rel.startswith(prefix):
            return name
    return "🧩 Other"


# ---------------------------------------------------------------- font folding
UNFONT = {ord(v): k for k, v in _FONT.items()}      # 𝗔 -> A   (1 char -> 1 char, so indexes stay aligned)
FONTSET = set(_FONT.values())


def fold(text: str) -> str:
    """Bold-sans capitals back to plain A-Z. Same length as the input."""
    return text.translate(UNFONT)


# ---------------------------------------------------------------- catalog structures
class Occ:
    """One place in the source where an entry's text is written."""
    __slots__ = ("pos", "kind", "lead", "raws", "trail")

    def __init__(self, pos, kind, lead, raws, trail):
        self.pos, self.kind, self.lead, self.raws, self.trail = pos, kind, lead, raws, trail


class Entry:
    __slots__ = ("id", "file", "group", "skeleton", "legend", "upper", "occs", "rx", "anchor", "static_len", "lines", "shared")

    def __init__(self, eid, file, skeleton, legend, upper):
        self.id, self.file, self.skeleton, self.legend, self.upper = eid, file, skeleton, legend, upper
        self.group = group_of(file)
        self.occs, self.lines = [], []
        self.rx = self.anchor = None
        self.static_len = 0
        self.shared = None          # files that hold the SAME text (then the call stack decides which one is meant)


PH = re.compile(r"\{(\d+)\}")


# ---------------------------------------------------------------- tokenising
def _fv_src(fv) -> str:
    s = ast.unparse(fv.value)
    if s.startswith("{"):
        s = " " + s
    conv = {115: "!s", 114: "!r", 97: "!a"}.get(fv.conversion, "")
    spec = ""
    if fv.format_spec is not None:
        spec = ":" + "".join(_spec(v) for v in fv.format_spec.values)
    return "{" + s + conv + spec + "}"


def _spec(v) -> str:
    if isinstance(v, ast.Constant):
        return str(v.value).replace("{", "{{").replace("}", "}}")
    return _fv_src(v)


_FMT = re.compile(r"(\{\{|\}\}|\{[^{}]*\})")
_PCT = re.compile(r"(%%|%(?:\([^)]*\))?[#0\- +]*\d*(?:\.\d+)?[sdifrxXeEgGc])")


def _tokens(node, kind):
    """-> [("s", text) | ("p", raw_source)]"""
    toks = []
    if kind == "f":
        for v in node.values:
            toks.append(("s", v.value) if isinstance(v, ast.Constant) else ("p", _fv_src(v)))
    elif kind == "fmt":
        for part in _FMT.split(node.value):
            if part == "{{":
                toks.append(("s", "{"))
            elif part == "}}":
                toks.append(("s", "}"))
            elif part.startswith("{") and part.endswith("}"):
                toks.append(("p", part))
            elif part:
                toks.append(("s", part))
    elif kind == "pct":
        for part in _PCT.split(node.value):
            if part == "%%":
                toks.append(("s", "%"))
            elif part.startswith("%") and len(part) > 1:
                toks.append(("p", part))
            elif part:
                toks.append(("s", part))
    else:
        toks.append(("s", node.value))
    merged = []
    for t in toks:                                           # merge neighbouring statics
        if merged and t[0] == "s" and merged[-1][0] == "s":
            merged[-1] = ("s", merged[-1][1] + t[1])
        else:
            merged.append(t)
    return merged


# ---------------------------------------------------------------- what is a message?
_BUTTON_FUNCS = {"ub", "nm", "link", "B", "InlineKeyboardButton", "KeyboardButton", "WebAppInfo", "M",
                 "InlineKeyboardMarkup", "getLogger", "print", "compile", "search", "match", "fullmatch", "sub",
                 "findall", "getenv", "open", "Path", "Regex", "environ"}
_LOG_ATTRS = {"debug", "info", "warning", "error", "exception", "critical", "log"}
_LOG_OBJS = {"log", "logger", "logging", "_log"}
_KW_SKIP = re.compile(r"(callback_data|url|label|btn|button|placeholder|pattern|switch_inline|filename|file_name)", re.I)
_ALIASES: set = set()          # names this file imported from utils.keyboards (ub / nm / link, also "as U") - buttons
_CB_PREFIX = ("adm:", "chk:", "ct:", "http://", "https://", "tg://", "t.me/")


def _first_static(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values and isinstance(node.values[0], ast.Constant):
        return node.values[0].value
    return None


def _is_cb(node) -> bool:
    s = _first_static(node)
    return bool(s) and s.startswith(_CB_PREFIX)


def _call_name(call):
    f = call.func
    if isinstance(f, ast.Name):
        return f.id, None
    if isinstance(f, ast.Attribute):
        base = f.value.id if isinstance(f.value, ast.Name) else None
        return f.attr, base
    return None, None


def _excluded(node) -> bool:
    cur = node
    while True:
        par = getattr(cur, "_p", None)
        if par is None:
            return False
        if isinstance(par, (ast.Raise, ast.Assert)):
            return True
        if isinstance(par, ast.Expr) and par.value is cur and isinstance(cur, ast.Constant):
            return True                                       # docstring
        if isinstance(par, ast.Dict) and cur in par.keys:
            return True
        if isinstance(par, ast.Dict) and isinstance(getattr(par, "_p", None), ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "OPEN_ACTIONS" for t in par._p.targets):
            return True                                       # tile labels of the web panel
        if isinstance(par, (ast.Compare, ast.Subscript)):
            return True
        if isinstance(par, ast.keyword) and par.arg and _KW_SKIP.search(par.arg):
            return True
        if isinstance(par, ast.Tuple) and any(_is_cb(e) for e in par.elts if e is not cur):
            return True                                       # ("📥 Backup Now", "adm:bknow") -> a button
        if isinstance(par, ast.Call):
            name, base = _call_name(par)
            if name in _BUTTON_FUNCS and (base is None or name not in ("sub", "match", "search") or base == "re"):
                return True
            if base is None and name in _ALIASES:
                return True
            if name in _LOG_ATTRS and base in _LOG_OBJS:
                return True
            if name in ("startswith", "endswith", "split", "rsplit", "strip", "lstrip", "rstrip", "replace", "get",
                        "pop", "setdefault", "encode", "decode", "index", "find", "count", "execute", "command",
                        "create_index", "find_one", "update_one", "update_many", "delete_one", "delete_many",
                        "count_documents", "aggregate", "add_handler", "getattr", "hasattr", "setattr", "join"):
                if cur is not par.func and (name != "get" or par.args and par.args[0] is cur):
                    return True
        if isinstance(par, ast.stmt):
            return False
        cur = par


def _msgish(skel: str) -> bool:
    plain = re.sub(r"<[^>]+>", "", skel)
    plain = PH.sub("", plain)
    if not re.search(r"[A-Za-z]{3,}", plain):
        return False
    s = plain.strip()
    if re.fullmatch(r"[\w./:\-@=?&#%+*,;()\[\]|]+", s) and not any(ord(c) > 127 for c in skel):
        return False                                          # identifier / path / url / key
    return True


def _is_head_title(node) -> bool:
    par = getattr(node, "_p", None)
    if isinstance(par, ast.keyword) and par.arg == "title":
        par = getattr(par, "_p", None)
        return isinstance(par, ast.Call) and _call_name(par)[0] == "head"
    if isinstance(par, ast.Call) and _call_name(par)[0] == "head" and len(par.args) > 1 and par.args[1] is node:
        return True
    return False


# ---------------------------------------------------------------- build
def _entry_regex(core, upper):
    parts = []
    for kind, val in core:
        parts.append(re.escape(val) if kind == "s" else "(.*?)")
    flags = re.S | (re.I if upper else 0)
    return re.compile("".join(parts), flags)


def build(root: str = ROOT) -> dict:
    """-> {id: Entry} for every message text found in the source."""
    entries = {}
    for d in SCAN_DIRS:
        base = os.path.join(root, d)
        if not os.path.isdir(base):
            continue
        for fn in sorted(os.listdir(base)):
            rel = f"{d}/{fn}"
            if not fn.endswith(".py") or rel in SKIP_FILES or fn == "__init__.py":
                continue
            try:
                with open(os.path.join(base, fn), encoding="utf-8") as fh:
                    tree = ast.parse(fh.read())
            except (OSError, SyntaxError):
                continue
            for node in ast.walk(tree):
                for ch in ast.iter_child_nodes(node):
                    ch._p = node
            _ALIASES.clear()
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("keyboards"):
                    for a in node.names:
                        if a.name in ("ub", "nm", "link"):
                            _ALIASES.add(a.asname or a.name)
            for node in ast.walk(tree):
                kind = None
                if isinstance(node, ast.JoinedStr):
                    if isinstance(getattr(node, "_p", None), ast.FormattedValue):
                        continue                              # format spec of another f-string
                    kind = "f"
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    par = getattr(node, "_p", None)
                    if isinstance(par, ast.JoinedStr):
                        continue                              # static part of an f-string (handled there)
                    kind = "const"
                    if isinstance(par, ast.Attribute) and par.attr == "format" and isinstance(getattr(par, "_p", None), ast.Call):
                        kind = "fmt"
                    elif isinstance(par, ast.BinOp) and isinstance(par.op, ast.Mod) and par.left is node:
                        kind = "pct"
                if not kind or _excluded(node):
                    continue
                toks = _tokens(node, kind)
                first = next((i for i, t in enumerate(toks) if t[0] == "s"), None)
                if first is None:
                    continue
                last = max(i for i, t in enumerate(toks) if t[0] == "s")
                lead, core, trail = toks[:first], toks[first:last + 1], toks[last + 1:]
                skel, legend, n = "", {}, 0
                for k, v in core:
                    if k == "s":
                        skel += v
                    else:
                        n += 1
                        skel += "{%d}" % n
                        legend[n] = v[1:-1] if v.startswith("{") else v
                if not _msgish(skel):
                    continue
                plain = PH.sub("", re.sub(r"<[^>]+>", "", skel))
                if not re.search(r"[A-Z]{3,}", plain) and len(plain.split()) <= 5 and not _is_head_title(node):
                    continue                                  # "🔄 Refresh", "✅ Yes, Reset": Title Case = a button label
                eid = hashlib.sha1(f"{rel}\0{skel}".encode("utf-8")).hexdigest()[:10]
                e = entries.get(eid)
                if e is None:
                    e = entries[eid] = Entry(eid, rel, skel, legend, _is_head_title(node))
                    e.rx = _entry_regex([(k, fold(v) if k == "s" else v) for k, v in core], e.upper)
                    statics = [fold(v) for k, v in core if k == "s"]
                    e.anchor = max(statics, key=len)
                    if e.upper:
                        e.anchor = e.anchor.lower()
                    e.static_len = sum(len(s) for s in statics)
                pos = (node.lineno, node.col_offset, node.end_lineno, node.end_col_offset)
                e.occs.append(Occ(pos, kind, [v for _, v in lead], [v for k, v in core if k == "p"], [v for _, v in trail]))
                e.lines.append(node.lineno)
    by_skel = {}
    for e in entries.values():
        by_skel.setdefault(e.skeleton, set()).add(e.file)
    for e in entries.values():
        if len(by_skel[e.skeleton]) > 1:
            e.shared = frozenset(by_skel[e.skeleton])
    return entries


# ---------------------------------------------------------------- replacement text (runtime)
_ALLOWED = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "code", "pre", "a", "blockquote",
            "tg-spoiler", "tg-emoji", "span"}
_TOK = re.compile(r"<[^<>]*>|[<>&]")
_ENT = re.compile(r"&(#\d+|#x[0-9a-fA-F]+|[a-zA-Z]+);")


def sanitize(text: str):
    """Make owner text safe for Telegram HTML. -> (clean_text, error or '')."""
    out, stack, pos = [], [], 0
    for m in _TOK.finditer(text):
        out.append(text[pos:m.start()])
        pos, tok = m.end(), m.group(0)
        if tok == "&":
            out.append("&" if _ENT.match(text, m.start()) else "&amp;")
        elif tok in "<>":
            out.append("&lt;" if tok == "<" else "&gt;")
        else:
            tm = re.match(r"<(/?)([A-Za-z][\w-]*)([^<>]*)>$", tok)
            if not tm or tm.group(2).lower() not in _ALLOWED:
                out.append(tok.replace("<", "&lt;").replace(">", "&gt;"))
                continue
            closing, name = bool(tm.group(1)), tm.group(2).lower()
            if closing:
                if not stack or stack[-1] != name:
                    return text, f"TAG </{name}> DOES NOT MATCH AN OPEN TAG."
                stack.pop()
            else:
                if name == "a" and "href" not in tm.group(3):
                    return text, "A LINK NEEDS href=\"...\"."
                stack.append(name)
            out.append(tok)
    out.append(text[pos:])
    if stack:
        return text, f"TAG <{stack[-1]}> IS NOT CLOSED."
    return "".join(out), ""


def check_placeholders(entry: Entry, text: str) -> str:
    bad = sorted({int(n) for n in PH.findall(text) if not 1 <= int(n) <= len(entry.legend)})
    if bad:
        return "UNKNOWN PLACEHOLDER " + ", ".join("{%d}" % n for n in bad) + \
               f" - THIS MESSAGE HAS {len(entry.legend)}."
    return ""


def _restyle(s: str) -> str:
    """The bot's small-bold font for ALL-CAPS words; a '<emoji> <b>TITLE</b>' first line stays normal."""
    first, _, rest = s.partition("\n")
    if _TITLE.match(first):
        return first + ("\n" + small(rest) if rest else "")
    return small(s)


def render(entry: Entry, new: str, caps, region: str, plain: bool = False) -> str:
    """New text for one matched region; {n} -> what the code had put there."""
    def fill(m):
        n = int(m.group(1))
        return caps[n - 1] if 1 <= n <= len(caps) else m.group(0)

    pieces = PH.split(new)                      # [static, n, static, n, ...]
    out = []
    for i, p in enumerate(pieces):
        if i % 2:
            n = int(p)
            out.append(caps[n - 1] if 1 <= n <= len(caps) else "{%s}" % p)
        else:
            out.append(p.upper() if entry.upper else p)
    s = "".join(out)
    if any(c in FONTSET for c in region):
        s = _restyle(s)
    if plain:
        import html as _h
        s = _h.unescape(re.sub(r"<[^>]+>", "", s))
    return s


def _in_scope(e, stack) -> bool:
    return not (e.shared and stack and e.file not in stack)


def rewrite(text: str, overrides: dict, entries: dict, plain: bool = False, stack=None) -> str:
    """Swap every edited message found in `text`. overrides = {id: new text}."""
    if not overrides:
        return text
    todo = sorted((entries[i] for i in overrides if i in entries), key=lambda e: -e.static_len)
    for e in todo:
        if not _in_scope(e, stack):
            continue
        folded = fold(text)
        if (e.anchor not in folded.lower()) if e.upper else (e.anchor not in folded):
            continue
        new, pos, hit = [], 0, False
        for m in e.rx.finditer(folded):
            if m.end() == m.start():
                continue
            hit = True
            caps = [text[m.start(g):m.end(g)] for g in range(1, (e.rx.groups or 0) + 1)]
            new.append(text[pos:m.start()])
            new.append(render(e, overrides[e.id], caps, text[m.start():m.end()], plain))
            pos = m.end()
        if hit:
            new.append(text[pos:])
            text = "".join(new)
    return text


def find(text: str, entries: dict, stack=None) -> list:
    """Ids of the catalog entries whose text appears in `text` (used for 'recently shown')."""
    folded = fold(text)
    low = folded.lower()
    out = []
    for e in entries.values():
        if (e.anchor in low) if e.upper else (e.anchor in folded):
            if _in_scope(e, stack) and e.rx.search(folded):
                out.append(e.id)
    return out


# ---------------------------------------------------------------- source rebuild (permanent fix)
def _esc(s, braces=False, pct=False):
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    if braces:
        s = s.replace("{", "{{").replace("}", "}}")
    if pct:
        s = s.replace("%", "%%")
    return s


def source_literal(entry: Entry, occ: Occ, new: str):
    """Python source of the literal for one occurrence, carrying the new text. -> (src, problem or '')."""
    pieces = PH.split(new)
    if occ.kind in ("fmt", "pct"):
        used = [int(p) for i, p in enumerate(pieces) if i % 2]
        if used != list(range(1, len(occ.raws) + 1)):
            return "", "needs manual edit: placeholders must stay in the same order, once each (format / % string)"
    f = occ.kind == "f"
    body = "".join(occ.lead) if f else ""
    n_ph = len(occ.lead) + len(occ.trail)
    for i, p in enumerate(pieces):
        if i % 2:
            n_ph += 1
            body += occ.raws[int(p) - 1]
        else:
            body += _esc(p, braces=occ.kind in ("f", "fmt"), pct=occ.kind == "pct")
    if f:
        body += "".join(occ.trail)
        return f'{"f" if n_ph else ""}"{body}"', ""
    return f'"{body}"', ""


def apply_to_source(entry: Entry, new: str, root: str = ROOT):
    """Rewrite every occurrence of `entry` in its file. -> (n_changed, [problems])."""
    path = os.path.join(root, entry.file)
    with open(path, "rb") as fh:
        data = fh.read()
    lines = data.splitlines(keepends=True)
    starts, off = [], 0
    for ln in lines:
        starts.append(off)
        off += len(ln)
    problems, edits = [], []
    for occ in entry.occs:
        lit, bad = source_literal(entry, occ, new)
        if bad:
            problems.append(f"{entry.file}:{occ.pos[0]} {bad}")
            continue
        a = starts[occ.pos[0] - 1] + occ.pos[1]
        b = starts[occ.pos[2] - 1] + occ.pos[3]
        edits.append((a, b, lit.encode("utf-8")))
    for a, b, lit in sorted(edits, reverse=True):
        data = data[:a] + lit + data[b:]
    try:
        ast.parse(data.decode("utf-8"))
    except SyntaxError as e:
        return 0, problems + [f"{entry.file}: result would not compile ({e}) - nothing written"]
    if edits:
        with open(path, "wb") as fh:
            fh.write(data)
    return len(edits), problems
