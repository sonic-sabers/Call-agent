"use strict";
// GPT-Live media travels over WebRTC; the project key stays on the API server.
// Caller-silence follow-ups, measured from when Housr last finished speaking or the caller last spoke.
const SILENCE_STEPS = [
  {at: 10000, text: "The caller has been silent for about 10 seconds. In their language, in one short natural sentence, check they are still there and gently repeat the pending question. Do not invent anything."},
  {at: 20000, text: "The caller is still silent after 20 seconds. In their language, in one short sentence, say you are still here and they can answer whenever ready. Do not repeat the same words as before."},
  {at: 30000, text: "The caller has been silent for 30 seconds. In their language, say one short polite goodbye: they can call back anytime. Then stop speaking.", last: true},
];

const SERVER_TOOLS = new Set(["search_listings", "get_distances", "record_short_stay", "record_complaint"]);

class HousrLiveCall {
  constructor({sessionId, post, status, heard, ended}) {
    Object.assign(this, {sessionId, post, status, heard, ended});
    this.queue = Promise.resolve(); this.seen = new Set(); this.calls = new Map();
    this.groups = {user: [], assistant: []}; this.origin = Date.now() / 1000;
    this.closed = false; this.finalized = false;
    this.silenceStart = null; this.silenceStep = 0; this.assistantLive = false; this.followupLive = false; this.busy = 0; this.lastLoud = 0;
  }
  send(event) {
    if (this.channel?.readyState !== "open") throw new Error("Voice event connection is closed");
    this.channel.send(JSON.stringify(event));
  }
  async start(deviceId) {
    this.peer = new RTCPeerConnection();
    this.audio = document.createElement("audio");
    this.audio.autoplay = true; this.audio.controls = true; this.audio.className = "housr-audio";
    document.body.append(this.audio);
    this.peer.ontrack = event => {
      this.audio.srcObject = new MediaStream([event.track]);
      this.watchAssistant(this.audio.srcObject);
      this.audio.play().catch(() => this.status("Press play on the audio control to hear Housr."));
    };
    this.peer.onconnectionstatechange = () => {
      if (this.peer.connectionState === "failed") {
        this.cleanup(); this.status("Voice connection failed. Please start a new call.");
      }
    };
    this.stream = await navigator.mediaDevices.getUserMedia({audio: this.constraints(deviceId)});
    this.stream.getAudioTracks().forEach(track => this.peer.addTrack(track, this.stream));
    this.channel = this.peer.createDataChannel("oai-events");
    this.channel.onmessage = ({data}) => {
      let event; try { event = JSON.parse(data); } catch { return; }
      this.queue = this.queue.then(() => this.handle(event)).catch(() => {
        this.status("Could not save a voice update. Please retry before relying on saved requirements.");
      });
    };
    this.channel.onclose = () => {
      if (!this.closed) { this.cleanup(); this.status("Call disconnected before final confirmation."); }
    };
    await this.peer.setLocalDescription(await this.peer.createOffer());
    if (this.peer.iceGatheringState !== "complete") {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => { this.peer.removeEventListener("icegatheringstatechange", check); reject(new Error("Microphone connection timed out")); }, 10000);
        const check = () => {
          if (this.peer.iceGatheringState === "complete") {
            clearTimeout(timer); this.peer.removeEventListener("icegatheringstatechange", check); resolve();
          }
        };
        this.peer.addEventListener("icegatheringstatechange", check); check();
      });
    }
    const result = await this.post(`/housr/realtime/${encodeURIComponent(this.sessionId)}/connect`, {sdp: this.peer.localDescription.sdp});
    await this.peer.setRemoteDescription({type: "answer", sdp: result.transport.sdp});
  }
  watchAssistant(stream) {
    try {
      this.ctx = this.ctx || new (window.AudioContext || window.webkitAudioContext)();
      const analyser = this.ctx.createAnalyser(); analyser.fftSize = 1024;
      this.ctx.createMediaStreamSource(stream).connect(analyser);
      const buf = new Uint8Array(analyser.fftSize);
      clearInterval(this.silenceTimer);
      if (this.silenceStart === null) this.silenceStart = Date.now(); // Do not depend on session.started arriving.
      this.silenceTimer = setInterval(() => {
        analyser.getByteTimeDomainData(buf);
        let sum = 0; for (const v of buf) sum += ((v - 128) / 128) ** 2;
        if (Math.sqrt(sum / buf.length) > 0.01) this.lastLoud = Date.now();
        this.tickSilence();
      }, 250);
    } catch { /* silence follow-ups are best effort */ }
  }
  tickSilence() {
    if (this.closed || this.closing || this.silenceStart === null) return;
    const now = Date.now(), speaking = now - this.lastLoud < 700;
    if (speaking) {
      this.assistantLive = true;
      if (!this.followupLive) this.silenceStart = now; // Hold the clock while Housr answers.
      return;
    }
    if (this.assistantLive) {
      this.assistantLive = false;
      if (this.farewell) { this.disconnect(); return; }
      if (this.followupLive) { this.followupLive = false; return; }
      this.silenceStart = now; this.silenceStep = 0; return;
    }
    if (this.followupLive && !this.assistantLive && now - this.followupAt > 8000) this.followupLive = false; // Model chose silence.
    if (this.busy || this.followupLive || this.farewell) return;
    const step = SILENCE_STEPS[this.silenceStep];
    if (!step || now - this.silenceStart < step.at) return;
    this.silenceStep++; this.followupLive = true; this.followupAt = now;
    this.post(`/housr/realtime/${encodeURIComponent(this.sessionId)}/debug`, {type: "silence_followup", detail: "step " + this.silenceStep}).catch(() => {});
    if (step.last) { this.farewell = true; this.farewellTimer = setTimeout(() => this.disconnect(), 12000); }
    try {
      this.send({type: "response.item.create", item: {type: "message", role: "developer", content: [{type: "input_text", text: step.text}]}});
      this.send({type: "response.create"});
    } catch { this.followupLive = false; }
  }
  constraints(deviceId) {
    return {...(deviceId && deviceId !== "default" ? {deviceId: {exact: deviceId}} : {}), echoCancellation: true, noiseSuppression: true, autoGainControl: true};
  }
  async switchActiveDevice(kind, deviceId) {
    const replacement = await navigator.mediaDevices.getUserMedia({audio: this.constraints(deviceId)});
    try {
      if (this.closed) throw new Error("Call has ended");
      const sender = this.peer.getSenders().find(sender => sender.track?.kind === "audio");
      await sender.replaceTrack(replacement.getAudioTracks()[0]);
      this.stream.getTracks().forEach(track => track.stop()); this.stream = replacement;
    } catch (error) { replacement.getTracks().forEach(track => track.stop()); throw error; }
  }
  async handle(event) {
    if (event.event_id && this.seen.has(event.event_id)) return;
    const base = `/housr/realtime/${encodeURIComponent(this.sessionId)}`;
    // Diagnostics: log every non-delta event so a stuck call can be traced in the server log.
    if (!/transcript\.delta$/.test(event.type || "")) {
      const detail = event.type === "response.event" ? event.event?.type : (event.error?.message || event.message || "");
      this.post(base + "/debug", {type: String(event.type), detail: String(detail || "").slice(0, 300)}).catch(() => {});
    }
    if (event.type === "session.started") { this.status("On call. Speak naturally; you can interrupt."); this.silenceStart = Date.now(); this.silenceStep = 0; }
    else if (event.type === "session.closed") {
      this.finalized = true; this.cleanup(); this.status("Call ended. Voice updates saved.");
    } else if (event.type === "error") this.status(event.error?.message || event.message || "Voice service reported an error.");
    else if (["session.input_transcript.delta", "session.output_transcript.delta"].includes(event.type)) {
      const role = event.type === "session.input_transcript.delta" ? "user" : "assistant";
      if (typeof event.delta !== "string" || !event.delta) return;
      if (role === "user") { this.silenceStart = Date.now(); this.silenceStep = 0; this.followupLive = false; }
      const groups = this.groups[role];
      // Group each speaker independently: full-duplex acknowledgments must not split caller speech.
      let group = groups.find(group => event.start_ms <= group.end + 2000 && event.end_ms >= group.start - 2000);
      if (!group) {
        group = {id: crypto.randomUUID(), start: event.start_ms, end: event.end_ms, fragments: []}; groups.push(group);
      }
      group.fragments.push({text: event.delta, start: event.start_ms, end: event.end_ms});
      group.fragments.sort((a,b) => a.start - b.start);
      group.start = Math.min(group.start, event.start_ms); group.end = Math.max(group.end, event.end_ms);
      const text = group.fragments.map(fragment => fragment.text).join("");
      if (role === "user") this.heard("Heard: " + text);
      await this.post(base + "/events", {role, text, item_id: group.id, created_at: this.origin + group.start / 1000});
    } else if (event.type === "response.event" && event.event?.type === "response.output_item.done") {
      const item = event.event.item;
      if (item?.type !== "function_call") return;
      let output = this.calls.get(item.call_id);
      this.busy++;
      if (!output) {
        try {
          const args = JSON.parse(item.arguments);
          if (item.name === "save_requirements") output = await this.post(base + "/requirements", args);
          else if (item.name === "record_opt_out") output = await this.post(base + "/opt-out", {});
          else if (item.name === "record_escalation") output = await this.post(base + "/escalation", args);
          else if (SERVER_TOOLS.has(item.name)) output = await this.post(`${base}/tools/${item.name}`, {arguments: args});
          else output = {saved: false, reason: "Unknown tool"};
        } catch { output = {saved: false, reason: "Validation or connection error. Do not claim the details were saved."}; }
        this.calls.set(item.call_id, output);
      }
      this.busy = Math.max(0, this.busy - 1); this.silenceStart = Date.now();
      this.send({type: "response.item.create", item: {type: "function_call_output", call_id: item.call_id, output: JSON.stringify(output)}});
      this.send({type: "response.create"});
    }
    if (event.event_id) this.seen.add(event.event_id);
  }
  async disconnect() {
    if (this.closed || this.closing) return;
    this.closing = true;
    this.status("Finishing the call...");
    // Stop capture and local playback immediately, but drain the event channel.
    this.stream?.getTracks().forEach(track => track.stop());
    if (this.audio) this.audio.muted = true;
    if (this.channel?.readyState === "open") {
      this.closeTimer = setTimeout(() => { this.cleanup(); this.status("Call ended; final voice confirmation was not received."); }, 15000);
      this.send({type: "session.close"});
    } else this.cleanup();
  }
  cleanup() {
    if (this.closed) return;
    this.closed = true; clearTimeout(this.closeTimer); clearTimeout(this.farewellTimer); clearInterval(this.silenceTimer); this.ctx?.close().catch(() => {});
    this.stream?.getTracks().forEach(track => track.stop());
    this.channel?.close(); this.peer?.close();
    if (this.audio) { this.audio.srcObject = null; this.audio.remove(); }
    this.ended();
  }
}
window.HousrLiveCall = HousrLiveCall;
