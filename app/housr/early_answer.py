"""Speak the model's answer sentence by sentence while its JSON is still streaming.

The structured reply is {intent, clarification, answer, fields, ...}. Once intent is
known to be an answer-bearing one and no clarification is pending, each completed
answer sentence is guardrail-checked and emitted immediately. The caller commits to
what was emitted: the saved reply and the spoken reply are built from it.
"""
from __future__ import annotations

import json
import re

from app.housr.guardrails import safe_answer

MAX_SENTENCES = 3
_ABBREVIATION = re.compile(r"\b(?:Rs|Mr|Mrs|Ms|Dr|St|No|vs|approx|e\.g|i\.e)\.$", re.I)
_INTENT = re.compile(r'"intent"\s*:\s*"([a-z_]+)"')
_CLARIFICATION = re.compile(r'"clarification"\s*:\s*"((?:[^"\\]|\\.)*)"')
_ANSWER = re.compile(r'"answer"\s*:\s*"')
_ANSWER_INTENTS = {"housing", "support", "other"}
_FILLER = re.compile(r"(?:yes|no|sure|of course|absolutely|okay|ok|हाँ|हां|नहीं|ज़रूर|बिल्कुल)[.!।…]*", re.I)


def is_standalone_filler(text: str) -> bool:
    return bool(_FILLER.fullmatch(text.strip()))


def _decode(raw: str) -> str:
    """Decode a JSON string body that may end in the middle of an escape."""
    raw = re.sub(r"\\(?:u[0-9a-fA-F]{0,3})?$", "", raw)
    try:
        return json.loads('"' + raw + '"')
    except ValueError:
        return ""


def _sentences(text: str, complete: bool) -> list[str]:
    parts, start = [], 0
    for match in re.finditer(r"[.!?।]+(?=\s)", text):
        piece = text[start:match.end()]
        if _ABBREVIATION.search(piece.strip()):
            continue
        parts.append(piece.strip())
        start = match.end()
    tail = text[start:].strip()
    if complete and tail:
        parts.append(tail)
    return parts


class EarlyAnswer:
    def __init__(self, emit, *, fields: dict, language: str, enabled: bool = True,
                 needs_question: bool = False):
        self.emit = emit
        self.fields = fields
        self.language = language
        self.enabled = enabled
        self.needs_question = needs_question  # housing intent only answers real questions
        self.emitted: list[str] = []
        self._seen = 0
        self._stopped = False

    @property
    def committed(self) -> bool:
        return bool(self.emitted)

    @property
    def text(self) -> str:
        return " ".join(self.emitted)

    def feed(self, args: str) -> None:
        if not self.enabled or self._stopped:
            return
        answer = _ANSWER.search(args)
        if not answer:
            return
        intent = _INTENT.search(args)
        # Order matters: a model that wrote the answer before the intent, or
        # sends a clarification, must use the normal complete-reply path.
        if not intent or intent.end() > answer.start():
            return self._stop()
        if intent.group(1) not in _ANSWER_INTENTS or (
                intent.group(1) == "housing" and not self.needs_question):
            return self._stop()
        clarification = _CLARIFICATION.search(args)
        if clarification and (clarification.group(1).strip() or clarification.start() > answer.start()):
            return self._stop()
        body = args[answer.end():]
        end = re.search(r'(?<!\\)(?:\\\\)*"', body)
        complete = end is not None
        if end:
            body = body[:end.end() - 1]
        for sentence in _sentences(_decode(body), complete)[self._seen:]:
            self._seen += 1
            if len(self.emitted) >= MAX_SENTENCES:
                return self._stop()
            if "?" in sentence or is_standalone_filler(sentence):
                continue  # the server asks the follow-up question itself
            if safe_answer(sentence, self.fields, self.language) != sentence:
                if self.emitted:
                    self._push(safe_answer(sentence, self.fields, self.language))
                return self._stop()
            self._push(sentence)
        if complete:
            self._stop()

    def _push(self, sentence: str) -> None:
        self.emitted.append(sentence)
        self.emit(sentence)

    def _stop(self) -> None:
        self._stopped = True
