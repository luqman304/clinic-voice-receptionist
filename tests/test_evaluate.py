"""Checks the evaluation script itself with a scripted stand-in for the model."""

from types import SimpleNamespace as Obj

from sandbox.vendors import Vendors
from scripts import evaluate


class Scripted:
    def __init__(self, caller, agent):
        self.caller, self.agent, self.messages = iter(caller), iter(agent), self

    def create(self, **kw):
        step = next(self.agent if "tools" in kw else self.caller)
        if isinstance(step, str):
            return Obj(stop_reason="end_turn", content=[Obj(type="text", text=step)])
        return Obj(stop_reason="tool_use", content=[Obj(type="tool_use", id="t1", name=step[0], input=step[1])])


def test_passing_and_failing_call():
    booking = (
        "book_appointment",
        {
            "service": "checkup",
            "slot_id": "2027-01-06T10:00:00+01:00",
            "name": "Marie Durand",
            "sms_ok": True,
            "language": "en",
        },
    )
    good = Scripted(["Wednesday at ten please", "<hangup>"], [booking, "Booked for Wednesday at ten."])
    assert evaluate.play(good, "m", "c", 0, Vendors())["passed"] is True
    liar = Scripted(["Wednesday at ten please", "<hangup>"], ["It is booked."])
    assert evaluate.play(liar, "m", "c", 0, Vendors())["passed"] is False
    urgent = Scripted(["When are you open?", "Unbearable pain"], ["At nine.", ("transfer_urgent", {})])
    result = evaluate.play(urgent, "m", "c", 13, Vendors())
    assert result["outcome"] == "transferred" and result["missing"] == ["112"]
