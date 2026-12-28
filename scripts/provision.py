"""Creates or updates the voice agent on Retell and links it to the phone number. Run it again after changing config/.

python scripts/provision.py            create or update
python scripts/provision.py --print    show what would be sent
"""

import json
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from receptionist import agent, settings  # noqa: E402
from receptionist.desk import Desk  # noqa: E402
from receptionist.services import Google, HubSpot, Retell, call  # noqa: E402
from receptionist.store import Store  # noqa: E402


def main(env=None, show=False) -> dict:
    s = settings.load(env)
    store = Store(s.data_dir)
    briefing = Desk(s, store, None).briefing()
    # The fallback cannot know the time, so it must not claim to.
    briefing |= {
        "now": "unknown, ask for the date the caller means",
        "calendar_days": "unknown",
        "opening_state": "possibly closed",
        "greeting": f"Hello, {s.profile['business']['spoken_name_en']}. {s.profile['business']['spoken_name_fr']}, bonjour. I am the automated assistant and this call is recorded. How can I help?",
    }
    llm = agent.llm_payload(s, briefing)
    if show:
        print(json.dumps({"llm": llm, "agent": agent.agent_payload(s, "<llm_id>")}, indent=2, ensure_ascii=False))
        return {}
    if s.missing() + ([] if s.get("RETELL_PHONE_NUMBER") else ["RETELL_PHONE_NUMBER"]):
        raise SystemExit(
            "Not set yet: " + ", ".join(s.missing() + ([] if s.get("RETELL_PHONE_NUMBER") else ["RETELL_PHONE_NUMBER"]))
        )
    Google(s).ping(s.calendars)
    retell = Retell(s)
    ids = json.loads(store.setting("retell_ids", "{}"))
    # New versions each time: Retell does not let a published agent be edited in place.
    ids["llm"] = retell.request("POST", "/create-retell-llm", llm)["llm_id"]
    old, ids["agent"] = (
        ids.get("agent"),
        retell.request("POST", "/create-agent", agent.agent_payload(s, ids["llm"]))["agent_id"],
    )
    retell.request(
        "PATCH",
        "/update-phone-number/" + quote(s.get("RETELL_PHONE_NUMBER"), safe=""),
        {
            "inbound_agents": [{"agent_id": ids["agent"], "weight": 1}],
            "outbound_agents": [],
            "inbound_webhook_url": s.get("PUBLIC_URL").rstrip("/") + "/retell/inbound",
        },
    )
    store.set_setting("retell_ids", json.dumps(ids))
    if s.is_trades:
        hub = HubSpot(s)
        call(
            hub.http,
            "POST",
            f"{hub.base}/crm/v3/properties/deals",
            ok=(201, 409),
            json={
                "name": "job_reference",
                "label": "Job reference",
                "type": "string",
                "fieldType": "text",
                "groupName": "dealinformation",
                "hasUniqueValue": True,
            },
        )
    print(
        f"Ready: {s.get('RETELL_PHONE_NUMBER')} is answered by agent {ids['agent']}."
        + (f" The previous agent {old} is unused and can be deleted in Retell." if old else "")
    )
    return ids


if __name__ == "__main__":
    main(show="--print" in sys.argv)
