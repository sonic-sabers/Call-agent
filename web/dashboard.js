// Ops dashboard: three live tabs (bookings, conversations, handoffs), each
// polled every few seconds from its endpoint.
(function () {
  const $ = (id) => document.getElementById(id);
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>]/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c])
    );
  }

  // ---- tabs ---------------------------------------------------------------
  document.querySelectorAll(".tab").forEach((btn) =>
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $("panel-" + btn.dataset.tab).classList.add("active");
    })
  );

  // ---- bookings -----------------------------------------------------------
  const STATE_CLASS = {
    FullySettled: "b-green", BalancePaid: "b-green", DepositPaid: "b-green",
    BalanceScheduled: "b-green", HoldPlaced: "b-amber", DepositPending: "b-amber",
    Quoted: "b-grey", Enquired: "b-grey", PaymentFailed: "b-red",
    HoldReleased: "b-red", Cancelled: "b-red", NoShow: "b-red",
    RefundFlow: "b-amber", Abandoned: "b-grey",
  };
  function metric(label, value, accent) {
    return `<div class="metric ${accent ? "accent" : ""}"><div class="label">${esc(label)}</div><div class="value">${esc(value)}</div></div>`;
  }
  function upsellChips(ups) {
    if (!ups || !ups.length) return `<span class="chip none">none</span>`;
    return `<div class="chips">` + ups.map((u) => `<span class="chip">${esc(u.name)} · ${esc(u.amount)}</span>`).join("") + `</div>`;
  }
  function paymentCell(b) {
    if (!b.payment_kind) return `<span class="sub">—</span>`;
    let s = esc(b.payment_kind);
    if (b.retry_queued) s += ` <span class="badge b-amber">confirm pending</span>`;
    if (b.outstanding && b.outstanding !== "Rs. 0")
      s += `<div class="sub">outstanding ${esc(b.outstanding)}${b.balance_due_date ? " · due " + esc(b.balance_due_date) : ""}</div>`;
    return s;
  }
  function bookingRow(b) {
    const cls = STATE_CLASS[b.state] || "b-grey";
    return `<tr>
      <td><span class="mono">${esc(b.id)}</span>${b.pms_ref ? `<div class="sub">${esc(b.pms_ref)}</div>` : ""}</td>
      <td>${esc(b.guest_name)}<div class="sub">${esc(b.guest_phone)}</div></td>
      <td>${esc(b.room_name)}<div class="sub">${esc(b.property_name)}</div><div class="sub">${esc(b.check_in)} → ${esc(b.check_out)} · ${esc(b.occupancy)}g</div></td>
      <td><span class="badge ${cls}">${esc(b.state)}</span></td>
      <td>${paymentCell(b)}</td>
      <td class="num">${esc(b.grand_total)}</td>
      <td class="num">${esc(b.collected)}</td>
      <td>${upsellChips(b.upsells)}</td></tr>`;
  }
  async function refreshBookings() {
    const d = await (await fetch("/bookings")).json();
    const s = d.summary || {};
    $("metrics").innerHTML =
      metric("Bookings", s.total_bookings) + metric("Confirmed", s.confirmed) +
      metric("Collected", s.collected) + metric("Booking value", s.gross_booking_value) +
      metric("Upsell revenue", s.upsell_revenue, true) +
      metric("Upsell attach", (s.upsell_attach_rate_pct || 0) + "%", true);
    $("by-property").innerHTML = (d.by_property || []).length
      ? d.by_property.map((p) => `<tr><td>${esc(p.property_name)}<div class="sub">${esc(p.bookings)} enquiries</div></td><td class="num">${esc(p.confirmed)}</td><td class="num">${esc(p.collected)}</td><td class="num">${esc(p.upsell_revenue)}</td><td class="num">${esc(p.attach_rate_pct)}%</td></tr>`).join("")
      : `<tr><td colspan="5" class="sub">No confirmed bookings yet.</td></tr>`;
    $("upsell-breakdown").innerHTML = (d.upsell_breakdown || []).length
      ? d.upsell_breakdown.map((u) => `<tr><td>${esc(u.name)}</td><td class="num">${esc(u.count)}</td><td class="num">${esc(u.take_rate_pct)}%</td><td class="num">${esc(u.revenue)}</td></tr>`).join("")
      : `<tr><td colspan="4" class="sub">No upsells taken yet.</td></tr>`;
    const list = d.bookings || [];
    $("empty-bookings").style.display = list.length ? "none" : "block";
    $("rows").innerHTML = list.map(bookingRow).join("");
    $("c-bookings").textContent = list.length || "";
  }

  // ---- conversations ------------------------------------------------------
  function convoCard(c) {
    const who = c.guest_name || c.session_id;
    const turns = (c.turns || [])
      .map((t) => `<div class="t ${t.role === "user" ? "u" : "a"}"><b>${t.role === "user" ? "Guest" : "Mehman"}:</b> ${esc(t.content)}</div>`)
      .join("");
    return `<div class="convo">
      <div class="convo-head">
        <div><span class="convo-who">${esc(who)}</span> <span class="sub">${esc(c.message_count)} msgs</span></div>
        <div class="sub">${esc(c.updated_at || "")}</div>
      </div>
      <div class="convo-last">${esc(c.last_role === "user" ? "Guest" : "Mehman")}: ${esc(c.last_message || "")}</div>
      <details><summary>View transcript</summary><div class="thread">${turns}</div></details>
    </div>`;
  }
  async function refreshConvos() {
    const d = await (await fetch("/conversations")).json();
    const list = d.conversations || [];
    $("empty-convos").style.display = list.length ? "none" : "block";
    $("convos").innerHTML = list.map(convoCard).join("");
    $("c-conversations").textContent = list.length || "";
  }

  // ---- handoffs -----------------------------------------------------------
  function handoffCard(h) {
    const g = h.guest || {};
    const st = h.status === "taken"
      ? `<span class="badge b-green">taken · ${esc(h.taken_by || "")}</span>`
      : `<span class="badge b-red">open</span>`;
    return `<div class="convo">
      <div class="convo-head">
        <div><span class="convo-who">${esc(g.name || "Guest")}</span>
          <span class="badge s-${esc(h.sentiment)}">${esc(h.sentiment)}</span></div>
        <div>${st}</div>
      </div>
      <div class="convo-last">"${esc(h.issue || "")}"</div>
      <div class="sub">${g.phone ? esc(g.phone) + " · " : ""}${h.room ? "Room: " + esc(h.room) + " · " : ""}${h.booking_value ? "Value: " + esc(h.booking_value) : ""}</div>
    </div>`;
  }
  async function refreshHandoffs() {
    const d = await (await fetch("/handoffs")).json();
    const list = d.handoffs || [];
    $("empty-handoffs").style.display = list.length ? "none" : "block";
    $("handoffs").innerHTML = list.map(handoffCard).join("");
    const open = list.filter((h) => h.status === "open").length;
    $("c-handoffs").textContent = open || "";
  }

  async function refresh() {
    try { await Promise.all([refreshBookings(), refreshConvos(), refreshHandoffs()]); }
    catch (e) { /* waking/unreachable — retry next tick */ }
  }
  refresh();
  setInterval(refresh, 3000);
})();
