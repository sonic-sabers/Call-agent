from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.domain.store import SqliteDocStore
from app.housr import agent, api
from app.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, 'STORE', SqliteDocStore('housr_calls', tmp_path / 'calls.db'))
    monkeypatch.setattr(api, 'settings', replace(api.settings, openai_api_key='server-secret',
        elevenlabs_api_key=None, livekit_api_key=None))
    agent._LOCKS.clear()
    monkeypatch.setattr(api, '_LIVE_CLIENT', None)
    return TestClient(app)


def connect_path(client):
    sid = client.post('/housr/sessions', json={'mode': 'realtime'}).json()['session_id']
    return sid, f'/housr/realtime/{sid}/connect'


def mock_live(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))


def test_direct_live_payload_and_secret_isolation(client, monkeypatch):
    import json
    from app.housr import live
    def handler(request):
        assert request.url == 'https://api.openai.com/v1/live/sessions'
        assert request.headers['authorization'] == 'Bearer server-secret'
        body = json.loads(request.content)
        assert body['transport'] == {'type': 'webrtc', 'sdp': 'v=0\r\n'}
        session = body['session']
        assert session['model'] == live.MODEL
        assert session['audio']['output']['voice'] == live.VOICE
        assert session['speech_eagerness'] == 'medium' and session['idle_timeout_s'] == 45
        backend = session['delegation']['responses']
        assert backend['model'] == live.BACKEND_MODEL and not backend['parallel_tool_calls']
        assert {t.get('name', t['type']) for t in backend['tools']} == {'web_search', 'save_requirements', 'record_opt_out', 'record_escalation', 'search_listings', 'get_distances', 'record_short_stay', 'record_complaint'}
        return httpx.Response(201, json={'session': {'id': 'live_opaque', 'secret': 'hidden'},
            'transport': {'sdp': 'answer', 'type': 'webrtc'}})
    mock_live(monkeypatch, handler)
    sid, path = connect_path(client)
    response = client.post(path, json={'sdp': 'v=0\r\n'})
    assert response.status_code == 200
    assert response.json() == {'session': {'id': 'live_opaque'}, 'transport': {'type': 'webrtc', 'sdp': 'answer'}}
    assert client.get('/housr/sessions/' + sid).json()['live_session_id'] == 'live_opaque'
    assert client.get('/housr/health').json()['realtime_ready']
    assert not api.voice_ready()


@pytest.mark.parametrize('failure', ['upstream', 'timeout', 'malformed'])
def test_live_failures_are_sanitized(client, monkeypatch, failure):
    def handler(request):
        if failure == 'timeout':
            raise httpx.ReadTimeout('server-secret', request=request)
        return httpx.Response(403 if failure == 'upstream' else 201, json={'error': 'server-secret'})
    mock_live(monkeypatch, handler)
    _, path = connect_path(client)
    result = client.post(path, json={'sdp': 'v=0\r\n'})
    assert result.status_code == (504 if failure == 'timeout' else 502)
    assert 'server-secret' not in result.text


def test_live_requires_key_valid_offer_and_realtime_session(client, monkeypatch):
    sid, path = connect_path(client)
    assert client.post(path, json={'sdp': 'bad'}).status_code == 400
    normal = client.post('/housr/sessions', json={}).json()['session_id']
    assert client.post(f'/housr/realtime/{normal}/connect', json={'sdp': 'v=0'}).status_code == 404
    monkeypatch.setattr(api, 'settings', replace(api.settings, openai_api_key=None))
    assert client.post(path, json={'sdp': 'v=0'}).status_code == 503
    assert not client.get('/housr/health').json()['realtime_ready']


def test_live_connect_retries_once_on_5xx_then_succeeds(client, monkeypatch):
    calls = []
    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503, json={'error': 'busy'})
        return httpx.Response(201, json={'session': {'id': 'live_ok'}, 'transport': {'sdp': 'answer'}})
    mock_live(monkeypatch, handler)
    _, path = connect_path(client)
    assert client.post(path, json={'sdp': 'v=0\r\n'}).status_code == 200
    assert len(calls) == 2


def test_session_locks_are_released_when_unused():
    import gc
    agent._LOCKS.clear()
    lock = agent._LOCKS.setdefault('temp-session', __import__('asyncio').Lock())
    assert 'temp-session' in agent._LOCKS
    del lock; gc.collect()
    assert 'temp-session' not in agent._LOCKS


def test_every_listing_has_seeded_hub_distances_in_live_prompt():
    import json
    from app.housr import realtime
    hubs = json.loads((agent.DATA / 'hubs.json').read_text())['items']
    assert set(hubs) == set(agent.PROPERTIES)
    assert all(any(h['type'] == 'airport' for h in v['hubs']) and any(h['type'] == 'station' for h in v['hubs'])
               for v in hubs.values())
    block = realtime.nearby_block()
    assert len(block.splitlines()) == len(agent.PROPERTIES)
    assert 'Secunderabad station' in block and 'Delhi Airport T3' in block and 'Majestic' in block
    assert 'get_distances' in realtime.INSTRUCTIONS and 'DISTANCES in km' not in realtime.INSTRUCTIONS


def test_backend_prompt_carries_the_spec_flows():
    from app.housr import realtime
    text = realtime.INSTRUCTIONS
    for needle in ('SHORT STAY', 'TRIAL / SHORT STAYS', '25% off', 'housrstays.com', '9711971157',
                   'REFUND / DEPOSIT COMPLAINT', 'customersupport@housr.in', 'WHEN ALL ARE ANSWERED',
                   'MAINTENANCE / APP', 'OUT OF SCOPE'):
        assert needle in text, needle


def test_escalation_details_are_saved_and_validated(client):
    sid, _ = connect_path(client)
    url = f'/housr/realtime/{sid}/escalation'
    assert client.post(url, json={'name': 'Asha', 'email': 'not-an-email', 'issue': 'refund'}).status_code == 422
    ok = client.post(url, json={'name': 'Asha Rao', 'email': 'asha@example.com', 'issue': 'Deposit pending'})
    assert ok.json() == {'saved': True}
    doc = client.get('/housr/sessions/' + sid).json()
    assert doc['escalation']['email'] == 'asha@example.com' and doc['escalation']['issue'] == 'Deposit pending'


def test_live_session_offers_the_escalation_tool():
    from app.housr import live
    doc = {'fields': {}}
    names = [t.get('name') or t['type'] for t in live.session_config(doc)['delegation']['responses']['tools']]
    assert 'record_escalation' in names


def test_room_types_by_city_reach_both_prompts():
    from app.housr import live, realtime
    block = realtime.room_types_block()
    assert '4 BHK (Homes South City 1)' in block and '3 BHK (Rushikonda 30)' in block
    assert 'ROOM TYPES BY CITY' in realtime.INSTRUCTIONS and 'QUALIFICATION FLOW' in live.VOICE_INSTRUCTIONS


def test_live_tools_find_listings_and_distances():
    from app.housr import live_tools
    four = live_tools.search_listings(city='Gurugram', room_type='4 BHK')
    assert four['found'] and four['listings'][0]['name'] == 'Housr Homes South City 1'
    pivot = live_tools.search_listings(city='Vizag', room_type='4 BHK')
    assert not pivot['found'] and pivot['offered_elsewhere'][0]['city'] == 'Gurugram'
    assert live_tools.search_listings(city='Agartala')['reason'] == 'city_not_covered'
    dist = live_tools.get_distances('Housr Benson', 'airport')
    assert dist['found'] and dist['distances'][0]['name'].startswith('Kempegowda') and dist['distances'][0]['km'] == 27.7
    assert live_tools.get_distances('Nowhere Place')['found'] is False


def test_tool_endpoint_runs_lookups_saves_and_rejects_unknown(client):
    sid, _ = connect_path(client)
    base = f'/housr/realtime/{sid}/tools/'
    hit = client.post(base + 'search_listings', json={'arguments': {'city': 'Hyderabad', 'area': '', 'room_type': 'Studio', 'product': ''}})
    assert hit.status_code == 200 and hit.json()['found']
    stay = client.post(base + 'record_short_stay', json={'arguments': {'city': 'Pune', 'dates': '12-14 Jan', 'guests': '2'}})
    assert stay.json()['saved'] and '9711971157' in stay.json()['next']
    complaint = client.post(base + 'record_complaint', json={'arguments': {'kind': 'refund', 'details': 'deposit pending'}})
    assert 'customersupport@housr.in' in complaint.json()['next']
    doc = client.get('/housr/sessions/' + sid).json()
    assert doc['short_stay']['dates'] == '12-14 Jan' and doc['complaints'][0]['kind'] == 'refund'
    assert client.post(base + 'bogus', json={'arguments': {}}).status_code == 404
    assert client.post(base + 'get_distances', json={'arguments': {'wrong': 'x'}}).status_code == 422


def test_search_listings_returns_every_area_including_hebbal():
    from app.housr import live_tools
    areas = {a['area'] for a in live_tools.search_listings(city='Bangalore')['all_areas']}
    assert {'Hebbal', 'Koramangala', 'HSR Layout', 'Marathahalli', 'Indiranagar', 'Domlur'} <= areas
