#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "pytest==9.1.1",
#     "pytest-xdist==3.8.0",
#     "click==8.3.3",
#     "curl_cffi==0.13.0",
#     "pycryptodome==3.23.0",
#     "mcp==2.2.0",
#     "websockets==17.2",
#     "starlette==1.8.0",
#     "uvicorn==0.54.0",
#     "sqlalchemy==2.1.4",
#     "pydantic==2.12.5",
#     "httpx==0.28.1",
# ]
#
# [tool.uv]
# exclude-newer = "2026-10-27T00:00:00Z"
# ///
"""Answer packs: excerpt selection under budget and caps, citations, redaction, freshness, and the CLI."""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from one_conv import pack
from one_conv.ranking import SearchIndex
from tests.test_archive import fixture_env, run
from tests.test_semantic_search import write_model

NOW = datetime(2026, 12, 4, tzinfo=timezone.utc)
# Clearly fake credentials, shaped like real ones so the patterns match them.
FAKE_OPENAI = "sk-proj-" + "a" * 24  # privacy-guard: allow
FAKE_GITHUB = "ghp_" + "b" * 36  # privacy-guard: allow
FAKE_AWS = "AKIA" + "C" * 16  # privacy-guard: allow


def turn(turn_id, text, session="s1", ts="2026-12-01T10:00:00Z", role="assistant", match="query"):
    return pack.Turn(turn_id, session, ts, role, text,
                     {"source": "claude", "cwd": "/example/project", "session": session}, match)


def build(candidates, **limits):
    return pack.build("bridge reconnect", ["bridge", "reconnect"], candidates, pack.Limits(**limits), now=NOW,
                      home="/home/example")


# Topic words


def test_topic_words_drop_stopwords():
    assert pack.topic_words(["why", "did", "the", "bridge", "drop"]) == ["bridge", "drop"]


def test_topic_words_keep_a_question_made_only_of_stopwords():
    assert pack.topic_words(["what", "is", "it"]) == ["what", "is", "it"]


# Redaction


@pytest.mark.parametrize(("text", "expected"), [
    (f"key {FAKE_OPENAI} here", "key [REDACTED] here"),
    (f"token {FAKE_GITHUB}", "token [REDACTED]"),
    (f"aws {FAKE_AWS}", "aws [REDACTED]"),
    ("Authorization: Bearer abcdefghijklmnopqrstuvwx", "Authorization: Bearer [REDACTED]"),
    ("password=hunter2hunter2", "password=[REDACTED]"),
    ('"api_key": "abcdef123456"', '"api_key": "[REDACTED]"'),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----", "[REDACTED]"),  # privacy-guard: allow
    ("/home/example/project/main.py", "~/project/main.py"),
])
def test_redact_replaces_secrets_and_home(text, expected):
    assert pack.redact(text, "/home/example")[0] == expected


def test_redact_counts_replacements():
    assert pack.redact(f"{FAKE_OPENAI} in /home/example/x", "/home/example")[1] == 2


def test_redact_leaves_plain_prose():
    assert pack.redact("The token budget is 4000.", "/home/example") == ("The token budget is 4000.", 0)


# Freshness


@pytest.mark.parametrize(("ts", "expected"), [
    ("2026-12-01T10:00:00Z", 2),
    ("2026-12-01T10:00:00", 2),
    ("", None),
    ("not a time", None),
])
def test_age_days(ts, expected):
    assert pack.age_days(ts, NOW) == expected


def test_old_evidence_is_stale():
    assert build([turn(1, "bridge reconnect", ts="2026-09-01T00:00:00Z")])["evidence"][0]["stale"]


def test_recent_evidence_is_fresh():
    assert not build([turn(1, "bridge reconnect")])["evidence"][0]["stale"]


def test_stale_evidence_is_warned():
    assert "stale_evidence" in build([turn(1, "bridge reconnect", ts="2026-09-01T00:00:00Z")])["warnings"]


# Selection


def test_pack_keeps_rank_order():
    result = build([turn(1, "bridge one"), turn(2, "bridge two")])
    assert [item["excerpt"] for item in result["evidence"]] == ["bridge one", "bridge two"]


def test_pack_numbers_its_evidence():
    assert [item["id"] for item in build([turn(1, "a"), turn(2, "b")])["evidence"]] == ["E1", "E2"]


def test_pack_skips_a_repeated_text():
    assert len(build([turn(1, "same words"), turn(2, "same words", session="s2")])["evidence"]) == 1


def test_pack_counts_skipped_repeats():
    assert build([turn(1, "same words"), turn(1, "same words")])["omitted"]["duplicates"] == 1


def test_pack_stops_at_the_evidence_cap():
    assert len(build([turn(i, f"turn {i}") for i in range(5)], max_evidence=2)["evidence"]) == 2


def test_pack_stops_at_the_session_cap():
    candidates = [turn(i, f"turn {i}", session=f"s{i}") for i in range(4)]
    assert {item["session"] for item in build(candidates, max_sessions=2)["evidence"]} == {"s0", "s1"}


def test_session_cap_still_takes_more_from_a_kept_session():
    candidates = [turn(1, "a", session="s1"), turn(2, "b", session="s2"), turn(3, "c", session="s1")]
    assert [item["excerpt"] for item in build(candidates, max_sessions=1)["evidence"]] == ["a", "c"]


def test_pack_fits_the_token_budget():
    candidates = [turn(i, "x" * 500 + f" {i}") for i in range(20)]
    assert build(candidates, max_tokens=1000)["budget"]["used_tokens"] <= 1000


def test_pack_takes_a_smaller_excerpt_after_one_over_budget():
    candidates = [turn(1, "y" * 600), turn(2, "short")]
    assert [item["excerpt"] for item in build(candidates, max_tokens=200)["evidence"]] == ["short"]


def test_pack_warns_when_trimmed_to_budget():
    assert "trimmed_to_budget" in build([turn(1, "y" * 600)], max_tokens=200)["warnings"]


def test_empty_pack_warns_no_evidence():
    assert build([])["warnings"] == ["no_evidence_found"]


def test_pack_counts_distinct_sessions():
    assert build([turn(1, "a", session="s1"), turn(2, "b", session="s2")])["sessions"] == 2


# Excerpts and citations


def test_excerpt_centres_a_long_hit_on_a_query_word():
    text = "a" * 1000 + " bridge " + "b" * 1000
    assert "bridge" in build([turn(1, text)], max_excerpt_chars=100)["evidence"][0]["excerpt"]


def test_excerpt_of_a_reply_starts_at_its_beginning():
    text = "Because the socket closed. " + "z" * 1000 + " bridge"
    excerpt = build([turn(1, text, match="answer")], max_excerpt_chars=100)["evidence"][0]["excerpt"]
    assert excerpt.startswith("Because the socket closed.")


def test_long_excerpt_is_marked_truncated():
    assert build([turn(1, "w" * 1000)], max_excerpt_chars=100)["evidence"][0]["truncated"]


def test_excerpt_collapses_whitespace():
    assert build([turn(1, "line one\n\n  line two")])["evidence"][0]["excerpt"] == "line one line two"


def test_evidence_carries_its_citation():
    assert build([turn(1, "a")])["evidence"][0]["cwd"] == "/example/project"


def test_evidence_carries_the_hash_of_the_whole_turn():
    assert build([turn(1, "a")])["evidence"][0]["turn_sha256"] == (
        "ca978112ca1bbdcafac231b39a23dc4da786eff8147c4e72b9807785afee48bb"[:16])  # privacy-guard: allow


def test_citation_paths_are_redacted():
    candidate = pack.Turn(1, "s1", "", "user", "a", {"cwd": "/home/example/project"})
    assert pack.build("q", ["q"], [candidate], pack.Limits(), now=NOW, home="/home/example")["evidence"][0]["cwd"] == "~/project"


def test_secret_in_an_excerpt_is_redacted():
    assert FAKE_OPENAI not in build([turn(1, f"use {FAKE_OPENAI}")])["evidence"][0]["excerpt"]


def test_redactions_are_warned():
    assert "redactions_applied" in build([turn(1, f"use {FAKE_OPENAI}")])["warnings"]


# Markdown


# Coverage


@pytest.mark.parametrize(("text", "expected"), [
    ("The relay archive drops uploads", 3),
    ("A relayer was slow", 1),
    ("Nothing here", 0),
    ("prerelay archive", 1),
])
def test_coverage_counts_needles_starting_a_word(text, expected):
    assert pack.coverage(text, ["relay", "archive", "uploads"]) == expected


def test_by_coverage_puts_broader_turns_first():
    rows = [(1, "k", "", "user", "archive only"), (2, "k", "", "user", "relay archive uploads")]
    assert [row[0] for row in pack.by_coverage(rows, ["relay", "archive", "uploads"])] == [2, 1]


def test_by_coverage_keeps_rank_order_within_a_tie():
    rows = [(1, "k", "", "user", "relay"), (2, "k", "", "user", "archive")]
    assert [row[0] for row in pack.by_coverage(rows, ["relay", "archive"])] == [1, 2]


# Markdown


def test_render_quotes_each_excerpt():
    assert "> bridge one" in pack.render(build([turn(1, "bridge one")]))


def test_render_labels_a_reply():
    assert "reply to the excerpt above" in pack.render(build([turn(1, "q", role="user"), turn(2, "a", match="answer")]))


def test_render_says_when_nothing_matches():
    assert "No past turn matches" in pack.render(build([]))


# Index lookups behind a pack


@pytest.fixture
def index(tmp_path):
    index = SearchIndex(tmp_path / "index.sqlite")
    index.replace("one", "claude", "v1", [("t1", "user", "Why does the bridge drop?"),
                                          ("t2", "assistant", "Because the socket closed."),
                                          ("t3", "user", "Thanks.")])
    index.replace("two", "claude", "v1", [("t4", "user", "The bridge works.")])
    return index


def test_best_matches_any_word(index):
    assert {row[1] for row in index.best(["bridge", "socket"], None, ["one", "two"], 10)} == {"one", "two"}


def test_best_returns_turn_ids(index):
    assert index.best(["socket"], None, ["one"], 10) == [(2, "one", "t2", "assistant", "Because the socket closed.")]


def test_following_is_the_next_turn_of_the_session(index):
    assert index.following(1) == (2, "one", "t2", "assistant", "Because the socket closed.")


def test_following_the_last_turn_is_none(index):
    assert index.following(3) is None


def test_following_never_crosses_into_another_session(index):
    assert index.following(4) is None


# CLI


def write_session(env, *turns):
    path = Path(env["CLAUDE_CONFIG_DIR"]) / "projects" / "fixture" / "packed.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"type": role, "cwd": "/example/packed", "timestamp": f"2026-12-01T10:0{index}:00Z",
             "message": {"role": role, "content": text}} for index, (role, text) in enumerate(turns)]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")


TURNS = (("user", "Why does the relay drop messages?"),
         ("assistant", "Because the websocket closed before the ack was written."),
         ("user", "Unrelated: what time is lunch?"))


@pytest.fixture
def packed_env(tmp_path):
    env = fixture_env(tmp_path)
    write_session(env, *TURNS)
    return env


def cli_pack(env, *args):
    return run(env, "one_conv_cli.py", "local", "pack", "why does the relay drop messages", "--source", "claude",
               "--lexical", "--json", *args)


def test_cli_pack_quotes_the_matching_question(packed_env):
    assert cli_pack(packed_env)["evidence"][0]["excerpt"] == "Why does the relay drop messages?"


def test_cli_pack_brings_the_reply_to_a_matched_question(packed_env):
    assert cli_pack(packed_env)["evidence"][1]["match"] == "answer"


def test_cli_pack_reply_is_the_following_turn(packed_env):
    assert cli_pack(packed_env)["evidence"][1]["excerpt"] == "Because the websocket closed before the ack was written."


def test_cli_pack_cites_the_session(packed_env):
    assert cli_pack(packed_env)["evidence"][0]["session"] == "packed"


def test_cli_pack_leaves_out_unrelated_turns(packed_env):
    assert "lunch" not in json.dumps(cli_pack(packed_env)["evidence"])


def test_cli_pack_honours_the_evidence_cap(packed_env):
    assert len(cli_pack(packed_env, "--max-evidence", "1")["evidence"]) == 1


def test_cli_pack_prints_markdown_without_json(packed_env):
    result = run(packed_env, "one_conv_cli.py", "local", "pack", "relay drop", "--source", "claude", "--lexical",
                 success=False)
    assert result.stdout.startswith("# Evidence pack: relay drop")


def test_cli_pack_rejects_a_question_without_words(tmp_path):
    result = run(fixture_env(tmp_path), "one_conv_cli.py", "local", "pack", "?!", "--json", success=False)
    assert "no word to rank" in result.stderr


def test_cli_lexical_pack_says_how_it_ranked(packed_env):
    assert cli_pack(packed_env)["ranking"] == "lexical"


# Semantic ranking, the default


SEMANTIC_TURNS = (("user", "The car would not start."), ("assistant", "The dog barked."))


@pytest.fixture
def semantic_env(tmp_path):
    env = {**fixture_env(tmp_path), "ONE_CONV_SEMANTIC_MODEL": str(write_model(tmp_path / "model"))}
    write_session(env, *SEMANTIC_TURNS)
    return env


def semantic_pack(env, question="automobile trouble"):
    return run(env, "one_conv_cli.py", "local", "pack", question, "--source", "claude", "--json")


def test_cli_pack_ranks_by_meaning_by_default(semantic_env):
    assert semantic_pack(semantic_env)["ranking"] == "semantic"


def test_cli_semantic_pack_finds_a_turn_sharing_no_word(semantic_env):
    assert semantic_pack(semantic_env)["evidence"][0]["excerpt"] == "The car would not start."


def test_cli_pack_falls_back_to_words_without_the_model(packed_env, tmp_path):
    env = {**packed_env, "ONE_CONV_SEMANTIC_MODEL": str(tmp_path / "missing-model")}
    result = run(env, "one_conv_cli.py", "local", "pack", "relay drop", "--source", "claude", "--json")
    assert result["warnings"][-1] == "semantic_unavailable"


def test_cli_pack_without_the_model_still_finds_words(packed_env, tmp_path):
    env = {**packed_env, "ONE_CONV_SEMANTIC_MODEL": str(tmp_path / "missing-model")}
    result = run(env, "one_conv_cli.py", "local", "pack", "relay drop", "--source", "claude", "--json")
    assert result["evidence"][0]["excerpt"] == "Why does the relay drop messages?"
