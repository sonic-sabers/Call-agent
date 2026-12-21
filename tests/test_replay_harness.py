"""Offline checks for scripts/replay_live.py (no API calls)."""
import importlib.util
import pathlib

from app.domain.store import SqliteDocStore
from app.housr import agent

spec = importlib.util.spec_from_file_location('replay_live', pathlib.Path('scripts/replay_live.py'))
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)


def test_harness_executes_the_same_tools_the_live_call_uses(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, 'STORE', SqliteDocStore('housr_calls', tmp_path / 'r.db'))
    doc = agent.start('housr-rt-replay-unit'); doc['voice_mode'] = 'realtime'; agent.save(doc)
    saved = replay.execute_tool(doc, 'save_requirements', {'fields': {'city': 'Bangalore', 'area': ''}, 'language': 'hi'})
    assert saved['next_field'] == 'area' and saved['next_question']
    assert replay.execute_tool(doc, 'search_listings', {'city': 'Vizag', 'area': '', 'room_type': '4 BHK', 'product': ''})['offered_elsewhere']
    assert replay.execute_tool(doc, 'nope', {})['saved'] is False


def test_checks_pass_and_fail_as_intended():
    ctx = {'doc': {'fields': {'city': 'Bangalore'}}}
    assert replay.has(r'hebbal')('Hebbal में Coleman है', ctx) is True
    assert replay.has(r'hebbal')('Koramangala', ctx) != True  # noqa: E712
    assert replay.no_narration('मैं देख रही हूँ', ctx) != True  # noqa: E712
    assert replay.positive_opener('नहीं है', ctx) != True  # noqa: E712
    assert replay.distinct_areas(2)('Hebbal और HSR', ctx) is True
    assert replay.saved_field('city', 'bang')('', ctx) is True
