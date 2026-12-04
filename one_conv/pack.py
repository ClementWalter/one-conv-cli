"""Answer packs: verbatim, cited, secret-redacted excerpts of past turns that fit a token budget.

A pack answers "what do we already know about QUESTION" for another agent or a person: the best
ranked turns, each followed by the reply a matching question got, quoted rather than summarized,
each carrying where it came from so the reader can open the turn around it.
"""

import hashlib
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .ranking import snippet

# Tokens are estimated as characters / 4, the usual ratio for English text and code.
CHARS_PER_TOKEN = 4
# The citation and labels each excerpt carries, on top of its own text.
EVIDENCE_OVERHEAD_TOKENS = 30
# The header and summary of the pack itself.
ENVELOPE_TOKENS = 60

# Words that carry no topic: a question's "why did we" must not rank turns, only its subject words.
STOPWORDS = frozenset("""
a about after again all also am an and any are as at be because been before being but by can could
did do does doing done for from had has have having he her here hers him his how i if in into is it
its just me more most my no nor not now of off on once only or other our out over own same she should
so some such than that the their them then there these they this those through to too under until up
very was we were what when where which while who whom why will with would you your yours
""".split())

# Each pattern's group 1, when present, is kept: it names what the redacted value was.
SECRET_PATTERNS = [re.compile(pattern) for pattern in (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----",
    r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}",
    r"\bgh[pousr]_[A-Za-z0-9]{30,}",
    r"\bgithub_pat_[A-Za-z0-9_]{20,}",
    r"\bxox[abposr]-[A-Za-z0-9-]{10,}",
    r"\bAKIA[0-9A-Z]{16}\b",
    r"\bAIza[0-9A-Za-z_-]{35}",
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
    r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/-]{16,}=*",
    r"(?i)(\b(?:password|passwd|secret|token|api[_-]?key|access[_-]?key)\b[\"']?\s*[:=]\s*[\"']?)[^\s\"',;]{6,}",
)]
REDACTED = "[REDACTED]"


def topic_words(words):
    """The words of a question that name its subject; all of them when every one is a stopword."""
    return [word for word in words if word not in STOPWORDS] or list(words)


def coverage(text, needles):
    """How many distinct needles start a word of `text`, as the index matches them."""
    lowered = text.lower()
    return sum(bool(re.search(rf"(?<!\w){re.escape(needle)}", lowered)) for needle in needles)


def by_coverage(rows, needles):
    """Index rows (id, key, ts, role, text) reordered by query words covered, rank order kept within ties.

    BM25 over any word lets one rare word outrank a turn that names the whole subject; a pack wants
    the turns about the question, so breadth comes first.
    """
    return sorted(rows, key=lambda row: -coverage(row[4], needles))


def redact(text, home=None):
    """`text` with secrets replaced by [REDACTED] and the home directory by `~`, and how many were replaced."""
    count = 0

    def replace(match):
        nonlocal count
        count += 1
        prefix = (match.group(1) or "") if match.re.groups else ""
        return prefix + REDACTED

    for pattern in SECRET_PATTERNS:
        text = pattern.sub(replace, text)
    home = str(home if home is not None else Path.home())
    if len(home) > 1 and home in text:
        count += text.count(home)
        text = text.replace(home, "~")
    return text, count


def estimate_tokens(text):
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def age_days(ts, now):
    """Whole days between ISO time `ts` and `now`, or None when `ts` is missing or unreadable."""
    try:
        moment = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0, (now - moment).days)


@dataclass(frozen=True)
class Turn:
    """One indexed turn offered to the pack, with where it came from."""

    turn_id: int
    session_key: str
    ts: str
    role: str
    text: str
    citation: dict
    match: str = "query"


@dataclass(frozen=True)
class Limits:
    max_tokens: int = 4000
    max_evidence: int = 8
    max_sessions: int = 5
    max_excerpt_chars: int = 600
    fresh_days: int = 30


def excerpt(turn, needles, chars):
    """A one-line verbatim cut of the turn: around the first query word for a hit, from its start for a reply."""
    if turn.match == "answer":
        line = " ".join(turn.text.split())
        return line if len(line) <= chars else line[:chars] + "…"
    return snippet(" ".join(turn.text.split()), needles, chars)


def build(question, needles, candidates, limits, now=None, home=None):
    """The answer pack for `question` from `candidates`, ranked turns best first.

    Excerpts are taken in rank order and kept while they fit the token budget and the evidence
    and session caps; a turn already taken, or holding the same text as one, is skipped.
    """
    now = now or datetime.now(timezone.utc)
    budget = limits.max_tokens - ENVELOPE_TOKENS
    evidence, seen_turns, seen_texts, sessions = [], set(), set(), []
    omitted = {"over_budget": 0, "duplicates": 0, "session_cap": 0, "evidence_cap": 0}
    used, redactions = ENVELOPE_TOKENS, 0
    for turn in candidates:
        digest = hashlib.sha256(turn.text.encode("utf-8")).hexdigest()
        if turn.turn_id in seen_turns or digest in seen_texts:
            omitted["duplicates"] += 1
            continue
        if len(evidence) >= limits.max_evidence:
            omitted["evidence_cap"] += 1
            continue
        if turn.session_key not in sessions and len(sessions) >= limits.max_sessions:
            omitted["session_cap"] += 1
            continue
        text, replaced = redact(excerpt(turn, needles, limits.max_excerpt_chars), home)
        cost = estimate_tokens(text) + EVIDENCE_OVERHEAD_TOKENS
        if cost > budget:
            omitted["over_budget"] += 1
            continue
        budget -= cost
        used += cost
        redactions += replaced
        seen_turns.add(turn.turn_id)
        seen_texts.add(digest)
        if turn.session_key not in sessions:
            sessions.append(turn.session_key)
        days = age_days(turn.ts, now)
        citation = {key: redact(value, home)[0] if isinstance(value, str) else value
                    for key, value in turn.citation.items()}
        evidence.append({"id": f"E{len(evidence) + 1}", "match": turn.match, "role": turn.role, "ts": turn.ts,
                         "age_days": days, "stale": days is not None and days > limits.fresh_days,
                         "excerpt": text, "truncated": text.endswith("…") or text.startswith("…"),
                         "turn_sha256": digest[:16], "redactions": replaced, **citation})
    stale = sum(item["stale"] for item in evidence)
    warnings = [name for name, active in (("no_evidence_found", not evidence),
                                          ("redactions_applied", redactions > 0),
                                          ("stale_evidence", stale > 0),
                                          ("trimmed_to_budget", omitted["over_budget"] > 0)) if active]
    dated = sorted(item["ts"] for item in evidence if item["age_days"] is not None)
    return {"question": question, "query_words": needles,
            "budget": {"max_tokens": limits.max_tokens, "used_tokens": used, "max_evidence": limits.max_evidence,
                       "max_sessions": limits.max_sessions, "max_excerpt_chars": limits.max_excerpt_chars},
            "evidence": evidence, "sessions": len(sessions), "omitted": omitted,
            "freshness": {"fresh_days": limits.fresh_days, "stale_count": stale,
                          "newest": dated[-1] if dated else None, "oldest": dated[0] if dated else None},
            "redactions": redactions, "warnings": warnings}


def render(pack):
    """The pack as Markdown to paste into another agent's prompt."""
    lines = [f"# Evidence pack: {pack['question']}", ""]
    if not pack["evidence"]:
        lines.append("No past turn matches this question.")
        return "\n".join(lines)
    lines.append(f"{len(pack['evidence'])} verbatim excerpts from {pack['sessions']} sessions, about "
                 f"{pack['budget']['used_tokens']} of {pack['budget']['max_tokens']} tokens. "
                 "Excerpts are quotes, not summaries; [E…] cites each one's source.")
    if pack["warnings"]:
        lines.append(f"Warnings: {', '.join(pack['warnings'])}.")
    for item in pack["evidence"]:
        where = item.get("address") or f"{item['source']} {item['cwd']} session {item['session'][:8]}"
        tags = [item["role"]] + (["reply to the excerpt above"] if item["match"] == "answer" else []) + (
            ["stale"] if item["stale"] else [])
        lines += ["", f"[{item['id']}] {item['ts'] or 'undated'} · {where} · {', '.join(tags)}",
                  f"> {item['excerpt']}"]
    return "\n".join(lines)
