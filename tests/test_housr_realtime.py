import asyncio
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app.domain.store import SqliteDocStore
from app.housr import agent, api
from app.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, 'STORE', SqliteDocStore('housr_calls', tmp_path / 'calls.db'))
    agent._LOCKS.clear()
    return TestClient(app)


def start(client):
    return client.post('/housr/sessions', json={'mode': 'realtime', 'source': 'Browser test'}).json()['session_id']


def test_trial_is_opt_in_and_direct_live_does_not_require_external_speech(client, monkeypatch):
    normal = client.post('/housr/sessions', json={}).json()
    sid = start(client)
    assert not normal['session_id'].startswith('housr-rt-') and sid.startswith('housr-rt-')
    monkeypatch.setattr(api, 'settings', replace(api.settings, elevenlabs_api_key=None))
    assert not api.voice_ready()
    assert api.voice_ready('realtime') == api.settings.openai_ready
    assert client.post('/housr/realtime/'+normal['session_id']+'/requirements',json={'fields':{'city':'Pune'}}).status_code == 404


def test_native_fields_are_scored_without_inventing_a_reply(client):
    sid = start(client)
    r = client.post(f'/housr/realtime/{sid}/requirements', json={'fields':{
        'city':'Bengaluru','area':'HSR Layout','room_type':'private room','budget':'पैंतीस हज़ार',
        'move_in_date':'This month'}, 'preferences_answered':True,'language':'hi'})
    assert r.status_code == 200
    data=r.json()
    assert data['qualified'] and data['closed'] and data['score'] == 100
    assert data['fields']['city'] == 'Bangalore' and data['fields']['budget'] == '35000'
    assert client.get(f'/housr/sessions/{sid}').json()['turns'] == []
    assert client.post(f'/housr/realtime/{sid}/requirements',json={'fields':{'score':'100'}}).status_code == 422
    changed=client.post(f'/housr/realtime/{sid}/requirements',json={'fields':{'city':'Pune'}}).json()
    assert 'area' not in changed['fields'] and not changed['qualified'] and not changed['closed']


def test_ambiguous_budget_and_unlisted_city_cannot_qualify(client):
    sid=start(client)
    r=client.post(f'/housr/realtime/{sid}/requirements',json={'fields':{'city':'Goa','budget':'forty'}}).json()
    assert r['score'] == 0 and not r['qualified'] and 'budget' in r['rejected_fields']
    assert r['fields'] == {'city':'Goa'}


def test_directory_question_does_not_select_a_city(client):
    sid = start(client)
    client.post(f'/housr/realtime/{sid}/events', json={'role':'user',
        'text':'What properties do you have in Bangalore?', 'item_id':'u', 'created_at':1})
    r = client.post(f'/housr/realtime/{sid}/requirements', json={'fields':{'city':'Bangalore'}}).json()
    assert r['fields'] == {} and r['rejected_fields'] == ['city'] and r['score'] == 0


def test_native_tool_reply_language_uses_the_actual_caller(client):
    sid = start(client)
    client.post(f'/housr/realtime/{sid}/events', json={'role':'user',
        'text':'मेरे साथ partner और dog है।', 'item_id':'u', 'created_at':1})
    r = client.post(f'/housr/realtime/{sid}/requirements', json={
        'fields':{'preferences':'Partner and dog'}, 'language':'en'}).json()
    assert r['reply_language'] == 'hi'


def test_transcripts_are_idempotent_ordered_and_track_interrupted_playback(client):
    sid=start(client)
    path=f'/housr/realtime/{sid}/events'
    assistant={'role':'assistant','text':'Which city are you looking in?','item_id':'a','created_at':2}
    user={'role':'user','text':'Who are you?','item_id':'u','created_at':1}
    assert client.post(path,json=assistant).json()['saved']
    assert client.post(path,json=user).json()['saved']
    client.post(path,json=user)
    client.post(path,json={**assistant,'text':'Which city','interrupted':True})
    doc=client.get(f'/housr/sessions/{sid}').json()
    assert [t['role'] for t in doc['turns']] == ['user','assistant']
    assert doc['turns'][-1]['content'] == 'Which city' and doc['turns'][-1]['interrupted']
    assert not doc['fields']


def test_opt_out_blocks_later_native_field_writes(client):
    sid=start(client)
    client.post(f'/housr/realtime/{sid}/opt-out')
    r=client.post(f'/housr/realtime/{sid}/requirements',json={'fields':{'city':'Pune'}}).json()
    assert r['saved'] is False
    doc=client.get(f'/housr/sessions/{sid}').json()
    assert doc['opted_out'] and not doc['fields'] and doc['score']==0


def test_native_model_uses_typed_server_vad_and_hindi_english_transcription():
    from livekit.agents.utils import http_context
    from services.voice_agent import worker
    async def check():
        async with http_context.open():
            model=worker._housr_realtime_model()
            try:
                assert model._opts.turn_detection.create_response
                assert model._opts.turn_detection.interrupt_response
                assert model._opts.input_audio_transcription.languages == ['hi','en']
                assert model._opts.modalities == ['text']  # Never play Cedar/Marin over the Indian TTS.
            finally:
                await model.aclose()
    asyncio.run(check())


def test_native_agent_has_only_housr_lead_tools():
    from services.voice_agent.worker import HousrRealtimeAgent
    async def check():
        native=HousrRealtimeAgent('housr-rt-tools')
        try:
            assert {t.id for t in native.tools} == {'save_requirements','record_opt_out'}
        finally:
            await native.aclose()
    asyncio.run(check())


def test_unspoken_placeholder_cannot_finish_optional_preferences(client):
    sid=start(client)
    r=client.post(f'/housr/realtime/{sid}/requirements',json={'fields':{
        'city':'Bangalore','area':'HSR Layout','room_type':'private room','budget':'35000',
        'preferences':'None specified yet'}}).json()
    assert 'preferences' not in r['fields'] and not r['preferences_answered']
    assert r['next_field']=='move_in_date' and 'preferences' in r['rejected_fields']


def test_save_requirements_returns_the_exact_next_flow_question(client):
    from app.housr import realtime
    sid = start(client)
    url = f'/housr/realtime/{sid}/requirements'
    out = client.post(url, json={'fields': {'city': 'Bangalore'}, 'language': 'hi'}).json()
    assert out['next_field'] == 'area' and out['next_question'] == realtime.QUESTIONS['area']['hi']
    out = client.post(url, json={'fields': {'area': 'HSR Layout'}, 'language': 'en'}).json()
    assert out['next_question'].startswith('What kind of accommodation') and 'private room' in out['next_question']
