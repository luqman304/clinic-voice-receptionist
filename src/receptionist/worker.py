"""Everything that happens outside a call: sending, retrying, reminders, reports and the self check."""

import json
import logging
import threading
import time
from datetime import UTC, datetime, timedelta

from .services import HubSpot, Retell, ServiceError, Slack, Twilio
from .store import now_iso

CALL_COLUMNS = [
    "Started",
    "Caller",
    "Name",
    "Language",
    "Intent",
    "Outcome",
    "Summary",
    "Transcript",
    "Minutes",
    "Cost (USD)",
    "After hours",
    "Review",
    "Errors",
    "Call id",
    "Sample data",
]
WEEK_COLUMNS = [
    "Week",
    "Calls",
    "Minutes",
    "Cost (USD)",
    "Booked",
    "Moved",
    "Cancelled",
    "Messages",
    "Transferred",
    "Answered",
    "No result",
    "Sample data",
]
OUTCOMES = {
    "booked": 4,
    "moved": 5,
    "cancelled": 6,
    "message taken": 7,
    "transferred": 8,
    "answered": 9,
    "no result": 10,
}
MAX_ATTEMPTS = 8


class Worker:
    def __init__(self, settings, store, desk, google):
        self.s, self.store, self.desk, self.google = settings, store, desk, google
        self.twilio, self.hubspot, self.slack, self.retell = (
            Twilio(settings),
            HubSpot(settings),
            Slack(settings),
            Retell(settings),
        )
        self.stop, self.lock = threading.Event(), threading.Lock()
        self.last = {}
        self.tabs_ready = False

    def loop(self) -> None:
        while not self.stop.wait(float(self.s.get("WORKER_SECONDS", "2"))):
            self.tick()

    def tick(self) -> None:
        with self.lock:
            for job, every in (
                (self.deliver, 0),
                (self.check_calendar, 60),
                (self.sync_calendar, 300),
                (self.finish_lost_calls, 120),
            ):
                if time.time() - self.last.get(job.__name__, 0) >= every:
                    self.last[job.__name__] = time.time()
                    try:
                        job()
                    except Exception as e:  # one broken job must not stop the others
                        logging.exception("worker job failed")
                        self.store.log("", job.__name__, error=f"{type(e).__name__}: {e}")
                        self.alert(job.__name__, f"Background task {job.__name__} failed: {e}")
            self.store.set_setting("worker_seen", str(time.time()))

    # ---- alerts ----
    def alert(self, key: str, text: str, minutes: int = 30) -> None:
        """At most one alert per subject and period. SMS and Slack go out separately, so one failing does not silence the other."""
        period = int(time.time() // (minutes * 60))
        label = f"{self.s.profile['business']['name']} receptionist: {text}"[:600]
        self.store.enqueue(f"alert:{key}:{period}", "sms", {"to": self.s.get("STAFF_ALERT_SMS"), "body": label})
        if self.s.get("SLACK_WEBHOOK_URL"):
            self.store.enqueue(f"slack:{key}:{period}", "slack", {"text": label})

    # ---- outgoing work ----
    def deliver(self) -> None:
        for row in self.store.rows(
            "SELECT * FROM outbox WHERE status='waiting' AND next_at<=? ORDER BY id LIMIT 50", time.time()
        ):
            payload = json.loads(row["payload"])
            try:
                result = getattr(self, "_do_" + row["kind"])(payload) or ""
            except ServiceError as e:
                self._failed(row, payload, e)
            else:
                # A row can be refreshed while it is being sent; only close the version that went out.
                self.store.run(
                    "UPDATE outbox SET status='done', result=?, error='' WHERE id=? AND payload=?",
                    str(result),
                    row["id"],
                    row["payload"],
                )

    def _failed(self, row: dict, payload: dict, e: ServiceError) -> None:
        attempts = row["attempts"] + 1
        is_sms = row["kind"] == "sms"
        final = attempts >= MAX_ATTEMPTS or (
            is_sms and (e.unclear or 400 <= e.status < 500 and e.status not in (401, 403, 429))
        )
        self.store.run(
            "UPDATE outbox SET status=?, attempts=?, next_at=?, error=? WHERE id=?",
            "failed" if final else "waiting",
            attempts,
            time.time() + min(3600, 5 * 3**attempts),
            str(e)[:300],
            row["id"],
        )
        self.store.log(
            payload.get("call_id", ""),
            f"send {row['kind']}",
            row["dedupe"],
            "gave up" if final else "will retry",
            str(e)[:300],
        )
        if not row["dedupe"].startswith(("alert:", "slack:")):
            self.alert(
                f"{row['kind']}-{'failed' if final else 'retrying'}",
                f"{row['kind']} problem ({row['dedupe'].split(':')[0]}, {'gave up' if final else 'will retry'}): {e}",
            )
        elif is_sms and not self.s.get("SLACK_WEBHOOK_URL"):
            logging.error("alert could not be sent: %s", payload["body"])

    def _do_sms(self, p):
        return self.twilio.send(p["to"], p["body"])

    def _do_slack(self, p):
        self.slack.send(p["text"])

    def _do_job(self, p):
        return self.hubspot.save_job(p)

    def _do_remove_event(self, p):
        self.google.remove(p["calendar"], p["event_id"])

    def _do_reminder(self, p):
        self.sync_calendar()  # staff may have moved or deleted it since
        row = self.store.one("SELECT * FROM appointments WHERE id=? AND status='booked'", p["appointment"])
        if not row or datetime.fromisoformat(row["start"]) < self.desk.clock():
            return "not needed"
        self.store.enqueue(
            f"sms:reminder:{row['id']}",
            "sms",
            {"to": row["phone"], "body": self.desk.text(row, "reminder"), "call_id": row["call_id"]},
        )

    def _do_sheet(self, p):
        if not self.tabs_ready:
            self.google.ensure_tabs(["Calls", "Weekly"])
            self.google.write_row("Calls", 1, CALL_COLUMNS)
            self.google.write_row("Weekly", 1, WEEK_COLUMNS)
            self.tabs_ready = True
        self.google.write_row(p["tab"], p["row"], p["values"])

    # ---- call records ----
    def record(self, call_id: str) -> None:
        """Writes the call to the sheet and refreshes the totals of its week. Safe to repeat."""
        c = self.store.one("SELECT * FROM calls WHERE call_id=?", call_id)
        sample = "yes" if self.s.profile.get("sample_data") else ""
        self.store.enqueue(
            f"sheet:call:{call_id}",
            "sheet",
            {
                "tab": "Calls",
                "row": c["n"] + 1,
                "values": [
                    c["started_at"],
                    c["from_number"],
                    c["caller_name"],
                    c["language"],
                    c["intent"],
                    c["outcome"],
                    c["summary"],
                    f"{self.s.get('PUBLIC_URL')}/calls/{call_id}",
                    round(c["seconds"] / 60, 2),
                    round(c["cost_cents"] / 100, 4),
                    "yes" if c["after_hours"] else "",
                    c["review"],
                    c["errors"],
                    call_id,
                    sample,
                ],
            },
            replace=True,
        )
        week = self.week_of(c["started_at"])
        self.store.run("INSERT OR IGNORE INTO weeks (week) VALUES (?)", week)
        self.store.enqueue(
            f"sheet:week:{week}",
            "sheet",
            {
                "tab": "Weekly",
                "row": self.store.one("SELECT n FROM weeks WHERE week=?", week)["n"] + 1,
                "values": self.week_totals(week) + [sample],
            },
            replace=True,
        )

    def week_of(self, iso: str) -> str:
        y, w, _ = datetime.fromisoformat(iso).astimezone(self.s.tz).isocalendar()
        return f"{y}-W{w:02d}"

    def week_totals(self, week: str) -> list:
        calls = [
            c for c in self.store.rows("SELECT * FROM calls WHERE finished=1") if self.week_of(c["started_at"]) == week
        ]
        row = [
            week,
            len(calls),
            round(sum(c["seconds"] for c in calls) / 60, 2),
            round(sum(c["cost_cents"] for c in calls) / 100, 2),
        ] + [0] * 7
        for c in calls:
            row[OUTCOMES.get(c["outcome"], 10)] += 1
        return row

    def outcome(self, call_id: str, transferred: bool) -> str:
        """Taken from what was really done, never from the model's opinion of the call."""
        row = self.store.one(
            "SELECT status, revision FROM appointments WHERE call_id=? AND status IN ('booked','moved','cancelled') ORDER BY rowid DESC",
            call_id,
        )
        if transferred:
            return "transferred"
        if self.store.one("SELECT 1 FROM log WHERE call_id=? AND step='appointment cancelled'", call_id):
            return "cancelled"
        if row:
            return "moved" if row["revision"] else "booked"
        if self.store.one("SELECT 1 FROM messages WHERE call_id=?", call_id):
            return "message taken"
        return (
            "answered"
            if self.store.one("SELECT 1 FROM calls WHERE call_id=? AND seconds>=15", call_id)
            else "no result"
        )

    def call_ended(self, call: dict) -> None:
        call_id = call["call_id"]
        started, ended = (
            datetime.fromtimestamp((call.get(k) or time.time() * 1000) / 1000, UTC)
            for k in ("start_timestamp", "end_timestamp")
        )
        transcript = call.get("transcript") or ""
        before = self.store.see_call(call_id)
        analysis = call.get("call_analysis") or {}
        custom = analysis.get("custom_analysis_data") or {}
        intents = ["booking", "reschedule", "cancel", "question", "urgent", "message", "other"]
        intent = str(custom.get("intent", "")).lower()
        fields = {
            "started_at": started.isoformat(timespec="seconds"),
            "ended_at": ended.isoformat(timespec="seconds"),
            "from_number": call.get("from_number") or before["from_number"],
            "seconds": max(0.0, (ended - started).total_seconds()),
            "transcript": transcript[:60000],
            "finished": 1,
            "cost_cents": (call.get("call_cost") or {}).get("combined_cost") or before["cost_cents"],
        }
        self.store.see_call(call_id, **fields)
        fields = {"outcome": self.outcome(call_id, bool(before["transferred"]))}
        review = [r for r in before["review"].split("; ") if r]
        if analysis:
            fields["summary"] = str(analysis.get("call_summary") or "")[:2000]
            fields["intent"] = intent if intent in intents else "other"
            fields["language"] = {"french": "fr", "english": "en"}.get(
                str(custom.get("caller_language", "")).lower(), before["language"]
            )
            fields["caller_name"] = str(custom.get("caller_name") or "")[:80]
            if intent not in intents:
                review.append("intent unclear")
        elif not before["summary"]:
            fields["summary"] = "Waiting for the call summary."
        words = self.desk.urgent_words(transcript)
        handled = before["transferred"] or self.store.one(
            "SELECT 1 FROM messages WHERE call_id=? AND urgent=1", call_id
        )
        if words and not handled and "possible urgent call missed" not in review:
            review.append("possible urgent call missed")
            self.store.enqueue(
                f"missed-urgent:{call_id}",
                "sms",
                {
                    "to": self.s.get("ON_CALL_NUMBER"),
                    "call_id": call_id,
                    "body": f"Please check: a caller on {fields_number(call, before)} used an urgent word and was not transferred. {self.s.get('PUBLIC_URL')}/calls/{call_id}",
                },
            )
        self.store.see_call(call_id, review="; ".join(dict.fromkeys(review)), **fields)
        self.store.log(
            call_id,
            "call analysed" if analysis else "call ended",
            {"seconds": round((ended - started).total_seconds()), "reason": call.get("disconnection_reason")},
            fields,
        )
        self.record(call_id)

    def transfer(self, event: str, call: dict, destination: dict | None) -> None:
        call_id = call["call_id"]
        row = self.store.see_call(call_id)
        caller = fields_number(call, row)
        if event == "transfer_started":
            self.store.enqueue(
                f"transfer:{call_id}",
                "sms",
                {
                    "to": self.s.get("ON_CALL_NUMBER"),
                    "call_id": call_id,
                    "body": f"{self.s.profile['business']['name']}: urgent call being transferred now. Caller: {caller}",
                },
            )
            if self.s.is_trades:
                self.desk._job(
                    call_id,
                    "emergency_stage",
                    dealname=f"EMERGENCY: {caller}",
                    description=f"Transferred to the on-call technician. {self.s.get('PUBLIC_URL')}/calls/{call_id}",
                )
        elif event == "transfer_bridged":
            self.store.see_call(call_id, transferred=1)
        elif event == "transfer_cancelled":
            self.store.see_call(call_id, review="transfer failed")
            self.store.enqueue(
                f"transfer-failed:{call_id}",
                "sms",
                {
                    "to": self.s.get("ON_CALL_NUMBER"),
                    "call_id": call_id,
                    "body": f"{self.s.profile['business']['name']}: the urgent transfer did NOT connect. Please call {caller} back now.",
                },
            )
        self.store.log(
            call_id, event, destination or {}, "", "transfer did not connect" if event == "transfer_cancelled" else ""
        )

    def finish_lost_calls(self) -> None:
        """If Retell's end-of-call message never arrived, ask for the record."""
        limit = time.time() - 900
        for c in self.store.rows("SELECT call_id FROM calls WHERE finished=0 AND seen_at<? LIMIT 20", limit):
            try:
                call = self.retell.request("GET", f"/v2/get-call/{c['call_id']}")
            except ServiceError as e:
                if e.status != 404:
                    raise
                call = {"call_id": c["call_id"], "call_status": "error", "start_timestamp": 1, "end_timestamp": 1}
                self.store.run(
                    "DELETE FROM calls WHERE call_id=? AND NOT EXISTS (SELECT 1 FROM log WHERE log.call_id=calls.call_id)",
                    c["call_id"],
                )
                if not self.store.one("SELECT 1 FROM calls WHERE call_id=?", c["call_id"]):
                    continue
            if call.get("call_status") in ("ended", "error", "not_connected"):
                self.call_ended(call)

    # ---- the calendar ----
    def check_calendar(self) -> None:
        try:
            self.google.ping(self.s.calendars)
            if self.store.setting("calendar") == "failing":
                self.alert("calendar-back", "The calendar works again. Bookings are back on.", 1)
            self.store.set_setting("calendar", "ok")
        except ServiceError as e:
            self.store.set_setting("calendar", "failing")
            self.store.log("", "calendar check", "", "bookings paused, messages only", str(e))
            self.alert("calendar", f"The calendar cannot be reached. Callers can only leave messages. {e}")

    def sync_calendar(self) -> None:
        """Staff work in the calendar directly. Their changes win over our copy."""
        now = self.desk.clock()
        rows = self.store.rows("SELECT * FROM appointments WHERE status='booked'")
        rows = [
            r
            for r in rows
            if datetime.fromisoformat(r["end"]) > now
            and datetime.fromisoformat(r["created_at"])
            < datetime.now(UTC) - timedelta(seconds=float(self.s.get("SYNC_GRACE_SECONDS", "60")))
        ]
        for calendar in {r["calendar"] for r in rows}:
            events = self.google.upcoming(calendar, now - timedelta(days=1))
            for r in (r for r in rows if r["calendar"] == calendar):
                e = events.get(r["event_id"])
                if not e or e.get("status") == "cancelled":
                    self.store.run("UPDATE appointments SET status='cancelled' WHERE id=? AND status='booked'", r["id"])
                    self.store.log(r["call_id"], "calendar changed by staff", r["id"], "deleted")
                    continue
                start, end = (
                    datetime.fromisoformat(e[k]["dateTime"]).astimezone(self.s.tz).isoformat()
                    if "dateTime" in e[k]
                    else r[k]
                    for k in ("start", "end")
                )
                if (start, end) != (r["start"], r["end"]):
                    self.store.run("UPDATE appointments SET start=?, end=? WHERE id=?", start, end, r["id"])
                    self.store.log(r["call_id"], "calendar changed by staff", r["id"], f"moved to {start}")
                    self.desk._plan_reminder({**r, "start": start})

    def health(self) -> dict:
        waiting = self.store.one("SELECT COUNT(*) c FROM outbox WHERE status='waiting' AND attempts>0")["c"]
        worker = time.time() - float(self.store.setting("worker_seen", "0")) < 120
        calendar = self.store.setting("calendar", "unknown")
        return {
            "status": "ok" if worker and calendar == "ok" and not waiting else "failing",
            "calendar": calendar,
            "worker": "ok" if worker else "stopped",
            "retrying": waiting,
            "at": now_iso(),
        }


def fields_number(call: dict, row: dict) -> str:
    return call.get("from_number") or row["from_number"] or "number withheld"
