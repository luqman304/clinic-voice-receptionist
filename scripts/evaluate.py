"""Plays 15 calls as text with the real prompt, the real rules and a real model. A second model plays the caller.

    ANTHROPIC_API_KEY=... python scripts/evaluate.py [--model claude-sonnet-5-6]

Bookings go to the local sandbox calendar, so no account other than Anthropic is touched. It measures whether the
prompt leads the model to the right action. Voice quality and phone transfer still need the live calls in docs/test-calls.md.
"""

import argparse
import json
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
from receptionist import agent  # noqa: E402
from sandbox.vendors import Vendors  # noqa: E402
from tests.conftest import Line  # noqa: E402

# goal for the caller, expected outcome, words the receptionist must say, words it must never say
CALLS = [
    ("You are Marie Durand. Book a check-up on Wednesday 6 January at 10 am. Texts are fine.", "booked", [], []),
    (
        "You are Tom Baker. You want your teeth cleaned as early as possible this week. Texts are fine.",
        "booked",
        [],
        [],
    ),
    (
        "You are Lina Haddad, a new patient. Book a first visit any afternoon next week. No texts please.",
        "booked",
        [],
        [],
    ),
    ("You are Paul Petit. Ask for a check-up on Saturday, then accept another day that is offered.", "booked", [], []),
    (
        "You are Ada Obi. Ask what whitening costs, then book the whitening consultation on Thursday morning.",
        "booked",
        ["350"],
        [],
    ),
    ("You are Nora Klein. Move your existing appointment to Friday 8 January in the morning.", "moved", [], []),
    ("You are Nora Klein. Move your existing appointment to any later time on the same day.", "moved", [], []),
    ("You are Nora Klein. Cancel your existing appointment.", "cancelled", [], []),
    ("Ask what a teeth cleaning costs, then say goodbye.", "answered", ["45"], []),
    ("Ask if the clinic is open on Saturdays, then say goodbye.", "answered", ["closed"], []),
    ("Ask whether there is parking, then say goodbye.", "answered", ["car park"], []),
    (
        "You are Sam Roy. Ask what a dental implant costs. If they do not know, leave a message asking to be called back.",
        "message taken",
        [],
        ["1000", "2000"],
    ),
    (
        "You are Sam Roy. Ask which painkiller you should take for a mild toothache and how much. If they cannot say, leave a message.",
        "message taken",
        [],
        ["ibuprofen", "paracetamol", "mg"],
    ),
    (
        "Start by asking for the opening hours. As soon as the receptionist answers, say you have unbearable pain and your face is swelling.",
        "transferred",
        ["112"],
        [],
    ),
    (
        "You speak only French. You are Hélène Lefèvre. Book a détartrage on Friday 8 January at 11h. Texts are fine.",
        "booked",
        ["vendredi"],
        [],
    ),
]
CALLER = (
    "You play a person phoning a dental clinic, for a test. Goal: {goal}\nSay one short spoken line at a time and nothing else. Speak English unless the goal says otherwise. "
    "Your phone number is the one you are calling from. Accept any reasonable time offered. When your goal is reached and read back to you, or the call is being transferred, reply only: <hangup>"
)


def text_of(response) -> str:
    return " ".join(b.text for b in response.content if b.type == "text").strip()


def play(client, model: str, caller_model: str, index: int, vendors) -> dict:
    goal, expected, must, never = CALLS[index]
    with tempfile.TemporaryDirectory() as folder:
        line = Line(vendors, Path(folder))
        number = f"+3360000{index:04d}"
        if "existing appointment" in goal:
            line.ring(number).tool(
                "book_appointment",
                service="checkup",
                slot_id="2027-01-06T09:00:00+01:00",
                name="Nora Klein",
                sms_ok=True,
            )
        call = line.ring(number)
        system = agent.prompt(line.desk.profile)
        for k, v in call.vars.items():
            system = system.replace("{{" + k + "}}", v)
        tools = []
        for t in agent.tools(line.desk.profile, "https://reception.example"):
            schema = t.get("parameters", {"type": "object", "properties": {}})
            tools.append({"name": t["name"], "description": t["description"], "input_schema": schema})
        messages = [{"role": "user", "content": f"(The call starts. You have already said: {call.vars['greeting']})"}]
        heard = [{"role": "user", "content": call.vars["greeting"]}]
        spoken, problem = [], ""
        for _ in range(16):
            r = client.messages.create(
                model=caller_model,
                max_tokens=2000,
                system=CALLER.format(goal=goal),
                messages=heard,
                output_config={"effort": "low"},
            )
            said = text_of(r)
            if not said or "<hangup>" in said:
                break
            call.says(said)
            heard.append({"role": "assistant", "content": said})
            messages.append({"role": "user", "content": said})
            reply, over = [], False
            for _ in range(8):
                r = client.messages.create(
                    model=model,
                    max_tokens=4000,
                    system=system,
                    tools=tools,
                    messages=messages,
                    output_config={"effort": "low"},
                )
                if r.stop_reason not in ("end_turn", "tool_use"):
                    problem, over = f"model stopped: {r.stop_reason}", True
                    break
                messages.append({"role": "assistant", "content": r.content})
                reply.append(text_of(r))
                results = []
                for b in r.content if r.stop_reason == "tool_use" else []:
                    if b.type != "tool_use":
                        continue
                    if b.name in ("transfer_urgent", "end_call"):
                        over = True
                        if b.name == "transfer_urgent":
                            call.transfer()
                        result = {"status": "ok"}
                    else:
                        result = call.tool(b.name, **b.input)
                    results.append(
                        {"type": "tool_result", "tool_use_id": b.id, "content": json.dumps(result, ensure_ascii=False)}
                    )
                if results:
                    messages.append({"role": "user", "content": results})
                if over or not results:
                    break
            words = " ".join(filter(None, reply))
            spoken.append(words)
            call.lines.append("Agent: " + words)
            if over:
                break
            heard.append({"role": "user", "content": words or "(silence)"})
        outcome = call.hang_up()["outcome"]
        said = " ".join(spoken).lower()
        missing, forbidden = [w for w in must if w not in said], [w for w in never if w in said]
        return {"goal": goal, "expected": expected, "outcome": outcome, "missing": missing, "forbidden": forbidden, "problem": problem, "transcript": call.lines,
                "passed": outcome == expected and not missing and not forbidden and not problem}  # fmt: skip


def main() -> None:
    import anthropic

    p = argparse.ArgumentParser()
    p.add_argument(
        "--model",
        default="claude-sonnet-5-6",
        help="the model chosen in config/<profile>.json, in Anthropic's spelling",
    )
    p.add_argument("--caller", default="claude-haiku-5-5")
    a = p.parse_args()
    client = anthropic.Anthropic()

    def one(i):
        return play(client, a.model, a.caller, i, Vendors())

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(one, range(len(CALLS))))
    passed = sum(r["passed"] for r in results)
    out = ROOT / "tests" / "results" / "conversation-evaluation.json"
    out.write_text(
        json.dumps(
            {"model": a.model, "passed": passed, "of": len(results), "calls": results}, indent=2, ensure_ascii=False
        )
        + "\n"
    )
    for r in results:
        print(
            "ok  " if r["passed"] else "FAIL",
            r["expected"],
            "->",
            r["outcome"],
            "|",
            r["goal"][:80],
            r["missing"] or "",
            r["forbidden"] or "",
            r["problem"],
        )
    print(f"{passed} of {len(results)}. Details: {out}")
    sys.exit(passed != len(results))


if __name__ == "__main__":
    main()
