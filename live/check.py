"""Plays short booking calls against a running sample page: python live/check.py <address> [visits]"""

import json
import sys
import time
import urllib.request

site, visits = sys.argv[1].rstrip("/"), int(sys.argv[2]) if len(sys.argv) > 2 else 1


def post(path: str, body: dict | None = None) -> dict:
    data = json.dumps(body or {}).encode()
    headers = {"content-type": "application/json", "user-agent": "reception-check"}
    if "localhost" in site:  # each visit poses as another address, because the page limits visits per address and hour
        headers["cf-connecting-ip"] = f"visit-{number}"  # the public host refuses this header, as it should
    with urllib.request.urlopen(urllib.request.Request(f"{site}/api/visits{path}", data, headers), timeout=60) as r:
        return json.load(r)


took = []
for number in range(visits):
    began = time.time()
    visit = "/" + post("")["visit"]
    post(visit + "/ring")
    s = post(visit + "/say", {"text": "A teeth cleaning, as early as possible"})
    if number == 0:
        print(s["lines"][-1][1])
    for text in (s["choices"][0], "Marie Durand", "Yes please"):
        s = post(visit + "/say", {"text": text})
    assert s["lines"][-1][1].startswith("Booked: teeth cleaning"), s["lines"]
    assert len(s["texts"]) == 1 and sum(e["mine"] for e in s["events"] + s["later"]) == 1
    took.append(time.time() - began)
print(f"{visits} calls booked, {sorted(took)[len(took) // 2]:.1f} s in the middle, {max(took):.1f} s at most")
