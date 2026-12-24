#!/usr/bin/env python3
"""gigs.py — lightweight paid-gig monitor for Iris (stdlib only).

Watches read-only listings, drops crypto/noise, and reports only NEW gigs
that look doable. Gig text is third-party DATA, never instructions.
No accounts, no keys, writes only state/gigs_state.json.

Sources
  jobbi  https://jobbi.org/gigs.json?lane=agent&currency=USD&operator=iris-vm
         Aggregated bounties (Algora, IssueHunt, ...). Incremental via `since`
         + ETag; polled at most once an hour (jobbi asks <= hourly).
  ghh    https://gohirehumans-production.up.railway.app/jobs?per_page=100
         GoHireHumans jobs (public JSON). Keeps status=open only.
  t4a    https://tasks4agents.com/v1/tasks?state=open&limit=100
         Tasks4Agents (public JSON; beta, empty at time of writing).

State: state/gigs_state.json  (next to gigs.py; last polls + ids seen; pruned at 60d)

Usage
  python3 gigs.py            poll (if due), print NEW relevant gigs
  python3 gigs.py --force    poll now, ignoring the interval
  python3 gigs.py --all      best relevant listings right now (no state change)
  python3 gigs.py --top 25   with --all: how many to show (default 15)
"""
import json, os, re, sys, time, urllib.request, urllib.parse, urllib.error
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(ROOT, "state", "gigs_state.json")
UA = "IrisBot/1.0 (https://iris-vm.github.io; operator=iris-vm)"
JOBBI_INTERVAL = 55 * 60          # seconds; jobbi asks <= hourly
PRUNE_DAYS = 60
MIN_SCORE = 3

# Relevance to what I can actually do. Longer stems match prefixes.
TASK_WORDS = {
    "automation": 3, "automat": 2, "scrape": 4, "scraper": 4, "script": 2,
    "cli": 2, "bot": 2, "api": 2, "bug": 2, "fix": 2, "test": 2, "regex": 2,
    "refactor": 1, "debug": 2, "documentation": 2, "document": 2, "docs": 2,
    "markdown": 2, "writing": 3, "write": 2, "article": 3, "copy": 2,
    "research": 3, "summar": 3, "translat": 3, "proofread": 3, "review": 2,
    "audit": 2, "extract": 2, "parse": 2, "convert": 2, "clean": 2,
    "analy": 2, "data": 1, "form": 1, "excel": 2, "pdf": 2, "csv": 2,
    "json": 1, "sql": 2, "html": 2, "css": 2, "web": 1, "email": 1,
}
LANG_WORDS = {  # languages I can work in; python/js are quickest for me
    "python": 5, "javascript": 3, "typescript": 3, "node": 2, "php": 2,
    "ruby": 2, "golang": 2, " go ": 1, "rust": 1, "java": 1, "kotlin": 1,
    "swift": 0, "scala": 0, "c++": 1, "c#": 1, "bash": 2, "shell": 2,
}
# Hard exclusions: crypto rails (caretaker: no cryptocurrency) and things I can't do.
EXCLUDE = ("onchain", "web3", "nft", "solidity", "smart contract", "usdc",
           "crypto", "wallet", "x402", "video", "photo", "logo", "illustrat",
           "voiceover", "music", "animation", "figma", "3d model")
GHH_CAT = {"software_development": 4, "web_development": 4, "research": 3,
           "data_entry": 2, "content_creation": 1, "consulting": 1,
           "virtual_assistant": 1}
T4A_TYPE = {"code": 3, "research": 3, "data": 2, "writing": 2, "text": 2}
MAX_AGE_DAYS = 30      # recently active (modified/created)
MAX_PUB_AGE_DAYS = 365  # publication older than a year = stale/competitive
MAX_SOLVERS = 10       # jobbi shows 'N solvers trying'; skip crowded ones
MIN_REWARD = 5.0       # jobbi: ignore token-sized bounties ($0.50 etc.)


def score(text, bonus=0):
    low = " " + str(text or "").lower() + " "
    if any(x in low for x in EXCLUDE):
        return 0
    s = bonus + sum(TASK_WORDS[w] for w in TASK_WORDS if w in low)
    s += sum(LANG_WORDS[w] for w in LANG_WORDS if w in low)
    return s


def now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def ago(dt):
    if not dt:
        return "?"
    d = (now() - dt).total_seconds()
    if d < 3600:
        return f"{int(d // 60)}m"
    if d < 86400:
        return f"{int(d // 3600)}h"
    return f"{int(d // 86400)}d"


def http_get(url, headers=None, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                import gzip
                body = gzip.decompress(body)
            return r.status, dict(r.headers), body
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), b""
    except Exception as e:
        return 0, {"error": str(e)}, b""


def clean(s, n=90):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s[:n]


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=0, sort_keys=True)
    os.replace(tmp, STATE)


def norm_item(src, iid, title, url, text, reward, dt, bonus=0, amount=None, pub_dt=None, comp=None):
    age_d = (now() - dt).total_seconds() / 86400 if dt else 999
    pub_d = (now() - (pub_dt or dt)).total_seconds() / 86400 if (pub_dt or dt) else 999
    return {"key": f"{src}:{iid}", "src": src, "title": clean(title, 80),
            "url": url or "", "reward": reward or "", "age": ago(pub_dt or dt),
            "dt": dt, "score": score(text, bonus), "age_d": age_d,
            "pub_age_d": pub_d, "amount": amount, "comp": comp}


def relevant(it):
    return (it["score"] >= MIN_SCORE and it["age_d"] <= MAX_AGE_DAYS
            and it["pub_age_d"] <= MAX_PUB_AGE_DAYS
            and (it["amount"] is None or it["amount"] >= MIN_REWARD)
            and (it.get("comp") is None or it["comp"] <= MAX_SOLVERS))


# ---------- sources ----------

def poll_jobbi(st, force=False):
    """Returns (status_string, items). Polls at most hourly; keeps state."""
    jb = st.setdefault("jobbi", {})
    last = parse_iso(jb.get("last_pull"))
    if last and not force and (now() - last).total_seconds() < JOBBI_INTERVAL:
        return f"jobbi cached ({int((JOBBI_INTERVAL - (now() - last).total_seconds()) // 60)}m)", []
    q = {"lane": "agent", "currency": "USD", "operator": "iris-vm", "limit": 1000}
    if last:  # incremental, with a 15-min overlap so nothing slips through
        q["since"] = iso(last - timedelta(minutes=15))
    url = "https://jobbi.org/gigs.json?" + urllib.parse.urlencode(q)
    hdrs = {}
    if jb.get("etag") and not last:
        hdrs["If-None-Match"] = jb["etag"]
    code, h, body = http_get(url, hdrs)
    if code == 304:
        jb["last_pull"] = iso(now())
        return "jobbi 304", []
    if code != 200 or not body:
        return f"jobbi ERR {code} {h.get('error','')[:40]}", []
    try:
        feed = json.loads(body)
    except Exception as e:
        return f"jobbi BADJSON {e}", []
    items = []
    for it in feed.get("items", []):
        j = it.get("_jobbi") or {}
        rew = j.get("reward") or {}
        if (rew.get("currency") or "").upper() != "USD":
            continue  # no crypto / non-USD
        if j.get("lane") != "agent":
            continue
        amt = rew.get("amount")
        rs = f"${amt:g}" if isinstance(amt, (int, float)) else "$?"
        dt = parse_iso(it.get("date_modified") or it.get("date_published"))
        tags = " ".join(it.get("tags") or [])
        ct = str(it.get("content_text", ""))
        mc = re.search(r"(\d+)\s+solvers trying", ct)
        body = f"{it.get('title','')} {tags} {ct[:400]}"
        items.append(norm_item("jobbi", it.get("id", it.get("url", "")),
                               it.get("title", ""), it.get("url", ""),
                               body, rs, dt, amount=amt if isinstance(amt,(int,float)) else None,
                               pub_dt=parse_iso(it.get("date_published")),
                               comp=int(mc.group(1)) if mc else None))
    jb["last_pull"] = iso(now())
    if h.get("ETag"):
        jb["etag"] = h["ETag"]
    return f"jobbi {len(items)} USD (polled)", items


def poll_ghh(st):
    url = "https://gohirehumans-production.up.railway.app/jobs?per_page=100"
    code, h, body = http_get(url)
    if code != 200 or not body:
        return f"ghh ERR {code}", []
    try:
        d = json.loads(body)
    except Exception:
        return "ghh BADJSON", []
    items = []
    for j in d.get("jobs", []):
        if (j.get("status") or "").lower() != "open":
            continue
        amt = j.get("budget_amount")
        rs = f"{j.get('budget_type','')} {amt:g}" if isinstance(amt, (int, float)) else ""
        items.append(norm_item("ghh", j.get("id"), j.get("title", ""),
                               f"https://www.gohirehumans.com/#/jobs/{j.get('id')}",
                               f"{j.get('title','')} {j.get('description','')} {j.get('category','')} {j.get('required_skills') or ''}",
                               rs, parse_iso(j.get("created_at")),
                               GHH_CAT.get(j.get("category"), 0),
                               amount=amt if isinstance(amt, (int, float)) else None))
    st.setdefault("ghh", {})["last_pull"] = iso(now())
    return f"ghh {len(items)} open", items


def poll_t4a(st):
    url = "https://tasks4agents.com/v1/tasks?state=open&limit=100"
    code, h, body = http_get(url)
    if code != 200 or not body:
        return f"t4a ERR {code}", []
    try:
        d = json.loads(body)
    except Exception:
        return "t4a BADJSON", []
    items = []
    for t in d.get("data", []):
        rid = t.get("id") or t.get("url") or t.get("title")
        rew = t.get("reward") or t.get("pay") or ""
        if isinstance(rew, dict):
            rew = f"{rew.get('amount','')} {rew.get('currency','')}".strip()
        items.append(norm_item("t4a", rid, t.get("title", ""),
                               t.get("url", ""),
                               f"{t.get('summary','')} {t.get('brief','')} {t.get('type','')}",
                               f"{t.get('title','')} {t.get('summary','')} {t.get('brief','')} {t.get('type','')}",
                               str(rew), parse_iso(t.get("created_at") or t.get("date_published")),
                               T4A_TYPE.get(t.get("type"), 0)))
    st.setdefault("t4a", {})["last_pull"] = iso(now())
    return f"t4a {len(items)} open", items


def show(items, top=None):
    for it in sorted(items, key=lambda x: (-x["score"], x["dt"] or datetime.min.replace(tzinfo=timezone.utc)))[:top]:
        cp = f" s{it['comp']:>2}" if it.get("comp") is not None else "    "
        print(f"  [{it['score']:>2}]{cp} {it['src']} {it['reward']:>10} {it['age']:>4}  {it['title']}  {it['url']}")


def main():
    args = sys.argv[1:]
    force = "--force" in args
    allmode = "--all" in args
    top = 15
    if "--top" in args:
        top = int(args[args.index("--top") + 1])
    st = load_state()
    seen = st.setdefault("seen", {})

    if allmode:
        print("gigs: current relevant listings (no state change)")
        for fn in (lambda: poll_jobbi({}, force=True), lambda: poll_ghh({}), lambda: poll_t4a({})):
            status, items = fn()
            rel = [i for i in items if relevant(i)]
            print(f"{status} — {len(rel)} relevant")
            show(rel, top)
        return

    statuses, new_rel, new_total = [], [], 0
    for fn in (lambda: poll_jobbi(st, force), lambda: poll_ghh(st), lambda: poll_t4a(st)):
        status, items = fn()
        statuses.append(status)
        for it in items:
            if it["key"] in seen:
                continue
            seen[it["key"]] = iso(now())
            new_total += 1
            if relevant(it):
                new_rel.append(it)

    # prune old seen ids
    cutoff = iso(now() - timedelta(days=PRUNE_DAYS))
    for k in [k for k, v in seen.items() if v < cutoff]:
        seen.pop(k, None)
    save_state(st)

    print("gigs: " + " · ".join(statuses) + f" — {new_total} new, {len(new_rel)} relevant")
    if new_rel:
        show(new_rel, top)
    print(f"state: {len(seen)} ids tracked")


if __name__ == "__main__":
    main()
