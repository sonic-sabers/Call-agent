/* Mehman Voice — minimal call console. Connects the mic to LiveKit for a real
 * voice call and streams the live transcript over the API event bus. */
"use strict";

const $ = (id) => document.getElementById(id);
const el = (tag, cls) => { const e = document.createElement(tag); if (cls) e.className = cls; return e; };

let room = null;       // LiveKit room when a call is live
let voiceReady = false;
let callMode = "realtime";  // per-call: 'realtime' (rt-) or 'cascade' (cs-)
let wsConnectedTs = 0; // drop events replayed from before this WS connect
const pendingBubbles = [];  // assistant stamps awaiting a real "spoken" (audio) time
const pendingSpeakTimes = []; // per-reply audio starts that arrived before bubbles
let interimUserTurn = null;
let lastFinalUserText = "";
let lastFinalUserTs = 0;
let ambience = null;
let agentAudio = null;
let agentVolumeFrame = null;

function fadeAgentVolume(target, duration = 150) {
  if (!agentAudio) return;
  if (agentVolumeFrame) cancelAnimationFrame(agentVolumeFrame);
  const start = performance.now();
  const initial = agentAudio.volume;
  const step = (now) => {
    const progress = Math.min(1, (now - start) / duration);
    agentAudio.volume = initial + (target - initial) * progress;
    if (progress < 1) agentVolumeFrame = requestAnimationFrame(step);
    else agentVolumeFrame = null;
  };
  agentVolumeFrame = requestAnimationFrame(step);
}

function startAmbience() {
  if (ambience) return;
  const AudioContext = window.AudioContext || window.webkitAudioContext;
  if (!AudioContext) return;
  const context = new AudioContext();
  const output = context.createGain();
  output.gain.value = 0.06;
  output.connect(context.destination);

  // Steady filtered noise sounds like distant office ventilation.
  const buffer = context.createBuffer(1, context.sampleRate * 8, context.sampleRate);
  const samples = buffer.getChannelData(0);
  let level = 0;
  for (let i = 0; i < samples.length; i += 1) {
    level = level * 0.985 + (Math.random() * 2 - 1) * 0.015;
    samples[i] = level;
  }
  const airflow = context.createBufferSource();
  const filter = context.createBiquadFilter();
  airflow.buffer = buffer;
  airflow.loop = true;
  filter.type = "lowpass";
  filter.frequency.value = 650;
  airflow.connect(filter).connect(output);

  // Barely audible mains hum keeps the room from feeling digitally silent.
  const hum = context.createOscillator();
  const humGain = context.createGain();
  hum.type = "sine";
  hum.frequency.value = 50;
  humGain.gain.value = 0.015;
  hum.connect(humGain).connect(output);

  airflow.start();
  hum.start();
  ambience = { context, sources: [airflow, hum] };
}

function stopAmbience() {
  if (!ambience) return;
  ambience.sources.forEach((source) => source.stop());
  ambience.context.close();
  ambience = null;
}

/* ---------------- transcript ---------------- */
// Format a Unix-ms instant as HH:MM:SS.mmm.
function fmtTime(ms) {
  const d = new Date(ms);
  const p = (n, l = 2) => String(n).padStart(l, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}.${p(d.getMilliseconds(), 3)}`;
}

function stampSpoken(stamp, gen, spk) {
  const d = spk - gen;
  if (d < 0) {
    stamp.textContent = `spoken ${fmtTime(spk)}  ·  transcript ${fmtTime(gen)}`;
    return;
  }
  const delta = d >= 0 && d < 120000 ? ` · +${d}ms` : "";
  stamp.textContent = `generated ${fmtTime(gen)}  ·  spoken ${fmtTime(spk)}${delta}`;
}

function markSpeechStarted(startedMs) {
  const item = pendingBubbles.find((bubble) => !bubble.done);
  if (item) {
    item.done = true;
    pendingBubbles.splice(pendingBubbles.indexOf(item), 1);
    stampSpoken(item.stamp, item.gen, startedMs);
  } else {
    pendingSpeakTimes.push(startedMs);
  }
}

// genTsSec = server time the reply was GENERATED (event ts, seconds float).
// For a voice call, "spoken" is filled in when the agent ACTUALLY starts
// speaking (LiveKit first-audio-frame event) — not when the bubble renders. For text-sim
// (no audio) we use arrival time.
function addMsg(role, text, genTsSec) {
  const t = $("transcript");
  t.querySelector(".empty")?.remove();

  const turn = el("div", `turn ${role}`);
  const m = el("div", `msg ${role}`);
  m.textContent = text;
  turn.appendChild(m);

  const now = Date.now();
  const gen = genTsSec ? Math.round(genTsSec * 1000) : now;
  const stamp = el("div", "stamp");
  if (role === "assistant") {
    // Show arrival time immediately, then CORRECT "spoken" to the real audio
    // onset when the agent's first audio frame starts playing.
    stampSpoken(stamp, gen, now);
    const item = { stamp, gen, done: false };
    if (pendingSpeakTimes.length) {
      stampSpoken(stamp, gen, pendingSpeakTimes.shift());
      item.done = true;
    }
    else pendingBubbles.push(item);
  } else {
    stamp.textContent = fmtTime(now);
  }
  turn.appendChild(stamp);

  t.appendChild(turn);
  t.scrollTop = t.scrollHeight;
}

function updateUserTranscript(text, isFinal) {
  const normalized = String(text || "").trim();
  if (!normalized) return;
  const now = Date.now();
  if (isFinal && normalized === lastFinalUserText && now - lastFinalUserTs < 2000) return;
  const t = $("transcript");
  if (!interimUserTurn) {
    t.querySelector(".empty")?.remove();
    const turn = el("div", "turn user interim");
    const msg = el("div", "msg user");
    const stamp = el("div", "stamp");
    turn.append(msg, stamp);
    t.appendChild(turn);
    interimUserTurn = { turn, msg, stamp };
  }
  interimUserTurn.msg.textContent = normalized;
  interimUserTurn.stamp.textContent = fmtTime(now);
  t.scrollTop = t.scrollHeight;
  if (isFinal) {
    interimUserTurn.turn.classList.remove("interim");
    interimUserTurn = null;
    lastFinalUserText = normalized;
    lastFinalUserTs = now;
  }
}

/* ---------------- status ---------------- */
function setBadge(text, ready) {
  $("badge").textContent = text;
  $("readyDot").classList.toggle("ready", !!ready);
}

/* ---------------- WS bus (transcript + readiness only) ---------------- */
function connectBus() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/voice/ws`);
  ws.onopen = () => { wsConnectedTs = Date.now() / 1000; };
  ws.onclose = () => setTimeout(connectBus, 1500);
  ws.onmessage = (msg) => {
    let ev; try { ev = JSON.parse(msg.data); } catch { return; }
    const p = ev.payload || {};
    // Drop transcript events replayed from before this connection (stale bubbles,
    // e.g. a duplicate greeting on reconnect). 1s grace for clock/ordering.
    if ((ev.kind === "user" || ev.kind === "user_interim" || ev.kind === "assistant") &&
        ev.ts && wsConnectedTs && ev.ts < wsConnectedTs - 1) return;
    switch (ev.kind) {
      case "hello":
        voiceReady = !!p.voice_ready;
        setBadge(voiceReady ? "Voice ready" : "Text-only (voice not configured)", voiceReady);
        break;
      case "user_interim": updateUserTranscript(p.text, false); break;
      case "user": updateUserTranscript(p.text, true); break;
      case "speech_started": markSpeechStarted(p.started_ms || Date.now()); break;
      // gen_ms = server time the reply text was produced (preferred over the
      // event emit time, which for streaming lands at the END of the reply).
      case "assistant": addMsg("assistant", p.text, p.gen_ms ? p.gen_ms / 1000 : ev.ts); break;
    }
  };
}

/* ---------------- voice call (LiveKit) ---------------- */
async function toggleCall() {
  const btn = $("callBtn");
  if (room) {
    await room.disconnect();
    stopAmbience();
    room = null;
    btn.classList.remove("live");
    setModeEnabled(true);
    $("statusLine").textContent = "Tap to start a call";
    return;
  }
  try {
    $("statusLine").textContent = "Connecting…";
    // Room-name prefix routes the worker to the mode (rt- = realtime, cs- = cascade).
    const prefix = callMode === "cascade" ? "cs-" : "rt-";
    const roomName = prefix + "voice-" + Math.random().toString(36).slice(2, 8);
    const r = await fetch(`/voice/token?identity=guest&room=${roomName}`);
    const data = await r.json();
    if (!data.ok) {
      $("statusLine").textContent = data.detail || "Voice unavailable";
      return;
    }
    const LK = window.LivekitClient || window.LiveKitClient;
    room = new LK.Room();

    // CRITICAL: play the agent's audio. Remote tracks are NOT auto-played by the
    // browser — attach each subscribed audio track to an <audio> element.
    // Dedupe: attach a given track once, and keep exactly ONE audio element on
    // the page, so a re-subscribe (or a stray second agent) can't double the audio.
    const attached = new Set();
    room.on(LK.RoomEvent.TrackSubscribed, (track, pub) => {
      if (track.kind !== "audio") return;
      const sid = (pub && pub.trackSid) || track.sid;
      if (attached.has(sid)) return;                       // same track twice → skip
      attached.add(sid);
      document.querySelectorAll("audio.agent-audio").forEach((e) => e.remove());
      const audioEl = track.attach();
      audioEl.autoplay = true;
      audioEl.className = "agent-audio";
      audioEl.volume = 1;
      agentAudio = audioEl;
      document.body.appendChild(audioEl);
      $("statusLine").textContent = "On call — speak now";
    });
    room.on(LK.RoomEvent.TrackUnsubscribed, (track, pub) => {
      attached.delete((pub && pub.trackSid) || track.sid);
      track.detach().forEach((e) => e.remove());
      agentAudio = null;
    });
    room.on(LK.RoomEvent.ParticipantConnected, (p) =>
      $("statusLine").textContent = "Agent connected — say hello");
    room.on(LK.RoomEvent.ActiveSpeakersChanged, (speakers) => {
      const callerSpeaking = speakers.some((participant) => participant?.isLocal);
      fadeAgentVolume(callerSpeaking ? 0.12 : 1, callerSpeaking ? 120 : 180);
    });

    room.on(LK.RoomEvent.Disconnected, () => {
      stopAmbience();
      if (agentVolumeFrame) cancelAnimationFrame(agentVolumeFrame);
      agentVolumeFrame = null;
      agentAudio = null;
      room = null; btn.classList.remove("live"); setModeEnabled(true);
      pendingBubbles.length = 0; pendingSpeakTs = null;
      interimUserTurn = null;
      $("statusLine").textContent = "Tap to start a call";
    });

    await room.connect(data.url, data.token);
    await room.localParticipant.setMicrophoneEnabled(true, {
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
    });
    // Satisfy browser autoplay policy using the click gesture that got us here.
    try { await room.startAudio(); } catch (_) {}
    startAmbience();
    btn.classList.add("live");
    setModeEnabled(false);
    $("statusLine").textContent = `On call (${callMode}) — connecting agent…`;
  } catch (e) {
    stopAmbience();
    $("statusLine").textContent = "Call failed: " + (e && e.message ? e.message : e);
    room = null;
  }
}

$("callBtn").onclick = toggleCall;

// Mode toggle (disabled while a call is live).
document.querySelectorAll("#modeToggle button").forEach((b) => {
  b.onclick = () => {
    if (room) return;  // can't switch mid-call
    callMode = b.dataset.mode;
    document.querySelectorAll("#modeToggle button").forEach((x) => x.classList.toggle("on", x === b));
  };
});
function setModeEnabled(on) {
  document.querySelectorAll("#modeToggle button").forEach((b) => (b.disabled = !on));
}

connectBus();
