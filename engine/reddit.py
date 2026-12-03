"""Read the month's top threads and their top comments from Reddit.

Two ways in. With REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET set (a free "script" app from reddit.com/prefs/apps),
the official Data API over OAuth: real upvote order, fast, allowed. Without them, the public RSS feeds, which Reddit
has refused to logged-out clients since late 2026 (403/404 on every subreddit, 1-3 Dec), so the scout treats that as
blocked and carries on with news alone.

RSS mode needs no app or key. Feeds are listed best-first, so a thread's rank stands in for its
upvotes (RSS doesn't carry vote counts). Requests are spaced out because Reddit rate-limits
anonymous clients hard; a 429 triggers a long back-off.
"""
from __future__ import annotations

import html
import re
import time

import os

import requests

UA = "Mozilla/5.0 (compatible; ananya-engine/0.2; monthly topic research)"
GAP_SECONDS = 30          # between any two requests (Reddit 429s anonymous clients after ~10s gaps)
BACKOFF = [90, 240, 600]  # after a 429


class Blocked(Exception):
    pass


def _get(url: str) -> str:
    for wait in [0] + BACKOFF:
        if wait:
            time.sleep(wait)
        r = requests.get(url, headers={"User-Agent": UA}, timeout=30)
        time.sleep(GAP_SECONDS)
        if r.status_code == 200:
            return r.text
        if r.status_code in (403, 401):
            raise Blocked(f"{r.status_code} for {url}")
        if r.status_code != 429:
            r.raise_for_status()
    raise Blocked(f"still rate-limited after back-off: {url}")


def _clean(fragment: str) -> str:
    text = html.unescape(html.unescape(fragment))
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"submitted by\s+/u/\S+.*$", "", text, flags=re.S)  # drop the RSS footer
    return re.sub(r"\s+", " ", text).strip()


def _entries(xml: str) -> list[dict]:
    out = []
    for e in re.findall(r"<entry>(.*?)</entry>", xml, re.S):
        title = re.search(r"<title>(.*?)</title>", e, re.S)
        link = re.search(r'<link href="(.*?)"', e)
        content = re.search(r'<content type="html">(.*?)</content>', e, re.S)
        out.append({"title": html.unescape(title.group(1)).strip() if title else "",
                    "url": link.group(1) if link else "",
                    "text": _clean(content.group(1)) if content else ""})
    return out


class OAuthReddit:
    """Reddit's official Data API, application-only OAuth (read-only public data, 100 requests a minute)."""
    API = "https://oauth.reddit.com"
    AGENT = "script:above-mrp-topic-research:v0.3"

    def __init__(self, client_id: str, secret: str):
        r = requests.post("https://www.reddit.com/api/v1/access_token", auth=(client_id, secret),
                          data={"grant_type": "client_credentials"}, headers={"User-Agent": self.AGENT}, timeout=30)
        if r.status_code in (401, 403) or "access_token" not in (r.json() if r.ok else {}):
            raise Blocked(f"Reddit API login failed ({r.status_code}); check REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET")
        self.headers = {"User-Agent": self.AGENT, "Authorization": f"bearer {r.json()['access_token']}"}

    def _get(self, path: str, params: dict) -> object:
        r = requests.get(self.API + path, params=params, headers=self.headers, timeout=30)
        time.sleep(1)
        if r.status_code in (401, 403):
            raise Blocked(f"{r.status_code} for {path}")
        r.raise_for_status()
        return r.json()

    def top_threads(self, sub: str, limit: int, min_upvotes: int = 0) -> list[dict]:
        data = self._get(f"/r/{sub}/top", {"t": "month", "limit": limit, "raw_json": 1})
        out = []
        for rank, c in enumerate(data["data"]["children"], 1):
            d = c["data"]
            if d.get("score", 0) < min_upvotes or d.get("stickied"):
                continue
            out.append({"id": d["id"], "sub": sub, "rank": rank, "upvotes": d.get("score", 0), "title": d["title"],
                        "body": (d.get("selftext") or "")[:1500], "url": "https://www.reddit.com" + d["permalink"]})
        return out

    def top_comments(self, thread_url: str, n: int) -> list[str]:
        tid = thread_url.split("/comments/")[1].split("/")[0]
        data = self._get(f"/comments/{tid}", {"sort": "top", "limit": n, "depth": 1, "raw_json": 1})
        bodies = [c["data"].get("body", "") for c in data[1]["data"]["children"] if c.get("kind") == "t1"]
        return [b[:500] for b in bodies if b and b not in ("[deleted]", "[removed]")][:n]


def Reddit():  # noqa: N802 (kept as the name callers already use)
    cid, secret = os.getenv("REDDIT_CLIENT_ID"), os.getenv("REDDIT_CLIENT_SECRET")
    return OAuthReddit(cid, secret) if cid and secret else RSSReddit()


class RSSReddit:
    def top_threads(self, sub: str, limit: int, min_upvotes: int = 0) -> list[dict]:
        xml = _get(f"https://www.reddit.com/r/{sub}/top/.rss?t=month&limit={limit}")
        out = []
        for rank, e in enumerate(_entries(xml), 1):
            if "/comments/" not in e["url"]:
                continue
            out.append({"id": e["url"].split("/comments/")[1].split("/")[0], "sub": sub, "rank": rank,
                        "title": e["title"], "body": e["text"][:1500], "url": e["url"]})
        return out

    def top_comments(self, thread_url: str, n: int) -> list[str]:
        xml = _get(thread_url.rstrip("/") + f"/.rss?sort=top&limit={n + 1}")
        ents = _entries(xml)[1:]  # first entry is the post itself
        return [e["text"][:500] for e in ents if e["text"] and e["text"] not in ("[deleted]", "[removed]")][:n]
