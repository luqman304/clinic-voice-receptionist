"""The public sample page: a visitor plays the caller by typing and sees what the receptionist did.

Each visitor gets a private copy of the real server, its database and the stand-in services. Copies live in memory and a
temporary folder and are deleted after half an hour. Tool calls take the same signed route as calls from Retell.
"""

import asyncio
import hashlib
import hmac
import json
import random
import shutil
import tempfile
import time
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from live.talker import Talker
from receptionist import settings, slots
from receptionist.app import create_app
from sandbox.vendors import Vendors

HERE = Path(__file__).parent
MAX_VISITS, IDLE_SECONDS, CALLS_PER_HOUR, LINES_PER_CALL = 25, 1800, 20, 40
# From the ranges France keeps for fiction, so nobody real owns them.
CALLER, CLINIC = "+33639980102", "+33199001020"
SUMMARY = {
    "booked": "The caller booked an appointment.",
    "moved": "The caller moved an appointment.",
    "cancelled": "The caller cancelled an appointment.",
    "message taken": "The caller left a message for the team.",
    "transferred": "Urgent call, put through to a person.",
}
INTENT = {"booked": "booking", "moved": "reschedule", "cancelled": "cancel", "message taken": "message", "transferred": "urgent"}  # fmt: skip


class Visit:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def __init__(self, now=None):
        self.id, self.seen, self.lock = uuid.uuid4().hex, time.time(), asyncio.Lock()
        self.folder = Path(tempfile.mkdtemp(prefix="reception-"))
        self.vendors = Vendors(self.key)
        self.settings = settings.load(self.vendors.settings(self.folder, RETELL_PHONE_NUMBER=CLINIC))
        self.now = now or (lambda: datetime.now(ZoneInfo("Europe/Paris")))
        self.app = create_app(self.settings, clock=self.now, background=False)
        self.store, self.desk, self.worker = self.app.state.store, self.app.state.desk, self.app.state.worker
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://reception")
        self.lines, self.call, self.talker, self.greeting, self.used = [], None, None, "", 0
        self.fill_calendars()

    def close(self) -> None:
        self.vendors.stop()
        shutil.rmtree(self.folder, ignore_errors=True)

    def fill_calendars(self) -> None:
        """Other patients' visits, so that some times are really taken."""
        chance, today = random.Random(self.id), self.now().date()
        for day in range(16):
            for begin, end in slots.opening(self.settings.profile, today + timedelta(days=day), self.settings.tz):
                for calendar in self.settings.calendars:
                    at = begin
                    while at < end:
                        stop = min(end, at + timedelta(minutes=chance.choice([30, 30, 60])))
                        if chance.random() < 0.55:
                            event = {"id": uuid.uuid4().hex, "summary": "Another patient", "start": {"dateTime": at.isoformat()}, "end": {"dateTime": stop.isoformat()}}  # fmt: skip
                            self.vendors.events[calendar, event["id"]] = event
                        at = stop

    # ---- the part Retell plays on a real line ----
    async def send(self, path: str, body: dict) -> dict:
        raw, at = json.dumps(body, ensure_ascii=False).encode(), str(int(time.time() * 1000))
        key = self.settings.get("RETELL_API_KEY").encode()
        seal = f"v={at},d={hmac.new(key, raw + at.encode(), hashlib.sha256).hexdigest()}"
        r = await self.http.post(path, content=raw, headers={"x-retell-signature": seal, "content-type": "application/json"})  # fmt: skip
        r.raise_for_status()
        return r.json() if r.content else {}

    async def ring(self) -> None:
        call_id = "call_" + uuid.uuid4().hex
        self.call = {"call_id": call_id, "call_type": "phone_call", "from_number": CALLER, "direction": "inbound"}
        self.began, self.lines, self.over = time.time(), [], False
        told = await self.send("/retell/inbound", {"event": "call_inbound", "call_inbound": {"call_id": call_id, "from_number": CALLER, "to_number": CLINIC}})  # fmt: skip
        self.briefing = told["call_inbound"]["dynamic_variables"]
        await self.send("/retell/webhook", {"event": "call_started", "call": self.call})
        self.talker = Talker(self.tool, self.transfer, lambda: self.now().astimezone(self.settings.tz).date(), self.settings.profile)  # fmt: skip
        self.talker.menu()
        self.lines.append(("agent", self.briefing["greeting"]))

    async def tool(self, name: str, /, **args) -> dict:
        call = self.call | {"transcript": self.transcript()}
        r = await self.send(f"/retell/tools/{name}", {"name": name, "call": call, "args": {"language": self.talker.language, **args}})  # fmt: skip
        await self.settle()
        return r

    async def transfer(self) -> bool:
        if self.briefing["opening_state"] == "closed" and not self.settings.profile["urgent"]["transfer_after_hours"]:
            return False
        for event in ("transfer_started", "transfer_bridged"):
            await self.send("/retell/webhook", {"event": event, "call": self.call, "transfer_destination": {"number": self.briefing["transfer_number"]}})  # fmt: skip
        return True

    async def say(self, text: str) -> None:
        self.lines.append(("caller", text))
        self.lines.append(("agent", await self.talker.reply(text)))
        if self.talker.over or len(self.lines) >= LINES_PER_CALL:
            await self.hang_up()

    async def hang_up(self) -> None:
        if not self.call:
            return
        done = self.call | {"start_timestamp": int(self.began * 1000), "end_timestamp": int(time.time() * 1000), "transcript": self.transcript(), "disconnection_reason": "user_hangup"}  # fmt: skip
        await self.send("/retell/webhook", {"event": "call_ended", "call": done})
        outcome = self.store.one("SELECT outcome FROM calls WHERE call_id=?", self.call["call_id"])["outcome"]
        analysis = {"call_summary": SUMMARY.get(outcome, "The caller asked a question."), "custom_analysis_data": {"intent": INTENT.get(outcome, "question"), "caller_language": "french" if self.talker.language == "fr" else "english", "caller_name": self.talker.got.get("name", "")}}  # fmt: skip
        await self.send("/retell/webhook", {"event": "call_analyzed", "call": done | {"call_analysis": analysis}})
        self.call = None
        await self.settle()

    def transcript(self) -> str:
        return "\n".join(("User: " if who == "caller" else "Agent: ") + text for who, text in self.lines)

    async def settle(self) -> None:
        """Runs the background worker at once instead of every two seconds."""
        self.worker.last = {}
        await run_in_threadpool(self.worker.tick)

    async def break_calendar(self, down: bool) -> None:
        self.vendors.faults = {"calendar": 401} if down else {}
        await self.settle()

    # ---- what the page shows ----
    def view(self) -> dict:
        tz, own = self.settings.tz, {r["event_id"]: r for r in self.desk.store.rows("SELECT * FROM appointments")}
        days, day = [], self.now().astimezone(tz).date()
        while len(days) < 5:
            spans = slots.opening(self.settings.profile, day, tz)
            if spans:
                days.append({"date": day.isoformat(), "open": [[a.strftime("%H:%M"), b.strftime("%H:%M")] for a, b in spans]})  # fmt: skip
            day += timedelta(days=1)
        events = []
        for (calendar, event_id), e in self.vendors.events.items():
            a, b = (datetime.fromisoformat(e[k]["dateTime"]).astimezone(tz) for k in ("start", "end"))
            mine = event_id in own
            events.append({"date": a.date().isoformat(), "from": a.strftime("%H:%M"), "to": b.strftime("%H:%M"), "dentist": self.settings.calendars.index(calendar), "mine": mine, "title": e["summary"] if mine else ""})  # fmt: skip
        last = {d["date"] for d in days}
        steps = [
            {"step": r["step"], "input": json.loads(r["input"]) if r["input"].startswith("{") else r["input"], "result": json.loads(r["result"]) if r["result"].startswith("{") else r["result"], "error": r["error"]}
            for r in self.store.rows("SELECT * FROM log WHERE call_id=(SELECT call_id FROM calls ORDER BY n DESC LIMIT 1) ORDER BY id")
        ]  # fmt: skip
        sheet = self.vendors.sheets.get("Calls", {})
        return {
            "visit": self.id,
            "live": bool(self.call),
            "lines": self.lines,
            "choices": self.talker.choices if self.call and self.talker else [],
            "language": self.talker.language if self.talker else "en",
            "calendar_down": "calendar" in self.vendors.faults,
            "days": days,
            "events": [e for e in events if e["date"] in last],
            "later": [e for e in events if e["mine"] and e["date"] not in last],
            "texts": [
                {"to": "caller" if t["to"] == CALLER else "team", "number": t["to"], "body": t["body"]}
                for t in reversed(self.vendors.sms)
            ],  # fmt: skip
            "steps": steps,
            "calls": [[str(c) for c in sheet[n][:7]] for n in sorted(sheet, reverse=True) if n > 1],
        }


class Said(BaseModel):
    text: str = Field(min_length=1, max_length=300)


class Calendar(BaseModel):
    down: bool


def create_site(now=None) -> FastAPI:
    visits: dict[str, Visit] = {}
    rang: dict[str, list[float]] = defaultdict(list)

    def drop(visit: Visit) -> None:
        visits.pop(visit.id, None)
        visit.close()

    async def sweep():
        while True:
            await asyncio.sleep(60)
            for v in [v for v in visits.values() if time.time() - v.seen > IDLE_SECONDS]:
                await run_in_threadpool(drop, v)
            for ip in [ip for ip, times in rang.items() if times[-1] < time.time() - 3600]:
                del rang[ip]

    @asynccontextmanager
    async def lifespan(_):
        task = asyncio.create_task(sweep())
        yield
        task.cancel()
        for v in list(visits.values()):
            drop(v)

    site = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @site.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["content-security-policy"] = "default-src 'self'; frame-ancestors 'none'"
        response.headers["x-content-type-options"] = "nosniff"
        response.headers["referrer-policy"] = "no-referrer"
        response.headers["cache-control"] = "no-cache"
        return response

    def find(visit_id: str) -> Visit:
        visit = visits.get(visit_id)
        if not visit:
            raise HTTPException(404, "This visit has ended. Reload the page to start again.")
        visit.seen = time.time()
        return visit

    @site.exception_handler(HTTPException)
    async def refuse(_, e: HTTPException):
        return JSONResponse({"error": e.detail}, e.status_code)

    @site.get("/healthz")
    def health():
        return {"status": "ok", "visits": len(visits)}

    @site.post("/api/visits")
    async def start(request: Request):
        ip = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "")
        rang[ip] = [t for t in rang[ip] if t > time.time() - 3600] + [time.time()]
        if len(rang[ip]) > CALLS_PER_HOUR:
            raise HTTPException(429, "That is a lot of visits. Please come back in an hour.")
        if len(visits) >= MAX_VISITS:
            await run_in_threadpool(drop, min(visits.values(), key=lambda v: v.seen))
        visit = await run_in_threadpool(Visit, now)
        visits[visit.id] = visit
        return visit.view()

    @site.post("/api/visits/{visit_id}/ring")
    async def ring(visit_id: str):
        visit = find(visit_id)
        async with visit.lock:
            visit.used += 1
            if visit.used > CALLS_PER_HOUR:
                raise HTTPException(429, "This visit has made many calls. Reload the page to start again.")
            await visit.hang_up()
            await visit.ring()
            return visit.view()

    @site.post("/api/visits/{visit_id}/say")
    async def say(visit_id: str, said: Said):
        visit = find(visit_id)
        async with visit.lock:
            if not visit.call:
                raise HTTPException(409, "The call has ended. Ring again.")
            await visit.say(said.text)
            return visit.view()

    @site.post("/api/visits/{visit_id}/hangup")
    async def hang_up(visit_id: str):
        visit = find(visit_id)
        async with visit.lock:
            await visit.hang_up()
            return visit.view()

    @site.post("/api/visits/{visit_id}/calendar")
    async def calendar(visit_id: str, wanted: Calendar):
        visit = find(visit_id)
        async with visit.lock:
            await visit.break_calendar(wanted.down)
            return visit.view()

    for path, name in {"/": "page.html", "/page.css": "page.css", "/page.js": "page.js"}.items():
        site.add_api_route(path, lambda name=name: FileResponse(HERE / name), methods=["GET", "HEAD"], name=name)
    return site
