import asyncio
from types import SimpleNamespace
from yarl import URL
from app.session import SessionContext
from app.voice import guardrails, orchestrator, voice_config
from app.voice.stt_elevenlabs import _TurnSession
from app.voice.voice_prompt import voice_system_prompt
from services.voice_agent.worker import MehmanVoiceAgent


def test_multilingual_wire_options_keep_raw_output_and_expected_languages():
    calls=[]
    class Session:
        def ws_connect(self,url,**kwargs):calls.append(url)
    _TurnSession(Session(),multilingual=True,secondary_languages=('hi',)).ws_connect(
        'wss://example.test/stt?model_id=scribe_v3_live&language_code=en&no_verbatim=false')
    query=URL(calls[0]).query
    assert query['multilang_mode']=='true'
    assert query['language_code']=='en'
    assert query.getall('secondary_languages')==['hi']
    assert query['no_verbatim']=='false'
    assert 'numbers_format' not in query  # Batch-only, not a realtime parameter.


def test_hindi_phone_digits_and_currency_are_distinct():
    render=MehmanVoiceAgent._tts_pronunciation
    assert render('आपका नंबर ९८७६५४३२१० है।')=='आपका नंबर नौ आठ सात छह पाँच चार तीन दो एक शून्य है।'
    assert render('फोन +919876543210 है।')=='फोन नौ एक नौ आठ सात छह पाँच चार तीन दो एक शून्य है।'
    assert render('कुल INR 24,000 है, 2 लोगों के लिए 3 रात।')=='कुल चौबीस हज़ार रुपये है, 2 लोगों के लिए 3 रात।'
    assert render('कुल INR 1234567890 है।')=='कुल एक सौ तेईस करोड़ पैंतालीस लाख सड़सठ हज़ार आठ सौ नब्बे रुपये है।'
    assert 'twenty' not in render('27 दिसंबर से 29 दिसंबर तक रुकना है।')


def test_hindi_unverified_money_and_unpaid_confirmation_remain_blocked():
    ctx=SessionContext('hindi-guard')
    assert guardrails.money_figures('कुल २४,००० रुपये या INR 24,000.00')=={'24000'}
    assert guardrails.check('कुल २४,००० रुपये हैं।',ctx,voice=True).guard=='money'
    ctx.money_seen={'24000'}
    assert guardrails.check('कुल INR 24,000 हैं।',ctx,voice=True).ok
    assert guardrails.check('आठ हजार रुपये लगेंगे।',ctx,voice=True).guard=='money'
    assert guardrails.check('आपकी बुकिंग कन्फर्म हो गई है।',ctx,voice=True).guard=='confirmation'
    assert guardrails.check('आपकी बुकिंग कन्फर्म नहीं है।',ctx,voice=True).ok


def test_hindi_sentence_is_released_before_the_question():
    ready,tail=orchestrator._ready_speech_prefix('दो वयस्कों के लिए कमरा मिल सकता है। आप कब आएंगे')
    assert ready.strip()=='दो वयस्कों के लिए कमरा मिल सकता है।'
    assert tail=='आप कब आएंगे'


def test_prompt_allows_hindi_and_requires_canonical_number_fields():
    prompt=voice_system_prompt()
    assert 'Always speak English' not in prompt
    assert 'Do not switch the reply into Hindi' not in prompt
    assert 'Hindi or natural Hinglish' in prompt
    assert 'YYYY-MM-DD' in prompt and 'counts as integers' in prompt
    assert 'preserving country' in prompt and 'leading zeroes' in prompt
    assert 'Confirm ambiguous' in prompt


def test_hindi_turn_has_an_explicit_reply_language_without_editing_raw_input(monkeypatch):
    from app.voice import llm_claude
    calls=[]
    monkeypatch.setattr(llm_claude,'astream',lambda messages,tools,**kw:calls.append(messages))
    messages=[{'role':'user','content':'मेरा mobile number 9876543210 है।'}]
    orchestrator._astream(messages,[])
    assert messages==[{'role':'user','content':'मेरा mobile number 9876543210 है।'}]
    assert calls[0][-1]['role']=='system'
    assert 'Reply to this turn in Hindi' in calls[0][-1]['content']


def test_english_phone_country_code_is_not_a_quantity():
    assert MehmanVoiceAgent._tts_pronunciation('Your number is +919876543210.')=='Your number is nine one nine eight seven six five four three two one zero.'


def test_decimal_currency_is_read_as_rupees_and_paise():
    render=MehmanVoiceAgent._tts_pronunciation
    assert render('Total INR 1,250.50.')=='Total one thousand two hundred and fifty rupees and fifty paise.'
    assert render('कुल INR 1,250.50 हैं।')=='कुल एक हज़ार दो सौ पचास रुपये पचास पैसे हैं।'
    assert render('कुल INR 1,250.05 हैं।')=='कुल एक हज़ार दो सौ पचास रुपये पाँच पैसे हैं।'


def test_hinglish_budget_is_a_quantity_and_sales_phone_is_digits():
    text = MehmanVoiceAgent._tts_pronunciation('आपका budget INR 35,000 है। नंबर 9090908778 है।')
    assert 'पैंतीस हज़ार रुपये' in text
    assert 'नौ शून्य नौ शून्य नौ शून्य आठ सात सात आठ' in text
    assert '35000' not in text and '35,000' not in text
