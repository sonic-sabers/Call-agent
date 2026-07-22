// Mehman chat front end: posts to /chat, renders bubbles + inline event cards,
// and drives the collapsible demo control panel.
(function () {
  // Stable chat id + guest id kept in localStorage, so a page refresh resumes
  // the same conversation instead of starting a fresh one.
  const rid = () => (crypto.randomUUID ? crypto.randomUUID().slice(0, 8) : String(Date.now()));
  function ensureId(key, prefix) {
    let v = localStorage.getItem(key);
    if (!v) { v = prefix + "-" + rid(); localStorage.setItem(key, v); }
    return v;
  }
  let SESSION = ensureId("mehman_session", "web");
  let GUEST_ID = ensureId("mehman_guest", "guest");
  const messages = document.getElementById("messages");
  const form = document.getElementById("composer");
  const input = document.getElementById("input");
  const subtitle = document.getElementById("subtitle");

  // ---- helpers ------------------------------------------------------------
  function el(tag, cls, html) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (html !== undefined) e.innerHTML = html;
    return e;
  }
  function scroll() {
    messages.scrollTop = messages.scrollHeight;
  }
  function nowHM() {
    try { return new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }); }
    catch (e) { return ""; }
  }
  function bubble(text, who, withTime) {
    const b = el("div", "bubble " + who);
    const t = el("div", "bubble-text");
    t.textContent = text;
    b.appendChild(t);
    if (withTime !== false) {
      const ts = el("div", "bubble-time");
      ts.textContent = nowHM();
      b.appendChild(ts);
    }
    messages.appendChild(b);
    scroll();
    return b;
  }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>]/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c])
    );
  }

  // ---- event card rendering ----------------------------------------------
  function row(label, val, cls) {
    return `<div class="row ${cls || ""}"><span class="muted">${esc(label)}</span><span>${esc(val)}</span></div>`;
  }

  function confirmedCard(b) {
    const card = el("div", "card confirmed");
    card.innerHTML =
      `<h4>✅ Booking confirmed</h4>` +
      row("Booking", b.id) +
      (b.pms_ref ? row("PMS ref", b.pms_ref) : "") +
      row("Guest", b.guest_name) +
      row("Stay", `${b.check_in} → ${b.check_out}`) +
      row("Paid", b.collected, "total");
    messages.appendChild(card);
    scroll();
  }

  // Poll a booking until the Razorpay webhook confirms it, then show the card.
  function pollConfirmation(bookingId, noteEl) {
    let tries = 0;
    const timer = setInterval(async () => {
      tries += 1;
      if (tries > 150) { clearInterval(timer); return; } // ~5 min cap
      try {
        const b = await (await fetch("/bookings/" + encodeURIComponent(bookingId))).json();
        if (b.found && b.is_confirmed) {
          clearInterval(timer);
          if (noteEl) noteEl.textContent = "✓ Payment received";
          confirmedCard(b);
          bubble("Payment received — your booking is confirmed! 🎉", "bot");
        }
      } catch (e) { /* keep polling */ }
    }, 2000);
  }

  function renderCard(evt) {
    const p = evt.payload || {};
    let card;
    switch (evt.kind) {
      case "availability": {
        card = el("div", "card");
        let h = `<h4>Available rooms</h4>`;
        (p.rooms || []).forEach((r) => {
          h += `<div class="room-opt"><div class="name">${esc(r.room_name)}
            ${r.recommended ? '<span class="tag rec">recommended</span>' : ""}
            ${r.last_room ? '<span class="tag last">last room</span>' : ""}</div>
            <div class="muted">${esc(r.feature)} · ${esc(r.room_subtotal)} for ${p.occupancy} guest(s)</div></div>`;
        });
        card.innerHTML = h;
        break;
      }
      case "quote": {
        card = el("div", "card");
        let h = `<h4>${esc(p.room_name)} · ${esc(p.nights)} night(s)</h4>`;
        h += row("Room charges", p.room_subtotal);
        if (p.offer_discount_paise) h += row("Offer " + (p.offer_code || ""), "− " + p.offer_discount);
        (p.upsell_lines || []).forEach((u) => (h += row(u.name, u.total)));
        h += row(`GST (${p.gst_rate_pct}%)`, p.gst);
        h += row("Grand total", p.grand_total, "total");
        card.innerHTML = h;
        break;
      }
      case "hold_placed": {
        card = el("div", "card warn");
        card.innerHTML =
          `<h4>Room held (15 min)</h4>` +
          row("Room", p.room_name) +
          row("Total", p.grand_total) +
          row("Due now", p.amount_due) +
          `<div class="muted">Payment ${esc(p.payment_kind)} · not confirmed until paid</div>`;
        break;
      }
      case "payment_link": {
        const rzp = /rzp\.io|razorpay/.test(p.url || "");
        card = el("div", "card pay-card");
        card.innerHTML =
          `<h4>${rzp ? "🔒 Razorpay — secure payment" : "Payment"}</h4>` +
          row(p.purpose === "deposit" ? "Deposit due" : "Amount due", p.amount) +
          `<a class="pay-btn" href="${esc(p.url)}" target="_blank" rel="noopener">Pay ${esc(p.amount)} securely</a>` +
          `<div class="muted pay-note">${
            p.awaiting ? "⏳ Waiting for payment… the booking confirms once Razorpay reports it."
                       : (rzp ? "Opens the Razorpay test checkout." : "Mock payment link (demo).")
          }</div>`;
        if (p.awaiting && p.booking_id) {
          pollConfirmation(p.booking_id, card.querySelector(".pay-note"));
        }
        break;
      }
      case "directions": {
        card = el("div", "card dir-card");
        card.innerHTML =
          `<h4>📍 ${esc(p.property_name)}</h4>` +
          `<div class="dir-addr">${esc(p.address)}</div>` +
          (p.check_in_time
            ? `<div class="muted">Check-in ${esc(p.check_in_time)} · Check-out ${esc(p.check_out_time)}</div>`
            : "") +
          `<a class="map-btn" href="${esc(p.maps_url)}" target="_blank" rel="noopener">Open in Google Maps ↗</a>`;
        break;
      }
      case "booking_confirmed": {
        card = el("div", "card confirmed");
        const inv = p.invoice || {};
        card.innerHTML =
          `<h4>✅ Booking confirmed</h4>` +
          row("Booking", p.booking_id) +
          row("PMS ref", p.pms_ref) +
          row("Guest", p.guest_name) +
          row("Stay", `${p.check_in} → ${p.check_out}`) +
          row("Invoice", inv.invoice_no || "") +
          row("Paid", p.grand_total, "total");
        break;
      }
      case "fully_settled":
        card = el("div", "card confirmed");
        card.innerHTML = `<h4>✅ Fully settled</h4>` + row("Booking", p.booking_id);
        break;
      case "payment_failed":
        card = el("div", "card warn");
        card.innerHTML = `<h4>Payment failed</h4><div class="muted">Room still held — we can retry.</div>`;
        break;
      case "payment_abandoned":
        card = el("div", "card warn");
        card.innerHTML = `<h4>Payment pending</h4>` +
          (p.fresh_link ? `<button class="pay-btn">Fresh payment link</button>` : "") +
          `<div class="muted">Room held until ${esc(p.hold_expires_at)}</div>`;
        if (p.fresh_link)
          card.querySelector(".pay-btn").addEventListener("click", () =>
            send("Let's try the payment again.")
          );
        break;
      case "pms_retry":
        card = el("div", "card warn");
        card.innerHTML = `<h4>Confirmation pending</h4><div class="muted">Payment received; confirmation within 15 min.</div>`;
        break;
      case "hold_released":
      case "concurrent_conflict": {
        card = el("div", "card handoff");
        let h = `<h4>Room no longer available</h4>`;
        (p.alternatives || []).forEach((a) => {
          h += `<div class="room-opt"><div class="name">${esc(a.room_name)}</div>
            <div class="muted">${esc(a.feature)} · ${esc(a.room_subtotal)}</div></div>`;
        });
        card.innerHTML = h;
        break;
      }
      case "handoff":
        card = el("div", "card handoff");
        card.innerHTML =
          `<h4>👤 Handed to duty manager</h4>` +
          row("Issue", p.issue) +
          row("Sentiment", p.sentiment) +
          (p.room ? row("Room", p.room) : "") +
          (p.booking_value ? row("Booking value", p.booking_value) : "");
        break;
      case "cancelled":
        card = el("div", "card warn");
        card.innerHTML =
          `<h4>Booking cancelled</h4>` + row("Charge", p.charge) + row("Refund", p.refund) +
          `<div class="muted">${esc(p.reason)}</div>`;
        break;
      case "refund_flow":
        card = el("div", "card warn");
        card.innerHTML = `<h4>Refund started</h4>` + row("Estimated refund", p.refund);
        break;
      default:
        return; // unknown/quiet events aren't rendered
    }
    messages.appendChild(card);
    scroll();
  }

  // ---- send flow ----------------------------------------------------------
  let busy = false;
  async function send(text) {
    if (busy || !text.trim()) return;
    busy = true;
    bubble(text, "user");
    const typing = el("div", "bubble bot typing", "Mehman is typing…");
    messages.appendChild(typing);
    scroll();
    try {
      const res = await fetch("/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: text, session_id: SESSION, guest_id: GUEST_ID }),
      });
      const data = await res.json();
      typing.remove();
      if (!data.openai_ready) subtitle.textContent = "⚠ add OPENAI_API_KEY to .env";
      (data.events || []).forEach(renderCard);
      if (data.reply) bubble(data.reply, "bot");
    } catch (err) {
      typing.remove();
      bubble("Network error — is the server running?", "bot");
    } finally {
      busy = false;
      input.focus();
    }
  }

  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const text = input.value;
    input.value = "";
    send(text);
  });

  // ---- demo control panel -------------------------------------------------
  document.getElementById("panel-toggle").addEventListener("click", () =>
    document.getElementById("panel").classList.toggle("hidden")
  );

  async function control(body) {
    await fetch("/demo/control", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  }

  document.querySelectorAll("#seg-outcome button").forEach((btn) =>
    btn.addEventListener("click", () => {
      document.querySelectorAll("#seg-outcome button").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      control({ payment_outcome: btn.dataset.outcome });
    })
  );
  document.getElementById("pms-fail").addEventListener("change", (e) =>
    control({ pms_fail_next: e.target.checked })
  );
  document.getElementById("concurrent").addEventListener("change", (e) =>
    control({ concurrent_last_room: e.target.checked })
  );
  document.getElementById("reset-btn").addEventListener("click", async () => {
    await fetch("/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "", session_id: SESSION }),
    });
    // Start a brand-new chat: fresh ids so the old transcript stays stored.
    SESSION = "web-" + rid();
    GUEST_ID = "guest-" + rid();
    localStorage.setItem("mehman_session", SESSION);
    localStorage.setItem("mehman_guest", GUEST_ID);
    messages.innerHTML = "";
    greet();
  });

  // ---- boot ---------------------------------------------------------------
  function greet() {
    bubble(
      "Namaste! 🙏 I'm Mehman. Looking for a stay in Cherrapunji, Agartala, or Coorg? Tell me your dates and how many guests.",
      "bot"
    );
  }

  async function boot() {
    // Resume the stored transcript for this session if one exists.
    try {
      const doc = await (await fetch("/conversations/" + encodeURIComponent(SESSION))).json();
      const turns = (doc && doc.turns) || [];
      if (turns.length) {
        turns.forEach((t) => bubble(t.content, t.role === "user" ? "user" : "bot", false));
      } else {
        greet();
      }
    } catch (err) {
      greet();
    }
    input.focus();
  }
  boot();
})();
