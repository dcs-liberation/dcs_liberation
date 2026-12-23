from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from dcs.mapping import Point
from dcs.ships import CVN_71, Stennis, LHA_Tarawa
from dcs.terrain import Caucasus
from dcs.unittype import ShipType
from game.ato import Flight, FlightType
from game.ato.starttype import StartType
from game.ato.flightplans.flightplanbuildertypes import FlightPlanBuilderTypes
from game.ato.flightplans.planningerror import PlanningError

from game.data.units import UnitClass
from game.squadrons.squadron import Squadron
from game.theater import Carrier, Lha
from game.theater.theatergroundobject import GenericCarrierGroundObject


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
