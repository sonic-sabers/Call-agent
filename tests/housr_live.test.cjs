const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
function call(post = async () => ({saved: true})) {
  const context = vm.createContext({window: {}, crypto: require('node:crypto').webcrypto,
    Date, setTimeout, clearTimeout, setInterval, clearInterval});
  vm.runInContext(fs.readFileSync('web/housr-live.js', 'utf8'), context);
  const sent = [], statuses = [], captions = [];
  let ended = 0;
  const c = new context.window.HousrLiveCall({sessionId: 'housr-test', post,
    status: s => statuses.push(s), heard: s => captions.push(s), ended: () => ended++});
  c.channel = {readyState: 'open', send: s => sent.push(JSON.parse(s)), close() {}};
  return {c, sent, statuses, captions, ended: () => ended};
}
test('full duplex transcripts preserve fragments, spaces, timing and event deduplication', async () => {
  const posts = [];
  const {c, captions} = call(async (url, body) => { posts.push(body); return {saved: true}; });
  const input = {type: 'session.input_transcript.delta', delta: 'I need', start_ms: 1000, end_ms: 1200, event_id: 'u1'};
  await c.handle(input);
  await c.handle({type: 'session.output_transcript.delta', delta: 'Mm-hmm', start_ms: 1100, end_ms: 1300, event_id: 'a1'});
  await c.handle({...input, delta: ' Pune', start_ms: 1400, end_ms: 1600, event_id: 'u2'});
  await c.handle(input);
  assert.equal(posts.length, 3);
  assert.equal(posts[2].text, 'I need Pune');
  assert.equal(posts[0].item_id, posts[2].item_id);
  assert.equal(posts[2].created_at, c.origin + 1);
  assert.equal(captions.at(-1), 'Heard: I need Pune');
});
test('delegated tools return validated output then explicitly continue once', async () => {
  const posts = [];
  const {c, sent} = call(async (url, body) => { if (url.endsWith('/debug')) return {ok: true}; posts.push({url, body}); return {saved: true, next_field: 'area'}; });
  const event = {type: 'response.event', event_id: 'tool1', event: {type: 'response.output_item.done',
    item: {type: 'function_call', call_id: 'call1', name: 'save_requirements', arguments: '{"fields":{"city":"Pune"}}'}}};
  await c.handle(event); await c.handle(event);
  assert.equal(posts.length, 1);
  assert.equal(posts[0].url, '/housr/realtime/housr-test/requirements');
  assert.equal(sent[0].type, 'response.item.create');
  assert.equal(JSON.parse(sent[0].item.output).next_field, 'area');
  assert.equal(sent[1].type, 'response.create');
  assert.equal(sent.length, 2);
});
test('failed tools cannot report a successful save', async () => {
  const {c, sent} = call(async () => { throw new Error('offline'); });
  await c.handle({type: 'response.event', event: {type: 'response.output_item.done',
    item: {type: 'function_call', name: 'record_opt_out', call_id: 'c', arguments: '{}'}}});
  assert.equal(JSON.parse(sent[0].item.output).saved, false);
});
test('hangup immediately releases capture and drains until session.closed', async () => {
  const {c, sent, ended} = call();
  let stops = 0, closes = 0;
  c.stream = {getTracks: () => [{stop: () => stops++}]};
  c.peer = {close: () => closes++};
  await c.disconnect();
  assert.equal(sent[0].type, 'session.close');
  assert.equal(stops, 1); assert.equal(closes, 0);
  await c.handle({type: 'session.closed'});
  assert.equal(c.finalized, true); assert.equal(closes, 1); assert.equal(ended(), 1);
});

test('caller silence triggers follow-ups at 10s and 20s, then a goodbye and hangup at 30s', async () => {
  const {c, sent} = call();
  const t0 = Date.now(); let now = t0;
  const realNow = Date.now; Date.now = () => now;
  try {
    c.silenceStart = t0; c.silenceStep = 0;
    const texts = () => sent.filter(e => e.type === 'response.item.create').map(e => e.item.content[0].text);
    now = t0 + 9000; c.tickSilence(); assert.equal(texts().length, 0);
    now = t0 + 10000; c.tickSilence(); assert.equal(texts().length, 1);
    c.followupLive = false; // follow-up finished speaking
    now = t0 + 20000; c.tickSilence(); assert.equal(texts().length, 2);
    c.followupLive = false;
    now = t0 + 30000; c.tickSilence(); assert.equal(texts().length, 3);
    assert.match(texts()[2], /goodbye/);
    assert.equal(c.farewell, true);
    c.silenceStart = now; c.silenceStep = 0; c.followupLive = false; c.farewell = false; // caller speaks: reset
    now += 9000; c.tickSilence(); assert.equal(texts().length, 3);
  } finally { Date.now = realNow; c.cleanup(); }
});
test('record_escalation posts name, email and issue to the escalation endpoint', async () => {
  const posts = [];
  const {c, sent} = call(async (url, body) => { if (!url.endsWith('/debug')) posts.push({url, body}); return {saved: true}; });
  await c.handle({type: 'response.event', event_id: 'esc1', event: {type: 'response.output_item.done',
    item: {type: 'function_call', call_id: 'e1', name: 'record_escalation', arguments: '{"name":"Asha","email":"a@b.co","issue":"refund"}'}}});
  assert.equal(posts[0].url, '/housr/realtime/housr-test/escalation');
  assert.equal(posts[0].body.email, 'a@b.co');
  assert.equal(JSON.parse(sent[0].item.output).saved, true);
});

test('server tools are routed to the tools endpoint with their arguments', async () => {
  const posts = [];
  const {c, sent} = call(async (url, body) => { if (!url.endsWith('/debug')) posts.push({url, body}); return {found: true}; });
  await c.handle({type: 'response.event', event_id: 't1', event: {type: 'response.output_item.done',
    item: {type: 'function_call', call_id: 'k1', name: 'get_distances', arguments: '{"listing":"Benson","place":"airport"}'}}});
  assert.equal(posts[0].url, '/housr/realtime/housr-test/tools/get_distances');
  assert.equal(JSON.stringify(posts[0].body), JSON.stringify({arguments: {listing: 'Benson', place: 'airport'}}));
  assert.equal(JSON.parse(sent[0].item.output).found, true);
});
