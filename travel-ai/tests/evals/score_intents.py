"""Ticket #106: how well does Adieu read what people want? Scores a system on the labelled messages in
intent_cases.json and prints a score per intent and overall. Live model calls (one per case, at most): run it only
on demand, never in the normal test run.

    docker compose --profile test run --rm --build tests python -m tests.evals.score_intents --model gemini-3.5-flash

--system today scores the current turn (TurnService.decide + plan()), read into intents as `today()` explains.
Ticket #107 adds its intent step to SYSTEMS.
"""
import argparse
import json
import re
import time
from pathlib import Path

from app.core.config import settings
from app.schemas.activity import Activity
from app.schemas.dayplan import DayPlan
from app.schemas.itinerary import City, Itinerary
from app.schemas.personality import Personality
from app.schemas.trip_profile import TripProfile
from app.schemas.turn import TurnAction
from app.services import llm_client
from app.services.personality_service import PersonalityService, check_changes
from app.services.trip_profile_service import TripProfileService
from app.services.turn_service import TurnService
from app.workflows.travel_planner_workflow import _RESET_COMMAND, _same_place

SET = json.loads(Path(__file__).with_name("intent_cases.json").read_text())
INTENTS = SET["intents"]

JAPAN = TripProfile(destination="Japan", mood=["relaxed"], party="couple", duration_days=7, origin="Mumbai",
                    return_to="Mumbai")
DRAFTS = ["Tokyo, Kyoto and Osaka classics", "Slow Kyoto with a Tokyo start", "Tokyo and the Japanese Alps"]


def _day(n: int, city: str, *stops: tuple[str, str, str, str]) -> DayPlan:
    return DayPlan(day_number=n, city=city, activities=[
        Activity(id=i, name=name, category=cat, time_of_day=when) for i, name, cat, when in stops])


PLAN = Itinerary(destination="Japan", route=[
    City(name="Tokyo", lat=35.68, lng=139.76), City(name="Kyoto", lat=35.01, lng=135.77),
    City(name="Osaka", lat=34.69, lng=135.50)], days=[
    _day(1, "Tokyo", ("i1", "Senso-ji", "do", "morning"), ("i2", "Afuri Ramen", "eat", "afternoon"),
         ("i3", "Hama-rikyu Gardens", "do", "evening")),
    _day(2, "Tokyo", ("i4", "teamLab Planets", "do", "morning"), ("i5", "Tsukiji Outer Market", "eat", "afternoon"),
         ("i6", "Golden Gai", "do", "evening")),
    _day(3, "Tokyo", ("i7", "Meiji Shrine", "do", "morning"), ("i8", "Harajuku", "do", "afternoon")),
    _day(4, "Kyoto", ("i9", "Fushimi Inari", "do", "morning"), ("i10", "Nishiki Market", "eat", "afternoon"),
         ("i11", "Gion walk", "do", "evening")),
    _day(5, "Kyoto", ("i12", "Arashiyama Bamboo Grove", "do", "morning"), ("i13", "Kinkaku-ji", "do", "afternoon")),
    _day(6, "Osaka", ("i14", "Osaka Castle", "do", "morning"), ("i15", "Dotonbori", "eat", "evening")),
    _day(7, "Osaka", ("i16", "Kuromon Market", "eat", "morning")),
])

# none: no trip yet. drafts: three draft plans offered for a week in Japan. plan: the week in Japan above, picked.
STATES = {"none": (TripProfile(), None, []), "drafts": (JAPAN, None, DRAFTS), "plan": (JAPAN, PLAN, [])}
SET_UP = ["destination", "mood", "party", "duration", "origin", "return"]

# Today's notes have no "reorder": a note that moves an item in time or to another day is read as one.
_MOVE = re.compile(r"\b(move|moved|earlier|later|before|after|morning|afternoon|evening|night|to day \d+)\b", re.I)
_FEEL = {"pace"}


def trip(case: dict) -> tuple[TripProfile, Itinerary | None, list[str]]:
    profile, itinerary, drafts = STATES[case["state"]]
    return profile.model_copy(update=case.get("profile", {})), itinerary, drafts


def today(case: dict) -> list[dict]:
    """The current turn, as the workflow runs it (reset regex, decide, checks, plan()), read into intents:
    - reset: the reset regex matched (no model call).
    - change_destination: a new destination on a trip that had one. share_trip_info: any other profile fact (not
      the new length a route change brings), or a note only to remember when no other intent was found.
    - change_route: route_changes (op, city, leaving of the first). Kept only on a plan with a route, as today.
    - each note that changes the plan now (TurnService.to_change): an item moved in time or day -> reorder;
      a pace note or one with a scale pole -> change_feel; else change_activity. details: target.
      An edit with no such note -> change_activity.
    - plan() shows options -> want_suggestions (kind). plan() offers drafts -> make_plans, unless drafts already
      exist and a change above is what redrafts them.
    - nothing else: the model asked (action ask) -> unclear; it only talked (chat) -> question."""
    message = case["message"]
    if _RESET_COMMAND.fullmatch(message):
        return [{"intent": "reset"}]
    profile, itinerary, drafts = trip(case)
    personality = Personality()
    lines = ["Places they liked: none yet"]
    if drafts and not itinerary:
        lines.append("Draft plans were offered: " + ", ".join(drafts))
    lines.append("The trip, with what they told us under what it is about (ids in [] and after 'note'):\n"
                 + PersonalityService.plan_view(itinerary, personality))
    decision = TurnService.decide(message, case.get("history", []), profile, "\n".join(lines), itinerary)
    decision.note_changes = check_changes(decision.note_changes, message, personality, itinerary)
    surprise = TurnService.wants_surprise(message)
    if surprise:
        decision.profile_updates.destination = None
    if not (itinerary and itinerary.route):
        decision.route_changes = []
    updates = decision.profile_updates
    new_profile = TripProfileService.merge(profile, updates, message=message)
    plan = TurnService.plan(decision, new_profile, message=message, asked=SET_UP if case["state"] != "none" else [],
                            questions_streak=0, has_drafts=bool(drafts), has_itinerary=itinerary is not None,
                            surprise=surprise)

    found: dict[str, dict] = {}
    if updates.destination and profile.destination and not _same_place(updates.destination, profile.destination):
        found["change_destination"] = {"destination": updates.destination}
    if r := decision.route_changes:
        found["change_route"] = r[0].model_dump(include={"op", "city", "leaving"}, exclude_none=True)
    changes = TurnService.to_change(decision)
    for c in changes:
        if c.target.startswith("i") and _MOVE.search(c.text):
            name = "reorder"
        elif c.category in _FEEL or c.toward:
            name = "change_feel"
        else:
            name = "change_activity"
        found.setdefault(name, {"target": c.target})
    if plan.action == TurnAction.EDIT_ITINERARY and not found:
        found["change_activity"] = {}
    # The new length that comes with a route change is part of it, not a fact of its own.
    skip = {"destination"} if "change_destination" in found else set()
    facts = updates.model_dump(exclude_none=True, exclude=skip | ({"duration_days"} if "change_route" in found else set()))
    if facts:
        found["share_trip_info"] = facts
    if plan.action == TurnAction.SHOW_OPTIONS:
        found["want_suggestions"] = {"kind": plan.options_request.kind.value}
    if plan.action == TurnAction.OFFER_DRAFTS and not (drafts and found.keys() - {"share_trip_info"}):
        found["make_plans"] = {}
    if decision.note_changes and not found:
        found["share_trip_info"] = {}
    if not found:
        found["unclear" if decision.action == TurnAction.ASK else "question"] = {}
    return [{"intent": k, "details": v} for k, v in found.items()]


SYSTEMS = {"today": today}


def _same(want, got) -> bool:
    return str(got).strip().casefold() in {str(w).strip().casefold() for w in (want if isinstance(want, list) else [want])}


def check(expect: list[dict], got: list[dict]) -> tuple[bool, bool]:
    """(right intents, right details): the intents as a set, and each expected detail on its intent."""
    have = {g["intent"]: g.get("details") or {} for g in got}
    intents = {e["intent"] for e in expect} == set(have)
    details = all(_same(v, have.get(e["intent"], {}).get(k)) for e in expect for k, v in e.get("details", {}).items())
    return intents, intents and details


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--system", choices=SYSTEMS, default="today")
    parser.add_argument("--model", default=settings.LLM_MODEL, help="the model the system's calls use")
    parser.add_argument("--only", help="comma-separated case ids")
    parser.add_argument("--pause", type=float, default=4.0, help="seconds between cases (free tier: ~15 calls/min)")
    args = parser.parse_args()
    settings.LLM_MODEL = args.model
    read = SYSTEMS[args.system]

    calls = 0
    real = llm_client._create

    def counted(**kwargs):
        nonlocal calls
        calls += 1
        return real(**kwargs)
    llm_client._create = counted

    cases = [c for c in SET["cases"] if not args.only or c["id"] in args.only.split(",")]
    print(f"system={args.system} model={args.model} cases={len(cases)}\n")
    tally = {i: {"expected": 0, "found": 0, "extra": 0} for i in INTENTS}
    right_intents = right_all = 0
    start = time.time()
    for n, case in enumerate(cases):
        if n and args.pause:
            time.sleep(args.pause)
        try:
            got = read(case)
        except Exception as e:  # noqa: BLE001 - a failed case scores as wrong; the run goes on
            got = [{"intent": "error", "details": {"error": f"{type(e).__name__}: {e}"[:200]}}]
        intents, everything = check(case["expect"], got)
        right_intents += intents
        right_all += everything
        wanted, have = {e["intent"] for e in case["expect"]}, {g["intent"] for g in got}
        for i in INTENTS:
            tally[i]["expected"] += i in wanted
            tally[i]["found"] += i in wanted and i in have
            tally[i]["extra"] += i in have and i not in wanted
        mark = "PASS" if everything else "part" if intents else "FAIL"
        print(f"{mark} {case['id']}: {case['message']!r}\n     want {case['expect']}\n     got  {got}")

    print(f"\n{'intent':20} found/expected  extra")
    for i, t in tally.items():
        print(f"{i:20} {t['found']:>5}/{t['expected']:<8} {t['extra']:>5}")
    total = len(cases)
    print(f"\nright intents: {right_intents}/{total} ({right_intents / total:.0%})")
    print(f"right intents and details: {right_all}/{total} ({right_all / total:.0%})")
    print(f"model calls: {calls} in {time.time() - start:.0f}s")


if __name__ == "__main__":
    main()
