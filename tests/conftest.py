import hashlib
import hmac
import json
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from receptionist import settings
from receptionist.app import create_app
from sandbox.vendors import Vendors


@pytest.fixture(scope="session")
def vendors():
    return Vendors()


class Line:
    """Plays Retell: signs and sends the same requests a live call produces."""

    def __init__(self, vendors, tmp, profile="clinic", now="2027-01-05T10:00:00+01:00", **extra):
        self.v, self.now = vendors, datetime.fromisoformat(now)
        key = tmp / "google.json"
        key.write_text(json.dumps(vendors.service_account()))
        u = vendors.url
        self.env = {
            "PROFILE": profile,
            "PUBLIC_URL": "https://reception.example",
            "DATA_DIR": str(tmp / "data"),
            "ADMIN_PASSWORD": "sandbox-admin",
            "RETELL_API_KEY": "sandbox-retell",
            "RETELL_URL": f"{u}/retell",
            "RETELL_PHONE_NUMBER": "+33180000000",
            "GOOGLE_SERVICE_ACCOUNT_FILE": str(key),
            "GOOGLE_CALENDAR_IDS": "dentist-a@group.example,dentist-b@group.example",
            "GOOGLE_CALENDAR_URL": f"{u}/calendar",
            "GOOGLE_SHEETS_URL": f"{u}/sheetsapi",
            "GOOGLE_SHEET_ID": "sheet1",
            "TWILIO_URL": f"{u}/twilio",
            "TWILIO_ACCOUNT_SID": "AC1",
            "TWILIO_AUTH_TOKEN": "sandbox-twilio",
            "TWILIO_FROM": "+33190000000",
            "TRANSFER_NUMBER": "+33611111111",
            "ON_CALL_NUMBER": "+33622222222",
            "STAFF_ALERT_SMS": "+33633333333",
            "HUBSPOT_URL": f"{u}/hubspot",
            "HUBSPOT_TOKEN": "sandbox-hubspot",
            "SYNC_GRACE_SECONDS": "0",
            **extra,
        }
        self.app = create_app(settings.load(self.env), clock=lambda: self.now, background=False)
        self.http = TestClient(self.app)
        self.store, self.desk, self.worker = self.app.state.store, self.app.state.desk, self.app.state.worker

    def post(self, path, body, key="sandbox-retell", at=None):
        raw, ts = json.dumps(body, ensure_ascii=False).encode(), str(int((at or time.time()) * 1000))
        sig = hmac.new(key.encode(), raw + ts.encode(), hashlib.sha256).hexdigest()
        return self.http.post(
            path, content=raw, headers={"x-retell-signature": f"v={ts},d={sig}", "content-type": "application/json"}
        )

    def ring(self, number="+33601020304"):
        call = Call(self, number)
        call.vars = self.post(
            "/retell/inbound",
            {
                "event": "call_inbound",
                "call_inbound": {"call_id": call.id, "from_number": number, "to_number": "+33180000000"},
            },
        ).json()["call_inbound"]["dynamic_variables"]
        self.post("/retell/webhook", {"event": "call_started", "call": call.data})
        return call

    def settle(self):
        """Runs the background worker now, without waiting for retry times."""
        for _ in range(3):
            self.store.run("UPDATE outbox SET next_at=0 WHERE status='waiting' AND attempts>0")
            self.worker.last = {}
            self.worker.tick()

    def booked(self):
        return self.store.rows("SELECT * FROM appointments WHERE status='booked' ORDER BY start")


class Call:
    def __init__(self, line, number):
        self.line, self.id, self.lines = line, "call_" + uuid.uuid4().hex, []
        self.data = {"call_id": self.id, "call_type": "phone_call", "from_number": number, "direction": "inbound"}

    def says(self, text):
        self.lines.append("User: " + text)

    def tool(self, name, /, **args):
        r = self.line.post(
            f"/retell/tools/{name}",
            {
                "name": name,
                "call": self.data | {"transcript": "\n".join(self.lines)},
                "args": {"language": "en", **args},
            },
        )
        assert r.status_code == 200, r.text
        return r.json()

    def transfer(self, connects=True):
        for event in ("transfer_started", "transfer_bridged" if connects else "transfer_cancelled"):
            self.line.post(
                "/retell/webhook",
                {"event": event, "call": self.data, "transfer_destination": {"number": self.vars["transfer_number"]}},
            )

    def hang_up(self, intent="other", summary="A call.", seconds=90, language="english", name=""):
        end = datetime.now(UTC)
        done = self.data | {
            "start_timestamp": int((end - timedelta(seconds=seconds)).timestamp() * 1000),
            "end_timestamp": int(end.timestamp() * 1000),
            "transcript": "\n".join(self.lines),
            "disconnection_reason": "user_hangup",
            "call_cost": {"combined_cost": seconds / 60 * 12},
        }
        self.line.post("/retell/webhook", {"event": "call_ended", "call": done})
        self.line.post(
            "/retell/webhook",
            {
                "event": "call_analyzed",
                "call": done
                | {
                    "call_analysis": {
                        "call_summary": summary,
                        "custom_analysis_data": {"intent": intent, "caller_language": language, "caller_name": name},
                    }
                },
            },
        )
        return self.line.store.one("SELECT * FROM calls WHERE call_id=?", self.id)


@pytest.fixture
def line(vendors, tmp_path):
    vendors.reset()
    return Line(vendors, tmp_path)


@pytest.fixture
def trades(vendors, tmp_path):
    vendors.reset()
    return Line(vendors, tmp_path, "hvac")


@pytest.fixture
def make_line(vendors, tmp_path):
    vendors.reset()
    return lambda **kw: Line(vendors, tmp_path, **kw)
