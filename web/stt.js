'use strict';
const $ = id => document.getElementById(id);
const BASE = new URL('./', location.href);
const endpoint = path => new URL(path, BASE);
let models = [], recording = null, context = null, stream = null, processor = null, source = null, sink = null;
let chunks = [], sampleCount = 0, startedAt = 0, timer = null, audioURL = null;
let audioBlob = null, audioMeta = null, results = [], running = false, cancelled = false, captureSettings = null;
let stopping = false, captureStopped = null;

function textNode(tag, text, cls) { const node = document.createElement(tag); node.textContent = text; if (cls) node.className = cls; return node; }
function setStatus(text, error = false) { $('captureStatus').textContent = text; $('captureStatus').classList.toggle('error', error); }
function busy() {
  $('record').disabled = !!recording || running;
  $('stop').disabled = !recording;
  $('mic').disabled = !!recording || running;
  $('captureMode').disabled = !!recording || running;
  $('upload').disabled = !!recording || running;
  $('run').disabled = !audioBlob || !!recording || running || !document.querySelector('#models input:checked');
  $('cancel').hidden = !running;
  $('export').disabled = !results.length;
}

async function listMics() {
  const selected = $('mic').value;
  const devices = await navigator.mediaDevices.enumerateDevices();
  $('mic').replaceChildren(new Option('System default', ''));
  devices.filter(d => d.kind === 'audioinput' && d.deviceId !== 'default').forEach((d, i) => {
    $('mic').add(new Option(d.label || `Microphone ${i + 1}`, d.deviceId));
  });
  if ([...$('mic').options].some(o => o.value === selected)) $('mic').value = selected;
}

function wavBlob(samples, rate) {
  const buffer = new ArrayBuffer(44 + samples.length * 2), view = new DataView(buffer);
  const str = (offset, value) => [...value].forEach((letter, i) => view.setUint8(offset + i, letter.charCodeAt(0)));
  str(0, 'RIFF'); view.setUint32(4, buffer.byteLength - 8, true); str(8, 'WAVE'); str(12, 'fmt ');
  view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
  view.setUint32(24, rate, true); view.setUint32(28, rate * 2, true); view.setUint16(32, 2, true); view.setUint16(34, 16, true);
  str(36, 'data'); view.setUint32(40, samples.length * 2, true);
  for (let i = 0; i < samples.length; i++) {
    const value = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(44 + i * 2, value < 0 ? value * 32768 : value * 32767, true);
  }
  return new Blob([buffer], { type: 'audio/wav' });
}

async function inspect(blob) {
  const response = await fetch(endpoint('inspect'), { method: 'POST', headers: { 'Content-Type': 'audio/wav' }, body: blob });
  const data = await response.json();
  if (!response.ok) throw new Error(data.detail || 'Invalid WAV');
  return data;
}

async function useAudio(blob, name) {
  const metadata = await inspect(blob);
  audioBlob = blob; audioMeta = metadata;
  if (audioURL) URL.revokeObjectURL(audioURL);
  audioURL = URL.createObjectURL(blob);
  $('playback').src = audioURL;
  $('downloadAudio').href = audioURL;
  $('audioBox').hidden = false;
  $('audioInfo').textContent = `${name} · ${metadata.duration_seconds.toFixed(2)}s · ${metadata.sample_rate} Hz · ${metadata.channels} channel · ${metadata.pcm_bytes.toLocaleString()} PCM bytes`;
  setStatus(metadata.peak_dbfs < -45 ? 'Very quiet input. Listen to the clip and check the selected microphone.' : 'Audio ready. Listen to the recording, then run the models.');
  busy();
}

$('record').onclick = async () => {
  if (recording || running) return;
  try {
    // Capture at the device/browser's native rate. Convert only the completed
    // recording for APIs requiring 24 kHz, outside the live microphone path.
    context = new AudioContext();
    await context.resume();
    const enhanced = $('captureMode').value === 'speech';
    const audio = { channelCount: 1, echoCancellation: enhanced, noiseSuppression: enhanced, autoGainControl: enhanced };
    if ($('mic').value) audio.deviceId = { exact: $('mic').value };
    stream = await navigator.mediaDevices.getUserMedia({ audio, video: false });
    captureSettings = { mode: $('captureMode').value, microphone: stream.getAudioTracks()[0].label, recorder: 'AudioWorklet', requested: audio, actual: stream.getAudioTracks()[0].getSettings(), recording_sample_rate: context.sampleRate };
    $('deviceInfo').textContent = JSON.stringify(captureSettings, null, 2);
    await listMics();
    await context.audioWorklet.addModule(endpoint('assets/stt-recorder.js?v=1'));
    chunks = []; sampleCount = 0; recording = true; stopping = false; startedAt = performance.now();
    source = context.createMediaStreamSource(stream);
    processor = new AudioWorkletNode(context, 'stt-pcm-capture', {
      numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1],
      channelCount: 1, channelCountMode: 'explicit', channelInterpretation: 'speakers',
    });
    sink = context.createGain(); sink.gain.value = 0;
    processor.port.onmessage = ({ data }) => {
      if (data.type === 'stopped') { if (captureStopped) captureStopped(); return; }
      if (!recording) return;
      if (data.type !== 'chunk') return;
      const frame = data.samples;
      chunks.push(frame); sampleCount += frame.length;
      let sum = 0, peak = 0;
      for (const value of frame) { sum += value * value; peak = Math.max(peak, Math.abs(value)); }
      const rms = Math.sqrt(sum / frame.length), db = rms > 0 ? 20 * Math.log10(rms) : -100;
      const percent = Math.max(0, Math.min(100, (db + 70) / 70 * 100));
      $('level').style.width = percent + '%';
      $('meter').setAttribute('aria-valuenow', Math.round(percent));
      $('levelLabel').textContent = `${db.toFixed(0)} dBFS${peak >= 0.999 ? ' · clipping' : ''} · ${context.sampleRate} Hz`;
    };
    source.connect(processor); processor.connect(sink); sink.connect(context.destination);
    timer = setInterval(() => {
      const seconds = Math.floor((performance.now() - startedAt) / 1000);
      $('timer').textContent = `00:${String(seconds).padStart(2, '0')}`;
      if (seconds >= 60) stopRecording();
    }, 200);
    setStatus(enhanced ? 'Recording with speech enhancements…' : 'Recording unprocessed mic input…'); busy();
  } catch (error) {
    recording = false;
    await cleanupCapture();
    setStatus(error.message || String(error), true); busy();
  }
};

async function cleanupCapture() {
  clearInterval(timer); timer = null;
  if (processor) { processor.port.onmessage = null; processor.port.close(); processor.disconnect(); }
  if (source) source.disconnect();
  if (sink) sink.disconnect();
  if (stream) stream.getTracks().forEach(track => track.stop());
  if (context && context.state !== 'closed') await context.close();
  processor = source = sink = stream = context = null;
  $('level').style.width = '0%';
}

async function stopRecording() {
  if (!recording || stopping) return;
  stopping = true;
  $('stop').disabled = true;
  clearInterval(timer);
  // Flush the partial audio block before disconnecting, preserving the final word.
  await new Promise(resolve => {
    const timeout = setTimeout(() => { captureStopped = null; resolve(); }, 1000);
    captureStopped = () => { clearTimeout(timeout); captureStopped = null; resolve(); };
    processor.port.postMessage({ type: 'stop' });
  });
  recording = false;
  const rate = context.sampleRate;
  const samples = new Float32Array(sampleCount);
  let offset = 0;
  for (const chunk of chunks) { samples.set(chunk, offset); offset += chunk.length; }
  chunks = [];
  await cleanupCapture();
  stopping = false;
  busy();
  try {
    let output = samples;
    const outputRate = 24000;
    captureSettings.output_sample_rate = outputRate;
    captureSettings.export_resampled = rate !== outputRate;
    if (rate !== outputRate) {
      const offline = new OfflineAudioContext(1, Math.ceil(samples.length * outputRate / rate), outputRate);
      const input = offline.createBuffer(1, samples.length, rate);
      input.copyToChannel(samples, 0);
      const player = offline.createBufferSource(); player.buffer = input;
      player.connect(offline.destination); player.start();
      output = (await offline.startRendering()).getChannelData(0);
    }
    $('deviceInfo').textContent = JSON.stringify(captureSettings, null, 2);
    await useAudio(wavBlob(output, outputRate), captureSettings.microphone || 'Microphone recording');
  }
  catch (error) { setStatus(error.message, true); }
}
$('stop').onclick = stopRecording;
$('refreshMics').onclick = () => listMics().catch(error => setStatus(error.message, true));
$('upload').onchange = async event => {
  const file = event.target.files[0]; if (!file) return;
  try { captureSettings = { source: 'uploaded file', name: file.name, converted: false }; await useAudio(file, file.name); }
  catch (error) { setStatus(error.message, true); }
};

function words(text) { return (text.toLocaleLowerCase().match(/[\p{L}\p{N}']+/gu) || []); }
function wordErrorRate(reference, hypothesis) {
  const expected = words(reference), actual = words(hypothesis);
  if (!expected.length) return null;
  let previous = actual.map((_, i) => i + 1); previous.unshift(0);
  for (let i = 1; i <= expected.length; i++) {
    const row = [i];
    for (let j = 1; j <= actual.length; j++) row[j] = Math.min(row[j - 1] + 1, previous[j] + 1, previous[j - 1] + (expected[i - 1] === actual[j - 1] ? 0 : 1));
    previous = row;
  }
  return previous[actual.length] / expected.length;
}
function ms(value) { return typeof value === 'number' ? value.toLocaleString() + ' ms' : '—'; }
function stat(parent, title, value) { const node = document.createElement('div'); node.className = 'stat'; node.append(textNode('strong', value), textNode('small', title)); parent.append(node); }

function resultCard(model, state = 'Queued') {
  const card = document.createElement('article'); card.className = 'result'; card.dataset.model = model.id;
  const header = document.createElement('header'); header.append(textNode('div', model.model, 'model-name'), textNode('span', model.transport === 'batch' ? 'BATCH' : 'REALTIME REPLAY', 'tag'));
  card.append(header, textNode('div', state, 'transcript tiny'));
  return card;
}

function renderResult(card, model, result, expected) {
  card.replaceChildren(resultCard(model).firstChild);
  card.append(textNode('div', result.ok ? (result.transcript || '(empty transcript)') : (result.error || JSON.stringify(result.raw_response)), 'transcript' + (result.ok ? '' : ' error')));
  const stats = document.createElement('div'); stats.className = 'stats';
  if (model.transport === 'batch') stat(stats, 'upload → response', ms(result.request_ms));
  else {
    stat(stats, 'final text after audio', ms(result.final_after_last_audio_ms));
    stat(stats, 'connection setup', ms(result.connection_ms));
    stat(stats, 'first text from replay start', ms(result.first_text_from_replay_start_ms));
  }
  if (expected.trim() && result.ok) {
    const wer = wordErrorRate(expected, result.transcript);
    stat(stats, 'word error rate', wer === null ? '—' : (wer * 100).toFixed(0) + '%');
  }
  card.append(stats);
  if (expected.trim()) card.append(textNode('div', 'Scoring ignores case and punctuation only. The transcript above is unchanged.', 'note'));
  const details = document.createElement('details'); details.append(textNode('summary', 'Raw provider response + request settings + timing'), textNode('pre', JSON.stringify(result, null, 2))); card.append(details);
}

async function loadModels() {
  const response = await fetch(endpoint('models'));
  if (!response.ok) throw new Error('Could not load model list');
  models = (await response.json()).models;
  const container = $('models'); container.replaceChildren();
  for (const provider of ['elevenlabs', 'deepgram', 'openai']) {
    const group = document.createElement('div'); group.append(textNode('div', provider, 'group-title'));
    for (const model of models.filter(item => item.provider === provider)) {
      const label = document.createElement('label'); label.className = 'model' + (!model.available ? ' off' : '');
      const input = document.createElement('input'); input.type = 'checkbox'; input.value = model.id; input.disabled = !model.available;
      input.checked = model.available && model.id === 'eleven-v3-live';
      input.onchange = busy;
      const copy = textNode('span', model.model);
      copy.append(textNode('small', !model.available ? 'API key not configured' : `${model.transport === 'batch' ? 'Batch' : 'Realtime replay'} · key configured${model.legacy ? ' · legacy model' : ''}`));
      label.append(input, copy); group.append(label);
    }
    container.append(group);
  }
  busy();
}
$('selectAll').onclick = () => { document.querySelectorAll('#models input:not(:disabled)').forEach(input => input.checked = true); busy(); };
$('selectNone').onclick = () => { document.querySelectorAll('#models input').forEach(input => input.checked = false); busy(); };
$('run').onclick = async () => {
  if (running || !audioBlob) return;
  const selected = [...document.querySelectorAll('#models input:checked')].map(input => models.find(model => model.id === input.value));
  const expected = $('expected').value, language = $('language').value, commit = $('commit').value;
  const blob = audioBlob;
  running = true; cancelled = false; results = []; $('results').replaceChildren(); busy();
  const cards = selected.map(model => { const card = resultCard(model); $('results').append(card); return card; });
  for (let i = 0; i < selected.length && !cancelled; i++) {
    const model = selected[i], card = cards[i];
    $('runStatus').textContent = `${i + 1}/${selected.length} · ${model.model} · identical audio · sequential`;
    const pending = card.querySelector('.transcript'); pending.replaceChildren(textNode('span', '', 'spinner'), document.createTextNode(model.transport === 'batch' ? 'Uploading audio…' : 'Connecting, then replaying at 1×…'));
    let result;
    try {
      const url = endpoint(`run/${encodeURIComponent(model.id)}`); url.searchParams.set('language', language); url.searchParams.set('commit', commit);
      const response = await fetch(url, { method: 'POST', body: blob, headers: { 'Content-Type': 'audio/wav' } });
      result = await response.json();
      if (!response.ok) result = { ok: false, error: result.detail || `HTTP ${response.status}` };
    } catch (error) { result = { ok: false, error: error.message }; }
    results.push({ ...result, expected, model_id: model.id });
    renderResult(card, model, result, expected); busy();
  }
  if (cancelled) cards.slice(results.length).forEach(card => card.querySelector('.transcript').textContent = 'Not run');
  running = false; $('runStatus').textContent = `${results.length}/${selected.length} complete · ${results.filter(item => item.ok).length} returned final text · ${cancelled ? 'stopped' : 'finished'}`; busy();
};
$('cancel').onclick = () => { cancelled = true; $('runStatus').textContent = 'Stopping after the current model finishes…'; };
$('export').onclick = () => {
  const blob = new Blob([JSON.stringify({ created_at: new Date().toISOString(), audio: audioMeta, capture: captureSettings, results }, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob), link = document.createElement('a'); link.href = url; link.download = 'raw-stt-comparison.json'; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
};
loadModels().catch(error => { $('models').textContent = error.message; });
listMics().catch(() => {});
