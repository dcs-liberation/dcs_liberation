from collections import Counter
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from dcs.mapping import Point
from dcs.ships import Stennis, LHA_Tarawa
from dcs.terrain import Caucasus

from game.ato import FlightType
from game.data.units import UnitClass
from game.debriefing import Debriefing, StateData
from game.game import Game
from game.sim.missionresultsprocessor import MissionResultsProcessor
from game.squadrons.squadron import Squadron
from game.unitmap import UnitMap
from game.sim.carrierloss import (
    aircraft_away_at_loss,
    aircraft_lost_on_decks,
    account_for_deck_losses,
    clear_sunken_divert,
    has_sunken_divert,
    recover_legacy_carrier_squadrons,
    evacuate_sunken_carrier,
    surviving_aircraft,
)
from game.theater import Airfield, Carrier, Lha, OffMapSpawn
from game.ato.flightplans.ferry import FerryLayout
from game.ato.flightplans.custom import CustomLayout
from game.ato.flightwaypoint import FlightWaypoint
from game.ato.flightwaypointtype import FlightWaypointType
from game.ato.flightstate import InFlight


@pytest.mark.parametrize("naval_type,capacity", [(Carrier, 90), (Lha, 20)])
def test_unpopulated_carrier_supports_new_campaign_squadron_assignment(
    naval_type: type[Carrier] | type[Lha], capacity: int
) -> None:
    carrier = naval_type("Deck", Point(0, 0, Caucasus()), MagicMock(), True)
    assert carrier.runway_is_operational()
    assert carrier.total_aircraft_parking == capacity


def event(
    name: str, kind: str, time: float, place: str | None = None
) -> dict[str, Any]:
    return dict(name=name, kind=kind, time=time, place=place)


def test_flight_status_at_sinking() -> None:
    events = [
        event("air-start", "airborne", 0),
        event("away", "airborne", 10, "carrier"),
        event("returned", "airborne", 11, "carrier"),
        event("diverted", "airborne", 12, "carrier"),
        event("returned", "landed", 20, "carrier"),
        event("diverted", "landed", 21, "shore"),
        event("too-late", "airborne", 40, "carrier"),
        event("unknown-landing", "airborne", 15),
        event("unknown-landing", "landed", 17),
        event("touch-and-go", "airborne", 12),
        event("touch-and-go", "landed", 15, "carrier"),
        event("touch-and-go", "airborne", 16, "carrier"),
    ]
    assert aircraft_away_at_loss(events, {"carrier"}, 30) == {
        "air-start",
        "away",
        "diverted",
        "touch-and-go",
    }


@pytest.mark.parametrize("naval_type", [Carrier, Lha])
def test_survivors_exclude_existing_combat_losses(
    naval_type: type[Carrier] | type[Lha],
) -> None:
    carrier = MagicMock(spec=naval_type)
    tgo = carrier.find_main_tgo.return_value
    deck = SimpleNamespace(
        ground_object=tgo,
        type=Stennis if naval_type is Carrier else LHA_Tarawa,
        unit_type=SimpleNamespace(
            unit_class=(
                UnitClass.AIRCRAFT_CARRIER
                if naval_type is Carrier
                else UnitClass.HELICOPTER_CARRIER
            )
        ),
    )
    squadron = MagicMock()
    squadron.location = carrier
    flight = SimpleNamespace(squadron=squadron)
    units = {
        name: SimpleNamespace(flight=flight, pilot=name)
        for name in ("away", "dead", "damage-loss", "parked")
    }
    debrief = SimpleNamespace(
        state_data=SimpleNamespace(
            aircraft_base_events=[
                event(name, "airborne", 1) for name in ("away", "dead", "damage-loss")
            ]
            + [event("parked", "grounded", 0)],
            unit_loss_times={"carrier": 2},
            killed_aircraft=["dead"],
        ),
        unit_map=SimpleNamespace(
            theater_objects={"carrier": SimpleNamespace(theater_unit=deck)},
            aircraft=units,
        ),
        air_losses=SimpleNamespace(losses=[units["dead"], units["damage-loss"]]),
    )
    assert surviving_aircraft(carrier, cast(Debriefing, debrief)) == Counter(
        {squadron: 1}
    )
    debrief.state_data.aircraft_base_events = None
    assert surviving_aircraft(carrier, cast(Debriefing, debrief)) is None


@pytest.mark.parametrize("naval_type", [Carrier, Lha])
@pytest.mark.parametrize("friendly", [True, False])
def test_evacuate_cancels_flights_and_uses_nearest_compatible_airfield(
    naval_type: type[Carrier] | type[Lha], friendly: bool
) -> None:
    carrier = MagicMock(spec=naval_type)
    carrier.runway_is_operational.return_value = False
    carrier.captured = friendly
    nearest = MagicMock(spec=Airfield)
    nearest.captured = friendly
    nearest.runway_is_operational.return_value = True
    nearest.can_operate.return_value = True
    nearest.unclaimed_parking.return_value = 10
    enemy = MagicMock(spec=Airfield)
    enemy.captured = not friendly
    distant = MagicMock(spec=Airfield)
    distant.captured = friendly
    distant.runway_is_operational.return_value = True
    distant.can_operate.return_value = True
    distant.unclaimed_parking.return_value = 20
    carrier.distance_to.side_effect = lambda cp: {nearest: 10, enemy: 1, distant: 50}[
        cp
    ]
    squadron = MagicMock()
    squadron.location = carrier
    squadron.destination = distant
    squadron.owned_aircraft = 12
    squadron.pending_deliveries = 0
    squadron.relocate_to.side_effect = lambda cp: setattr(squadron, "location", cp)
    carrier.squadrons = [squadron]
    flight = SimpleNamespace(
        departure=carrier, arrival=distant, divert=None, cached_flight_plan=None
    )
    package = MagicMock()
    package.flights = [flight]
    package.remove_flight.side_effect = package.flights.remove
    ato = MagicMock()
    ato.packages = [package]
    coalition = SimpleNamespace(ato=ato, air_wing=MagicMock())
    coalition.air_wing.iter_squadrons.return_value = [squadron]
    game = SimpleNamespace(
        coalitions=[coalition],
        theater=SimpleNamespace(controlpoints=[carrier, distant, enemy, nearest]),
        message=MagicMock(),
    )
    events = MagicMock()
    evacuate_sunken_carrier(cast(Game, game), carrier, {squadron: 3}, events)
    assert getattr(squadron, "owned_aircraft") == 3
    assert getattr(squadron, "location") == nearest
    assert getattr(squadron, "destination") is None
    package.remove_flight.assert_called_once_with(flight)
    ato.remove_package.assert_called_once_with(package)
    squadron.return_all_pilots_and_aircraft.assert_called_once()
    events.delete_flight.assert_called_once_with(flight)


def test_legacy_state_and_empty_event_tables() -> None:
    data: dict[str, Any] = dict(
        mission_ended=True,
        simulation_time_seconds=100,
        unit_lost_events=[],
        kill_events=[],
        crash_events=[],
        dead_events=[],
        killed_ground_units=[],
        destroyed_objects_positions=[],
        base_capture_events=[],
        unit_hit_point_updates=[],
    )
    state = StateData.from_json(data, UnitMap())
    assert state.aircraft_base_events is None
    assert state.unit_loss_times is None
    # Lua's JSON encoder can encode an empty table as an array.
    data.update(aircraft_base_events=[], unit_loss_times=[])
    state = StateData.from_json(data, UnitMap())
    assert state.aircraft_base_events == []
    assert state.unit_loss_times == {}


@pytest.mark.parametrize("alternative", [None, Carrier, Airfield, OffMapSpawn])
@pytest.mark.parametrize("known", [True, False])
def test_evacuation_with_or_without_alternative_deck_or_telemetry(
    alternative: type[Carrier] | type[Airfield] | type[OffMapSpawn] | None, known: bool
) -> None:
    carrier = MagicMock(spec=Carrier, captured=True)
    carrier.runway_is_operational.return_value = False
    squadron = MagicMock(spec=Squadron)
    squadron.aircraft = MagicMock()
    squadron.location = carrier
    squadron.owned_aircraft = 8
    squadron.pending_deliveries = 2
    squadron.relocate_to.side_effect = lambda cp: setattr(squadron, "location", cp)
    carrier.squadrons = [squadron]
    coalition = MagicMock()
    coalition.ato.packages = []
    coalition.air_wing.iter_squadrons.return_value = [squadron]
    game = MagicMock(spec=Game)
    game.coalitions = [coalition]
    game.theater = SimpleNamespace(controlpoints=[carrier])
    if alternative is not None:
        base = MagicMock(spec=alternative, captured=True)
        base.runway_is_operational.return_value = True
        base.can_operate.return_value = True
        base.unclaimed_parking.return_value = 10
        carrier.distance_to.return_value = 100
        game.theater.controlpoints.append(base)
    else:
        base = carrier
    events = MagicMock()
    evacuate_sunken_carrier(game, carrier, {squadron: 2} if known else None, events)
    assert getattr(squadron, "location") == base
    assert getattr(squadron, "owned_aircraft") == (
        0 if alternative is None else 2 if known else 8
    )
    if alternative is None:
        squadron.refund_orders.assert_called_once_with()
    else:
        squadron.cancel_overflow_orders.assert_called_once_with()


def test_recovery_tanker_cancelled_but_antiship_mission_preserved() -> None:
    carrier = MagicMock(spec=Carrier, captured=True)
    carrier.runway_is_operational.return_value = False
    carrier.is_friendly.side_effect = lambda side: side
    carrier.squadrons = []
    base = MagicMock(spec=Airfield)
    tanker = MagicMock(
        flight_type=FlightType.REFUELING, departure=base, arrival=base, divert=None
    )
    tanker.squadron.player = True
    attack = MagicMock(
        flight_type=FlightType.ANTISHIP, departure=base, arrival=base, divert=None
    )
    attack.squadron.player = False
    divert = MagicMock(
        flight_type=FlightType.BARCAP, departure=base, arrival=base, divert=carrier
    )
    package = MagicMock(target=carrier, flights=[tanker, attack, divert])
    package.remove_flight.side_effect = package.flights.remove
    coalition = MagicMock()
    coalition.ato.packages = [package]
    coalition.air_wing.iter_squadrons.return_value = []
    game = MagicMock(spec=Game)
    game.coalitions = [coalition]
    events = MagicMock()
    evacuate_sunken_carrier(game, carrier, {}, events)
    assert package.flights == [attack, divert]
    assert divert.divert is None
    events.delete_flight.assert_called_once_with(tanker)
    events.update_flight.assert_called_once_with(divert)


def test_processor_evacuates_only_newly_sunk_deck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    carrier = MagicMock(spec=Carrier)
    carrier.runway_is_operational.side_effect = [True, False]
    already_sunk = MagicMock(spec=Lha)
    already_sunk.runway_is_operational.return_value = False
    intact = MagicMock(spec=Carrier)
    intact.runway_is_operational.return_value = True
    game = MagicMock(spec=Game)
    game.theater = SimpleNamespace(controlpoints=[carrier, already_sunk, intact])
    processor = MissionResultsProcessor(game)
    methods = (
        "commit_air_losses",
        "commit_pilot_experience",
        "commit_front_line_losses",
        "commit_convoy_losses",
        "commit_cargo_ship_losses",
        "commit_airlift_losses",
        "commit_ground_losses",
        "commit_damaged_runways",
        "commit_captures",
        "commit_front_line_battle_impact",
        "commit_unit_damage",
        "record_carcasses",
    )
    calls: list[str] = []
    for name in methods:
        monkeypatch.setattr(
            processor,
            name,
            MagicMock(side_effect=lambda *args, name=name: calls.append(name)),
        )
    survivors = MagicMock(return_value={})
    evacuation = MagicMock(side_effect=lambda *args: calls.append("evacuation"))
    monkeypatch.setattr(
        "game.sim.missionresultsprocessor.surviving_aircraft", survivors
    )
    monkeypatch.setattr(
        "game.sim.missionresultsprocessor.evacuate_sunken_carrier", evacuation
    )
    monkeypatch.setattr(
        "game.sim.missionresultsprocessor.aircraft_lost_on_decks",
        MagicMock(return_value={}),
    )
    debriefing = MagicMock(spec=Debriefing)
    events = MagicMock()
    processor.commit(debriefing, events)
    survivors.assert_called_once_with(carrier, debriefing, set())
    evacuation.assert_called_once_with(game, carrier, {}, events)
    assert (
        calls.index("commit_air_losses")
        < calls.index("commit_ground_losses")
        < calls.index("evacuation")
    )


def naval_mapping(carrier: Carrier) -> SimpleNamespace:
    return SimpleNamespace(
        theater_unit=SimpleNamespace(
            ground_object=carrier.find_main_tgo(),
            type=Stennis,
            unit_type=SimpleNamespace(unit_class=UnitClass.AIRCRAFT_CARRIER),
        )
    )


def test_multiple_carriers_visitors_and_partial_telemetry() -> None:
    first, second = MagicMock(spec=Carrier), MagicMock(spec=Carrier)
    home, shore = MagicMock(), MagicMock()
    home.location = first
    shore.location = MagicMock(spec=Airfield)
    flight, visitor = MagicMock(squadron=home), MagicMock(squadron=shore)
    units = {
        name: SimpleNamespace(flight=flight, pilot=name)
        for name in (
            "cross-deck",
            "stowed",
            "missing",
            "late",
            "unlocated",
            "escaped",
            "explicit",
        )
    }
    units["visitor"] = SimpleNamespace(flight=visitor, pilot="visitor")
    histories = [
        event("cross-deck", "airborne", 1),
        event("cross-deck", "landed", 2, "B"),
        event(
            "cross-deck", "airborne", 5
        ),  # impossible later event cannot undo the loss
        event("visitor", "landed", 2, "B"),
        event("stowed", "grounded", 0),
        event("late", "airborne", 6),
        event("unlocated", "airborne", 1),
        event("unlocated", "landed", 2),
        event("escaped", "landed", 1, "B"),
        event("escaped", "airborne", 2),
        event("explicit", "landed", 1, "B"),
    ]
    debrief = cast(
        Debriefing,
        SimpleNamespace(
            state_data=SimpleNamespace(
                aircraft_base_events=histories,
                unit_loss_times={"A": 3, "B": 4},
                killed_aircraft=["explicit"],
            ),
            unit_map=SimpleNamespace(
                theater_objects={"A": naval_mapping(first), "B": naval_mapping(second)},
                aircraft=units,
                aircraft_late_activated={"late"},
            ),
            air_losses=SimpleNamespace(losses=[units["explicit"]]),
        ),
    )
    lost = aircraft_lost_on_decks(debrief)
    assert set(lost) == {"cross-deck", "visitor"}
    assert surviving_aircraft(first, debrief, set(lost)) == Counter({home: 3})
    # Missing ship timestamp must not be interpreted as evidence that the whole
    # inventory sank. A known loss at the other ship remains independently valid.
    assert debrief.state_data.unit_loss_times is not None
    del debrief.state_data.unit_loss_times["A"]
    assert surviving_aircraft(first, debrief) is None
    assert set(aircraft_lost_on_decks(debrief)) == {"cross-deck", "visitor"}


def test_visiting_aircraft_deducted_once_and_flight_cancelled() -> None:
    squadron = MagicMock(owned_aircraft=7, untasked_aircraft=3, pending_deliveries=0)
    flight = MagicMock(squadron=squadron, count=2)
    unaffected = MagicMock(squadron=squadron, count=2)
    package = MagicMock(flights=[flight, unaffected])
    flight.package = package
    package.remove_flight.side_effect = package.flights.remove
    squadron.coalition.ato.packages = [package]
    unit = MagicMock(flight=flight)
    events = MagicMock()
    account_for_deck_losses({"visitor": unit}, events)
    assert squadron.owned_aircraft == 6
    assert squadron.untasked_aircraft == 4
    assert package.flights == [unaffected]
    events.delete_flight.assert_called_once_with(flight)


@pytest.mark.parametrize("custom", [False, True])
@pytest.mark.parametrize("active_divert", [False, True])
def test_divert_removal_preserves_other_waypoint_objects(
    custom: bool, active_divert: bool
) -> None:
    carrier = MagicMock(spec=Carrier)
    pt = Point(0, 0, Caucasus())
    takeoff = FlightWaypoint("takeoff", FlightWaypointType.TAKEOFF, pt)
    land = FlightWaypoint("land", FlightWaypointType.LANDING_POINT, pt)
    divert = FlightWaypoint(
        "divert", FlightWaypointType.DIVERT, pt, control_point=carrier
    )
    bullseye = FlightWaypoint("bullseye", FlightWaypointType.BULLSEYE, pt)
    layout = (
        CustomLayout(takeoff, [land, divert, bullseye])
        if custom
        else FerryLayout(takeoff, land, divert, bullseye, [])
    )
    plan = SimpleNamespace(layout=layout, waypoints=layout.waypoints)
    state = MagicMock(spec=InFlight, waypoint_index=1 if active_divert else 0)
    flight = MagicMock(
        flight_plan=plan, cached_flight_plan=plan, state=state, divert=None
    )
    assert has_sunken_divert(flight, carrier)
    assert clear_sunken_divert(flight, carrier) is not active_divert
    if active_divert:
        assert has_sunken_divert(flight, carrier)
        assert divert in plan.layout.waypoints
    else:
        assert flight.divert is None
        assert plan.layout.waypoints == [takeoff, land, bullseye]
        assert plan.layout.waypoints[1] is land


def test_recover_legacy_save_only_if_work_needed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    carrier = MagicMock(spec=Carrier)
    carrier.runway_is_operational.return_value = False
    carrier.squadrons = [MagicMock(owned_aircraft=4, pending_deliveries=0)]
    empty = MagicMock(spec=Lha)
    empty.runway_is_operational.return_value = False
    empty.squadrons = [MagicMock(owned_aircraft=0, pending_deliveries=0)]
    game = MagicMock(spec=Game)
    game.coalitions = []
    game.theater = SimpleNamespace(controlpoints=[carrier, empty])
    recover = MagicMock()
    monkeypatch.setattr("game.sim.carrierloss.evacuate_sunken_carrier", recover)
    updates = MagicMock()
    recover_legacy_carrier_squadrons(game, updates)
    recover.assert_called_once_with(game, carrier, None, updates)
