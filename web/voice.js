/* Mehman Voice — minimal call console. Connects the mic to LiveKit for a real
 * voice call and streams the live transcript over the API event bus. */
"use strict";

const $ = (id) => document.getElementById(id);
const el = (tag, cls) => { const e = document.createElement(tag); if (cls) e.className = cls; return e; };

let room = null;       // LiveKit room when a call is live
let voiceReady = false;
let callMode = "cascade";  // Zara uses ElevenLabs in cascade mode.
let wsConnectedTs = 0; // drop events replayed from before this WS connect
const pendingBubbles = [];  // assistant stamps awaiting a real "spoken" (audio) time
const pendingSpeakTimes = []; // per-reply audio starts that arrived before bubbles
let activeUserTurn = null;
let activeAssistantTurn = null;
let lastFinalUserText = "";
let lastFinalUserTs = 0;
let agentAudio = null;
let agentVolumeFrame = null;
let connectingCall = false;

async function listMicrophones() {
  const selected = $("micSelect").value;
  const devices = await navigator.mediaDevices.enumerateDevices();
  const select = $("micSelect");
  select.replaceChildren(new Option("System default", "default"));
  devices.filter((device) => device.kind === "audioinput" && device.deviceId !== "default")
    .forEach((device, index) => select.add(new Option(device.label || `Microphone ${index + 1}`, device.deviceId)));
  if ([...select.options].some((option) => option.value === selected)) select.value = selected;
}

$("micSelect").onchange = async () => {
  if (!room) return;
  try {
    await room.switchActiveDevice("audioinput", $("micSelect").value);
    const track = [...room.localParticipant.audioTrackPublications.values()]
      .find((publication) => publication.source === "microphone")?.track?.mediaStreamTrack;
    if (track) $("micInfo").textContent = `Using: ${track.label || "selected microphone"}`;
    $("statusLine").textContent = "Microphone switched — speak now";
  } catch (error) {
    $("statusLine").textContent = "Microphone unavailable: " + error.message;
  }
};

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
    stamp.textContent = `audio ready ${fmtTime(spk)}  ·  text ready ${fmtTime(gen)}`;
    return;
  }
  const delta = d >= 0 && d < 120000 ? ` · +${d}ms` : "";
  stamp.textContent = `text ready ${fmtTime(gen)}  ·  audio ready ${fmtTime(spk)}${delta}`;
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
// Audio-ready time comes from the worker's first generated frame. Browser
// playout/network buffering is measured separately by the benchmark client.
function addMsg(role, text, genTsSec, greeting = false) {
  const t = $("transcript");
  t.querySelector(".empty")?.remove();

  const turn = el("div", `turn ${role}`);
  const m = el("div", `msg ${role}`);
  m.textContent = text;
  turn.appendChild(m);

  const now = Date.now();
  const gen = genTsSec ? Math.round(genTsSec * 1000) : now;
  const stamp = el("div", "stamp");
  if (role === "assistant" && greeting) {
    stamp.textContent = "Greeting";
  } else if (role === "assistant") {
    stamp.textContent = `text ready ${fmtTime(gen)} · awaiting audio`;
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
  return { turn, msg: m, stamp, gen };
}

function updateAssistantTranscript(text, generated, isFinal, greeting = false) {
  if (greeting) { addMsg("assistant", text, generated, true); return; }
  const item = activeAssistantTurn || addMsg("assistant", text, generated);
  item.msg.textContent = text;
  item.turn.classList.toggle("streaming", !isFinal);
  activeAssistantTurn = isFinal ? null : item;
}

function interruptAssistantTranscript() {
  if (activeAssistantTurn) activeAssistantTurn.turn.classList.remove("streaming");
  activeAssistantTurn = null;
  for (const pending of pendingBubbles) {
    pending.stamp.textContent = `text ready ${fmtTime(pending.gen)} · interrupted`;
  }
  pendingBubbles.length = 0;
  pendingSpeakTimes.length = 0;
}

function updateUserTranscript(text, isFinal) {
  const normalized = String(text || "").trim();
  if (!normalized) return;
  const now = Date.now();
  if (isFinal && normalized === lastFinalUserText && now - lastFinalUserTs < 2000) return;
  const t = $("transcript");
  if (!activeUserTurn) {
    t.querySelector(".empty")?.remove();
    const turn = el("div", "turn user interim");
    const msg = el("div", "msg user");
    const stamp = el("div", "stamp");
    turn.append(msg, stamp);
    t.appendChild(turn);
    activeUserTurn = { turn, msg, stamp, committed: [], partial: "", closeAfterFinal: false };
  }
  if (isFinal) {
    activeUserTurn.committed.push(normalized);
    activeUserTurn.partial = "";
  } else {
    activeUserTurn.partial = normalized;
  }
  activeUserTurn.msg.textContent = [...activeUserTurn.committed, activeUserTurn.partial].filter(Boolean).join(" ");
  activeUserTurn.stamp.textContent = isFinal ? fmtTime(now) : "Listening…";
  activeUserTurn.turn.classList.toggle("interim", !isFinal);
  t.scrollTop = t.scrollHeight;
  if (isFinal) {
    lastFinalUserText = normalized;
    lastFinalUserTs = now;
    if (activeUserTurn.closeAfterFinal) activeUserTurn = null;
  }
}

function beginAssistantTurn() {
  // A provider segment commit is not a display-turn boundary. Keep the user's
  // phrases together until actual agent speech, rather than a timer or text-ready event.
  if (activeUserTurn?.partial) activeUserTurn.closeAfterFinal = true;
  else activeUserTurn = null;
  lastFinalUserText = "";
  lastFinalUserTs = 0;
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
    // Worker events are broadcast for every room. Never pair another call's
    // transcript/audio time with the current call (including replayed events).
    if (ev.channel === "voice" && (!room || ev.session_id !== room.name)) return;
    // Drop transcript events replayed from before this connection (stale bubbles,
    // e.g. a duplicate greeting on reconnect). 1s grace for clock/ordering.
    if ((ev.kind === "user" || ev.kind === "user_interim" || ev.kind === "assistant" || ev.kind === "assistant_interim") &&
        ev.ts && wsConnectedTs && ev.ts < wsConnectedTs - 1) return;
    switch (ev.kind) {
      case "hello":
        voiceReady = !!p.voice_ready;
        setBadge(voiceReady ? "Voice ready" : "Text-only (voice not configured)", voiceReady);
        break;
      case "user_interim": updateUserTranscript(p.text, false); break;
      case "user":
        // The orchestrator echoes its combined input as another user event.
        // Voice bubbles use provider commits only, so that echo cannot append
        // an already displayed phrase a second time.
        if (ev.channel === "voice" && p.is_final !== true) break;
        if (p.source === "city_choice") {
          activeUserTurn = null;
          lastFinalUserText = "";
          updateUserTranscript(p.text, true);
          if (activeUserTurn) activeUserTurn.stamp.textContent += " · selected";
          activeUserTurn = null;
        } else {
          updateUserTranscript(p.text, true);
        }
        break;
      case "assistant_speaking": beginAssistantTurn(); break;
      case "caller_speaking": interruptAssistantTranscript(); break;
      case "speech_started": markSpeechStarted(p.started_ms || Date.now()); break;
      // gen_ms = server time the reply text was produced (preferred over the
      // event emit time, which for streaming lands at the END of the reply).
      case "assistant_interim": updateAssistantTranscript(p.text, p.gen_ms ? p.gen_ms / 1000 : ev.ts, false); break;
      case "assistant": updateAssistantTranscript(p.text, p.gen_ms ? p.gen_ms / 1000 : ev.ts, true, !!p.greeting); break;
    }
  };
}

/* ---------------- voice call (LiveKit) ---------------- */
async function toggleCall() {
  const btn = $("callBtn");
  if (connectingCall) return;
  if (room) {
    await room.disconnect();
    room = null;
    btn.classList.remove("live");
    setModeEnabled(true);
    $("statusLine").textContent = "Tap to start a call";
    return;
  }
  connectingCall = true;
  activeUserTurn = null;
  activeAssistantTurn = null;
  pendingBubbles.length = 0;
  pendingSpeakTimes.length = 0;
  lastFinalUserText = "";
  lastFinalUserTs = 0;
  try {
    // Unlock sound during the actual button gesture, before fetching tokens.
    const LK = window.LivekitClient || window.LiveKitClient;
    room = new LK.Room();
    await room.startAudio();
    $("statusLine").textContent = "Connecting…";
    // Room-name prefix routes the worker to the mode (rt- = realtime, cs- = cascade).
    const prefix = callMode === "cascade" ? "cs-" : "rt-";
    const roomName = prefix + "voice-" + Math.random().toString(36).slice(2, 8);
    const r = await fetch(`/voice/token?identity=guest&room=${roomName}`);
    const data = await r.json();
    if (!data.ok) {
      await room.disconnect();
      room = null;
      $("statusLine").textContent = data.detail || "Voice unavailable";
      return;
    }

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
      audioEl.play().catch((error) => {
        console.warn("Agent audio playback blocked", error);
        $("statusLine").textContent = "Sound blocked by browser — allow audio for this site";
      });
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
        if (agentVolumeFrame) cancelAnimationFrame(agentVolumeFrame);
      agentVolumeFrame = null;
      agentAudio = null;
      room = null; btn.classList.remove("live"); setModeEnabled(true);
      $("micInfo").textContent = "";
      pendingBubbles.length = 0; pendingSpeakTimes.length = 0;
      activeUserTurn = null;
      activeAssistantTurn = null;
      $("statusLine").textContent = "Tap to start a call";
    });

    await room.connect(data.url, data.token);
    const microphone = await room.localParticipant.setMicrophoneEnabled(true, {
      deviceId: $("micSelect").value,
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
    }, { preConnectBuffer: true });
    await listMicrophones();
    const capturedTrack = microphone?.track?.mediaStreamTrack;
    if (capturedTrack) {
      $("micInfo").textContent = `Using: ${capturedTrack.label || "selected microphone"}`;
      console.info("Microphone capture settings", capturedTrack.getSettings());
    }
    // Satisfy browser autoplay policy using the click gesture that got us here.
    try { await room.startAudio(); } catch (_) {}
    btn.classList.add("live");
    setModeEnabled(false);
    $("statusLine").textContent = `On call (${callMode}) — connecting agent…`;
  } catch (e) {
    if (room) await room.disconnect();
    $("statusLine").textContent = "Call failed: " + (e && e.message ? e.message : e);
    room = null;
  } finally {
    connectingCall = false;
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
  document.querySelectorAll("#cityChoices button").forEach((b) => (b.disabled = on || callMode !== "cascade"));
}

connectBus();
async function loadCityChoices() {
  const response = await fetch("/voice/health");
  const data = await response.json();
  for (const city of data.cities || []) {
    const button = el("button", "city-choice");
    button.textContent = city;
    button.disabled = !room || connectingCall || callMode !== "cascade";
    button.onclick = async () => {
      if (!room || callMode !== "cascade") return;
      try {
        await room.localParticipant.publishData(new TextEncoder().encode(JSON.stringify({ city })), {
          reliable: true, topic: "mehman.city_choice",
        });
        $("statusLine").textContent = `Selected ${city}`;
      } catch (error) {
        $("statusLine").textContent = "Could not send city selection: " + error.message;
      }
    };
    $("cityChoices").appendChild(button);
  }
}
loadCityChoices().catch(console.warn);
