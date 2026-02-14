"""
Evaluation and benchmarking script for the FLARE fleet optimizer.

Generates synthetic fleet optimization problems with heterogeneous vehicles
and compares the CP-SAT optimizer against a greedy nearest-neighbor baseline.

Run with:
    python -m optimizer.evaluate

Outputs:
    - Per-scenario comparison table (cost, emissions, fairness, rejection risk)
    - Percentage improvement metrics
    - Constraint violation checks
"""

from __future__ import annotations

import random
import math
import sys
from typing import List, Tuple

from optimizer.data_model import (
    Driver,
    Delivery,
    OptimizationConfig,
    FleetProblem,
    SolutionResult,
)
from optimizer.solver import FleetOptimizer
from optimizer.baseline import GreedyBaseline
from optimizer.visualizer import plot_routes, plot_metrics_comparison


# ---------------------------------------------------------------------------
# Synthetic data generator
# ---------------------------------------------------------------------------

# Orlando, FL area bounding box (latitude, longitude)
_CENTER_LAT = 28.5383
_CENTER_LON = -81.3792
_SPREAD = 0.02  # ~1.4 miles in each direction

_VEHICLE_TYPES = [
    {"type": "electric", "mpg": None, "kWh_per_100km": 15, "cost": 0.10},
    {"type": "petrol", "mpg": 28, "kWh_per_100km": None, "cost": 0.18},
    {"type": "diesel", "mpg": 22, "kWh_per_100km": None, "cost": 0.20},
    {"type": "hybrid", "mpg": 45, "kWh_per_100km": None, "cost": 0.14},
    {"type": "electric", "mpg": None, "kWh_per_100km": 18, "cost": 0.10},
    {"type": "petrol", "mpg": 32, "kWh_per_100km": None, "cost": 0.16},
]


def _generate_drivers(num_drivers: int, seed: int = 42) -> List[Driver]:
    """Generate a heterogeneous fleet of drivers with guaranteed high capacity."""
    rng = random.Random(seed)
    drivers = []
    for i in range(num_drivers):
        vtype = rng.choice(_VEHICLE_TYPES)
        drivers.append(
            Driver(
                id=f"D{i + 1:03d}",
                lat=_CENTER_LAT + rng.uniform(-_SPREAD, _SPREAD),
                lon=_CENTER_LON + rng.uniform(-_SPREAD, _SPREAD),
                vehicle_type=vtype["type"],
                capacity_lbs=rng.choice([30, 40, 50, 60, 70, 80]),
                mpg=vtype["mpg"],
                kWh_per_100km=vtype["kWh_per_100km"],
                max_hours_min=rng.choice([360, 420, 480, 540]),
                cost_per_mile=vtype["cost"],
                available=True if i < 3 else rng.random() > 0.12,  # first 3 always available
                reliability=rng.uniform(65, 99),
            )
        )
    return drivers


def _generate_deliveries(
    num_deliveries: int, seed: int = 42
) -> List[Delivery]:
    """Generate deliveries with varied demands and deadlines."""
    rng = random.Random(seed + 1000)
    deliveries = []
    for i in range(num_deliveries):
        deliveries.append(
            Delivery(
                id=f"ORD{i + 1:04d}",
                pickup_lat=_CENTER_LAT + rng.uniform(-0.005, 0.005),
                pickup_lon=_CENTER_LON + rng.uniform(-0.005, 0.005),
                drop_lat=_CENTER_LAT + rng.uniform(-_SPREAD, _SPREAD),
                drop_lon=_CENTER_LON + rng.uniform(-_SPREAD, _SPREAD),
                demand_lbs=rng.choice([3, 5, 7, 8, 10, 12, 14, 15]),
                deadline_min=rng.choice([120, 180, 240, 300, 360]),
                traffic_delay_min=rng.uniform(0, 10),
                weather_delay_factor=rng.choice([0.0, 0.0, 0.1, 0.2, 0.3]),
                service_time_min=rng.choice([3, 5, 7, 10]),
            )
        )
    return deliveries


def _populate_acceptance_probs(
    drivers: List[Driver], num_deliveries: int, seed: int = 42
) -> None:
    """
    Simulate ML-predicted acceptance probabilities for each driver-delivery pair.
    In production, these come from the logistic regression model.
    """
    rng = random.Random(seed + 2000)
    for driver in drivers:
        base = driver.reliability / 100.0
        for j in range(num_deliveries):
            # Simulate: higher reliability → higher acceptance
            noise = rng.uniform(-0.15, 0.10)
            prob = max(0.1, min(0.99, base + noise))
            driver.acceptance_probs[j] = round(prob, 3)


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def _print_header(title: str) -> None:
    print(f"\n{'=' * 72}")
    print(f"  {title}")
    print(f"{'=' * 72}")


def _print_result(label: str, result: SolutionResult) -> None:
    print(f"\n--- {label} ---")
    print(f"  Status:             {result.status}")
    print(f"  Solve time:         {result.solve_time_sec:.4f} sec")
    print(f"  All assigned:       {result.all_deliveries_assigned}")
    print(f"  Total cost:         ${result.total_cost:.4f}")
    print(f"  Total emissions:    {result.total_emissions:.4f} lb CO₂")
    print(f"  Rejection risk:     {result.total_rejection_risk:.4f}")
    print(f"  Fairness index:     {result.fairness_index:.4f} (Jain's, 1.0 = perfect)")
    print(f"  Drivers used:       {len([w for w in result.workload_per_driver.values() if w > 0])}")
    print(f"  Workload dist:      {dict(result.workload_per_driver)}")
    if result.constraint_violations:
        print(f"  ⚠ Violations:       {result.constraint_violations}")
    if result.routes:
        print(f"  Routes:")
        for driver_id, route in result.routes.items():
            print(f"    {driver_id}: {' → '.join(route)}")


def _print_comparison(
    greedy: SolutionResult, optimized: SolutionResult
) -> None:
    """Print percentage improvement of optimizer over greedy baseline."""
    print(f"\n{'─' * 72}")
    print("  COMPARATIVE ANALYSIS: Optimizer vs Greedy Baseline")
    print(f"{'─' * 72}")

    def pct(greedy_val: float, opt_val: float) -> str:
        if greedy_val == 0:
            return "N/A"
        change = ((greedy_val - opt_val) / greedy_val) * 100
        sign = "↓" if change > 0 else "↑"
        return f"{abs(change):.1f}% {sign}"

    print(f"  {'Metric':<25} {'Greedy':>12} {'Optimizer':>12} {'Change':>12}")
    print(f"  {'─' * 61}")
    print(
        f"  {'Total Cost ($)':<25} {greedy.total_cost:>12.4f} "
        f"{optimized.total_cost:>12.4f} {pct(greedy.total_cost, optimized.total_cost):>12}"
    )
    print(
        f"  {'Emissions (lb CO₂)':<25} {greedy.total_emissions:>12.4f} "
        f"{optimized.total_emissions:>12.4f} {pct(greedy.total_emissions, optimized.total_emissions):>12}"
    )
    print(
        f"  {'Rejection Risk':<25} {greedy.total_rejection_risk:>12.4f} "
        f"{optimized.total_rejection_risk:>12.4f} {pct(greedy.total_rejection_risk, optimized.total_rejection_risk):>12}"
    )

    def fairness_pct(g: float, o: float) -> str:
        if g == 0:
            return "N/A"
        change = ((o - g) / g) * 100
        sign = "↑" if change > 0 else "↓"
        return f"{abs(change):.1f}% {sign}"

    fairness_label = "Fairness (Jain's)"
    print(
        f"  {fairness_label:<25} {greedy.fairness_index:>12.4f} "
        f"{optimized.fairness_index:>12.4f} {fairness_pct(greedy.fairness_index, optimized.fairness_index):>12}"
    )
    print(
        f"  {'Solve Time (sec)':<25} {greedy.solve_time_sec:>12.4f} "
        f"{optimized.solve_time_sec:>12.4f} {'':>12}"
    )


# ---------------------------------------------------------------------------
# Main evaluation
# ---------------------------------------------------------------------------


def run_scenario(
    name: str,
    num_drivers: int,
    num_deliveries: int,
    seed: int = 42,
    config: OptimizationConfig | None = None,
) -> Tuple[SolutionResult, SolutionResult]:
    """Run a single evaluation scenario."""
    _print_header(f"Scenario: {name} ({num_drivers} drivers, {num_deliveries} deliveries)")

    if config is None:
        config = OptimizationConfig()

    drivers = _generate_drivers(num_drivers, seed)
    deliveries = _generate_deliveries(num_deliveries, seed)
    _populate_acceptance_probs(drivers, num_deliveries, seed)

    available = sum(1 for d in drivers if d.available)
    print(f"  Fleet: {num_drivers} total, {available} available")
    print(f"  Vehicle mix: {', '.join(set(d.vehicle_type for d in drivers if d.available))}")
    total_demand = sum(d.demand_lbs for d in deliveries)
    total_cap = sum(d.capacity_lbs for d in drivers if d.available)
    print(f"  Total demand: {total_demand} lbs, Fleet capacity: {total_cap} lbs")

    # --- Greedy Baseline ---
    problem_greedy = FleetProblem(
        drivers=drivers, deliveries=deliveries, config=config
    )
    greedy = GreedyBaseline()
    greedy_result = greedy.solve(problem_greedy)
    _print_result("Greedy Nearest-Neighbor Baseline", greedy_result)

    # --- CP-SAT Optimizer ---
    problem_opt = FleetProblem(
        drivers=drivers, deliveries=deliveries, config=config
    )
    problem_opt.build_matrices()
    optimizer = FleetOptimizer()
    opt_result = optimizer.solve(problem_opt)
    _print_result("CP-SAT Multi-Objective Optimizer", opt_result)

    # --- Comparison ---
    if greedy_result.all_deliveries_assigned and opt_result.all_deliveries_assigned:
        _print_comparison(greedy_result, opt_result)
    else:
        print("\n  ⚠ Cannot compare — not all deliveries assigned in both solutions.")

    # --- Visualization ---
    if opt_result.all_deliveries_assigned:
        safe_name = name.lower().replace(" ", "_")
        try:
            plot_routes(
                problem_opt, 
                opt_result, 
                f"Scenario: {name} (Optimizer)",
                f"images/{safe_name}_routes.png"
            )
            plot_metrics_comparison(
                greedy_result, 
                opt_result, 
                f"images/{safe_name}_metrics.png"
            )
        except Exception as e:
            print(f"Visualization failed: {e}")

    return greedy_result, opt_result


def main() -> None:
    """Run the full evaluation suite."""
    print("╔══════════════════════════════════════════════════════════════════════╗")
    print("║     FLARE — Multi-Objective Fleet Optimization Engine                ║")
    print("║     Evaluation & Benchmarking Suite                                  ║")
    print("╚══════════════════════════════════════════════════════════════════════╝")

    # Scenario 1: Small (quick validation)
    run_scenario(
        name="Small Fleet",
        num_drivers=6,
        num_deliveries=8,
        seed=42,
        config=OptimizationConfig(solver_time_limit_sec=15),
    )

    # Scenario 2: Medium (realistic)
    run_scenario(
        name="Medium Fleet",
        num_drivers=10,
        num_deliveries=15,
        seed=123,
        config=OptimizationConfig(solver_time_limit_sec=30),
    )

    # Scenario 3: Larger (stress test)
    run_scenario(
        name="Large Fleet",
        num_drivers=15,
        num_deliveries=25,
        seed=456,
        config=OptimizationConfig(
            solver_time_limit_sec=60,
        ),
    )

    print(f"\n{'=' * 72}")
    print("  Evaluation complete.")
    print(f"{'=' * 72}")


if __name__ == "__main__":
    main()
