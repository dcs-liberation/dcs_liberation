from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from game.debriefing import Debriefing
from game.ground_forces.combat_stance import CombatStance
from game.theater import ControlPoint, NavalControlPoint
from .carrierloss import (
    account_for_deck_losses,
    aircraft_lost_on_decks,
    evacuate_sunken_carrier,
    surviving_aircraft,
)
from .gameupdateevents import GameUpdateEvents
from ..ato.airtaaskingorder import AirTaskingOrder
from ..ato.flightstate.atdeparture import AtDeparture

if TYPE_CHECKING:
    from ..game import Game


MINOR_DEFEAT_INFLUENCE = 0.1
DEFEAT_INFLUENCE = 0.3
STRONG_DEFEAT_INFLUENCE = 0.5


class MissionResultsProcessor:
    def __init__(self, game: Game) -> None:
        self.game = game

    def commit(self, debriefing: Debriefing, events: GameUpdateEvents) -> None:
        logging.info("Committing mission results")
        operational_carriers = [
            cp
            for cp in self.game.theater.controlpoints
            if isinstance(cp, NavalControlPoint) and cp.runway_is_operational()
        ]
        self.commit_air_losses(debriefing)
        self.commit_pilot_experience()
        self.commit_front_line_losses(debriefing)
        self.commit_convoy_losses(debriefing)
        self.commit_cargo_ship_losses(debriefing)
        self.commit_airlift_losses(debriefing)
        self.commit_ground_losses(debriefing, events)
        self.commit_damaged_runways(debriefing)
        self.commit_captures(debriefing, events)
        self.commit_front_line_battle_impact(debriefing, events)
        self.commit_unit_damage(debriefing)
        deck_losses = aircraft_lost_on_decks(debriefing)
        # Snapshot survival counts before any squadron is relocated.
        evacuations = [
            (carrier, surviving_aircraft(carrier, debriefing, set(deck_losses)))
            for carrier in operational_carriers
            if not carrier.runway_is_operational()
        ]
        account_for_deck_losses(deck_losses, events)
        for carrier, survivors in evacuations:
            evacuate_sunken_carrier(self.game, carrier, survivors, events)
        self.record_carcasses(debriefing)

    def commit_air_losses(self, debriefing: Debriefing) -> None:
        for loss in debriefing.air_losses.losses:
            if loss.pilot is not None and (
                not loss.pilot.player
                or not self.game.settings.invulnerable_player_pilots
            ):
                loss.pilot.kill()
            squadron = loss.flight.squadron
            aircraft = loss.flight.unit_type
            available = squadron.owned_aircraft
            if available <= 0:
                logging.error(
                    f"Found killed {aircraft} from {squadron} but that airbase has "
                    "none available."
                )
                continue

            logging.info(f"{aircraft} destroyed from {squadron}")
            squadron.owned_aircraft -= 1

            # Remove air losses from the flight. Remove the flight if all aircraft are lost.
            # Remove the package if the flight is the last flight in the package.
            # This logic is redundant if we are going to a new turn, since the whole ATO is
            # regenerated. However if we want to keep the ATO to continue a turn, this update
            # is necessary to make sure lost aircraft are removed from the ATO.
            if loss.pilot is not None:
                loss.flight.roster.remove_pilot(loss.pilot)
            if loss.flight.count == 0:  # Last aircraft in the flight, remove the flight
                # If no flights in package, generally indicates that the loss is an aircraft
                # that is not assigned to a mission and is parked on the ground. There is no need
                # to remove the aircraft from the ATO as it was never in the ATO in the first place.
                if len(loss.flight.package.flights) == 0:
                    continue
                loss.flight.package.remove_flight(loss.flight)
                if len(loss.flight.package.flights) == 0:
                    loss.flight.squadron.coalition.ato.remove_package(
                        loss.flight.package
                    )

    @staticmethod
    def _commit_pilot_experience(ato: AirTaskingOrder) -> None:
        for package in ato.packages:
            for flight in package.flights:
                for idx, pilot in enumerate(flight.roster.iter_pilots()):
                    if pilot is None:
                        logging.error(
                            f"Cannot award experience to pilot #{idx} of {flight} "
                            "because no pilot is assigned"
                        )
                        continue
                    pilot.record.missions_flown += 1

    def commit_pilot_experience(self) -> None:
        self._commit_pilot_experience(self.game.blue.ato)
        self._commit_pilot_experience(self.game.red.ato)

    @staticmethod
    def commit_front_line_losses(debriefing: Debriefing) -> None:
        for loss in debriefing.front_line_losses:
            unit_type = loss.unit_type
            control_point = loss.origin
            available = control_point.base.total_units_of_type(unit_type)
            if available <= 0:
                logging.error(
                    f"Found killed {unit_type} from {control_point} but that "
                    "airbase has none available."
                )
                continue

            logging.info(f"{unit_type} destroyed from {control_point}")
            control_point.base.armor[unit_type] -= 1

    @staticmethod
    def commit_convoy_losses(debriefing: Debriefing) -> None:
        for loss in debriefing.convoy_losses:
            unit_type = loss.unit_type
            convoy = loss.convoy
            available = loss.convoy.units.get(unit_type, 0)
            convoy_name = f"convoy from {convoy.origin} to {convoy.destination}"
            if available <= 0:
                logging.error(
                    f"Found killed {unit_type} in {convoy_name} but that convoy has "
                    "none available."
                )
                continue

            logging.info(f"{unit_type} destroyed in {convoy_name}")
            convoy.kill_unit(unit_type)

    @staticmethod
    def commit_cargo_ship_losses(debriefing: Debriefing) -> None:
        for ship in debriefing.cargo_ship_losses:
            logging.info(
                f"All units destroyed in cargo ship from {ship.origin} to "
                f"{ship.destination}."
            )
            ship.kill_all()

    @staticmethod
    def commit_airlift_losses(debriefing: Debriefing) -> None:
        for loss in debriefing.airlift_losses:
            transfer = loss.transfer
            airlift_name = f"airlift from {transfer.origin} to {transfer.destination}"
            for unit_type in loss.cargo:
                try:
                    transfer.kill_unit(unit_type)
                    logging.info(f"{unit_type} destroyed in {airlift_name}")
                except KeyError:
                    logging.exception(
                        f"Found killed {unit_type} in {airlift_name} but that airlift "
                        "has none available."
                    )

    @staticmethod
    def commit_ground_losses(debriefing: Debriefing, events: GameUpdateEvents) -> None:
        killed_ground_objects = []
        for ground_object_loss in debriefing.ground_object_losses:
            ground_object_loss.theater_unit.kill(events)
            killed_ground_objects.append(ground_object_loss.theater_unit.ground_object)
        for scenery_object_loss in debriefing.scenery_object_losses:
            scenery_object_loss.ground_unit.kill(events)
            killed_ground_objects.append(scenery_object_loss.ground_unit.ground_object)

        # Update the IADS network if any participant had losses
        iads_network = debriefing.game.theater.iads_network
        for killed_ground_object in killed_ground_objects:
            if killed_ground_object in iads_network.participating:
                iads_network.update_network(events)
                return

    def commit_damaged_runways(self, debriefing: Debriefing) -> None:
        for damaged_runway in debriefing.damaged_runways:
            damaged_runway.damage_runway()
            # Remove any flight in ATO scheduled to take off from the damaged runway.
            for coalition in self.game.coalitions:
                for package in coalition.ato.packages:
                    for flight in package.flights:
                        if flight.departure.name == damaged_runway.name and isinstance(
                            flight.state, AtDeparture
                        ):
                            flight.package.remove_flight(flight)
                            if len(flight.package.flights) == 0:
                                flight.squadron.coalition.ato.remove_package(
                                    flight.package
                                )

    def commit_captures(self, debriefing: Debriefing, events: GameUpdateEvents) -> None:
        for captured in debriefing.base_captures:
            try:
                if captured.captured_by_player:
                    self.game.message(
                        f"{captured.control_point} captured!",
                        f"We took control of {captured.control_point}.",
                    )
                else:
                    self.game.message(
                        f"{captured.control_point} lost!",
                        f"The enemy took control of {captured.control_point}.",
                    )

                captured.control_point.capture(
                    self.game, events, captured.captured_by_player
                )
                logging.info(f"Will run redeploy for {captured.control_point}")
                self.redeploy_units(captured.control_point)
            except Exception:
                logging.exception(f"Could not process base capture {captured}")

    def record_carcasses(self, debriefing: Debriefing) -> None:
        for destroyed_unit in debriefing.state_data.destroyed_statics:
            self.game.add_destroyed_units(destroyed_unit)

    def commit_front_line_battle_impact(
        self, debriefing: Debriefing, events: GameUpdateEvents
    ) -> None:
        for cp in self.game.theater.player_points():
            enemy_cps = [e for e in cp.connected_points if not e.captured]
            for enemy_cp in enemy_cps:
                front_line = cp.front_line_with(enemy_cp)
                front_line.update_position()
                events.update_front_line(front_line)

                logging.debug(
                    "Compute frontline progression for: %s to %s",
                    cp.name,
                    enemy_cp.name,
                )

                delta = 0.0
                player_won = True
                status_msg: str = ""
                ally_casualties = debriefing.casualty_count(cp)
                enemy_casualties = debriefing.casualty_count(enemy_cp)
                ally_units_alive = cp.base.total_armor
                enemy_units_alive = enemy_cp.base.total_armor

                logging.debug("Remaining allied units: %d", ally_units_alive)
                logging.debug("Remaining enemy units: %d", enemy_units_alive)
                logging.debug("Allied casualties: %d", ally_casualties)
                logging.debug("Enemy casualties: %d", enemy_casualties)

                ratio = (1.0 + enemy_casualties) / (1.0 + ally_casualties)

                player_aggresive = cp.stances[enemy_cp.id] in [
                    CombatStance.AGGRESSIVE,
                    CombatStance.ELIMINATION,
                    CombatStance.BREAKTHROUGH,
                ]

                if ally_units_alive == 0:
                    player_won = False
                    delta = STRONG_DEFEAT_INFLUENCE
                    status_msg = f"No allied units alive at {cp.name}-{enemy_cp.name} frontline.  Allied ground forces suffer a strong defeat."
                elif enemy_units_alive == 0:
                    player_won = True
                    delta = STRONG_DEFEAT_INFLUENCE
                    status_msg = f"No enemy units alive at {cp.name}-{enemy_cp.name} frontline.  Allied ground forces win a strong victory."
                elif cp.stances[enemy_cp.id] == CombatStance.RETREAT:
                    player_won = False
                    delta = STRONG_DEFEAT_INFLUENCE
                    status_msg = f"Allied forces are retreating along the {cp.name}-{enemy_cp.name} frontline, suffering a strong defeat."
                else:
                    if enemy_casualties > ally_casualties:
                        player_won = True
                        if cp.stances[enemy_cp.id] == CombatStance.BREAKTHROUGH:
                            delta = STRONG_DEFEAT_INFLUENCE
                            status_msg = f"Allied forces break through the {cp.name}-{enemy_cp.name} frontline, winning a strong victory"
                        else:
                            if ratio > 3:
                                delta = STRONG_DEFEAT_INFLUENCE
                                status_msg = f"Enemy casualties massively outnumber allied casualties along the {cp.name}-{enemy_cp.name} frontline.  Allied forces win a strong victory."
                            elif ratio < 1.5:
                                delta = MINOR_DEFEAT_INFLUENCE
                                status_msg = f"Enemy casualties minorly outnumber allied casualties along the {cp.name}-{enemy_cp.name} frontline.  Allied forces win a minor victory."
                            else:
                                delta = DEFEAT_INFLUENCE
                                status_msg = f"Enemy casualties outnumber allied casualties along the {cp.name}-{enemy_cp.name} frontline.  Allied forces claim a victory."
                    elif ally_casualties > enemy_casualties:
                        if (
                            ally_units_alive > 2 * enemy_units_alive
                            and player_aggresive
                        ):
                            # Even with casualties if the enemy is overwhelmed, they are going to lose ground
                            player_won = True
                            delta = MINOR_DEFEAT_INFLUENCE
                            status_msg = f"Despite suffering losses, allied forces still outnumber enemy forces along the {cp.name}-{enemy_cp.name} frontline.  Due to allied force's aggressive posture, allied forces claim a minor victory."
                        elif (
                            ally_units_alive > 3 * enemy_units_alive
                            and player_aggresive
                        ):
                            player_won = True
                            delta = STRONG_DEFEAT_INFLUENCE
                            status_msg = f"Despite suffering losses, allied forces still heavily outnumber enemy forces along the {cp.name}-{enemy_cp.name} frontline.  Due to allied force's aggressive posture, allied forces claim a major victory."
                        else:
                            # But if the enemy is not outnumbered, we lose
                            player_won = False
                            if cp.stances[enemy_cp.id] == CombatStance.BREAKTHROUGH:
                                delta = STRONG_DEFEAT_INFLUENCE
                                status_msg = f"Allied casualties outnumber enemy casualties along the {cp.name}-{enemy_cp.name} frontline.  Allied forces have overextended themselves, suffering a major defeat."
                            else:
                                delta = DEFEAT_INFLUENCE
                                status_msg = f"Allied casualties outnumber enemy casualties along the {cp.name}-{enemy_cp.name} frontline.  Allied forces suffer a defeat."

                    # No progress with defensive strategies
                    if player_won and cp.stances[enemy_cp.id] in [
                        CombatStance.DEFENSIVE,
                        CombatStance.AMBUSH,
                    ]:
                        logging.debug(
                            "Allied forces have adopted a defensive stance along the %s-%s frontline, making only limited progress.",
                            cp.name,
                            enemy_cp.name,
                        )
                        delta = MINOR_DEFEAT_INFLUENCE

                # Handle the case where there are no casualties at all on either side but both sides still have units
                if delta == 0.0:
                    logging.debug("%s", status_msg)
                    self.game.message(
                        "Frontline Report",
                        f"Our ground forces from {cp.name} reached a stalemate with enemy forces from {enemy_cp.name}.",
                    )
                else:
                    if player_won:
                        logging.debug("%s", status_msg)
                        cp.base.affect_strength(delta)
                        enemy_cp.base.affect_strength(-delta)
                        self.game.message(
                            "Frontline Report",
                            f"Our ground forces from {cp.name} are making progress toward {enemy_cp.name}. {status_msg}",
                        )
                    else:
                        logging.debug("%s", status_msg)
                        enemy_cp.base.affect_strength(delta)
                        cp.base.affect_strength(-delta)
                        self.game.message(
                            "Frontline Report",
                            f"Our ground forces from {cp.name} are losing ground against the enemy forces from "
                            f"{enemy_cp.name}. {status_msg}",
                        )

    @staticmethod
    def commit_unit_damage(debriefing: Debriefing) -> None:
        for damaged_unit in debriefing.unit_hit_point_update_events():
            logging.info(
                f"{damaged_unit.unit.theater_unit.name} damaged, setting hit points to {damaged_unit.hit_points}"
            )
            damaged_unit.commit()

    def redeploy_units(self, cp: ControlPoint) -> None:
        """ "
        Auto redeploy units to newly captured base
        """
        # Find the set of friendly CPs that can either contribute or receive frontline units
        all_ally_connected_cps = cp.transitive_connected_friendly_points() + [cp]

        # Split into frontline CPs that are connected to enemy CPs and should receive units
        # vs. non-frontline CPs that are not connected to enemy CPs and should send units.
        frontline_cps = []
        non_frontline_cps = []
        for cp in all_ally_connected_cps:
            is_frontline = False
            for ocp in cp.connected_points:
                if not ocp.captured:
                    is_frontline = True
                    break
            if is_frontline:
                frontline_cps.append(cp)
            else:
                non_frontline_cps.append(cp)

        # If there are no frontline CPs, then nothing to do.
        if len(frontline_cps) == 0:
            return

        # Equally split between all frontline CPs
        move_factor = 1.0 / len(frontline_cps)
        for non_frontline_cp in non_frontline_cps:
            for frontline_cp in frontline_cps:
                self.redeploy_between(frontline_cp, non_frontline_cp, move_factor)

    def redeploy_between(
        self, destination: ControlPoint, source: ControlPoint, move_factor: float
    ) -> None:
        total_units_redeployed = 0
        moved_units = {}

        for frontline_unit, count in source.base.armor.items():
            moved_units[frontline_unit] = int(count * move_factor)
            total_units_redeployed = total_units_redeployed + int(count * move_factor)

        destination.base.commission_units(moved_units)
        source.base.commit_losses(moved_units)

        # Also transfer pending deliveries.
        for unit_type, count in source.ground_unit_orders.units.items():
            move_count = int(count * move_factor)
            source.ground_unit_orders.sell({unit_type: move_count})
            destination.ground_unit_orders.order({unit_type: move_count})
            total_units_redeployed += move_count

        if total_units_redeployed > 0:
            self.game.message(
                "Units redeployed",
                f"{total_units_redeployed}  units have been redeployed from "
                f"{source.name} to {destination.name}",
            )
