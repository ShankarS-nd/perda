"""Release go-ahead e-mail (comparison only) for Test Automation, built live from Perda data.

Port of analysis/make_release_mail.py (analyse() and build_simple()); the maths, layout, section order and
wording are unchanged. What changed for the backend:
  - platforms, warnings and the cache are passed in instead of module globals / stderr / argv
  - failures raise ReleaseMailError instead of SystemExit
  - /test-report-summary calls are serialised, spaced REPORT_GAP_SEC apart, retried and cached on disk
  - the result is a dict (subject, html, go, checks, ...) and nothing in it names an individual test case
  - sending goes through the Jenkins job Build_Report_Mailer
Thresholds live in release_mail_config.py.
"""
import collections
import hashlib
import html
import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import release_mail_config as C

logger = logging.getLogger("release_mail")

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(HERE, "cache", "release_mail")
PREVIEW_DIR = os.path.join(CACHE_DIR, "previews")
HIGHLIGHT_DIR = os.path.join(HERE, "release_mail_data")
IST = timezone(timedelta(hours=5, minutes=30))
CATS = ["pass", "known_fail", "unknown_fail", "ne"]
ACC = [("#4f46e5", "c0"), ("#0e7490", "c1"), ("#047857", "c0"), ("#b45309", "c1")]

RELEASE_RE = re.compile(r"^\d{1,3}\.\d{1,3}$")
RC_RE = re.compile(r"^rc\.\d{1,3}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@" + re.escape(C.ALLOWED_DOMAIN) + r"$", re.IGNORECASE)


class ReleaseMailError(Exception):
    """Something the user can act on (bad input, no data); the message is safe to show."""


def now_ist() -> str:
    return datetime.now(IST).strftime("%d %b %Y, %H:%M IST")


def to_ist(ts) -> str:
    """Best-effort conversion of a build-log timestamp (ISO, UTC unless it carries an offset) to IST text."""
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(IST).strftime("%d %b %Y, %H:%M IST")
    except Exception:
        return ""


def esc(s): return html.escape(str(s))


# ---------------------------------------------------------------- data access
def get(path):
    try:
        with urllib.request.urlopen(C.API_BASE + path, timeout=90) as r:
            return json.load(r)
    except Exception as e:
        raise ReleaseMailError(f"could not read {path.split('?')[0]} from the dashboard API: {type(e).__name__}")


_REPORT_LOCK = threading.Lock()
_last_report_call = 0.0


def report(platform, bb, rb):
    """One /test-report-summary call for (previous build, latest build). One at a time, spaced, retried, cached on disk."""
    base, run = bb["build_number"], rb["build_number"]
    # build numbers are not unique across Jenkins jobs, so the cache key includes the report URLs
    h = hashlib.sha1(f"{platform}|{bb['report_url']}|{rb['report_url']}".encode()).hexdigest()[:10]
    os.makedirs(CACHE_DIR, exist_ok=True)
    f = os.path.join(CACHE_DIR, f"{platform}_{base}_{run}_{h}.json")
    body = json.dumps({"rc1": "base", "rc2": "run", "platform": platform,
                       "rc1_url": bb["report_url"], "rc2_url": rb["report_url"]}).encode()
    global _last_report_call
    if os.path.exists(f):                    # a cached report never waits behind someone else's network calls
        with open(f) as fh:
            return json.load(fh)
    with _REPORT_LOCK:
        if os.path.exists(f):
            with open(f) as fh:
                return json.load(fh)
        for attempt in range(C.REPORT_RETRIES):
            wait = _last_report_call + C.REPORT_GAP_SEC - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                req = urllib.request.Request(C.API_BASE + "/test-report-summary", data=body, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=C.REPORT_TIMEOUT_SEC) as r:
                    d = json.load(r)
                _last_report_call = time.monotonic()
                tmp = f + f".{uuid.uuid4().hex[:6]}.tmp"
                with open(tmp, "w") as fh:
                    json.dump(d, fh)
                os.replace(tmp, f)
                return d
            except Exception as e:
                _last_report_call = time.monotonic()
                logger.warning("report %s %s vs %s attempt %d failed: %s", platform, base, run, attempt + 1, type(e).__name__)
                if isinstance(e, urllib.error.HTTPError) and 400 <= e.code < 500 and e.code != 429:
                    break
                if attempt < C.REPORT_RETRIES - 1:
                    time.sleep(C.REPORT_BACKOFF_SEC * (attempt + 1))
    raise ReleaseMailError(f"report {platform} {base} vs {run} could not be fetched")


def status_map(d, side):
    pre = "rc1_" if side == 1 else ""
    return {t["tc_id"]: c for c in CATS for lst in d.get(f"{pre}{c}_by_service", {}).values() for t in lst}


def rc_of(b, release):
    for p in b["packages"]:
        m = re.search(rf"\.{re.escape(release)}\.(rc\.\d+)", p)
        if m: return m.group(1)


def wilson(k, n, z=1.96):
    p = k / n; d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d; w = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return c - w, c + w


def newcombe(k1, n1, k2, n2):
    """95% CI of p1-p2 (Newcombe-Wilson, method 10), in percentage points"""
    p1, p2 = k1 / n1, k2 / n2; l1, u1 = wilson(k1, n1); l2, u2 = wilson(k2, n2)
    d = p1 - p2
    return 100 * (d - math.sqrt((p1 - l1) ** 2 + (u2 - p2) ** 2)), 100 * (d + math.sqrt((u1 - p1) ** 2 + (p2 - l2) ** 2))


def laney(series):
    """Laney P' chart over nightly runs: returns (limits for each run, all-in-control flag)"""
    ps = [b["pass_count"] / (b["pass_count"] + b["fail_count"]) for b in series]
    ns = [b["pass_count"] + b["fail_count"] for b in series]
    pbar = sum(b["pass_count"] for b in series) / sum(ns)
    z = [(p - pbar) / math.sqrt(pbar * (1 - pbar) / n) for p, n in zip(ps, ns)]
    mr = [abs(z[i] - z[i - 1]) for i in range(1, len(z))]
    sz = (sum(mr) / len(mr)) / 1.128 if mr else 1.0
    sz = max(sz, 1.0)
    inside = [abs(zi) <= 3 * sz for zi in z]
    return inside, sz


def fail(s): return s in ("known_fail", "unknown_fail")


def pr(b): return b["pass_count"] / (b["pass_count"] + b["fail_count"]) * 100


def final_of(builds, product, release):
    """final build of the highest RC of a release for one product (latest nightly of that RC)"""
    mine = [b for b in builds if b["product"] == product and rc_of(b, release)]
    if not mine: return None, None
    top = max(int(rc_of(b, release).split(".")[1]) for b in mine)
    return max([b for b in mine if int(rc_of(b, release).split(".")[1]) == top], key=lambda b: b["built_at"]), f"rc.{top}"


def compare(pcode, base, run):
    d = report(pcode, base, run)
    b, l = status_map(d, 1), status_map(d, 2)
    both = [t for t in l if t in b]
    ex = lambda x: x["pass_count"] + x["fail_count"]
    return dict(d=d, build=base, pct=pr(base), unk=base["unknown_count"], stay=sum(1 for t in both if l[t] == "pass" and b[t] == "pass"),
                fixed=sum(1 for t in both if l[t] == "pass" and fail(b[t])), newly=sum(1 for t in both if fail(l[t]) and b[t] == "pass"),
                ci=newcombe(run["pass_count"], ex(run), base["pass_count"], ex(base)))


def safe_compare(pcode, base, run, label, warns):
    try:
        c = compare(pcode, base, run); c["label"] = label
        return c
    except ReleaseMailError as e:
        warns.append(f"comparison with {label} skipped: {e}")


def rc_runs(mine, release, rc):
    """The nightly runs of one RC (latest first) that the mail looks at: the picker offers exactly these."""
    return [b for b in mine if rc_of(b, release) == rc][-C.RUNS_WINDOW:][::-1]


def list_builds(release, rc, platform_labels):
    """For the picker: per platform, the latest nightly runs of the RC with their pass rates. No report calls, so it is quick."""
    release, rc, platforms = check_inputs(release, rc, platform_labels)
    builds = get(f"/build-log?limit=500&job=daily&q={urllib.parse.quote(release)}")["builds"]
    out = {}
    for label, product, _pcode in platforms:
        mine = sorted([b for b in builds if b["product"] == product and rc_of(b, release)], key=lambda b: b["built_at"])
        out[label] = [dict(build_number=b["build_number"], built_at_ist=to_ist(b.get("built_at")), pass_pct=round(pr(b), 1), passed=b["pass_count"],
                           executed=b["pass_count"] + b["fail_count"], latest=(i == 0)) for i, b in enumerate(rc_runs(mine, release, rc))]
    return dict(release=release, rc=rc, platforms=out, window=C.RUNS_WINDOW)


def clean_picks(picks, platforms):
    """{label: build number} typed by the picker; unknown platforms or non-numbers are refused."""
    out = {}
    for k, v in (picks or {}).items():
        if k not in [p[0] for p in platforms]: raise ReleaseMailError(f"Build pick for {k}, which is not one of the chosen platforms")
        try: out[k] = int(v)
        except (TypeError, ValueError): raise ReleaseMailError(f"Build pick for {k} is not a build number")
    return out


def analyse(release, rc, platforms, warns, picks=None):
    builds = get(f"/build-log?limit=500&job=daily&q={urllib.parse.quote(release)}")["builds"]
    n = int(rc.split(".")[1]); maj, mnr = release.split(".")
    prev_release = f"{maj}.{int(mnr) - 1}" if int(mnr) > 0 else None
    pbuilds = get(f"/build-log?limit=500&job=daily&q={urllib.parse.quote(prev_release)}")["builds"] if prev_release else []
    out = []
    for label, product, pcode in platforms:
        mine = sorted([b for b in builds if b["product"] == product and rc_of(b, release)], key=lambda b: b["built_at"])
        runs = rc_runs(mine, release, rc)                                      # latest first
        if not runs:
            warns.append(f"{label}: no {rc} runs found, platform left out"); continue
        if picks and label in picks:                  # the build the owner chose is the one shown and compared; the other runs stay as the multiple-runs check
            chosen = [b for b in runs if b["build_number"] == picks[label]]
            if not chosen: raise ReleaseMailError(f"{label}: build #{picks[label]} is not one of the latest {rc} runs. Pick the builds again.")
            runs = chosen + [b for b in runs if b is not chosen[0]]
        latest = {}
        for b in mine:
            r = rc_of(b, release)
            if r and int(r.split(".")[1]) <= n: latest[r] = b
        pb, prc = final_of(pbuilds, product, prev_release) if prev_release else (None, None)
        rel = safe_compare(pcode, pb, runs[0], f"{prev_release}.{prc}", warns) if pb else None
        earlier = [int(r.split(".")[1]) for r in latest if int(r.split(".")[1]) < n]
        base = None
        if earlier:                                   # nearest earlier RC of this release (normally n-1)
            k = max(earlier); prev = [b for b in mine if rc_of(b, release) == f"rc.{k}"][-1]
            base = safe_compare(pcode, prev, runs[0], f"rc.{k}", warns)
        if base is None and rel is not None:          # first RC (or no earlier RC data): the previous release is the baseline
            base, rel_extra = rel, None
        else:
            rel_extra = rel
        a = dict(label=label, pcode=pcode, rel_build=pb, rel_label=(f"{prev_release}.{prc}" if pb else None), cur=runs[0], runs=runs, series=mine[-12:], base=base, rel=rel_extra,
                 prev_rc=base["label"] if base else None, rc_latest=collections.OrderedDict(sorted(latest.items(), key=lambda kv: int(kv[0].split(".")[1]))[-3:]))
        c0 = runs[0]
        dv = c0.get("devices", [])
        a["ov"] = dict(total=sum(x["total"] for x in dv) or c0["pass_count"] + c0["fail_count"] + c0.get("ne_count", 0) + c0.get("na_count", 0),
                       not_executed=sum(x["not_executed"] for x in dv) or c0.get("ne_count", 0), not_applicable=sum(x["not_applicable"] for x in dv) or c0.get("na_count", 0))
        src = (base or rel)
        if src and src["d"].get("overview"):                 # the report splits "not executed" from "not applicable" more exactly than the build log
            o = src["d"]["overview"]; a["ov"] = dict(total=o["total"], not_executed=o["not_executed"], not_applicable=o["not_applicable"])
        a["areas"] = len({sv for d in c0.get("devices", []) for sv in d.get("services", [])})
        a["inside"], a["sz"] = laney(mine[-12:])
        out.append(a)
    if not out:
        have = [l for l, prod, _ in ((l, *v) for l, v in C.PLATFORM_TABLE.items()) if any(x["product"] == prod and rc_of(x, release) == rc for x in builds)]
        rcs = sorted({rc_of(x, release) for x in builds if rc_of(x, release) and x["product"] in [p[1] for p in platforms]}, key=lambda r: int(r.split(".")[1]))
        msg = f"No {rc} runs for {release} on {', '.join(p[0] for p in platforms)}."
        if have: msg += f" Platforms with {release} {rc} runs: {', '.join(have)}."
        if rcs: msg += f" RCs found for the platform(s) you picked: {', '.join(rcs)}."
        raise ReleaseMailError(msg)
    return out


# ---------------------------------------------------------------- inputs
def clean_highlights(raw):
    """Highlights typed in the tab: [{key, area, before, now}]. Rows left completely empty are ignored."""
    out = []
    for i, x in enumerate(raw or [], 1):
        if not isinstance(x, dict): raise ReleaseMailError(f"highlight {i} is not a row")
        row = {k: re.sub(r"\s+", " ", str(x.get(k) or "")).strip() for k in ("key", "area", "before", "now")}
        if not any(row.values()): continue
        missing = [k for k in ("area", "before", "now") if not row[k]]
        if missing: raise ReleaseMailError(f"highlight {i}: fill in {', '.join(missing)} (or clear the row)")
        if any(len(v) > 400 for v in row.values()): raise ReleaseMailError(f"highlight {i} is too long (max 400 characters per field)")
        out.append(row)
    if len(out) > C.MAX_HIGHLIGHTS: raise ReleaseMailError(f"at most {C.MAX_HIGHLIGHTS} highlights")
    return out


# ---------------------------------------------------------------- automatic draft of the Before / Now highlights
def _draft_prompt(rows):
    lines = "\n".join(f'{r["key"]} | {r["type"]} | {r["summary"]}' + (" | PRs: " + "; ".join(r["prs"]) if r["prs"] else "") for r in rows)
    return f"""You are helping a test-automation engineer write the "What is in this release" part of a release go-ahead mail.
Below are the tickets of one software release for a vehicle camera device (one per line: key | type | title | titles of its merged pull requests).

Pick the {C.DRAFT_COUNT} changes that matter most to someone who uses or supports the product: new or visibly changed behaviour, reliability or recovery fixes, connectivity, storage, updates, safety. Skip internal housekeeping (code unification, merges between branches, refactors, test-only work, POCs, version bumps, CAN or config tweaks with no visible effect).
For each, write in very simple language, one short sentence each, for a non-engineer:
  - "area": 2 to 4 words, e.g. "Wi-Fi hotspot".
  - "before": how the product behaved before this change.
  - "now": how it behaves now.
Use ONLY what the title and pull-request titles say. If they do not tell you the old behaviour, set "before" to exactly "{C.NOT_STATED}" and do not guess. Never invent numbers, versions or customer names.
Answer with ONLY a JSON array, no other text: [{{"key": "DT-1234", "area": "...", "before": "...", "now": "..."}}]. Each key must be one of the tickets below.

TICKETS
{lines}
"""


def _tickets_with_prs(release, rc):
    ver = f"x.{release}.{rc}"
    tk = get(f"/release-tickets?fix_version={urllib.parse.quote(ver)}")["tickets"]
    feats = [t for t in tk if t["issue_type"] != "Bug" and not t["issue_type"].lower().startswith("sub")][:C.DRAFT_MAX_TICKETS]
    prs = {}
    for i in range(0, len(feats), 60):
        try: prs.update(get("/release-tickets/prs?keys=" + ",".join(t["key"] for t in feats[i:i + 60])) or {})
        except ReleaseMailError: pass       # PR titles are extra context; the draft still works on ticket titles
    rows = [dict(key=t["key"], type=t["issue_type"], summary=re.sub(r"\s+", " ", re.sub(r"^\s*(CLONE\s*-\s*)?", "", t["summary"])).strip()[:200],
                 prs=[re.sub(r"\s+", " ", p.get("title", "")).strip()[:160] for p in (prs.get(t["key"]) or []) if p.get("status") == "MERGED"][:3]) for t in feats]
    return tk, rows


def parse_draft(text, valid_keys):
    """The model's answer -> clean highlight rows. Anything that is not a listed ticket is dropped; nothing here trusts the model."""
    m = re.search(r"\[.*\]", text or "", re.S)
    if not m: raise ReleaseMailError("The draft did not come back in the expected form: try again")
    try: raw = json.loads(m.group(0))
    except ValueError: raise ReleaseMailError("The draft did not come back in the expected form: try again")
    out = []
    for x in raw if isinstance(raw, list) else []:
        if not isinstance(x, dict) or str(x.get("key", "")).strip() not in valid_keys: continue
        row = {k: re.sub(r"\s+", " ", str(x.get(k) or "")).strip()[:400] for k in ("key", "area", "before", "now")}
        if not row["area"] or not row["now"]: continue
        row["before"] = row["before"] or C.NOT_STATED
        if row["key"] not in [o["key"] for o in out]: out.append(row)
    if not out: raise ReleaseMailError("The draft had no usable items: try again, or type the highlights")
    return out[:C.MAX_HIGHLIGHTS]


def _claude_login_from_file():
    """The Claude login token from the worker's settings file, or "". Reads that one variable only; the value is never logged or shown."""
    try:
        with open(os.path.expanduser(C.CLAUDE_TOKEN_FILE)) as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("export "): line = line[7:].strip()
                name, sep, value = line.partition("=")
                if sep and name.strip() == C.CLAUDE_TOKEN_VAR:
                    return value.strip().strip("\"'")
    except OSError:
        pass
    return ""


def _claude_env():
    """Environment for the `claude` command: the backend's own, plus the CLI's folder on PATH (it is a node script), plus the Claude login if the backend has none."""
    env = dict(os.environ)
    if os.path.isabs(C.CLAUDE_BIN):          # its own folder holds `node`, which the service PATH may lack
        env["PATH"] = os.path.dirname(C.CLAUDE_BIN) + os.pathsep + env.get("PATH", "")
    if not env.get(C.CLAUDE_TOKEN_VAR):
        token = _claude_login_from_file()
        if token: env[C.CLAUDE_TOKEN_VAR] = token
    return env


def draft_highlights(release, rc):
    """Drafts Before/Now rows with `claude -p` (no tools, nothing sent anywhere but the model). The owner reviews them in the tab."""
    import subprocess, tempfile
    release, rc, _ = check_inputs(release, rc, list(C.PLATFORM_TABLE)[:1])   # only the release/RC format is checked here
    tk, rows = _tickets_with_prs(release, rc)
    if not rows: raise ReleaseMailError(f"No feature tickets found for x.{release}.{rc}: type the highlights instead")
    cmd = [C.CLAUDE_BIN, "-p", _draft_prompt(rows), "--model", C.DRAFT_MODEL, "--output-format", "json", "--tools", "",
           "--no-session-persistence", "--disable-slash-commands"]
    try:
        with tempfile.TemporaryDirectory() as cwd:
            r = subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=C.DRAFT_TIMEOUT_SEC, env=_claude_env())
    except FileNotFoundError: raise ReleaseMailError("The claude CLI was not found on the server")
    except subprocess.TimeoutExpired: raise ReleaseMailError("Drafting took too long: try again")
    if r.returncode != 0:
        logger.warning("highlight draft failed: rc=%s", r.returncode)
        raise ReleaseMailError("Claude could not draft the highlights (is the server logged in to Claude?)")
    try: text = json.loads(r.stdout).get("result", "")
    except ValueError: text = r.stdout
    items = parse_draft(text, {x["key"] for x in rows})
    return dict(highlights=items, considered=len(rows), tickets=len(tk), model=C.DRAFT_MODEL,
                unclear=[x["key"] for x in items if x["before"] == C.NOT_STATED], generated_at_ist=now_ist())


def check_inputs(release, rc, platform_labels):
    release, rc = (release or "").strip(), (rc or "").strip().lower()
    if not RELEASE_RE.match(release): raise ReleaseMailError("Release must look like 6.17")
    if not RC_RE.match(rc) or int(rc.split(".")[1]) < 1: raise ReleaseMailError("RC must look like rc.3")
    labels = list(dict.fromkeys(platform_labels or []))
    if not labels: raise ReleaseMailError("Pick at least one platform")
    bad = [l for l in labels if l not in C.PLATFORM_TABLE]
    if bad: raise ReleaseMailError(f"Unknown platform: {', '.join(bad)}")
    return release, rc, [(l, *C.PLATFORM_TABLE[l]) for l in labels]


def valid_email(addr) -> bool:
    return bool(isinstance(addr, str) and EMAIL_RE.match(addr.strip()))


_SENDER_OK: dict = {}
SENDER_OK_TTL = 6 * 3600


def sender_known(email: str) -> bool:
    """True when the address belongs to a real person: an active Jira user with that exact address, or a Jenkins user of that id.
    Raises ReleaseMailError when it is not found, or when neither directory could be asked. A positive answer is cached for 6 h.
    This proves the address exists, not that the person typing it owns it (the dashboard has no login)."""
    import requests
    e = (email or "").strip().lower()
    if not valid_email(e): raise ReleaseMailError(f"Sender address must be a @{C.ALLOWED_DOMAIN} address")
    if time.time() - _SENDER_OK.get(e, 0) < SENDER_OK_TTL: return True
    answered = False
    base, juser, jtok = os.environ.get("JIRA_BASE_URL", "").rstrip("/"), os.environ.get("JIRA_EMAIL", ""), os.environ.get("JIRA_API_TOKEN", "")
    found = False
    if base and juser and jtok:
        try:
            r = requests.get(base + "/rest/api/3/user/search", params={"query": e}, auth=(juser, jtok), timeout=20)
            if r.ok:
                answered = True
                users = [u for u in r.json() if u.get("accountType") == "atlassian" and u.get("active", True)]
                found = any((u.get("emailAddress") or "").lower() == e for u in users) or (len(users) == 1 and not users[0].get("emailAddress"))   # e-mail may be hidden by the profile's privacy setting
        except (requests.RequestException, ValueError) as ex:
            logger.warning("sender check (Jira) failed: %s", type(ex).__name__)
    if not found:
        user, token = os.environ.get("JENKINS_USER", ""), os.environ.get("JENKINS_TOKEN", "")
        if user and token:
            try:
                r = requests.get(f"https://build-device.netradyne.info/user/{urllib.parse.quote(e, safe='@')}/api/json", auth=(user, token), timeout=20, verify=False)
                if r.status_code in (200, 404): answered = True
                found = r.status_code == 200
            except requests.RequestException as ex:
                logger.warning("sender check (Jenkins) failed: %s", type(ex).__name__)
    if found:
        _SENDER_OK[e] = time.time()
        return True
    if not answered: raise ReleaseMailError("Could not check this address right now (Jira and Jenkins did not answer). Try again in a moment.")
    raise ReleaseMailError(f"{email.strip()} was not found in Jira or Jenkins. Check the spelling and use the address you log in with.")


def name_from_email(addr: str) -> str:
    """'s.shankar@netradyne.com' -> 'S Shankar'. A suggestion only: the user verifies and may edit it."""
    local = addr.split("@")[0]
    parts = [p for p in re.split(r"[._\-+]+", local) if p and not p.isdigit()]
    return " ".join(p[:1].upper() + p[1:].lower() for p in parts)


def clean_name(name: str) -> str:
    name = re.sub(r"\s+", " ", str(name or "")).strip()
    if not name: raise ReleaseMailError("Sign-off name is empty")
    if len(name) > 60 or not re.match(r"^[^<>&\"{}$\\]+$", name): raise ReleaseMailError("Sign-off name has characters that are not allowed")
    return name


# ---------------------------------------------------------------- html helpers
def h_(t): return f'<h3 style="margin:26px 0 10px;font-size:18px">{t}</h3>'


def plain(s):
    return html.unescape(re.sub(r"<[^>]+>", "", str(s))).replace("\xa0", " ").strip()

# ---------------------------------------------------------------- analysis prompt (for a separate Claude session)
_HINTS = (
    ("Pass rate is", "Find which test areas or services lose the most passes on each platform and whether the failures are known or unknown. Say if one area explains most of the gap."),
    ("No drop compared with the previous RC", "Compare the two reports. List what now fails that passed before (grouped by area/cause) and say whether each group is a real product regression, a flaky test, or a device/environment problem."),
    ("No drop compared with the previous release", "Compare against the previous release report. Say whether the difference is a real regression or noise (device, environment, test changes)."),
    ("No drop compared with", "Compare the two reports. List what now fails that passed before (grouped by area/cause) and say whether each group is a real regression, flaky, or environmental."),
    ("Stable across", "Open each nightly run and find the run(s) that differ. Say whether the swing comes from the product, from flaky tests, or from device/infrastructure problems."),
    ("Stability", "Only one run exists, so say what can and cannot be concluded from it."),
    ("Every nightly run is", "Find which run(s) fell below the limit and why (device offline, setup failure, a broken build, or a genuine product issue)."),
    ("passes still pass", "Find the tests that passed in the previous RC and fail now. Group them by cause and say which look like real regressions and which are flaky."),
    ("Applicable tests were run", "Find why tests were not executed (device offline, timeout, skipped dependency, setup error) and whether any important area is left untested."),
    ("All release tickets", "For each open ticket say what is left and whether it can affect this release."),
    ("Unknown failures not higher", "Classify the unknown failures: how many are new, which are the same as before, which areas they sit in, and whether they look like product bugs or noise."),
)


# checks that ask the same question are analysed once, in one item
_GROUPS = (
    (("No drop compared with the previous RC", "passes still pass"),
     "Compare the two reports ONCE for all the checks in this item: list what now fails that passed before, grouped by area or cause, and say for each group whether it is a real product regression, a flaky test, or a device/environment problem. Use that one list to answer every check here (the drop in pass rate and the share of old passes that still pass)."),
    (("Stable across", "Stability", "Every nightly run is"),
     "Open each nightly run ONCE and find the run(s) that dipped or differ from the others. Say why (device offline, setup failure, a broken build, flaky tests, or a genuine product issue). One explanation covers every check in this item."),
)


def _clip(text, n):
    """One line, at most n characters, cut at a word boundary with an ellipsis (never mid-word)."""
    t = re.sub(r"\s+", " ", str(text)).strip()
    if len(t) <= n: return t
    cut = t[:n].rsplit(" ", 1)[0] if " " in t[:n] else t[:n]
    return cut.rstrip(" ,;:-|([") + "..."


def _hint(name):
    return next((h for k, h in _HINTS if k in name), "Find the cause and say whether it matters for the release.")


def _items(bad):
    """Review items for the prompt: failed checks that share a question are merged into one item. Returns [(checks, hint)]."""
    items, seen = [], set()
    for c in bad:
        if c["check"] in seen: continue
        grp = next((g for g in _GROUPS if any(k in c["check"] for k in g[0])), None)
        members = [x for x in bad if grp and any(k in x["check"] for k in grp[0])] if grp else [c]
        seen.update(x["check"] for x in members)
        items.append((members, grp[1] if grp and len(members) > 1 else _hint(c["check"])))
    return items


def _how_to_read():
    return ["How to read the reports:",
            f"1. Jenkins report pages: HTTP basic auth with user {C.ANALYSIS_JENKINS_USER} and the Jenkins token as the password. The token is in the environment variable JENKINS_CREDENTIALS, or JENKINS_TOKEN in the Perda project's backend/.env (JENKINS_USER there holds the user name). For example: curl -sk -u \"{C.ANALYSIS_JENKINS_USER}:$JENKINS_TOKEN\" <report link>. Never print, log or paste the token or any other credential.",
            f"2. Test-by-test comparison (easier than reading the pages): POST {C.ANALYSIS_DASHBOARD_URL}/test-report-summary with JSON {{\"rc1\":\"base\",\"rc2\":\"run\",\"platform\":\"<code>\",\"rc1_url\":\"<older report link>\",\"rc2_url\":\"<newer report link>\"}}. The response lists, per service, the tests in pass / known_fail / unknown_fail / ne for the newer build (<category>_by_service) and for the older build (rc1_<category>_by_service). Make these calls one at a time, about 3 seconds apart (bursts get redirected), and retry once if one fails. It can take a minute."]


def analysis_prompt(ver, rows, checks, open_t, tickets=()):
    """A ready-to-paste prompt for another Claude session: what to analyse, for which Review items and platforms, with the report links
    and how to read them. Links, numbers and the NAMES of the credential variables only: never a token or a recipient address.
    Empty when nothing needs review."""
    bad = [c for c in checks if not c["met"] and c["blocks"]]
    if not bad: return ""
    L = [f"Analyse the Review items in the Test Automation sign-off for {ver}. The goal is to decide, for each item, whether it can be ignored for the release or must be taken seriously.", "",
         "Platforms, builds and reports (read each report; do not guess). If you cannot open or fetch one, say so for that item instead of guessing:"]
    for r in rows:
        a = r["a"]; cur = a["cur"]
        newer = [x for x in a["runs"][1:] if x["built_at"] > cur["built_at"]]
        L.append(f'- {a["label"]} (platform code {a["pcode"]}): the build shown in the mail is #{cur["build_number"]} ({r["pct"]:.1f}%, {to_ist(cur.get("built_at"))}), chosen by the owner' + (" although newer runs exist" if newer else "") + f'. Report: {cur["report_url"]}')
        if len(a["runs"]) > 1:
            L.append("  Other nightly runs of this RC: " + "; ".join(f'#{x["build_number"]} {pr(x):.1f}% {x["report_url"]}' for x in a["runs"][1:]))
        if r["b"]: L.append(f'  Previous {r["b"]["label"]}: #{r["b"]["build"]["build_number"]} ({r["b"]["pct"]:.1f}%). Report: {r["b"]["build"]["report_url"]}')
        if r["rel"]: L.append(f'  Previous release {r["rel"]["label"]}: #{r["rel"]["build"]["build_number"]} ({r["rel"]["pct"]:.1f}%). Report: {r["rel"]["build"]["report_url"]}')
        elif a.get("rel_build") and a["base"] is not None and a["base"]["label"].startswith("rc."):
            rb = a["rel_build"]
            L.append(f'  Previous release {a["rel_label"]}: #{rb["build_number"]} ({pr(rb):.1f}%). Report: {rb["report_url"]}. The dashboard could not compare it automatically (its report could not be fetched), so the "previous release" check shows n/a for this platform; open it yourself if you need it.')
    L += [""] + _how_to_read()
    L += ["", f"Background: pass rate = passed / (passed + failed), not-applicable tests excluded. A failure is 'unknown' when it is not a known, already-tracked failure. The limits behind the checks ({C.MIN_PASS:.0f}% pass rate, {C.TOLERANCE:.0f}-point margin, {C.KEEP_MIN:.0f}% still passing, {C.RUN_MIN:.0f}% run) are PROPOSED, not approved, so a small miss is a judgment call, not an automatic fail."]
    if tickets:
        shown = tickets[:C.ANALYSIS_MAX_TICKETS]
        L += ["", f"Everything in this release ({len(tickets)} tickets, all of them; match failing areas against these to judge whether a regression can be explained by a change):"]
        L += [f'- {t["key"]} ({t["issue_type"]}): {_clip(t["summary"], C.ANALYSIS_TICKET_CHARS)}' for t in shown]
        if len(tickets) > len(shown): L.append(f"- ... {len(tickets) - len(shown)} more; the dashboard lists them at {C.ANALYSIS_DASHBOARD_URL}/release-tickets?fix_version={ver}")
    nplat = len(rows)
    misses_line = lambda c: "all platforms" if len(c["misses"]) == nplat and nplat > 1 else "  |  ".join(c["misses"])
    L += ["", "Review items to analyse. Each says which platforms miss the check; concentrate on those, and only use the others for comparison:"]
    for i, (members, hint) in enumerate(_items(bad), 1):
        if len(members) == 1:
            c = members[0]
            L += [f'{i}. {c["check"]}', f'   Result on every platform: {c["result"]}']
            if c.get("misses"): L.append("   Misses on: " + misses_line(c))
        else:
            L.append(f'{i}. {" + ".join(c["check"] for c in members)}  (one question, analysed once)')
            for c in members:
                L.append(f'   - {c["check"]}: {c["result"]}')
                if c.get("misses"): L.append("     Misses on: " + misses_line(c))
        L.append(f"   Look at: {hint}")
        if any("All release tickets" in c["check"] for c in members):
            L += [f'   Open: {t["key"]} ({t["status"]}) {_clip(t["summary"], 100)}' for t in open_t[:20]]
    met = [c["check"] for c in checks if c["met"] or not c["blocks"]]
    if met: L += ["", "Checks already met (no analysis needed): " + "; ".join(met) + "."]
    L += ["", "For every Review item give: (a) the reason, backed by what you saw in the reports (areas, counts, build numbers); (b) a call of IGNORE or TAKE SERIOUSLY, with a one-line justification; (c) what to do next if it is serious.",
          "Finish with an overall recommendation: can this release go ahead, and which items, if any, must be fixed or re-run first. Keep it short and in simple words.",
          "Do not send any mail and do not change anything; this is analysis only."]
    return "\n".join(L)


def build_simple(release, rc, platforms, highlights=None, sender_name="Test Automation", warns=None, waive_checks=None, picks=None):
    """Release-style mail: banner, tables, checks. Works for 1..n platforms and degrades to "n/a" when a baseline, tickets or runs are missing."""
    warns = warns if warns is not None else []
    MIN_PASS, TOLERANCE, SPREAD, KEEP_MIN, RUN_MIN = C.MIN_PASS, C.TOLERANCE, C.SPREAD, C.KEEP_MIN, C.RUN_MIN
    plats = analyse(release, rc, platforms, warns, picks)
    n = int(rc.split(".")[1]); ver = f"x.{release}.{rc}"
    labels = list(dict.fromkeys(a["base"]["label"] for a in plats if a["base"]))
    prev_rc = " / ".join(labels) if labels else "n/a"
    rel_lab = " / ".join(dict.fromkeys(a["rel"]["label"] for a in plats if a["rel"]))
    NA = '<span style="font-size:13px">n/a</span>'
    rows = []
    for a in plats:
        cur, b, rl = a["cur"], a["base"], a["rel"]; hist = [pr(x) for x in a["runs"]]
        inctl = all(a["inside"][-len(a["runs"]):]); multi = len(hist) > 1
        keep = (b["stay"] / (b["stay"] + b["newly"]) * 100 if (b["stay"] + b["newly"]) else 100.0) if b else None
        rows.append(dict(a=a, pct=pr(cur), ex=cur["pass_count"] + cur["fail_count"], unk=cur["unknown_count"], b=b, rel=rl, keep=keep, spread=max(hist) - min(hist), worst=min(hist), nexec=a["ov"]["not_executed"], multi=multi,
                         ok_pass=pr(cur) >= MIN_PASS, ok_reg=(b is None) or b["ci"][0] > -TOLERANCE, ok_unk=(b is None) or cur["unknown_count"] <= b["unk"],
                         ok_rel=(rl is None) or rl["ci"][0] > -TOLERANCE, ok_steady=(not multi) or (inctl and max(hist) - min(hist) <= SPREAD),
                         ok_keep=(b is None) or keep >= KEEP_MIN, ok_worst=min(hist) >= MIN_PASS, run=100 * (1 - a["ov"]["not_executed"] / max(a["ov"]["total"] - a["ov"]["not_applicable"], 1)), ok_all=100 * (1 - a["ov"]["not_executed"] / max(a["ov"]["total"] - a["ov"]["not_applicable"], 1)) >= RUN_MIN))
    allv = lambda k: all(r[k] for r in rows)
    try: tk = get(f"/release-tickets?fix_version={urllib.parse.quote(ver)}")["tickets"]
    except ReleaseMailError as e: warns.append(f"release tickets unavailable: {e}"); tk = []
    open_t = [t for t in tk if t["status"] not in C.DONE_STATUSES]
    keys = ["ok_pass", "ok_reg", "ok_unk", "ok_steady", "ok_keep", "ok_worst", "ok_rel"] + (["ok_all"] if C.RUN_MIN_ENFORCED else [])
    natural_go = all(allv(k) for k in keys) and not open_t
    waive = [str(w) for w in (waive_checks or [])]
    nruns = max(len(r["a"]["runs"]) for r in rows)
    ok_pill = '<span style="background:#059669;color:#ffffff;padding:3px 10px;border-radius:10px;font-weight:700">&#10003; Yes</span>'
    bad_pill = '<span style="background:#d97706;color:#ffffff;padding:3px 10px;border-radius:10px;font-weight:700">Review</span>'
    acc_pill = '<span style="background:#fef3c7;color:#78350f;border:2px solid #d97706;padding:2px 10px;border-radius:10px;font-weight:700">Accepted</span>'
    tick = lambda ok: ok_pill if ok else bad_pill
    B = 'border="1" cellpadding="12" cellspacing="0" style="border-collapse:collapse;border-color:#c7cdd8;font-size:16px;line-height:22px;width:100%"'
    TH = 'bgcolor="#4f46e5" style="background:#4f46e5;color:#ffffff;text-align:left"'
    def table(head, body): return f'<table {B}><tr>' + "".join(f'<th {TH}>{h}</th>' for h in head) + '</tr>' + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in body) + '</table>'
    per = lambda f: " &nbsp;|&nbsp; ".join(f'{esc(r["a"]["label"])}: {f(r)}' for r in rows)
    d1 = lambda x, y: f'{round(x, 1) - round(y, 1):+.1f} pts'
    res = table(["Platform", "Pass rate", "Previous RC / release", "Passed / Executed", "Full report"],
                [[esc(r["a"]["label"]), f'<b>{r["pct"]:.1f}%</b>', (f'{r["b"]["pct"]:.1f}% ({esc(r["b"]["label"])})' if r["b"] else NA), f'{r["a"]["cur"]["pass_count"]:,} / {r["ex"]:,}',
                  f'<a href="{esc(r["a"]["cur"]["report_url"])}">Open report</a>'] for r in rows])
    def cmp_table(kind, pick):
        out = []
        for r in rows:
            b = pick(r)
            if not b: continue
            keep = b["stay"] / (b["stay"] + b["newly"]) * 100 if (b["stay"] + b["newly"]) else 100.0
            out.append([esc(r["a"]["label"]), f'{b["pct"]:.1f}%', f'<b>{r["pct"]:.1f}%</b>', d1(r["pct"], b["pct"]), f'{b["unk"]} &rarr; {r["unk"]}', f'{keep:.1f}%'])
        if not out: return ""
        labs = " / ".join(dict.fromkeys(pick(r)["label"] for r in rows if pick(r)))
        return f'{h_("&#128257; Compared with the " + kind + " (" + esc(labs) + ")")}' + table(["Platform", "Previous", f"{rc}", "Change", "Unknown failures", "Still passing"], out)
    is_rc = lambda b: b and b["label"].startswith("rc.")
    cmp_t = cmp_table("previous RC", lambda r: r["b"] if is_rc(r["b"]) else None) + cmp_table("previous release", lambda r: r["rel"] if is_rc(r["b"]) else (r["b"] if r["b"] and r["b"]["label"] and not is_rc(r["b"]) else r["rel"]))
    cl, checks = [], []
    def add(check, result, ok, blocks=True, key=None):
        name = plain(check)
        waived = (not ok) and blocks and name in waive
        cl.append([check, result, acc_pill if waived else tick(ok)])
        # which platforms miss this check, with their own result (used by the analysis prompt)
        miss = [r["a"]["label"] for r in rows if key and not r[key]]
        misses = [plain(x) for x in result.split(" &nbsp;|&nbsp; ") if any(x.startswith(esc(l) + ": ") for l in miss)]
        checks.append(dict(check=name, result=plain(result), met=bool(ok), blocks=bool(blocks), waived=waived, misses=misses))
    add(f"Pass rate is {MIN_PASS:.0f}% or more", per(lambda r: f'{r["pct"]:.1f}%'), allv("ok_pass"), key="ok_pass")
    if labels: add(f"No drop compared with {'the previous RC' if n > 1 and labels[0].startswith('rc.') else 'the previous release'} ({esc(prev_rc)})", per(lambda r: d1(r["pct"], r["b"]["pct"]) if r["b"] else "n/a"), allv("ok_reg"), key="ok_reg")
    if rel_lab and n > 1: add(f"No drop compared with the previous release ({esc(rel_lab)})", per(lambda r: d1(r["pct"], r["rel"]["pct"]) if r["rel"] else "n/a"), allv("ok_rel"), key="ok_rel")
    add(f"Stable across the last {nruns} nightly runs" if nruns > 1 else "Stability (needs 2 or more nightly runs)", per(lambda r: f'{r["spread"]:.1f} pts apart' if r["multi"] else "n/a, one run"), allv("ok_steady"), key="ok_steady")
    add(f"Every nightly run is {MIN_PASS:.0f}% or more", per(lambda r: f'lowest {r["worst"]:.1f}%'), allv("ok_worst"), key="ok_worst")
    if labels: add(f"{esc(prev_rc)} passes still pass ({KEEP_MIN:.0f}% or more)", per(lambda r: f'{r["keep"]:.1f}%' if r["b"] else "n/a"), allv("ok_keep"), key="ok_keep")
    add(f"Applicable tests were run ({RUN_MIN:.0f}% or more)", per(lambda r: f'{r["run"]:.1f}% run' + (f' ({r["nexec"]} not run)' if r["nexec"] else "")), allv("ok_all"), C.RUN_MIN_ENFORCED, key="ok_all")
    if tk: add("All release tickets resolved or integrated", f"{len(tk) - len(open_t)} of {len(tk)} tickets", not open_t)
    if labels: add(f"Unknown failures not higher than {esc(prev_rc)}", per(lambda r: f'{r["unk"]} (was {r["b"]["unk"]})' if r["b"] else "n/a"), allv("ok_unk"), key="ok_unk")
    failed = [c["check"] for c in checks if not c["met"] and c["blocks"]]
    unknown = [w for w in waive if w not in failed]
    if unknown: raise ReleaseMailError("Cannot accept a check that did not fail: " + "; ".join(unknown[:3]))
    accepted = [c["check"] for c in checks if c["waived"]]
    go = natural_go or (bool(failed) and len(accepted) == len(failed))
    verdict = "Go-Ahead" if go else "Needs review"
    subj = f"[{'GO' if go else 'REVIEW'}] {ver} | " + " | ".join(f'{r["a"]["label"]} {r["pct"]:.1f}%' for r in rows) + " | Test Automation result"
    chk = table(["Check", "Result", "Met?"], cl)
    if accepted: chk += f'<p style="margin:12px 0 0;font-size:15px"><b>Accepted by {esc(sender_name)} despite not meeting:</b> {esc("; ".join(accepted))}.</p>'
    cmpwith = []
    if labels: cmpwith.append(("Previous RC " if labels[0].startswith("rc.") else "Previous release ") + prev_rc)
    if rel_lab and n > 1: cmpwith.append(f"previous release {rel_lab}")
    cmpwith.append(f"the last {nruns} nightly run{'s' if nruns > 1 else ''}")
    info = table(["Item", "Details"], [["Version", esc(ver)], ["Platforms", ", ".join(esc(r["a"]["label"]) for r in rows)], ["Result", ("&#128994; " if go else "&#128992; ") + verdict], ["Compared with", ", ".join(cmpwith)]])
    kinds = collections.Counter(t["issue_type"] for t in tk)
    bugs = kinds.get("Bug", 0); feats = [t for t in tk if t["issue_type"] in ("Story", "Task")]
    short = lambda t: re.sub(r"\s+", " ", re.sub(r"^\s*(CLONE\s*-\s*)?", "", t["summary"])).strip()
    short = (lambda f: (lambda t: (f(t)[:95].rsplit(" ", 1)[0] + "...") if len(f(t)) > 98 else f(t)))(short)
    feats.sort(key=lambda t: (t["issue_type"] != "Story", t["key"]))
    # highlight priority: typed in the tab > saved highlights file > tickets labelled release-highlight > first 10 Story/Task one-liners
    hf = os.path.join(HIGHLIGHT_DIR, f"highlights_{release}.{rc}.json")
    marked = [t for t in tk if "release-highlight" in t.get("labels", [])]
    if highlights:
        hl, hl_src = highlights, "typed in the tab"
    elif os.path.exists(hf):
        with open(hf) as fh: hl = json.load(fh)
        hl_src = "saved highlights file (Before wording not yet confirmed by the owner)"
    elif marked:
        hl, hl_src = [[t["key"], short(t)] for t in marked[:C.HIGHLIGHT_FALLBACK_COUNT]], "tickets labelled release-highlight"
    else:
        hl, hl_src = [[t["key"], short(t)] for t in feats[:C.HIGHLIGHT_FALLBACK_COUNT]], "first Story/Task tickets"
    if not hl: hl_src = "none"
    if hl and isinstance(hl[0], dict):
        high = table(["What changed", "Before", "Now"], [[f'<b>{esc(x["area"])}</b>' + (f'<br><span style="font-size:13px">{esc(x["key"])}</span>' if x.get("key") else ""), esc(x["before"]), esc(x["now"])] for x in hl])
    else:
        high = table(["Ticket", "Highlight"], [[esc(k), esc(v)] for k, v in hl]) if hl else ""
    if tk:
        content = f'{h_("&#128230; What is in this release")}<p style="margin:0 0 12px;font-size:16px">{len(tk)} tickets: {bugs} bug fixes and {len(tk) - bugs} features, improvements and tasks.' + (" Key changes, in simple words:" if high else "") + f'</p>{high}'
    elif highlights:       # no ticket list, but the user typed highlights: show them rather than drop them silently
        content = f'{h_("&#128230; What is in this release")}<p style="margin:0 0 12px;font-size:16px">Key changes, in simple words:</p>{high}'
    else:
        content = ""
    srows = [["Tests in the suite", *[f'{r["a"]["ov"]["total"]:,}' for r in rows]], ["Executed on the device", *[f'{r["ex"]:,}' for r in rows]],
             ["Passed", *[f'<b>{r["a"]["cur"]["pass_count"]:,}</b>' for r in rows]], ["Not applicable to the device", *[f'{r["a"]["ov"]["not_applicable"]:,}' for r in rows]]]
    if labels: srows.append([f"Failures fixed since {prev_rc}", *[(f'{r["b"]["fixed"]}' if r["b"] else "n/a") for r in rows]])
    srows.append(["Nightly runs analysed", *[f'{len(r["a"]["runs"])}' for r in rows]])
    stats = table(["Test automation"] + [esc(r["a"]["label"]) for r in rows], srows)
    k = min(3, len(rows)); w = 100 // k
    boxes = "".join('<tr>' + "".join(f'<td width="{w}%" style="padding:0 8px 16px"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border:2px solid {ACC[i % 4][0]};border-radius:12px"><tr><td align="center" style="padding:14px 8px"><div style="font-size:13px;font-weight:800;letter-spacing:.1em;color:{ACC[i % 4][0]}">{esc(r["a"]["label"].upper())}</div><div style="font-size:44px;line-height:50px;font-weight:800;color:{ACC[i % 4][0]}">{r["pct"]:.1f}%</div><div style="font-size:13px">pass rate</div></td></tr></table></td>' for i, r in list(enumerate(rows))[c:c + k]) + '</tr>' for c in range(0, len(rows), k))
    ds = [round(r["pct"], 1) - round(r["b"]["pct"], 1) for r in rows if r["b"]]
    word = "in line with" if all(abs(x) < 1 for x in ds) else "up from" if all(x >= 1 or abs(x) < 1 and x >= 0 for x in ds) else "down from" if all(x <= -1 or abs(x) < 1 and x <= 0 for x in ds) else "compared with"
    base_txt = (", " + word + " " + prev_rc + " (" + " and ".join(f'{r["b"]["pct"]:.1f}%' for r in rows if r["b"]) + ")") if labels else ""
    steady = f' Results stayed steady across the last {nruns} nightly runs.' if nruns > 1 and allv("ok_steady") else (f' Based on {nruns} nightly run{"s" if nruns > 1 else ""}.')
    h = h_
    pending = "" if C.CRITERIA_APPROVED else " Limits are proposed and pending approval."
    body = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light dark"><meta name="supported-color-scheme" content="light dark"><title>{esc(subj)}</title></head>
<body style="margin:0;padding:18px;font-family:'Segoe UI',Roboto,Helvetica,Arial,sans-serif;font-size:15px;line-height:22px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td bgcolor="{"#0f766e" if go else "#b45309"}" style="background:{"#0f766e" if go else "#b45309"};background-image:linear-gradient(120deg,{"#047857,#4f46e5" if go else "#b45309,#be123c"});border-radius:12px;padding:22px 26px;color:#ffffff">
<div style="font-size:13px;letter-spacing:.12em;font-weight:700;color:#ffffff">&#129514; TEST AUTOMATION RESULT</div>
<div style="font-size:30px;line-height:36px;font-weight:800;color:#ffffff;padding-top:4px">{esc(ver)} &nbsp;&#8226;&nbsp; {verdict}</div>
<div style="font-size:15px;color:#ecfdf5;padding-top:4px">Test automation is complete on {" and ".join(esc(r["a"]["label"]) for r in rows)}.</div></td></tr></table>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 -6px 0"><tr><td colspan="{k}" height="16" style="font-size:0;line-height:0">&nbsp;</td></tr>{boxes}</table>
{h("&#128203; Release Information")}{info}
{h("&#127919; Overview")}<p style="margin:0;font-size:18px;line-height:28px">Pass rate is {" and ".join(f'<b>{r["pct"]:.1f}%</b> on {esc(r["a"]["label"])}' for r in rows)}{base_txt}.{steady}</p>
{h("&#128202; Results")}{res}
{h("&#129514; Test Automation Statistics")}{stats}
{cmp_t}
{content}
{h("&#9989; Sign-off Criteria")}{chk}
<p style="margin:16px 0 0;font-size:13px">Pass rate = passed &divide; executed tests (not-applicable tests excluded). &quot;No drop&quot; means the difference is within normal variation (95% interval, {TOLERANCE:.0f}-pt margin).{pending}</p>
<p style="margin:18px 0 0">Thanks &amp; Regards,<br><b>{esc(sender_name)}</b></p></body></html>"""
    return dict(subject=subj, html=body, go=go, analysis_prompt=analysis_prompt(ver, rows, checks, open_t, tk), verdict=verdict, version=ver, checks=checks, accepted=accepted, failed=failed, warnings=warns, highlights_source=hl_src,
                tickets=dict(total=len(tk), open=len(open_t)),
                platforms=[dict(label=r["a"]["label"], pass_pct=round(r["pct"], 1), build_number=r["a"]["cur"]["build_number"],
                                built_at_ist=to_ist(r["a"]["cur"].get("built_at")), nightly_runs=len(r["a"]["runs"])) for r in rows])


# ---------------------------------------------------------------- preview store and sending
def make_preview(release, rc, platform_labels, highlights, sender_email, sender_name, waive_checks=None, builds=None):
    release, rc, platforms = check_inputs(release, rc, platform_labels)
    if not valid_email(sender_email): raise ReleaseMailError(f"Sender address must be a @{C.ALLOWED_DOMAIN} address")
    sender_known(sender_email)
    name = clean_name(sender_name or name_from_email(sender_email))
    hl = clean_highlights(highlights)
    res = build_simple(release, rc, platforms, hl, name, waive_checks=waive_checks, picks=clean_picks(builds, platforms))
    res.update(generated_at_ist=now_ist(), sender_name=name, release=release, rc=rc, platform_labels=[p[0] for p in platforms],
               thresholds=thresholds(), criteria_approved=C.CRITERIA_APPROVED)
    pid = uuid.uuid4().hex
    os.makedirs(PREVIEW_DIR, exist_ok=True)
    tmp = os.path.join(PREVIEW_DIR, pid + ".tmp")
    with open(tmp, "w") as fh: json.dump(dict(res, sent=[]), fh)
    os.replace(tmp, os.path.join(PREVIEW_DIR, pid + ".json"))
    _prune_previews()
    res["preview_id"] = pid
    return res


def _prune_previews(max_age_h=48):
    try:
        cut = time.time() - max_age_h * 3600
        for fn in os.listdir(PREVIEW_DIR):
            p = os.path.join(PREVIEW_DIR, fn)
            if os.path.getmtime(p) < cut: os.remove(p)
    except OSError:
        pass


def load_preview(pid):
    if not re.fullmatch(r"[0-9a-f]{32}", pid or ""): raise ReleaseMailError("Unknown preview: press Preview again")
    try:
        with open(os.path.join(PREVIEW_DIR, pid + ".json")) as fh: return json.load(fh)
    except OSError:
        raise ReleaseMailError("That preview has expired: press Preview again")


def thresholds():
    return dict(min_pass=C.MIN_PASS, tolerance_pts=C.TOLERANCE, spread_pts=C.SPREAD, keep_min=C.KEEP_MIN, run_min=C.RUN_MIN,
                run_min_enforced=C.RUN_MIN_ENFORCED, approved=C.CRITERIA_APPROVED)


def check_recipients(recipients):
    """Exactly what the user typed, trimmed and de-duplicated; anything not @netradyne.com is refused (nothing is added)."""
    if not isinstance(recipients, list) or not recipients: raise ReleaseMailError("Enter at least one recipient")
    out, bad = [], []
    for r in recipients:
        r = str(r).strip()
        if not r: continue
        if not valid_email(r): bad.append(r)
        elif r.lower() not in [o.lower() for o in out]: out.append(r)
    if bad: raise ReleaseMailError(f"Only @{C.ALLOWED_DOMAIN} addresses are allowed. Not accepted: {', '.join(bad[:5])}")
    if not out: raise ReleaseMailError("Enter at least one recipient")
    if len(out) > C.MAX_RECIPIENTS: raise ReleaseMailError(f"At most {C.MAX_RECIPIENTS} recipients")
    return out


def send_mail(preview_id, recipients, confirm, acknowledge_review):
    """Queue the previewed mail in Jenkins job Build_Report_Mailer. Returns {status: queued|failed, recipients, ...}; never raises for a Jenkins problem."""
    import requests
    to = check_recipients(recipients)
    if confirm is not True: raise ReleaseMailError("Sending needs the confirm step")
    p = load_preview(preview_id)
    if not p["go"] and acknowledge_review is not True:
        raise ReleaseMailError("This mail says Needs review: confirm that you want to send it anyway")
    user, token = os.environ.get("JENKINS_USER", ""), os.environ.get("JENKINS_TOKEN", "")
    out = dict(recipients=to, subject=p["subject"], verdict=p["verdict"], sent_at_ist=now_ist())
    if not user or not token:
        return dict(out, status="failed", detail="JENKINS_USER / JENKINS_TOKEN are not set in the backend .env")
    data = {"MAIL_TO": ",".join(to), "MAIL_SUBJECT": p["subject"], "MAIL_BODY": p["html"].replace("${", "&#36;{")}   # emailext expands ${...} tokens
    try:
        # same as the rest of the backend's Jenkins calls (internal host): certificate not verified
        r = requests.post(C.JENKINS_MAILER_URL, data=data, auth=(user, token), timeout=30, allow_redirects=False, verify=False)
    except requests.RequestException as e:
        logger.warning("mailer request failed: %s", type(e).__name__)
        return dict(out, status="failed", detail=f"Could not reach Jenkins ({type(e).__name__})")
    if r.status_code in (200, 201):
        out.update(status="queued", http_status=r.status_code, queue_url=r.headers.get("Location", ""),
                   detail="Queued in Jenkins job Build_Report_Mailer. Delivery is done by Jenkins and is not confirmed here.")
    elif r.status_code in (301, 302, 303, 401, 403):
        out.update(status="failed", http_status=r.status_code, detail="Jenkins refused the login (token expired or no permission for Build_Report_Mailer)")
    else:
        out.update(status="failed", http_status=r.status_code, detail=f"Jenkins answered HTTP {r.status_code}")
    logger.info("release mail %s: %s to %d recipient(s) (HTTP %s)", p.get("version"), out["status"], len(to), out.get("http_status"))
    try:
        p["sent"].append(dict(at=out["sent_at_ist"], to=to, status=out["status"]))
        with open(os.path.join(PREVIEW_DIR, preview_id + ".json"), "w") as fh: json.dump(p, fh)
    except OSError:
        pass
    return out
