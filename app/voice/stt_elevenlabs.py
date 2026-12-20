"""Scribe v3 semantic turns on the pinned LiveKit 1.6 streaming transport.

Only the URL parameters and new provider events are adapted. Audio framing,
raw committed transcripts, reconnects and provider errors use the installed plugin.
"""
from yarl import URL
from livekit.agents import DEFAULT_API_CONNECT_OPTIONS
from livekit.plugins import elevenlabs
from livekit.plugins.elevenlabs.stt import SpeechStream


class _TurnSession:
    def __init__(self, session, *, multilingual=False, secondary_languages=()):
        self.session = session
        self.multilingual = multilingual
        self.secondary_languages = secondary_languages

    def ws_connect(self, url, **kwargs):
        url = URL(url).update_query(
            commit_strategy='turn_prediction',
            end_of_turn_threshold='0.75', eager_end_of_turn_threshold='0.5',
        )
        if self.multilingual:
            url = url.update_query(multilang_mode='true')
            # Repeated query values are the realtime API's language-list format.
            if self.secondary_languages:
                url = url.update_query(secondary_languages=list(self.secondary_languages))
        return self.session.ws_connect(str(url), **kwargs)

    def __getattr__(self, name): return getattr(self.session, name)


class _SemanticStream(SpeechStream):
    def __init__(self, *, on_preflight, on_resumed, **kwargs):
        self._on_preflight = on_preflight
        self._on_resumed = on_resumed
        super().__init__(**kwargs)

    def _process_stream_event(self, data):
        kind, text = data.get('message_type'), data.get('text', '')
        if kind == 'eager_end_of_turn':
            if text.strip() and self._on_preflight:
                self._on_preflight(text)
            return
        if kind == 'turn_resumed':
            if self._on_resumed: self._on_resumed()
            return
        return super()._process_stream_event(data)


class ScribeLiveSTT(elevenlabs.STT):
    def __init__(self, *, model='scribe_v3_live', semantic_turns=False,
                 multilingual=False, secondary_languages=(),
                 on_preflight=None, on_resumed=None, **kwargs):
        if model not in {'scribe_v3_live', 'scribe_v2_realtime'}:
            raise ValueError(f'A streaming Scribe model is required, got {model!r}')
        if semantic_turns and model != 'scribe_v3_live':
            raise ValueError('Semantic turns require scribe_v3_live')
        if multilingual and (model != 'scribe_v3_live' or not semantic_turns):
            raise ValueError('Multilingual mode requires the v3 semantic streaming transport')
        # 1.6 gates streaming on the older model name; the wire is compatible.
        super().__init__(model='scribe_v2_realtime', **kwargs)
        self._opts.model_id = model
        self._semantic_turns = semantic_turns
        self._multilingual = multilingual
        self._secondary_languages = tuple(secondary_languages)
        self._on_preflight, self._on_resumed = on_preflight, on_resumed

    def stream(self, *, language=None, conn_options=DEFAULT_API_CONNECT_OPTIONS):
        if not self._semantic_turns:
            return super().stream(conn_options=conn_options, **({'language': language} if language else {}))
        stream = _SemanticStream(
            stt=self, opts=self._opts, conn_options=conn_options,
            language=language or self._opts.language_code,
            http_session=_TurnSession(self._ensure_session(), multilingual=self._multilingual,
                                      secondary_languages=self._secondary_languages),
            on_preflight=self._on_preflight, on_resumed=self._on_resumed,
        )
        self._streams.add(stream)
        return stream
