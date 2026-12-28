import threading
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from receptionist import agent, slots
from receptionist.desk import clean_phone, same_person

from .test_scripted_calls import book

PARIS = ZoneInfo("Europe/Paris")
SLOT = "2027-01-06T10:00:00+01:00"


@pytest.mark.parametrize(
    "raw,clean",
    [
        ("06 01 02 03 04", "+33601020304"),
        ("0033 601020304", "+33601020304"),
        ("+33 (0)6 01 02 03 04", "+33601020304"),
        ("+44 20 7946 0000", "+442079460000"),
        ("12", ""),
        (None, ""),
    ],
)
def test_phone(raw, clean):
    assert clean_phone(raw, "33") == clean


@pytest.mark.parametrize(
    "a,b,ok",
    [
        ("marie durand", "Marie Durand", True),
        ("Durand", "Marie Durand", True),
        ("Marie Durant", "Marie Durand", True),
        ("Hélène Lefevre", "Helene Lefèvre", True),
        ("Marie", "Marie Durand", False),
        ("Paul Durand", "Marie Durand", False),
        ("", "Marie Durand", False),
        ("Li Wu", "Li Wa", False),
    ],
)
def test_same_person(a, b, ok):
    assert same_person(a, b) is ok


def test_hours_notice_holidays_and_clock_change(line):
    p, now = line.desk.profile, datetime(2027, 1, 5, 10, 10, tzinfo=PARIS)
    day = [s.strftime("%H:%M") for s in slots.candidates(p, PARIS, now, 60, date(2027, 1, 5), date(2027, 1, 5))]
    assert day[0] == "11:30" and "12:00" not in day and day[-1] == "17:30"  # one hour notice, nothing over lunch
    assert list(slots.candidates(p, PARIS, now, 30, date(2027, 1, 9), date(2027, 1, 10))) == []  # weekend
    assert (
        list(slots.candidates(p, PARIS, datetime(2026, 12, 30, tzinfo=PARIS), 30, date(2027, 1, 1), date(2027, 1, 1)))
        == []
    )
    spring = next(
        slots.candidates(p, PARIS, datetime(2027, 3, 25, tzinfo=PARIS), 30, date(2027, 3, 30), date(2027, 3, 30))
    )
    assert spring.isoformat() == "2027-03-30T09:00:00+02:00"
    assert slots.is_open(p, datetime(2027, 1, 5, 13, 0, tzinfo=PARIS), PARIS) is False


def test_two_callers_at_the_same_moment(line):
    """Twelve callers want 10:00. Two dentists can take it, so exactly two get it."""
    results = []

    def one(i):
        c = line.ring(f"+3360000{i:04d}")
        results.append(
            c.tool("book_appointment", service="checkup", slot_id=SLOT, name=f"Caller Number{i}", sms_ok=True)["status"]
        )

    threads = [threading.Thread(target=one, args=(i,)) for i in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == ["booked"] * 2 + ["slot_taken"] * 10 and len(line.v.events) == 2


def test_repeated_requests_change_nothing(line):
    c = line.ring()
    first, again = (
        c.tool("book_appointment", service="checkup", slot_id=SLOT, name="Marie Durand", sms_ok=True) for _ in range(2)
    )
    assert first["appointment_id"] == again["appointment_id"]
    d = line.ring()
    for _ in range(2):
        assert (
            d.tool("cancel_appointment", appointment_id=first["appointment_id"], name="Marie Durand")["status"]
            == "cancelled"
        )
    c.hang_up()
    c.hang_up()
    line.settle()
    assert len(line.v.events) == 0 and [m["body"].count("confirmed") for m in line.v.sms] == [1, 0]
    assert len(line.v.sheets["Calls"]) == 2


def test_wrong_name_or_number_learns_nothing(line):
    book(line.ring("+33600000001"), "Marie Durand")
    stranger = line.ring("+33699999999")
    wrong_phone, wrong_name = (
        stranger.tool("find_appointment", name="Marie Durand"),
        stranger.tool("find_appointment", name="Paul Martin", phone="0600000001"),
    )
    assert wrong_phone == wrong_name and wrong_phone["status"] == "not_found"
    row = line.booked()[0]
    assert (
        stranger.tool("cancel_appointment", appointment_id=row["id"], name="Paul Martin", phone="0600000001")["status"]
        == "not_found"
    )
    assert len(line.booked()) == 1


def test_bad_input_is_refused(line):
    c = line.ring("")
    assert c.tool("check_availability", service="surgery")["status"] == "unknown_service"
    assert c.tool("check_availability", service="checkup", date="2026-12-01")["status"] == "date_in_past"
    assert (
        c.tool("book_appointment", service="checkup", slot_id="tomorrow", name="A B", phone="0601020304", sms_ok=True)[
            "status"
        ]
        == "unknown_slot"
    )
    assert (
        c.tool(
            "book_appointment",
            service="checkup",
            slot_id="2027-01-06T03:00:00+01:00",
            name="A B",
            phone="0601020304",
            sms_ok=True,
        )["status"]
        == "slot_taken"
    )
    assert (
        c.tool("book_appointment", service="checkup", slot_id=SLOT, name="A B", sms_ok=True)["status"] == "phone_needed"
    )
    saturday = c.tool("check_availability", service="checkup", date="2027-01-09")
    assert saturday["requested_day_free"] is False and "Monday 11 January" in saturday["slots"][0]["say"]


def test_no_text_without_permission(line):
    c = line.ring()
    assert (
        c.tool("book_appointment", service="checkup", slot_id=SLOT, name="Marie Durand", sms_ok=False)[
            "sms_confirmation"
        ]
        is False
    )
    line.settle()
    assert line.v.sms == []


def test_after_hours(make_line):
    line = make_line(now="2027-01-05T21:00:00+01:00")
    c = line.ring()
    assert (
        "closed right now" in c.vars["greeting"]
        and "fermés" in c.vars["greeting"]
        and "Nobody can take the call" in c.vars["urgent_rule"]
    )
    _, done = book(c, "Marie Durand")
    assert done["status"] == "booked"
    c.tool("take_message", message="My tooth was knocked out", name="Marie Durand", urgent=True)
    row = c.hang_up("urgent")
    line.settle()
    assert row["after_hours"] == 1
    text = next(m for m in line.v.sms if m["to"] == "+33622222222")["body"]
    assert "URGENT" in text and "+33601020304" in text and "tooth" not in text


def test_reminder_goes_once_and_never_for_a_cancelled_visit(line):
    book(line.ring("+33600000001"), "Marie Durand", day="2027-01-12")
    book(line.ring("+33600000002"), "Tom Baker", day="2027-01-12")
    due = line.store.rows("SELECT * FROM outbox WHERE kind='reminder'")
    assert [datetime.fromtimestamp(r["next_at"], PARIS).isoformat() for r in due] == ["2027-01-11T10:00:00+01:00"] * 2
    gone = line.booked()[1]
    del line.v.events[gone["calendar"], gone["event_id"]]  # staff deleted Tom's visit in Google Calendar
    line.now = datetime(2027, 1, 11, 10, 1, tzinfo=PARIS)
    line.store.run("UPDATE outbox SET next_at=0 WHERE kind='reminder'")
    line.settle()
    line.settle()
    assert [m["to"] for m in line.v.sms if "reminder" in m["body"]] == ["+33600000001"]


def test_staff_changes_in_the_calendar_win(line):
    book(line.ring("+33600000001"), "Marie Durand")
    row = line.booked()[0]
    event = line.v.events[row["calendar"], row["event_id"]]
    event["start"]["dateTime"], event["end"]["dateTime"] = "2027-01-06T15:00:00+01:00", "2027-01-06T15:30:00+01:00"
    line.settle()
    assert (
        line.ring("+33600000001").tool("find_appointment", name="Marie Durand")["appointments"][0]["when"]
        == "Wednesday 6 January at 3 pm"
    )


def test_only_retell_can_call(line):
    body = {"event": "call_inbound", "call_inbound": {"call_id": "x", "from_number": "+33601020304"}}
    assert line.post("/retell/inbound", body, key="guess").status_code == 401
    assert line.post("/retell/inbound", body, at=time.time() - 600).status_code == 401
    assert line.http.post("/retell/tools/take_message", json={}).status_code == 401
    assert (
        line.http.get("/").status_code == 401 and line.http.get("/calls/x", auth=("staff", "guess")).status_code == 401
    )


def test_staff_pages_and_editable_facts(line):
    c = line.ring()
    c.says("<script>alert(1)</script>")
    c.tool("take_message", message="Call me <b>back</b>", name="Sam", urgent=False)
    c.hang_up()
    who = ("staff", "sandbox-admin")
    page = line.http.get(f"/calls/{c.id}", auth=who).text
    assert "&lt;script&gt;" in page and "<script>" not in page and "Sample data" in page
    token = line.http.get("/facts", auth=who).text.split("name=token value=")[1].split(">")[0]
    assert line.http.post("/facts", auth=who, data={"text": "Check-up: 35 euros", "token": "x"}).status_code == 403
    line.http.post("/facts", auth=who, data={"text": "Check-up: 35 euros {{now}}", "token": token})
    assert line.ring().vars["knowledge"] == "Check-up: 35 euros { {now}}"


def test_agent_definition(line):
    p = agent.llm_payload(line.desk.s, line.desk.briefing())
    names = [t["name"] for t in p["general_tools"]]
    assert len(names) == len(set(names)) == 8 and all(
        t["parameters"]["type"] == "object" for t in p["general_tools"] if t["type"] == "custom"
    )
    used = {w.split("}}")[0] for w in (p["general_prompt"] + p["begin_message"]).split("{{")[1:]} | {"transfer_number"}
    assert used <= set(line.desk.briefing()) and "Never assess symptoms" in p["general_prompt"]


def test_trades_variant(trades):
    c = trades.ring()
    assert c.tool("check_availability", service="repair")["status"] == "postcode_needed"
    assert c.tool("check_availability", service="repair", postcode="69001")["status"] == "outside_area"
    offer = c.tool("check_availability", service="repair", postcode="75011", date="2027-01-06")
    slot = offer["slots"][0]["slot_id"]
    assert (
        c.tool("book_appointment", service="repair", slot_id=slot, name="Ana Diaz", postcode="75011", sms_ok=True)[
            "status"
        ]
        == "address_needed"
    )
    assert (
        c.tool(
            "book_appointment",
            service="repair",
            slot_id=slot,
            name="Ana Diaz",
            postcode="69001",
            address="1 rue X",
            sms_ok=True,
        )["status"]
        == "outside_area"
    )
    done = c.tool(
        "book_appointment",
        service="repair",
        slot_id=slot,
        name="Ana Diaz",
        postcode="75011",
        address="1 rue Exemple",
        sms_ok=True,
    )
    assert done["status"] == "booked"
    c.hang_up("booking")
    trades.now = datetime(2027, 1, 10, 3, 0, tzinfo=PARIS)  # Sunday, three in the morning
    night = trades.ring("+33600000007")
    assert night.vars["transfer_number"] == "+33622222222" and "transfer_urgent at once" in night.vars["urgent_rule"]
    night.transfer()
    assert night.hang_up("urgent")["outcome"] == "transferred"
    trades.settle()
    deals = list(trades.v.deals.values())
    assert (
        [d["dealstage"] for d in deals] == ["appointmentscheduled", "qualifiedtobuy"]
        and "1 rue Exemple, 75011" in deals[0]["description"]
        and "+33600000007" in deals[1]["dealname"]
    )
    trades.settle()
    assert len(trades.v.deals) == 2


def test_lost_end_of_call_is_recovered(line):
    c = line.ring()
    line.v.retell_calls[c.id] = c.data | {
        "call_status": "ended",
        "start_timestamp": 1_800_000_000_000,
        "end_timestamp": 1_800_000_060_000,
        "transcript": "User: hi",
        "call_analysis": {"call_summary": "Said hi."},
    }
    line.store.run("UPDATE calls SET seen_at=0")
    line.settle()
    row = line.store.one("SELECT * FROM calls")
    assert (row["finished"], row["summary"], row["seconds"]) == (1, "Said hi.", 60)
