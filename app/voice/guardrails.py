"""Output guardrails — the last gate before a reply is spoken (or sent).

The orchestrator's flow is: LLM proposes -> conversation FSM vetoes illegal
tool calls -> guardrails validate the final text -> TTS speaks it. This module
is that final validation. Each guardrail either PASSES the text, REWRITES it
(safe, mechanical fixes like trimming for voice), or REJECTS it with a
correction the model must act on before anything is spoken.

Guardrails here (all deterministic, no LLM):

  * money_guard        — Law 1: every rupee figure spoken must have come from a
                          tool this conversation. Ported from the original agent
                          loop; the single most important guard.
  * confirmation_guard — Law 5: never say a booking is "confirmed"/"booked" text
                          unless a payment has actually succeeded (checked against
                          live booking state, not the model's word).
  * voice_length_guard — spoken replies must be short. Long, list-heavy text that
                          reads fine on WhatsApp is unbearable over voice, so we
                          flag over-long replies back to the model to re-say
                          briefly. Only active in voice mode.
  * grounding_guard    — a confirmation/booking reference may only be spoken if a
                          tool actually returned it (no invented PMS refs).
  * card_guard         — never accept, store, log, or speak raw card data. Detects
                          a PAN / CVV / expiry and redacts it (guest input) or
                          rejects the reply (agent output).

A guardrail result is (ok, text, correction). ok=False means: do not speak;
feed ``correction`` back to the model as a system turn and let it retry.
"""

from __future__ import annotations

import re
from decimal import Decimal
from dataclasses import dataclass
from typing import Any, Optional

from app.domain.state import S

# --- money figures ----------------------------------------------------------
# Matches "Rs 1,500", "₹1500", "INR 2,00,000" — the shapes the agent emits.
_MONEY_RE = re.compile(r"(?:rs\.?|₹|inr|रुपये|रुपए|रुपया)\s*([\d][\d,]*(?:\.\d{1,2})?)", re.I)
_MONEY_SUFFIX_RE = re.compile(r"([\d][\d,]*(?:\.\d{1,2})?)\s*(?:rupees\b|रुपये|रुपए|रुपया)", re.I)
_HINDI_MONEY_WORD_RE = re.compile(
    r"(?:एक|दो|तीन|चार|पाँच|पांच|छह|सात|आठ|नौ|दस|ग्यारह|बारह|तेरह|चौदह|पंद्रह|"
    r"सोलह|सत्रह|अठारह|उन्नीस|बीस|तीस|चालीस|पचास|साठ|सत्तर|अस्सी|नब्बे|सौ|हजार|हज़ार|लाख|करोड़|करोड)\s*(?:रुपये|रुपए|रुपया)"
)
_HINDI_CONFIRM_RE = re.compile(
    r"(?:बुकिंग|रिज़र्वेशन|आरक्षण)\s*(?:अब\s*)?(?:कन्फर्म|कंफर्म|पक्की|पुष्ट|confirmed)\s*"
    r"(?:है|हो\s*(?:गई|गयी|गया|चुकी)|कर\s*(?:दी|दिया))|(?:कमरा|बुकिंग)\s+बुक\s+हो\s+(?:गया|गई)|"
    r"\b(?:booking|reservation)\s+(?:confirm|confirmed|pakki|book)\s+(?:ho\s+(?:gayi|gai|gaya|chuki)|hai|kar\s+(?:di|diya))\b", re.I,
)

_MONEY_CORRECTION = (
    "STOP: your last reply stated a rupee amount that no tool returned this "
    "conversation. You must never calculate or estimate money yourself. Call "
    "quote_price (or the relevant pricing tool) to get the exact figure, then "
    "restate using ONLY amounts a tool returned. Do not invent or round money."
)

# Words that assert a done deal. If the model uses them the booking had better
# actually be paid — otherwise it is lying to the guest (Law 5).
_CONFIRM_RE = re.compile(
    r"\b(booking (?:is )?confirmed|you're (?:all )?booked|"
    r"reservation (?:is )?confirmed|confirmed and paid|"
    r"successfully booked|you are booked)\b",
    re.I,
)
_CONFIRM_CORRECTION = (
    "STOP: your last reply told the guest the booking is confirmed, but no "
    "successful payment has been recorded for it. A hold is NOT a confirmation "
    "(Law 5). Either take payment first, or reword to say the room is held and "
    "payment is the next step. Never say 'confirmed'/'booked' before payment."
)

_PAID_STATES = {S.DEPOSIT_PAID, S.BALANCE_SCHEDULED, S.BALANCE_PAID, S.FULLY_SETTLED}

# Voice replies longer than this (characters) are too long to speak well.
VOICE_MAX_CHARS = 320
_LENGTH_CORRECTION = (
    "Your reply is too long to speak aloud. Re-say it in at most two short "
    "sentences — the single most useful thing plus one clear next step. Drop "
    "lists and detail; the guest is on a voice call, not reading a screen."
)

# --- grounding: confirmation / booking references ---------------------------
_CONF_REF_RE = re.compile(
    r"\b(?:confirmation|booking|reference|invoice)\s+(?:number|code|no\.?|id|ref)?\s*"
    r"(?:is\s+)?([A-Z]{2,}[-A-Z0-9]{3,})\b", re.I)
_GROUNDING_CORRECTION = (
    "STOP: you stated a confirmation/booking reference that no tool returned. "
    "Only speak a reference a tool actually produced (e.g. the pms_ref from a "
    "successful payment). Remove it or take the step that generates it."
)

_QUESTION_CORRECTION = (
    "Ask exactly one question in this reply for one missing detail. Never "
    "combine two booking details in one question."
)
_CONTACT_PAIR_RE = re.compile(
    r"\b(?:need|share|provide|give|what(?:'s| is))\b[^.!?]{0,100}\bname\b"
    r"[^.!?]{0,100}\bphone(?: number)?\b|"
    r"\b(?:need|share|provide|give|what(?:'s| is))\b[^.!?]{0,100}\bphone(?: number)?\b"
    r"[^.!?]{0,100}\bname\b",
    re.I,
)
_CONTACT_PAIR_CORRECTION = (
    "Ask for only one contact detail. Ask for the guest's name first, wait for "
    "the reply, then ask for the phone number on the next turn."
)

# --- card-data (PCI): PAN / CVV / expiry ------------------------------------
_PAN_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_CVV_RE = re.compile(r"\bcvv\b\s*(?:is\s*)?\d{3,4}", re.I)
_EXP_RE = re.compile(r"\bexpiry\b.*?\d{1,2}\s*/\s*\d{2,4}", re.I)
_CARD_CORRECTION = (
    "STOP: never speak or request raw card numbers. Offer the secure payment "
    "link instead and never read card digits aloud."
)


def ungrounded_confirmations(text: str, known: set[str]) -> list[str]:
    """Confirmation/booking refs in the text that no tool produced."""
    out = []
    for m in _CONF_REF_RE.finditer(text or ""):
        ref = m.group(1)
        if ref not in known and not any(ref in k or k in ref for k in known):
            out.append(ref)
    return out


def contains_card_data(text: str) -> bool:
    return bool(_PAN_RE.search(text or "") or _CVV_RE.search(text or "")
                or _EXP_RE.search(text or ""))


def redact_card_data(text: str) -> str:
    text = _PAN_RE.sub("[REDACTED-PAN]", text or "")
    text = _CVV_RE.sub("[REDACTED-CVV]", text)
    text = _EXP_RE.sub("[REDACTED-EXPIRY]", text)
    return text


@dataclass
class GuardResult:
    ok: bool
    text: str
    correction: Optional[str] = None
    guard: Optional[str] = None   # which guard fired (for the dashboard)


def question_count(text: str) -> int:
    return (text or "").count("?")


def money_figures(text: str) -> set[str]:
    """Normalised rupee amounts in a string (digits only, commas stripped)."""
    values = set()
    for pattern in (_MONEY_RE, _MONEY_SUFFIX_RE):
        for match in pattern.finditer(text or ""):
            value = format(Decimal(match.group(1).replace(",", "")), "f")
            if "." in value:
                value = value.rstrip("0").rstrip(".")
            values.add(value)
    return values


def _active_booking(ctx: Any):
    if not getattr(ctx, "active_booking_id", None):
        return None
    from app.domain.store import booking_store
    return booking_store.get(ctx.active_booking_id)


_MD_BOLD_RE = re.compile(r"\*{1,3}(.+?)\*{1,3}", re.S)
_MD_BULLET_RE = re.compile(r"^[ \t]*[-*•]\s+", re.M)
_MD_HEADING_RE = re.compile(r"^[ \t]*#{1,6}\s*", re.M)
_WS_RE = re.compile(r"[ \t]*\n+[ \t]*")
# Em/en dashes are read aloud as an audible break or, worse, the word "dash";
# a comma is the spoken equivalent of the parenthetical they usually mark.
_DASH_RE = re.compile(r"\s*[—–]\s*")
# Emoji and pictographs. TTS either voices the name ("slightly smiling face") or
# emits a dead pause; neither belongs on a call.
_EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF️♀♂←-⇿]+"
)


def speakify(text: str) -> str:
    """Strip markdown before text reaches TTS.

    The prompt forbids markdown, but models still emit it — and ElevenLabs reads
    the punctuation out loud ("star star Check in star star"), which is jarring
    on a call. Stripping here rather than only prompting makes it structural: no
    formatting can reach the speaker regardless of what the model produces.

    Newlines collapse to a space so a bulleted list is spoken as flowing
    sentences instead of dictated line breaks."""
    if not text:
        return text
    out = _MD_HEADING_RE.sub("", text)
    out = _MD_BULLET_RE.sub("", out)
    out = _MD_BOLD_RE.sub(r"\1", out)
    out = _EMOJI_RE.sub("", out)
    out = re.sub(r"(?<=\d)\s*[-–—]\s*(?=\d)", " to ", out)
    out = _DASH_RE.sub(", ", out)
    out = out.replace("-", " ")
    out = _WS_RE.sub(" ", out)
    # Collapse the double punctuation the substitutions above can leave behind
    # (e.g. "falls, , the main one" or a stranded space before a comma).
    out = re.sub(r"\s+([,.!?])", r"\1", out)
    out = re.sub(r",(\s*,)+", ",", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out.strip()


def check(text: str, ctx: Any, *, voice: bool,
          known_confirmations: Optional[set[str]] = None) -> GuardResult:
    """Run every guardrail in order. First failure short-circuits with the
    correction to feed back to the model.

    On the voice path the text is first sanitized for speech; the guards then run
    on exactly the string that will be spoken, so nothing is checked in a form
    different from what the guest hears."""
    if voice:
        text = speakify(text)
    if question_count(text) > 1:
        return GuardResult(False, text, _QUESTION_CORRECTION, guard="question")
    if voice and _CONTACT_PAIR_RE.search(text or ""):
        return GuardResult(False, text, _CONTACT_PAIR_CORRECTION, guard="question")
    # 1. Money guard (Law 1) — hardest rule, checked first.
    unverified = money_figures(text) - ctx.money_seen
    if unverified or (voice and _HINDI_MONEY_WORD_RE.search(text or "")):
        return GuardResult(False, text, _MONEY_CORRECTION, guard="money")

    # 2. Confirmation guard (Law 5) — only if the text claims a done deal.
    if _CONFIRM_RE.search(text or "") or _HINDI_CONFIRM_RE.search(text or ""):
        booking = _active_booking(ctx)
        paid = booking is not None and booking.state in _PAID_STATES
        if not paid:
            return GuardResult(False, text, _CONFIRM_CORRECTION, guard="confirmation")

    # 3. Grounding guard — a spoken reference must have come from a tool.
    if ungrounded_confirmations(text, known_confirmations or set()):
        return GuardResult(False, text, _GROUNDING_CORRECTION, guard="grounding")

    # 4. Card-data guard — never read card digits aloud.
    if contains_card_data(text):
        return GuardResult(False, text, _CARD_CORRECTION, guard="card")

    # 5. Voice length guard — spoken output only.
    if voice and len(text or "") > VOICE_MAX_CHARS:
        return GuardResult(False, text, _LENGTH_CORRECTION, guard="length")

    return GuardResult(True, text, None, None)
