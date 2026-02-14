"""
Greedy nearest-neighbor baseline for comparison with the CP-SAT optimizer.

This implements a simple heuristic that assigns each delivery to the nearest
available driver with sufficient capacity. It serves as the control against
which the optimizer's performance is measured.

Algorithm:
    1. Sort deliveries by deadline (earliest first).
    2. For each delivery, find the nearest eligible driver (available + capacity).
    3. Assign delivery to that driver, update remaining capacity.
    4. Compute the same metrics as the optimizer for fair comparison.
"""

from __future__ import annotations

import time
from typing import Dict, List

from geopy.distance import geodesic

from optimizer.data_model import (
    FleetProblem,
    SolutionResult,
    jains_fairness_index,
)


class GreedyBaseline:
    """
    Greedy nearest-neighbor fleet assignment baseline.

    Does NOT perform routing optimization or multi-objective balancing.
    Assigns each delivery to the closest feasible driver greedily.
    """

    def solve(self, problem: FleetProblem) -> SolutionResult:
        """
        Solve the fleet assignment using greedy nearest-neighbor.

        Args:
            problem: FleetProblem instance (matrices not required).

        Returns:
            SolutionResult with routes, metrics, and validation.
        """
        start_time = time.time()

        errors = problem.validate()
        if errors:
            return SolutionResult(
                status="INVALID",
                constraint_violations=errors,
                solve_time_sec=time.time() - start_time,
            )

        # Available drivers with mutable remaining capacity
        active = []
        for d in problem.drivers:
            if d.available:
                active.append({
                    "driver": d,
                    "remaining_capacity": d.capacity_lbs,
                    "remaining_hours": d.max_hours_min,
                    "route": [],
                    "last_lat": d.lat,
                    "last_lon": d.lon,
                    "total_dist": 0.0,
                })

        if not active:
            return SolutionResult(
                status="INFEASIBLE",
                constraint_violations=["No available drivers"],
                solve_time_sec=time.time() - start_time,
            )

        # Sort deliveries by deadline (earliest first)
        sorted_deliveries = sorted(
            problem.deliveries, key=lambda d: d.deadline_min
        )

        unassigned = []

        for delivery in sorted_deliveries:
            best_driver_entry = None
            best_dist = float("inf")

            for entry in active:
                # Eligibility: capacity
                if entry["remaining_capacity"] < delivery.demand_lbs:
                    continue

                # Distance from current position to pickup
                dist_to_pickup = geodesic(
                    (entry["last_lat"], entry["last_lon"]),
                    (delivery.pickup_lat, delivery.pickup_lon),
                ).miles

                # Distance from pickup to dropoff
                dist_pickup_to_drop = geodesic(
                    (delivery.pickup_lat, delivery.pickup_lon),
                    (delivery.drop_lat, delivery.drop_lon),
                ).miles

                total_leg = dist_to_pickup + dist_pickup_to_drop

                # Check working hours (approximate)
                speed = problem.config.avg_speed_mph
                travel_time = (total_leg / speed * 60) if speed > 0 else 0
                travel_time += delivery.traffic_delay_min
                travel_time += delivery.service_time_min

                if travel_time > entry["remaining_hours"]:
                    continue

                if dist_to_pickup < best_dist:
                    best_dist = dist_to_pickup
                    best_driver_entry = entry

            if best_driver_entry is not None:
                best_driver_entry["route"].append(delivery)
                best_driver_entry["remaining_capacity"] -= delivery.demand_lbs

                # Update position to dropoff
                dist_to_pickup = geodesic(
                    (best_driver_entry["last_lat"], best_driver_entry["last_lon"]),
                    (delivery.pickup_lat, delivery.pickup_lon),
                ).miles
                dist_pickup_to_drop = geodesic(
                    (delivery.pickup_lat, delivery.pickup_lon),
                    (delivery.drop_lat, delivery.drop_lon),
                ).miles
                total_leg = dist_to_pickup + dist_pickup_to_drop

                best_driver_entry["total_dist"] += total_leg
                best_driver_entry["last_lat"] = delivery.drop_lat
                best_driver_entry["last_lon"] = delivery.drop_lon

                # Update remaining hours
                speed = problem.config.avg_speed_mph
                travel_time = (total_leg / speed * 60) if speed > 0 else 0
                travel_time += delivery.traffic_delay_min
                travel_time += delivery.service_time_min
                best_driver_entry["remaining_hours"] -= travel_time
            else:
                unassigned.append(delivery.id)

        # Build result
        routes: Dict[str, List[str]] = {}
        workload: Dict[str, int] = {}
        total_cost = 0.0
        total_emissions = 0.0
        total_rejection = 0.0

        for entry in active:
            driver = entry["driver"]
            if entry["route"]:
                routes[driver.id] = [d.id for d in entry["route"]]
                workload[driver.id] = len(entry["route"])
            else:
                workload[driver.id] = 0

            # Cost = distance × cost_per_mile
            weather_mult = 1.0
            for d in entry["route"]:
                weather_mult = max(weather_mult, 1.0 + d.weather_delay_factor)
            leg_cost = entry["total_dist"] * driver.cost_per_mile * weather_mult
            total_cost += leg_cost

            # Emissions = distance × co2_per_mile
            total_emissions += entry["total_dist"] * driver.co2_per_mile

            # Rejection risk
            for idx, d in enumerate(entry["route"]):
                # Find delivery index in original problem
                d_idx = next(
                    (i for i, pd in enumerate(problem.deliveries) if pd.id == d.id),
                    -1,
                )
                accept_p = driver.acceptance_probs.get(
                    d_idx, driver.reliability / 100.0
                )
                total_rejection += 1.0 - accept_p

        workload_values = list(workload.values())
        fairness = jains_fairness_index(workload_values)

        violations = []
        if unassigned:
            violations.append(f"Unassigned deliveries: {unassigned}")

        solve_time = time.time() - start_time

        return SolutionResult(
            routes=routes,
            total_cost=round(total_cost, 4),
            total_emissions=round(total_emissions, 4),
            total_rejection_risk=round(total_rejection, 4),
            fairness_index=round(fairness, 4),
            workload_per_driver=workload,
            solve_time_sec=round(solve_time, 4),
            status="GREEDY",
            all_deliveries_assigned=len(unassigned) == 0,
            constraint_violations=violations,
        )
