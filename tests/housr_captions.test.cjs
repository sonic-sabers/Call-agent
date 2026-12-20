const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

function captions(search = '') {
  const elements = new Map();
  const document = { getElementById(id) {
    if (!elements.has(id)) elements.set(id, { textContent: '', value: '', disabled: false });
    return elements.get(id);
  }};
  let socket;
  const context = vm.createContext({
    document, location: { protocol: 'http:', host: 'localhost:8001', search },
    navigator: { mediaDevices: { enumerateDevices: () => new Promise(() => {}) } },
    fetch: () => new Promise(() => {}),
    WebSocket: class { constructor() { socket = this; } close() {} },
    setInterval() {}, setTimeout() {}, clearTimeout() {},
    performance: { now: () => 0 }, requestAnimationFrame() {}, cancelAnimationFrame() {},
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../web/housr.js'), 'utf8'), context);
  vm.runInContext("sessionId = 'housr-test'; room = {}; startCaptions();", context);
  return {
    send(kind, text, turnId) {
      socket.onmessage({ data: JSON.stringify({kind,session_id:'housr-test',payload:{text,turn_id:turnId}}) });
    },
    heard: () => document.getElementById('heard').textContent,
    status: () => document.getElementById('status').textContent,
    element: id => document.getElementById(id),
  };
}

test('a new caller turn replaces 123 even when the assistant event was missed', () => {
  const view = captions();
  view.send('user', '123', 1);
  assert.equal(view.heard(), 'Heard: 123');
  view.send('user_interim', '456', 2);
  assert.equal(view.heard(), 'Heard: 456');
  view.send('user', '123 late packet', 1);
  assert.equal(view.heard(), 'Heard: 456');
});

test('same-turn fragments join, but the next spoken reply starts a new answer', () => {
  const view = captions();
  view.send('user', 'My...', 1);
  view.send('user_interim', 'budget is 35000', 1);
  assert.equal(view.heard(), 'Heard: My... budget is 35000');
  view.send('user', 'budget is 35000', 1);
  view.send('assistant_speaking', '', 2);
  view.send('user_interim', 'This month', 2);
  assert.equal(view.heard(), 'Heard: This month');
});

test('native speech can start before a late caller caption without losing it', () => {
  const view = captions();
  view.send('user', 'Who are you?', 0);
  view.send('assistant_speaking', '');
  view.send('user', 'Room in Pune', 1);
  assert.equal(view.heard(), 'Heard: Room in Pune');
  assert.equal(view.status(), 'Housr is speaking. You can interrupt.');
});

test('realtime navigation preserves the trial and each mode labels its call button', () => {
  const native = captions('?mode=realtime');
  assert.equal(native.element('call-page-link').href, '/housr?mode=realtime');
  assert.equal(native.element('call').textContent, 'Start realtime call');
  assert.equal(native.element('voice-mode').textContent, 'Realtime voice · OpenAI');
  assert.equal(captions().element('call').textContent, 'Start original voice call');
});
