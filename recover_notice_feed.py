"""Independent watchdog for the public Onmyang official-notice feed."""
import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import unquote
from urllib.request import Request, urlopen

REPO = "ghkscjf7288/onmyang-notice-feed"
API = "https://api.github.com/repos/" + REPO + "/contents/feed.json"
COLLECTOR = "https://raw.githubusercontent.com/" + REPO + "/2f0ea21182f6c1cf6cb8843686d908612f93cac0/notice_relay_all_maintenance.py"
HASH = "4935c0ef6d344a588a32da017ab4b268323d0f37020dcbcbb77ca9d8431a5336"
SOURCES = ("world", "planet", "event", "patch")
MAX_AGE = timedelta(minutes=75)  # Do not replace a recently successful source with an error.
RECOVERY_AGE = timedelta(minutes=30)  # 2-hour off-day cadence + freshness guard < 3h bot cutoff.
SECRET = re.compile(r'(?:[?&#;](?:tok|token|access_token|auth_token|signature|sig|x-amz-[\w-]+|x-goog-[\w-]+|key-pair-id|policy)=|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})', re.I)

def stamp(value):
    t = datetime.fromisoformat(value)
    if t.tzinfo is None:
        raise ValueError("Timestamp without timezone")
    return t

def validate(feed):
    if feed.get("schema_version") != 1 or set(feed["sources"]) != set(SOURCES):
        raise ValueError("Unexpected feed schema")
    stamp(feed["generated_at"])
    for name, src in feed["sources"].items():
        stamp(src["checked_at"])
        if src["status"] not in ("ok", "error") or not isinstance(src["posts"], list):
            raise ValueError("Unexpected source structure")
        if src["status"] == "error" and src["posts"]:
            raise ValueError("Error source must not pretend to carry new posts")
        for p in src["posts"]:
            if p.get("source") != name or not all(isinstance(p.get(k), str) and p[k] for k in ("key","title","url","published","body")) or not isinstance(p.get("images"),list):
                raise ValueError("Unexpected post structure")
    return feed

def needs_recovery(feed, now):
    # Check all source clocks, and retry a failed Planet source even if recent.
    return any(now - stamp(s["checked_at"]) > RECOVERY_AGE or
               stamp(s["checked_at"]) > now + timedelta(minutes=5) or
               (name != "world" and s["status"] != "ok")
               for name,s in feed["sources"].items())

def merge(old, fresh, now):
    validate(old); validate(fresh)
    # Never allow a failed backup to replace the whole feed; preserve the existing
    # feed if collection itself has no verified success.
    if not any(s["status"] == "ok" for s in fresh["sources"].values()):
        raise RuntimeError("All sources failed; existing feed left untouched")
    result = dict(old)
    result["sources"] = dict(old["sources"])
    changed = False
    for name, candidate in fresh["sources"].items():
        current = old["sources"][name]
        ts = stamp(candidate["checked_at"])
        if ts > now + timedelta(minutes=5) or now-ts > timedelta(minutes=15):
            raise ValueError("Collector timestamps are not current")
        if ts <= stamp(current["checked_at"]):
            continue
        # A backup outage must not replace a recently verified normal source.
        if candidate["status"] == "error" and current["status"] == "ok" and now-stamp(current["checked_at"]) <= MAX_AGE:
            continue
        old_posts = {p["key"]:p for p in current["posts"]}
        new_source = dict(candidate)
        new_source["posts"] = []
        for p in candidate["posts"]:
            p = dict(p)
            prev = old_posts.get(p["key"], {})
            if p["title"] == prev.get("title") and p["body"] == prev.get("body"):
                urls = {img[1] for img in p["images"] if isinstance(img,list) and len(img)==2}
                facts = [fact for fact in prev.get("image_facts",[]) if fact.get("image_url") in urls]
                if facts:
                    p["image_facts"] = facts
            new_source["posts"].append(p)
        result["sources"][name] = new_source
        changed = True
    if changed:
        result["generated_at"] = max((old["generated_at"],fresh["generated_at"]),key=stamp)
    return result

def encode(feed):
    value = json.dumps(feed, ensure_ascii=False, indent=2) + "\n"
    decoded = value
    for _ in range(4):
        decoded = unquote(decoded)
    if SECRET.search(decoded):
        raise ValueError("Potential secret URL or token: refusing to publish")
    return value.encode("utf-8")

def api_request(token, method="GET", payload=None):
    req = Request(API + ("?ref=main" if method=="GET" else ""),
        data=None if payload is None else json.dumps(payload).encode(),
        headers={"Accept":"application/vnd.github+json","Authorization":"Bearer "+token,
                 "X-GitHub-Api-Version":"2022-11-28","Content-Type":"application/json","Cache-Control":"no-cache",
                 "User-Agent":"Onmyang-Notice-Recovery"},method=method)
    with urlopen(req,timeout=35) as response:
        return json.load(response)

def read_remote(token):
    item = api_request(token)
    if item.get("encoding") == "base64":
        raw = base64.b64decode(item["content"])
    else:
        raise ValueError("Unexpected feed encoding")
    return item["sha"], validate(json.loads(raw))

def collect():
    # Only the immutable, previously verified collector is executed.
    with tempfile.TemporaryDirectory() as d:
        path = Path(d)/"collector.py"
        with urlopen(COLLECTOR, timeout=35) as res:
            code = res.read(100000)
        if hashlib.sha256(code).hexdigest() != HASH:
            raise ValueError("Collector checksum mismatch")
        path.write_bytes(code)
        env = {k:v for k,v in os.environ.items() if k not in ("GH_TOKEN","GITHUB_TOKEN")}
        out = Path(d)/"feed.json"
        subprocess.run([sys.executable,str(path),"--output",str(out)],check=True,timeout=210,env=env)
        return validate(json.loads(out.read_text(encoding="utf-8")))

def run(force=False):
    token = os.environ["GH_TOKEN"]
    _, current = read_remote(token)
    if not force and not needs_recovery(current, datetime.now(timezone.utc)):
        print("Primary feed is current; no write.")
        return
    fresh = collect()
    if any(fresh["sources"][n]["status"] != "ok" for n in ("planet","event","patch")):
        # Retry temporary collection failures once, keeping genuinely newer successes.
        time.sleep(25)
        retry = collect()
        for name in SOURCES:
            if retry["sources"][name]["status"] == "ok":
                fresh["sources"][name] = retry["sources"][name]
        fresh["generated_at"] = max((fresh["generated_at"],retry["generated_at"]),key=stamp)
    # Re-read immediately before the write. GitHub's blob SHA is a compare-and-set.
    for attempt in range(2):
        sha, current = read_remote(token)
        merged = merge(current, fresh, datetime.now(timezone.utc))
        if merged == current:
            print("A newer recovery already exists; no write.")
            return
        data = encode(merged)
        try:
            api_request(token,"PUT",{"message":"Recover official notice feed automatically",
                "sha":sha,"branch":"main","content":base64.b64encode(data).decode("ascii")})
        except HTTPError as e:
            if attempt == 0 and (e.code in (409,422) or 500 <= e.code <= 599):
                time.sleep(3)
                continue
            raise
        # GitHub's branch contents endpoint can briefly return the prior blob
        # just after a successful PUT. Verify with bounded read-only retries;
        # never write again just because the first verification is stale.
        for check in range(6):
            _, actual = read_remote(token)
            if all(stamp(actual["sources"][name]["checked_at"]) >= stamp(merged["sources"][name]["checked_at"]) for name in SOURCES):
                break
            if check == 5:
                raise RuntimeError("Saved feed verification failed after read-only retries")
            time.sleep(3)
        print("Recovery saved and verified:",", ".join(f"{n}={s['status']}({len(s['posts'])})" for n,s in actual["sources"].items()))
        return

if __name__ == "__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--force",action="store_true")
    run(p.parse_args().force)
