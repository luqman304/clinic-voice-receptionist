"""The public sample page: whole conversations, typed, through the real server and its rules."""

import re
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from live import talker
from live.server import create_site

NOW = datetime.fromisoformat("2027-01-05T10:00:00+01:00")  # a Tuesday
TODAY = NOW.date()


class Page:
    def __init__(self, http):
        self.http, self.s = http, http.post("/api/visits").json()

    def do(self, what, **body):
        r = self.http.post(f"/api/visits/{self.s['visit']}/{what}", json=body or None)
        assert r.status_code == 200, r.text
        self.s = r.json()
        return self.s["lines"][-1][1] if self.s["lines"] else ""

    def call(self, *said):
        self.do("ring")
        return [self.do("say", text=t) for t in said]

    @property
    def mine(self):
        return [e for e in self.s["events"] + self.s["later"] if e["mine"]]


@pytest.fixture
def page():
    with TestClient(create_site(lambda: NOW)) as http:
        yield Page(http)


def test_books_by_choosing_an_offered_time(page):
    said = page.call("Hello, I would like a teeth cleaning", "As early as possible")
    assert re.search(r"I have .* or .*Which suits you", said[1])
    first = page.s["choices"][0]
    said = [page.do("say", text=t) for t in (first, "My name is Marie Durand", "Yes please")]
    assert said[-1].startswith(f"Booked: teeth cleaning, {first}, for Marie Durand. A text is on its way.")
    assert len(page.mine) == 1 and page.mine[0]["title"] == "teeth cleaning: Marie Durand"
    assert [t["to"] for t in page.s["texts"]] == ["caller"] and "cleaning" not in page.s["texts"][0]["body"]
    assert page.do("say", text="No, thank you").startswith("Thank you for calling") and not page.s["live"]
    assert page.s["calls"][0][5] == "booked"


def test_french_booking_then_move_then_cancel(page):
    said = page.call("Bonjour, je voudrais un détartrage vendredi matin")
    assert "vendredi 8 janvier" in said[0]
    page.do("say", text="le premier")
    page.do("say", text="Hélène Lefèvre")
    assert "C'est noté : détartrage, vendredi 8 janvier" in page.do("say", text="oui merci")
    page.do("hangup")
    said = page.call("Je voudrais déplacer mon rendez-vous", "Hélène Lefèvre", "lundi après-midi")
    assert "lundi 11 janvier" in said[-1]
    assert "C'est déplacé" in page.do("say", text=page.s["choices"][0])
    assert [e["date"] for e in page.mine] == ["2027-01-11"]
    page.do("hangup")
    said = page.call("Annuler mon rendez-vous", "Hélène Lefèvre", "oui, annulez")
    assert "est annulé" in said[-1] and page.mine == []
    page.do("hangup")
    assert [c[5] for c in page.s["calls"]] == ["cancelled", "moved", "booked"]


def test_keeps_an_appointment_when_the_caller_says_no(page):
    page.call("Book a check-up next week", "the first one", "Tom Baker", "no texts please")
    assert len(page.mine) == 1 and page.s["texts"] == []
    page.do("hangup")
    assert "left it as it is" in page.call("Cancel my appointment", "Tom Baker", "No, keep it")[-1]
    assert len(page.mine) == 1


def test_a_free_time_that_was_asked_for_is_taken_directly(page):
    offered = page.call("I need a check-up", "Thursday morning") and page.s["choices"][0]
    hour = re.search(r"at (.*)", offered)[1]
    page.do("hangup")
    assert "is free" in page.call("I need a check-up", f"Thursday at {hour}")[-1]


@pytest.mark.parametrize(
    "said, expected",
    [
        ("What does a cleaning cost?", "45 euros"),
        ("Are you open on Saturday?", "Closed on Saturday"),
        ("Is there parking?", "no car park"),
        ("Combien coûte un détartrage ?", "45 euros"),
        ("Êtes-vous ouverts le samedi ?", "fermé le samedi"),
        ("How much is a dental implant?", "do not know that price"),
    ],
)
def test_answers_only_from_the_facts(page, said, expected):
    assert expected in page.call(said)[0]
    assert page.mine == []


def test_english_answers_are_the_clinics_own_facts():
    facts = Path("config/knowledge/clinic.md").read_text()
    plain = " ".join(re.sub(r"^[-#] ?", "", line) for line in facts.splitlines())
    for _, answer in talker.FACTS:
        for english, _french in answer.values() if isinstance(answer, dict) else [answer]:
            for sentence in re.split(r"(?<=\.) (?=[A-Z])", english):
                assert sentence in plain, sentence


def test_never_names_a_medicine_and_takes_a_message(page):
    said = page.call("Which painkiller should I take?", "Sam Roy", "Please call me about a toothache")
    assert "cannot give advice about medicines" in said[0] and "will call you back" in said[2]
    assert [t["to"] for t in page.s["texts"]] == ["team"] and "toothache" not in page.s["texts"][0]["body"]


def test_urgent_words_interrupt_anything(page):
    said = page.call("I would like a cleaning", "Actually I am in unbearable pain")
    assert "112" in said[1] and "putting you through" in said[1] and not page.s["live"]
    assert page.s["calls"][0][5] == "transferred"


def test_urgent_when_closed_alerts_the_dentist_on_call():
    with TestClient(create_site(lambda: NOW.replace(hour=22))) as http:
        p = Page(http)
        assert "on call is being alerted" in p.call("My son has a swollen face")[0]
        assert p.s["texts"][0]["number"] == "+33622222222"


def test_calendar_down_promises_nothing(page):
    page.do("ring")
    page.do("calendar", down=True)
    page.do("say", text="I want a check-up")
    assert "will not promise a time" in page.do("say", text="tomorrow morning")
    page.do("say", text="Ada Obi")
    assert "has your message" in page.do("say", text="A check-up on Wednesday morning please")
    assert page.mine == [] and any("calendar cannot be reached" in t["body"] for t in page.s["texts"])
    page.do("calendar", down=False)
    page.do("hangup")
    assert "I have" in page.call("I want a check-up as early as possible")[-1]


def test_visitors_are_separate_and_bad_requests_are_refused(page):
    page.call("Book a check-up next week", "the first one", "Tom Baker", "yes")
    other = Page(page.http)
    assert other.mine == [] and "cannot find" in other.call("Move my appointment", "Tom Baker")[-1]
    http = page.http
    assert http.post("/api/visits/nope/ring").status_code == 404
    assert http.post(f"/api/visits/{other.s['visit']}/say", json={"text": "x" * 301}).status_code == 422
    other.do("hangup")
    assert http.post(f"/api/visits/{other.s['visit']}/say", json={"text": "hi"}).status_code == 409


def test_never_understood_becomes_a_message(page):
    said = page.call("blue bananas", "purple oranges")
    assert "did not catch that" in said[0] and "take a message" in said[1]


@pytest.mark.parametrize(
    "said, expected",
    [
        ("wednesday 6 january at 10 am", {"day": date(2027, 1, 6), "time": "10:00"}),
        ("january 6 at 3pm", {"day": date(2027, 1, 6), "time": "15:00"}),
        ("le 8 janvier à 11h", {"day": date(2027, 1, 8), "time": "11:00"}),
        ("demain après-midi", {"day": TODAY + timedelta(days=1), "part": "afternoon"}),
        ("vendredi à 14h30", {"day": date(2027, 1, 8), "time": "14:30"}),
        ("at 3", {"time": "15:00"}),
        ("whenever", {}),
    ],
)
def test_reads_days_and_times(said, expected):
    assert talker.when(said, TODAY) == expected
