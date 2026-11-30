#!/usr/bin/env python3
"""Duplicate check for generated testcases.

A generated testcase (out/<DT>/TC_*.py) is compared with
  - every testcase on the target branch(es) of nd_test_bot (fresh from origin, via `git archive`), and
  - the testcases other tickets already generated (out/<other DT>/TC_*.py).

How two testcases are compared: each is reduced to the strings that DO the work (commands, log patterns, file
paths, config keys, conditions; never the prose messages). Strings common to many testcases (boilerplate) are
ignored; the rest are weighted by how rare they are. `containment` is the share of the new testcase's rare
weight that the old testcase also contains.

Verdicts:
  duplicate  the old testcase already covers the same fix END TO END: it contains (nearly) all of the new one's
             rare strings AND every marker of the fix (strings of what the PR changed, from the ticket's
             fix_checks). Not generated.
  overlap    some shared ground, but the old testcase misses part of the fix (a marker or a lot of the rare
             strings): it checks the fix only partly, so the new testcase is ALLOWED (and the gap is named).
  unique     nothing relevant.

CLI:  tc_dupcheck.py --root <project root> --dt DT-1234        (one ticket)
      tc_dupcheck.py --root <project root> --all               (audit every ticket in out/)
"""
from __future__ import annotations

import argparse
import ast
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-/]{3,}")
COMMON_DF = 0.03            # a token in more than 3 % of the testcases is boilerplate
DUP_CONTAIN = 0.80          # share of the new testcase's rare weight the old one must contain ...
DUP_CONTAIN_NO_MARKER = 0.90  # ... and, when the fix has no known markers, this much
OVERLAP_CONTAIN = 0.40
SRC_REL = "Test_Automation_Framework/src/test_cases"
SKIP_KEYS = {"message"}     # prose: never evidence
DEFAULT_BRANCHES = os.environ.get("TC_DUP_BRANCHES", "6.17_mainline_fixes,master")


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------

def _strings(node: ast.AST, out: list[str]) -> None:
    if isinstance(node, ast.Dict):
        for k, v in zip(node.keys, node.values):
            if isinstance(k, ast.Constant) and k.value in SKIP_KEYS:
                continue
            if k is not None:
                _strings(k, out)
            _strings(v, out)
    elif isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            out.append(node.value)
    else:
        for child in ast.iter_child_nodes(node):
            _strings(child, out)


def tokens_of_text(text: str) -> set[str]:
    out: list[str] = []
    try:
        tree = ast.parse(text)
        body = tree.body
        if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant):
            body = body[1:]                                  # the module docstring is prose
        for stmt in body:
            _strings(stmt, out)
    except (SyntaxError, ValueError):
        out = [text]
    toks: set[str] = set()
    for s in out:
        toks.update(t.lower().strip("./-") for t in TOKEN.findall(s))
    toks.discard("")
    return toks


def tokens_of_file(path: Path) -> set[str]:
    try:
        return tokens_of_text(path.read_text(errors="replace"))
    except OSError:
        return set()


# ---------------------------------------------------------------------------
# Corpus
# ---------------------------------------------------------------------------

def _git(repo: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=timeout)


def branch_corpus(root: Path, branch: str) -> tuple[dict[str, set[str]], str]:
    """{file name: tokens} for every testcase on origin/<branch>, cached by the branch's commit."""
    repo = root / "repos" / "nd_test_bot"
    try:
        _git(repo, "fetch", "--quiet", "origin", branch, timeout=90)
    except (subprocess.TimeoutExpired, OSError):
        pass
    r = _git(repo, "rev-parse", "--verify", f"origin/{branch}")
    if r.returncode != 0:
        return {}, "missing"
    sha = r.stdout.strip()
    cache = root / "out" / "_cache" / "dup" / f"{branch.replace('/', '_')}_{sha[:12]}.json"
    try:
        return {k: set(v) for k, v in json.loads(cache.read_text()).items()}, sha
    except (OSError, ValueError):
        pass
    corpus: dict[str, set[str]] = {}
    with tempfile.TemporaryDirectory() as tmp:
        arc = subprocess.run(f"git -C {repo} archive origin/{branch} {SRC_REL} | tar -x -C {tmp}", shell=True,
                             capture_output=True, text=True, timeout=300)
        base = Path(tmp) / SRC_REL
        for p in sorted(base.rglob("TC_*.py")) if arc.returncode == 0 and base.exists() else []:
            corpus[p.name] = tokens_of_file(p)
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({k: sorted(v) for k, v in corpus.items()}))
    except OSError:
        pass
    return corpus, sha


def ticket_files(root: Path, dt: str) -> list[Path]:
    return sorted((root / "out" / dt).glob("TC_*.py"))


def other_tickets(root: Path, skip: str) -> dict[str, tuple[str, set[str]]]:
    """{file name: (DT, tokens)} for what every other ticket has generated."""
    out: dict[str, tuple[str, set[str]]] = {}
    for d in sorted((root / "out").glob("D*-*")):
        if d.name == skip or not d.is_dir():
            continue
        for p in sorted(d.glob("TC_*.py")):
            out[p.name] = (d.name, tokens_of_file(p))
    return out


# ---------------------------------------------------------------------------
# Fix markers: what the PRs changed, from the ticket's own fix_checks
# ---------------------------------------------------------------------------

def fix_markers(root: Path, dt: str) -> set[str]:
    try:
        data = json.loads((root / "out" / dt / "bug_analysis.json").read_text())
        raw = data["validation_requirements"]["fix_checks"]
    except (OSError, ValueError, KeyError, TypeError):
        return set()
    marks: set[str] = set()
    for c in raw if isinstance(raw, list) else []:
        if not isinstance(c, dict):
            continue
        if str(c.get("fixed", "skip")) == str(c.get("unfixed", "skip")):
            continue                      # a check that does not tell the two builds apart is not a fix marker
        for field in ("command", "match"):
            marks.update(t.lower().strip("./-") for t in TOKEN.findall(str(c.get(field) or "")))
    return {m for m in marks if m}


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------

def compare(new_tokens: set[str], markers: set[str], old_tokens: set[str], idf: dict[str, float], rare: set[str]) -> dict[str, Any]:
    w_total = sum(idf[t] for t in rare) or 1.0
    shared = rare & old_tokens
    contain = sum(idf[t] for t in shared) / w_total
    mine = markers & new_tokens           # markers this testcase actually relies on
    missing = sorted(mine - old_tokens)
    return {"containment": round(contain, 3), "markers": len(mine), "missing_markers": missing[:8]}


def verdict_for(cmp: dict[str, Any]) -> str:
    need = DUP_CONTAIN if cmp["markers"] else DUP_CONTAIN_NO_MARKER
    if cmp["containment"] >= need and not cmp["missing_markers"]:
        return "duplicate"
    if cmp["containment"] >= OVERLAP_CONTAIN:
        return "overlap"
    return "unique"


def check_ticket(root: Path, dt: str, branches: str = DEFAULT_BRANCHES, only: list[str] | None = None,
                 _cache: dict[str, Any] | None = None) -> dict[str, Any]:
    """Verdict for each testcase of one ticket. `only` limits it to some file names."""
    cache = _cache if _cache is not None else {}
    if "branch" not in cache:
        cache["branch"], shas = {}, {}
        for b in [x.strip() for x in branches.split(",") if x.strip()]:
            corpus, sha = branch_corpus(root, b)
            shas[b] = sha
            for name, toks in corpus.items():
                cache["branch"].setdefault(name, (b, toks))
        cache["shas"] = shas
    pool: dict[str, tuple[str, set[str]]] = dict(cache["branch"])
    for name, (d, toks) in other_tickets(root, dt).items():
        pool.setdefault(name, (d, toks))
    own_ids = {re.match(r"TC_(\d+)", p.name).group(1) for p in ticket_files(root, dt) if re.match(r"TC_(\d+)", p.name)}
    for name in list(pool):
        m = re.match(r"TC_(\d+)", name)
        if m and m.group(1) in own_ids:
            del pool[name]                                    # the same testcase promoted earlier is not a duplicate
    n_docs = max(len(pool), 1)
    df: dict[str, int] = {}
    for _, toks in pool.values():
        for t in toks:
            df[t] = df.get(t, 0) + 1
    markers = fix_markers(root, dt)
    results = []
    for p in ticket_files(root, dt):
        if only and p.name not in only:
            continue
        toks = tokens_of_file(p)
        rare = {t for t in toks if df.get(t, 0) / n_docs <= COMMON_DF}
        idf = {t: math.log((n_docs + 1) / (df.get(t, 0) + 1)) + 1.0 for t in rare}
        best: dict[str, Any] | None = None
        for name, (src, old) in pool.items():
            if not (rare & old):
                continue
            cmp = compare(toks, markers, old, idf, rare)
            if best is None or cmp["containment"] > best["containment"]:
                best = {"file": name, "source": src, **cmp}
        verdict = verdict_for(best) if best else "unique"
        results.append({"testcase": p.name, "verdict": verdict, "rare_strings": len(rare),
                        "best": best if best and best["containment"] >= 0.2 else None})
    return {"dt": dt, "checked_against": {"branches": cache.get("shas", {}), "other_tickets": len(pool) - len(cache["branch"])},
            "results": results}


def explain(r: dict[str, Any]) -> str:
    b = r.get("best") or {}
    if r["verdict"] == "duplicate":
        return (f"{r['testcase']} duplicates {b['file']} ({b['source']}): it already contains {int(b['containment'] * 100)}% of "
                f"this testcase's distinctive checks and every marker of the fix.")
    if r["verdict"] == "overlap":
        gap = (f"; it does not contain {', '.join(b['missing_markers'])} from the fix" if b.get("missing_markers")
               else f"; it has only {int(b['containment'] * 100)}% of the distinctive checks")
        return f"{r['testcase']} overlaps {b['file']} ({b['source']}) but that one covers the fix only partly{gap}, so it is kept."
    return f"{r['testcase']}: nothing similar found."


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument("--dt")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--branches", default=DEFAULT_BRANCHES)
    a = ap.parse_args()
    cache: dict[str, Any] = {}
    dts = [d.name for d in sorted((a.root / "out").glob("D*-*")) if ticket_files(a.root, d.name)] if a.all else [a.dt]
    out = []
    for dt in dts:
        res = check_ticket(a.root, dt, a.branches, _cache=cache)
        out.append(res)
        for r in res["results"]:
            if r["verdict"] != "unique" or not a.all:
                print(f"{dt} {r['verdict']:9} {explain(r)}", file=sys.stderr)
    print(json.dumps(out if a.all else out[0], indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
