#!/usr/bin/env python3
"""
tools/apply_report.py - make the edits of a Message Editor report PERMANENT in the source code.

    python tools/apply_report.py message-edits-XXXX.json            # dry run: shows what would change
    python tools/apply_report.py message-edits-XXXX.json --write    # rewrites the .py files

Every change of the report is found again by its id (file + original text), and the f-string / text in the
source is rewritten so the code itself carries the new text. Live values ({1}, {2} ...) are mapped back to the
original expressions. Afterwards press Panel -> Messages -> Reset All (the code now says the same thing).
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from utils import msgcatalog as C  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("report")
    ap.add_argument("--write", action="store_true", help="really rewrite the files (default: dry run)")
    a = ap.parse_args()
    with open(a.report, encoding="utf-8") as fh:
        rep = json.load(fh)
    entries = C.build()
    ok = skipped = 0
    problems = []
    for ch in rep["changes"]:
        e = entries.get(ch["id"])
        if not e:
            skipped += 1
            problems.append(f"{ch['id']} {ch['file']}: text not found in the code any more (already applied or code changed)")
            continue
        if ch["after"] == e.skeleton:
            skipped += 1
            continue
        if a.write:
            n, bad = C.apply_to_source(e, ch["after"])
            ok += 1 if n else 0
            problems += bad
            if n:
                print(f"✔ {e.file}:{','.join(map(str, sorted(set(e.lines))))}  ({n} place{'s' if n > 1 else ''})")
            # source changed -> ids of the other entries in this file are stale: rebuild before the next change
            entries = C.build()
        else:
            for occ in e.occs:
                lit, bad = C.source_literal(e, occ, ch["after"])
                print(f"{e.file}:{occ.pos[0]}\n   -> {lit if not bad else bad}")
                ok += 0 if bad else 1
                if bad:
                    problems.append(f"{e.file}:{occ.pos[0]} {bad}")
    print(f"\n{'written' if a.write else 'would change'}: {ok} | skipped: {skipped} | problems: {len(problems)}")
    for p in problems:
        print("  !", p)
    if not a.write:
        print("(dry run - add --write to apply)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
