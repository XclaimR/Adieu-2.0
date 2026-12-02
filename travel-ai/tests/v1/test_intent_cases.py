"""Ticket #106: the labelled intent set is well formed, and today's turn is read into intents as documented.
No model calls: the live scoring is tests/evals/score_intents.py, run on demand."""
from app.schemas.personality import NoteChange
from app.schemas.turn import RouteChange, TurnAction, TurnDecision
from app.services.turn_service import TurnService
from tests.evals import score_intents as s


def test_cases_are_well_formed():
    cases = s.SET["cases"]
    assert len(cases) >= 45 and len({c["id"] for c in cases}) == len(cases)
    assert {c["state"] for c in cases} == set(s.STATES)
    assert {e["intent"] for c in cases for e in c["expect"]} == set(s.INTENTS)
    assert any(len(c["expect"]) > 1 for c in cases)
    nyc = next(c for c in cases if c["id"] == "nyc-only")
    assert "New York City" in nyc["expect"][0]["details"]["destination"]


def test_check_wants_the_same_intents_and_details():
    want = [{"intent": "share_trip_info", "details": {"destination": ["New York City", "NYC"]}}]
    assert s.check(want, [{"intent": "share_trip_info", "details": {"destination": "nyc"}}]) == (True, True)
    assert s.check(want, [{"intent": "share_trip_info", "details": {"destination": "New York"}}]) == (True, False)
    assert s.check(want, [{"intent": "share_trip_info"}, {"intent": "make_plans"}]) == (False, False)


def _reads(monkeypatch, case, decision):
    monkeypatch.setattr(TurnService, "decide", staticmethod(lambda *a, **k: decision))
    return {g["intent"]: g["details"] for g in s.today(case)}


def test_today_reads_a_route_change_and_a_slower_day(monkeypatch):
    decision = TurnDecision(action=TurnAction.EDIT_ITINERARY, reply="ok", profile_updates={"duration_days": 6},
                            route_changes=[RouteChange(op="remove", leaving="Kyoto")],
                            note_changes=[NoteChange(op="add", target="d2", category="pace", text="slower",
                                                     quote="make day 2 slower", then="change")])
    got = _reads(monkeypatch, {"state": "plan", "message": "drop Kyoto and make day 2 slower"}, decision)
    assert got == {"change_route": {"op": "remove", "leaving": "Kyoto"}, "change_feel": {"target": "d2"}}


def test_today_reset_needs_no_model_call(monkeypatch):
    monkeypatch.setattr(TurnService, "decide", staticmethod(lambda *a, **k: 1 / 0))
    assert s.today({"state": "plan", "message": "reset"}) == [{"intent": "reset"}]


def test_today_reads_a_bare_ask_as_unclear(monkeypatch):
    got = _reads(monkeypatch, {"state": "plan", "message": "change it"},
                 TurnDecision(action=TurnAction.ASK, reply="Which part?"))
    assert got == {"unclear": {}}
