# An AI receptionist that books real appointments

Callers ring a normal phone number. An automated assistant answers in English or French, books, moves and cancels
appointments in Google Calendar, texts a confirmation, takes messages, and puts urgent callers through to a person. Every
call ends up in a Google Sheet.

The same build runs two businesses by configuration: **Cabinet Dentaire Belleville**, a dental clinic, and **Clim & Chaud
Services**, a heating company with emergency routing, a service area and a job pipeline. Both are fictional. All data is
sample data.

**Live:** https://clinic-voice-receptionist.onrender.com (free hosting: the first visit can take a minute)

![A finished call on the live site: the slot in the calendar, the text and the call record](docs/live.jpg)

Play the caller by typing, in English or French. Book, move or cancel a visit, say it is urgent, or disconnect the
calendar and call again. The page shows the calendars, the texts, the steps the server took and the call record.

**What is real there:** this server, its booking rules, its database and its signed requests, one private copy per visitor.
**What is not:** nobody speaks. On a phone line Retell AI listens and talks; the page uses [fixed rules](live/talker.py)
instead, so it understands fewer phrasings. Google and Twilio are [stand-ins](sandbox/vendors.py), and no text is sent.

## How it works

```mermaid
flowchart LR
  A[Caller] <--> B[Retell AI<br/>voice]
  B <-->|signed requests| C[This server<br/>rules]
  C <--> D[Google Calendar]
  C --> E[Texts, Twilio]
  C --> F[Google Sheet<br/>Calls, Weekly]
  C --> G[HubSpot jobs<br/>trades only]
  B -->|urgent| H[Person on duty]
```

Retell does the listening and speaking. This server decides what is allowed: which times exist, whether a slot is still free,
whose appointment it is, which postcodes are served. The voice model cannot override those rules.

| Part | File |
|---|---|
| Booking rules and tools | [`desk.py`](src/receptionist/desk.py), [`slots.py`](src/receptionist/slots.py) |
| Texts, reminders, sheets, retries, self check | [`worker.py`](src/receptionist/worker.py) |
| Prompt and tool definitions | [`agent.py`](src/receptionist/agent.py) |
| Web server and staff pages | [`app.py`](src/receptionist/app.py) |

Staff open the server's address with the admin password. They see each call with its transcript and every step taken, and can
edit the facts (prices, hours, policies) the assistant may use. A change applies to the next call.

## How it fails

| If this breaks | This happens |
|---|---|
| Google Calendar | No times are offered. The assistant says so and takes a message. The error is on the call record and staff get a text. Booking resumes by itself. |
| Two callers want the same slot | Slots are taken under a lock, then checked against the calendar. The second caller is offered other times. |
| Twilio | Texts are retried with growing waits. Staff are alerted on Slack if you set it up. |
| The transfer does not connect | The on-call person gets a "call back now" text, and the assistant takes a message. |
| The assistant ignores an urgent word | After the call, the on-call person is texted and the call is flagged. |
| Google Sheets | Calls are kept locally and written when it works again. |
| Retell never reports the end of a call | The server asks for the call record after 15 minutes. |
| Staff move or delete a visit in the calendar | Their change wins, within 5 minutes. No reminder goes out for a deleted visit. |

Known limits:

- If this server is down, Retell still answers with the last published facts but cannot book. The assistant is told to say so.
- Someone adding a visit by hand in the same second as a phone booking can still overlap it.
- A text that times out at Twilio is not sent again, to avoid doubles. Staff are alerted instead.
- Speech recognition covering two languages is less accurate than one language, by Retell's own account.
- The Vapi version, a stretch goal in the brief, is not built.

## Set up

You need a server with Docker and a domain name. All accounts must belong to the client.

1. **Google.** Create a service account, enable the Calendar and Sheets APIs, download its key file. Share each dentist's or
   technician's calendar ("make changes to events") and one empty sheet (editor) with the account's email address.
2. **Twilio.** An account and a number that can send texts to your customers' country.
3. **Phone number.** Retell sells US and Canadian numbers. For a French number, buy one from Twilio and
   [import it into Retell](https://docs.retellai.com/deploy/twilio.md). French numbers need proof of identity and address.
4. **Retell.** An API key, the one with the webhook badge. Pick a voice that speaks both languages and put its id in
   `config/<profile>.json`.
5. **HubSpot**, trades only: a private app that can read and write deals and create deal properties.
6. Copy `.env.example` to `.env` and fill it in. `PROFILE` is `clinic` or `hvac`. Then:

```bash
docker compose up -d --build
```

```bash
docker compose run --rm reception python scripts/provision.py
```

The second command creates the assistant and links it to the number. Run it again after changing `config/`.

7. Point an uptime monitor at `https://<your address>/health`. It answers 503 when the calendar, the texts or the background
   worker are in trouble.
8. Make the 15 calls in [`docs/test-calls.md`](docs/test-calls.md).

## Configuration

| Where | What |
|---|---|
| `config/<profile>.json` | Name, languages, opening hours, closed dates, services and lengths, urgent words, service area, reminder time, voice, model |
| `config/knowledge/<profile>.md` | First version of the facts. Afterwards edit them on the staff page. |
| `.env` | Accounts, numbers, addresses |

## Tests

```bash
pip install -e ".[dev]"
pytest
python scripts/evaluate.py
```

- `pytest` plays Retell against the real server, with a [local stand-in](sandbox/vendors.py) for each outside service.
- It also holds whole conversations with the [live page](live/server.py) in both languages.
- [CI](.github/workflows/ci.yml) runs all of this on every push. It then books 30 visits in a container held to the free
  host's 512 MB of memory and 0.1 processor.
- `evaluate.py` holds the 15 conversations as text with the real prompt and a real model. It needs an Anthropic key.

| Acceptance test | Result |
|---|---|
| 15 scripted calls, driven by the test program | Expected outcome in 15 of 15 |
| Calendar matches bookings and texts | Yes |
| Double bookings, including 12 callers wanting one slot at once | 0 |
| Calendar disconnected | Message taken, error on the record, staff texted |
| Right action chosen by the voice model | **Not yet measured.** Run `evaluate.py`. |
| Live calls, transfer to a real phone, answer within two rings | **Not yet tested.** Needs the accounts above. |

The Docker set-up has not been run on a fresh machine yet.

Run the live page yourself, with nothing to sign up for:

```bash
docker build -f live/Dockerfile -t reception-live . && docker run --rm -p 10000:10000 reception-live
```

Then open http://localhost:10000.

## Handing over to a client

1. The client opens each account in their own name and invites you.
2. Set `sample_data` to false and replace the hours, services and facts with theirs.
3. Make the 15 test calls together. Then unshare the calendar, call, and show them the message and the alert.
4. Remove your access.

## Rules this build keeps

- It only answers calls. There is no code path that dials out, except the transfer. No outbound agent is attached to the number.
- Texts go only to callers who agreed. They carry the time, never the reason for the visit.
- The clinic assistant never assesses symptoms and never says whether something can wait. It names the emergency number.
- It says it is automated and that the call is recorded.
- A real clinic in the EU needs a data processing agreement with Retell, Twilio, Google and the hosting company, and should
  check where each stores data. In France, storing health data may require certified (HDS) hosting. Recordings are kept 30 days
  by default (`retention_days`). Ask a lawyer before going live.
