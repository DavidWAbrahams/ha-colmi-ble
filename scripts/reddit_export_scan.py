"""Scan a Reddit data export for posts/comments that may need deletion
before a job search.

Usage:
    python scripts/reddit_export_scan.py <path-to-export-dir-or-zip> [-o report.md]

Accepts either an extracted export directory or the .zip file directly.
Looks for:
    comments/<id>.json      - all comments
    posts/<id>.json         - all submissions
    <id>@_1_comments.json   - legacy-style combined file (optional)

Writes a markdown report grouping flagged items by category, plus a
"needs human review" section for borderline matches.
Nothing is modified; this is read-only analysis.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------------------
# Detection rules. Each category has HIGH patterns (confident flags) and
# LOW patterns (borderline, sent to human review).
# ---------------------------------------------------------------------------

PROFANITY_HIGH = [
    r"\bfuck(?:ed|er|ing|s)?\b",
    r"\bshit(?:ty|ted|head)?\b",
    r"\bbitch(?:es)?\b",
    r"\bcunt\b",
    r"\basshole\b",
    r"\bmotherfucker\b",
    r"\bjackass\b",
    r"\bdamn it\b",
    r"\bbullshit\b",
]
PROFANITY_LOW = [
    r"\bass\b(?!s)",  # avoid "assassin", "assistant", "pass" handled by \b
    r"\bwtf\b",
    r"\bstfu\b",
    r"\bdamn\b",
    r"\bcrap\b",
    r"\bdick\b",
    r"\bbs\b",
    r"\bhell\b",
]

POLITICS_HIGH = [
    r"\btrump\b",
    r"\bbiden\b",
    r"\brepublican\b",
    r"\bdemocrat\b",
    r"\bconservative\b",
    r"\bleftist\b",
    r"\bmaga\b",
    r"\babortio*n\b",
    r"\bimmigran(t|ts)\b",
    r"\babort\b",
    r"\bfox news\b",
    r"\bmsnbc\b",
    r"\bcongress(wo)?man?\b",
    r"\bsenate\b",
    r"\bislam\b",
    r"\bmuslims?\b",
    r"\bchristian nation\b",
    r"\babortions?\b",
    r"\bgun con(trol|trols)\b",
]
POLITICS_LOW = [
    r"\bpolicy\b",
    r"\belection\b",
    r"\bvote[ds]?\b",
    r"\bpolitic[sian]\b",
    r"\bregulation\b",
    r"\btax(es)?\b",
    r"\bwelfare\b",
]

# Relationship references: any mention of wife/girlfriend/partner or
# negative-toned language in the same comment gets escalated.
RELATIONSHIP_MENTION = [
    r"\bmy wife\b",
    r"\bwife\b",
    r"\bgirlfriend\b",
    r"\bmy (?:partner|fiancée|fiancee|spouse)\b",
    r"\bmy (?:daughter|son)\b",
]
RELATIONSHIP_NEGATIVE = [
    r"\bannoy(?:s|ed|ing)?\b",
    r"\bfed up\b",
    r"\bdumped\b",
    r"\bbroke up\b",
    r"\bdivorce\b",
    r"\bhate\b",
    r"\btolerat(?:e|ing)\b",
    r"\bcan't stand\b",
    r"\bnot my fault\b",
    r"\bblame\b",
]

DEROGATORY = [
    r"\bstupid\b",
    r"\bidiot(?:s|ic)?\b",
    r"\bmorons?\b",
    r"\bdumb(?:est)?\b",
    r"\bpathetic\b",
    r"\bclown(?:s)?\b",
    r"\bworthless\b",
    r"\blosers?\b",
    r"\bretard(?:ed)?\b",
]

# Subreddits that are inherently political/edgy - flag for review even if
# the text itself is clean.
RISKY_SUBREDDITS = {
    "unpopularopinion",
    "fuckcars",
    "politics",
    "conservative",
    "liberal",
    "the_donald",
    "news",
    "worldnews",
    "europe",
    "europeans",
}

CATEGORIES = [
    ("profanity", PROFANITY_HIGH, PROFANITY_LOW),
    ("politics", POLITICS_HIGH, POLITICS_LOW),
    ("relationship", RELATIONSHIP_MENTION, RELATIONSHIP_NEGATIVE),
    ("derogatory", DEROGATORY, []),
]


@dataclass
class Item:
    kind: str  # "comment" or "post"
    permalink: str
    subreddit: str
    body: str
    title: str = ""
    flags: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)


def _compile(patterns: list[str]) -> list[re.Pattern]:
    return [re.compile(p, re.IGNORECASE) for p in patterns]


def _norm(text: str) -> str:
    # Collapse whitespace so regex word boundaries behave on markdown bodies
    return re.sub(r"\s+", " ", text)


def iter_json_files(path: Path):
    """Yield (json_obj, source_name) for every reddit export json file."""
    if path.is_file() and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            for name in zf.namelist():
                if name.endswith(".json"):
                    try:
                        yield json.loads(zf.read(name)), name
                    except json.JSONDecodeError:
                        print(f"  skip (bad json): {name}", file=sys.stderr)
    elif path.is_dir():
        for jf in sorted(path.rglob("*.json")):
            rel = jf.relative_to(path).as_posix()
            try:
                yield json.loads(jf.read_text(encoding="utf-8")), rel
            except json.JSONDecodeError:
                print(f"  skip (bad json): {rel}", file=sys.stderr)


def classify(kind: str, obj: dict, source: str) -> Item | None:
    """Build an Item from one export record if it's a comment or selftext post."""
    # Comment records: top-level dict with 'body'. Post records may be a
    # list of dicts or a dict.
    records: list[dict] = []
    if kind == "comment":
        records = [obj] if isinstance(obj, dict) else []
    else:
        if isinstance(obj, dict):
            records = [obj]
        elif isinstance(obj, list):
            records = [x for x in obj if isinstance(x, dict)]
        else:
            return None

    items = []
    for rec in records:
        body = _norm(str(rec.get("body") or ""))
        title = _norm(str(rec.get("title") or ""))
        if not body and not title:
            continue
        # Skip export noise (e.g. chat/message records without body)
        if not body:
            continue
        sub = str(rec.get("subreddit") or "").replace("/r/", "")
        permalink = str(rec.get("permalink") or rec.get("context") or "")
        items.append(
            Item(kind=kind, permalink=permalink, subreddit=sub, body=body, title=title)
        )
    return (
        items[0]
        if len(items) == 1
        else (
            Item(kind=kind, permalink="", subreddit="", body="", title="")
            if items
            else None
        )
    )


def analyze(item: Item, compiled: dict) -> None:
    text = f"{item.title} {item.body}"
    for name, _high_pats, _low_pats in CATEGORIES:
        highs = compiled[name][0]
        lows = compiled[name][1]
        for pat in highs:
            m = pat.search(text)
            if m:
                item.flags.append(f"HIGH:{name}")
                item.evidence.append(
                    f"[{name}] ...{excerpt(text, m.start(), m.end())}..."
                )
        for pat in lows:
            m = pat.search(text)
            if m:
                item.flags.append(f"LOW:{name}")
                item.evidence.append(
                    f"[{name}?] ...{excerpt(text, m.start(), m.end())}..."
                )
    # Relationship escalation: mention + negative in same comment
    if any(f.startswith(("LOW:relationship", "HIGH:relationship")) for f in item.flags):
        for pat in _compile(RELATIONSHIP_NEGATIVE):
            if pat.search(text):
                item.flags.append("ESCALATE:relationship+negative")
                break
    # Risky subreddit
    if item.subreddit.lower() in RISKY_SUBREDDITS:
        item.flags.append(f"REVIEW:subreddit(r/{item.subreddit})")


def excerpt(text: str, start: int, end: int, pad: int = 60) -> str:
    s = max(0, start - pad)
    e = min(len(text), end + pad)
    return text[s:e].strip()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("export", help="Path to extracted export dir or .zip")
    ap.add_argument(
        "-o",
        "--output",
        default="reddit_deletion_report.md",
        help="Markdown report path (default: reddit_deletion_report.md)",
    )
    args = ap.parse_args()

    path = Path(args.export)
    if not path.exists():
        print(f"error: {path} not found", file=sys.stderr)
        return 2

    compiled = {
        "profanity": (_compile(PROFANITY_HIGH), _compile(PROFANITY_LOW)),
        "politics": (_compile(POLITICS_HIGH), _compile(POLITICS_LOW)),
        "relationship": (
            _compile(RELATIONSHIP_MENTION),
            _compile(RELATIONSHIP_NEGATIVE),
        ),
        "derogatory": (_compile(DEROGATORY), []),
    }

    high: list[Item] = []
    low: list[Item] = []
    seen = 0
    for obj, source in iter_json_files(path):
        kind = "comment" if "comment" in source.lower() else "post"
        # Legacy combined file: list of comments
        if (
            isinstance(obj, list)
            and obj
            and isinstance(obj[0], dict)
            and "body" in obj[0]
        ):
            kind = "comment"
        for rec in obj if isinstance(obj, list) else [obj]:
            if not isinstance(rec, dict):
                continue
            body = _norm(str(rec.get("body") or ""))
            title = _norm(str(rec.get("title") or ""))
            if not body:
                continue
            seen += 1
            item = Item(
                kind=kind,
                permalink=str(rec.get("permalink") or ""),
                subreddit=str(rec.get("subreddit") or "").replace("/r/", ""),
                body=body,
                title=title,
            )
            analyze(item, compiled)
            if any(f.startswith(("HIGH", "ESCALATE")) for f in item.flags):
                high.append(item)
            elif item.flags:
                low.append(item)

    # ---- report ----
    lines = [
        "# Reddit deletion candidates",
        "",
        f"Scanned **{seen}** records from `{path}`.",
        f"- **{len(high)}** high-confidence flags (delete candidates)",
        f"- **{len(low)}** borderline flags (review)",
        "",
        "## High confidence — recommend deletion",
        "",
    ]
    for it in sorted(high, key=lambda x: x.subreddit):
        head = f"### [{it.kind}] {it.title or it.body[:80]} — r/{it.subreddit}"
        lines.append(head)
        if it.permalink:
            lines.append(f"{it.permalink}")
        lines.extend(f"- {ev}" for ev in it.evidence)
        lines.append("")
        lines.append(f"> {it.body[:600]}")
        lines.append("")

    lines += ["## Borderline — human review", ""]
    for it in sorted(low, key=lambda x: x.subreddit):
        head = f"### [{it.kind}] {it.title or it.body[:80]} — r/{it.subreddit}"
        lines.append(head)
        if it.permalink:
            lines.append(f"{it.permalink}")
        for ev in it.evidence:
            lines.append(f"- {ev}")
        lines.append("")
        lines.append(f"> {it.body[:400]}")
        lines.append("")

    out = Path(args.output)
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"Scanned {seen} records. {len(high)} high, {len(low)} borderline.")
    print(f"Report written to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
