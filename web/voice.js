/* Mehman Voice — minimal call console. Connects the mic to LiveKit for a real
 * voice call and streams the live transcript over the API event bus. */
"use strict";

const $ = (id) => document.getElementById(id);
const el = (tag, cls) => { const e = document.createElement(tag); if (cls) e.className = cls; return e; };

let room = null;       // LiveKit room when a call is live
let voiceReady = false;
let callMode = "realtime";  // per-call: 'realtime' (rt-) or 'cascade' (cs-)
let wsConnectedTs = 0; // drop events replayed from before this WS connect
let agentSpeaking = false;
const pendingBubbles = [];  // assistant stamps awaiting a real "spoken" (audio) time
let pendingSpeakTs = null;  // a speak-start that arrived before its bubble

/* ---------------- transcript ---------------- */
// Format a Unix-ms instant as HH:MM:SS.mmm.
function fmtTime(ms) {
  const d = new Date(ms);
  const p = (n, l = 2) => String(n).padStart(l, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}.${p(d.getMilliseconds(), 3)}`;
}

function stampSpoken(stamp, gen, spk) {
  const d = spk - gen;
  const delta = d >= 0 && d < 120000 ? ` · +${d}ms` : "";
  stamp.textContent = `generated ${fmtTime(gen)}  ·  spoken ${fmtTime(spk)}${delta}`;
}

// genTsSec = server time the reply was GENERATED (event ts, seconds float).
// For a voice call, "spoken" is filled in when the agent ACTUALLY starts
// speaking (LiveKit active-speaker) — not when the bubble renders. For text-sim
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
    // onset when the agent actually starts speaking (active-speaker event).
    stampSpoken(stamp, gen, now);
    const item = { stamp, gen, done: false };
    if (pendingSpeakTs !== null) { stampSpoken(stamp, gen, pendingSpeakTs); item.done = true; pendingSpeakTs = null; }
    else pendingBubbles.push(item);
  } else {
    stamp.textContent = fmtTime(now);
  }
  turn.appendChild(stamp);

  t.appendChild(turn);
  t.scrollTop = t.scrollHeight;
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
    if ((ev.kind === "user" || ev.kind === "assistant") &&
        ev.ts && wsConnectedTs && ev.ts < wsConnectedTs - 1) return;
    switch (ev.kind) {
      case "hello":
        voiceReady = !!p.voice_ready;
        setBadge(voiceReady ? "Voice ready" : "Text-only (voice not configured)", voiceReady);
        break;
      case "user": addMsg("user", p.text, ev.ts); break;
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
      document.body.appendChild(audioEl);
      $("statusLine").textContent = "On call — speak now";
    });
    room.on(LK.RoomEvent.TrackUnsubscribed, (track, pub) => {
      attached.delete((pub && pub.trackSid) || track.sid);
      track.detach().forEach((e) => e.remove());
    });
    room.on(LK.RoomEvent.ParticipantConnected, (p) =>
      $("statusLine").textContent = "Agent connected — say hello");

    // "spoken" timestamp = when the agent actually starts speaking (audio), not
    // when the text bubble arrived. Stamp the pending bubble on the rising edge.
    room.on(LK.RoomEvent.ActiveSpeakersChanged, (speakers) => {
      const agentUp = speakers.some((pp) => pp && !pp.isLocal);
      if (agentUp && !agentSpeaking) {
        const now = Date.now();
        const it = pendingBubbles.find((b) => !b.done);
        if (it) { it.done = true; pendingBubbles.splice(pendingBubbles.indexOf(it), 1); stampSpoken(it.stamp, it.gen, now); }
        else pendingSpeakTs = now;   // agent spoke before its bubble arrived
      }
      agentSpeaking = agentUp;
    });

    room.on(LK.RoomEvent.Disconnected, () => {
      room = null; btn.classList.remove("live"); setModeEnabled(true);
      agentSpeaking = false; pendingBubbles.length = 0; pendingSpeakTs = null;
      $("statusLine").textContent = "Tap to start a call";
    });

    await room.connect(data.url, data.token);
    await room.localParticipant.setMicrophoneEnabled(true);
    // Satisfy browser autoplay policy using the click gesture that got us here.
    try { await room.startAudio(); } catch (_) {}
    btn.classList.add("live");
    setModeEnabled(false);
    $("statusLine").textContent = `On call (${callMode}) — connecting agent…`;
  } catch (e) {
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
