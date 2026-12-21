"use strict";
const $ = id => document.getElementById(id);
let sessionId = null, room = null, busy = false, transcriptSize = 0, voiceReady = false;
let captions = null, captionsRetry = null;
let committedCaption = "";
let captionTurn = null;
let agentAudio = null, volumeFrame = null;
const realtimeTrial = /(?:^|[?&])mode=realtime(?:&|$)/.test(location.search || "");
const startCallLabel = realtimeTrial ? "Start realtime call" : "Start original voice call";
let agentSpeaking = false;
let transcriptRevision = "";
function duckAgentAudio(target) {
  if (!agentAudio) return;
  if (volumeFrame) cancelAnimationFrame(volumeFrame);
  const audio = agentAudio, initial = audio.volume, start = performance.now();
  function step(now) {
    const progress = Math.min(1, (now - start) / 120);
    audio.volume = initial + (target - initial) * progress;
    volumeFrame = progress < 1 ? requestAnimationFrame(step) : null;
  }
  volumeFrame = requestAnimationFrame(step);
}
function stopCaptions() {
  clearTimeout(captionsRetry);
  if (captions) { captions.onclose = null; captions.close(); captions = null; }
}
function startCaptions() {
  stopCaptions();
  committedCaption = "";
  captionTurn = null;
  const currentSession = sessionId;
  const startedAt = Date.now() / 1000;
  const socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/voice/ws`);
  captions = socket;
  socket.onmessage = message => {
    let event; try { event = JSON.parse(message.data); } catch { return; }
    if (event.session_id !== currentSession || sessionId !== currentSession || !room) return;
    if (event.ts && event.ts < startedAt - 1) return;
    const turnId = event.payload?.turn_id;
    if (Number.isInteger(turnId)) {
      if (captionTurn !== null && turnId < captionTurn) return;
      if (turnId !== captionTurn) { committedCaption = ""; captionTurn = turnId; }
    }
    if (event.kind === "user_interim" || event.kind === "user") {
      const text = event.payload.text || "";
      const combined = text.startsWith(committedCaption) ? text : `${committedCaption} ${text}`.trim();
      if (event.kind === "user") committedCaption = combined;
      $("heard").textContent = "Heard: " + combined;
      $("status").textContent = agentSpeaking ? "Housr is speaking. You can interrupt." : event.kind === "user_interim" ? "Listening..." : "Preparing your reply...";
    } else if (event.kind === "assistant_speaking") {
      agentSpeaking = true;
      if (!Number.isInteger(turnId)) committedCaption = "";
      $("status").textContent = "Housr is speaking. You can interrupt.";
    } else if (event.kind === "assistant_finished" && event.payload.new_state === "listening") {
      agentSpeaking = false;
      $("status").textContent = "Listening...";
    } else if (event.kind === "caller_speaking") {
      $("status").textContent = "Listening...";
      if (!committedCaption) $("heard").textContent = "";
    } else if (event.kind === "voice_error") {
      $("status").textContent = event.payload.text || "Voice connection failed. Please retry.";
    }
  };
  socket.onclose = () => {
    if (room && sessionId === currentSession) captionsRetry = setTimeout(startCaptions, 1000);
  };
}
async function api(url, options) {
  const response = await fetch(url, options);
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Request failed");
  return data;
}
function post(url, body) { return api(url, { method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify(body) }); }
function render(doc) {
  $("score").textContent = `${doc.score} / 100`;
  $("progress").style.width = `${doc.score}%`;
  $("qualification").textContent = doc.label;
  $("profile").replaceChildren();
  for (const [key, title] of [["city","City"],["area","Locality"],["room_type","Accommodation"],["budget","Monthly budget"],["move_in_date","Move-in timing"],["preferences","Preferences"]]) {
    const row = document.createElement("div"), term = document.createElement("dt"), value = document.createElement("dd");
    term.textContent = title; value.textContent = doc.fields[key] || (key === "preferences" && doc.preferences_answered ? "No specific preferences" : "Not shared");
    row.append(term,value); $("profile").append(row);
  }
  if (doc.turns.length !== transcriptSize || (doc.updated_at && doc.updated_at !== transcriptRevision)) {
    transcriptRevision = doc.updated_at || "";
    transcriptSize = doc.turns.length;
    $("transcript").replaceChildren();
    for (const turn of doc.turns) {
      const row = document.createElement("div"), label = document.createElement("b"), text = document.createElement("span");
      row.className = `turn ${turn.role}`; label.textContent = turn.role === "user" ? "Caller" : "Housr"; text.textContent = turn.content;
      row.append(label,text); $("transcript").append(row);
    }
    $("transcript").scrollTop = $("transcript").scrollHeight;
  }
}
async function ensureSession() {
  if (!sessionId) {
    const doc = await post("/housr/sessions", { line: $("line").value, source: $("source").value, mode: realtimeTrial ? "realtime" : "cascade" });
    sessionId = doc.session_id; render(doc); $("line").disabled = $("source").disabled = true;
  }
}
function controls() {
  $("send").disabled = busy || !!room;
  $("new").disabled = busy || !!room;
  $("call").disabled = busy || !voiceReady;
}
$("sim").onsubmit = async event => {
  event.preventDefault(); if (busy || room) return;
  const text = $("message").value.trim(); if (!text) return;
  busy = true; controls();
  try {
    await ensureSession();
    const result = await post("/housr/turn", {session_id: sessionId, message: text});
    render(result.lead); $("message").value = "";
    $("status").textContent = result.ok ? "Test reply saved" : result.reply;
  } catch (error) { $("status").textContent = error.message; }
  finally { busy = false; controls(); }
};
$("new").onclick = () => {
  stopCaptions(); $("heard").textContent = "";
  sessionId = null; transcriptSize = 0; $("transcript").replaceChildren();
  $("line").disabled = $("source").disabled = false;
  render({ score:0,label:"Waiting for a housing enquiry",fields:{},turns:[] });
  $("status").textContent = "Ready for a new enquiry";
};
async function microphones() {
  const devices = await navigator.mediaDevices.enumerateDevices();
  const selected = $("mic").value;
  $("mic").replaceChildren(new Option("System default","default"));
  devices.filter(d => d.kind === "audioinput" && d.deviceId !== "default").forEach((d,i) => $("mic").add(new Option(d.label || `Microphone ${i+1}`,d.deviceId)));
  if ([...$("mic").options].some(o => o.value === selected)) $("mic").value = selected;
}
$("mic").onchange = async () => {
  if (room) try { await room.switchActiveDevice("audioinput", $("mic").value); }
  catch (error) { $("status").textContent = error.message; }
};
function disconnected() {
  stopCaptions();
  if (volumeFrame) cancelAnimationFrame(volumeFrame);
  volumeFrame = null; agentAudio = null;
  room = null; $("call").textContent = startCallLabel; $("call").classList.remove("live");
  document.querySelectorAll("audio.housr-audio").forEach(audio => audio.remove());
  $("status").textContent = "Call ended. Requirements are saved."; controls();
}
$("call").onclick = async () => {
  if (busy) return;
  if (room) { await room.disconnect(); return; }
  busy = true; controls();
  try {
    if (realtimeTrial) {
      await ensureSession();
      room = new window.HousrLiveCall({sessionId, post,
        status: text => { $("status").textContent = text; },
        heard: text => { $("heard").textContent = text; }, ended: disconnected});
      $("status").textContent = "Connecting to GPT-Live...";
      await room.start($("mic").value);
      await microphones();
      $("call").textContent = "End call"; $("call").classList.add("live");
      return;
    }
    // LiveKit is only for the original (non-GPT) voice mode: load it on demand.
    if (!(window.LivekitClient || window.LiveKitClient)) {
      await new Promise((resolve, reject) => {
        const tag = document.createElement("script");
        tag.src = "https://cdn.jsdelivr.net/npm/livekit-client@2/dist/livekit-client.umd.min.js";
        tag.onload = resolve; tag.onerror = () => reject(new Error("Voice client could not load. Refresh to try again."));
        document.head.append(tag);
      });
    }
    const LK = window.LivekitClient || window.LiveKitClient;
    if (!LK) throw new Error("Voice client could not load. Refresh to try again.");
    room = new LK.Room(); await room.startAudio();
    await ensureSession();
    $("heard").textContent = "Listening captions will appear here.";
    startCaptions();
    const data = await api(`/housr/token?session_id=${encodeURIComponent(sessionId)}`);
    if (!data.ok) throw new Error(data.detail);
    room.on(LK.RoomEvent.TrackSubscribed, (track, publication) => {
      if (track.kind !== "audio") return;
      const audio = track.attach(); audio.className = "housr-audio"; document.body.append(audio);
      if (publication.trackName !== "background_audio") agentAudio = audio;
      $("status").textContent = "On call. Speak naturally.";
      audio.play().catch(() => { $("status").textContent = "Allow audio playback in your browser."; });
    });
    room.on(LK.RoomEvent.TrackUnsubscribed, track => {
      track.detach().forEach(element => { if (element === agentAudio) agentAudio = null; element.remove(); });
    });
    room.on(LK.RoomEvent.ActiveSpeakersChanged, speakers => {
      const speaking = speakers.some(participant => participant?.isLocal);
      duckAgentAudio(speaking ? 0.12 : 1);
    });
    room.on(LK.RoomEvent.Disconnected, disconnected);
    await room.connect(data.url, data.token);
    await room.localParticipant.setMicrophoneEnabled(true, { deviceId: $("mic").value, echoCancellation:true, noiseSuppression:true, autoGainControl:true });
    await microphones();
    $("call").textContent = "End call"; $("call").classList.add("live");
    $("status").textContent = "On call. Speak when you hear the greeting.";
  } catch (error) {
    stopCaptions();
    if (room) { if (realtimeTrial) room.cleanup(); else await room.disconnect(); }
    room = null; $("status").textContent = "Call failed: " + error.message;
  } finally { busy = false; controls(); }
};
setInterval(async () => {
  if (!sessionId || busy) return;
  try { render(await api(`/housr/sessions/${encodeURIComponent(sessionId)}`)); }
  catch (error) { $("status").textContent = "Could not refresh call: " + error.message; }
}, 2000);
api("/housr/health").then(data => {
  if (realtimeTrial && data.realtime_voice) $("voice-mode").textContent = `Realtime voice · ${data.realtime_voice}`;
  voiceReady = realtimeTrial ? data.realtime_ready : data.voice_ready; controls();
  $("status").textContent = voiceReady ? realtimeTrial ? "Ready for the realtime voice trial" : "Ready to call" : "Voice is not configured. You can test messages below.";
}).catch(error => { $("status").textContent = error.message; });
$("call").textContent = startCallLabel;
$("voice-mode").textContent = realtimeTrial ? "Realtime voice · OpenAI" : "Original voice · STT + AI + voice";
if (realtimeTrial) {
  $("sim").hidden = true;
  $("call-page-link").href = "/housr?mode=realtime";
  $("mode-link").href = "/housr";
  $("mode-link").textContent = "Compare original voice";
}
microphones().catch(() => {});
