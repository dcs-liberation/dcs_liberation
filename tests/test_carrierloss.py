from collections import Counter
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from dcs.mapping import Point
from dcs.ships import (
    Ara_vdm,
    CVN_71,
    Forrestal,
    Hms_invincible,
    KUZNECOW,
    LHA_Tarawa,
    Stennis,
    Type_071,
)
from dcs.terrain import Caucasus
from dcs.point import PointAction
from dcs.unittype import ShipType

from game.ato import Flight, FlightType
from game.ato.starttype import StartType
from game.ato.flightplans.flightplanbuildertypes import FlightPlanBuilderTypes
from game.ato.flightplans.planningerror import PlanningError
from game.missiongenerator.aircraft.aircraftgenerator import AircraftGenerator
from game.dcs.shipunittype import ShipUnitType
from game.theater.theatergroundobject import GenericCarrierGroundObject
from game.data.units import UnitClass
from game.debriefing import Debriefing, StateData
from game.game import Game
from game.sim.missionresultsprocessor import MissionResultsProcessor
from game.squadrons.squadron import Squadron
from game.unitmap import FlyingUnit, UnitMap
from game.sim.carrierloss import (
    clear_sunken_divert,
    has_sunken_divert,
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


@pytest.mark.parametrize("naval_type", [Carrier, Lha])
def test_survivors_exclude_existing_combat_losses(
    naval_type: type[Carrier] | type[Lha],
) -> None:
    squadron = MagicMock(location=MagicMock(spec=naval_type))
    launched = MagicMock(squadron=squadron)
    delayed = MagicMock(squadron=squadron)
    air_start = MagicMock(squadron=squadron)
    unknown = MagicMock(squadron=squadron)
    boundary = MagicMock(squadron=squadron)
    pilot = object()
    units = {
        "away": SimpleNamespace(flight=launched, pilot=object()),
        "dead": SimpleNamespace(flight=launched, pilot=object()),
        "damage-loss": SimpleNamespace(flight=launched, pilot=None),
        "sim-loss": SimpleNamespace(flight=launched, pilot=pilot),
        "late": SimpleNamespace(flight=delayed, pilot=object()),
        "air-start": SimpleNamespace(flight=air_start, pilot=object()),
        "unknown": SimpleNamespace(flight=unknown, pilot=object()),
        "boundary": SimpleNamespace(flight=boundary, pilot=object()),
    }
    debrief = SimpleNamespace(
        state_data=SimpleNamespace(
            simulation_time_seconds=30, killed_aircraft=["dead"]
        ),
        mission_end_time_known=True,
        unit_map=SimpleNamespace(
            aircraft=units,
            aircraft_takeoff_seconds={
                launched: 10,
                delayed: 40,
                air_start: 0,
                boundary: 30,
            },
        ),
        air_losses=SimpleNamespace(
            losses=[
                units["dead"],
                units["damage-loss"],
                SimpleNamespace(flight=launched, pilot=pilot),
            ]
        ),
    )
    assert surviving_aircraft(cast(Debriefing, debrief)) == Counter({squadron: 3})
    debrief.mission_end_time_known = False
    assert surviving_aircraft(cast(Debriefing, debrief)) == Counter({squadron: 5})


@pytest.mark.parametrize(
    "action,late,delay,plan_offset,expected",
    [
        (PointAction.TurningPoint, False, 0, -600, 0),
        (PointAction.TurningPoint, True, 120, 120, 120),
        (PointAction.FromParkingArea, True, 120, 180, 360),
        (PointAction.FromParkingAreaHot, False, 600, 240, 240),
        (PointAction.FromRunway, True, 120, 60, 120),
    ],
)
def test_estimated_naval_takeoff_uses_generated_start(
    action: PointAction, late: bool, delay: int, plan_offset: int, expected: int
) -> None:
    now = datetime(2026, 12, 24, 10)
    generator = MagicMock(spec=AircraftGenerator)
    generator.time = now
    flight = MagicMock(spec=Flight)
    flight.flight_plan.takeoff_time.return_value = now + timedelta(seconds=plan_offset)
    flight.flight_plan.estimate_startup.return_value = timedelta(minutes=2)
    flight.flight_plan.estimate_ground_ops.return_value = timedelta(minutes=2)
    group = MagicMock(late_activation=late, uncontrolled=False)
    group.points = [SimpleNamespace(action=action)]
    briefing = MagicMock(departure_delay=timedelta(seconds=delay))
    assert (
        AircraftGenerator.estimate_naval_takeoff_seconds(
            generator, flight, group, briefing
        )
        == expected
    )


@pytest.mark.parametrize(
    "campaign_start",
    [datetime(2026, 12, 24, 10), datetime(2026, 12, 24, 23, 42)],
)
@pytest.mark.parametrize("elapsed,escaped", [(299, False), (300, False), (301, True)])
def test_naval_survival_uses_elapsed_time_after_fast_forward(
    campaign_start: datetime, elapsed: int, escaped: bool
) -> None:
    squadron = MagicMock(location=MagicMock(spec=Carrier))
    flight = MagicMock(spec=Flight, squadron=squadron)
    flight.flight_plan.takeoff_time.return_value = campaign_start + timedelta(
        minutes=20
    )
    generator = MagicMock(spec=AircraftGenerator)
    generator.time = campaign_start + timedelta(minutes=15)
    group = MagicMock(late_activation=False, uncontrolled=False)
    group.points = [SimpleNamespace(action=PointAction.FromRunway)]
    briefing = MagicMock(departure_delay=timedelta())
    unit_map = UnitMap()
    unit_map.aircraft["flight"] = FlyingUnit(flight, None)
    takeoff = AircraftGenerator.estimate_naval_takeoff_seconds(
        generator, flight, group, briefing
    )
    assert takeoff == 300
    unit_map.aircraft_takeoff_seconds[flight] = takeoff
    debrief = SimpleNamespace(
        state_data=SimpleNamespace(simulation_time_seconds=elapsed, killed_aircraft=[]),
        mission_end_time_known=True,
        unit_map=unit_map,
        air_losses=SimpleNamespace(losses=[]),
    )
    assert surviving_aircraft(cast(Debriefing, debrief)) == (
        Counter({squadron: 1}) if escaped else Counter()
    )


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


def test_original_state_json_and_forced_end() -> None:
    data: dict[str, Any] = dict(
        mission_ended=False,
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
    assert state.simulation_time_seconds == 100
    game = MagicMock(spec=Game)
    game.blue = MagicMock(country_name="USA")
    game.red = MagicMock(country_name="Russia")
    debrief = Debriefing(data, game, UnitMap(), force_end=True)
    assert debrief.state_data.mission_ended
    assert not debrief.mission_end_time_known
    assert not data["mission_ended"]


@pytest.mark.parametrize("alternative", [None, Carrier, Airfield, OffMapSpawn])
def test_evacuation_with_or_without_alternative_deck(
    alternative: type[Carrier] | type[Airfield] | type[OffMapSpawn] | None,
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
    evacuate_sunken_carrier(game, carrier, {squadron: 2}, events)
    assert getattr(squadron, "location") == base
    assert getattr(squadron, "owned_aircraft") == (0 if alternative is None else 2)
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

    def snapshot(*args: object) -> Counter[Squadron]:
        calls.append("snapshot")
        return Counter()

    survivors = MagicMock(side_effect=snapshot)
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
    survivors.assert_called_once_with(debriefing)
    evacuation.assert_called_once_with(game, carrier, Counter(), events)
    assert (
        calls.index("snapshot")
        < calls.index("commit_air_losses")
        < calls.index("commit_ground_losses")
        < calls.index("evacuation")
    )


def test_multiple_carriers_and_shore_flights() -> None:
    first = MagicMock(location=MagicMock(spec=Carrier))
    second = MagicMock(location=MagicMock(spec=Lha))
    shore = MagicMock(location=MagicMock(spec=Airfield))
    flights = [MagicMock(squadron=squadron) for squadron in (first, second, shore)]
    units = {
        str(i): SimpleNamespace(flight=flight, pilot=None)
        for i, flight in enumerate(flights)
    }
    debrief = cast(
        Debriefing,
        SimpleNamespace(
            state_data=SimpleNamespace(simulation_time_seconds=30, killed_aircraft=[]),
            mission_end_time_known=True,
            unit_map=SimpleNamespace(
                aircraft=units,
                aircraft_takeoff_seconds={
                    flights[0]: 10,
                    flights[1]: 20,
                    flights[2]: 0,
                },
            ),
            air_losses=SimpleNamespace(losses=[]),
        ),
    )
    assert surviving_aircraft(debrief) == Counter({first: 1, second: 1})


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


@pytest.mark.parametrize(
    "naval_type, ship_type, unit_class, capability",
    [
        (Carrier, Stennis, UnitClass.AIRCRAFT_CARRIER, "carrier_capable"),
        (Carrier, CVN_71, UnitClass.AIRCRAFT_CARRIER, "carrier_capable"),
        (Lha, LHA_Tarawa, UnitClass.HELICOPTER_CARRIER, "lha_capable"),
    ],
)
def test_sunken_deck_cannot_host_aircraft(
    naval_type: type[Carrier] | type[Lha],
    ship_type: type[ShipType],
    unit_class: UnitClass,
    capability: str,
) -> None:
    carrier = naval_type("Deck", Point(0, 0, Caucasus()), MagicMock(), True)
    tgo = MagicMock(spec=GenericCarrierGroundObject)
    deck = SimpleNamespace(
        alive=False,
        type=ship_type,
        unit_type=SimpleNamespace(unit_class=unit_class),
    )
    escort = SimpleNamespace(alive=True, type=object, unit_type=None)
    tgo.groups = [
        SimpleNamespace(units=[deck], group_name="deck"),
        SimpleNamespace(units=[escort], group_name="escort"),
    ]
    carrier.connected_objectives = [tgo]
    aircraft = MagicMock()
    setattr(aircraft, capability, True)
    assert not carrier.runway_is_operational()
    assert not carrier.can_operate(aircraft)
    assert carrier.total_aircraft_parking == 0
    assert carrier.get_carrier_group_name() is None
    carrier._coalition = MagicMock(player=True)
    carrier._coalition.game.settings.supercarrier = False
    assert carrier.get_carrier_group_type() is ship_type
    if ship_type is Stennis:
        assert carrier.get_carrier_group_type(always_supercarrier=True) is CVN_71
    assert FlightType.REFUELING not in carrier.mission_types(True)
    assert FlightType.ANTISHIP in carrier.mission_types(False)
    tanker = MagicMock(flight_type=FlightType.REFUELING)
    tanker.package.target = carrier
    tanker.squadron.player = True
    with pytest.raises(PlanningError):
        FlightPlanBuilderTypes.for_flight(tanker)
    # The deck can operate again when it is alive (the escorts' state is independent).
    deck.alive = True
    escort.alive = False
    assert carrier.can_operate(aircraft)
    assert carrier.get_carrier_group_name() == "deck"
    deck.alive = False

    squadron = MagicMock(spec=Squadron)
    squadron.location = carrier
    squadron.untasked_aircraft = 4
    squadron.can_provide_pilots.return_value = True
    assert not Squadron.can_fulfill_flight(squadron, 1)
    with pytest.raises(ValueError):
        Squadron.claim_inventory(squadron, 1)


def test_failed_recovery_tanker_plan_does_not_claim_inventory() -> None:
    carrier = MagicMock(spec=Carrier)
    carrier.is_friendly.return_value = True
    carrier.runway_is_operational.return_value = False
    squadron = MagicMock(spec=Squadron)
    squadron.coalition = MagicMock()
    squadron.player = True
    package = MagicMock(target=carrier)
    with pytest.raises(PlanningError):
        Flight(package, "USA", squadron, 1, FlightType.REFUELING, StartType.COLD, None)
    squadron.claim_inventory.assert_not_called()
    squadron.claim_available_pilot.assert_not_called()


@pytest.mark.parametrize(
    "ship_type,expected",
    [
        (Stennis, UnitClass.AIRCRAFT_CARRIER),
        (Forrestal, UnitClass.AIRCRAFT_CARRIER),
        (KUZNECOW, UnitClass.AIRCRAFT_CARRIER),
        (Ara_vdm, UnitClass.AIRCRAFT_CARRIER),
        (LHA_Tarawa, UnitClass.HELICOPTER_CARRIER),
        (Hms_invincible, UnitClass.HELICOPTER_CARRIER),
        (Type_071, UnitClass.HELICOPTER_CARRIER),
    ],
)
def test_carrier_classes_are_loaded_from_yaml(
    ship_type: type[ShipType], expected: UnitClass
) -> None:
    assert next(ShipUnitType.for_dcs_type(ship_type)).unit_class is expected
