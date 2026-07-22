// Bookings/ops dashboard: polls /bookings and renders metrics + a live table
// of reservations, payments, and the upsells taken on each.
(function () {
  const rowsEl = document.getElementById("rows");
  const emptyEl = document.getElementById("empty");
  const metricsEl = document.getElementById("metrics");

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>]/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c])
    );
  }

  // State -> badge colour.
  const STATE_CLASS = {
    FullySettled: "b-green", BalancePaid: "b-green", DepositPaid: "b-green",
    BalanceScheduled: "b-green", HoldPlaced: "b-amber", DepositPending: "b-amber",
    Quoted: "b-grey", Enquired: "b-grey",
    PaymentFailed: "b-red", HoldReleased: "b-red", Cancelled: "b-red",
    NoShow: "b-red", RefundFlow: "b-amber", Abandoned: "b-grey",
  };

  function metric(label, value, accent) {
    return `<div class="metric ${accent ? "accent" : ""}">
      <div class="label">${esc(label)}</div><div class="value">${esc(value)}</div></div>`;
  }

  function renderMetrics(s) {
    metricsEl.innerHTML =
      metric("Bookings", s.total_bookings) +
      metric("Confirmed", s.confirmed) +
      metric("Collected", s.collected) +
      metric("Booking value", s.gross_booking_value) +
      metric("Upsell revenue", s.upsell_revenue, true) +
      metric("Upsell attach", s.upsell_attach_rate_pct + "%", true);
  }

  function upsellChips(ups) {
    if (!ups || !ups.length) return `<span class="chip none">none</span>`;
    return (
      `<div class="chips">` +
      ups.map((u) => `<span class="chip">${esc(u.name)} · ${esc(u.amount)}</span>`).join("") +
      `</div>`
    );
  }

  function paymentCell(b) {
    if (!b.payment_kind) return `<span class="sub">—</span>`;
    let s = `${esc(b.payment_kind)}`;
    if (b.retry_queued) s += ` <span class="badge b-amber">confirm pending</span>`;
    if (b.outstanding && b.outstanding !== "Rs. 0")
      s += `<div class="sub">outstanding ${esc(b.outstanding)}${b.balance_due_date ? " · due " + esc(b.balance_due_date) : ""}</div>`;
    return s;
  }

  function row(b) {
    const cls = STATE_CLASS[b.state] || "b-grey";
    return `<tr>
      <td><span class="mono">${esc(b.id)}</span>${b.pms_ref ? `<div class="sub">${esc(b.pms_ref)}</div>` : ""}</td>
      <td>${esc(b.guest_name)}<div class="sub">${esc(b.guest_phone)}</div></td>
      <td>${esc(b.room_name)}<div class="sub">${esc(b.property_name)}</div>
          <div class="sub">${esc(b.check_in)} → ${esc(b.check_out)} · ${esc(b.occupancy)}g</div></td>
      <td><span class="badge ${cls}">${esc(b.state)}</span></td>
      <td>${paymentCell(b)}</td>
      <td class="num">${esc(b.grand_total)}</td>
      <td class="num">${esc(b.collected)}</td>
      <td>${upsellChips(b.upsells)}</td>
    </tr>`;
  }

  const byPropEl = document.getElementById("by-property");
  const upsellEl = document.getElementById("upsell-breakdown");

  function renderByProperty(list) {
    if (!list || !list.length) {
      byPropEl.innerHTML = `<tr><td colspan="5" class="sub">No confirmed bookings yet.</td></tr>`;
      return;
    }
    byPropEl.innerHTML = list
      .map(
        (p) => `<tr>
          <td>${esc(p.property_name)}<div class="sub">${esc(p.bookings)} enquiries</div></td>
          <td class="num">${esc(p.confirmed)}</td>
          <td class="num">${esc(p.collected)}</td>
          <td class="num">${esc(p.upsell_revenue)}</td>
          <td class="num">${esc(p.attach_rate_pct)}%</td>
        </tr>`
      )
      .join("");
  }

  function renderUpsells(list) {
    if (!list || !list.length) {
      upsellEl.innerHTML = `<tr><td colspan="4" class="sub">No upsells taken yet.</td></tr>`;
      return;
    }
    upsellEl.innerHTML = list
      .map(
        (u) => `<tr>
          <td>${esc(u.name)}</td>
          <td class="num">${esc(u.count)}</td>
          <td class="num">${esc(u.take_rate_pct)}%</td>
          <td class="num">${esc(u.revenue)}</td>
        </tr>`
      )
      .join("");
  }

  async function refresh() {
    try {
      const res = await fetch("/bookings");
      const data = await res.json();
      renderMetrics(data.summary || {});
      renderByProperty(data.by_property || []);
      renderUpsells(data.upsell_breakdown || []);
      const list = data.bookings || [];
      emptyEl.style.display = list.length ? "none" : "block";
      rowsEl.innerHTML = list.map(row).join("");
    } catch (err) {
      /* server waking or unreachable — retry next tick */
    }
  }

  refresh();
  setInterval(refresh, 3000);
})();
