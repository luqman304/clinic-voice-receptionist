"""Local stand-in for Google, Twilio, HubSpot, Slack and Retell, used by the tests and the public sample page. Never part of a client deployment.

It copies each service's request format and can break any of them: faults["calendar"] = 401 | 500 | "timeout" | "after" (does the work, then times out).
"""

import json
import re
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


class Vendors:
    def __init__(self, key=None):
        self.key = key or rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.lock = threading.Lock()
        self.reset()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def handle_any(self):
                raw = self.rfile.read(int(self.headers.get("content-length") or 0))
                parts = urlsplit(self.path)
                name, _, rest = parts.path.lstrip("/").partition("/")
                fault = outer.faults.get(name)
                if fault == "timeout" or isinstance(fault, int):
                    if fault == "timeout":
                        time.sleep(5)
                    return self.answer(
                        fault if isinstance(fault, int) else 504, {"error": {"message": "Injected fault"}}
                    )
                with outer.lock:
                    outer.calls.append((name, self.command, rest))
                    status, body = getattr(outer, name)(self.command, rest, parse_qs(parts.query), raw, self.headers)
                if fault == "after":
                    time.sleep(5)
                self.answer(status, body)

            def answer(self, status, body):
                data = b"" if status == 204 else json.dumps(body).encode()
                try:
                    self.send_response(status)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_any

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def reset(self):
        self.events, self.sheets, self.sms, self.deals, self.slack_posts, self.retell_log, self.retell_calls = (
            {},
            {},
            [],
            {},
            [],
            [],
            {},
        )
        self.calls, self.faults = [], {}

    def service_account(self) -> dict:
        pem = self.key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()
        return {"client_email": "reception@sandbox.example", "private_key": pem, "token_uri": f"{self.url}/token"}

    def settings(self, folder, profile="clinic", **extra) -> dict:
        """Environment for a server that talks to this stand-in only. `folder` receives the key file and the database."""
        key, u = folder / "google.json", self.url
        key.write_text(json.dumps(self.service_account()))
        return {
            "PROFILE": profile,
            "PUBLIC_URL": "https://reception.example",
            "DATA_DIR": str(folder / "data"),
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

    def token(self, method, path, query, raw, headers):
        claim = jwt.decode(
            parse_qs(raw.decode())["assertion"][0],
            self.key.public_key(),
            algorithms=["RS256"],
            audience=f"{self.url}/token",
        )
        return 200, {"access_token": "sandbox-google", "expires_in": 3600, "scope": claim["scope"]}

    def calendar(self, method, path, query, raw, headers):
        if headers.get("authorization") != "Bearer sandbox-google":
            return 401, {"error": {"message": "Invalid Credentials"}}
        body = json.loads(raw) if raw else {}
        at = datetime.fromisoformat
        if path == "freeBusy":
            out = {}
            for item in body["items"]:
                hits = [
                    e
                    for (c, _), e in self.events.items()
                    if c == item["id"]
                    and at(e["start"]["dateTime"]) < at(body["timeMax"])
                    and at(e["end"]["dateTime"]) > at(body["timeMin"])
                ]
                out[item["id"]] = {
                    "busy": [{"start": e["start"]["dateTime"], "end": e["end"]["dateTime"]} for e in hits]
                }
            return 200, {"calendars": out}
        m = re.fullmatch(r"calendars/([^/]+)/events(?:/([^/]+))?", path)
        calendar, event_id = unquote(m[1]), m[2]
        if method == "GET":
            return 200, {"items": [dict(e, status="confirmed") for (c, _), e in self.events.items() if c == calendar]}
        if method == "POST":
            if (calendar, body["id"]) in self.events:
                return 409, {"error": {"message": "The requested identifier already exists."}}
            if not re.fullmatch(r"[0-9a-v]{5,1024}", body["id"]):
                return 400, {"error": {"message": "Invalid resource id value."}}
            self.events[calendar, body["id"]] = body
            return 200, body
        if (calendar, event_id) not in self.events:
            return 410, {"error": {"message": "Resource has been deleted"}}
        del self.events[calendar, event_id]
        return 204, None

    def sheetsapi(self, method, path, query, raw, headers):
        if headers.get("authorization") != "Bearer sandbox-google":
            return 401, {"error": {"message": "Invalid Credentials"}}
        if path.endswith(":batchUpdate"):
            for r in json.loads(raw)["requests"]:
                self.sheets[r["addSheet"]["properties"]["title"]] = {}
            return 200, {}
        if "/values/" in path:
            tab, row = re.fullmatch(r"(\w+)!A(\d+)", unquote(path.split("/values/")[1])).groups()
            self.sheets[tab][int(row)] = json.loads(raw)["values"][0]
            return 200, {}
        return 200, {"sheets": [{"properties": {"title": t}} for t in self.sheets]}

    def twilio(self, method, path, query, raw, headers):
        form = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
        if not headers.get("authorization", "").startswith("Basic "):
            return 401, {"message": "Authenticate"}
        if not form["To"].startswith("+"):
            return 400, {"code": 21211, "message": "Invalid 'To' Phone Number"}
        self.sms.append({"to": form["To"], "body": form["Body"]})
        return 201, {"sid": f"SM{len(self.sms)}"}

    def hubspot(self, method, path, query, raw, headers):
        if headers.get("authorization") != "Bearer sandbox-hubspot":
            return 401, {"message": "Authentication credentials not found"}
        body = json.loads(raw)
        if path.endswith("properties/deals"):
            return 201, body
        if path.endswith("/search"):
            ref = body["filterGroups"][0]["filters"][0]["value"]
            return 200, {"results": [{"id": i} for i, p in self.deals.items() if p["job_reference"] == ref]}
        if method == "PATCH":
            self.deals[path.rsplit("/", 1)[1]].update(body["properties"])
            return 200, {}
        if any(p["job_reference"] == body["properties"]["job_reference"] for p in self.deals.values()):
            return 409, {"message": "job_reference already exists"}
        new = str(500 + len(self.deals))
        self.deals[new] = body["properties"]
        return 201, {"id": new}

    def slack(self, method, path, query, raw, headers):
        self.slack_posts.append(json.loads(raw)["text"])
        return 200, {}

    def retell(self, method, path, query, raw, headers):
        if headers.get("authorization") != "Bearer sandbox-retell":
            return 401, {"message": "Invalid API key"}
        if method == "GET":
            call = self.retell_calls.get(path.rsplit("/", 1)[1])
            return (200, call) if call else (404, {"message": "not found"})
        self.retell_log.append((method, "/" + unquote(path), json.loads(raw)))
        return 201 if method == "POST" else 200, {
            "llm_id": f"llm_{len(self.retell_log)}",
            "agent_id": f"agent_{len(self.retell_log)}",
        }
