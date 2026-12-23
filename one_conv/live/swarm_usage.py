"""Tokens an agent used, read from the lines its harness writes about each model call.

Claude Code repeats a call's usage on every line of its answer, so a call counts once, by its
message id. Codex writes running totals, so only what a total grew by counts. cursor and agy
record nothing usable.
"""

import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field

# Prompt tokens read for the first time (written to the cache or not), prompt tokens read again from it, and the answer.
KINDS = ("input", "cached", "output")
MARKERS = {"claude": b'"usage":', "omp": b'"usage":', "codex": b'"token_count"'}
CODEX_MODEL = b'"turn_context"'


def _numbers(usage: dict, *names: str) -> int:
    return sum(value for name in names if isinstance(value := usage.get(name), int))


@dataclass
class Usage:
    """One transcript's tokens by model, fed with its lines as they come."""

    harness: str
    models: dict[str, Counter] = field(default_factory=dict)
    _calls: dict[str, tuple[str, Counter]] = field(default_factory=dict)
    _total: Counter = field(default_factory=Counter)
    _model: str = ""

    def feed(self, lines: Iterable[bytes]) -> None:
        marker = MARKERS.get(self.harness)
        for line in lines if marker else ():
            if marker not in line and not (self.harness == "codex" and CODEX_MODEL in line):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                self._codex(event) if self.harness == "codex" else self._call(event)

    def _call(self, event: dict) -> None:
        message = event.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        if not isinstance(usage, dict) or message.get("role") != "assistant":
            return
        spent = Counter(input=_numbers(usage, "input_tokens", "cache_creation_input_tokens", "input", "cacheWrite"),
                        cached=_numbers(usage, "cache_read_input_tokens", "cacheRead"),
                        output=_numbers(usage, "output_tokens", "output"))
        ident = message.get("id") or event.get("uuid") or event.get("id") or ""
        # A later line of the same answer knows its final length.
        if ident in self._calls:
            model, before = self._calls[ident]
            self.models[model].subtract(before)
        model = message.get("model") or ""
        self.models.setdefault(model, Counter()).update(spent)
        self._calls[ident] = model, spent

    def _codex(self, event: dict) -> None:
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return
        if event.get("type") == "turn_context":
            self._model = payload.get("model") or self._model
        usage = (payload.get("info") or {}).get("total_token_usage") if payload.get("type") == "token_count" else None
        if not isinstance(usage, dict):
            return
        cached = _numbers(usage, "cached_input_tokens")
        total = Counter(input=_numbers(usage, "input_tokens") - cached, cached=cached, output=_numbers(usage, "output_tokens"))
        # A total that shrank was started over.
        grown = total - self._total if all(total[kind] >= self._total[kind] for kind in KINDS) else total
        self.models.setdefault(self._model, Counter()).update(grown)
        self._total = total


def merged(usages: Iterable[Usage]) -> dict[str, dict[str, int]]:
    """Tokens by model over several transcripts; models that used none are left out."""
    return added(usage.models for usage in usages)


def added(reports: Iterable[dict[str, dict[str, int]]]) -> dict[str, dict[str, int]]:
    """The sum of several by-model reports."""
    models: dict[str, Counter] = {}
    for report in reports:
        for model, spent in report.items():
            models.setdefault(model, Counter()).update(spent)
    return {model: {kind: spent[kind] for kind in KINDS} for model, spent in models.items() if any(spent.values())}
