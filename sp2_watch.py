#!/usr/bin/env python3
"""sp2_watch — daily health check for the sp2 video fleet.

Exists because of the 2026-08-02 blackout: every brand stopped publishing on the
same day when the content batch ran out, and nothing noticed for 23 days. Two
things go quiet without complaining -- an empty content queue, and a brand whose
cron has silently stopped rendering. This watches both.

Stdlib only + notify.py, matching warrior_watch.py.
"""
import json, os, re, subprocess, sys, urllib.error, urllib.parse, urllib.request
from datetime import date, datetime
from pathlib import Path

SP2 = Path(os.path.expanduser("~/sp2-hyperframes"))
REPO = os.path.expanduser("~/second-brain-production")

# A queue under WARN days of runway is already a countdown to a silent stop.
WARN_ROWS, CRIT_ROWS = 7, 3
# Brands render on a cadence, not daily; only shout once a miss is unambiguous.
STALE_DAYS = 4
# A render is not a post. 2026-10-24..26 mega rendered daily, Metricool took 0/4
# channels each time (token revoked), and this watch said "last:1d" — healthy.
# Ledger lines "-> N/M" are the post evidence; daily brands miss after 2 days.
POST_STALE_DAYS = 2
# Entries can wrap (angles hold newlines), so the date and "-> N/M" may sit on
# different lines: track the date of the entry we are inside.
ENTRY_RE = re.compile(r"^- (\d{4}-\d{2}-\d{2}) \d{2}:\d{2} ")
RESULT_RE = re.compile(r" -> (\d+)/(\d+) ")
# A leg mega_daily.py queued to a channel Metricool shows as unlinked. "-> 3/4" still
# counts as posted, so 2026-10-05..12-02 Threads sat unlinked while this watch said ok.
UNLINKED_RE = re.compile(r"'(\w+)': 'queued-UNLINKED")
# One missed day can be a blip in Metricool's profile read; two in a row is a real unlink.
UNLINKED_DAYS = 2

# SP2 for these brands moved to their JonOps container (social-poster-2) on
# 2026-09-19 to stop two engines double-posting into the same Metricool brand.
# Their brand.json stays here (the configs are still the reference copy), but
# nothing renders on this box any more, so a stale-render alarm would be noise.
# The containers report their own health via Telegram + `degraded` SKILL_RESULT.
CONTAINER_OWNED = {
    # moved off this box 2026-09-19 (were double-posting via both engines)
    "organicaromas", "taiwanmerch", "utamaspice",
    # never rendered here — container-only since the 2026-06 migration; their
    # stale "last render" dates are migration artefacts, not outages
    "customcreative", "welovehoroscope", "villaamrita",
}


def env_value(key):
    for line in open(os.path.join(REPO, ".env")):
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def notify(title, msg):
    subprocess.run(["uv", "run", "python", ".claude/scripts/notify.py", title, msg],
                   cwd=REPO, timeout=120, check=False)


def queue_depth(brand, cfg, tok):
    """READY rows in whatever queue actually feeds this brand's publishing.

    A LOCAL hooks.jsonl wins over Airtable. MEGA publishes from hooks.jsonl via
    mega_daily.py; its Airtable Social Queue is only the upstream supply that
    mega_refill_hooks.py drains into hooks.jsonl. Measuring Airtable would
    report the depth of the wrong bucket.

    This used to key off "are the airtable ids blank" as the tell that a brand
    was hooks.jsonl-based. That broke the moment those ids were filled in to
    wire up the bridge (2026-09-20): the watch flipped to the empty upstream
    and reported mega queue:0 while hooks.jsonl held 26 ready rows. Presence of
    the file is the honest signal, not absence of config.
    """
    sq = cfg.get("social_queue") or {}
    hooks = SP2 / brand / "hooks.jsonl"
    if hooks.exists():
        rows = [json.loads(l) for l in hooks.read_text().splitlines() if l.strip()]
        return sum(1 for r in rows if not r.get("done") and r.get("fails", 0) < 3)
    if not all(sq.get(k) for k in ("base_id", "table_id", "status_field", "ready_value")):
        return None
    q = urllib.parse.urlencode({
        "filterByFormula": f"{{{sq['status_field']}}}='{sq['ready_value']}'",
        "pageSize": 100, "fields[]": sq["status_field"],
    })
    req = urllib.request.Request(
        f"https://api.airtable.com/v0/{sq['base_id']}/{sq['table_id']}?{q}",
        headers={"Authorization": f"Bearer {tok}"})
    return len(json.loads(urllib.request.urlopen(req, timeout=30).read())["records"])


def last_render(brand):
    runs = sorted((SP2 / brand / "renders").glob("run-*/*.mp4"),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    if not runs:
        return None
    return date.fromtimestamp(runs[0].stat().st_mtime)


def last_posted(brand):
    """Date of the newest ledger run that at least one channel accepted."""
    led = SP2 / brand / "daily-ledger.md"
    if not led.exists():
        return None
    best = cur = None
    for line in led.read_text().splitlines():
        m = ENTRY_RE.match(line)
        if m:
            cur = date.fromisoformat(m.group(1))
        r = RESULT_RE.search(line)
        if r and cur and int(r.group(1)) > 0:
            best = max(best or cur, cur)
    return best


def unlinked_legs(brand):
    """{network: first run date} for channels unlinked on every recent ledger run.

    Walks runs newest-first and keeps a network only while each run marks it
    UNLINKED, so a reconnect clears the alarm on the next run."""
    led = SP2 / brand / "daily-ledger.md"
    if not led.exists():
        return {}
    runs, cur = [], None   # [(run date, {unlinked nets})] in file order
    for line in led.read_text().splitlines():
        m = ENTRY_RE.match(line)
        if m:
            cur = date.fromisoformat(m.group(1))
        if RESULT_RE.search(line) and cur:
            runs.append((cur, set(UNLINKED_RE.findall(line))))
    streak = {}
    for i, (d, nets) in enumerate(reversed(runs)):
        live = nets if i == 0 else nets & set(streak)
        if not live:
            break
        streak = {n: d for n in live}
    return streak


def metricool_auth_ok():
    """None = no token/unknown; False = Metricool rejects the shared token."""
    tok = env_value("METRICOOL_API_TOKEN")
    if not tok:
        return None
    req = urllib.request.Request(
        "https://app.metricool.com/api/admin/simpleProfiles?userId=3328790",
        headers={"X-Mc-Auth": tok})
    try:
        urllib.request.urlopen(req, timeout=30)
        return True
    except urllib.error.HTTPError as e:
        return False if e.code in (401, 403) else None
    except Exception:
        return None


def main():
    tok = env_value("AIRTABLE_API_KEY") or env_value("AIRTABLE_TOKEN")
    lines, problems = [], []

    auth = metricool_auth_ok()
    lines.append(f"metricool token: {'ok' if auth else 'REJECTED' if auth is False else 'unknown'}")
    if auth is False:
        problems.append("🚨 Metricool rejects METRICOOL_API_TOKEN (401) — nothing schedules "
                        f"until it is replaced in {REPO}/.env")

    for cfg_path in sorted(SP2.glob("*/brand.json")):
        brand = cfg_path.parent.name
        if brand in CONTAINER_OWNED:
            lines.append(f"{brand}: container-owned (social-poster-2) — not watched here")
            continue
        cfg = json.loads(cfg_path.read_text())
        bits = []

        try:
            n = queue_depth(brand, cfg, tok)
        except Exception as e:
            n = None
            bits.append(f"queue:ERR({type(e).__name__})")
        if n is not None:
            bits.append(f"queue:{n}")
            if n <= CRIT_ROWS:
                problems.append(f"🚨 {brand}: {n} ready rows — will stop publishing within days")
            elif n < WARN_ROWS:
                problems.append(f"⚠️ {brand}: {n} ready rows — refill soon")

        lr = last_render(brand)
        if lr:
            age = (date.today() - lr).days
            bits.append(f"last:{lr} ({age}d)")
            if age >= STALE_DAYS:
                problems.append(f"⚠️ {brand}: no render in {age} days (last {lr})")
        else:
            bits.append("last:never")

        lp = last_posted(brand)
        if lp:
            page = (date.today() - lp).days
            bits.append(f"posted:{lp} ({page}d)")
            if page >= POST_STALE_DAYS:
                problems.append(f"🚨 {brand}: nothing accepted by Metricool in {page} days "
                                f"(last {lp}) — see {brand}/daily-ledger.md")

        for net, since in sorted(unlinked_legs(brand).items()):
            days = (date.today() - since).days
            bits.append(f"{net}:UNLINKED")
            if days >= UNLINKED_DAYS:
                problems.append(f"⚠️ {brand}: {net} is unlinked in Metricool since {since} "
                                f"({days}d) — every post to it fails until it is reconnected")

        lines.append(f"{brand}: " + " ".join(bits))

    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    body = f"[{ts}]\n" + "\n".join(lines)
    print(body)
    log = SP2 / "sp2-watch.log"
    log.open("a").write(body.replace("\n", " || ") + "\n")

    if problems:
        notify("sp2 fleet health", "\n".join(problems) + "\n\n" + "\n".join(lines))
    return 1 if any(p.startswith("🚨") for p in problems) else 0


if __name__ == "__main__":
    sys.exit(main())
