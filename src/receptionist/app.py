"""Web server: Retell calls it during and after each call; staff open it to read calls and edit the facts."""

import hashlib
import hmac
import html
import json
import re
import secrets
import threading
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from . import settings as settings_module
from .desk import Desk
from .services import Google
from .store import Store
from .worker import Worker

STYLE = """body{font:16px/1.5 system-ui,sans-serif;margin:0 auto;max-width:1100px;padding:16px;color:#1b2430}a{color:#0b5cad}table{border-collapse:collapse;width:100%}
th,td{text-align:left;padding:8px;border-bottom:1px solid #d8dee6;vertical-align:top}.wrap{overflow-x:auto}.sample{background:#fff3cd;padding:8px 12px;border-radius:6px}
.bad{color:#a4161a;font-weight:600}textarea{width:100%;height:60vh;font:15px/1.5 ui-monospace,monospace;box-sizing:border-box}button{font:inherit;padding:10px 18px}pre{white-space:pre-wrap}"""


def signed_by_retell(body: bytes, header: str, key: str, now_ms: float) -> bool:
    m = re.fullmatch(r"v=(\d+),d=([0-9a-f]+)", header or "")
    if not m or not key or abs(now_ms - int(m[1])) > 300_000:
        return False
    return hmac.compare_digest(hmac.new(key.encode(), body + m[1].encode(), hashlib.sha256).hexdigest(), m[2])


def create_app(settings=None, clock=None, background: bool = True) -> FastAPI:
    s = settings or settings_module.load()
    if s.missing():
        raise SystemExit("Not set yet: " + ", ".join(s.missing()))
    store, google = Store(s.data_dir), Google(s)
    desk = Desk(s, store, google, **({"clock": clock} if clock else {}))
    worker = Worker(s, store, desk, google)

    @asynccontextmanager
    async def lifespan(_):
        if background:
            threading.Thread(target=worker.loop, daemon=True).start()
        yield
        worker.stop.set()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store, app.state.desk, app.state.worker = store, desk, worker
    login = HTTPBasic()

    async def from_retell(request: Request) -> dict:
        body = await request.body()
        if not signed_by_retell(
            body, request.headers.get("x-retell-signature", ""), s.get("RETELL_API_KEY"), time.time() * 1000
        ):
            raise HTTPException(401, "bad signature")
        return json.loads(body)

    def staff(who: HTTPBasicCredentials = Depends(login)) -> None:
        if not secrets.compare_digest(who.password.encode(), s.get("ADMIN_PASSWORD").encode()):
            raise HTTPException(401, "wrong password", {"WWW-Authenticate": "Basic"})

    @app.post("/retell/inbound")
    async def inbound(data: dict = Depends(from_retell)):
        if data.get("event") != "call_inbound":
            return {}
        c = data["call_inbound"]
        briefing = await run_in_threadpool(desk.briefing, c.get("from_number") or "")
        if c.get("call_id"):
            await run_in_threadpool(
                store.see_call,
                c["call_id"],
                from_number=c.get("from_number") or "",
                after_hours=int(briefing["opening_state"] == "closed"),
            )
        return {"call_inbound": {"dynamic_variables": briefing}}

    @app.post("/retell/tools/{name}")
    async def tool(name: str, data: dict = Depends(from_retell)):
        if name not in (
            "check_availability",
            "book_appointment",
            "find_appointment",
            "reschedule_appointment",
            "cancel_appointment",
            "take_message",
        ):
            raise HTTPException(404)
        try:
            return await run_in_threadpool(desk.run, name, data["call"], data.get("args") or {})
        except Exception as e:
            call_id = data.get("call", {}).get("call_id", "")
            store.log(call_id, name, data.get("args"), "", f"{type(e).__name__}: {e}")
            worker.alert("tool-error", f"The receptionist hit an error in {name}. Call {call_id}.")
            return {
                "status": "error",
                "instruction": "Something went wrong. Do not say that anything was booked, moved or cancelled. Offer to take a message; if that fails too, ask the caller to ring back later.",
            }

    @app.post("/retell/webhook")
    async def webhook(data: dict = Depends(from_retell)):
        event, call = data.get("event"), data.get("call") or {}
        if event == "call_started":
            await run_in_threadpool(
                store.see_call,
                call["call_id"],
                **({"from_number": call["from_number"]} if call.get("from_number") else {}),
            )
        elif event in ("call_ended", "call_analyzed", "transfer_ended"):
            await run_in_threadpool(worker.call_ended, call)
        elif event in ("transfer_started", "transfer_bridged", "transfer_cancelled"):
            await run_in_threadpool(worker.transfer, event, call, data.get("transfer_destination"))
        return Response(status_code=204)

    @app.get("/health")
    def health():
        state = worker.health()
        return JSONResponse(state, 200 if state["status"] == "ok" else 503)

    def page(title: str, body: str) -> HTMLResponse:
        sample = (
            '<p class="sample">Sample data. This business is fictional.</p>' if s.profile.get("sample_data") else ""
        )
        return HTMLResponse(
            f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>{title}</title><style>{STYLE}</style>'
            f'<p><a href="/">Calls</a> · <a href="/facts">Facts the receptionist may use</a></p>{sample}<h1>{title}</h1>{body}</html>'
        )

    e = lambda v: html.escape(str(v if v is not None else ""))  # noqa: E731

    @app.get("/", dependencies=[Depends(staff)])
    def calls():
        rows = "".join(
            f"<tr><td><a href='/calls/{e(c['call_id'])}'>{e(c['started_at'][:16].replace('T', ' '))}</a><td>{e(c['caller_name'] or c['from_number'])}<td>{e(c['intent'])}<td>{e(c['outcome'])}"
            f"<td>{e(c['summary'])}<td class=bad>{e(c['review'])}"
            for c in store.rows("SELECT * FROM calls ORDER BY n DESC LIMIT 200")
        )
        return page(
            "Calls",
            f"<div class=wrap><table><tr><th>Started (UTC)<th>Caller<th>Intent<th>Outcome<th>Summary<th>Review</tr>{rows}</table></div>",
        )

    @app.get("/calls/{call_id}", dependencies=[Depends(staff)])
    def one_call(call_id: str):
        c = store.one("SELECT * FROM calls WHERE call_id=?", call_id)
        if not c:
            raise HTTPException(404)
        messages = "".join(
            f"<p><b>{'URGENT ' if m['urgent'] else ''}Message from {e(m['name'])} {e(m['phone'])}:</b> {e(m['body'])}</p>"
            for m in store.rows("SELECT * FROM messages WHERE call_id=?", call_id)
        )
        steps = "".join(
            f"<tr><td>{e(r['at'][11:19])}<td>{e(r['step'])}<td>{e(r['input'])}<td>{e(r['result'])}<td class=bad>{e(r['error'])}"
            for r in store.rows("SELECT * FROM log WHERE call_id=? ORDER BY id", call_id)
        )
        return page(
            "Call " + e(c["started_at"][:16].replace("T", " ")),
            f"<p>{e(c['from_number'])} {e(c['caller_name'])} · {e(c['outcome'])} · {round(c['seconds'] / 60, 1)} min</p><p>{e(c['summary'])}</p><p class=bad>{e(c['review'])}</p>"
            f"{messages}<h2>What happened</h2><div class=wrap><table><tr><th>Time<th>Step<th>Input<th>Result<th>Error</tr>{steps}</table></div><h2>Transcript</h2><pre>{e(c['transcript'])}</pre>",
        )

    @app.get("/facts", dependencies=[Depends(staff)])
    def facts(saved: int = 0):
        token = hmac.new(s.get("ADMIN_PASSWORD").encode(), b"facts-form", hashlib.sha256).hexdigest()
        return page(
            "Facts the receptionist may use",
            ("<p><b>Saved. The next call uses this text.</b></p>" if saved else "")
            + f"<form method=post><input type=hidden name=token value={token}><label>Prices, hours, policies<textarea name=text>{e(store.setting('knowledge', s.knowledge_seed))}</textarea></label><p><button>Save</button></form>",
        )

    @app.post("/facts", dependencies=[Depends(staff)])
    def save_facts(text: str = Form(max_length=20000), token: str = Form()):
        if not secrets.compare_digest(
            token.encode(),
            hmac.new(s.get("ADMIN_PASSWORD").encode(), b"facts-form", hashlib.sha256).hexdigest().encode(),
        ):
            raise HTTPException(403)
        store.log("", "facts edited", store.setting("knowledge", s.knowledge_seed), text)
        store.set_setting("knowledge", text.replace("{{", "{ {").strip())
        return RedirectResponse("/facts?saved=1", 303)

    return app
