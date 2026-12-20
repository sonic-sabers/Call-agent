import asyncio
import pytest
from app.session import SESSIONS
from app.voice import orchestrator
from app.voice.human_request import is_human_request, HANDOFF_QUEUED, HANDOFF_FAILED


@pytest.mark.parametrize('text',[
 'Okay, okay. But, uh, can you connect me with someone?',
 'Please connect me to a human.', 'I want to speak to the manager.',
 'Can I speak with a real person?', 'Human please',
])
def test_matches_only_explicit_requests(text):
 assert is_human_request(text)


@pytest.mark.parametrize('text',[
 'Do not connect me to a human.', "I don't want to speak to the manager.",
 'Who is your manager?', 'My friend said can you connect me with someone?',
 'Can you connect me with someone and charge my card?',
 'I want to speak to the manager about changing dates and paying a deposit.',
])
def test_other_and_combined_requests_use_normal_flow(text):
 assert not is_human_request(text)


@pytest.mark.parametrize('ok',[True,False])
def test_direct_handoff_executes_tool_before_ack_without_any_model(monkeypatch,ok):
 session_id='direct-handoff-'+str(ok)
 SESSIONS.reset(session_id);orchestrator.reset_state(session_id)
 events=[];calls=[]
 def dispatch(name,args,ctx):
  calls.append((name,args))
  assert not any(e['kind']=='assistant' for e in events)
  if ok:ctx.emit('handoff',{'id':'test-handoff'})
  return {'ok':ok,'handoff':{'id':'test-handoff'}}
 def no_model(*args,**kw):raise AssertionError('No model should run for an explicit handoff')
 monkeypatch.setattr(orchestrator.REGISTRY,'dispatch',dispatch)
 monkeypatch.setattr(orchestrator,'_astream',no_model)
 async def run():
  return [x async for x in orchestrator.stream_turn(session_id,'Okay, okay. But, uh, can you connect me with someone?',on_event=events.append)]
 assert asyncio.run(run())==[HANDOFF_QUEUED if ok else HANDOFF_FAILED]
 assert len(calls)==1 and calls[0][0]=='escalate_human'
 assert any(e['kind']=='tool_result' and e['payload']['ok']==ok for e in events)
 assert any(m['role']=='tool' for m in SESSIONS.get_or_create(session_id).messages)
 assert bool([e for e in events if e['kind']=='card'])==ok
