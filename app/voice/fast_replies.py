"""Exact standalone FAQs with truthful, fixed answers; never match mixed requests."""
import re
from app.voice.human_request import HANDOFF_QUEUED

IDENTITY_REPLY = "I'm Mehman, Polo Villas' virtual assistant. How can I help you?"
HELP_REPLY = (
    "I can help you choose a hotel, check rooms and prices, and book your stay. "
    "What would you like help with?"
)
FAST_REPLIES = (IDENTITY_REPLY, HELP_REPLY, HANDOFF_QUEUED)


def fast_reply(text: str) -> str | None:
    text = text.strip().replace('’', "'")
    if re.fullmatch(r"(?:who(?:'s| is) (?:this|speaking)|who are you|what(?:'s| is) your name)[?.!]*", text, re.I):
        return IDENTITY_REPLY
    if re.fullmatch(r"(?:what can you (?:help(?: me)? with|do(?: for me)?)|how can you help(?: me)?|what do you do)[?.!]*", text, re.I):
        return HELP_REPLY
    return None
