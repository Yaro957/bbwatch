#!/usr/bin/env python3
"""bbwatch: score public bug bounty programs and alert via Telegram.

Scoring philosophy: low-hanging fruit first.
  - Fast response rate  → less backlog, less competition
  - Wildcards           → unexplored attack surface
  - Bounty sweet spot   → $3k-$20k (huge payouts = overcrowded programs)
  - Medium scope        → too big = well-known = crowded

Data: arkadiyt/bounty-targets-data (H1, Bugcrowd, Intigriti, YesWeHack).
Standard library only — no pip installs needed.

Usage:
  python bbwatch.py            # alert on new good programs / scope growth
  python bbwatch.py --digest   # send the top-N ranking
"""
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

BASE = ("https://raw.githubusercontent.com/arkadiyt/"
        "bounty-targets-data/main/data/")
FILES = {
    "hackerone": "hackerone_data.json",
    "bugcrowd":  "bugcrowd_data.json",
    "intigriti": "intigriti_data.json",
    "yeswehack": "yeswehack_data.json",
}
HOME  = Path.home()
STATE = HOME / ".bbwatch_state.json"
ENV   = HOME / ".bbwatch.env"

MIN_SCORE  = 50   # only alert at or above this (0-100)
TOP_N      = 10   # size of the digest
SCOPE_JUMP = 3    # alert when in-scope assets grow by this many
MIN_BOUNTY = 500  # skip programs with known bounty below this ($)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_env():
    cfg = {}
    if ENV.exists():
        for line in ENV.read_text().splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip()
    return cfg


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------

def fetch(fname, retries=3):
    """Fetch with simple retry + backoff so flaky runners don't drop data."""
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                BASE + fname, headers={"User-Agent": "bbwatch/1.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except Exception as e:
            if attempt == retries - 1:
                raise
            time.sleep(5 * (attempt + 1))


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def asset_name(a):
    if isinstance(a, dict):
        return str(a.get("asset_identifier") or a.get("target")
                   or a.get("endpoint") or "")
    return str(a)


def normalize(platform, p):
    # Bugcrowd uses target_groups[].targets instead of targets.in_scope
    if platform == "bugcrowd":
        all_targets = []
        for grp in (p.get("target_groups") or []):
            all_targets += grp.get("targets", [])
        scope = all_targets
    else:
        scope = (p.get("targets") or {}).get("in_scope") or []

    assets = [asset_name(a) for a in scope]
    d = {
        "platform": platform,
        "name":     p.get("name") or p.get("handle") or "?",
        "url":      p.get("url") or "",
        "n":        len(assets),
        "wild":     sum(1 for a in assets if "*" in a),
        "bounty":   True,
        "maxb":     None,   # None = unknown on this platform
        "resp":     None,   # None = unknown on this platform
    }
    if platform == "hackerone":
        d["bounty"] = bool(p.get("offers_bounties"))
        d["resp"]   = p.get("response_efficiency_percentage")
        if p.get("submission_state") not in (None, "open"):
            d["bounty"] = False
    elif platform == "bugcrowd":
        d["maxb"]   = num(p.get("max_payout"))
        d["bounty"] = d["maxb"] > 0
    elif platform == "intigriti":
        mb          = p.get("max_bounty") or {}
        d["maxb"]   = num(mb.get("value") if isinstance(mb, dict) else mb)
        d["bounty"] = d["maxb"] > 0
    elif platform == "yeswehack":
        d["maxb"]   = num(p.get("max_bounty"))
        d["bounty"] = d["maxb"] > 0 and not p.get("vdp")
        if not d["url"]:
            slug = p.get("slug") or p.get("id")
            if slug:
                d["url"] = "https://yeswehack.com/programs/" + str(slug)
    return d


# ---------------------------------------------------------------------------
# Scoring  (weights add to 100)
# ---------------------------------------------------------------------------

def score(d):
    """
    35 pts — Response rate
        Fast = less backlog, researchers get paid = less competition.
        Unknown gets a neutral 17 (mid-point).

    25 pts — Wildcards
        Each wildcard = unexplored subdomain space.
        Capped at 6 wildcards for full marks.

    30 pts — Bounty sweet spot ($3k-$20k)
        Below $500  → 0  (not worth time)
        $500-$3k    → rising (0-15)
        $3k-$20k    → full marks zone (15-30) ← sweet spot
        >$20k       → capped at 30 (crowded top-tier programs)
        Unknown (H1) → neutral 15

    10 pts — Scope sweet spot (10-50 assets)
        <5 assets   → 0 (nearly empty)
        5-50 assets → rising to 10
        >50 assets  → slowly drops (huge scope = well-known = crowded)
    """
    # Response
    rsp = 17 if d["resp"] is None else min(num(d["resp"]), 100) / 100 * 35

    # Wildcards
    wild = min(d["wild"] / 6, 1) * 25

    # Bounty sweet spot
    mb = d["maxb"]
    if mb is None:
        pay = 15
    elif mb < 500:
        pay = 0
    elif mb <= 3000:
        pay = (mb - 500) / 2500 * 15          # 0 → 15
    elif mb <= 20000:
        pay = 15 + (mb - 3000) / 17000 * 15   # 15 → 30
    else:
        pay = 30                               # capped

    # Scope sweet spot
    n = d["n"]
    if n < 5:
        scp = 0
    elif n <= 50:
        scp = (n - 5) / 45 * 10               # rises to 10
    else:
        scp = max(3, 10 - (n - 50) / 30)      # gently drops, floor at 3

    return round(rsp + wild + pay + scp)


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def fmt(d):
    mb = "?" if d["maxb"] is None else "$%d" % d["maxb"]
    rs = "?" if d["resp"] is None else "%s%%" % d["resp"]
    return ("[%d] %s (%s)\n  bounty: %s | response: %s | scope: %d (%d wildcard)\n  %s"
            % (d["score"], d["name"], d["platform"], mb, rs,
               d["n"], d["wild"], d["url"]))


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def send(cfg, text):
    token, chat = cfg.get("BOT_TOKEN"), cfg.get("CHAT_ID")
    if not token or not chat:
        print(text)
        return
    for i in range(0, len(text), 3800):
        data = urllib.parse.urlencode(
            {"chat_id": chat, "text": text[i:i + 3800],
             "disable_web_page_preview": "true"}).encode()
        urllib.request.urlopen(
            "https://api.telegram.org/bot%s/sendMessage" % token,
            data=data, timeout=30)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    cfg    = load_env()
    digest = "--digest" in sys.argv
    progs  = []

    for platform, fname in FILES.items():
        try:
            for p in fetch(fname):
                d = normalize(platform, p)
                # Skip VDPs and programs below minimum bounty (if known)
                if not d["bounty"]:
                    continue
                if d["maxb"] is not None and d["maxb"] < MIN_BOUNTY:
                    continue
                # Skip empty-scope programs
                if d["n"] == 0:
                    continue
                d["score"] = score(d)
                progs.append(d)
        except Exception as e:
            print("skip %s: %s" % (platform, e))

    if not progs:
        send(cfg, "bbwatch: no data fetched")
        return

    old      = json.loads(STATE.read_text()) if STATE.exists() else {}
    baseline = not old
    alerts   = []

    for d in progs:
        key  = d["platform"] + ":" + d["name"]
        prev = old.get(key)
        if d["score"] >= MIN_SCORE and not baseline:
            if prev is None:
                alerts.append("NEW\n" + fmt(d))
            elif d["n"] - prev["n"] >= SCOPE_JUMP:
                alerts.append("SCOPE +%d\n%s" % (d["n"] - prev["n"], fmt(d)))
            elif prev and d["score"] - prev["score"] >= 15:
                alerts.append("IMPROVED +%d pts\n%s"
                              % (d["score"] - prev["score"], fmt(d)))
        old[key] = {"n": d["n"], "score": d["score"]}

    STATE.write_text(json.dumps(old))

    if digest or baseline:
        top = sorted(progs, key=lambda x: x["score"], reverse=True)[:TOP_N]
        send(cfg, "Top %d programs (low-hanging fruit first):\n\n" % TOP_N
             + "\n\n".join(map(fmt, top)))
    if alerts:
        send(cfg, "\n\n".join(alerts))


if __name__ == "__main__":
    main()
