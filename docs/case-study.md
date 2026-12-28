# Case study: "The phone rings while my hands are in someone's mouth"

*Demonstration project. Cabinet Dentaire Belleville is a fictional clinic and all data is sample data.*

**The problem, in the owner's words.** "We miss calls when we are with a patient, and at lunch, and after six. People do not
leave a voicemail. They call the next dentist."

**Before.** One person answered the phone between other tasks. Bookings were typed in by hand. Nobody knew how many calls
were missed.

**What was built.** The clinic's number is answered at any hour, in English or French. The assistant answers questions from
the clinic's own price list and rules, offers up to three free times, books, reads the appointment back and texts a
confirmation. It moves and cancels appointments after checking name and number. Urgent callers are put through to a person.
Outside opening hours it says the clinic is closed, then books or takes a message.

A heating company runs on the same build with other settings: emergencies go to the technician on duty at any hour, addresses
outside the service area are declined, and each visit becomes a job in the CRM.

**How it fails safely.** We disconnected the calendar on purpose. The assistant stopped offering times, took a message, wrote
the error on the call record and texted the staff. When the calendar came back, booking resumed by itself.

**Measured on 15 scripted calls, in a test environment with simulated outside services.**

| | |
|---|---|
| Calls that ended as planned | 15 of 15 |
| Double bookings | 0, also with 12 callers after one slot |
| Bookings, moves and cancellations texted | All |
| Real phone calls | Not yet made |

**Privacy.** Built for GDPR with a data processing agreement. No medical advice, no triage, and no reason for the visit in
any text message.

**Offer.** Test: a 14-day pilot, after hours only, with capped minutes, on the clinic's own account. Starter: full set-up and
a monthly care plan.

**Tools.** Retell AI, Python, FastAPI, Google Calendar, Google Sheets, Twilio, HubSpot.
