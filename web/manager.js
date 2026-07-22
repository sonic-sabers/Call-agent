// Mock duty-manager console: polls /handoffs and renders full context so the
// manager can take over without asking the guest to repeat anything.
(function () {
  const queue = document.getElementById("queue");
  const empty = document.getElementById("empty");
  const openCount = document.getElementById("open-count");

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>]/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c])
    );
  }

  function threadHtml(msgs) {
    if (!msgs || !msgs.length) return "";
    return (
      `<div class="ho-thread">` +
      msgs
        .map(
          (m) =>
            `<div class="m"><span class="who">${m.role === "user" ? "Guest" : "Mehman"}:</span> ${esc(m.content)}</div>`
        )
        .join("") +
      `</div>`
    );
  }

  function card(h) {
    const g = h.guest || {};
    const div = document.createElement("div");
    div.className = "ho" + (h.status === "taken" ? " taken" : "");
    div.innerHTML =
      `<div class="ho-top">
         <div><span class="ho-guest">${esc(g.name || "Guest")}</span>
           <span class="ho-sentiment s-${esc(h.sentiment)}">${esc(h.sentiment)}</span></div>
         <div class="ho-time">${esc(h.handed_off_at)}</div>
       </div>
       <div class="ho-issue">"${esc(h.issue)}"</div>
       <div class="ho-meta">
         ${g.phone ? `<span>📞 <b>${esc(g.phone)}</b></span>` : ""}
         ${g.loyalty_tier ? `<span>Tier: <b>${esc(g.loyalty_tier)}</b></span>` : ""}
         ${h.room ? `<span>Room: <b>${esc(h.room)}</b></span>` : ""}
         ${h.booking_id ? `<span>Booking: <b>${esc(h.booking_id)}</b></span>` : ""}
         ${h.booking_value ? `<span>Value: <b>${esc(h.booking_value)}</b></span>` : ""}
       </div>
       ${threadHtml(h.recent_messages)}
       <div class="ho-action"></div>`;
    const action = div.querySelector(".ho-action");
    if (h.status === "taken") {
      action.innerHTML = `<span class="taken-by">✔ Taken over by ${esc(h.taken_by)}</span>`;
    } else {
      const btn = document.createElement("button");
      btn.className = "take-btn";
      btn.textContent = "Take over";
      btn.addEventListener("click", async () => {
        await fetch("/handoffs/resolve", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ handoff_id: h.id, manager: "Duty Manager" }),
        });
        refresh();
      });
      action.appendChild(btn);
    }
    return div;
  }

  async function refresh() {
    try {
      const res = await fetch("/handoffs");
      const data = await res.json();
      const items = data.handoffs || [];
      const open = items.filter((h) => h.status === "open").length;
      openCount.textContent = open;
      queue.querySelectorAll(".ho").forEach((n) => n.remove());
      empty.style.display = items.length ? "none" : "block";
      items.forEach((h) => queue.appendChild(card(h)));
    } catch (err) {
      /* server not up yet — retry on next tick */
    }
  }

  refresh();
  setInterval(refresh, 2500); // live-ish polling
})();
