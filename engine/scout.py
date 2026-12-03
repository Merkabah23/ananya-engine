"""Agent 1, the scout: once a month, turn Reddit threads into candidate topics.

Primary source: Reddit's public RSS (engine/reddit.py). If Reddit blocks the runner,
fall back to Claude's own web search over reddit.com.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from . import config, corpus, llm, state
from .reddit import Blocked, Reddit

BATCH = 20             # threads per scout call
COMMENT_THREADS = 12   # comments are fetched for this many of the most promising threads (each costs a 30s gap)
MIN_THREADS = 30       # below this, also use the web-search fallback


def _informative(t: dict) -> bool:
    """Skip memes and image posts: the scout needs words."""
    return len(t["body"]) >= 200 or len(t["title"].split()) >= 9


def _fetch_rss() -> list[dict]:
    cfg = json.loads((config.DATA / "subreddits.json").read_text())
    try:
        rd = Reddit()
    except Blocked as e:
        state.log("scout", str(e))
        return []
    threads: list[dict] = []
    misses = 0
    for s in cfg["subreddits"]:
        try:
            got = [t for t in rd.top_threads(s["name"], cfg["per_subreddit"]) if _informative(t)]
        except Blocked as e:
            state.log("scout", f"Reddit blocked this runner ({e}); switching to web search")
            break
        except Exception as e:  # a renamed or private subreddit should not stop the month
            state.log("scout", f"skipped r/{s['name']}: {e}")
            misses += 1
            if misses >= 2 and not threads:  # 3 Dec: Reddit now answers 404/403 to every logged-out feed request; one
                state.log("scout", "first two subreddits failed; treating Reddit as blocked, switching to web search")
                break                         # failing sub is a renamed sub, two in a row with nothing read is a block
            continue
        for t in got:
            t["territory_hint"] = s["territory_hint"]
            t["top_comments"] = []
        threads += got
        state.log("scout", f"r/{s['name']}: {len(got)} usable threads")
    # Best-ranked, wordiest threads first; fetch their comments.
    threads.sort(key=lambda t: (t["rank"], -len(t["body"])))
    for t in threads[:COMMENT_THREADS]:
        try:
            t["top_comments"] = rd.top_comments(t["url"], cfg["comments_per_thread"])
        except Blocked as e:
            state.log("scout", f"comments blocked, continuing without: {e}")
            break
        except Exception as e:
            state.log("scout", f"no comments for {t['id']}: {e}")
    return threads


def _fetch_websearch() -> list[dict]:
    """Fallback when Reddit refuses logged-out feeds (it has since Dec 2026): web search finds last month's most-discussed
    Indian Reddit threads, a few subreddits per search, in parallel. Reddit pages are never fetched: the search results'
    titles and snippets are the evidence. 3 Dec: one search asking for 40 threads across all subreddits returned 0."""
    cfg = json.loads((config.DATA / "subreddits.json").read_text())
    names = [s["name"] for s in cfg["subreddits"]]
    hints = {s["name"].lower(): s["territory_hint"] for s in cfg["subreddits"]}
    groups = [names[i:i + 3] for i in range(0, len(names), 3)]

    def search(group: list[str]) -> list[dict]:
        subs = ", ".join("r/" + n for n in group)
        ask = (f"Use web search to find the most-discussed Reddit threads from the last 30 days in {subs} (search queries like "
               f"'site:reddit.com/r/{group[0]} <topic>', one subreddit at a time). Focus on everyday life: money, family, "
               "relationships, work, cities, social media, films, brands. Skip memes, news reposts and politics. Use only what the "
               "search results show (titles, snippets, dates); do not open reddit.com pages. Never invent a thread or a URL: list "
               "only threads that appeared in your search results, with their exact URL. Find up to 10.\n\n"
               'Return only JSON: {"threads": [{"sub": "...", "title": "...", "url": "https://www.reddit.com/r/.../comments/...", '
               '"rank": 1, "body": "1-3 sentence summary from the result", "top_comments": ["a theme the snippet shows, if any"]}]}')
        return llm.call_json(config.MODEL_JUDGE, ask, stage="scout-search", tools=[llm.web_search_tool()],
                             timeout=900).get("threads", [])

    found = []
    for got in llm.pmap(search, groups):
        if isinstance(got, Exception):
            state.log("scout", f"a Reddit web search failed: {str(got)[:150]}")
            continue
        found += got
    threads, seen = [], set()
    for t in found:
        url = str(t.get("url", ""))
        if "reddit.com/r/" not in url or "/comments/" not in url or url in seen:
            continue
        seen.add(url)
        t["id"] = url.rstrip("/").split("/comments/")[1].split("/")[0]
        t["territory_hint"] = hints.get(str(t.get("sub", "")).lower().removeprefix("r/"), "any")
        t.setdefault("top_comments", [])
        t.setdefault("body", "")
        threads.append(t)
    state.log("scout", f"web search found {len(threads)} threads")
    return threads


def tired_tropes() -> str:
    lines = (config.DATA / "tired_tropes.txt").read_text().splitlines()
    return "\n".join(f"- {l}" for l in lines if l.strip() and not l.startswith("#"))


NEWS_THEMES = {
    "brands": "how brands launched, priced, advertised and sold things to Indians, campaigns people argued about, fees and pricing changes people noticed",
    "startups": "Indian startups and business: funding rounds, IPOs, shutdowns, layoffs, founders in the news, quick commerce and D2C fights, business moves people talked about",
    "consumers": "consumer behaviour in India: what people are buying, skipping, switching to or queueing for, and the surveys and sales numbers behind it",
    "world": "world news and geopolitics that changed something for ordinary Indians: oil and fuel prices, tariffs and trade, visas and jobs abroad, the rupee, global companies, travel; how it lands in Indian lives, never party politics",
    "sports": "sport Indians followed and argued about: cricket, football, chess, the Olympics and other events, fandom, the money and business of sport",
    "trending": "what was trending in India this week: the moments, phrases, products and debates everyone was talking about online and offline",
    "work": "office life and how companies treat people: appraisals, layoffs, return to office, hiring, policies, AI at work",
    "internet": "what people did and argued about online: creators, Instagram and app changes, viral moments, how people behave on the internet",
    "screen": "films, OTT shows and music people were watching and arguing about, what worked and what flopped",
    "society": "money, status, cities, dating and friendship, everyday behaviour and new rules that change daily life",
}


# Two themes per web search: the same coverage in half the calls (the scan was ~11% of all model spend).
NEWS_SCANS = [("brands", "startups"), ("consumers", "society"), ("world", "trending"), ("sports", "screen"), ("work", "internet")]
NEWS_REUSE_DAYS = 5


def _fetch_news() -> list[dict]:
    """What happened in India in the last 30 days, scanned as five paired themes in parallel."""
    def scan(pair: tuple) -> list[dict]:
        areas = " AND ".join(NEWS_THEMES[t] for t in pair)
        ask = (f"Search the web for what happened in India in the last 30 days in these two areas: {areas}. "
               "Focus on what ordinary working Indians actually noticed, talked about or felt. Open each page with WebFetch "
               "and take the date from the page itself, never from memory. Skip anything older than 30 days, party "
               "politics, crime and disasters. Find 14 distinct items, at least 6 from each area, each with its source.\n\n"
               'Return only JSON: {"items": [{"source": "news", "title": "...", "date": "YYYY-MM-DD as printed on the page", '
               '"url": "...", "body": "3-5 sentences: what happened, any key number exactly as the page states it, and what people '
               'are saying about it"}]}')
        return llm.call_json(config.MODEL_JUDGE, ask, stage=f"scout-news-{'+'.join(pair)}",
                             tools=[llm.web_search_tool(), "WebFetch"], timeout=1800).get("items", [])
    results = llm.pmap(scan, NEWS_SCANS)
    items, seen = [], set()
    for theme, res in zip(NEWS_SCANS, results):
        if isinstance(res, Exception):
            state.log("scout", f"news scan '{theme}' failed: {res}")
            continue
        for i in res:
            url = i.get("url", "")
            if url.startswith("http") and url not in seen:
                seen.add(url)
                items.append(dict(i, id=f"news-{len(items) + 1}", rank=len(items) + 1, top_comments=[], territory_hint="any"))
    state.log("scout", f"news scan: {len(items)} items")
    return items


def fetch_reddit(month: str | None = None) -> list[dict]:
    """Slow (rate-limited) Reddit fetch, run as its own job the day before the monthly run."""
    month = month or datetime.now(timezone.utc).strftime("%Y-%m")
    cached = state.read(month, "reddit.json")
    if cached is not None:
        return cached
    threads = _fetch_rss()
    # 3 Dec: the web-search fallback is off. The search index carries no reddit.com pages any more (four searches
    # returned only Airbnb, news and Statista), so it cost calls and always found 0 threads. Reddit evidence needs
    # REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET; without them topics come from the news scan alone.
    if len(threads) < MIN_THREADS:
        state.log("scout", f"only {len(threads)} Reddit threads; topics come from the news scan"
                  + ("" if os.getenv("REDDIT_CLIENT_ID") else " (set REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET for Reddit)"))
    state.write(threads, month, "reddit.json")
    return threads


def _evergreen(persona: str, n: int = 24) -> list[dict]:
    """Observations with no news hook: everyday things seen differently. Facts are never needed."""
    demand = json.loads((config.DATA / "demand.json").read_text())["subjects"]
    ask = llm.fill(llm.prompt("evergreen"), persona=persona, tired_tropes=tired_tropes(), varun_hooks=corpus.all_hooks(),
                   demand="\n".join(f"- {d}" for d in demand), n=str(n))
    out = llm.call_json(config.MODEL_WRITER, ask, stage="scout-evergreen", timeout=1800)
    return [dict(t, news_peg=None, evidence=[]) for t in out.get("topics", [])]


def complete(topic: dict) -> bool:
    """A topic reaches the selector only with its moment, a real turn and a because. Facts are never required."""
    turn = topic.get("turn") if isinstance(topic.get("turn"), dict) else {}
    return bool(all(str(topic.get(k) or "").strip() for k in ("moment", "because"))
                and turn.get("believed") and turn.get("actually"))


def _attach_evidence(topics: list[dict], reddit: list[dict]) -> list[dict]:
    """Reddit as evidence: find threads where real people are living each topic, and take texture from them."""
    if not topics or not reddit:
        return topics
    index = "\n".join(f'{i}: r/{t["sub"]} | {t["title"]} | {t["body"][:140]}' for i, t in enumerate(reddit))
    batches = [topics[i:i + 15] for i in range(0, len(topics), 15)]

    def match_and_extract(batch: list[dict]) -> dict:
        claims = "\n".join(f'{k}: {t["claim"]}' for k, t in enumerate(batch))
        picks = llm.call_json(config.MODEL_JUDGE, (
            "Below are topics for Instagram posts and an index of this month's top Reddit threads from Indian subreddits. "
            "For each topic, list up to 4 threads where real people are clearly living or arguing about that pattern. "
            "Only real matches; most topics will have zero to two.\n\n## Topics\n" + claims + "\n\n## Threads\n" + index +
            '\n\nReturn only JSON: {"matches": [{"topic": 0, "threads": [12, 40]}]}'), stage="evidence-match")
        chosen = {m["topic"]: [i for i in m.get("threads", []) if isinstance(i, int) and 0 <= i < len(reddit)]
                  for m in picks.get("matches", []) if isinstance(m.get("topic"), int)}
        chosen = {k: v for k, v in chosen.items() if v and k < len(batch)}
        if not chosen:
            return {}
        material = "\n\n".join(
            f'## Topic {k}: {batch[k]["claim"]}\n' + "\n".join(
                f'- r/{reddit[i]["sub"]}: {reddit[i]["title"]}\n  {reddit[i]["body"][:900]}\n  Comments: '
                + " | ".join(reddit[i].get("top_comments", [])[:8]) for i in ids)
            for k, ids in chosen.items())
        details = llm.call_json(config.MODEL_JUDGE, (
            "For each topic, pull 2-5 concrete details from its Reddit threads that show how real people live this: "
            "numbers they mention, what was said, what they did. Paraphrase, no usernames, no verbatim quote longer than 8 words, "
            "nothing that is not in the text.\n\n" + material +
            '\n\nReturn only JSON: {"topics": [{"topic": 0, "real_details": ["..."]}]}'), stage="evidence-details")
        found = {d["topic"]: d.get("real_details", []) for d in details.get("topics", []) if isinstance(d.get("topic"), int)}
        return {k: (ids, found.get(k, [])) for k, ids in chosen.items()}

    for batch, res in zip(batches, llm.pmap(match_and_extract, batches)):
        if isinstance(res, Exception):
            state.log("scout", f"evidence step failed for a batch: {res}")
            continue
        for k, (ids, details) in res.items():
            t = batch[k]
            t["real_details"] = (t.get("real_details") or []) + details
            t["evidence"] = (t.get("evidence") or []) + [
                {"url": reddit[i]["url"], "sub": reddit[i]["sub"], "rank": reddit[i]["rank"]} for i in ids]
    return topics


def run(month: str | None = None, fresh_news: bool = False) -> list[dict]:
    """Culture first: topics come from what India is watching, buying and arguing about, plus evergreen
    observations. Reddit is then used as evidence and texture, never as the origin of a topic."""
    month = month or datetime.now(timezone.utc).strftime("%Y-%m")
    news = state.read(month, "news.json")
    scanned = (state.read(month, "news_at.json") or {}).get("at", "")
    recent = scanned > (datetime.now(timezone.utc) - timedelta(days=NEWS_REUSE_DAYS)).isoformat()
    if news is None or (fresh_news and not recent):  # a top-up rescans only when the last scan is 5+ days old
        news = _fetch_news()
        state.write(news, month, "news.json")
        state.write({"at": datetime.now(timezone.utc).isoformat()}, month, "news_at.json")
    reddit = [t for t in fetch_reddit(month) if "reddit.com" in t.get("url", "")]
    persona = llm.prompt("persona")
    prompt_head = llm.fill(llm.prompt("scout"), persona=persona, tired_tropes=tired_tropes()) + "\n\n## Items\n"
    batches = [news[i:i + BATCH] for i in range(0, len(news), BATCH)]
    jobs = [lambda b=b: llm.call_json(config.MODEL_JUDGE, prompt_head + json.dumps(b, ensure_ascii=False, indent=1),
                                      stage="scout") for b in batches] + [lambda: {"topics": _evergreen(persona)}]
    topics: list[dict] = []
    for n, out in enumerate(llm.pmap(lambda job: job(), jobs), 1):
        if isinstance(out, Exception):
            state.log("scout", f"scout job {n} failed: {out}")
            continue
        topics += out.get("topics", [])
        state.log("scout", f"scout job {n}: {len(out.get('topics', []))} topics")
    whole = [t for t in topics if complete(t)]
    state.log("scout", f"{len(whole)} of {len(topics)} topics have a moment, a turn and a because")
    topics = _attach_evidence(whole, reddit)
    run_tag = datetime.now(timezone.utc).strftime("%d%H%M")  # a re-scout mid-month never reuses an id a post already has
    for i, t in enumerate(topics, 1):
        t["id"] = f"{month}-{run_tag}-{i:03d}"
    state.write(topics, month, "candidates.json")
    backed = sum(1 for t in topics if any("reddit.com" in e.get("url", "") for e in t.get("evidence", [])))
    state.log("scout", f"{len(topics)} candidate topics from {len(news)} news items; {backed} backed by Reddit threads")
    return topics
