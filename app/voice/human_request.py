"""Match explicit whole-utterance human requests, never third-party or negated text."""
import re

HANDOFF_QUEUED = "I've sent your request and conversation details to our duty manager."
HANDOFF_FAILED = "I couldn't confirm that your request was sent. Would you like me to try again?"
_PREFIX = r"(?:(?:okay|ok|but|uh|um|please|well|yeah|yes|so|hey|thanks)[\s,.!]+)*"
_PERSON = r"(?:a |an |the )?(?:human(?: agent)?|real person|person|someone|somebody|manager|duty manager|human representative)"
_ACTION = r"(?:connect me (?:to|with)|transfer me to|put me through to) " + _PERSON
_TALK = r"(?:talk|speak) (?:to|with) " + _PERSON
_REQUEST = re.compile(
    _PREFIX + r"(?:"
    r"(?:(?:can|could|would|will) you (?:please )?)?" + _ACTION + r"|"
    r"(?:i want to|i need to|i would like to|i'd like to|let me|can i|could i|may i) " + _TALK + r"|"
    r"(?:a )?human please|(?:the )?(?:duty )?manager please"
    r")(?:[, ]+please)?[?.! ]*", re.I,
)


def is_human_request(text: str) -> bool:
    return bool(_REQUEST.fullmatch(text.strip().replace('’', "'")))
