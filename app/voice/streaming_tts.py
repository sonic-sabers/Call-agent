"""Flush approved sentences immediately and warm ElevenLabs during the greeting."""
import asyncio
import logging
import re

from livekit.agents import tokenize
from livekit.plugins import elevenlabs

log = logging.getLogger('mehman.voice')


class _EagerSentenceStream(tokenize.SentenceStream):
    def __init__(self, delegate):
        super().__init__()
        self._delegate = delegate

    def push_text(self, text):
        self._delegate.push_text(text)
        # Upstream has already emitted a complete, validated sentence. The
        # default tokenizer otherwise waits for the next sentence as lookahead.
        if re.search(r'[.!?।]\s*$', text) and not re.search(r'\b(?:Rs|Mr|Mrs|Ms|Dr|St|No)\.$', text.strip(), re.I):
            self._delegate.flush()

    def flush(self): self._delegate.flush()
    def end_input(self): self._delegate.end_input()
    async def __anext__(self): return await self._delegate.__anext__()
    async def aclose(self):
        await self._delegate.aclose()
        self._do_close()

    @property
    def closed(self): return self._delegate.closed


class EagerSentenceTokenizer(tokenize.blingfire.SentenceTokenizer):
    def stream(self, *, language=None):
        return _EagerSentenceStream(super().stream(language=language))


class StreamingTTS(elevenlabs.TTS):
    """LiveKit 1.6's ElevenLabs TTS has a no-op prewarm; open its shared socket."""
    def prewarm(self):
        task = getattr(self, '_socket_warmup', None)
        if task is not None and not task.done():
            return

        async def warm():
            try:
                # Same connection/lock used by the installed plugin's stream().
                await asyncio.wait_for(self._current_connection(), 6)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.info('TTS socket warmup deferred: %s', type(exc).__name__)

        self._socket_warmup = asyncio.create_task(warm())

    async def aclose(self):
        task = getattr(self, '_socket_warmup', None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await super().aclose()
