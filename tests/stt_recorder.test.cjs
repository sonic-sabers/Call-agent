const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

function recorder() {
  let Capture;
  const messages = [];
  const sandbox = {
    AudioWorkletProcessor: class { constructor() { this.port = { postMessage: message => messages.push(message) }; } },
    registerProcessor: (name, implementation) => { Capture = implementation; },
    Float32Array,
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../web/stt-recorder.js'), 'utf8'), sandbox);
  return { capture: new Capture(), messages };
}

test('preserves every sample and flushes the final incomplete block on stop', () => {
  const { capture, messages } = recorder();
  const input = Float32Array.from({ length: 2203 }, (_, i) => Math.sin(i) / 3);
  for (let i = 0; i < input.length; i += 128) capture.process([[input.slice(i, i + 128)]]);
  capture.port.onmessage({ data: { type: 'stop' } });
  const actual = messages.filter(item => item.type === 'chunk').flatMap(item => Array.from(item.samples));
  assert.deepEqual(actual, Array.from(input));
  assert.equal(messages.at(-1).type, 'stopped');
  assert.deepEqual(messages.filter(item => item.type === 'chunk').map(item => item.samples.length), [2048, 155]);
});

test('does not record more input after stop', () => {
  const { capture, messages } = recorder();
  capture.process([[new Float32Array([0.1, -0.2])]]);
  capture.port.onmessage({ data: { type: 'stop' } });
  const count = messages.length;
  capture.process([[new Float32Array([0.3, 0.4])]]);
  assert.equal(messages.length, count);
});
