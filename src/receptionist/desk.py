"""What the receptionist can do during a call. Every rule that matters is enforced here, not in the prompt."""

import re
import unicodedata
import uuid
from datetime import UTC, date, datetime, timedelta

from . import slots
from .services import ServiceError
from .store import now_iso

HELD = "('pending','booked')"


def clean_phone(raw: str, country: str) -> str:
    digits = re.sub(r"[^\d+]", "", str(raw or ""))
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    elif digits.startswith("0"):
        digits = f"+{country}{digits[1:]}"
    elif digits and not digits.startswith("+"):
        digits = "+" + digits if len(digits) > 10 else f"+{country}{digits}"
    digits = re.sub(rf"^\+{country}0", f"+{country}", digits)
    return digits if re.fullmatch(r"\+\d{8,15}", digits) else ""


def plain(text: str) -> str:
    return re.sub(
        r"[^a-z ]", " ", unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode().lower()
    ).strip()


def same_person(given: str, stored: str) -> bool:
    """A shared family name or full match. Speech recognition gets spelling slightly wrong, so one letter may differ."""
    a, b = plain(given).split(), plain(stored).split()
    if not a or not b:
        return False

    def close(x, y):
        if x == y:
            return True
        if min(len(x), len(y)) < 5 or abs(len(x) - len(y)) > 1:
            return False
        if len(x) == len(y):
            return sum(p != q for p, q in zip(x, y, strict=True)) == 1
        short, long = sorted((x, y), key=len)
        return any(long[:i] + long[i + 1 :] == short for i in range(len(long)))

    return close(a[-1], b[-1]) and (len(a) == 1 or len(b) == 1 or close(a[0], b[0]))


class Refused(Exception):
    """A rule said no. `reply` tells the agent what happened and what to do next."""

    def __init__(self, status: str, instruction: str, **extra):
        super().__init__(status)
        self.reply = {"status": status, "instruction": instruction, **extra}


class Desk:
    def __init__(self, settings, store, google, clock=lambda: datetime.now(UTC)):
        self.s, self.store, self.google, self.clock = settings, store, google, clock
        self.profile, self.tz = settings.profile, settings.tz

    # ---- tools the voice agent can call ----
    def run(self, tool: str, call: dict, args: dict) -> dict:
        call_id = call["call_id"]
        self.store.see_call(call_id, **({"from_number": call["from_number"]} if call.get("from_number") else {}))
        handler = {
            "check_availability": self.check_availability,
            "book_appointment": self.book,
            "find_appointment": self.find,
            "reschedule_appointment": self.reschedule,
            "cancel_appointment": self.cancel,
            "take_message": self.take_message,
        }[tool]
        error = ""
        try:
            reply = handler(call, args)
        except Refused as r:
            reply = r.reply
            error = reply.pop("log_error", "")
        self.store.log(call_id, tool, {k: v for k, v in args.items() if v}, reply, error)
        return reply

    def _language(self, args) -> str:
        return "fr" if str(args.get("language", "")).lower().startswith("fr") else "en"

    def _service(self, args) -> dict:
        service = self.s.service(str(args.get("service", "")).lower())
        if not service:
            raise Refused(
                "unknown_service",
                "Ask which of these the caller needs.",
                services=[x["id"] for x in self.profile["services"]],
            )
        return service

    def _area(self, args) -> str:
        if not self.s.is_trades:
            return ""
        code = re.sub(r"\D", "", str(args.get("postcode", "")))
        if len(code) != 5:
            raise Refused("postcode_needed", "Ask for the five digit postcode of the address.")
        if not any(code.startswith(p) for p in self.profile["service_area"]):
            raise Refused(
                "outside_area",
                "Say politely that this address is outside the area we cover. Do not book. Offer to take a message.",
            )
        return code

    def _calendar_down(self, e: ServiceError) -> Refused:
        return Refused(
            "calendar_unavailable",
            "The calendar cannot be reached. Do not offer or promise any time. Say so, and take a message with "
            "name, number and preferred time so that the team can call back.",
            log_error=f"calendar: {e}",
        )

    def _held(self, db_rows, calendar, start, end) -> bool:
        return any(
            r["calendar"] == calendar
            and slots.overlaps(datetime.fromisoformat(r["start"]), datetime.fromisoformat(r["end"]), start, end)
            for r in db_rows
        )

    def _free(self, service: dict, first: date, last: date) -> dict[datetime, str]:
        """Free start times and the first calendar that can take each one."""
        length = timedelta(minutes=service["minutes"])
        starts = list(slots.candidates(self.profile, self.tz, self.clock(), service["minutes"], first, last))
        if not starts:
            return {}
        try:
            busy = self.google.busy(self.s.calendars, starts[0], starts[-1] + length)
        except ServiceError as e:
            raise self._calendar_down(e) from e
        held = self.store.rows(f"SELECT calendar, start, end FROM appointments WHERE status IN {HELD}")
        out = {}
        for start in starts:
            for c in self.s.calendars:
                if not any(slots.overlaps(a, b, start, start + length) for a, b in busy[c]) and not self._held(
                    held, c, start, start + length
                ):
                    out[start] = c
                    break
        return out

    def _offer(self, service: dict, args: dict, language: str) -> dict:
        today = self.clock().astimezone(self.tz).date()
        try:
            day = date.fromisoformat(str(args.get("date") or "")[:10])
        except ValueError:
            day = None
        if day and day < today:
            raise Refused("date_in_past", f"That date has passed. Today is {today.isoformat()}. Ask for another day.")
        low, high = slots.PARTS.get(str(args.get("part_of_day") or "any"), (0, 24))
        wanted = None
        if day and re.fullmatch(r"\d{1,2}:\d{2}", str(args.get("time") or "")):
            hour, minute = map(int, args["time"].split(":"))
            if hour < 24 and minute < 60:
                wanted = datetime(day.year, day.month, day.day, hour, minute, tzinfo=self.tz)
        exact_day = True
        free = self._free(service, day or today, day or today + timedelta(days=14))
        picked = [s for s in free if low <= s.astimezone(self.tz).hour < high] or list(free)
        if day and not picked:
            exact_day = False
            picked = list(self._free(service, day, day + timedelta(days=14)))
        chosen = slots.choose(picked, wanted, self.profile["booking"]["offers"])
        if not chosen:
            raise Refused(
                "nothing_free", "Nothing is free in that period. Offer to look at a later date or take a message."
            )
        return {
            "status": "ok",
            "requested_time_free": bool(wanted and wanted in chosen),
            "requested_day_free": exact_day,
            "slots": [{"slot_id": s.isoformat(), "say": slots.spoken(s.astimezone(self.tz), language)} for s in chosen],
            "instruction": "Offer only these times. Do not invent others.",
        }

    def check_availability(self, call, args) -> dict:
        self._area(args)
        return self._offer(self._service(args), args, self._language(args))

    def _slot(self, args) -> datetime:
        try:
            start = datetime.fromisoformat(str(args.get("slot_id", "")))
            if start.tzinfo:
                return start.astimezone(self.tz)
        except ValueError:
            pass
        raise Refused("unknown_slot", "Use a slot_id exactly as returned by check_availability.")

    def _reserve(self, service: dict, start: datetime, details: dict, replaces: str = "") -> dict:
        """Takes the slot locally under a lock, then checks the shared calendar once more."""
        end = start + timedelta(minutes=service["minutes"])
        allowed = set(
            slots.candidates(self.profile, self.tz, self.clock(), service["minutes"], start.date(), start.date())
        )
        taken = Refused(
            "slot_taken", "That time is no longer available. Call check_availability again and offer the new times."
        )
        if start not in allowed:
            raise taken
        try:
            busy = self.google.busy(self.s.calendars, start, end)
        except ServiceError as e:
            raise self._calendar_down(e) from e
        # An appointment being moved by half an hour overlaps itself; its own event must not block it.
        own = self.store.one("SELECT * FROM appointments WHERE id=?", replaces) if replaces else None

        def blocked(c):
            for a, b in busy[c]:
                if not slots.overlaps(a, b, start, end):
                    continue
                if (
                    own
                    and own["calendar"] == c
                    and a == datetime.fromisoformat(own["start"])
                    and b == datetime.fromisoformat(own["end"])
                ):
                    continue
                return True
            return False

        with self.store.transaction() as db:
            held = [
                dict(r)
                for r in db.execute(
                    f"SELECT calendar, start, end FROM appointments WHERE status IN {HELD} AND id != ?", (replaces,)
                )
            ]
            calendar = next(
                (c for c in self.s.calendars if not blocked(c) and not self._held(held, c, start, end)), None
            )
            if not calendar:
                raise taken
            row = {
                "id": uuid.uuid4().hex,
                "calendar": calendar,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "service": service["id"],
                "status": "pending",
                "created_at": now_iso(),
                **details,
            }
            row["event_id"] = row["id"]
            db.execute(
                f"INSERT INTO appointments ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values())
            )
        return row

    def _event(self, row: dict) -> dict:
        service = self.s.service(row["service"])
        where = {"location": f"{row['address']}, {row['postcode']}"} if row.get("address") else {}
        return {
            "id": row["event_id"],
            "summary": f"{service['en']}: {row['name']}",
            "description": f"Phone: {row['phone']}\nBooked by the phone receptionist.",
            "start": {"dateTime": row["start"], "timeZone": str(self.tz)},
            "end": {"dateTime": row["end"], "timeZone": str(self.tz)},
            **where,
        }

    def _put_in_calendar(self, row: dict) -> None:
        try:
            self.google.insert(row["calendar"], self._event(row))
        except ServiceError as e:
            self.store.run("UPDATE appointments SET status='failed' WHERE id=?", row["id"])
            if (
                e.unclear or e.status >= 500
            ):  # it may exist after all: make sure it does not stay in the calendar unseen
                self.store.enqueue(
                    f"remove:{row['event_id']}",
                    "remove_event",
                    {"calendar": row["calendar"], "event_id": row["event_id"]},
                )
            raise self._calendar_down(e) from e
        self.store.run("UPDATE appointments SET status='booked' WHERE id=?", row["id"])

    def _contact(self, call, args) -> tuple[str, str]:
        name = re.sub(r"\s+", " ", str(args.get("name") or "")).strip()[:80]
        phone = clean_phone(args.get("phone") or call.get("from_number"), self.profile["phone_country_code"])
        if not plain(name):
            raise Refused("name_needed", "Ask for the caller's first and last name.")
        if not phone:
            raise Refused("phone_needed", "Ask for a phone number, digit by digit, and read it back.")
        return name, phone

    def _describe(self, row: dict, language: str) -> dict:
        start = datetime.fromisoformat(row["start"]).astimezone(self.tz)
        return {
            "appointment_id": row["id"][:8],
            "service": self.s.service(row["service"])[language],
            "when": slots.spoken(start, language),
            "name": row["name"],
        }

    def text(self, row: dict, kind: str) -> str:
        """SMS texts carry the time only, never the reason for the visit: other people may see the phone."""
        fr = row["language"] == "fr"
        business = self.profile["business"]["name"]
        when = slots.spoken(datetime.fromisoformat(row["start"]).astimezone(self.tz), row["language"])
        number = self.s.get("RETELL_PHONE_NUMBER")
        change = (
            (f" Pour modifier ou annuler : {number}." if fr else f" To change or cancel, call {number}.")
            if number
            else ""
        )
        return {
            "confirm": (
                f"{business} : rendez-vous confirmé le {when}."
                if fr
                else f"{business}: your appointment is confirmed for {when}."
            )
            + change,
            "moved": (
                f"{business} : rendez-vous déplacé au {when}."
                if fr
                else f"{business}: your appointment has moved to {when}."
            )
            + change,
            "cancelled": f"{business} : votre rendez-vous du {when} est annulé."
            if fr
            else f"{business}: your appointment on {when} is cancelled.",
            "reminder": (
                f"{business} : rappel de votre rendez-vous le {when}."
                if fr
                else f"{business}: a reminder of your appointment on {when}."
            )
            + change,
        }[kind]

    def _tell(self, row: dict, kind: str) -> bool:
        if not row["sms_ok"]:
            return False
        self.store.enqueue(
            f"sms:{kind}:{row['id']}",
            "sms",
            {"to": row["phone"], "body": self.text(row, kind), "call_id": row["call_id"]},
        )
        return True

    def _plan_reminder(self, row: dict) -> None:
        at = datetime.fromisoformat(row["start"]) - timedelta(hours=self.profile["reminder_hours_before"])
        if row["sms_ok"] and at > self.clock() + timedelta(hours=2):
            self.store.enqueue(f"reminder:{row['id']}", "reminder", {"appointment": row["id"]}, at=at.timestamp())

    def _job(self, reference: str, stage: str, **p) -> None:
        jobs = self.profile["jobs"]
        self.store.enqueue(
            f"job:{reference}",
            "job",
            {"job_reference": reference, "pipeline": jobs["pipeline"], "dealstage": jobs[stage], **p},
            replace=True,
        )

    def book(self, call, args) -> dict:
        language, service, code = self._language(args), self._service(args), self._area(args)
        name, phone = self._contact(call, args)
        address = str(args.get("address") or "").strip()[:200]
        if self.s.is_trades and not address:
            raise Refused("address_needed", "Ask for the street address for the visit.")
        start = self._slot(args)
        done = self.store.one(
            "SELECT * FROM appointments WHERE call_id=? AND start=? AND service=? AND phone=? AND status='booked'",
            call["call_id"],
            start.isoformat(),
            service["id"],
            phone,
        )
        row = done or self._reserve(
            service,
            start,
            {
                "call_id": call["call_id"],
                "name": name,
                "phone": phone,
                "language": language,
                "sms_ok": int(args.get("sms_ok") is not False),
                "address": address,
                "postcode": code,
            },
        )
        if not done:
            self._put_in_calendar(row)
        sent = self._tell(row, "confirm")
        self._plan_reminder(row)
        if self.s.is_trades:
            self._job(
                row["id"],
                "stage",
                dealname=f"{service['en']}: {name}",
                description=f"{row['start']}\n{address}, {code}\n{phone}",
            )
        return {
            "status": "booked",
            **self._describe(row, language),
            "sms_confirmation": sent,
            "instruction": "Read the service, day and time back to the caller and ask if they are right before ending the call.",
        }

    def _lookup(self, call, args) -> list[dict]:
        name, phone = self._contact(call, args)
        now = self.clock().isoformat()
        mine = self.store.rows("SELECT * FROM appointments WHERE phone=? AND status='booked' ORDER BY start", phone)
        found = [
            r
            for r in mine
            if same_person(name, r["name"]) and datetime.fromisoformat(r["end"]) > datetime.fromisoformat(now)
        ]
        if not found:  # the same answer whether the phone or the name was wrong, so nothing leaks
            raise Refused(
                "not_found",
                "No upcoming appointment matches that name and number. Check the spelling and the number once, then offer to take a message.",
            )
        return found

    def find(self, call, args) -> dict:
        return {
            "status": "found",
            "appointments": [self._describe(r, self._language(args)) for r in self._lookup(call, args)],
            "instruction": "Confirm with the caller which appointment they mean before changing anything.",
        }

    def _pick(self, call, args) -> dict:
        found = [r for r in self._lookup(call, args) if r["id"].startswith(str(args.get("appointment_id") or "?"))]
        if not found:
            raise Refused("unknown_appointment", "Call find_appointment first and use its appointment_id.")
        return found[0]

    def reschedule(self, call, args) -> dict:
        language = self._language(args)
        start = self._slot(args)
        moved = self.store.one(
            "SELECT * FROM appointments WHERE call_id=? AND start=? AND status='booked' AND revision>0",
            call["call_id"],
            start.isoformat(),
        )
        if moved and same_person(args.get("name", ""), moved["name"]):
            return {"status": "moved", **self._describe(moved, language), "sms_confirmation": bool(moved["sms_ok"])}
        old = self._pick(call, args)
        service = self.s.service(old["service"])
        keep = {k: old[k] for k in ("name", "phone", "sms_ok", "address", "postcode")}
        row = self._reserve(
            service,
            start,
            {"call_id": call["call_id"], "language": language, "revision": old["revision"] + 1, **keep},
            replaces=old["id"],
        )
        self._put_in_calendar(row)  # the new time is safe before the old one is let go
        self.store.run("UPDATE appointments SET status='moved' WHERE id=?", old["id"])
        self.store.enqueue(
            f"remove:{old['event_id']}", "remove_event", {"calendar": old["calendar"], "event_id": old["event_id"]}
        )
        sent = self._tell(row, "moved")
        self._plan_reminder(row)
        if self.s.is_trades:
            self._job(
                old["id"],
                "stage",
                dealname=f"{service['en']}: {row['name']} (moved)",
                description=f"Moved to {row['start']}\n{row['address']}, {row['postcode']}\n{row['phone']}",
            )
        return {
            "status": "moved",
            **self._describe(row, language),
            "sms_confirmation": sent,
            "instruction": "Read the new day and time back to the caller.",
        }

    def cancel(self, call, args) -> dict:
        language = self._language(args)
        gone = self.store.one(
            "SELECT * FROM appointments WHERE id LIKE ? AND status='cancelled'",
            str(args.get("appointment_id") or "?")[:32].replace("%", "") + "%",
        )
        if (
            gone
            and same_person(args.get("name", ""), gone["name"])
            and gone["phone"]
            == clean_phone(args.get("phone") or call.get("from_number"), self.profile["phone_country_code"])
        ):
            return {"status": "cancelled", **self._describe(gone, language)}
        row = self._pick(call, args)
        try:
            self.google.remove(row["calendar"], row["event_id"])
        except ServiceError as e:
            raise self._calendar_down(e) from e
        self.store.run("UPDATE appointments SET status='cancelled' WHERE id=?", row["id"])
        sent = self._tell(row, "cancelled")
        self.store.log(call["call_id"], "appointment cancelled", row["id"])
        if self.s.is_trades:
            self._job(
                row["id"],
                "stage",
                dealname=f"CANCELLED {self.s.service(row['service'])['en']}: {row['name']}",
                description="Cancelled by phone",
            )
        return {"status": "cancelled", **self._describe(row, language), "sms_confirmation": sent}

    def take_message(self, call, args) -> dict:
        body = str(args.get("message") or "").strip()[:1500]
        if not body:
            raise Refused("message_needed", "Ask what the message is.")
        phone = clean_phone(args.get("phone") or call.get("from_number"), self.profile["phone_country_code"])
        if not phone:
            raise Refused("phone_needed", "Ask for a number to call back.")
        name, urgent = str(args.get("name") or "").strip()[:80], args.get("urgent") is True
        self.store.run(
            "INSERT OR IGNORE INTO messages (call_id, name, phone, body, urgent, created_at) VALUES (?,?,?,?,?,?)",
            call["call_id"],
            name,
            phone,
            body,
            int(urgent),
            now_iso(),
        )
        # The SMS says who and how to reach them. The content stays in the protected record: it can be medical.
        to = self.s.get("ON_CALL_NUMBER") if urgent else self.s.get("STAFF_ALERT_SMS")
        label = "URGENT message" if urgent else "New message"
        self.store.enqueue(
            f"message:{call['call_id']}:{'urgent' if urgent else 'normal'}",
            "sms",
            {
                "to": to,
                "body": f"{label} from {name or 'a caller'}, {phone}. Read it: {self.s.get('PUBLIC_URL')}/calls/{call['call_id']}",
                "call_id": call["call_id"],
            },
        )
        if urgent and self.s.is_trades:
            self._job(
                call["call_id"],
                "emergency_stage",
                dealname=f"EMERGENCY: {name or phone}",
                description=f"{body}\n{args.get('address') or ''} {args.get('postcode') or ''}\n{phone}",
            )
        return {"status": "saved", "instruction": "Tell the caller the team has the message and will call back."}

    # ---- what the agent is told when a call arrives ----
    def briefing(self, from_number: str = "") -> dict[str, str]:
        now = self.clock().astimezone(self.tz)
        open_now = slots.is_open(self.profile, now, self.tz)
        b, urgent = self.profile["business"], self.profile["urgent"]
        can_transfer = open_now or urgent["transfer_after_hours"]
        hours_en = "" if open_now else " We are closed right now, but I can book an appointment or take a message."
        hours_fr = (
            "" if open_now else " Nous sommes fermés pour le moment, mais je peux prendre un rendez-vous ou un message."
        )
        days = [now.date() + timedelta(days=i) for i in range(15)]
        return {
            "greeting": f"Hello, {b['spoken_name_en']}, I'm the automated assistant. This call is recorded.{hours_en} How can I help? "
            f"{b['spoken_name_fr']}, bonjour, je suis l'assistant automatique, et cet appel est enregistré.{hours_fr} Vous pouvez me parler en français.",
            "now": f"{now:%A} {now:%Y-%m-%d %H:%M}",
            "calendar_days": ", ".join(f"{d:%a} {d.isoformat()}" for d in days),
            "opening_state": "open" if open_now else "closed",
            "urgent_rule": (
                "Call transfer_urgent at once. Do not finish the current question first. If the transfer fails, call take_message with urgent true."
                if can_transfer
                else "Nobody can take the call right now. Say so, call take_message with urgent true, and say the on-call contact is being alerted."
            ),
            "transfer_number": self.s.get("TRANSFER_NUMBER") if open_now else self.s.get("ON_CALL_NUMBER"),
            "caller_number": from_number or "unknown",
            "knowledge": self.store.setting("knowledge", self.s.knowledge_seed),
        }

    def urgent_words(self, transcript: str) -> list[str]:
        """Only what the caller said, not the agent's own words."""
        said = (
            " ".join(line[5:] for line in transcript.splitlines() if line.startswith("User:")).lower().replace("’", "'")
        )
        return [k for k in self.profile["urgent"]["keywords"] if k in said]
