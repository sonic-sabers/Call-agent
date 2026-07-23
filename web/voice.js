/* Mehman Voice — operator console client.
 * Subscribes to the API event bus (WS /ws), drives the text-sim, connects the
 * mic to LiveKit for a real voice call, flips demo levers, and renders the four
 * panels: live conversation, hard-gate/event feed, booking lifecycle, ops+revenue.
 */
"use strict";

const LIFECYCLE = ["greeting", "discovering", "quoted", "holding", "paid", "confirmed"];
const SESSION_ID = "sim-" + Math.random().toString(36).slice(2, 8);

const $ = (id) => document.getElementById(id);
const el = (tag, cls, html) => { const e = document.createElement(tag); if (cls) e.className = cls; if (html != null) e.innerHTML = html; return e; };
const esc = (s) => String(s == null ? "" : s).replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));

let room = null;           // LiveKit room when a voice call is live
let currentBookingId = null;

/* ---------------- lifecycle rail ---------------- */
function renderLifecycle(active) {
  const ol = $("lifecycle");
  ol.innerHTML = "";
  const idx = LIFECYCLE.indexOf(active);
  LIFECYCLE.forEach((stage, i) => {
    const li = el("li", i < idx ? "done" : i === idx ? "active" : "", stage);
    ol.appendChild(li);
  });
}
function setPhase(phase) {
  const b = $("phaseBadge");
  b.textContent = phase;
  b.className = "phase phase-" + phase;
  renderLifecycle(phase);
}

/* ---------------- transcript ---------------- */
function addMsg(role, text, voice) {
  const t = $("transcript");
  t.querySelector(".empty")?.remove();
  const m = el("div", `msg ${role}${voice ? " voice" : ""}`);
  m.appendChild(el("span", "who", role === "user" ? "Guest" : "Mehman"));
  m.appendChild(document.createTextNode(text));
  t.appendChild(m);
  t.scrollTop = t.scrollHeight;
}

/* ---------------- event feed ---------------- */
function addEvent(cls, title, detail) {
  const f = $("events");
  f.querySelector(".empty")?.remove();
  const e = el("div", `ev ${cls}`);
  e.appendChild(el("div", "ev-t", title));
  if (detail) e.appendChild(el("div", "ev-d", detail));
  f.appendChild(e);
  f.scrollTop = f.scrollHeight;
}

const CARD_LABELS = {
  hold_placed: "🏷 Hold placed", quote: "💰 Quote", payment_link: "🔗 Payment link",
  booking_confirmed: "✅ Booking confirmed", payment_failed: "⚠️ Payment failed",
  payment_abandoned: "🕗 Payment abandoned", pms_retry: "♻️ PMS retry queued",
  hold_released: "❌ Hold released", concurrent_conflict: "⚡ Last room taken",
  hold_refreshed: "🔄 Hold refreshed", fully_settled: "✅ Fully settled",
  cancelled: "🚫 Cancelled", refund_flow: "💸 Refund started",
};

function handleCard(ev) {
  const p = ev.payload || {};
  const label = CARD_LABELS[ev.kind] || ("📋 " + ev.kind);
  const bits = [];
  if (p.room_name) bits.push(p.room_name);
  if (p.amount || p.grand_total) bits.push(p.amount || p.grand_total);
  if (p.url || p.fresh_link) bits.push((p.url || p.fresh_link));
  addEvent("card", label, bits.join(" · "));
  if (p.booking_id) currentBookingId = p.booking_id;
  refreshBookings();
}

/* ---------------- WS bus ---------------- */
function connectBus() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/voice/ws`);
  ws.onopen = () => { $("wsState").textContent = "bus live"; $("wsState").className = "pill pill-on"; };
  ws.onclose = () => {
    $("wsState").textContent = "bus offline"; $("wsState").className = "pill pill-off";
    setTimeout(connectBus, 1500);
  };
  ws.onmessage = (msg) => {
    let ev; try { ev = JSON.parse(msg.data); } catch { return; }
    const p = ev.payload || {};
    switch (ev.kind) {
      case "hello":
        $("stack").textContent = p.stack ? `${p.stack.stt} · ${p.stack.tts} · ${p.stack.llm}` : "stack —";
        setVoiceBadge(p.voice_ready); break;
      case "user": addMsg("user", p.text, p.voice); break;
      case "assistant": addMsg("assistant", p.text, p.voice); break;
      case "tool_call": addEvent("tool", `⚙ ${p.name}`, p.args && Object.keys(p.args).length ? JSON.stringify(p.args) : ""); break;
      case "gate":
        if (ev.payload.gate === "veto") addEvent("veto", `⛔ FSM veto · ${p.tool}`, p.reason);
        else addEvent("guard", `🛡 Guardrail · ${p.guard}`, p.reason); break;
      case "card": handleCard(p); break;   // p == the domain event {kind, payload}
      case "phase": setPhase(p.phase); break;
      case "controls": syncControls(p); break;
      case "call_started": addEvent("card", "📞 Voice call started", p.room || ""); break;
    }
  };
}

function setVoiceBadge(ready) {
  const v = $("voiceState");
  v.textContent = ready ? "voice ready" : "text-sim only";
  v.className = "pill " + (ready ? "pill-on" : "pill-warn");
}

/* ---------------- text sim ---------------- */
async function sendSim() {
  const input = $("simInput");
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  try {
    await fetch("/voice/sim/chat", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: text, session_id: SESSION_ID }),
    });
    // transcript + events arrive over the WS bus; nothing to render here.
  } catch (e) { addEvent("guard", "Sim error", String(e)); }
}

/* ---------------- voice call (LiveKit) ---------------- */
async function toggleCall() {
  const btn = $("callBtn");
  if (room) { await room.disconnect(); room = null; btn.textContent = "🎙 Start voice call"; btn.classList.remove("live"); return; }
  try {
    const roomName = "voice-" + Math.random().toString(36).slice(2, 8);
    const r = await fetch(`/voice/token?identity=guest&room=${roomName}`);
    const data = await r.json();
    if (!data.ok) { addEvent("guard", "Voice unavailable", data.detail || "LiveKit not configured"); return; }
    const LK = window.LivekitClient || window.LiveKitClient;
    room = new LK.Room();
    await room.connect(data.url, data.token);
    await room.localParticipant.setMicrophoneEnabled(true);
    btn.textContent = "⏹ End call"; btn.classList.add("live");
    addEvent("card", "📞 Connected", `room ${roomName} — speak now`);
  } catch (e) { addEvent("guard", "Call failed", String(e)); room = null; }
}

/* ---------------- ops controls ---------------- */
async function control(body) {
  const r = await fetch("/voice/demo/control", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  return r.json();
}
function syncControls(state) {
  document.querySelectorAll("#segPay button").forEach((b) =>
    b.classList.toggle("on", b.dataset.outcome === state.payment_outcome));
  $("pmsFail").classList.toggle("on", !!state.pms_fail_next);
  $("concurrent").classList.toggle("on", !!state.concurrent_last_room);
}

/* ---------------- bookings + revenue ---------------- */
async function refreshBookings() {
  try {
    const data = await (await fetch("/voice/bookings")).json();
    const s = data.summary || {};
    $("mConfirmed").textContent = s.confirmed ?? 0;
    $("mCollected").textContent = s.collected ?? "Rs. 0";
    $("mUpsell").textContent = s.upsell_revenue ?? "Rs. 0";
    $("mAttach").textContent = (s.upsell_attach_rate_pct ?? 0) + "%";
    const body = $("bookingsBody");
    const rows = data.bookings || [];
    if (!rows.length) { body.innerHTML = '<tr class="empty-row"><td colspan="4">No bookings yet.</td></tr>'; }
    else {
      body.innerHTML = "";
      rows.slice(0, 8).forEach((b) => {
        const tr = el("tr");
        tr.innerHTML = `<td>${esc(b.guest_name)}</td><td>${esc(b.room_name)}</td>` +
          `<td><span class="st ${b.is_confirmed ? "paid" : ""}">${esc(b.state)}</span></td>` +
          `<td>${esc(b.grand_total)}</td>`;
        body.appendChild(tr);
      });
    }
    // reflect the active booking in the lifecycle panel
    const active = currentBookingId ? rows.find((b) => b.id === currentBookingId) : rows[0];
    renderBookingCard(active);
  } catch { /* ignore transient */ }
}
function renderBookingCard(b) {
  const c = $("bookingCard");
  if (!b) { c.className = "booking-card empty-card"; c.textContent = "No active booking."; return; }
  c.className = "booking-card";
  c.innerHTML =
    `<div class="bc-row"><span>Guest</span><b>${esc(b.guest_name)}</b></div>` +
    `<div class="bc-row"><span>Room</span><b>${esc(b.room_name)}</b></div>` +
    `<div class="bc-row"><span>Dates</span><b>${esc(b.check_in)} → ${esc(b.check_out)}</b></div>` +
    `<div class="bc-row"><span>State</span><span class="bc-state">${esc(b.state)}</span></div>` +
    `<div class="bc-row"><span>Total</span><b>${esc(b.grand_total)}</b></div>` +
    `<div class="bc-row"><span>Collected</span><b>${esc(b.collected)}</b></div>`;
}

/* ---------------- wire up ---------------- */
$("simSend").onclick = sendSim;
$("simInput").addEventListener("keydown", (e) => { if (e.key === "Enter") sendSim(); });
$("callBtn").onclick = toggleCall;
document.querySelectorAll("#segPay button").forEach((b) =>
  b.onclick = () => control({ payment_outcome: b.dataset.outcome }).then(syncControls));
$("pmsFail").onclick = () => control({ pms_fail_next: !$("pmsFail").classList.contains("on") }).then(syncControls);
$("concurrent").onclick = () => control({ concurrent_last_room: !$("concurrent").classList.contains("on") }).then(syncControls);
$("resetBtn").onclick = async () => {
  await fetch("/voice/reset", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ session_id: SESSION_ID }) });
  $("transcript").innerHTML = '<p class="empty">Session reset. Start again.</p>';
  currentBookingId = null; setPhase("greeting"); addEvent("card", "🔄 Session reset", SESSION_ID);
};

setPhase("greeting");
connectBus();
refreshBookings();
setInterval(refreshBookings, 4000);
