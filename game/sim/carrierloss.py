"""Resolve the loss of a naval flight deck without losing its escort group."""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from dataclasses import replace
from math import isfinite
from typing import TYPE_CHECKING, Any

from game.ato import FlightType
from game.ato.flightplans.custom import CustomLayout
from game.ato.flightplans.standard import StandardLayout
from game.ato.flightstate import InFlight
from game.ato.flightwaypointtype import FlightWaypointType
from game.theater import Airfield, ControlPoint, Fob, NavalControlPoint, OffMapSpawn
from game.theater.controlpoint import is_naval_flight_deck

if TYPE_CHECKING:
    from game.ato import Flight
    from game.debriefing import Debriefing
    from game.unitmap import FlyingUnit
    from game.game import Game
    from game.sim.gameupdateevents import GameUpdateEvents
    from game.squadrons.squadron import Squadron


def aircraft_events_by_name(
    aircraft_events: list[dict[str, Any]],
) -> dict[str, list[tuple[float, str, str | None]]]:
    """Normalize event history; a missing/invalid observation is not a loss."""
    histories: dict[str, list[tuple[float, str, str | None]]] = defaultdict(list)
    for event in aircraft_events:
        try:
            time = float(event["time"])
            name, kind = event["name"], event["kind"]
            place = event.get("place")
        except (KeyError, TypeError, ValueError):
            continue
        if (
            not isfinite(time)
            or not isinstance(name, str)
            or kind not in ("airborne", "grounded", "landed")
        ):
            continue
        histories[name].append((time, kind, place if isinstance(place, str) else None))
    for history in histories.values():
        history.sort(key=lambda event: event[0])
    return histories


def location_at_loss(
    history: list[tuple[float, str, str | None]],
    carrier_names: set[str],
    loss_time: float,
) -> bool | None:
    """True if away, False if on home deck, None if not observed."""
    away = None
    for time, kind, place in history:
        if time > loss_time:
            break
        if kind == "airborne":
            away = True
        elif kind == "grounded":
            # Birth/initial snapshot of a ground start. No location is available
            # from that DCS event, but its generated departure is its home deck.
            if away is None:
                away = False
        elif place is not None:
            away = place not in carrier_names
        else:
            # A landing without a place is not proof of being on the lost deck.
            away = None
    return away


def aircraft_away_at_loss(
    aircraft_events: list[dict[str, Any]], carrier_names: set[str], loss_time: float
) -> set[str]:
    return {
        name
        for name, history in aircraft_events_by_name(aircraft_events).items()
        if location_at_loss(history, carrier_names, loss_time) is True
    }


def unreported_aircraft(debriefing: Debriefing) -> dict[str, FlyingUnit]:
    reported_losses = list(debriefing.air_losses.losses)
    loss_ids = {id(loss) for loss in reported_losses}
    dead_names = set(debriefing.state_data.killed_aircraft)
    return {
        name: unit
        for name, unit in debriefing.unit_map.aircraft.items()
        if name not in dead_names
        and id(unit) not in loss_ids
        and (unit.pilot is None or unit not in reported_losses)
    }


def carrier_unit_loss_times(debriefing: Debriefing) -> dict[str, float]:
    times = debriefing.state_data.unit_loss_times or {}
    if not times:
        return {}
    result = {}
    for name, mapping in debriefing.unit_map.theater_objects.items():
        if name not in times or not is_naval_flight_deck(mapping.theater_unit):
            continue
        try:
            time = float(times[name])
        except (TypeError, ValueError):
            continue
        if isfinite(time):
            result[name] = time
    return result


def aircraft_lost_on_decks(debriefing: Debriefing) -> dict[str, FlyingUnit]:
    """Find unreported losses of aircraft known to be on any sinking deck.

    This includes visiting aircraft, even when their home base remains operational.
    A later takeoff cannot resurrect an aircraft lost on an earlier deck.
    """
    times = carrier_unit_loss_times(debriefing)
    if not times or debriefing.state_data.aircraft_base_events is None:
        return {}
    histories = aircraft_events_by_name(debriefing.state_data.aircraft_base_events)
    losses = {}
    for name, unit in unreported_aircraft(debriefing).items():
        history = histories.get(name, [])
        for index, (time, kind, place) in enumerate(history):
            if kind != "landed" or place not in times:
                continue
            end = history[index + 1][0] if index + 1 < len(history) else float("inf")
            if time <= times[place] < end:
                losses[name] = unit
                break
    return losses


def surviving_aircraft(
    carrier: NavalControlPoint,
    debriefing: Debriefing,
    deck_losses: set[str] | None = None,
) -> Counter[Squadron] | None:
    """Count surviving airframes, excluding already accounted for aircraft losses."""
    data = debriefing.state_data
    if data.aircraft_base_events is None or data.unit_loss_times is None:
        return None
    try:
        tgo = carrier.find_main_tgo()
    except RuntimeError:
        return None
    carrier_names = {
        name
        for name, mapping in debriefing.unit_map.theater_objects.items()
        if mapping.theater_unit.ground_object == tgo
        and is_naval_flight_deck(mapping.theater_unit)
    }
    times = carrier_unit_loss_times(debriefing)
    if not carrier_names or not carrier_names <= times.keys():
        return None
    cutoff = max(times[name] for name in carrier_names)
    histories = aircraft_events_by_name(data.aircraft_base_events)
    excluded = (
        deck_losses
        if deck_losses is not None
        else set(aircraft_lost_on_decks(debriefing))
    )
    late_activated: set[str] = getattr(
        debriefing.unit_map, "aircraft_late_activated", set()
    )
    survivors: Counter[Squadron] = Counter()
    for name, unit in unreported_aircraft(debriefing).items():
        if unit.flight.squadron.location != carrier or name in excluded:
            continue
        history = histories.get(name, [])
        away = location_at_loss(history, carrier_names, cutoff)
        # Unobserved delayed groups are still aboard; other missing observations
        # are ambiguous, so preserve those aircraft rather than inventing losses.
        if away is True or (
            away is None
            and (name not in late_activated or any(t <= cutoff for t, _, _ in history))
        ):
            survivors[unit.flight.squadron] += 1
    return survivors


def account_for_deck_losses(
    losses: dict[str, FlyingUnit], events: GameUpdateEvents
) -> None:
    """Deduct confirmed additional airframe losses and cancel affected flights.

    Do not infer pilot deaths merely from an aircraft's last landing location.
    """
    by_squadron = Counter(unit.flight.squadron for unit in losses.values())
    for flight in {unit.flight for unit in losses.values()}:
        package = flight.package
        if flight in package.flights:
            events.delete_flight(flight)
            package.remove_flight(flight)
            if not package.flights:
                flight.squadron.coalition.ato.remove_package(package)
    for squadron, count in by_squadron.items():
        squadron.owned_aircraft = max(0, squadron.owned_aircraft - count)
        # Other flights may still be tasked from an intact home base.
        assigned = sum(
            flight.count
            for package in squadron.coalition.ato.packages
            for flight in package.flights
            if flight.squadron == squadron
        )
        squadron.untasked_aircraft = max(0, squadron.owned_aircraft - assigned)
        if squadron.pending_deliveries < -squadron.owned_aircraft:
            squadron.refund_orders(
                squadron.pending_deliveries + squadron.owned_aircraft
            )
        events.update_control_point(squadron.location)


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


def recover_legacy_carrier_squadrons(game: Game, events: GameUpdateEvents) -> None:
    """Repair stranded squadrons/ATO in saves predating carrier-loss handling.

    No historical telemetry is available: preserve the recorded inventory when
    a compatible base exists. Already empty and isolated squadrons need no work.
    """
    sunk = [
        cp
        for cp in game.theater.controlpoints
        if isinstance(cp, NavalControlPoint) and not cp.runway_is_operational()
    ]
    for carrier in sunk:
        stranded = any(
            s.owned_aircraft or s.pending_deliveries for s in carrier.squadrons
        )
        invalid = any(
            flight.departure == carrier
            or flight.arrival == carrier
            or has_sunken_divert(flight, carrier)
            or (
                package.target == carrier
                and flight.flight_type is FlightType.REFUELING
                and carrier.is_friendly(flight.squadron.player)
            )
            for coalition in game.coalitions
            for package in coalition.ato.packages
            for flight in package.flights
        ) or any(
            s.destination == carrier
            for coalition in game.coalitions
            for s in coalition.air_wing.iter_squadrons()
        )
        if stranded or invalid:
            evacuate_sunken_carrier(game, carrier, None, events)
