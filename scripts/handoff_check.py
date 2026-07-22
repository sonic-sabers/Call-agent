"""Phase 8 check: an escalation reaches the duty-manager queue with full context.

Uses FastAPI's in-process TestClient so the tool call and the HTTP endpoints
share the same HANDOFFS state. Run: PYTHONPATH=. python scripts/handoff_check.py
"""

from __future__ import annotations

from fastapi.testclient import TestClient

import app.tools  # noqa: F401
from app.main import app
from app.registry import REGISTRY
from app.session import SESSIONS


def main() -> None:
    client = TestClient(app)

    # Seed a session as if a booking + angry message happened.
    ctx = SESSIONS.get_or_create("mgr-demo")
    ctx.guest = {"name": "Riya Sharma", "phone": "+91-98100-11223", "loyalty_tier": "gold"}
    ctx.messages = [
        {"role": "user", "content": "The AC in our room is not working and it's sweltering!"},
        {"role": "assistant", "content": "I'm so sorry, Riya. Let me get our duty manager on this right away."},
    ]

    res = REGISTRY.dispatch("escalate_human", {
        "issue": "AC not working in room, guest very uncomfortable",
        "sentiment": "angry",
    }, ctx)
    assert res["ok"], res
    print("escalate_human ok; handoff id:", res["handoff"]["id"])

    # Manager console pulls the queue.
    q = client.get("/handoffs").json()["handoffs"]
    assert len(q) == 1, q
    h = q[0]
    print("queue entry ->",
          "guest:", h["guest"]["name"],
          "| tier:", h["guest"]["loyalty_tier"],
          "| sentiment:", h["sentiment"],
          "| thread msgs:", len(h["recent_messages"]))
    assert h["status"] == "open"
    assert h["sentiment"] == "angry"
    assert h["guest"]["name"] == "Riya Sharma"
    assert any("AC" in m["content"] for m in h["recent_messages"]), "context/thread missing"

    # Manager takes over.
    r = client.post("/handoffs/resolve", json={"handoff_id": h["id"]}).json()
    assert r["ok"], r
    q2 = client.get("/handoffs").json()["handoffs"]
    assert q2[0]["status"] == "taken" and q2[0]["taken_by"] == "Duty Manager"
    print("taken over by:", q2[0]["taken_by"])

    # Console page serves.
    page = client.get("/manager")
    assert page.status_code == 200 and "Duty Manager Console" in page.text
    print("/manager serves OK")
    print("\nHANDOFF OK — full context delivered, no repetition needed, take-over works.")


if __name__ == "__main__":
    main()
