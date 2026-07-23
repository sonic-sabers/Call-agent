/* Mehman Voice — minimal call console. Connects the mic to LiveKit for a real
 * voice call and streams the live transcript over the API event bus. */
"use strict";

const $ = (id) => document.getElementById(id);
const el = (tag, cls) => { const e = document.createElement(tag); if (cls) e.className = cls; return e; };

let room = null;       // LiveKit room when a call is live
let voiceReady = false;

/* ---------------- transcript ---------------- */
function addMsg(role, text) {
  const t = $("transcript");
  t.querySelector(".empty")?.remove();
  const m = el("div", `msg ${role}`);
  m.textContent = text;
  t.appendChild(m);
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
  ws.onclose = () => setTimeout(connectBus, 1500);
  ws.onmessage = (msg) => {
    let ev; try { ev = JSON.parse(msg.data); } catch { return; }
    const p = ev.payload || {};
    switch (ev.kind) {
      case "hello":
        voiceReady = !!p.voice_ready;
        setBadge(voiceReady ? "Voice ready" : "Text-only (voice not configured)", voiceReady);
        break;
      case "user": addMsg("user", p.text); break;
      case "assistant": addMsg("assistant", p.text); break;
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
    $("statusLine").textContent = "Tap to start a call";
    return;
  }
  try {
    $("statusLine").textContent = "Connecting…";
    const roomName = "voice-" + Math.random().toString(36).slice(2, 8);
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
    room.on(LK.RoomEvent.Disconnected, () => {
      room = null; btn.classList.remove("live");
      $("statusLine").textContent = "Tap to start a call";
    });

    await room.connect(data.url, data.token);
    await room.localParticipant.setMicrophoneEnabled(true);
    // Satisfy browser autoplay policy using the click gesture that got us here.
    try { await room.startAudio(); } catch (_) {}
    btn.classList.add("live");
    $("statusLine").textContent = "On call — connecting agent…";
  } catch (e) {
    $("statusLine").textContent = "Call failed: " + (e && e.message ? e.message : e);
    room = null;
  }
}

$("callBtn").onclick = toggleCall;
connectBus();
