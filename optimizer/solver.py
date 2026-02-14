"""
Fleet optimizer — CP-SAT solver orchestration for the FLARE engine.

Creates the CP-SAT model, decision variables, invokes constraint and objective
builders, runs the solver, and extracts the solution.

This is the main solver entry point:
    optimizer = FleetOptimizer()
    result = optimizer.solve(problem)
"""

from __future__ import annotations

import time
from typing import Dict, List, Tuple

from ortools.sat.python import cp_model

from optimizer.data_model import (
    FleetProblem,
    SolutionResult,
    jains_fairness_index,
)
from optimizer.objective import (
    add_cost_objective,
    add_emission_objective,
    add_rejection_risk_objective,
    add_fairness_objective,
    build_composite_objective,
)
from optimizer.constraints import (
    add_assignment_constraints,
    add_flow_conservation,
    add_capacity_constraints,
    add_time_window_constraints,
    add_working_hour_constraints,
    add_subtour_elimination,
    add_driver_activation,
    add_emission_budget,
    add_fairness_bounds,
)


_STATUS_MAP = {
    cp_model.OPTIMAL: "OPTIMAL",
    cp_model.FEASIBLE: "FEASIBLE",
    cp_model.INFEASIBLE: "INFEASIBLE",
    cp_model.MODEL_INVALID: "MODEL_INVALID",
    cp_model.UNKNOWN: "UNKNOWN",
}


class FleetOptimizer:
    """
    Multi-objective fleet optimization solver using OR-Tools CP-SAT.

    Solves the formal VRP variant:
        Minimize  α·C + β·E + γ·R + δ·F
        Subject to constraints 1-9 (see constraints.py)

    Usage:
        problem = FleetProblem(drivers=..., deliveries=..., config=...)
        problem.build_matrices()
        optimizer = FleetOptimizer()
        result = optimizer.solve(problem)
    """

    def solve(self, problem: FleetProblem) -> SolutionResult:
        """
        Solve the fleet optimization problem.

        Args:
            problem: Fully constructed FleetProblem with matrices built.

        Returns:
            SolutionResult with routes, metrics, and solver status.
        """
        start_time = time.time()

        # Validate inputs
        errors = problem.validate()
        if errors:
            return SolutionResult(
                status="INVALID",
                constraint_violations=errors,
                solve_time_sec=time.time() - start_time,
            )

        # Build matrices if not done
        if not problem.dist_matrix:
            problem.build_matrices()

        # Filter to available drivers
        active_drivers = [
            i for i, d in enumerate(problem.drivers) if d.available
        ]
        if not active_drivers:
            return SolutionResult(
                status="INFEASIBLE",
                constraint_violations=["No available drivers"],
                solve_time_sec=time.time() - start_time,
            )

        n = problem.num_deliveries
        num_active = len(active_drivers)
        scale = problem.config.scale_factor

        # === Create CP-SAT model ===
        model = cp_model.CpModel()

        # --- Decision Variables ---

        # assign(j, k_idx) ∈ {0,1}: delivery j assigned to active driver k_idx
        assign: Dict[Tuple[int, int], cp_model.IntVar] = {}
        for j in range(n):
            for k_idx in range(num_active):
                assign[(j, k_idx)] = model.NewBoolVar(f"assign_{j}_{k_idx}")

        # x(i, j, k_idx) ∈ {0,1}: driver k_idx traverses arc i→j
        # i=-1 represents depot (driver start); i,j ∈ {0..n-1} represent deliveries
        x: Dict[Tuple[int, int, int], cp_model.IntVar] = {}
        for k_idx in range(num_active):
            # Depot → delivery arcs
            for j in range(n):
                x[(-1, j, k_idx)] = model.NewBoolVar(f"x_depot_{j}_{k_idx}")
            # Delivery → delivery arcs
            for i in range(n):
                for j in range(n):
                    if i != j:
                        x[(i, j, k_idx)] = model.NewBoolVar(
                            f"x_{i}_{j}_{k_idx}"
                        )

        # y(k_idx) ∈ {0,1}: driver activation
        y: Dict[int, cp_model.IntVar] = {}
        for k_idx in range(num_active):
            y[k_idx] = model.NewBoolVar(f"y_{k_idx}")

        # order(j, k_idx): visit position for MTZ subtour elimination
        order: Dict[Tuple[int, int], cp_model.IntVar] = {}
        for j in range(n):
            for k_idx in range(num_active):
                order[(j, k_idx)] = model.NewIntVar(0, n, f"order_{j}_{k_idx}")

        # arrival(j, k_idx): arrival time at delivery j by driver k_idx
        max_time = max(d.max_hours_min for d in problem.drivers) * scale
        arrival: Dict[Tuple[int, int], cp_model.IntVar] = {}
        for j in range(n):
            for k_idx in range(num_active):
                arrival[(j, k_idx)] = model.NewIntVar(
                    0, max_time, f"arrival_{j}_{k_idx}"
                )

        # --- Constraints ---

        # 1. Assignment: each delivery exactly once
        add_assignment_constraints(model, assign, problem, active_drivers)

        # 2. Flow conservation
        add_flow_conservation(model, x, assign, problem, active_drivers)

        # 3. Capacity
        add_capacity_constraints(model, assign, problem, active_drivers)

        # 4. Time windows
        add_time_window_constraints(
            model, x, assign, arrival, problem, active_drivers,
            problem.driver_to_delivery,
        )

        # 5. Working hours
        add_working_hour_constraints(
            model, assign, arrival, problem, active_drivers
        )

        # 6. Subtour elimination (MTZ)
        add_subtour_elimination(model, x, assign, order, problem, active_drivers)

        # 7. Driver activation linkage
        add_driver_activation(model, assign, y, problem, active_drivers)

        # 9. Fairness bounds (hard constraint)
        add_fairness_bounds(model, assign, problem, active_drivers)

        # --- Objective ---

        c_total = add_cost_objective(
            model, x, problem, active_drivers, problem.driver_to_delivery
        )
        e_total = add_emission_objective(
            model, x, problem, active_drivers, problem.driver_to_delivery
        )
        r_risk = add_rejection_risk_objective(
            model, assign, problem, active_drivers
        )
        f_var = add_fairness_objective(
            model, assign, problem, active_drivers
        )

        # 8. Emission budget (optional, enforced on e_total)
        add_emission_budget(model, e_total, problem)

        # Composite weighted objective
        build_composite_objective(
            model, c_total, e_total, r_risk, f_var, problem.config
        )

        # --- Solve ---
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = problem.config.solver_time_limit_sec
        solver.parameters.num_search_workers = 4
        solver.parameters.log_search_progress = False

        status = solver.Solve(model)
        solve_time = time.time() - start_time

        status_str = _STATUS_MAP.get(status, "UNKNOWN")

        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return SolutionResult(
                status=status_str,
                solve_time_sec=solve_time,
                constraint_violations=[f"Solver returned status: {status_str}"],
            )

        # --- Extract Solution ---
        return self._extract_solution(
            solver, assign, x, c_total, e_total, r_risk,
            problem, active_drivers, solve_time, status_str, scale,
        )

    def _extract_solution(
        self,
        solver: cp_model.CpSolver,
        assign: Dict[Tuple[int, int], cp_model.IntVar],
        x: Dict[Tuple[int, int, int], cp_model.IntVar],
        c_total: cp_model.IntVar,
        e_total: cp_model.IntVar,
        r_risk: cp_model.IntVar,
        problem: FleetProblem,
        active_drivers: List[int],
        solve_time: float,
        status_str: str,
        scale: int,
    ) -> SolutionResult:
        """Extract routes and metrics from a solver solution."""
        n = problem.num_deliveries
        num_active = len(active_drivers)

        routes: Dict[str, List[str]] = {}
        workload: Dict[str, int] = {}

        for k_idx, k in enumerate(active_drivers):
            driver = problem.drivers[k]
            driver_deliveries = []

            for j in range(n):
                if solver.Value(assign[(j, k_idx)]) == 1:
                    driver_deliveries.append(j)

            if not driver_deliveries:
                continue

            # Order deliveries by reconstructing the route
            ordered = self._reconstruct_route(
                solver, x, driver_deliveries, k_idx, n
            )
            routes[driver.id] = [
                problem.deliveries[j].id for j in ordered
            ]
            workload[driver.id] = len(ordered)

        # Compute metrics
        total_cost = solver.Value(c_total) / scale
        total_emissions = solver.Value(e_total) / scale
        total_rejection = solver.Value(r_risk) / scale

        # Now that fairness bounds guarantee every available driver gets
        # at least 1 delivery, include ALL available drivers in Jain's index
        # for a true fairness measure.
        for k_idx, k in enumerate(active_drivers):
            driver_id = problem.drivers[k].id
            if driver_id not in workload:
                workload[driver_id] = 0

        fairness = jains_fairness_index(list(workload.values()))

        # Validate solution
        violations = self._validate_solution(
            routes, workload, problem, active_drivers
        )

        return SolutionResult(
            routes=routes,
            total_cost=round(total_cost, 4),
            total_emissions=round(total_emissions, 4),
            total_rejection_risk=round(total_rejection, 4),
            fairness_index=round(fairness, 4),
            workload_per_driver=workload,
            solve_time_sec=round(solve_time, 4),
            status=status_str,
            all_deliveries_assigned=len(
                [d for r in routes.values() for d in r]
            ) == n,
            constraint_violations=violations,
        )

    def _reconstruct_route(
        self,
        solver: cp_model.CpSolver,
        x: Dict[Tuple[int, int, int], cp_model.IntVar],
        deliveries: List[int],
        k_idx: int,
        n: int,
    ) -> List[int]:
        """
        Reconstruct the ordered route for a driver from arc variables.

        Follows the chain: depot → first → second → ... → last.
        """
        if len(deliveries) <= 1:
            return deliveries

        # Find first delivery (from depot)
        first = None
        for j in deliveries:
            if (-1, j, k_idx) in x and solver.Value(x[(-1, j, k_idx)]) == 1:
                first = j
                break

        if first is None:
            # Fallback: return in arbitrary order
            return deliveries

        # Follow the chain
        ordered = [first]
        remaining = set(deliveries) - {first}
        current = first

        while remaining:
            found_next = False
            for j in remaining:
                if (current, j, k_idx) in x and solver.Value(x[(current, j, k_idx)]) == 1:
                    ordered.append(j)
                    remaining.remove(j)
                    current = j
                    found_next = True
                    break
            if not found_next:
                # Append remaining in arbitrary order (shouldn't happen normally)
                ordered.extend(remaining)
                break

        return ordered

    def _validate_solution(
        self,
        routes: Dict[str, List[str]],
        workload: Dict[str, int],
        problem: FleetProblem,
        active_drivers: List[int],
    ) -> List[str]:
        """Post-solve validation of constraint satisfaction."""
        violations = []

        # Check all deliveries assigned
        all_assigned = set()
        for driver_id, delivery_ids in routes.items():
            for d_id in delivery_ids:
                if d_id in all_assigned:
                    violations.append(f"Delivery {d_id} assigned multiple times")
                all_assigned.add(d_id)

        all_delivery_ids = {d.id for d in problem.deliveries}
        missing = all_delivery_ids - all_assigned
        if missing:
            violations.append(f"Unassigned deliveries: {missing}")

        # Check capacity
        delivery_map = {d.id: d for d in problem.deliveries}
        driver_map = {problem.drivers[k].id: problem.drivers[k] for k in active_drivers}
        for driver_id, delivery_ids in routes.items():
            total_load = sum(
                delivery_map[d_id].demand_lbs
                for d_id in delivery_ids
                if d_id in delivery_map
            )
            if driver_id in driver_map:
                cap = driver_map[driver_id].capacity_lbs
                if total_load > cap:
                    violations.append(
                        f"Driver {driver_id}: load {total_load} > capacity {cap}"
                    )

        return violations
