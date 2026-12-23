"""Resolve the loss of a naval flight deck without losing its escort group."""

from __future__ import annotations

import logging
from collections import Counter
from typing import TYPE_CHECKING, Any

from game.ato import FlightType
from game.theater import Airfield, Fob, NavalControlPoint
from game.theater.controlpoint import is_naval_flight_deck

if TYPE_CHECKING:
    from game.debriefing import Debriefing
    from game.game import Game
    from game.sim.gameupdateevents import GameUpdateEvents
    from game.squadrons.squadron import Squadron


def aircraft_away_at_loss(
    aircraft_events: list[dict[str, Any]], carrier_names: set[str], loss_time: float
) -> set[str]:
    """Aircraft airborne or landed away from the deck when it sank."""
    away: set[str] = set()
    for event in sorted(aircraft_events, key=lambda e: float(e["time"])):
        if float(event["time"]) > loss_time:
            break
        name = str(event["name"])
        if event["kind"] == "airborne":
            away.add(name)
        elif event["kind"] == "landed" and event.get("place") is not None:
            if event["place"] in carrier_names:
                away.discard(name)
            else:
                away.add(name)
    return away


def surviving_aircraft(
    carrier: NavalControlPoint, debriefing: Debriefing
) -> Counter[Squadron] | None:
    """Count surviving airframes, excluding already reported aircraft losses.

    Legacy mission results do not contain the necessary event history. In that case
    return None rather than treating an absence of evidence as a total loss.
    """
    data = debriefing.state_data
    if data.aircraft_base_events is None or data.unit_loss_times is None:
        return None
    carrier_names = {
        name
        for name, mapping in debriefing.unit_map.theater_objects.items()
        if mapping.theater_unit.ground_object == carrier.find_main_tgo()
        and is_naval_flight_deck(mapping.theater_unit)
    }
    loss_times = [
        data.unit_loss_times[n] for n in carrier_names if n in data.unit_loss_times
    ]
    if not carrier_names or len(loss_times) != len(carrier_names):
        return None
    # If a flight deck has more than one carrier unit, the last one lost disables it.
    away = aircraft_away_at_loss(
        data.aircraft_base_events, carrier_names, max(loss_times)
    )
    reported_losses = list(debriefing.air_losses.losses)
    loss_ids = {id(loss) for loss in reported_losses}
    # Simulated losses may use a different FlyingUnit instance for the same
    # pilot, while pilotless units in the same flight are not distinguishable
    # by value. Compare those by identity (or the explicit reported name).
    dead_names = set(data.killed_aircraft)
    return Counter(
        unit.flight.squadron
        for name, unit in debriefing.unit_map.aircraft.items()
        if unit.flight.squadron.location == carrier
        and name in away
        and name not in dead_names
        and id(unit) not in loss_ids
        and (unit.pilot is None or unit not in reported_losses)
    )


def evacuate_sunken_carrier(
    game: Game,
    carrier: NavalControlPoint,
    survivors: dict[Squadron, int] | None,
    events: GameUpdateEvents,
) -> None:
    """Cancel invalid flights and rebase the carrier's squadrons.

    Counts are post-combat survivors; aircraft losses already accounted for must
    not be deducted again. None explicitly preserves the current inventory when
    old mission telemetry cannot distinguish aircraft at sea from those aboard.
    """
    if carrier.runway_is_operational():
        raise ValueError(f"Cannot evacuate an operational carrier: {carrier}")
    squadrons = list(carrier.squadrons)
    # Flight.departure and arrival are derived from squadron location/destination;
    # remove invalid flights before changing either one.
    for coalition in game.coalitions:
        for package in list(coalition.ato.packages):
            for flight in list(package.flights):
                recovery_tanker = (
                    package.target == carrier
                    and flight.flight_type is FlightType.REFUELING
                    and carrier.is_friendly(flight.squadron.player)
                )
                if (
                    flight.departure == carrier
                    or flight.arrival == carrier
                    or recovery_tanker
                ):
                    events.delete_flight(flight)
                    package.remove_flight(flight)
                elif flight.divert == carrier:
                    flight.divert = None
                    events.update_flight(flight)
            if not package.flights:
                coalition.ato.remove_package(package)
        for squadron in coalition.air_wing.iter_squadrons():
            if squadron.destination == carrier:
                squadron.destination = None

    if survivors is None:
        logging.warning(
            "No carrier-loss telemetry for %s; preserving inventory", carrier
        )

    for squadron in squadrons:
        previous = squadron.owned_aircraft
        if survivors is not None:
            squadron.owned_aircraft = min(previous, max(0, survivors.get(squadron, 0)))
        squadron.destination = None
        # Outstanding sales cannot exceed the surviving aircraft inventory.
        if squadron.pending_deliveries < -squadron.owned_aircraft:
            squadron.refund_orders(
                squadron.pending_deliveries + squadron.owned_aircraft
            )
        candidates = sorted(
            (
                cp
                for cp in game.theater.controlpoints
                if isinstance(cp, (Airfield, Fob, NavalControlPoint))
                and cp != carrier
                and cp.captured == carrier.captured
                and cp.runway_is_operational()
                and cp.can_operate(squadron.aircraft)
            ),
            key=carrier.distance_to,
        )
        # Mission range is task-planning radius, not ferry range. Prefer a base
        # with capacity, but do not delete airborne survivors due to parking alone.
        destination = next(
            (
                cp
                for cp in candidates
                if cp.unclaimed_parking() >= squadron.owned_aircraft
            ),
            candidates[0] if candidates else None,
        )
        if destination is None:
            squadron.refund_orders()
            squadron.owned_aircraft = 0
            logging.warning("No friendly compatible base available for %s", squadron)
        else:
            squadron.relocate_to(destination)
            squadron.cancel_overflow_orders()
            events.update_control_point(destination)
        squadron.return_all_pilots_and_aircraft()
        game.message(
            f"{carrier} flight deck lost",
            f"{squadron}: {previous - squadron.owned_aircraft} additional aircraft lost; "
            f"{squadron.owned_aircraft} survivors at {destination or 'no available base'}.",
        )
    events.update_control_point(carrier)
