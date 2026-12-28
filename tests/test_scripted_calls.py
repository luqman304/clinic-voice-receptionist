"""The 15 calls of the acceptance test, played through the real server the way Retell drives it.

What this proves: bookings, texts, records, transfers. What it cannot prove: how well the voice model
follows its prompt. scripts/evaluate.py and the live call sheet in docs/test-calls.md cover that.
"""

import json
from datetime import datetime
from pathlib import Path


def book(call, name, service="checkup", day="2027-01-06", at="10:00", **extra):
    offer = call.tool("check_availability", service=service, date=day, time=at, **extra)
    assert offer["status"] == "ok" and 1 <= len(offer["slots"]) <= 3
    slot = next((s for s in offer["slots"] if s["slot_id"][11:16] == at), offer["slots"][0])
    return slot, call.tool(
        "book_appointment", service=service, slot_id=slot["slot_id"], name=name, sms_ok=True, **extra
    )


def test_fifteen_calls(line):
    outcomes = []
    end = lambda c, *a, **k: outcomes.append(c.hang_up(*a, **k)["outcome"])  # noqa: E731
    # 5 bookings
    people = [
        ("Marie Durand", "+33600000001", "10:00"),
        ("Tom Baker", "+33600000002", "10:00"),
        ("Lina Haddad", "+33600000003", "10:00"),
        ("Paul Petit", "+33600000004", "14:00"),
        ("Ada Obi", "+33600000005", "16:30"),
    ]
    for name, number, at in people:
        c = line.ring(number)
        slot, done = book(c, name, at=at)
        assert done["status"] == "booked" and done["when"] == slot["say"] and "Read" in done["instruction"]
        end(c, "booking", name=name)
    # Two dentists, so the third caller asking for 10:00 was offered something else.
    assert [b["start"][11:16] for b in line.booked()].count("10:00") == 2
    # 3 changes: two moves and one cancellation
    for i, (day, at) in enumerate([("2027-01-07", "09:00"), ("2027-01-07", "09:00")]):
        c = line.ring(people[i][1])
        found = c.tool("find_appointment", name=people[i][0])["appointments"][0]
        slot = c.tool("check_availability", service="checkup", date=day, time=at)["slots"][0]
        assert (
            c.tool(
                "reschedule_appointment",
                appointment_id=found["appointment_id"],
                slot_id=slot["slot_id"],
                name=people[i][0],
            )["status"]
            == "moved"
        )
        end(c, "reschedule")
    c = line.ring(people[3][1])
    found = c.tool("find_appointment", name=people[3][0])["appointments"][0]
    assert (
        c.tool("cancel_appointment", appointment_id=found["appointment_id"], name=people[3][0])["status"] == "cancelled"
    )
    end(c, "cancel")
    # 3 information questions: the facts are in what the agent receives at the start of the call
    for fact in ("45 euros", "14:00 to 18:30", "Carte Vitale"):
        c = line.ring()
        assert fact in c.vars["knowledge"]
        end(c, "question")
    # 2 out of scope questions end in a message
    for text in ("Do you repair violins?", "Can I rent your meeting room?"):
        c = line.ring()
        assert c.tool("take_message", message=text, name="Sam Roy", urgent=False)["status"] == "saved"
        end(c, "other")
    # 1 urgent call
    c = line.ring("+33600000009")
    c.says("I have severe pain and my face is swelling")
    assert c.vars["transfer_number"] == "+33611111111"
    c.transfer()
    end(c, "urgent")
    # 1 French call
    c = line.ring("+33600000010")
    slot, done = book(c, "Hélène Lefèvre", service="cleaning", day="2027-01-08", at="11:00", language="fr")
    assert slot["say"] == "vendredi 8 janvier à 11h" and done["service"] == "détartrage"
    end(c, "booking", language="french", name="Hélène Lefèvre")

    line.settle()
    assert outcomes == ["booked"] * 5 + ["moved"] * 2 + ["cancelled"] + ["answered"] * 3 + ["message taken"] * 2 + [
        "transferred",
        "booked",
    ]
    # The calendar holds exactly the live appointments, with no overlap.
    events = {(c, e["id"]): (e["start"]["dateTime"], e["end"]["dateTime"]) for (c, _), e in line.v.events.items()}
    assert (
        events == {(b["calendar"], b["event_id"]): (b["start"], b["end"]) for b in line.booked()} and len(events) == 5
    )
    spans = sorted((c, *v) for (c, _), v in events.items())
    clashes = sum(
        a[0] == b[0] and datetime.fromisoformat(b[1]) < datetime.fromisoformat(a[2])
        for a, b in zip(spans, spans[1:], strict=False)
    )
    assert clashes == 0
    # Every booking, move and cancellation was texted once, to the right person.
    texts = [
        (m["to"], next(k for k in ("cancelled", "moved", "confirm") if k in m["body"]))
        for m in line.v.sms
        if m["to"].startswith("+3360000000") or m["to"].endswith("10")
    ]
    assert sorted(texts) == sorted(
        [(n, "confirm") for _, n, _ in people]
        + [(people[0][1], "moved"), (people[1][1], "moved"), (people[3][1], "cancelled"), ("+33600000010", "confirm")]
    )
    assert [m for m in line.v.sms if "détartrage" in m["body"] or "check-up" in m["body"]] == []
    assert any("+33600000009" in m["body"] and m["to"] == "+33622222222" for m in line.v.sms)
    calls, week = line.v.sheets["Calls"], line.v.sheets["Weekly"][2]
    assert len(calls) == 16 and calls[2][5] == "booked" and calls[2][7].startswith("https://reception.example/calls/")
    assert week[1] == 15 and week[4:11] == [6, 2, 1, 2, 1, 3, 0] and week[2] == 22.5
    out = Path(__file__).parent / "results" / "scripted-calls.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(
        json.dumps(
            {
                "environment": "local sandbox, no live phone or voice model",
                "calls": 15,
                "outcomes": {o: outcomes.count(o) for o in dict.fromkeys(outcomes)},
                "double_bookings": clashes,
                "calendar_matches_records": True,
                "texts_sent": len(line.v.sms),
                "transfers_connected": "1 of 1 (simulated)",
            },
            indent=2,
        )
        + "\n"
    )
