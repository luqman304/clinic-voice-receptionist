"""Break each outside service on purpose."""

from receptionist.settings import load
from scripts import provision

from .test_rules import SLOT
from .test_scripted_calls import book


def test_calendar_disconnected(line):
    """The acceptance test: stop offering times, take a message, show the failure in the log, tell the staff."""
    line.v.faults["calendar"] = 401
    c = line.ring()
    offer = c.tool("check_availability", service="checkup")
    assert (
        offer["status"] == "calendar_unavailable" and "slots" not in offer and "take a message" in offer["instruction"]
    )
    assert (
        c.tool("book_appointment", service="checkup", slot_id=SLOT, name="Marie Durand", sms_ok=True)["status"]
        == "calendar_unavailable"
    )
    assert (
        c.tool("take_message", message="Would like a check-up on Thursday", name="Marie Durand", urgent=False)["status"]
        == "saved"
    )
    row = c.hang_up("booking")
    line.settle()
    assert row["outcome"] == "message taken" and "HTTP 401" in row["errors"] and line.booked() == []
    assert "HTTP 401" in line.v.sheets["Calls"][2][12]
    assert any("calendar cannot be reached" in m["body"] and m["to"] == "+33633333333" for m in line.v.sms)
    assert line.http.get("/health").status_code == 503
    line.v.faults.clear()
    line.settle()
    assert line.http.get("/health").status_code == 200 and any("works again" in m["body"] for m in line.v.sms)
    assert line.ring().tool("check_availability", service="checkup")["status"] == "ok"


def test_calendar_saved_the_event_but_never_answered(line):
    """The caller was told it failed, so no ghost appointment may stay behind."""
    c = line.ring()
    real, line.v.faults["calendar"] = line.desk.google.busy, "after"
    line.desk.google.busy = lambda calendars, a, b: {k: [] for k in calendars}
    line.desk.google.http.timeout = 0.5
    assert (
        c.tool("book_appointment", service="checkup", slot_id=SLOT, name="Marie Durand", sms_ok=True)["status"]
        == "calendar_unavailable"
    )
    assert len(line.v.events) == 1
    line.v.faults.clear()
    line.desk.google.busy = real
    line.settle()
    assert line.v.events == {} and line.booked() == [] and not [m for m in line.v.sms if "confirmed" in m["body"]]


def test_sms_down_is_retried_and_reported(make_line):
    line = make_line(SLACK_WEBHOOK_URL="")
    line = make_line(SLACK_WEBHOOK_URL=line.v.url + "/slack")
    line.v.faults["twilio"] = 503
    c = line.ring()
    assert book(c, "Marie Durand")[1]["status"] == "booked"
    line.worker.tick()
    line.worker.tick()
    assert line.v.sms == [] and any("sms problem" in t for t in line.v.slack_posts)
    line.v.faults.clear()
    line.settle()
    assert [m["body"].count("confirmed") for m in line.v.sms if m["to"] == "+33601020304"] == [1]


def test_wrong_number_is_not_retried_forever(line):
    line.store.enqueue("sms:x", "sms", {"to": "12", "body": "hello"})
    line.settle()
    assert line.store.one("SELECT status, attempts FROM outbox WHERE dedupe='sms:x'") == {
        "status": "failed",
        "attempts": 1,
    }


def test_sheet_down_keeps_the_record(line):
    line.v.faults["sheetsapi"] = 500
    c = line.ring()
    c.hang_up("question")
    line.settle()
    assert line.store.one("SELECT finished FROM calls")["finished"] == 1
    line.v.faults.clear()
    line.settle()
    assert line.v.sheets["Calls"][2][13] == c.id


def test_transfer_that_does_not_connect(line):
    c = line.ring()
    c.transfer(connects=False)
    c.tool("take_message", message="Please call back", urgent=True)
    row = c.hang_up("urgent")
    line.settle()
    assert row["review"] == "transfer failed" and row["outcome"] == "message taken"
    assert any("did NOT connect" in m["body"] for m in line.v.sms)


def test_urgent_words_the_agent_ignored(line):
    c = line.ring()
    c.lines.append("Agent: Is this an emergency?")
    assert c.hang_up()["review"] == ""
    d = line.ring()
    d.says("J'ai une douleur insupportable")
    assert d.hang_up()["review"] == "possible urgent call missed"
    line.settle()
    assert sum("was not transferred" in m["body"] for m in line.v.sms) == 1


def test_our_own_bug_never_sounds_like_success(line, monkeypatch):
    monkeypatch.setattr(line.desk, "check_availability", lambda *_: 1 / 0)
    c = line.ring()
    assert c.tool("check_availability", service="checkup")["status"] == "error"
    line.settle()
    assert any("hit an error" in m["body"] for m in line.v.sms)


def test_bad_call_analysis_is_flagged(line):
    assert line.ring().hang_up(intent="buy a boat")["review"] == "intent unclear"


def test_provisioning(line, capsys):
    ids = provision.main(line.env)
    paths = [p for _, p, _ in line.v.retell_log]
    assert paths == ["/create-retell-llm", "/create-agent", "/update-phone-number/+33180000000"]
    number = line.v.retell_log[2][2]
    assert number["inbound_agents"][0]["agent_id"] == ids["agent"] and number["outbound_agents"] == []
    env = dict(line.env, TWILIO_AUTH_TOKEN="")
    assert load(env).missing() == ["TWILIO_AUTH_TOKEN"]
