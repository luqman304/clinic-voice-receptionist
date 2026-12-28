"""Clients for the outside services: Google Calendar and Sheets, Twilio, HubSpot, Slack, Retell."""

import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import httpx
import jwt


class ServiceError(Exception):
    """`unclear` means the other side may have done the work: do not blindly repeat it."""

    def __init__(self, message: str, status: int = 0, unclear: bool = False):
        super().__init__(message)
        self.status, self.unclear = status, unclear


def call(client: httpx.Client, method: str, url: str, *, tries: int = 1, ok=(200, 201, 204), **kw) -> httpx.Response:
    for attempt in range(1, tries + 1):
        try:
            r = client.request(method, url, **kw)
        except httpx.ConnectError as e:
            error = ServiceError(f"no connection: {e}")
        except httpx.HTTPError as e:
            error = ServiceError(f"{type(e).__name__}", unclear=True)
        else:
            if r.status_code in ok:
                return r
            error = ServiceError(
                f"HTTP {r.status_code}: {r.text[:200]}",
                r.status_code,
                unclear=r.status_code >= 500 and r.status_code != 503,
            )
            if r.status_code < 500 and r.status_code != 429:
                raise error
        if attempt < tries:
            time.sleep(0.4 * 2 ** (attempt - 1))
    raise error


class Google:
    """Service account access. The client shares only the calendars and the sheet this system needs."""

    SCOPES = "https://www.googleapis.com/auth/calendar https://www.googleapis.com/auth/spreadsheets"

    def __init__(self, settings):
        self.account = json.loads(Path(settings.get("GOOGLE_SERVICE_ACCOUNT_FILE")).read_text())
        self.calendar_url = settings.get("GOOGLE_CALENDAR_URL", "https://www.googleapis.com/calendar/v3")
        self.sheets_url = settings.get("GOOGLE_SHEETS_URL", "https://sheets.googleapis.com/v4")
        self.sheet = settings.get("GOOGLE_SHEET_ID")
        self.http = httpx.Client(timeout=httpx.Timeout(4, connect=2))
        self.lock, self.token, self.expires = threading.Lock(), "", 0.0

    def _headers(self) -> dict:
        with self.lock:
            if time.time() > self.expires - 60:
                now = int(time.time())
                claim = {
                    "iss": self.account["client_email"],
                    "scope": self.SCOPES,
                    "aud": self.account["token_uri"],
                    "iat": now,
                    "exp": now + 3600,
                }
                assertion = jwt.encode(claim, self.account["private_key"], algorithm="RS256")
                body = call(
                    self.http,
                    "POST",
                    self.account["token_uri"],
                    tries=2,
                    data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
                ).json()
                self.token, self.expires = body["access_token"], time.time() + body["expires_in"]
            return {"Authorization": f"Bearer {self.token}"}

    def busy(self, calendars: list[str], start: datetime, end: datetime) -> dict[str, list[tuple[datetime, datetime]]]:
        body = {"timeMin": start.isoformat(), "timeMax": end.isoformat(), "items": [{"id": c} for c in calendars]}
        data = call(
            self.http, "POST", f"{self.calendar_url}/freeBusy", tries=2, headers=self._headers(), json=body
        ).json()["calendars"]
        out = {}
        for c in calendars:
            found = data.get(c, {"errors": [{"reason": "missing"}]})
            if found.get(
                "errors"
            ):  # Google answers 200 with an error per calendar, for example when it is no longer shared
                raise ServiceError(f"calendar not readable: {found['errors'][0].get('reason')}")
            out[c] = [(datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"])) for b in found["busy"]]
        return out

    def _event(self, calendar: str, event_id: str = "") -> str:
        return f"{self.calendar_url}/calendars/{quote(calendar, safe='')}/events" + (f"/{event_id}" if event_id else "")

    def insert(self, calendar: str, event: dict) -> None:
        # We choose the event id, so repeating a request that timed out cannot create a second event.
        try:
            call(self.http, "POST", self._event(calendar), tries=2, headers=self._headers(), json=event)
        except ServiceError as e:
            if e.status != 409:
                raise

    def remove(self, calendar: str, event_id: str) -> None:
        call(
            self.http,
            "DELETE",
            self._event(calendar, event_id),
            tries=2,
            ok=(200, 204, 404, 410),
            headers=self._headers(),
        )

    def upcoming(self, calendar: str, start: datetime) -> dict[str, dict]:
        """Every event from `start` on, by id, so that changes staff make by hand are noticed."""
        out, page = {}, ""
        while True:
            params = {
                "timeMin": start.isoformat(),
                "singleEvents": "true",
                "maxResults": 2500,
                "fields": "nextPageToken,items(id,status,start,end)",
            }
            data = call(
                self.http,
                "GET",
                self._event(calendar),
                tries=2,
                headers=self._headers(),
                params=params | ({"pageToken": page} if page else {}),
            ).json()
            out |= {e["id"]: e for e in data.get("items", [])}
            page = data.get("nextPageToken", "")
            if not page:
                return out

    def write_row(self, tab: str, row: int, values: list) -> None:
        """Writes to a fixed row, so writing the same record twice changes nothing. RAW: caller text can never run as a formula."""
        cells = f"{tab}!A{row}"
        call(
            self.http,
            "PUT",
            f"{self.sheets_url}/spreadsheets/{self.sheet}/values/{cells}",
            tries=2,
            headers=self._headers(),
            params={"valueInputOption": "RAW"},
            json={"range": cells, "majorDimension": "ROWS", "values": [values]},
        )

    def ensure_tabs(self, tabs: list[str]) -> None:
        url = f"{self.sheets_url}/spreadsheets/{self.sheet}"
        have = {
            s["properties"]["title"]
            for s in call(self.http, "GET", url, headers=self._headers(), params={"fields": "sheets.properties.title"})
            .json()
            .get("sheets", [])
        }
        new = [{"addSheet": {"properties": {"title": t}}} for t in tabs if t not in have]
        if new:
            call(self.http, "POST", url + ":batchUpdate", headers=self._headers(), json={"requests": new})

    def ping(self, calendars: list[str]) -> None:
        now = datetime.now().astimezone()
        self.busy(calendars, now, now + timedelta(minutes=5))


class Twilio:
    def __init__(self, settings):
        self.base = settings.get("TWILIO_URL", "https://api.twilio.com")
        self.sid, self.sender = settings.get("TWILIO_ACCOUNT_SID"), settings.get("TWILIO_FROM")
        self.http = httpx.Client(timeout=10, auth=(self.sid, settings.get("TWILIO_AUTH_TOKEN")))

    def send(self, to: str, body: str) -> str:
        sender = {"MessagingServiceSid": self.sender} if self.sender.startswith("MG") else {"From": self.sender}
        return call(
            self.http,
            "POST",
            f"{self.base}/2010-04-01/Accounts/{self.sid}/Messages.json",
            data={"To": to, "Body": body, **sender},
        ).json()["sid"]


class HubSpot:
    def __init__(self, settings):
        self.base = settings.get("HUBSPOT_URL", "https://api.hubapi.com")
        self.http = httpx.Client(timeout=10, headers={"Authorization": f"Bearer {settings.get('HUBSPOT_TOKEN')}"})

    def save_job(self, properties: dict) -> str:
        """Creates the job, or updates the one with the same job_reference."""
        search = {
            "filterGroups": [
                {"filters": [{"propertyName": "job_reference", "operator": "EQ", "value": properties["job_reference"]}]}
            ],
            "limit": 1,
        }
        found = call(self.http, "POST", f"{self.base}/crm/v3/objects/deals/search", tries=2, json=search).json()[
            "results"
        ]
        if found:
            call(
                self.http,
                "PATCH",
                f"{self.base}/crm/v3/objects/deals/{found[0]['id']}",
                tries=2,
                json={"properties": properties},
            )
            return found[0]["id"]
        # job_reference is a unique property, so a repeated create is refused instead of doubled.
        return call(self.http, "POST", f"{self.base}/crm/v3/objects/deals", json={"properties": properties}).json()[
            "id"
        ]


class Slack:
    def __init__(self, settings):
        self.url, self.http = settings.get("SLACK_WEBHOOK_URL"), httpx.Client(timeout=10)

    def send(self, text: str) -> None:
        if self.url:
            call(self.http, "POST", self.url, tries=2, json={"text": text})


class Retell:
    def __init__(self, settings):
        self.base = settings.get("RETELL_URL", "https://api.retellai.com")
        self.http = httpx.Client(timeout=20, headers={"Authorization": f"Bearer {settings.get('RETELL_API_KEY')}"})

    def request(self, method: str, path: str, body: dict | None = None) -> dict:
        r = call(self.http, method, self.base + path, tries=2 if method == "GET" else 1, json=body)
        return r.json() if r.content else {}
