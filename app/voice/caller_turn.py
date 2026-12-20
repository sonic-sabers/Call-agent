"""Caller text retained until its reply is ready."""
from dataclasses import dataclass, field
import re

BACKCHANNELS = frozenset({
    "hmm", "hm", "um", "uh", "yes", "yeah", "okay", "ok", "hello", "hi",
    "हाँ", "हां", "हम्म", "अम्म", "जी", "हेलो", "हैलो", "हेल्लो", "हलो",
})


def is_backchannel(text: str) -> bool:
    words = [word for word in re.split(r"[\s.!?।…,]+", text.casefold()) if word]
    return bool(words) and all(word in BACKCHANNELS for word in words)


def is_affirmative(text: str) -> bool:
    return text.strip().rstrip(".!?।…").strip().casefold() in {"yes", "yeah", "हाँ", "हां", "जी"}


def is_single_confirmation(question: str) -> bool:
    # Explanatory sentences can mention options; only the final question counts.
    question = re.split(r"(?<=[.!।])\s+(?!\d)", question.strip())[-1]
    return bool(re.search(r"did you (?:mean|say)|is that (?:right|correct)|सही सुना|^क्या|would .{1,70}work|are you (?:looking in|open to)", question, re.I)
                and not re.search(r"\bor\b|(?:^|\s)या(?:\s|[?,]|$)|/", question, re.I))


@dataclass
class CallerTurn:
    turn_id: int = 0
    segments: list[str] = field(default_factory=list)
    interim: str = ""
    pending: str = ""

    @property
    def text(self) -> str:
        return " ".join([self.pending, *self.segments]).strip()

    def begin_reply(self, text: str) -> None:
        """Separate captions now, retaining requirements until the API commits."""
        current = self.text
        if text and current.startswith(text):
            self.pending = text
            remaining = current[len(text):].strip()
            self.segments[:] = [remaining] if remaining else []
            self.turn_id += 1
            self.interim = ""

    def add(self, text: str, final: bool) -> None:
        text = text.strip()
        if not text:
            return
        if final:
            # Some providers send an expanded hypothesis instead of a delta.
            current = " ".join(self.segments).strip()
            if current and text.startswith(current):
                self.segments[:] = [text]
            else:
                self.segments.append(text)
            self.interim = ""
        else:
            self.interim = text

    def consume(self, text: str | None = None) -> str:
        current = self.text
        text = current if text is None else text
        if text:
            if not self.pending:
                self.turn_id += 1
            remaining = current[len(text):].strip() if current.startswith(text) else current
            self.pending = ""
            self.segments[:] = [remaining] if remaining else []
            self.interim = ""
        return text
