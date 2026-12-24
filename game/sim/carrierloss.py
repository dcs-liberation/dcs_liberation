"""Resolve the loss of a naval flight deck without losing its escort group."""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import replace
from math import isfinite
from typing import TYPE_CHECKING

from game.ato import FlightType
from game.ato.flightplans.custom import CustomLayout
from game.ato.flightplans.standard import StandardLayout
from game.ato.flightstate import InFlight
from game.ato.flightwaypointtype import FlightWaypointType
from game.theater import Airfield, ControlPoint, Fob, NavalControlPoint, OffMapSpawn

if TYPE_CHECKING:
    from game.ato import Flight
    from game.debriefing import Debriefing
    from game.game import Game
    from game.sim.gameupdateevents import GameUpdateEvents
    from game.squadrons.squadron import Squadron


def surviving_aircraft(debriefing: Debriefing) -> Counter[Squadron]:
    """Estimate surviving naval airframes using generated flights and losses.

    Without live deck telemetry, takeoff before mission end is only an
    estimate that an aircraft escaped. A missing takeoff estimate or an
    incomplete debrief does not prove that a generated aircraft was lost.
    Count before applying results, while flight and squadron identities
    still describe the generated mission.
    """
    elapsed = debriefing.state_data.simulation_time_seconds
    complete = (
        debriefing.mission_end_time_known
        and isinstance(elapsed, (int, float))
        and isfinite(elapsed)
        and elapsed >= 0
    )
    reported = list(debriefing.air_losses.losses)
    lost_ids = {id(loss) for loss in reported}
    lost_pilots = {
        (id(loss.flight), id(loss.pilot)) for loss in reported if loss.pilot is not None
    }
    dead_names = set(debriefing.state_data.killed_aircraft)
    estimates = debriefing.unit_map.aircraft_takeoff_seconds
    survivors: Counter[Squadron] = Counter()
    for name, unit in debriefing.unit_map.aircraft.items():
        squadron = unit.flight.squadron
        if not isinstance(squadron.location, NavalControlPoint):
            continue
        if (
            name in dead_names
            or id(unit) in lost_ids
            or (
                unit.pilot is not None
                and (id(unit.flight), id(unit.pilot)) in lost_pilots
            )
        ):
            continue
        takeoff = estimates.get(unit.flight)
        if (
            not complete
            or takeoff is None
            or not isfinite(takeoff)
            or takeoff < elapsed
            or takeoff == 0
        ):
            survivors[squadron] += 1
    return survivors


def has_sunken_divert(flight: Flight, carrier: NavalControlPoint) -> bool:
    if flight.divert == carrier:
        return True
    plan = flight.cached_flight_plan
    return plan is not None and any(
        waypoint.waypoint_type is FlightWaypointType.DIVERT
        and waypoint.control_point == carrier
        for waypoint in plan.waypoints
    )


def clear_sunken_divert(flight: Flight, carrier: NavalControlPoint) -> bool:
    """Remove a diversion without rebuilding active waypoint objects.

    Return False if the removed waypoint is already in use by simulation; the
    caller cancels that flight rather than leaving its state inconsistent.
    """
    plan = flight.flight_plan
    layout = plan.layout
    waypoints = plan.waypoints
    invalid = [
        waypoint
        for waypoint in waypoints
        if waypoint.waypoint_type is FlightWaypointType.DIVERT
        and waypoint.control_point == carrier
    ]
    if isinstance(flight.state, InFlight) and any(
        waypoints.index(waypoint) <= flight.state.waypoint_index + 1
        for waypoint in invalid
    ):
        return False
    if (
        isinstance(layout, StandardLayout)
        and layout.divert is not None
        and layout.divert.control_point == carrier
    ):
        plan.layout = replace(layout, divert=None)
    elif isinstance(layout, CustomLayout):
        layout.custom_waypoints[:] = [
            w for w in layout.custom_waypoints if w not in invalid
        ]
    if flight.divert == carrier:
        flight.divert = None
    return True


def evacuate_sunken_carrier(
    game: Game,
    carrier: NavalControlPoint,
    survivors: dict[Squadron, int],
    events: GameUpdateEvents,
) -> None:
    """Cancel invalid flights and rebase the carrier's squadrons.

    Counts are post-combat survivors; aircraft losses already accounted for must
    not be deducted again.
    """
    if carrier.runway_is_operational():
        raise ValueError(f"Cannot evacuate an operational carrier: {carrier}")
    squadrons = list(carrier.squadrons)
    # Flight.departure and arrival are derived from squadron location/destination;
    # remove invalid flights before changing either one.
    for coalition in game.coalitions:
        for package in list(coalition.ato.packages):
            removed = False
            for flight in list(package.flights):
                had_sunken_divert = has_sunken_divert(flight, carrier)
                recovery_tanker = (
                    package.target == carrier
                    and flight.flight_type is FlightType.REFUELING
                    and carrier.is_friendly(flight.squadron.player)
                )
                if (
                    flight.departure == carrier
                    or flight.arrival == carrier
                    or recovery_tanker
                    or (had_sunken_divert and not clear_sunken_divert(flight, carrier))
                ):
                    events.delete_flight(flight)
                    package.remove_flight(flight)
                    removed = True
                elif had_sunken_divert:
                    events.update_flight(flight)
            if removed and not package.flights:
                coalition.ato.remove_package(package)
        for squadron in coalition.air_wing.iter_squadrons():
            if squadron.destination == carrier:
                squadron.destination = None

    for squadron in squadrons:
        previous = squadron.owned_aircraft
        squadron.owned_aircraft = min(previous, max(0, survivors.get(squadron, 0)))
        squadron.destination = None
        # Outstanding sales cannot exceed the surviving aircraft inventory.
        if squadron.pending_deliveries < -squadron.owned_aircraft:
            squadron.refund_orders(
                squadron.pending_deliveries + squadron.owned_aircraft
            )
        candidates: list[ControlPoint] = sorted(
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
        if not candidates:
            candidates = sorted(
                (
                    cp
                    for cp in game.theater.controlpoints
                    if isinstance(cp, OffMapSpawn) and cp.captured == carrier.captured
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
