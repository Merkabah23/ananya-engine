"""Agent 3, the writer (the Above MRP voice), with its editor loop.

sources (searched and fetched once) -> draft -> code checks -> editor -> Varun check -> fact check
Every failure goes back to the writer as notes, up to MAX_REWRITES times. Nothing after the writer
rewrites content; the only automatic edit is a mechanical one (splitting sentences, removing bold).
"""
from __future__ import annotations

import json
import random
import re
import statistics
import zlib

from . import caption, config, corpus, factgate, llm, state

FORMAT_RULES = {
    "carousel": "a reel of 6 to 8 text screens, as few as the idea needs, each read in a few seconds. Slide 1 is at "
                "most 25 words and ends with 'Swipe to read →'. The last slide is the payoff.",
    "single": "a single slide of 30-70 words, like a post someone types straight out of their head: a blunt take or "
              "prediction about India or this generation, a short rant, a satire list ('Literally everyone around me is:' "
              "then short lines starting with '- '), or a short open letter ('Dear ___,'). No 'Swipe to read'.",
}
MAX_PARAS = 2            # per slide: one beat, a setup and a turn (owner, 25 Nov: posts lost him mid-way)
MAX_SENTS_PER_PARA = 4
MAX_SENT_WORDS = 22  # 5th-grade scanability: most sentences far shorter
# Owner, 10 Nov 2026 (the pension, shagun and house-help posts): carousels of 8-10 slides, one beat per slide. Buffer
# and Instagram's API take 10 images at most, so 10 is a hard cap; above ~40 words a slide turns into a wall of text.
MIN_SLIDES, MAX_SLIDES = 5, 9   # 8 forced padding the editor rightly called dead (10 Nov run)
SLIDE_WORDS = (4, 30)    # Manu's cards average ~25 words; ours ran 31 with a 42 cap and the owner lost interest mid-post
HOOK_WORDS = 18          # slide 1 is the cover, shown as typed: the claim and its turn in one glance
POST_WORDS = (90, 200)   # owner, 25 Nov: 300-word posts were too long to hold; aim 130-180, about a minute
MAX_FIGURES = 12         # everyday rupee receipts carry the argument now (owner, 10 Nov); statistics still need a source
# Owner, 10 Nov 2026: "let's not drop the scanability, readability and ease of understanding". Every approved post
# reads at Flesch-Kincaid grade 2-5.3 with sentences of 8-11 words; the reference creator reads at 6.5-9.3.
MAX_GRADE = 6.5  # owner, 25 Nov: smooth ("not smooth") but easy ("reading can go more easy"): short plain sentences, linked
MAX_AVG_SENT = 12  # short sentences that link with And / So / Then; any one sentence stops at 22
MAX_LONG_WORDS = 13.0    # % of words with 3+ syllables
MIN_RHYTHM = 0.35        # sentence-length spread relative to the average (stdev / mean); a metronome rhythm reads as AI.
                         # 2 Dec: was an absolute 3.5 words, which failed short-sentence posts (the phonebook post sat at 3.75)
# "isn't X, it's Y" closes many of the reference creator's best posts; repeated mid-post it reads as a template.
REVERSAL = re.compile(r"\b(isn't|is not|wasn't|was not|aren't|never)\b[^.?!]{0,60}[.?!]\s*(it's|it is|it was|they're|"
                      r"she's|he's|that's|this is)\b|\bwas never about\b", re.I)
MONEY = re.compile(r"(₹\s?[\d,.]+(\s?(crore|cr|lakh|k))?|\brs\.?\s?[\d,.]+|[\d,.]+\s?(%|percent|crore|cr\b|lakh|lpa|million|billion))", re.I)


def _banned() -> list[re.Pattern]:
    lines = (config.DATA / "banned_phrases.txt").read_text().splitlines()
    return [re.compile(l.strip(), re.I) for l in lines if l.strip() and not l.startswith("#")]


def post_text(draft: dict) -> str:
    """Plain text of the post (bold markers removed)."""
    return "\n\n".join("\n\n".join(s["paragraphs"]) for s in draft["slides"]).replace("*", "")


_ABBREV = re.compile(r"\b(No|Mr|Mrs|Ms|Dr|Rs|vs|St|Jr|Sr|Inc|Ltd|approx|etc)\.", re.I)


def sentences(text: str) -> list[str]:
    """Split into sentences without breaking on 'No. 1', 'Rs. 500', 'Dr. Rao' and similar."""
    protected = _ABBREV.sub(lambda m: m.group(1) + "\u2024", text.replace("*", ""))
    return [x.replace("\u2024", ".") for x in re.split(r"(?<=[.!?])\s+", protected) if x.strip()]


def _syllables(word: str) -> int:
    w = re.sub(r"[^a-z]", "", word.lower())
    if not w:
        return 0
    n = len(re.findall(r"[aeiouy]+", w))
    if w.endswith("e") and n > 1 and not w.endswith(("le", "ee")):
        n -= 1
    return max(1, n)


def reading_level(text: str) -> tuple[float, float, float]:
    """Flesch-Kincaid grade, average sentence length, and % of words with 3+ syllables."""
    sents = [x for x in sentences(text.replace("\n", " ")) if not x.lower().startswith("swipe")]
    words = [w for w in text.split() if re.search(r"[A-Za-z]", w)]
    if not sents or not words:
        return 0.0, 0.0, 0.0
    syl = [_syllables(w) for w in words]
    grade = 0.39 * len(words) / len(sents) + 11.8 * sum(syl) / len(words) - 15.59
    return grade, len(words) / len(sents), 100 * sum(1 for n in syl if n >= 3) / len(words)


def readability_problems(draft: dict, fmt: str) -> list[str]:
    """Scanability rules, enforced in code: short sentences, short paragraphs, no bold, at most one italic per slide."""
    problems = []
    for i, s in enumerate(draft.get("slides", []), 1):
        paras = [p for p in s.get("paragraphs", []) if not p.strip().lower().startswith("swipe to read")]
        if fmt == "carousel":
            if len(paras) > MAX_PARAS:
                problems.append(f"Slide {i} has {len(paras)} paragraphs; use at most {MAX_PARAS}.")
            if sum(p.count("**") // 2 for p in paras) > 1:
                problems.append(f"Slide {i} has more than one **bold** line; keep one at most, on the line that matters.")
            italics = sum(p.replace("**", "").count("*") // 2 for p in paras)
            if italics > 1:
                problems.append(f"Slide {i} has {italics} italic phrases; use at most one, only where it's needed.")
        for p in paras:
            lines = [l for l in p.split("\n") if l.strip() and not l.lstrip().startswith(("-", "–", "•"))]
            if not lines:
                continue  # list items are fragments by design
            sents = [x for l in lines for x in sentences(l)]
            if len(sents) > MAX_SENTS_PER_PARA and fmt == "carousel":
                problems.append(f"Slide {i}: a paragraph has more than {MAX_SENTS_PER_PARA} sentences; split it.")
            for x in sents:
                n = len(x.split())
                if n > MAX_SENT_WORDS:
                    problems.append(f"Slide {i}: this sentence has {n} words, max {MAX_SENT_WORDS}: '{x[:70]}...'")
    words = [len(x.split()) for s in draft.get("slides", []) for p in s.get("paragraphs", [])
             for x in sentences(p) if not x.lower().startswith("swipe")]
    if fmt == "carousel" and words and sum(words) / len(words) > 16:
        problems.append(f"Average sentence is {sum(words) / len(words):.1f} words; keep it at 16 or under.")
    if fmt == "carousel" and config.LOOK == "native":
        grade, avg, long_pct = reading_level(post_text(draft))
        if grade > MAX_GRADE or avg > MAX_AVG_SENT or long_pct > MAX_LONG_WORDS:
            problems.append(f"The post reads above the page's level (grade {grade:.1f}, max {MAX_GRADE:.0f}; {avg:.1f} words a "
                            f"sentence, max {MAX_AVG_SENT}; {long_pct:.0f}% long words, max {MAX_LONG_WORDS:.0f}%). Use the "
                            "words people say out loud and break the longest sentences; keep every point.")
    if fmt == "carousel" and len(words) >= 8 and statistics.pstdev(words) / statistics.mean(words) < MIN_RHYTHM:
        problems.append("Every sentence is about the same length, which reads as a template. Put one longer, concrete "
                        "sentence next to a short punch on two or three slides; other slides can be one short line.")
    return problems[:6]




MECHANICAL = ("sentence has", "paragraphs; use at most", "more than 4 sentences", "**bold** line", "italic phrases",
              "Average sentence is")


# Small wording problems: a targeted edit to the named line fixes them without a rewrite.
WORDING = ("Remove the phrase", "reads above the page's level", "'Nobody' appears more than four times", "words; the limit is",
           "words; keep it under", "have no why_swipe", "Every sentence is about the same length",
           "isn't in the sources; source it or remove it", "The post carries", "The send line names no specific person")


def is_mechanical(problem: str) -> bool:
    """Layout problems a quick edit can fix without touching what the post says."""
    return any(m in problem for m in MECHANICAL)


def is_wording(problem: str) -> bool:
    return any(m in problem for m in WORDING)


def polish(draft: dict, problems: list[str]) -> dict:
    """Fix small wording problems by editing only the lines they name; every other line stays word for word."""
    ask = ("Make the smallest edits that fix ONLY these problems in this Instagram carousel draft. Change only the sentences "
           "they name or that cause them: swap a banned phrase for plain words, change a repeated 'nobody' to another "
           "phrasing, trim a few words from an overlong slide, make one sentence longer or shorter to vary the rhythm, "
           "write an unsourced figure out in words without a number, add a short why_swipe (what pulls the reader to the next slide) to a slide that has none. When a slide or the post is over a word limit, count again after your edit: it must end under the limit. Keep every other sentence, the meaning and the voice "
           "exactly as they are, and keep every other field.\n\n## Problems\n" + "\n".join(f"- {p}" for p in problems) +
           "\n\n## Draft\n" + json.dumps(draft, ensure_ascii=False, indent=1) + "\n\nReturn only the corrected draft as the same JSON object.")
    try:
        fixed = llm.call_json(config.MODEL_JUDGE, ask, stage="polish")
        return fixed if fixed.get("slides") else draft
    except SystemExit:
        raise
    except Exception:
        return draft


def repair(draft: dict, problems: list[str], sources: list[dict]) -> dict:
    """Mechanical fixes only: split long sentences, move paragraph breaks, remove bold. Never deletes a sentence or
    touches a fact; anything about content goes back to the writer as a note."""
    ask = ("Fix ONLY the layout problems listed in this Instagram carousel draft, by splitting long sentences into two, "
           "moving paragraph breaks, or removing extra ** bold markers (keep at most one bold line per slide). Do not delete any sentence, idea, number or fact, do not "
           "add anything, and do not change wording beyond what a split needs. "
           f"Sentences of {MAX_SENT_WORDS} words or fewer, at most {MAX_SENTS_PER_PARA} sentences per paragraph, at most "
           f"{MAX_PARAS} paragraphs per slide, at most one *italic* phrase per slide. Keep every other field as it is.\n\n"
           "## Problems\n" + "\n".join(f"- {p}" for p in problems) +
           "\n\n## Draft\n" + json.dumps(draft, ensure_ascii=False, indent=1) +
           "\n\nReturn only the corrected draft as the same JSON object.")
    try:
        fixed = llm.call_json(config.MODEL_JUDGE, ask, stage="repair")
        return fixed if fixed.get("slides") else draft
    except SystemExit:
        raise
    except Exception:
        return draft


def merge_paragraphs(draft: dict, fmt: str) -> dict:
    """Join adjacent short paragraphs until each carousel slide has at most MAX_PARAS. Text is unchanged, only the breaks move.

    Splitting long sentences (a repair) tends to add paragraphs, so this runs after every repair."""
    if fmt != "carousel":
        return draft
    for s in draft.get("slides", []):
        paras = s.get("paragraphs", [])
        tail = [p for p in paras if p.strip().lower().startswith("swipe to read")]
        body = [p for p in paras if p not in tail]
        while len(body) > MAX_PARAS:
            i = min(range(len(body) - 1), key=lambda k: len(sentences(body[k])) + len(sentences(body[k + 1])))
            body[i:i + 2] = [body[i].rstrip() + " " + body[i + 1].lstrip()]
        s["paragraphs"] = body + tail
    return draft


def split_long_slides(draft: dict) -> dict:
    """A slide a few words over the limit becomes two slides at a paragraph break, while the post has room for one
    more. Text is unchanged; only where it sits."""
    slides = draft.get("slides", [])
    i = 1
    while i < len(slides) and len(slides) < MAX_SLIDES:
        body = slides[i].get("paragraphs", [])
        words = [len(p.split()) for p in body]
        if sum(words) > SLIDE_WORDS[1] and len(body) >= 2:
            cut = min(range(1, len(body)), key=lambda k: abs(sum(words[:k]) - sum(words[k:])))
            if min(sum(words[:cut]), sum(words[cut:])) >= SLIDE_WORDS[0]:
                first = {**slides[i], "paragraphs": body[:cut], "why_swipe": "what happens next?"}
                slides[i:i + 1] = [first, {**slides[i], "paragraphs": body[cut:]}]
        i += 1
    return draft


def mechanical(draft: dict, fmt: str, sources: list[dict], rounds: int = 3) -> tuple[dict, list[str]]:
    """Code checks. Layout problems get a quick mechanical repair; content problems are returned for the writer.
    Does not use up a rewrite attempt."""
    headline = re.sub(r"[\[\]]", "", (draft.get("cover") or {}).get("headline", "")).strip()
    if fmt == "carousel" and headline and draft.get("slides") and config.LOOK != "native":  # classic: the cover replaces slide 1
        draft["slides"][0]["paragraphs"] = [headline.rstrip(".") + ".", "Swipe to read →"]
    draft = merge_paragraphs(draft, fmt)
    if fmt == "carousel":
        draft = split_long_slides(draft)
    problems = hard_checks(draft, fmt, sources) + readability_problems(draft, fmt)
    for _ in range(rounds):
        layout = [p for p in problems if is_mechanical(p)]
        wording = [p for p in problems if is_wording(p)]
        if not layout and not wording:
            break
        if layout:
            draft = merge_paragraphs(repair(draft, layout, sources), fmt)
        if wording:
            draft = merge_paragraphs(polish(draft, wording), fmt)
        problems = hard_checks(draft, fmt, sources) + readability_problems(draft, fmt)
    return draft, problems


def find_sources(topic: dict) -> list[dict]:
    """Find sources AND save the relevant text of each page, once. The writer may only use these excerpts."""
    if topic.get("needs_facts") is False and not topic.get("news_peg") and not config.ALWAYS_SOURCE:
        return []
    ask = ("Find 1-3 reliable sources about this topic in India: prefer primary ones (regulators, government data, company "
           "filings and results, official announcements, research with a stated method), then major outlets that cite them. "
           "Use WebSearch, then open each page with WebFetch. Look for what is true, including anything that contradicts the "
           "claim; never pick a source only because it agrees. Record each page's publication date from the page itself. "
           "From each page, copy the passages that contain the key facts word for word.\n\n"
           f"Claim: {topic['claim']}\nThe reason the post will give: {topic.get('because', '')}\n"
           f"News peg: {topic.get('news_peg') or 'none'}\nBehaviour: {topic.get('behaviour', '')}\n\n"
           'Return only JSON: {"sources": [{"url": "...", "fact": "the key fact in one sentence", "stance": "supports, '
           'contradicts or neutral: what this page says about the reason the post will give", '
           '"excerpt": "verbatim passages from the page, up to 1200 characters", "date": "the page\'s publication date, YYYY-MM-DD"}]}')
    try:
        out = llm.call_json(config.MODEL_JUDGE, ask, stage="sources", tools=["WebSearch", "WebFetch"], timeout=1200)
        return [s for s in out.get("sources", []) if s.get("url", "").startswith("http") and s.get("excerpt")]
    except SystemExit:
        raise
    except Exception as e:
        state.log("writer", f"source search failed: {e}")
        return []


GENERIC_SEND = re.compile(r"\b(someone who needs|someone you know|(?:a friend|your friends|everyone)\b(?!\s+(?:who|whose)\b))", re.I)


def hard_checks(draft: dict, fmt: str, sources: list[dict]) -> list[str]:
    problems = []
    slides = draft.get("slides", [])
    if fmt == "carousel" and not MIN_SLIDES <= len(slides) <= MAX_SLIDES:
        problems.append(f"Use {MIN_SLIDES} to {MAX_SLIDES} slides, not {len(slides)}: as few as the idea needs.")
    if fmt == "carousel" and config.LOOK != "native":  # the native card shows slide 1 as typed: no headline, no teal
        head = re.sub(r"[\[\]]", "", str((draft.get("cover") or {}).get("headline", "")))
        if not 5 <= len(head.split()) <= 13:
            problems.append("The cover needs a headline of 6-12 words (cover.headline), with the key phrase in [brackets].")
        if (draft.get("cover") or {}).get("headline", "").count("[") != 1:
            problems.append("Mark exactly one key phrase in the cover headline with [brackets]; it is shown in teal.")
    if fmt == "carousel" and slides:
        hook = slides[0].get("paragraphs", [""])[0].strip()
        if hook.endswith("?"):
            problems.append("Slide 1 ends on a question. Open with a claim that contains the turn, or two facts that "
                            "shouldn't sit together.")
        dead = [i for i, s in enumerate(slides[:-1], 1) if len(str(s.get("why_swipe", "")).split()) < 3]
        if dead:
            problems.append(f"Slides {dead} have no why_swipe: say what pulls the reader to the next slide, or rewrite "
                            "the slide until something does.")
    send = str((draft.get("end") or {}).get("send", ""))
    if config.LOOK != "native" and GENERIC_SEND.search(send):  # the native card has no end card
        problems.append("The send line names no specific person: say who it's for and why it's them "
                        "(e.g. 'Send to the friend who complains about café prices from the same café every weekend.').")
    if fmt == "single" and len(slides) != 1:
        problems.append("A single post must have exactly one slide.")
    total = 0
    for i, s in enumerate(slides, 1):
        body = [p for p in s.get("paragraphs", []) if not p.strip().lower().startswith("swipe to read")]
        words = len(" ".join(body).split())
        total += words
        limit = 70 if fmt == "single" else (HOOK_WORDS if i == 1 else SLIDE_WORDS[1])
        if words > limit:
            problems.append(f"Slide {i} has {words} words; the limit is {limit}. It is too much to read on one screen: "
                            "cut an extra example or repeated line, or move a beat to its own slide.")
        if fmt == "carousel" and i > 1 and words < SLIDE_WORDS[0]:
            problems.append(f"Slide {i} is too thin ({words} words); give it a real beat.")
    if fmt == "carousel" and total > POST_WORDS[1]:
        problems.append(f"The post is {total} words; keep it under {POST_WORDS[1]} by cutting extra examples, not the thought.")
    if fmt == "carousel" and total < POST_WORDS[0]:
        problems.append(f"The post is only {total} words; the thought needs room ({POST_WORDS[0]}+).")
    text = post_text(draft)
    shown = " ".join([text, *(str(v) for v in (draft.get("cover") or {}).values() if isinstance(v, str)),
                      *(str(v) for v in (draft.get("end") or {}).values() if isinstance(v, str)), draft.get("caption") or ""])
    for pat in _banned():  # everything the reader sees, cover and end card included
        m = pat.search(shown)
        if m:
            problems.append(f"Remove the phrase '{m.group(0)}'.")
    figures = len(MONEY.findall(text))
    if figures > MAX_FIGURES:
        problems.append(f"The post carries {figures} numbers. Facts only back the opinion: keep {MAX_FIGURES} at most, "
                        "and only where they make the point land.")
    if len(re.findall(r"\bnobody\b", text, re.I)) > 4:  # the owner's approved house-help post uses it four times
        problems.append("'Nobody' appears more than four times; it's the account's most repeated tic. Keep four at most.")
    if fmt == "carousel" and slides:
        middle = "\n".join(" ".join(s.get("paragraphs", [])) for s in slides[1:-1])  # slide 1 restates the cover
        if len(REVERSAL.findall(middle)) > 3:  # a run of them can carry examples ("isn't about marble, it's about the guard")
            problems.append("'Isn't X, it's Y' reversals appear more than three times before the last slide; that rhythm reads "
                            "as a template. Keep the ones that carry an example.")
    copied = corpus.copied_runs(text)
    if copied:
        problems.append(f"These word runs copy the reference creator; rewrite them: {copied[:5]}")
    # Every money/percentage figure must trace to the evidence (sources and the topic's proof), or be a number the
    # writer worked out and declared with its sum (the fact gate checks the arithmetic). The writer's own claim text
    # never counts as backing.
    backed = " ".join(s.get("fact", "") + " " + s.get("excerpt", "") for s in sources) + " " + " ".join(
        c.get("text", "") for c in draft.get("claims", []) if c.get("derived_from"))
    backed_digits = set(re.findall(r"\d[\d,.]*", backed.replace(",", "")))
    for m in MONEY.finditer(text):
        if config.LOOK == "native" and re.match(r"(₹|rs)", m.group(0).strip(), re.I) \
                and not re.search(r"crore|cr\b|billion|million", text[m.start():m.end() + 12], re.I):
            continue  # an everyday rupee amount, framed as typical, is texture (the fact gate still checks it)
        digits = re.findall(r"\d[\d,.]*", m.group(0).replace(",", ""))
        if digits and not all(d.rstrip(".") in {b.rstrip(".") for b in backed_digits} for d in digits):
            problems.append(f"The figure '{m.group(0).strip()}' isn't in the sources; source it or remove it.")
            break
    return problems




def approved_posts() -> list[dict]:
    return json.loads((config.DATA / "approved_posts.json").read_text())


def voice_examples(seed: int, k: int = 3, shape: str | None = None) -> str:
    """The owner's story standard, one more owner-approved post and one top post by the reference creator, rotating
    so no single example's scaffolding takes over. The approved bank is all reveals, so another shape gets only the
    shape's own example moves: the bank would pull every post back into the same wistful arc."""
    bank, rnd = approved_posts(), random.Random(seed)
    if shape and shape != "reveal":  # the standard carries the approach; the older bank posts are all wistful reveals
        std = [b for b in bank if b.get("standard")]
        return ("\n\n".join(f"### The standard: {p['title']}\n" + "\n\n".join(f"[slide {i}] {s}" for i, s in enumerate(p["slides"], 1))
                            for p in std) + f"\n\nThis post is a {shape}: keep the standard's approach and voice, "
                "not its subject, and take the shape from its brief.")
    standard = [b for b in bank if b.get("standard")]  # the owner's story standard is always shown
    owner = [b for b in bank if b.get("source") != "reference creator" and not b.get("standard")]
    ref = [b for b in bank if b.get("source") == "reference creator"]
    picks = standard + rnd.sample(owner, min(max(2 - len(standard), 1), len(owner)))
    picks += rnd.sample(ref, min(k - len(picks), len(ref)))
    def slides(p: dict) -> list[str]:  # the reference creator's dense slides are shown lighter; owner posts as approved
        return [b for s in p["slides"] for b in corpus.light(s)][:10] if p.get("source") == "reference creator" else p["slides"]
    return "\n\n".join(f"### Example: {p['title']}\n" + "\n\n".join(f"[slide {i}] {s}" for i, s in enumerate(slides(p), 1))
                       for p in picks)


# Owner, 25 Nov 2026: every post had the same structure and the same sadness. A post now has one shape (prompts/shapes.md)
# that sets its emotion, wit, flow and ending; shapes rotate so neighbouring posts never feel alike.
SHAPES = ("roast", "rant", "defence", "numbers", "contrarian", "field_guide", "letter", "reveal")
NO_REASON = {"roast", "field_guide", "letter"}  # shapes that run on recognition, not on a stated because
MOOD_SHAPES = {"funny": ["roast", "field_guide", "letter"], "rant": ["rant", "letter", "contrarian"],
               "sharp": ["contrarian", "numbers", "rant"], "dark_pattern": ["rant", "numbers", "letter"],
               "warm": ["defence", "reveal", "roast"], "mixed": ["reveal", "contrarian", "defence"],
               "prediction": ["contrarian", "numbers"], "warm with a sting": ["reveal", "defence", "roast"]}


def shape_brief(name: str) -> str:
    """The shared intro of prompts/shapes.md plus the named shape's section."""
    text = llm.prompt("shapes")
    intro, _, rest = text.partition("\n## ")
    sections = {s.split("\n", 1)[0].strip(): "## " + s for s in ("## " + rest).split("\n## ") if s.strip()}
    sections = {k.lstrip("# ").strip(): v.replace("## ## ", "## ") for k, v in sections.items()}
    return intro.strip() + "\n\n" + sections.get(name, sections["reveal"]).strip()


def pick_shape(topic: dict, recent: list[str]) -> str:
    """A shape that fits the topic's mood and differs from the last post's; a reveal at most one post in three; a numbers
    post only when the topic has facts behind it."""
    fits = MOOD_SHAPES.get(str(topic.get("mood") or "").lower(), []) + [s for s in SHAPES if s != "reveal"] + ["reveal"]
    for s in dict.fromkeys(fits):
        if recent[-1:] == [s] or (s == "reveal" and "reveal" in recent[-2:]):
            continue
        # 3 Dec: "needs_facts" alone let a topic with no figure in its proof become a numbers post, which can't pass
        if s == "numbers" and not any(re.search(r"\d", str(f.get("fact", "") if isinstance(f, dict) else f))
                                      for f in (topic.get("proof") or [])):
            continue
        return s
    return "roast"


def recent_shapes(before: str) -> list[str]:
    """Shapes of the posts due just before `before`, oldest first."""
    live = [p for p in state.posts() if p.get("due") and p["due"] < before and p["status"] not in ("rejected", "cancelled")
            and (p.get("topic") or {}).get("shape")]
    return [p["topic"]["shape"] for p in sorted(live, key=lambda p: p["due"])[-3:]]


TOPIC_FIELDS = ("shape", "claim", "moment", "turn", "because", "payoff", "lived", "proof", "mood", "format_name", "send_to", "news_peg",
                "why_now", "behaviour", "mechanism", "group", "territory", "real_details",
                "feeling", "villain", "story_type")


def evidence_for(post: dict) -> list[dict]:
    """What the writer may state as fact: the saved sources and the topic's proof (each with a URL and a date).
    real_details are texture for a typical scene, never backing for a claim about the world."""
    proof = [{"url": p.get("source_url") or p.get("url", ""), "fact": p.get("fact", ""), "date": p.get("date", ""),
              "excerpt": " ".join(x for x in (p.get("fact", ""), p.get("quote", ""), p.get("date", "")) if x)}
             for p in (post["topic"].get("proof") or []) if isinstance(p, dict)]
    return (post.get("sources") or []) + proof


def length_rules(fmt: str) -> str:
    if fmt == "single":
        return "one slide of 30-70 words."
    return (f"{MIN_SLIDES} to {MAX_SLIDES} slides, as few as the idea needs. Slide 1 up to {HOOK_WORDS} words. Other slides "
            f"{SLIDE_WORDS[0]}-{SLIDE_WORDS[1]} words, at most {MAX_PARAS} short paragraphs. The whole post "
            f"{POST_WORDS[0]}-{POST_WORDS[1]} words; aim for 130-180. Most slides are a setup and a turn; some are a single line. Every slide after the second adds something new (a turn, a receipt, a line someone says, a sting); a slide that only explains or repeats is cut.")


def revision_block(previous: list[str], who: str) -> str:
    """On a rewrite, the reader sees its own last notes and checks those, instead of reading a fresh draft cold.
    Without this, every attempt fixed the named slide and the editor then found a different one (10 Nov: 1 of ~20
    drafts converged in five attempts)."""
    if not previous:
        return ""
    if who == "varun":
        return ("## This is a revision\nYour last read of this draft flagged these lines:\n" + "\n".join(f"- {p}" for p in previous) +
                "\nThe writer changed only those lines. Every other line was already read and accepted: don't flag it now. "
                "Check that the flagged lines now sound like him, and flag a new miss only on a line that changed.\n")
    return ("## This is a revision\nYou (and the fact check) sent these notes on the last draft:\n" + "\n".join(f"- {p}" for p in previous) +
            "\nThe writer edited only the lines those notes name; every other line was already read and accepted. Check each "
            "note first: it is settled if this draft fixes it. Raise a NEW hard failure only for 1, 2, 11 or 12 (a persona rule, "
            "an invented specific, 'I' in an observation post, a wrong mechanism), or where the edit itself broke something "
            "(a new or changed slide that repeats another). Don't go looking for a different dead slide, template sign or style "
            "point in lines you already let pass: that is how notes kept moving and no draft ever converged. Score on the same bar.\n")


def critique(post: dict, draft: dict, seed: int, previous: list[str] | None = None) -> dict:
    topic, fmt = post["topic"], post["format"]
    try:
        return llm.call_json(config.MODEL_CRITIC, llm.fill(
            llm.prompt("critic"), persona=llm.prompt("persona"), post=json.dumps(draft, ensure_ascii=False, indent=1),
            tone_examples=corpus.rhythm_examples(2, seed=seed + 101, fmt=fmt), voice_examples=voice_examples(seed, shape=topic.get("shape")),
            topic=json.dumps({k: topic.get(k) for k in TOPIC_FIELDS}, ensure_ascii=False, indent=1),
            sources=json.dumps(evidence_for(post), ensure_ascii=False, indent=1) or "(none)",
            shape=shape_brief(topic.get("shape") or "reveal"),
            revision=revision_block(previous or [], "critic")), stage="critic")
    except SystemExit:
        raise
    except Exception as e:
        return {"pass": False, "violations": [f"The editor could not run ({e})."], "notes": []}


def varun_check(post: dict, draft: dict, seed: int, previous: list[str] | None = None) -> dict:
    """The owner's standing rule: every line the reader sees sounds like Varun. One reader, voice only, line by line,
    against his real posts. Misses go back to the writer as notes; this never edits the draft itself."""
    fmt = post["format"]
    try:
        return llm.call_json(config.MODEL_CRITIC, llm.fill(
            llm.prompt("varun"), varun_examples=corpus.rhythm_examples(3, seed=seed + 202, fmt=fmt),
            voice_examples=voice_examples(seed + 202, shape=(post.get("topic") or {}).get("shape")), post=json.dumps(draft, ensure_ascii=False, indent=1),
            shape=shape_brief((post.get("topic") or {}).get("shape")),
            revision=revision_block(previous or [], "varun")), stage="varun")
    except SystemExit:
        raise
    except Exception as e:
        return {"pass": False, "score": 0, "misses": [], "error": f"The Varun check could not run ({e})."}


def varun_passes(check: dict) -> bool:
    """4+ with at most one miss. From the fourth attempt (check["late"], owner, 3 Dec: "fix the quality checks") a 3+
    passes and its misses are notes, not a fail: 2 Dec, every round named new misses on drafts it had nearly passed,
    and no December post shipped in about 140 attempts."""
    if not has_mix(check):
        return False
    if check.get("late") and not check.get("error"):
        return _score(check, "score") >= 3
    return bool(check.get("pass")) and _score(check, "score") >= 4 and len(check.get("misses") or []) <= 1


def has_mix(check: dict) -> bool:
    """Owner, 3 Dec: every post is Varun's spine (an India-sized claim on slide 1) with Manu's wit (one line at least).
    Checks from before 3 Dec carry neither field and are judged on the voice alone."""
    return all((check.get(k) or "").strip() for k in ("claim", "wit") if k in check)


def varun_stamp(check: dict, draft: dict) -> dict:
    """The check, tied to the exact text it read: any later edit to the draft needs a fresh check."""
    return {**check, "passed": varun_passes(check), "text_hash": factgate.text_hash(draft)}


def varun_valid(post: dict) -> bool:
    """True if the post's current text is exactly the text that passed the Varun check."""
    v = post.get("varun") or {}
    return bool(v.get("passed")) and v.get("text_hash") == factgate.text_hash(post.get("draft") or {})


def varun_notes(check: dict) -> list[str]:
    """Each miss as a note the writer can act on: where, the line, why it isn't Varun, and a version in his register."""
    if check.get("error"):
        return [check["error"]]
    notes = [f"Not Varun ({m.get('where', '?')}): '{m.get('line', '')}' reads as {m.get('why', 'off-voice')}. "
             f"Say it the way he would, e.g. '{m.get('try', '')}' (his register, your words, same facts)."
             for m in (check.get("misses") or [])[:6]]
    if "claim" in check and not (check.get("claim") or "").strip():
        notes.insert(0, "No claim on slide 1 (owner, 3 Dec: Varun's spine). Open slide 1 on one India-sized claim about how "
                        "millions of us behave, said with total confidence, and start the shape's own moves on slide 2.")
    if "wit" in check and not (check.get("wit") or "").strip():
        notes.append("No line of Manu's wit (owner, 3 Dec). Give at least one line a deadpan reversal, a word that lands "
                     "sideways, or make the close a punch that reframes the post.")
    return notes or [f"The Varun check scored the draft {_score(check, 'score')}/5: it reads like someone imitating him. "
                     "Make the lines plainer, blunter and more like commentary than scene."]


def reader_check(post: dict, draft: dict) -> dict:
    """A first-time reader, with fresh eyes: reads only the slides (no topic, no notes, no earlier drafts) and says what
    the point is, why, where they got lost, how many ideas and endings they met. Owner, 15 Nov: the 16 Nov post passed
    every gate and the owner still couldn't follow it; nothing had ever asked whether a reader understands the post."""
    slides = "\n".join(f"{i}. " + " / ".join(s.get("paragraphs", [])) for i, s in enumerate(draft.get("slides", []), 1))
    topic = post.get("topic") or {}
    try:
        read = llm.call_json(config.MODEL_JUDGE, llm.fill(llm.prompt("reader"), slides=slides), stage="reader")
        # 3 Dec: the small model with "narrower does not match" failed readers who restated the take correctly
        # (the Dubai gold post), so the comparison runs on the judge model and only a different take fails.
        match = llm.call_json(config.MODEL_JUDGE, (
            "Compare what a reader took from a post with what the post meant to say. It matches if the reader got the same "
            "take, in any words, even if they put it more specifically or with the post's own example. It fails only if the "
            "reader's point is a different take, the opposite, or so vague it could fit any post.\n\n"
            f"Meant point: {topic.get('claim', '')}\nReader's point: {read.get('point', '')}\n\n"
            f"Meant reason: {topic.get('because', '')}\nReader's reason: {read.get('reason', '')}\n\n"
            'Return only JSON: {"point_matches": bool, "reason_matches": bool}'), stage="reader")
        return {**read, **match}
    except SystemExit:
        raise
    except Exception as e:  # the check failing must not hold a post the other gates passed
        state.log("writer", f"{post.get('id')} reader check could not run: {str(e)[:150]}")
        return {"error": str(e)[:200]}


def reader_problems(check: dict, shape: str | None = None, late: bool = False) -> list[str]:
    """The reader check's findings as notes the writer can act on. Empty when a first-time reader followed the post.
    `late` (from the fourth attempt): a stumble on one slide no longer blocks, only a misread of the whole post does.
    2 Dec: a fresh reader finds a new slide to trip on every round (38 of ~120 December attempts died here, each on a
    different slide), so drafts the editor and the voice check had passed never shipped."""
    if check.get("error"):
        return []
    out = []
    point, reason = str(check.get("point", "")).strip(), str(check.get("reason", "")).strip()
    if not point or point.lower() == "unclear" or check.get("point_matches") is False:
        out.append(f"Unclear: a first-time reader took the point as '{point or 'unclear'}'. The cover and slide 2 must make "
                   "the take obvious in plain words.")
    if shape not in NO_REASON and (not reason or reason.lower() == "none" or check.get("reason_matches") is False):
        out.append(f"Unclear: a first-time reader took the reason as '{reason or 'none'}'. Say the because once, plainly, on "
                   "one slide, from the reader's side of the screen.")
    for lost in ([] if late else (check.get("lost") or [])[:4]):
        if isinstance(lost, dict):
            out.append(f"Unclear (slide {lost.get('slide', '?')}): a first-time reader got lost here: {lost.get('why', '')}. "
                       "Rewrite that slide so it follows from the one before, or cut it.")
    ideas = [i for i in (check.get("ideas") or []) if str(i).strip()]
    if len(ideas) > 2:
        out.append(f"Unclear: a first-time reader counted {len(ideas)} separate ideas ({'; '.join(map(str, ideas[:5]))}). "
                   "Keep one idea and its reason; cut the side arguments.")
    # "endings" is kept in the history but never blocks: on 15 Nov it read 2, then 4, on near-identical drafts.
    return out


def passes(review: dict) -> bool:
    """No hard failure, no score below 3, an average of 4+, and real EQ or IQ (one of them 4+). Owner, 10 Nov: the old
    bar (4+ on every score) failed the owner's own approved posts, so it was stricter than the owner."""
    scores = review.get("scores") or {}
    keys = ("hook", "relatable", "fresh_angle", "pull", "payoff", "voice", "story", "tight")
    vals = [_score(scores, k) for k in keys] + [_score(scores, "eq"), _score(scores, "iq")]
    if "clear" in scores and _score(scores, "clear") < 4:  # a post the reader can't follow fails, whatever else it does
        return False
    # 2 Dec: "informative" counts toward the floor of 3 but not the average. A roast or a rant isn't meant to inform,
    # and a 3 there pulled all-4 drafts the editor called settled to 3.91 (5 of 111 December reviews).
    floor = vals + ([_score(scores, "informative")] if "informative" in scores else [])
    # 3 Dec: a draft the editor itself passed, with a single 3 (average 3.9), was sent back with only "settled, no
    # change needed" notes, so the rewrite had nothing to act on. When the editor says pass, one point of slack.
    bar = 3.9 if review.get("pass") else 4
    return (not review.get("violations") and min(floor) >= 3 and sum(vals) / len(vals) >= bar - 1e-9
            and max(_score(scores, "eq"), _score(scores, "iq")) >= 4)


SETTLED = re.compile(r"\b(settled|no change needed|leave it|optional polish|already (accepted|works|lands))\b", re.I)


def actionable(notes: list) -> list:
    """The editor's notes minus the ones that say a line is fine: those are not something to fix."""
    return [n for n in notes if isinstance(n, str) and not SETTLED.search(n)]


def write_post(post: dict, notes: str = "") -> dict:
    """Write, check, edit and verify. The writer is the only thing that changes what the post says: the editor and
    the fact gate send notes back to it. `notes` seeds the first attempt (an owner's rewrite request)."""
    from . import published
    topic = post["topic"]
    if not topic.get("shape"):  # topics planned before shapes existed get one now, so the feed keeps varying
        topic["shape"] = pick_shape(topic, recent_shapes(post.get("due") or "9999"))
    seen = published.repeat_of(topic)
    if seen:  # never write a post the page has already made
        post.update(status="rejected", error=f"Repeats a live post: {seen}")
        state.log("writer", f"{post['id']} rejected: repeats '{seen}'")
        return post
    fmt = post["format"] = post["format"] if post["format"] != "spare" else "carousel"
    persona = llm.prompt("persona")
    if post.get("sources") is None:
        post["sources"] = find_sources(topic)
        stances = [s.get("stance") for s in post["sources"]]
        if stances and all(x == "contradicts" for x in stances):  # 16 Nov post: the only source denied the take's reason
            post.update(status="rejected", error="The only sources found contradict the take's reason.")
            state.log("writer", f"{post['id']} rejected before writing: every source contradicts the take's reason")
            return post
    evidence = evidence_for(post)
    draft = None
    seed = zlib.crc32(post["id"].encode()) % 10_000  # deterministic across runs, unlike hash()
    check = factgate.preflight(post)  # is the take itself true? Asked once, before five drafts are spent on it
    if check and check.get("holds") is False:
        if check.get("take_survives") is False:
            post.update(status="rejected", verification={"passed": False, "take_dead": True, "mechanism": check, "notes": []})
            state.log("writer", f"{post['id']} rejected before writing: the take's premise is false ({str(check.get('broken_premise'))[:120]})")
            return post
        notes = (notes + "\n" if notes else "") + (
            f"## Before you write: the take needs a correction\n{check.get('broken_premise')} is wrong. How it actually works: "
            f"{check.get('actual_mechanism')} Build the post on that mechanism.")
    previous: list[str] = []  # the last round's notes: the editor checks these instead of reading cold
    core_misses = 0  # fact checks that cut the claim the take rests on
    for attempt in range(config.MAX_REWRITES + 1):
        user = llm.fill(
            llm.prompt("writer"), persona=persona, format_rules=FORMAT_RULES[fmt], length_rules=length_rules(fmt),
            rhythm_examples=corpus.rhythm_examples(3, exclude_territory=topic.get("territory"), seed=seed + attempt, fmt=fmt),
            topic=json.dumps({k: topic.get(k) for k in TOPIC_FIELDS if topic.get(k)}, ensure_ascii=False, indent=1),
            sources=json.dumps(evidence, ensure_ascii=False, indent=1) if evidence else "(none: use no statistics)",
            voice_examples=voice_examples(seed + attempt, shape=topic.get("shape")),
            shape=shape_brief(topic.get("shape") or "reveal"),
            revision_notes=notes,
        )
        draft = llm.call_json(config.MODEL_WRITER, user, stage="write", max_tokens=5000)
        draft, problems = mechanical(draft, fmt, evidence)
        voice_prev = [p for p in previous if p.startswith("Not Varun")]
        if not problems:
            review = critique(post, draft, seed + attempt, previous)
            post["history"].append({"attempt": attempt, "review": review})
            cuts = [] if passes(review) else dead_slides(review, len(draft.get("slides", [])))
            if cuts:  # the only hard failures are repeated middle slides: cut them and ask again, instead of a rewrite
                trimmed = json.loads(json.dumps(draft))
                for k in sorted(cuts, reverse=True):
                    del trimmed["slides"][k - 1]
                trimmed, left = mechanical(trimmed, fmt, evidence)
                if not left and len(trimmed["slides"]) >= MIN_SLIDES:
                    cut_notes = review.get("violations", [])
                    again = critique(post, trimmed, seed + attempt, previous + [f"{v} (that slide was cut)" for v in cut_notes])
                    post["history"].append({"attempt": attempt, "cut_slides": cuts, "review": again})
                    if passes(again) or len(again.get("violations") or []) < len(review.get("violations") or []):
                        draft, review = trimmed, again
            if passes(review):
                voice = {**varun_check(post, draft, seed + attempt, voice_prev), "late": attempt >= 3}
                post["history"].append({"attempt": attempt, "varun": voice})
                if not varun_passes(voice):
                    review = {"violations": varun_notes(voice)}
            if passes(review):  # fresh eyes on the whole draft, every attempt: never in revision mode
                reader = reader_check(post, draft)
                post["history"].append({"attempt": attempt, "reader": reader})
                unclear = reader_problems(reader, topic.get("shape"), late=attempt >= 3)
                if unclear:
                    review = {"violations": unclear}
            if passes(review):
                draft.update(caption.make(post, draft))  # its own step: a caption problem never costs a slide rewrite
                verification = factgate.verify(post, draft)
                post["history"].append({"attempt": attempt, "verification": verification})
                if verification["passed"]:
                    post.update(status="written", draft=draft, verification=verification, varun=varun_stamp(voice, draft))
                    state.log("writer", f"{post['id']} passed on attempt {attempt + 1}")
                    return post
                if verification.get("take_dead"):
                    post.update(status="rejected", draft=draft, verification=verification)
                    state.log("writer", f"{post['id']} rejected: the take's premise is false")
                    return post
                problems = verification["notes"]
                if verification.get("core_cut"):  # the line the take rests on can't be shown
                    core_misses += 1
                    if core_misses >= 2:  # 16 Nov post: the reason was cut twice and the post shipped without one
                        post.update(status="rejected", draft=draft, verification=verification)
                        state.log("writer", f"{post['id']} rejected: the take's reason could not be sourced "
                                            f"({str(verification['core_cut'][0])[:100]})")
                        return post
                    problems = problems + [f"'{c}' is what the take rests on. Don't delete it and carry on: rebuild the "
                                           "reason on what the sources say. If no source supports a reason, the take is "
                                           "dropped." for c in verification["core_cut"][:2]]
            else:
                problems = review.get("violations", []) + actionable(review.get("notes", []))[:5]
                if not problems:
                    problems = [f"The editor scored it below 4 on: {', '.join(k for k, v in (review.get('scores') or {}).items() if _score(review['scores'], k) < 4)}."]
        previous = problems
        post["history"].append({"attempt": attempt, "problems": problems})
        notes = ("## Your previous draft\n" + json.dumps(draft, ensure_ascii=False, indent=1) +
                 "\n\n## Notes from the editor and fact checker\nEdit the draft above; don't write a new one. Change only "
                 "the lines these notes name, and keep every other line word for word, so nothing that already passed "
                 "breaks. If a fact or mechanism is wrong, rebuild that point on the corrected one rather than deleting it. "
                 "If a note calls a slide dead, or says it restates the cover or another slide, delete that slide (move any "
                 "genuinely new detail into the slide before it); never reword it, because a reworded repeat is still a repeat.\n"
                 + "\n".join(f"- {p}" for p in problems))
        state.log("writer", f"{post['id']} attempt {attempt + 1} failed: {problems[:2]}")
    post.update(status="rejected", draft=draft)  # keep the last draft so a person can read what was rejected
    return post








def dead_slides(review: dict, n: int) -> list[int]:
    """The middle slides to cut, when every hard failure is a dead (repeated) slide. The first slide a note names is the
    dead one ("Dead slide 5: it restates slide 4"); a note that calls two slides dead together is left to the writer."""
    out = []
    for v in review.get("violations") or []:
        if "dead" not in v.lower() and "restates" not in v.lower():
            return []
        m = re.search(r"\bslides? \[?(\d+)", v, re.I)
        if not m or re.search(r"\bslides \[?\d+\]?\s*(?:-|–|and|&)|\bslide \d+ and slide \d+", v, re.I):
            return []  # names no slide, or two slides together: which one to cut is a judgement for the writer
        k = int(m.group(1))
        if not 2 <= k < n:
            return []
        out.append(k)
    return sorted(set(out)) if n - len(set(out)) >= MIN_SLIDES else []


def _score(scores: dict, key: str) -> int:
    try:
        return int(scores.get(key, 0))
    except (TypeError, ValueError):
        return 0
