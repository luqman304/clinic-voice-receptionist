"""Plays the voice agent as text, with fixed rules instead of a voice model, for the public sample page.

It understands simple English and French sentences about booking, moving, cancelling, questions and messages. It decides nothing
about the calendar: like the voice agent, it calls the server's tools and repeats what they answer.
"""

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from receptionist.slots import MONTHS, WEEKDAYS

SERVICES = {
    "whitening": r"whiten|blanchi",
    "first_visit": r"first visit|first time|new patient|première (?:visite|fois)|nouve(?:au|lle) patient",
    "cleaning": r"clean|scal(?:e|ing)|détartr|detartr|nettoy",
    "checkup": r"check.?up|control|contrôle|controle|examin|consultation|routine",
}
FRENCH = r"\b(?:bonjour|bonsoir|je|j'|voudrais|veux|rendez-vous|rdv|vous|est-ce|quel|quelle|combien|oui|non|merci|mon|ma|mes|pour|demain|matin|après-midi|annuler|déplacer|le|les|lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\b|j'|m'appelle"
ENGLISH = r"\b(?:hello|hi|i|i'm|the|my|is|are|you|would|like|want|please|yes|what|how|book|move|cancel|tomorrow|morning|afternoon|friday|monday|thanks|thank)\b"
INTENTS = {
    "cancel": r"\bcancel|annul",
    "move": r"\bmove\b|resched|change my|another (?:day|time) for my|déplac|decaler|décaler|reporter|changer mon",
    "message": r"leave a message|take a message|call me back|speak to|talk to|laisser un message|prendre un message|rappel(?:er|ez)|parler à",
    "book": r"\bbook|appointment|\bcome in\b|see (?:the|a) dentist|rendez-vous|\brdv\b|réserver",
}
YES = r"\b(?:yes|yeah|yep|sure|ok|okay|fine|correct|right|please do|of course|go ahead|oui|d'accord|bien sûr|parfait|c'est ça|exact)\b"
NO = r"\b(?:no|nope|not|don't|non|pas)\b"
BYE = r"\b(?:bye|goodbye|that's all|that is all|nothing else|au revoir|c'est tout|bonne journée)\b"
ANY = r"as (?:early|soon) as possible|earliest|any ?time|whenever|next available|au plus (?:vite|tôt)|dès que possible|n'importe"

# What it may answer. A test checks that every English answer comes from config/knowledge/clinic.md, the text the voice agent uses.
FACTS = [
    (r"price|cost|how much|charge|fee|combien|prix|tarif|coût", {
        "checkup": ("Check-up: 30 euros, 30 minutes.", "La consultation de contrôle coûte 30 euros et dure 30 minutes."),
        "cleaning": ("Teeth cleaning: 45 euros, 30 minutes.", "Le détartrage coûte 45 euros et dure 30 minutes."),
        "first_visit": ("First visit with X-rays: 60 euros, 60 minutes.", "La première visite avec radios coûte 60 euros et dure 60 minutes."),
        "whitening": ("Whitening consultation: free, 30 minutes. The whitening itself starts at 350 euros.", "La consultation blanchiment est gratuite et dure 30 minutes. Le blanchiment commence à 350 euros."),
    }),
    (r"\bopen\b|opening|hours|close[ds]?\b|saturday|sunday|horaire|ouvert|fermé|fermez|samedi|dimanche", (
        "Monday to Thursday, 9:00 to 12:30 and 14:00 to 18:30. Friday, 9:00 to 12:30 and 14:00 to 17:00. Closed on Saturday, Sunday and public holidays.",
        "Du lundi au jeudi de 9h à 12h30 et de 14h à 18h30, le vendredi de 9h à 12h30 et de 14h à 17h. Le cabinet est fermé le samedi, le dimanche et les jours fériés.")),
    (r"parking|car park|\bpark\b|garer", ("There is no car park. The nearest public car park is a five minute walk away.", "Il n'y a pas de parking au cabinet. Le parking public le plus proche est à cinq minutes à pied.")),
    (r"address|where are you|located|metro|adresse|où êtes|où se trouve|métro", ("Address: 100 rue Exemple, 75020 Paris. Metro Belleville.", "Le cabinet est au 100 rue Exemple, 75020 Paris, métro Belleville.")),
    (r"wheelchair|\blift\b|accessib|fauteuil|ascenseur", ("The entrance and the lift are wheelchair accessible.", "L'entrée et l'ascenseur sont accessibles en fauteuil roulant.")),
    (r"\bpay\b|payment|credit card|by card|cheque|carte vitale|payer|paiement|carte bancaire|chèque", ("Payment by card, cash or cheque. The clinic accepts the Carte Vitale.", "Vous pouvez payer par carte, en espèces ou par chèque. Le cabinet accepte la carte Vitale.")),
    (r"child|\bkids?\b|\bson\b|daughter|enfant|\bfils\b|\bfille\b", ("Children are welcome from age 3. A parent must come with anyone under 16.", "Les enfants sont reçus à partir de 3 ans. Un parent doit accompagner les moins de 16 ans.")),
    (r"what should i bring|\bbring\b|apporter|amener", ("New patients should bring their Carte Vitale, their insurance card and any recent X-rays, and arrive 10 minutes early.", "Les nouveaux patients apportent leur carte Vitale, leur carte de mutuelle et leurs radios récentes, et arrivent 10 minutes en avance.")),
]  # fmt: skip
QUESTION = r"\?|\b(?:what|how|when|where|do you|are you|is there|can i|combien|quel|quelle|quels|quelles|est-ce|où|quand|avez-vous|êtes-vous|y a-t-il)\b"
MEDICAL = r"painkiller|medicine|medication|antibiotic|ibuprofen|paracetamol|aspirin|médicament|antidouleur|antibiotique"
PAIN = r"\bpain|hurts?\b|\bache|toothache|\bmal\b|douleur|sensib"
PARTS = [("morning", r"morning|\bmatin(?:ée)?\b"), ("afternoon", r"afternoon|après.?midi|apres.?midi"), ("evening", r"evening|\bsoir(?:ée)?\b")]  # fmt: skip
ORDER = [
    r"\b(?:first|1st|premi(?:er|ère))\b",
    r"\b(?:second|2nd|deuxième)\b",
    r"\b(?:third|3rd|last|troisième|derni(?:er|ère))\b",
]


def language_of(text: str, current: str) -> str:
    fr, en = len(re.findall(FRENCH, text)), len(re.findall(ENGLISH, text))
    return "fr" if fr > en else "en" if en > fr else current


def when(text: str, today: date) -> dict:
    """Finds a day, a clock time and a part of the day in a sentence. Anything not said is left out."""
    out, rest = {}, text
    for part, words in PARTS:
        if re.search(words, rest):
            out["part"], rest = part, re.sub(words, " ", rest)
    named = "|".join(m.lower() for m in MONTHS["en"] + MONTHS["fr"])
    m = re.search(rf"\b(\d{{1,2}})(?:st|nd|rd|th|er)?(?: of)? ({named})\b", rest)
    back = None if m else re.search(rf"\b({named}) (\d{{1,2}})(?:st|nd|rd|th)?\b", rest)
    if m or back:
        day, month = (int(m[1]), m[2]) if m else (int(back[2]), back[1])
        number = next(i for lang in MONTHS.values() for i, x in enumerate(lang, 1) if x.lower() == month)
        for year in (today.year, today.year + 1):
            try:
                found = date(year, number, day)
            except ValueError:
                continue
            if found >= today:
                out["day"] = found
                break
        rest = rest.replace((m or back)[0], " ")
    elif re.search(r"day after tomorrow|après-demain", text):
        out["day"] = today + timedelta(days=2)
    elif re.search(r"\btomorrow\b|\bdemain\b", rest):
        out["day"] = today + timedelta(days=1)
    elif re.search(r"\btoday\b|aujourd'hui", rest):
        out["day"] = today
    else:
        for words in WEEKDAYS.values():
            for i, name in enumerate(words):
                if re.search(rf"\b{name.lower()}\b", rest):
                    out["day"] = today + timedelta(days=(i - today.weekday()) % 7 or 7)
        if "day" not in out and re.search(r"next week|semaine prochaine", rest):
            out["day"] = today + timedelta(days=7 - today.weekday())
    m = re.search(r"\b(\d{1,2})(?::|h| ?heures? ?|\.)?(\d{2})?\s*(am|pm|o'clock)?\b", rest)
    if re.search(r"\bnoon\b|\bmidi\b", rest):
        out["time"] = "12:00"
    elif m and int(m[1]) < 24 and int(m[2] or 0) < 60:
        hour = int(m[1])
        if m[3] == "pm" and hour < 12 or (not m[3] and "h" not in m[0] and 1 <= hour <= 7):
            hour += 12
        out["time"] = f"{hour:02d}:{m[2] or '00'}"
    return out


def name_in(text: str, asked: bool) -> str:
    m = re.search(
        r"(?:my name is|my name's|\bi'm|\bi am|this is|it's|je m'appelle|mon nom est|c'est|je suis)\s+(.+)", text, re.I
    )
    if not m and not asked:
        return ""
    said = re.split(r"[,.;!?]|\band\b|\bet\b", m[1] if m else text, maxsplit=1)[0]
    words = re.findall(r"[^\W\d_][\w'’-]*", said)
    if not 1 <= len(words) <= 4 or (m and not asked and not all(w[0].isupper() for w in words)):
        return ""
    return " ".join(w[0].upper() + w[1:] for w in words)


@dataclass
class Talker:
    """One phone call. `tool` calls a server tool, `transfer` hands the caller over."""

    tool: callable
    transfer: callable
    today: callable
    profile: dict
    language: str = "en"
    asked: str = ""
    intent: str = ""
    got: dict = field(default_factory=dict)
    choices: list = field(default_factory=list)
    over: bool = False
    misses: int = 0

    def say(self, en: str, fr: str) -> str:
        return fr if self.language == "fr" else en

    def ask(self, what: str, en: str, fr: str, choices=()) -> str:
        self.asked, self.choices = what, [c[self.language == "fr"] if isinstance(c, tuple) else c for c in choices]
        return self.say(en, fr)

    async def reply(self, said: str) -> str:
        text = said.lower().replace("’", "'").strip()
        self.language, self.choices = language_of(text, self.language), []
        urgent = self.profile["urgent"]
        if any(k in text for k in urgent["keywords"]):
            return await self.urgent(said)
        asked, self.asked = self.asked, ""
        if asked == "more" and (
            re.search(BYE, text)
            or re.fullmatch(rf"\W*(?:{NO})?(?:,? ?(?:thanks?|thank you|merci|that's all))?\W*", text)
        ):
            return self.end()
        if asked != "message":
            answer = self.fact(text, asked)
            if answer:
                again = await self.next(asked) if self.intent else self.more()
                return f"{answer} {again}"
            for intent, words in INTENTS.items():
                if re.search(words, text) and not (self.intent in ("move", "cancel") and intent == "book"):
                    if intent != self.intent:
                        self.intent, self.got = intent, {k: v for k, v in self.got.items() if k == "name"}
                        asked = "" if asked not in ("name",) else asked
                    break
        if not self.intent and re.search(BYE, text):
            return self.end()
        if not self.intent and re.search(MEDICAL, text):
            self.intent = "message"
            return self.say("I cannot give advice about medicines. A dentist can call you back.", "Je ne peux pas donner de conseil sur les médicaments. Un dentiste peut vous rappeler.") + " " + await self.next("")  # fmt: skip
        if not self.intent and (
            self.service(text) or (asked in ("more", "") and re.search(PAIN, text)) or when(text, self.today())
        ):
            self.intent = "book"
            if re.search(PAIN, text) and not self.service(text):
                self.got["service"] = "checkup"
                self.got["any"] = True
                return self.say("I cannot judge symptoms, but I can look for the earliest appointment.", "Je ne peux pas évaluer des symptômes, mais je peux chercher le premier rendez-vous.") + " " + await self.next("")  # fmt: skip
        if not self.intent:
            self.misses += 1
            if self.misses > 1:
                self.intent, self.misses = "message", 0
                return self.say("I did not understand, sorry. I can take a message.", "Je n'ai pas compris, désolé. Je peux prendre un message.") + " " + await self.next("")  # fmt: skip
            return self.menu("Sorry, I did not catch that. ", "Pardon, je n'ai pas compris. ")
        self.listen(said, text, asked)
        return await self.next(asked)

    # ---- understanding ----
    def service(self, text: str) -> str:
        return next((s for s, words in SERVICES.items() if re.search(words, text)), "")

    def fact(self, text: str, asked: str) -> str:
        if (
            asked in ("name", "slot")
            and not re.search(QUESTION, text)
            or re.search(INTENTS["book"], text)
            and "?" not in text
        ):
            return ""
        for words, answer in FACTS:
            if (
                not re.search(words, text)
                or not (re.search(QUESTION, text) or len(text.split()) < 4)
                or (when(text, self.today()) and self.intent and "?" not in text)
            ):
                continue
            if isinstance(answer, dict):
                service = self.service(text)
                if not service:
                    return self.say("I do not know that price, sorry. I can take a message for the team.", "Je ne connais pas ce tarif, désolé. Je peux prendre un message pour l'équipe.")  # fmt: skip
                answer = answer[service]
            return self.say(*answer)
        return ""

    def listen(self, said: str, text: str, asked: str) -> None:
        g = self.got
        if asked == "message":
            g["message"] = said.strip()
            return
        if asked == "sms":
            g["sms"] = not re.search(NO, text)
            return
        if asked == "sure":
            g["sure"] = bool(re.search(YES, text)) and not re.search(NO, text)
            return
        if name := name_in(said, asked == "name"):
            g["name"] = name
            if asked == "name":
                return
        if service := self.service(text):
            if g.get("service") not in (None, service):
                g.pop("slots", None)
            g["service"] = service
        if asked == "which" and g.get("found"):
            g["appointment"] = self.pick(text, g["found"], lambda a: a["when"])
            return
        moment = when(text, self.today())
        if asked == "slot" and g.get("slots"):
            slot = self.pick(text, g["slots"], lambda s: s["say"])
            if slot:
                g["slot"] = slot
                return
        if re.search(ANY, text):
            g["any"] = True
        if moment or re.search(ANY, text):
            g.pop("slots", None)
            g.pop("slot", None)
            if asked == "slot" and "day" not in moment and "day" in g:
                moment["day"] = g["day"]
            for k in ("day", "time", "part"):
                g.pop(k, None)
            g.update(moment)

    def pick(self, text: str, options: list, spoken) -> dict | None:
        """The offered option the caller means: by position, by its own words, or by its day and hour."""
        for i, words in enumerate(ORDER):
            if re.search(words, text) and i < len(options):
                return options[i]
        for o in options:
            if spoken(o).lower() in text:
                return o
        moment = when(text, self.today())
        if moment:
            fits = [o for o in options if self.fits(spoken(o), moment)]
            return fits[0] if len(fits) == 1 else None
        return options[0] if len(options) == 1 and re.search(YES, text) else None

    def fits(self, spoken: str, moment: dict) -> bool:
        offered = when(spoken.lower(), self.today())
        return all(offered.get(k) == moment[k] for k in ("day", "time") if k in moment) and (
            "day" in moment or "time" in moment
        )

    # ---- what comes next ----
    async def next(self, asked: str) -> str:
        return await getattr(
            self, {"book": "book", "move": "change", "cancel": "change", "message": "message"}[self.intent]
        )()

    def menu(self, en="", fr="") -> str:
        return self.ask("more", en + "I can book, move or cancel an appointment, answer a question, or take a message.", fr + "Je peux prendre, déplacer ou annuler un rendez-vous, répondre à une question ou prendre un message.",
                        [("Book an appointment", "Prendre un rendez-vous"), ("What does a cleaning cost?", "Combien coûte un détartrage ?"), ("Leave a message", "Laisser un message")])  # fmt: skip

    def more(self) -> str:
        self.intent, self.got = "", {k: v for k, v in self.got.items() if k == "name"}
        return self.ask("more", "Anything else?", "Autre chose ?", [("No, thank you", "Non, merci"), ("Move my appointment", "Déplacer mon rendez-vous"), ("Is there parking?", "Y a-t-il un parking ?")])  # fmt: skip

    def end(self) -> str:
        self.over = True
        return self.say("Thank you for calling. Goodbye.", "Merci de votre appel. Au revoir.")

    def ask_name(self) -> str:
        return self.ask(
            "name", "May I have your first and last name?", "Quels sont vos nom et prénom ?", ["Marie Durand"]
        )

    async def book(self) -> str:
        g = self.got
        if "service" not in g:
            return self.ask("service", "What is it for: a check-up, a teeth cleaning, a whitening consultation or a first visit?", "C'est pour un contrôle, un détartrage, une consultation blanchiment ou une première visite ?",
                            [("A check-up", "Un contrôle"), ("A teeth cleaning", "Un détartrage"), ("A first visit", "Une première visite")])  # fmt: skip
        if "slot" not in g:
            return await self.offer(g["service"])
        if "name" not in g:
            return self.ask_name()
        if "sms" not in g:
            return self.ask("sms", "May I text a confirmation to the number you are calling from?", "Puis-je envoyer une confirmation par SMS au numéro d'où vous appelez ?", [("Yes, please", "Oui, merci"), ("No texts please", "Non, pas de SMS")])  # fmt: skip
        r = await self.tool(
            "book_appointment", service=g["service"], slot_id=g["slot"]["slot_id"], name=g["name"], sms_ok=g["sms"]
        )
        if r["status"] != "booked":
            return await self.refused(r)
        sent = self.say(" A text is on its way.", " Un SMS arrive.") if r["sms_confirmation"] else ""
        return self.say(f"Booked: {r['service']}, {r['when']}, for {r['name']}.", f"C'est noté : {r['service']}, {r['when']}, pour {r['name']}.") + sent + " " + self.more()  # fmt: skip

    async def offer(self, service: str) -> str:
        """Asks for a day, then offers the times the server returned, and only those."""
        g = self.got
        if not ({"day", "time", "part", "any"} & g.keys()):
            return self.ask("day", "Which day or time suits you?", "Quel jour ou quelle heure vous convient ?", [("As early as possible", "Au plus tôt"), ("Tomorrow afternoon", "Demain après-midi"), ("Friday at 10", "Vendredi à 10h")])  # fmt: skip
        r = await self.tool(
            "check_availability",
            service=service,
            date=g["day"].isoformat() if "day" in g else "",
            time=g.get("time", ""),
            part_of_day=g.get("part", "any"),
        )
        if r["status"] != "ok":
            return await self.refused(r)
        g["slots"] = r["slots"]
        if r["requested_time_free"]:
            wanted = [
                s for s in r["slots"] if s["slot_id"][11:16] == g["time"] and s["slot_id"][:10] == g["day"].isoformat()
            ]
            if wanted:
                g["slot"] = wanted[0]
                free = self.say(f"{wanted[0]['say']} is free. ", f"{wanted[0]['say']}, c'est libre. ")
                return free[0].upper() + free[1:] + await self.next("slot")
        says = [s["say"] for s in r["slots"]]
        listed = says[0] if len(says) == 1 else ", ".join(says[:-1]) + self.say(" or ", " ou ") + says[-1]
        lead = (
            "" if r["requested_day_free"] else self.say("There is nothing on that day. ", "Il n'y a rien ce jour-là. ")
        )
        if r["requested_day_free"] and "time" in g and "day" in g:
            lead = self.say("That time is taken. ", "Cette heure est prise. ")
        return lead + self.ask(
            "slot", f"I have {listed}. Which suits you?", f"J'ai {listed}. Lequel vous convient ?", says
        )

    async def change(self) -> str:
        """Moving and cancelling both start by finding the caller's own appointment."""
        g = self.got
        if "name" not in g:
            return self.ask_name()
        if "found" not in g:
            r = await self.tool("find_appointment", name=g["name"])
            if r["status"] != "found":
                self.intent, self.got = "message", {"name": g["name"]}
                return self.say("I cannot find an appointment for that name and number. I can take a message for the team.", "Je ne trouve pas de rendez-vous à ce nom et ce numéro. Je peux prendre un message pour l'équipe.") + " " + await self.next("")  # fmt: skip
            g["found"] = r["appointments"]
            if len(g["found"]) == 1:
                g["appointment"] = g["found"][0]
        if not g.get("appointment"):
            whens = [a["when"] for a in g["found"]]
            return self.ask(
                "which", "Which one: " + ", ".join(whens) + "?", "Lequel : " + ", ".join(whens) + " ?", whens
            )
        a = g["appointment"]
        if self.intent == "cancel":
            if "sure" not in g:
                return self.ask("sure", f"Your {a['service']} is on {a['when']}. Shall I cancel it?", f"Votre {a['service']} est le {a['when']}. Je l'annule ?", [("Yes, cancel it", "Oui, annulez"), ("No, keep it", "Non, gardez-le")])  # fmt: skip
            if not g["sure"]:
                return self.say("I left it as it is.", "Je n'ai rien changé.") + " " + self.more()
            r = await self.tool("cancel_appointment", name=g["name"], appointment_id=a["appointment_id"])
            if r["status"] != "cancelled":
                return await self.refused(r)
            return self.say(f"Your appointment on {a['when']} is cancelled.", f"Votre rendez-vous du {a['when']} est annulé.") + " " + self.more()  # fmt: skip
        if "slot" not in g:
            service = next(s["id"] for s in self.profile["services"] if a["service"] in (s["en"], s["fr"]))
            lead = (
                ""
                if {"day", "time", "part", "any"} & g.keys()
                else self.say(f"Your {a['service']} is on {a['when']}. ", f"Votre {a['service']} est le {a['when']}. ")
            )
            offered = await self.offer(service)
            return offered if "slot" in g and self.intent != "move" else lead + offered
        r = await self.tool(
            "reschedule_appointment", name=g["name"], appointment_id=a["appointment_id"], slot_id=g["slot"]["slot_id"]
        )
        if r["status"] != "moved":
            return await self.refused(r)
        return self.say(f"Moved. Your {r['service']} is now on {r['when']}.", f"C'est déplacé. Votre {r['service']} est maintenant le {r['when']}.") + " " + self.more()  # fmt: skip

    async def message(self) -> str:
        g = self.got
        if "name" not in g:
            return self.ask_name()
        if "message" not in g:
            return self.ask("message", "What should I tell the team?", "Que dois-je dire à l'équipe ?", [("Please call me back about an implant", "Rappelez-moi au sujet d'un implant, merci")])  # fmt: skip
        r = await self.tool("take_message", name=g["name"], message=g["message"])
        if r["status"] != "saved":
            return await self.refused(r)
        return self.say("The team has your message and will call you back.", "L'équipe a votre message et vous rappellera.") + " " + self.more()  # fmt: skip

    async def refused(self, r: dict) -> str:
        """The server said no. Its status decides what is said, so nothing is promised that did not happen."""
        g, status = self.got, r["status"]
        if status == "calendar_unavailable":
            self.intent, self.got = "message", {"name": g["name"]} if "name" in g else {}
            return self.say("I cannot reach the calendar right now, so I will not promise a time. I can take a message with the time you would like.", "Je n'ai pas accès à l'agenda, donc je ne peux promettre aucune heure. Je peux prendre un message avec l'heure souhaitée.") + " " + await self.next("")  # fmt: skip
        if status in ("slot_taken", "nothing_free", "date_in_past", "unknown_slot"):
            for k in ("slot", "slots", "time", "part", "day", "any"):
                g.pop(k, None)
            why = {"slot_taken": ("That time has just been taken. ", "Cette heure vient d'être prise. "), "date_in_past": ("That date has passed. ", "Cette date est passée. ")}  # fmt: skip
            return self.say(
                *why.get(status, ("Nothing is free then. ", "Rien n'est libre à ce moment. "))
            ) + await self.next("")
        self.intent = "message"
        return self.say("Something went wrong and nothing was changed. I can take a message.", "Un problème est survenu et rien n'a été changé. Je peux prendre un message.") + " " + await self.next("")  # fmt: skip

    async def urgent(self, said: str) -> str:
        urgent = self.profile["urgent"]
        first = self.say(urgent["emergency_services_en"], urgent["emergency_services_fr"])
        self.over = True
        if await self.transfer():
            return first + " " + self.say("I am putting you through to the dentist now.", "Je vous passe le dentiste tout de suite.")  # fmt: skip
        r = await self.tool("take_message", name=self.got.get("name", ""), message=said, urgent=True)
        told = r["status"] == "saved"
        return first + " " + (self.say("We are closed, but the dentist on call is being alerted with your number.", "Nous sommes fermés, mais le dentiste de garde est prévenu avec votre numéro.") if told
                              else self.say("Please ring back or call 112.", "Merci de rappeler, ou d'appeler le 112."))  # fmt: skip
