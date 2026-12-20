"""Housr qualification stays durable and isolated from Polo bookings."""
import asyncio

import pytest
from fastapi.testclient import TestClient

from app.domain.store import SqliteDocStore
from app.housr import agent
from app.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "STORE", SqliteDocStore("housr_calls", tmp_path / "calls.db"))
    agent._LOCKS.clear()
    return TestClient(app)


def test_voice_health_requires_the_housr_transcription_key(client, monkeypatch):
    from dataclasses import replace
    from app.housr import api
    monkeypatch.setattr(api, 'settings', replace(api.settings, openai_api_key=None))
    assert not client.get('/housr/health').json()['voice_ready']


def test_hindi_reaches_the_model_as_readable_text(client, monkeypatch):
    text='मेरा बजट पैंतीस हजार रुपये है। इसी महीने मूव इन करना है।'
    async def model(messages, schemas, **kwargs):
        assert text in messages[-1]['content']
        assert '\\u092e' not in messages[-1]['content']
        return {'text':'','tool_calls':[{'name':'record_housr_understanding','arguments':{
            'intent':'housing','fields':{'budget':'35000','move_in_date':'this month'},'language':'hi'}}]}
    monkeypatch.setattr(agent.brain,'acomplete',model)
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    r=client.post('/housr/turn',json={'session_id':sid,'message':text,'voice':True}).json()
    assert r['lead']['fields']['move_in_date']=='this month'


def test_unknown_slots_do_not_trigger_a_false_budget_acknowledgement(client, monkeypatch):
    async def model(*args, **kwargs):
        return {'text':'','tool_calls':[{'name':'record_housr_understanding','arguments':{
            'intent':'housing','fields':{key: 'Pune' if key=='city' else '' for key in agent.FIELDS}}}]}
    monkeypatch.setattr(agent.brain,'acomplete',model)
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    r=client.post('/housr/turn',json={'session_id':sid,'message':'Need a place in Pune please','voice':True}).json()
    assert 'budget' not in r['reply'].lower()
    assert r['lead']['fields']=={'city':'Pune'}


def mock_parse(monkeypatch, **values):
    async def parse(doc, text):
        return agent.Understanding(**values)
    monkeypatch.setattr(agent, "understand", parse)


def test_continuation_cancels_stale_model_work_without_losing_requirements(client, monkeypatch):
    async def check():
        started = asyncio.Event()
        async def parse(doc, text):
            if text == 'I need a private room in Pune.':
                started.set()
                await asyncio.Event().wait()
            return agent.Understanding(intent='housing', fields={'city':'Pune','room_type':'Private room','budget':'35000'})
        monkeypatch.setattr(agent, 'understand', parse)
        sid = agent.start('housr-continuation')['session_id']
        old = asyncio.create_task(agent.turn(sid, 'I need a private room in Pune.', voice=True))
        await started.wait()
        new = await asyncio.wait_for(agent.turn(sid, 'I need a private room in Pune. My budget is 35000.', voice=True), 1)
        assert (await old)['superseded']
        assert new['lead']['fields']['room_type'] == 'Private room'
        assert new['lead']['fields']['budget'] == '35000'
        assert len([t for t in new['lead']['turns'] if t['role']=='assistant']) == 1
        assert sid not in agent._ACTIVE
    asyncio.run(check())


def test_complete_partial_and_no_repeat(client, monkeypatch):
    session = client.post("/housr/sessions", json={"line":"01141168582", "source":"Google Ads"}).json()
    sid = session["session_id"]
    mock_parse(monkeypatch, intent="housing", fields={"city":"Bangalore", "area":"HSR"})
    response = client.post("/housr/turn", json={"session_id":sid,"message":"Need a place in HSR, Bangalore"}).json()
    assert response["lead"]["score"] == 40
    assert response["reply"] == agent.FLOW["questions"]["q3"]
    mock_parse(monkeypatch, intent="housing", fields={"room_type":"Private room", "budget":"35000", "move_in_date":"This month"}, preferences_answered=True)
    response = client.post("/housr/turn", json={"session_id":sid,"message":"Private room, 35000 this month, no preference"}).json()
    assert response["lead"]["qualified"]
    assert response["reply"] == agent.FLOW["lead_complete"]
    mock_parse(monkeypatch, intent="acknowledgment")
    response = client.post("/housr/turn", json={"session_id":sid,"message":"thanks"}).json()
    assert "?" not in response["reply"]
    assert client.get("/housr/api/leads?city=Pune").json()["count"] == 0
    docs = client.get("/housr/api/leads?city=Bangalore&source=Google%20Ads").json()["leads"]
    assert len(docs) == 1 and docs[0]["line"]["virtual_number"] == "011-411-68582"
    assert len(docs[0]["turns"]) == 6


@pytest.mark.parametrize("intent", ["refund", "maintenance", "short_stay", "human", "opt_out"])
def test_support_is_not_qualified(client, monkeypatch, intent):
    sid = client.post("/housr/sessions", json={}).json()["session_id"]
    mock_parse(monkeypatch, intent=intent, fields={"city":"Pune"})
    response = client.post("/housr/turn", json={"session_id":sid,"message":"Support request"}).json()
    assert response["lead"]["score"] == 0
    assert not response["lead"]["qualified"]
    if intent == "refund":
        assert "customersupport@housr.in" in response["reply"]
        assert "budget" not in response["reply"]


def test_unknown_city_and_opt_out_cannot_qualify(client, monkeypatch):
    sid = client.post("/housr/sessions", json={}).json()["session_id"]
    mock_parse(monkeypatch, intent="housing", fields=dict(zip(agent.FIELDS, ["Delhi","Area","Room","30000","Soon","None"])))
    response = client.post("/housr/turn", json={"session_id":sid,"message":"Delhi"}).json()
    assert not response["lead"]["qualified"]
    assert "Gurugram" in response["reply"] and "Would Gurugram work" in response["reply"]
    mock_parse(monkeypatch, intent="opt_out")
    response = client.post("/housr/turn", json={"session_id":sid,"message":"stop calling"}).json()
    assert response["lead"]["opted_out"]


def test_failure_keeps_partial_turn_and_missing_sessions_rejected(client, monkeypatch):
    sid = client.post("/housr/sessions", json={}).json()["session_id"]
    async def fail(doc,text):
        raise RuntimeError("private provider error")
    monkeypatch.setattr(agent, "understand", fail)
    result = client.post("/housr/turn", json={"session_id":sid,"message":"Hello"}).json()
    assert not result["ok"]
    assert "private" not in result["reply"]
    assert agent.STORE.get(sid)["turns"][0]["content"] == "Hello"
    assert client.post("/housr/turn", json={"session_id":"polo", "message":"hello"}).status_code == 422
    assert client.get("/housr/token?session_id=housr-missing").status_code == 404


def test_hinglish_voice_asks_one_localized_missing_question(client, monkeypatch):
    sid = client.post("/housr/sessions", json={}).json()["session_id"]
    mock_parse(monkeypatch, intent="housing", language="hi", fields={"city":"Gurugram", "area":"Cyber City"})
    response = client.post("/housr/turn", json={"session_id":sid,"message":"Gurgaon mein Cyber City", "voice":True}).json()
    assert response["reply"].count("?") == 1
    assert "private room" in response["reply"]
    assert "आपको" in response["reply"]
    assert "/" not in response["reply"]


def test_ambiguous_budget_is_not_recorded(client, monkeypatch):
    sid = client.post("/housr/sessions", json={}).json()["session_id"]
    mock_parse(monkeypatch, intent="housing", clarification="Do you mean forty thousand rupees per month?")
    response = client.post("/housr/turn", json={"session_id":sid,"message":"forty"}).json()
    assert "budget" not in response["lead"]["fields"]
    assert response["reply"] == "Do you mean forty thousand rupees per month?"


def test_budget_recall_is_exact_and_does_not_restart_qualification(client, monkeypatch):
    sid = client.post("/housr/sessions", json={}).json()["session_id"]
    doc = agent.STORE.get(sid)
    doc.update({"intent":"housing", "language":"hi", "closed":True})
    doc["fields"] = {"city":"Gurugram", "budget":"35,000"}
    agent.save(doc)
    async def should_not_call_model(doc,text):
        raise AssertionError("Known budget should not need another model call")
    monkeypatch.setattr(agent,"understand",should_not_call_model)
    result = client.post("/housr/turn", json={"session_id":sid,"message":"मेरा budget कितना नोट किया है?", "voice":True}).json()
    assert result["reply"] == "आपका बताया हुआ monthly budget INR 35,000 है।"
    assert result["lead"]["fields"]["budget"] == "35,000"
    assert result["ok"]


def test_model_cannot_add_qualification_questions_or_sales_claims(client, monkeypatch):
    sid = client.post("/housr/sessions", json={}).json()["session_id"]
    mock_parse(monkeypatch, intent="housing", fields={"city":"Pune"}, answer="A room is available. What is your budget?")
    result = client.post("/housr/turn", json={"session_id":sid,"message":"I need a place in Pune", "voice":True}).json()
    assert result["reply"].count("?") == 1
    assert "available" not in result["reply"]
    assert "locality" in result["reply"]


def test_exact_budget_and_move_in_answers_skip_model():
    doc={"intent":"housing", "closed":False, "language":"hi", "pending_field":"budget"}
    assert agent.quick_understanding(doc,"35k").fields == {"budget":"35000"}
    assert agent.quick_understanding(doc,"forty") is None
    assert agent.quick_understanding(doc,"Are meals included?") is None
    doc["pending_field"]="move_in_date"
    result=agent.quick_understanding(doc,"इसी महीने।")
    assert result.fields == {"move_in_date":"This month"}
    assert result.language == "hi"


def test_factual_answer_is_not_discarded_when_intent_is_mislabelled_greeting(client, monkeypatch):
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    mock_parse(monkeypatch,intent='greeting',answer='Coliving includes meals. Homes have their own kitchens.')
    result=client.post('/housr/turn',json={'session_id':sid,'message':'What is the difference between Coliving and Hauser Homes?','voice':True}).json()
    assert 'Coliving includes meals' in result['reply']
    assert 'Welcome' not in result['reply']
    assert result['lead']['intent']=='support'


def test_voice_greeting_does_not_restart_the_introduction(client, monkeypatch):
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    mock_parse(monkeypatch,intent='greeting',language='hi')
    result=client.post('/housr/turn',json={'session_id':sid,'message':'हाँ, hello','voice':True}).json()
    assert 'Welcome' not in result['reply']
    assert 'मदद' in result['reply']


def test_clear_routine_requirements_bypass_model_and_keep_other_details(client, monkeypatch):
    async def no_model(*args, **kwargs):
        raise AssertionError('This clear answer must not need a model request')
    monkeypatch.setattr(agent.brain, 'acomplete', no_model)
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    for message, expected in [
        ('I need a private room in Bangalore', 'area'),
        ('H S R Layout', 'budget'),
        ('My budget is 35k per month', 'move_in_date'),
        ('This month', 'preferences'),
        ('No other preferences', None),
    ]:
        result=client.post('/housr/turn',json={'session_id':sid,'message':message,'voice':True}).json()
        assert result['ok']
        if expected:
            assert result['lead']['pending_field']==expected
    assert result['lead']['qualified']
    assert result['lead']['fields']['area']=='HSR Layout'
    assert result['lead']['fields']['budget']=='35000'
    assert result['lead']['closed']


def test_actual_hindi_phrases_take_fast_path_without_guessing_a_room(client, monkeypatch):
    async def no_model(*args,**kwargs):
        raise AssertionError('Clear identity/budget/date/acknowledgement must not call model')
    monkeypatch.setattr(agent.brain,'acomplete',no_model)
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    identity=client.post('/housr/turn',json={'session_id':sid,'message':'Hi, तुम कौन हो?','voice':True}).json()
    assert 'AI assistant' in identity['reply']
    doc=agent.STORE.get(sid)
    doc.update({'intent':'housing','fields':{'city':'Bangalore','area':'Koramangala'},'pending_field':'budget'})
    agent.save(doc)
    budget=client.post('/housr/turn',json={'session_id':sid,'message':'लगभग 5,000.','voice':True}).json()
    assert budget['lead']['fields']['budget']=='लगभग 5000'
    timing=client.post('/housr/turn',json={'session_id':sid,'message':'अ, अगले हफ्ते।','voice':True}).json()
    assert timing['lead']['fields']['move_in_date']=='Next week'
    ack=client.post('/housr/turn',json={'session_id':sid,'message':'हम्म।','voice':True}).json()
    assert 'room_type' not in ack['lead']['fields']
    assert not ack['lead']['qualified']


def test_offered_options_cannot_be_recorded_as_the_callers_room_choice(client, monkeypatch):
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    mock_parse(monkeypatch,intent='housing',fields={'room_type':'private room, twin sharing या apartment'})
    result=client.post('/housr/turn',json={'session_id':sid,'message':'अ, अगले हफ्ते।','voice':True}).json()
    assert 'room_type' not in result['lead']['fields']


def test_hindi_paintis_budget_cannot_be_saved_as_pachis(client, monkeypatch):
    async def model(*args, **kwargs):
        return {'text':'','tool_calls':[{'name':'record_housr_understanding','arguments':{
            'intent':'housing','fields':{'budget':'25000'},'language':'hi'}}]}
    monkeypatch.setattr(agent.brain,'acomplete',model)
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    r=client.post('/housr/turn',json={'session_id':sid,'message':'मेरा budget पैंतीस हज़ार रुपये है।','voice':True}).json()
    assert r['lead']['fields']['budget']=='35000'


@pytest.mark.parametrize('phrase', [
    'Hi, who is this?', 'Hi, कौन हो तुम?', 'Who is this?', "Who's this?", 'Who are you?',
    'Who am I speaking to?', 'What is your name?', 'कौन बोल रहा है?', 'Hi, तुम कौन हो?',
])
def test_identity_questions_answer_identity_without_model_or_generic_greeting(client, monkeypatch, phrase):
    async def no_model(*args,**kwargs):
        raise AssertionError('Identity must be answered directly')
    monkeypatch.setattr(agent.brain,'acomplete',no_model)
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    for index, message in enumerate([phrase, phrase]):
        result=client.post('/housr/turn',json={'session_id':sid,'message':message,'voice':True}).json()
        assert result['ok']
        assert 'Housr' in result['reply'] and 'AI assistant' in result['reply']
        assert result['reply'].count('?') == (1 if index == 0 else 0)
        assert 'What would you like to know' not in result['reply']


def test_generic_classifier_reply_gets_honest_clarification_without_another_model_call(client, monkeypatch):
    calls=[]
    async def model(messages,schemas,**kwargs):
        calls.append(messages)
        if schemas:
            return {'text':'','tool_calls':[{'name':'record_housr_understanding','arguments':{
                'intent':'greeting','fields':{},'answer':'How can I help you today?','language':'en',
            }}]}
        return {'text':"You're speaking with Housr's AI assistant. I help with Housr enquiries.",'tool_calls':[]}
    monkeypatch.setattr(agent.brain,'acomplete',model)
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    result=client.post('/housr/turn',json={'session_id':sid,'message':"Tell me who I've reached.",'voice':True}).json()
    assert 'rephrase' in result['reply']
    assert 'How can I help' not in result['reply']
    assert len(calls)==1


@pytest.mark.parametrize('answer',[
    'Your booking is confirmed.',
    'Rooms are available now.',
    'The monthly rent is INR 20000.',
    'Rent is twenty thousand rupees.',
    'I have transferred your call to sales.',
])
def test_support_answer_guard_blocks_unverified_business_claims(answer):
    from app.housr.guardrails import safe_answer, TEAM_CONFIRM
    assert safe_answer(answer,{})==TEAM_CONFIRM


def test_support_guard_allows_approved_fee_and_the_callers_own_budget():
    from app.housr.guardrails import safe_answer
    fee='There is a one-time joining fee of INR 1000 per person.'
    budget='Your stated budget is INR 35000.'
    assert safe_answer(fee,{})==fee
    assert safe_answer(budget,{'budget':'35000'})==budget


@pytest.mark.parametrize('clarify', [False, True])
def test_new_caller_budget_is_not_mistaken_for_an_invented_rent_quote(client, monkeypatch, clarify):
    mock_parse(monkeypatch, intent='support', fields={'budget':'35000'},
               answer='' if clarify else 'Your stated budget is INR 35000.',
               clarification='Did you mean a budget of INR 35000?' if clarify else '')
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    r=client.post('/housr/turn',json={'session_id':sid,'message':'My budget is 35000','voice':True}).json()
    assert '35000' in r['reply'] and 'availability' not in r['reply']
    if clarify:
        assert 'budget' not in r['lead']['fields']


def test_substantive_input_is_not_discarded_just_because_question_words_are_missed(client, monkeypatch):
    calls=[]
    async def model(messages,schemas,**kwargs):
        calls.append(messages)
        if schemas:
            return {'text':'','tool_calls':[{'name':'record_housr_understanding','arguments':{
                'intent':'greeting','fields':{},'answer':'','language':'hi',
            }}]}
        return {'text':'मैं Housr की AI assistant हूँ।','tool_calls':[]}
    monkeypatch.setattr(agent.brain,'acomplete',model)
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    result=client.post('/housr/turn',json={'session_id':sid,'message':'हू इज़ दिस','voice':True}).json()
    assert 'क्या पूछना' in result['reply']
    assert len(calls)==1


def test_voice_support_answer_does_not_turn_into_a_long_monologue(client, monkeypatch):
    async def model(messages, schemas, **kwargs):
        return {'text':'','tool_calls':[{'name':'record_housr_understanding','arguments':{
            'intent':'support','fields':{},'language':'hi',
            'answer':'Coliving में private rooms हैं। Homes में apartments हैं। अपनी kitchen Homes में मिलती है। यह चौथा वाक्य हटना चाहिए।',
        }}]}
    monkeypatch.setattr(agent.brain,'acomplete',model)
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    result=client.post('/housr/turn',json={'session_id':sid,'message':'किस तरह के रहने के options हैं?','voice':True}).json()
    assert result['reply']=='Coliving में private rooms हैं। Homes में apartments हैं। अपनी kitchen Homes में मिलती है।'


def test_uncertain_locality_is_not_saved_while_asking_the_caller_to_confirm(client, monkeypatch):
    mock_parse(monkeypatch, intent='housing', fields={'area':'Accoramangala','budget':'5000'},
               clarification='Did you mean Koramangala, or a different area?')
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    result=client.post('/housr/turn',json={'session_id':sid,'message':'Accoramangala, budget 5000','voice':True}).json()
    assert 'area' not in result['lead']['fields']
    assert result['lead']['fields']['budget']=='5000'
    assert 'Koramangala' in result['reply']


@pytest.mark.parametrize('text,budget', [('लगभग बीस हज़ार।','लगभग 20000'),('पैंतीस हजार रुपये।','35000')])
def test_clear_hindi_budget_needs_no_model(text, budget):
    result = agent.quick_understanding({'intent':'housing','fields':{},'pending_field':'budget','language':'hi'}, text)
    assert result.fields == {'budget':budget}


@pytest.mark.parametrize('text', ['बीस हज़ार से तीस हज़ार','बीस हज़ार नहीं','बीस हज़ार में क्या मिलेगा?'])
def test_budget_question_range_and_negation_still_need_reasoning(text):
    assert agent.quick_understanding({'intent':'housing','fields':{},'pending_field':'budget','language':'hi'},text) is None


def test_explicit_move_in_and_language_switch_need_no_model():
    result = agent.quick_understanding({'intent':'housing','fields':{},'pending_field':'move_in_date','language':'hi'},
        'I want to move in this month and please reply in English.')
    assert result.language == 'en'
    assert result.fields == {'move_in_date':'This month'}


def test_prompt_warmup_is_single_flight_and_contains_no_caller_data(monkeypatch):
    calls = []
    async def model(messages, tools, **kwargs):
        calls.append((messages,tools,kwargs))
        await asyncio.sleep(.01)
        return {'usage':{}}
    monkeypatch.setattr(agent.brain,'acomplete',model)
    monkeypatch.setattr(agent,'_PROMPT_WARM_UNTIL',0)
    monkeypatch.setattr(agent,'_PROMPT_WARM_LOCK',asyncio.Lock())
    async def check():
        await asyncio.gather(*(agent.warm_prompt() for _ in range(5)))
        await agent.warm_prompt()
    asyncio.run(check())
    assert len(calls)==1
    assert calls[0][0][-1]['content'].startswith('No caller yet.')
    assert 128 <= calls[0][2]['max_tokens'] <= 256  # A valid bounded tool result, not a one-token 400.
    assert calls[0][1] is agent.TOOLS


@pytest.mark.parametrize('language,answer,follow_up', [
    ('hi','Housr की properties Bangalore, Gurugram, Hyderabad, Pune और Vizag में हैं।','आप किस शहर में देख रहे हैं?'),
    ('en','Housr has properties in five cities.','Which city are you looking in?'),
])
def test_support_answer_keeps_one_relevant_follow_up(client,monkeypatch,language,answer,follow_up):
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    mock_parse(monkeypatch,intent='support',language=language,answer=answer,follow_up=follow_up)
    result=client.post('/housr/turn',json={'session_id':sid,'message':'Where are your properties?','voice':True}).json()
    assert result['reply']==answer+' '+follow_up
    assert result['lead']['last_question']==result['reply']
    assert result['lead']['fields']=={}


def test_side_question_during_qualification_has_no_duplicate_follow_up(client,monkeypatch):
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    mock_parse(monkeypatch,intent='housing',fields={'city':'Bangalore'})
    client.post('/housr/turn',json={'session_id':sid,'message':'I need a place in Bangalore','voice':True})
    mock_parse(monkeypatch,intent='support',answer='Coliving includes meals.',follow_up='Which city are you looking in?')
    result=client.post('/housr/turn',json={'session_id':sid,'message':'Are meals included?','voice':True}).json()
    assert result['reply'].count('?')==1
    assert 'Which city' not in result['reply']
    assert 'area' in result['reply'].lower() or 'locality' in result['reply'].lower()


@pytest.mark.parametrize('follow_up',['Rooms are available now. Would you like one?', 'What city? What budget?'])
def test_unsafe_or_multiple_followups_are_not_spoken(client,monkeypatch,follow_up):
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    mock_parse(monkeypatch,intent='support',answer='Housr offers managed living.',follow_up=follow_up)
    result=client.post('/housr/turn',json={'session_id':sid,'message':'What is Housr?','voice':True}).json()
    assert result['reply']=='Housr offers managed living.'


@pytest.mark.parametrize('text,city',[
    ('Where are your properties?',None), ('Okay, and कहा कहा पर properties हैं?',None),
    ('बैंगलोर में कहाँ कहाँ पे?','Bangalore'), ('Where are properties in BLR?','Bangalore'),
    ('Gurgaon mein property hai kya?','Gurugram'), ('दिल्ली में कोई property है क्या?','Delhi'),
    ('Do you have any properties in Delhi?','Delhi'),
])
def test_grounded_location_answers_are_fast_and_have_a_follow_up(text,city):
    result=agent.quick_understanding({'intent':'support','fields':{},'language':'en'},text)
    assert result.intent=='support'
    assert result.answer==agent.location_reply(city,result.language)[0]
    assert result.follow_up.endswith('?')
    assert result.fields=={}  # Asking about a city does not select it for the caller.


@pytest.mark.parametrize('text',[
    'Where are your properties in Mumbai?', 'Where is my deposit for the property?',
    'Where are properties in Bangalore and Gurgaon?',
    'I have a dog. What is the difference between Coliving and Homes for me?',
])
def test_complex_property_questions_go_to_reasoning(text):
    assert agent.quick_understanding({'intent':'support','fields':{},'language':'en'},text) is None


def test_named_property_context_uses_public_listing_facts_only():
    details=agent.property_details({'turns':[]},'Does Benson have a kitchen?')
    assert len(details)==1
    assert details[0]['name']=='Housr Benson'
    assert details[0]['room_types']==['1 BHK']
    assert details[0]['product']=='Housr Homes'
    assert details[0]['address']['city']=='Bangalore'
    assert set(details[0])=={'name','product','locality','address','room_types','source','nearby'}
    assert agent.property_details({'turns':[]},'What about an invented Moon Palace property?')==[]
    assert agent.property_details({'turns':[{'role':'user','content':'Tell me about Housr Benson'}]},'Where is it?')==details


def test_housing_question_is_answered_while_requirements_are_saved(client,monkeypatch):
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    mock_parse(monkeypatch,intent='housing',fields={'city':'Bangalore','preferences':'Pet-friendly; own cooking'},
        answer='Housr Homes suits pets and cooking because it allows pets and has a kitchen.')
    r=client.post('/housr/turn',json={'session_id':sid,'message':'I have a dog and cook at home. Which property type suits me in BLR?','voice':True}).json()
    assert 'allows pets' in r['reply'] and 'kitchen' in r['reply']
    assert r['reply'].count('?')==1
    assert r['lead']['fields']['preferences']=='Pet-friendly; own cooking'
    assert r['lead']['city']=='Bangalore'


def test_listed_layout_is_not_dropped_for_compact_bhk_spelling(client,monkeypatch):
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    mock_parse(monkeypatch,intent='housing',fields={'city':'Bangalore','room_type':'1 BHK'})
    r=client.post('/housr/turn',json={'session_id':sid,'message':'I want 1BHK in Bangalore','voice':True}).json()
    assert r['lead']['fields']['room_type']=='1 BHK'


def test_voice_keeps_the_recommendation_and_important_tradeoff(client,monkeypatch):
    async def model(*args,**kwargs):
        return {'text':'','tool_calls':[{'name':'record_housr_understanding','arguments':{
            'intent':'support','fields':{},'language':'en',
            'answer':'Coliving does not allow pets. Homes suits pets and cooking. Meals are not included by default in Homes. An unnecessary fourth sentence.'}}]}
    monkeypatch.setattr(agent.brain,'acomplete',model)
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    r=client.post('/housr/turn',json={'session_id':sid,'message':'I have a dog and need to cook, but what about included meals?','voice':True}).json()
    assert 'Meals are not included by default' in r['reply']
    assert 'fourth sentence' not in r['reply']


def test_housr_readiness_is_independent_of_polos_claude_key(client,monkeypatch):
    from dataclasses import replace
    from app.housr import api
    monkeypatch.setattr(api,'settings',replace(api.settings,anthropic_api_key=None,
        openai_api_key='test',elevenlabs_api_key='test',livekit_url='wss://example.invalid',
        livekit_api_key='test',livekit_api_secret='test'))
    health=client.get('/housr/health').json()
    assert health['voice_ready'] and health['brain_ready']
    assert health['brain_model']==agent.brain.MODEL


def test_imperative_recommendation_keeps_the_answer_and_follow_up(client,monkeypatch):
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    mock_parse(monkeypatch,intent='housing',fields={'city':'Bangalore','preferences':'Pets; own cooking'},
        answer='Your dog gets a vote too! Homes fits pets and cooking because it has a kitchen.')
    r=client.post('/housr/turn',json={'session_id':sid,'message':'Give me a light-hearted suggestion for a pet-friendly place with my own kitchen in BLR.','voice':True}).json()
    assert 'Your dog gets a vote' in r['reply'] and 'kitchen' in r['reply']
    assert r['reply'].count('?')==1


def test_conflicting_requirements_get_relevant_question_before_qualification(client,monkeypatch):
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    mock_parse(monkeypatch,intent='housing',fields={'city':'Hyderabad','preferences':'Pet-friendly'},
        answer='Only Coliving is listed in Hyderabad, where pets are not allowed.',
        follow_up='Would Gurugram or Bangalore work for you?')
    r=client.post('/housr/turn',json={'session_id':sid,'message':'Do you have Homes in Hyderabad for my dog?','voice':True}).json()
    assert r['reply'].endswith('Would Gurugram or Bangalore work for you?')
    assert r['reply'].count('?')==1 and r['lead']['pending_field'] is None
    assert r['lead']['city']=='Hyderabad'  # No city change without caller agreement.


def test_yes_to_city_confirmation_does_not_select_an_unasked_room_type(client,monkeypatch):
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    doc=agent.STORE.get(sid)
    doc['last_question']='The listing has a private room. Would Bangalore work for you?'
    agent.save(doc)
    mock_parse(monkeypatch,intent='housing',fields={'city':'Bangalore','room_type':'Private room'})
    r=client.post('/housr/turn',json={'session_id':sid,'message':'Yes','voice':True}).json()
    assert r['lead']['city']=='Bangalore'
    assert 'room_type' not in r['lead']['fields']


def test_yes_after_a_follow_up_reaches_reasoning_instead_of_being_ignored():
    assert agent.quick_understanding({'intent':'support','fields':{},'last_question':'NCR options are in Gurugram. क्या Gurugram आपके लिए ठीक रहेगा?'},'हाँ') is None


def test_are_you_there_is_answered_without_claiming_bad_hearing(client,monkeypatch):
    async def no_model(*args,**kwargs): raise AssertionError('Presence check is not a knowledge question')
    monkeypatch.setattr(agent.brain,'acomplete',no_model)
    sid=client.post('/housr/sessions',json={}).json()['session_id']
    r=client.post('/housr/turn',json={'session_id':sid,'message':'Hello are you there?','voice':True}).json()
    assert r['ok'] and "I'm here" in r['reply'] and 'rephrase' not in r['reply']


def test_relevant_directory_retains_city_corrections_and_cross_city_comparisons():
    doc = {'fields': {'city': 'Bangalore'}, 'turns': []}
    matches = agent.relevant_catalog(doc, 'Compare Homes in Gurgaon and Bangalore')
    assert {p['city'] for p in matches} == {'Bangalore', 'Gurugram'}
    assert matches == [p for city in agent.CITIES if city in {'Bangalore', 'Gurugram'} for p in agent.CATALOG_BY_CITY[city]]
    assert not agent.relevant_catalog({'fields': {}, 'turns': []}, 'Do you have properties in Delhi?')
    named = agent.relevant_catalog({'fields': {}, 'turns': []}, 'Tell me about Housr Benson')
    assert named and all(p['city'] == 'Bangalore' for p in named)


def test_exact_policy_faq_uses_approved_answer_but_compound_needs_use_reasoning():
    doc = {'fields': {}, 'intent': 'support', 'language': 'en'}
    result = agent.quick_understanding(doc, 'Can I cook in Houser homes and do I get meals included too?')
    assert result and result.answer == agent.FAQ_ANSWERS['cooking']['en']
    assert result.follow_up == agent.FAQ_FOLLOWUPS['en'][0]
    assert not result.fields
    context = {**doc, 'turns': [{'role': 'user', 'content': 'What properties do you have in Bangalore?'}]}
    contextual = agent.quick_understanding(context, 'Can I cook in Housr Homes, and do I get meals included too?')
    assert contextual.follow_up == agent.FAQ_FOLLOWUPS['en'][1] and not contextual.fields
    assert agent.quick_understanding(doc, 'Can I cook in Housr Homes, and do I get meals included too? My budget is 35000.') is None
    hindi = agent.quick_understanding(doc, 'क्या Housr Homes में pets allowed हैं।')
    assert hindi and hindi.language == 'hi' and hindi.answer == agent.FAQ_ANSWERS['pets']['hi']
    conflict = {**doc, 'fields': {'city': 'Pune', 'preferences': 'with a dog'}}
    assert agent.quick_understanding(conflict, 'Are pets allowed in Housr Homes?') is None


def test_every_property_has_airport_and_transit_data():
    from app.housr import agent
    assert set(agent.NEARBY) == set(agent.PROPERTIES)
    for key, info in agent.NEARBY.items():
        assert info["airport"] and info["airport"]["km"] > 0, key
        assert info["metro"] or info["railway"], key
    line = agent.NEARBY_DIRECTORY["Housr Phase 1"]
    assert "Indira Gandhi International Airport" in line
