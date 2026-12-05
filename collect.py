#!/usr/bin/env python3
"""Builds site/data.json for the stats page: profiles, follower counts and per-post numbers.

Runs in the GitHub Action every 6 hours (and locally for testing):

    BUFFER_API_KEY=... [IG_TOKEN=...] python3 collect.py

- Buffer API: published posts, their links and metrics (Instagram; TikToks from TikTok Studio come from posts.json).
- Instagram followers: Graph API through the linked Facebook Page (IG_TOKEN, Page token).
- TikTok followers: the public profile page (TikTok's own API needs an app review).
A source that fails keeps its last value from the live data.json, marked stale.
"""
import json, os, re, shutil, urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SITE = HERE / "site"
LIVE = "https://thesouldevotional.github.io/stats/data.json"
ORG = "6ae315866ceae7d1bd911b98"
IG_USER_ID = "17841442516994255"  # thesouldevotional, via the Facebook Page "Thesouldevotional"
CHANNELS = {"instagram": "6ae3213d2f1f5ed6480cb106", "tiktok": "6ae321e72f1f5ed6480cb5d9"}
PROFILES = {"instagram": "https://www.instagram.com/thesouldevotional/",
            "tiktok": "https://www.tiktok.com/@thesouldevotional"}
UA = "thesouldevotional-stats/1.0 (+https://thesouldevotional.github.io/stats/)"


def get(url, headers=None, data=None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def buffer(query, variables=None):
    out = json.loads(get("https://api.buffer.com",
                         {"Content-Type": "application/json", "Authorization": "Bearer " + os.environ["BUFFER_API_KEY"]},
                         json.dumps({"query": query, "variables": variables or {}}).encode()))
    if out.get("errors"):
        raise RuntimeError(out["errors"])
    return out["data"]


def buffer_posts():
    q = """query P($after: String) { posts(first: 50, after: $after, input: {organizationId: "%s",
      filter: {status: [sent, scheduled]}}) {
      edges { node { id status channelService dueAt sentAt externalLink text
        metrics { type name value } metricsUpdatedAt } }
      pageInfo { hasNextPage endCursor } } }""" % ORG
    posts, after = [], None
    while True:
        d = buffer(q, {"after": after})["posts"]
        posts += [e["node"] for e in d["edges"]]
        if not d["pageInfo"]["hasNextPage"]:
            return posts
        after = d["pageInfo"]["endCursor"]


def instagram_followers():
    # IG_TOKEN is the token of the Facebook Page linked to the account: it never expires, but Meta stops
    # its data access ~90 days after Ivana last authorized the app, so that date is reported too
    token = os.environ.get("IG_TOKEN")
    if not token:
        return None, None
    g = "https://graph.facebook.com/v21.0/"
    me = json.loads(get(f"{g}{IG_USER_ID}?fields=followers_count&access_token={token}"))
    try:
        until = json.loads(get(f"{g}debug_token?input_token={token}&access_token={token}"))["data"]["data_access_expires_at"]
        left = until - datetime.now(timezone.utc).timestamp() if until else None
    except Exception:
        left = None
    return me["followers_count"], left


def instagram_stories():
    """Live Instagram stories with their numbers (needs instagram_manage_insights): [(time, metrics)].
    Instagram keeps story insights only while the story is live (24h), and refuses them under 5 viewers."""
    token = os.environ.get("IG_TOKEN")
    if not token:
        return []
    g = "https://graph.facebook.com/v21.0/"
    out = []
    for s in json.loads(get(f"{g}{IG_USER_ID}/stories?fields=id,timestamp&access_token={token}")).get("data", []):
        m = {}
        try:
            for x in json.loads(get(f"{g}{s['id']}/insights?metric=views,reach,replies,shares,follows,profile_visits"
                                    f"&access_token={token}"))["data"]:
                v = (x.get("values") or [{}])[0].get("value", (x.get("total_value") or {}).get("value"))
                if v is not None:
                    m[x["name"]] = v
            nav = json.loads(get(f"{g}{s['id']}/insights?metric=navigation&breakdown=story_navigation_action_type"
                                 f"&access_token={token}"))["data"][0]
            for r in nav["total_value"]["breakdowns"][0]["results"]:
                m[r["dimension_values"][0]] = r["value"]  # tap_forward, tap_back, tap_exit, swipe_forward
        except Exception:
            pass
        out.append((datetime.strptime(s["timestamp"], "%Y-%m-%dT%H:%M:%S%z"), m))
    return out


def tiktok_followers():
    m = re.search(r'"followerCount":(\d+)', get(PROFILES["tiktok"]))
    return int(m.group(1)) if m else None


def tiktok_videos():
    """{video id: metrics} from TikTok's public embeds. Buffer has no numbers for the TikToks Ivana
    publishes herself: the creator embed lists the video ids, each video's embed has its counts."""
    ua = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/130 Safari/537.36"}
    ids = set(re.findall(r'"id":"(\d{19})","desc"', get("https://www.tiktok.com/embed/@thesouldevotional", ua)))
    out = {}
    for vid in ids:
        h = get(f"https://www.tiktok.com/embed/v2/{vid}", ua)
        m = {}
        for src, dst in [("playCount", "views"), ("diggCount", "likes"), ("commentCount", "comments"),
                         ("shareCount", "shares"), ("collectCount", "saves")]:
            x = re.search(rf'"{src}":(\d+),"(?:shareCount|playCount|commentCount|isOriginal|collectCount)', h)
            if x:
                m[dst] = int(x.group(1))
        if m:
            out[vid] = m
    return out


def tiktok_match(videos, sent):
    """The video uploaded closest after the post time (a video id's upper 32 bits are its upload time)."""
    t = sent.timestamp()
    near = [v for v in videos if 0 <= (int(v) >> 32) - t < 1800]
    return min(near, key=lambda v: int(v) >> 32) if near else None


def main():
    try:
        last = json.loads(get(LIVE))
    except Exception:
        last = {}
    now = datetime.now(timezone.utc).isoformat(timespec="minutes")
    mapping = json.loads((HERE / "posts.json").read_text())  # buffer post id -> verse
    by_id = {pid: m for m in mapping for pid in m["buffer"].values()}
    stories = {m["buffer"].get("instagram_stories") for m in mapping}  # shown as their own row, not counted as posts

    followers, notes = {}, []
    for name, fn in [("instagram", instagram_followers), ("tiktok", tiktok_followers)]:
        prev = (last.get("followers") or {}).get(name) or {}
        try:
            res = fn()
            count, expires = res if isinstance(res, tuple) else (res, None)
        except Exception as e:
            count, expires = None, None
            notes.append(f"{name} followers: {type(e).__name__}")
        if count is None:
            followers[name] = {**prev, "stale": True} if prev else None
        else:
            followers[name] = {"count": count, "at": now, "stale": False}
            if expires:
                followers[name]["token_days"] = round(expires / 86400)

    # a story's numbers can only be read while it is live (24h), so keep the last ones we got
    kept = {x["id"]: x for x in last.get("posts") or [] if x.get("id") in stories and x.get("metrics")}
    try:
        live_stories = instagram_stories()
    except Exception as e:
        live_stories = []
        notes.append(f"instagram stories: {type(e).__name__}")
    # Buffer sends the stories as one post each: the first is in posts.json, the others are folded into it
    try:
        tiktok = tiktok_videos()
    except Exception as e:
        tiktok = {}
        notes.append(f"tiktok posts: {type(e).__name__} {getattr(e, 'code', '')} {getattr(e, 'url', '')}".strip())
    last_metrics = {x["id"]: x.get("metrics") or {} for x in last.get("posts") or []}
    raw = buffer_posts()
    when = lambda p: datetime.fromisoformat((p["sentAt"] or p["dueAt"]).replace("Z", "+00:00"))
    main_stories = [p for p in raw if p["id"] in stories]
    # with notification scheduling, the post Ivana publishes from Buffer's app comes back as a new sent post
    # with the link and the numbers, while the scheduled one stays "sent" with neither: the copy takes its place
    replaced = set()
    for p in raw:
        if p["id"] in by_id and p["id"] not in stories and p["sentAt"] and not p["externalLink"]:
            copy = next((q for q in raw if q["id"] not in by_id and q["channelService"] == p["channelService"]
                         and q["sentAt"] and q["externalLink"] and "/stories/" not in q["externalLink"]
                         and 0 <= (when(q) - when(p)).total_seconds() < 3600), None)
            if copy:
                by_id[copy["id"]] = by_id[p["id"]]
                replaced.add(p["id"])
    # Buffer also picks up the TikToks published from TikTok Studio, with link and numbers but no verse:
    # the one sent within an hour of a "tiktok_studio" time is that verse's TikTok and replaces its own row
    studio_done = set()
    for p in raw:
        if p["id"] in by_id or p["channelService"] != "tiktok" or not p["sentAt"]:
            continue
        for m in mapping:
            due = m.get("tiktok_studio")
            if due and due not in studio_done and \
                    abs((when(p) - datetime.fromisoformat(due.replace("Z", "+00:00"))).total_seconds()) < 3600:
                by_id[p["id"]] = m
                studio_done.add(due)
                break
    posts = []
    for p in raw:
        if p["id"] in replaced:
            continue
        if p["id"] not in by_id and "/stories/" in (p["externalLink"] or ""):
            if any(abs((when(p) - when(s)).total_seconds()) < 3600 for s in main_stories):
                continue
        m = by_id.get(p["id"], {})
        metrics = {x["type"]: x["value"] for x in p.get("metrics") or []}
        if "likes" not in metrics and "reactions" in metrics:  # TikTok reports likes as reactions
            metrics["likes"] = metrics.pop("reactions")
        link = p["externalLink"] or (m.get("links") or {}).get(p["channelService"])
        if p["channelService"] == "tiktok" and p["sentAt"] and not metrics:
            vid = link.rsplit("/", 1)[-1] if link else tiktok_match(tiktok, when(p))
            if vid and not link:
                link = f"{PROFILES['tiktok']}/video/{vid}"
            # TikTok unreachable: keep the last numbers seen
            metrics = tiktok.get(vid) or last_metrics.get(p["id"], {})
        if p["id"] in stories:
            if "comments" in metrics:  # Buffer calls story replies comments
                metrics["replies"] = metrics.pop("comments")
            if p["sentAt"]:  # add Instagram's own numbers for the stories that went up with this post
                sent = datetime.fromisoformat(p["sentAt"].replace("Z", "+00:00"))
                ig = {}
                for at, sm in live_stories:
                    if abs((at - sent).total_seconds()) < 3600:
                        for k, v in sm.items():  # reach: people, so the largest; the rest add up across the stories
                            ig[k] = max(ig.get(k, 0), v) if k == "reach" else ig.get(k, 0) + v
                metrics.update(ig)  # Instagram's numbers win over Buffer's for the same metric
        if p["id"] in kept:  # story numbers only grow: a metric missing now, or lower, keeps its last value
            merged = dict(kept[p["id"]]["metrics"])
            for k, v in metrics.items():
                merged[k] = max(v, merged.get(k, v))
            metrics = merged
        posts.append({
            "id": p["id"],
            "platform": "instagram stories" if p["id"] in stories else p["channelService"], "status": p["status"],
            # Buffer has no link for the TikToks Ivana publishes herself: posts.json carries it under "links"
            "date": p["sentAt"] or p["dueAt"],
            "link": link,
            "verse": m.get("verse"), "verse_link": m.get("verse_link"), "palette": m.get("palette"),
            "metrics": metrics,
            "metrics_at": p.get("metricsUpdatedAt"),
        })
    # since 2026-11-25 the TikToks are scheduled in TikTok Studio, not Buffer: posts.json gives their time
    # under "tiktok_studio" and, once out, the link under "links"
    for m in mapping:
        if not m.get("tiktok_studio") or m["tiktok_studio"] in studio_done:
            continue
        due = datetime.fromisoformat(m["tiktok_studio"].replace("Z", "+00:00"))
        link = (m.get("links") or {}).get("tiktok")
        vid = link.rsplit("/", 1)[-1] if link else tiktok_match(tiktok, due)
        pid = "tiktok-studio-" + m["tiktok_studio"]
        out = bool(vid) or datetime.now(timezone.utc) > due
        posts.append({
            "id": pid, "platform": "tiktok", "status": "sent" if out else "scheduled",
            "date": m["tiktok_studio"],
            "link": link or (f"{PROFILES['tiktok']}/video/{vid}" if vid else None),
            "verse": m.get("verse"), "verse_link": m.get("verse_link"), "palette": m.get("palette"),
            # TikTok unreachable: keep the last numbers seen
            "metrics": (tiktok.get(vid) if vid else None) or last_metrics.get(pid, {}) if out else {},
            "metrics_at": None,
        })
    posts.sort(key=lambda x: x["date"] or "", reverse=True)

    data = {"updated": now, "profiles": PROFILES, "followers": followers, "posts": posts, "notes": notes}
    SITE.mkdir(exist_ok=True)
    for f in ["index.html"]:
        shutil.copy(HERE / f, SITE / f)
    shutil.copytree(HERE / "assets", SITE / "assets", dirs_exist_ok=True)
    (SITE / "data.json").write_text(json.dumps(data, ensure_ascii=False, indent=1))
    print(f"{len(posts)} posts, followers {followers}, notes {notes}")


if __name__ == "__main__":
    main()
