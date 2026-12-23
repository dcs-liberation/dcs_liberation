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
    evacuate_sunken_carrier,
    surviving_aircraft,
)
from game.theater import Airfield, Carrier, Lha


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
        "unknown-landing",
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
            ],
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
    flight = SimpleNamespace(departure=carrier, arrival=distant)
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


@pytest.mark.parametrize("alternative", [None, Carrier, Airfield])
@pytest.mark.parametrize("known", [True, False])
def test_evacuation_with_or_without_alternative_deck_or_telemetry(
    alternative: type[Carrier] | type[Airfield] | None, known: bool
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
    debriefing = MagicMock(spec=Debriefing)
    events = MagicMock()
    processor.commit(debriefing, events)
    survivors.assert_called_once_with(carrier, debriefing)
    evacuation.assert_called_once_with(game, carrier, {}, events)
    assert (
        calls.index("commit_air_losses")
        < calls.index("commit_ground_losses")
        < calls.index("evacuation")
    )
