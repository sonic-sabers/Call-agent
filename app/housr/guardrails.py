"""Validate Housr answers before they are saved or spoken."""
import re
from app.voice.guardrails import money_figures

TEAM_CONFIRM = "The Housr team will need to confirm exact pricing and availability for your chosen property."


def safe_answer(answer: str, fields: dict, language: str = "en") -> str:
    fallback = ("आपकी चुनी हुई property की सही pricing और availability Housr टीम confirm करेगी।"
                if language == "hi" else TEAM_CONFIRM)
    if re.search(
        r"\b(?:your (?:room|booking|reservation) (?:is )?(?:confirmed|booked)|i(?:'ve| have) (?:booked|reserved))\b"
        r"|\b(?:rooms?|beds?|apartments?) (?:(?:is|are|will be) (?:not )?)?(?:currently )?available\b"
        r"|\bI(?:'ve| have| just| will|'ll) (?:sent|forwarded|transferred|transfer|booked|book|connect you)\b"
        r"|(?:कमरा|कमरे|बेड|अपार्टमेंट).{0,20}उपलब्ध (?:है|हैं|होंगे)"
        r"|(?:आपकी बुकिंग|आपका कमरा).{0,30}(?:कन्फर्म|पक्का|बुक हो)", answer, re.I,
    ):
        return fallback
    # Monthly rent is never quoted by this assistant, even if a plausible
    # number appears in the directory or a model response.
    if re.search(r"(?:\brent\b|\brental\b|किराया).{0,60}(?:\d|₹|\binr\b|rupees|रुपये)", answer, re.I):
        return fallback
    amounts = money_figures(answer)
    allowed = set()
    if re.search(r"joining|onboarding|जॉइनिंग|ज्वाइनिंग", answer, re.I):
        allowed.add("1000")  # Approved one-time joining fee, never monthly rent.
    if re.search(r"budget|बजट", answer, re.I):
        raw = str(fields.get("budget", ""))
        match = re.search(r"\d[\d,]*(?:\.\d{1,2})?", raw)
        if match:
            allowed.update(money_figures("INR " + match.group()))
    if amounts - allowed:
        return fallback
    return answer
