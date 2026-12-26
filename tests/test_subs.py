"""What is left of each harness's subscription: its readings, the refusals agents met, and their wording."""

import json

import pytest
from click.testing import CliRunner

from one_conv.live import omp, remote, spawn_remote, subs
from one_conv.live.cli import build_live_group

NOW = 1_800_000_000.0
READERS = dict(subs.READERS)


def claude(percent=10, fetched=NOW, kind="session", model="", spend=None, resets="2027-01-15T12:00:00+00:00"):
    limit = {"kind": kind, "percent": percent, "resets_at": resets, "scope": {"model": {"display_name": model}} if model else None}
    return {"oauthAccount": {"accountUuid": "a", "organizationUuid": "o", "organizationType": "claude_max"},
            "cachedUsageUtilization": {"fetchedAtMs": fetched * 1000, "utilization": {"limits": [limit], "spend": spend or {}}}}


@pytest.mark.parametrize(("config", "state"), [
    (claude(10), subs.OK),
    (claude(90), subs.LOW),
    (claude(100), subs.OUT),
    (claude(100, resets="2027-01-10T12:00:00+00:00"), subs.OK),
    (claude(100, kind="weekly_scoped", model="Opus"), subs.OK),
    (claude(100, fetched=NOW - subs.STALE_SECONDS - 1), subs.UNKNOWN),
    (claude(100, spend={"enabled": True, "percent": 20}), subs.LOW),
    (claude(100, spend={"enabled": True, "percent": 100}), subs.OUT),
    (claude(100, spend={"enabled": True, "percent": 20, "disabled_reason": "org_spend_cap"}), subs.OUT),
    ({}, subs.SIGNED_OUT),
], ids=["room", "nearly out", "out", "started over since", "one model's limit", "old reading", "paid extra usage",
        "extra usage gone", "extra usage switched off", "no login"])
def test_claude_state(config, state):
    assert subs.parse_claude(config, NOW).state == state


def test_a_claude_that_reads_a_token_is_logged_in():
    assert subs.parse_claude({}, NOW, has_token=True).state == subs.UNKNOWN


def test_a_model_out_of_its_own_limit_is_out_for_agents_on_it():
    assert subs.parse_claude(claude(100, kind="weekly_scoped", model="Opus"), NOW).for_model("claude-opus-5-6").state == subs.OUT


def test_a_model_out_of_its_own_limit_leaves_the_others():
    assert subs.parse_claude(claude(100, kind="weekly_scoped", model="Opus"), NOW).for_model("sonnet").state == subs.OK


def test_an_account_shows_as_a_digest_only():
    assert subs.parse_claude(claude(), NOW).account == subs.digest("ao")


def codex(used=10, reached=None, own=None):
    limits = {"primary": {"windowDurationMins": 300, "usedPercent": used, "resetsAt": NOW + 60}, "rateLimitReachedType": reached,
              "individualLimit": own, "planType": "team"}
    return {"result": {"accountId": "acct", "rateLimits": limits}}


@pytest.mark.parametrize(("answer", "state"), [
    (codex(), subs.OK),
    (codex(100), subs.OUT),
    (codex(reached="credits"), subs.OUT),
    (codex(own={"remainingPercent": 0, "resetsAt": NOW + 90}), subs.OUT),
    ({"error": {"message": "codex account authentication required to read rate limits"}}, subs.SIGNED_OUT),
    ({}, subs.UNKNOWN),
], ids=["room", "out", "reached", "own cap", "no login", "no answer"])
def test_codex_state(answer, state):
    assert subs.parse_codex(answer, NOW).state == state


def test_codex_is_back_when_the_used_up_limit_starts_over():
    assert subs.parse_codex(codex(own={"remainingPercent": 0, "resetsAt": NOW + 90}), NOW).until == NOW + 90


def agy(group, remaining):
    bucket = {"window": "5h", "remaining_fraction": remaining, "reset_time": "2027-01-15T12:00:00Z"}
    return {"command": {"data": {"groups": [{"name": group, "buckets": [bucket]}]}}}


@pytest.mark.parametrize(("answer", "state"), [
    (agy("Gemini models", 0.5), subs.OK),
    (agy("Gemini models", 0), subs.OUT),
    (agy("Claude and GPT models", 0), subs.OK),
    ({}, subs.UNKNOWN),
], ids=["room", "out", "another vendor's models", "no answer"])
def test_agy_state(answer, state):
    assert subs.parse_agy(answer, NOW).state == state


def test_agy_without_a_login_is_never_asked_for_its_usage():
    asked = []
    subs.read_agy(0, run=lambda command: asked.append(command) or "{}", logged_in=lambda tool: False)
    assert asked == []


def test_agy_without_a_login_is_signed_out():
    assert subs.read_agy(0, run=lambda command: "{}", logged_in=lambda tool: False).state == subs.SIGNED_OUT


def omp_usage(provider, used):
    return {"reports": [{"provider": provider, "metadata": {"accountId": "acct"}, "limits": [
        {"label": "week", "amount": {"usedFraction": used}, "window": {"resetsAt": (NOW + 60) * 1000}}]}]}


@pytest.mark.parametrize(("provider", "state"), [("openai-codex", subs.OUT), ("zama", subs.UNKNOWN)])
def test_omp_is_judged_by_its_default_models_provider(provider, state):
    assert subs.parse_omp(omp_usage("openai-codex", 1), provider, NOW).state == state


def test_omp_on_the_account_of_codex_shows_the_same_account():
    assert subs.parse_omp(omp_usage("openai-codex", 1), "openai-codex", NOW).account == subs.parse_codex(codex(), NOW).account


def test_the_provider_of_omps_default_model(tmp_path, monkeypatch):
    monkeypatch.setattr(omp, "omp_home", lambda: tmp_path)
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / "config.yml").write_text("theme: dark\nmodelRoles:\n  smol: a/b\n  default: openai-codex/gpt\n")
    assert subs.omp_provider() == "openai-codex"


@pytest.mark.parametrize(("about", "state"), [
    ('{"userEmail": "a@example.com"}', subs.UNKNOWN), ('{"userEmail": null}', subs.SIGNED_OUT), ("", subs.UNKNOWN)])
def test_cursor_tells_only_whether_somebody_is_logged_in(about, state):
    assert READERS["cursor"](0, lambda argv: about).state == state


# --- readings kept, and what agents met -------------------------------------------------------------


@pytest.fixture
def readings(monkeypatch):
    """codex alone is installed; `answers` are its next readings, `asked` counts them."""
    class Readings:
        answers, asked = [subs.Sub("codex", subs.OK, read=NOW)], 0

        def read(self, max_age):
            self.asked += 1
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        def here(self, max_age=subs.FRESH_SECONDS):
            return subs.here(max_age, which=lambda name: name if name == "codex" else None)
    result = Readings()
    monkeypatch.setattr(subs.time, "time", lambda: NOW)
    monkeypatch.setitem(subs.READERS, "codex", result.read)
    return result


def test_only_installed_harnesses_are_read(readings):
    assert [sub.harness for sub in readings.here()] == ["codex"]


def test_a_recent_reading_is_not_read_again(readings):
    readings.here()
    readings.here()
    assert readings.asked == 1


def test_a_failed_reading_says_nothing_about_the_subscription(readings):
    readings.answers = [OSError("gone")]
    assert readings.here()[0].state == subs.UNKNOWN


def test_a_refused_turn_counts_over_a_reading_from_before(readings):
    subs.observe("codex", NOW + 60, now=NOW)
    assert (readings.here()[0].state, readings.here()[0].until) == (subs.OUT, NOW + 60)


def test_a_refused_turn_counts_until_the_limit_starts_over(readings):
    subs.observe("codex", NOW - 1, now=NOW - 60)
    assert readings.here()[0].state == subs.OK


def test_a_refused_turn_without_a_date_counts_for_a_while(readings):
    subs.observe("codex", now=NOW - subs.UNDATED_SECONDS - 1)
    assert readings.here()[0].state == subs.OK


def test_a_later_reading_counts_over_a_refused_turn(readings):
    subs.observe("codex", NOW + 9999, now=NOW - subs.FRESH_SECONDS - 1)
    assert readings.here()[0].state == subs.OK


def test_a_subscription_survives_the_trip_to_another_machine():
    sub = subs.parse_codex(codex(), NOW)
    assert subs.from_json(json.loads(json.dumps(subs.asdict(sub)))) == sub


def test_a_field_of_a_newer_version_is_dropped():
    assert subs.from_json({"harness": "agy", "later": 1}) == subs.Sub("agy")


# --- wording and command ----------------------------------------------------------------------------


@pytest.mark.parametrize(("sub", "text"), [
    (subs.Sub("codex", subs.OUT), "codex: out of credit"),
    (subs.Sub("cursor", subs.SIGNED_OUT), "cursor: not logged in. Run `NO_OPEN_BROWSER=1 agent login`"),
    (subs.Sub("agy", subs.SIGNED_OUT),
     "agy: not logged in, or its first start waits for your answers. Run `agy login --no-browser && agy`"),
    (subs.Sub("omp"), "omp: nothing says how much is left"),
    (subs.Sub("agy", subs.OK, windows=(subs.Window("week", 7.4),)), "agy: 7% of its week used"),
])
def test_describe(sub, text):
    assert subs.describe(sub) == text


def test_live_subs_prints_each_harness(monkeypatch):
    monkeypatch.setattr(subs, "here", lambda *a, **kw: [subs.Sub("codex", subs.OUT)])
    assert "codex: out of credit" in CliRunner().invoke(build_live_group(["one-conv"]), ["subs"]).output


def test_a_machine_that_does_not_answer_has_nothing_to_offer(monkeypatch):
    def cut(*a, **kw):
        raise remote.Unreachable("box-1 did not answer")
    monkeypatch.setattr(remote, "call", cut)
    monkeypatch.setattr(spawn_remote, "own_node", lambda: "mac")
    assert spawn_remote.subscriptions("box-1") == []


def test_another_machine_answers_with_its_subscriptions(monkeypatch):
    monkeypatch.setattr(spawn_remote, "own_node", lambda: "mac")
    monkeypatch.setattr(remote, "call", lambda *a, **kw: {"subscriptions": [{"harness": "agy", "state": subs.OK}]})
    assert spawn_remote.subscriptions("box-1") == [subs.Sub("agy", subs.OK)]
