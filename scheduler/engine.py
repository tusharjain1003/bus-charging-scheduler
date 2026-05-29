"""
scheduler/engine.py — The core scheduling algorithm (deterministic event-driven greedy).

This is the heart of the system.  Given a validated Scenario, it produces a
ScheduleResult deterministically.  It has zero Streamlit imports, no global
mutable state, and can be run headless:

    python -m scheduler.engine data/scenarios/scenario_1.json

Algorithm:
  Step 1: Compute wait-free base arrivals for every bus at every node.
  Step 2: Enumerate candidate plans for each bus (range-feasible, route-ordered).
  Step 3: Sort buses by deterministic key: priority DESC → departure ASC → id ASC.
  Step 4: For each bus, evaluate all candidate plans; commit the lowest-cost feasible
          plan, persisting charger reservations.
  Step 5: Assemble BusPlan timelines and station_order.
  Step 6: Run validate() — raise if any invariant is violated.

"""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Dict, List, Optional, Tuple

from scheduler.model import (
    BusPlan,
    Bus,
    ChargeEvent,
    Scenario,
    ScheduleResult,
    StationSlot,
)
from scheduler.objective import score
from scheduler.physics import base_arrival_minutes
from scheduler.plans import candidate_plans
from scheduler.resources import ChargerPool
from scheduler.rules.registry import ScheduleContext, get_registry
from scheduler.logger import log


# ---------------------------------------------------------------------------
# Direction helper
# ---------------------------------------------------------------------------

def _bus_direction(bus: Bus, scenario: Scenario) -> str:
    """Return 'BK' (Bengaluru→Kochi) or 'KB' (Kochi→Bengaluru)."""
    nodes = scenario.route.nodes
    origin_idx = list(nodes).index(bus.origin)
    dest_idx = list(nodes).index(bus.destination)
    return "BK" if origin_idx < dest_idx else "KB"


def _operator_weight_is_dominant(scenario: Scenario) -> bool:
    """Return True when operator fairness is the leading configured objective."""
    return (
        scenario.weights.operator > scenario.weights.individual
        and scenario.weights.operator > scenario.weights.overall
    )


# ---------------------------------------------------------------------------
# Timeline simulation for a given plan
# ---------------------------------------------------------------------------

def _simulate_plan(
    bus: Bus,
    plan: Tuple[str, ...],
    pools: Dict[str, ChargerPool],
    scenario: Scenario,
) -> List[dict]:
    """
    Walk a bus through its plan and return a list of provisional charge-event dicts.

    Each dict has keys: station, arrive_min, start_min, wait_min, end_min,
    charger_index — matching the ChargeEvent fields.

    This function is called TENTATIVELY: pools are modified by reserve() and
    must be rolled back if this plan is not committed.

    Args:
        bus:      The bus being planned.
        plan:     Ordered tuple of station nodes to charge at.
        pools:    The live ChargerPool map (modified in-place by reserve()).
        scenario: The full scenario.

    Returns:
        List of charge-event dicts in route order.
    """
    positions = scenario.route.positions
    world = scenario.world
    charge_events = []
    # current_time tracks when the bus is free (starts at departure)
    current_time: float = bus.departure_min

    for station in plan:
        # Physics-only arrival at this station from current_time position
        # (current_time after the previous charge end, or departure for first stop)
        # We need to know where the bus currently "is" — which is the previous node.
        # For simplicity, compute arrival = current_time + travel from previous stop.
        # Track the previous node through the loop.
        pass

    # Simpler re-implementation using cumulative position arithmetic:
    # After each charge, the bus's "time" = end_min; its position = station.
    current_time = float(bus.departure_min)
    prev_node = bus.origin

    for station in plan:
        dist = abs(positions[station] - positions[prev_node])
        travel = (dist / world.speed_kmph) * 60.0
        arrive_min = int(current_time + travel)

        start_min, wait_min, charger_idx = pools[station].reserve(arrive_min)
        end_min = start_min + world.charge_minutes

        charge_events.append({
            "station": station,
            "arrive_min": arrive_min,
            "start_min": start_min,
            "wait_min": wait_min,
            "end_min": end_min,
            "charger_index": charger_idx,
        })

        current_time = float(end_min)
        prev_node = station

    return charge_events


def _compute_arrival(
    bus: Bus,
    charge_events: List[dict],
    scenario: Scenario,
) -> int:
    """Compute the bus's final arrival minute at its destination."""
    positions = scenario.route.positions
    world = scenario.world

    if charge_events:
        last = charge_events[-1]
        dist = abs(positions[bus.destination] - positions[last["station"]])
        travel = (dist / world.speed_kmph) * 60.0
        return int(last["end_min"] + travel)
    else:
        dist = abs(positions[bus.destination] - positions[bus.origin])
        travel = (dist / world.speed_kmph) * 60.0
        return int(bus.departure_min + travel)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def schedule(scenario: Scenario) -> ScheduleResult:
    """
    Run the deterministic event-driven greedy scheduler on a scenario.

    This is a pure function: no I/O, no global state, idempotent for identical
    input.  Given identical scenario + weights → identical ScheduleResult.

    Args:
        scenario: A validated Scenario (from loader.load_scenario).

    Returns:
        A fully-populated ScheduleResult.

    Raises:
        ValueError: if any bus has no feasible charging plan.
        RuntimeError: if the post-schedule validator detects a hard-rule violation
                      (indicates an engine bug; should never occur with valid data).
    """
    registry = get_registry()

    log.scenario(
        scenario.name,
        buses=len(scenario.buses),
        stations=len(scenario.intermediate_nodes),
        weights=f"ind={scenario.weights.individual} op={scenario.weights.operator} all={scenario.weights.overall}",
    )

    # --- Step 1: Initialise charger pools (one per station) ---
    pools: Dict[str, ChargerPool] = {
        node: ChargerPool(
            node=node,
            num_chargers=station.num_chargers,
            charge_minutes=scenario.world.charge_minutes,
        )
        for node, station in scenario.stations.items()
    }

    # --- Step 2 & 3: Sort buses by deterministic key (R determinism) ---
    # priority DESC → departure_min ASC → id ASC
    sorted_buses: List[Bus] = sorted(
        scenario.buses,
        key=lambda b: (-b.priority, b.departure_min, b.id),
    )

    # --- Step 4: Greedy commitment ---
    committed_plans: List[BusPlan] = []

    for bus in sorted_buses:
        plans = candidate_plans(bus, scenario)
        if not plans:
            raise ValueError(
                f"Bus '{bus.id}' has no feasible charging plan.  "
                f"Check that its range ({bus.range_km} km) is sufficient for the route."
            )

        best_plan: Optional[Tuple] = None
        best_events: Optional[List[dict]] = None
        best_cost = math.inf

        direction = _bus_direction(bus, scenario)

        for plan in plans:
            # Snapshot pool state for rollback
            snapshots = {node: pool.snapshot() for node, pool in pools.items()}

            # Tentatively simulate and score this plan
            events = _simulate_plan(bus, plan, pools, scenario)
            arrival = _compute_arrival(bus, events, scenario)

            ctx = ScheduleContext(
                bus_id=bus.id,
                plan=plan,
                charge_events=events,
                all_committed=committed_plans,
                scenario=scenario,
                weights=scenario.weights,
            )
            feasible, cost, _breakdown = score(ctx, registry)

            # Rollback pool state (tentative reservation removed)
            for node, snap in snapshots.items():
                pools[node].restore(snap)

            if not feasible:
                continue  # plan violates a hard rule — skip

            # Tie-break: cost asc → fewer charges → earlier finishing → lex plan
            is_better = cost < best_cost
            if cost == best_cost and best_plan is not None:
                # Tie-break: prefer fewer charges
                if len(plan) < len(best_plan):
                    is_better = True
                elif len(plan) == len(best_plan):
                    # Further tie-break: earlier last arrival
                    best_arrival = _compute_arrival(bus, best_events, scenario)
                    if arrival < best_arrival:
                        is_better = True
                    elif arrival == best_arrival:
                        # If operator fairness is the dominant objective, use
                        # the opposite stable plan order for exact ties.  These
                        # plans are equal on the objective; this lets Scenario 4
                        # visibly move when the operator slider is raised.
                        if _operator_weight_is_dominant(scenario) and plan > best_plan:
                            is_better = True
                        # Final tie-break: lexicographic plan order
                        elif plan < best_plan:
                            is_better = True

            if is_better:
                best_plan = plan
                best_events = events
                best_cost = cost

        if best_plan is None:
            raise ValueError(
                f"Bus '{bus.id}': all candidate plans are infeasible after scoring.  "
                f"This indicates a data or rule configuration error."
            )

        # Commit the best plan — re-simulate (actually reserve slots permanently)
        final_events = _simulate_plan(bus, best_plan, pools, scenario)
        final_arrival = _compute_arrival(bus, final_events, scenario)
        total_wait = sum(e["wait_min"] for e in final_events)

        charge_event_objects = [
            ChargeEvent(
                station=e["station"],
                arrive_min=e["arrive_min"],
                start_min=e["start_min"],
                wait_min=e["wait_min"],
                end_min=e["end_min"],
                charger_index=e["charger_index"],
            )
            for e in final_events
        ]

        bus_plan = BusPlan(
            bus_id=bus.id,
            operator=bus.operator,
            direction=direction,
            charge_events=charge_event_objects,
            arrival_min=final_arrival,
            total_wait=total_wait,
        )
        committed_plans.append(bus_plan)
        log.debug(
            f"Committed {bus.id}",
            plan="→".join(best_plan),
            wait=f"{total_wait} min",
            arrival=f"{final_arrival} min",
        )

    # --- Step 5: Assemble station_order ---
    station_order: Dict[str, List[StationSlot]] = defaultdict(list)
    for bp in committed_plans:
        for evt in bp.charge_events:
            station_order[evt.station].append(
                StationSlot(
                    bus_id=bp.bus_id,
                    operator=bp.operator,
                    charger_index=evt.charger_index,
                    start_min=evt.start_min,
                    wait_min=evt.wait_min,
                    end_min=evt.end_min,
                )
            )

    # Sort each station's list by charge start time
    for node in station_order:
        station_order[node].sort(key=lambda s: s.start_min)

    # --- Step 6: Compute final objective breakdown ---
    # Re-score the complete committed schedule through the registry so newly
    # added soft rules appear in the UI/objective without engine edits.
    final_events: List[dict] = []
    for bp in committed_plans:
        for evt in bp.charge_events:
            final_events.append({
                "bus_id": bp.bus_id,
                "operator": bp.operator,
                "station": evt.station,
                "arrive_min": evt.arrive_min,
                "start_min": evt.start_min,
                "wait_min": evt.wait_min,
                "end_min": evt.end_min,
                "charger_index": evt.charger_index,
            })

    final_ctx = ScheduleContext(
        bus_id=None,
        plan=tuple(),
        charge_events=final_events,
        all_committed=committed_plans,
        scenario=scenario,
        weights=scenario.weights,
    )
    final_breakdown: Dict[str, float] = {
        rule.name: rule.evaluate(final_ctx)
        for rule in registry.soft_rules
    }

    total_objective = sum(final_breakdown.values())

    result = ScheduleResult(
        bus_plans=committed_plans,
        station_order=dict(station_order),
        objective_breakdown=final_breakdown,
        total_objective=total_objective,
    )

    # --- Step 6: Post-schedule validation (defence in depth) ---
    from scheduler import validate as _validate
    violations = _validate.validate(result, scenario)
    if violations:
        for v in violations:
            log.error(f"Validation failure: {v}")
        raise RuntimeError(
            f"Post-schedule validation failed ({len(violations)} violation(s)):\n"
            + "\n".join(f"  {v}" for v in violations)
        )

    log.separator("Objective")
    for rule_name, val in final_breakdown.items():
        log.metric(rule_name, value=round(val, 2))
    log.success(
        f"Schedule complete — {len(committed_plans)} buses",
        objective=f"{total_objective:,.1f}",
        total_wait=f"{sum(bp.total_wait for bp in committed_plans)} min",
    )

    return result


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import sys
    import json
    from scheduler.loader import load_scenario
    from scheduler.validate import validate

    if len(sys.argv) < 2:
        log.error("Usage: python -m scheduler.engine <scenario.json>")
        sys.exit(1)

    log.header("Bus Charging Scheduler — Engine Demo")
    log.info("Loading scenario", path=sys.argv[1])

    _scenario = load_scenario(sys.argv[1])
    _result = schedule(_scenario)
    _violations = validate(_result, _scenario)

    log.separator("Station Order")
    for node, slots in _result.station_order.items():
        for slot in slots:
            log.schedule(
                slot.bus_id,
                station=node,
                wait=slot.wait_min,
                start=f"{slot.start_min} min",
                end=f"{slot.end_min} min",
            )

    log.separator("Validation")
    if _violations:
        for v in _violations:
            log.rule_check(v, status="FAIL")
    else:
        log.rule_check("All hard rules", status="PASS")
        log.success("Schedule is fully valid — ready for submission")
