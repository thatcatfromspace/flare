"""
Constraint builder for the FLARE fleet optimizer.

Adds all formal constraints to the CP-SAT model. Each function corresponds
to one constraint class from the mathematical formulation.

Constraint summary:
    1. Assignment     — each delivery assigned exactly once
    2. Flow conserv.  — VRP continuity at each delivery node
    3. Capacity       — cumulative load ≤ vehicle capacity
    4. Time windows   — arrival ≤ deadline
    5. Working hours  — total route time ≤ max_hours
    6. Subtour elim.  — MTZ ordering variables
    7. Driver activ.  — link arc vars to driver activation
    8. Emission budget — optional global emission cap
    9. Fairness bound — |workload_k − W̄| ≤ ε
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Dict, List, Tuple

from ortools.sat.python import cp_model

if TYPE_CHECKING:
    from optimizer.data_model import FleetProblem


def add_assignment_constraints(
    model: cp_model.CpModel,
    assign: Dict[Tuple[int, int], cp_model.IntVar],
    problem: "FleetProblem",
    active_drivers: List[int],
) -> None:
    """
    Constraint 1: Each delivery j must be assigned to exactly one driver k.

        Σ_k assign(j, k) = 1   ∀ j ∈ J
    """
    n = problem.num_deliveries
    num_active = len(active_drivers)

    for j in range(n):
        model.Add(
            sum(assign[(j, k_idx)] for k_idx in range(num_active)) == 1
        )


def add_flow_conservation(
    model: cp_model.CpModel,
    x: Dict[Tuple[int, int, int], cp_model.IntVar],
    assign: Dict[Tuple[int, int], cp_model.IntVar],
    problem: "FleetProblem",
    active_drivers: List[int],
) -> None:
    """
    Constraint 2 & 3 combined: Flow conservation and assignment linking.

    If driver k is assigned delivery j (assign(j,k)=1), then exactly one arc
    enters j and one arc leaves j (or it's the last delivery returning to depot).

        Σ_i x(i,j,k) = assign(j,k)   ∀ j, k  (inflow = assignment)
        Σ_l x(j,l,k) ≤ assign(j,k)   ∀ j, k  (outflow ≤ assignment, last node has 0)

    Additionally, depot outflow = 1 if driver has any delivery:
        Σ_j x(-1,j,k) = y_k
    """
    n = problem.num_deliveries
    num_active = len(active_drivers)

    for k_idx in range(num_active):
        for j in range(n):
            # Inflow to j from any other delivery or depot
            inflow_terms = []
            # From depot
            if (-1, j, k_idx) in x:
                inflow_terms.append(x[(-1, j, k_idx)])
            # From other deliveries
            for i in range(n):
                if i != j and (i, j, k_idx) in x:
                    inflow_terms.append(x[(i, j, k_idx)])

            if inflow_terms:
                model.Add(sum(inflow_terms) == assign[(j, k_idx)])

            # Outflow from j to any other delivery
            outflow_terms = []
            for l in range(n):
                if l != j and (j, l, k_idx) in x:
                    outflow_terms.append(x[(j, l, k_idx)])

            if outflow_terms:
                # Outflow ≤ assign (last delivery has 0 outflow)
                model.Add(sum(outflow_terms) <= assign[(j, k_idx)])


def add_capacity_constraints(
    model: cp_model.CpModel,
    assign: Dict[Tuple[int, int], cp_model.IntVar],
    problem: "FleetProblem",
    active_drivers: List[int],
) -> None:
    """
    Constraint 3: Total demand assigned to driver k ≤ capacity_k.

        Σ_j demand_j · assign(j, k) ≤ capacity_k   ∀ k ∈ K
    """
    n = problem.num_deliveries
    num_active = len(active_drivers)

    for k_idx, k in enumerate(active_drivers):
        driver = problem.drivers[k]
        demand_terms = []
        for j in range(n):
            demand_lbs = int(problem.deliveries[j].demand_lbs)
            demand_terms.append(demand_lbs * assign[(j, k_idx)])

        model.Add(sum(demand_terms) <= int(driver.capacity_lbs))


def add_time_window_constraints(
    model: cp_model.CpModel,
    x: Dict[Tuple[int, int, int], cp_model.IntVar],
    assign: Dict[Tuple[int, int], cp_model.IntVar],
    arrival: Dict[Tuple[int, int], cp_model.IntVar],
    problem: "FleetProblem",
    active_drivers: List[int],
    driver_start_cost: List[List[int]],
) -> None:
    """
    Constraint 4: Arrival time at delivery j by driver k ≤ deadline_j.

    We track arrival times using big-M linearization:
        arrival(j,k) ≥ arrival(i,k) + service_time_i + travel_time(i,j) − M·(1 − x(i,j,k))

    And enforce:
        arrival(j,k) ≤ deadline_j · scale   (when assign(j,k) = 1)

    The arrival from depot:
        arrival(j,k) ≥ driver_travel_time(k,j) − M·(1 − x(-1,j,k))
    """
    scale = problem.config.scale_factor
    n = problem.num_deliveries
    num_active = len(active_drivers)
    BIG_M = 10**7  # sufficiently large constant

    for k_idx in range(num_active):
        for j in range(n):
            deadline = problem.deliveries[j].deadline_min * scale
            # Arrival ≤ deadline when assigned
            model.Add(
                arrival[(j, k_idx)] <= deadline
            ).OnlyEnforceIf(assign[(j, k_idx)])

            # Arrival from depot
            if (-1, j, k_idx) in x:
                # Travel time from driver to delivery pickup + pickup to dropoff
                depot_time = driver_start_cost[k_idx][j]  # driver→pickup dist
                pickup_to_drop = problem.time_matrix[0][j + 1]  # depot→delivery time
                total_start_time = depot_time + pickup_to_drop

                model.Add(
                    arrival[(j, k_idx)] >= total_start_time - BIG_M * (1 - x[(-1, j, k_idx)])
                )

            # Arrival from another delivery i
            for i in range(n):
                if i == j:
                    continue
                if (i, j, k_idx) not in x:
                    continue
                service = problem.deliveries[i].service_time_min * scale
                travel = problem.time_matrix[i + 1][j + 1]
                model.Add(
                    arrival[(j, k_idx)] >= arrival[(i, k_idx)] + service + travel
                    - BIG_M * (1 - x[(i, j, k_idx)])
                )


def add_working_hour_constraints(
    model: cp_model.CpModel,
    assign: Dict[Tuple[int, int], cp_model.IntVar],
    arrival: Dict[Tuple[int, int], cp_model.IntVar],
    problem: "FleetProblem",
    active_drivers: List[int],
) -> None:
    """
    Constraint 5: Total route time for driver k ≤ max_hours_k.

    We approximate route time as the maximum arrival time among all assigned
    deliveries plus their service time:

        max_j { arrival(j,k) + service_j · assign(j,k) } ≤ max_hours_k · scale
    """
    scale = problem.config.scale_factor
    n = problem.num_deliveries

    for k_idx, k in enumerate(active_drivers):
        driver = problem.drivers[k]
        max_time = driver.max_hours_min * scale

        for j in range(n):
            service = problem.deliveries[j].service_time_min * scale
            # If assigned, arrival + service must be within hours
            model.Add(
                arrival[(j, k_idx)] + service <= max_time
            ).OnlyEnforceIf(assign[(j, k_idx)])


def add_subtour_elimination(
    model: cp_model.CpModel,
    x: Dict[Tuple[int, int, int], cp_model.IntVar],
    assign: Dict[Tuple[int, int], cp_model.IntVar],
    order: Dict[Tuple[int, int], cp_model.IntVar],
    problem: "FleetProblem",
    active_drivers: List[int],
) -> None:
    """
    Constraint 6: MTZ subtour elimination.

    For each driver k and arc (i → j):
        order(j,k) ≥ order(i,k) + 1 − M·(1 − x(i,j,k))

    Where order(j,k) is the position of delivery j in driver k's route.
    This prevents cycles that don't include the depot.
    """
    n = problem.num_deliveries
    num_active = len(active_drivers)
    BIG_M = n + 1

    for k_idx in range(num_active):
        for i in range(n):
            for j in range(n):
                if i == j:
                    continue
                if (i, j, k_idx) not in x:
                    continue
                model.Add(
                    order[(j, k_idx)] >= order[(i, k_idx)] + 1 - BIG_M * (1 - x[(i, j, k_idx)])
                )

        # Order is only meaningful when assigned
        for j in range(n):
            model.Add(order[(j, k_idx)] >= 1).OnlyEnforceIf(assign[(j, k_idx)])
            model.Add(order[(j, k_idx)] == 0).OnlyEnforceIf(assign[(j, k_idx)].Not())


def add_driver_activation(
    model: cp_model.CpModel,
    assign: Dict[Tuple[int, int], cp_model.IntVar],
    y: Dict[int, cp_model.IntVar],
    problem: "FleetProblem",
    active_drivers: List[int],
) -> None:
    """
    Constraint 7: Link assignment variables to driver activation.

        assign(j, k) ≤ y_k   ∀ j, k

    If y_k = 0, driver k cannot serve any delivery.
    Also: y_k ≤ Σ_j assign(j,k) is NOT enforced (driver can be activated
    but have 0 deliveries — handled by the objective naturally).
    """
    n = problem.num_deliveries
    num_active = len(active_drivers)

    for k_idx in range(num_active):
        for j in range(n):
            model.Add(assign[(j, k_idx)] <= y[k_idx])


def add_emission_budget(
    model: cp_model.CpModel,
    e_total: cp_model.IntVar,
    problem: "FleetProblem",
) -> None:
    """
    Constraint 8 (optional): Global emission cap.

        E_total ≤ E_budget × scale

    Only added if emission_budget > 0 in config.
    """
    if problem.config.emission_budget > 0:
        budget_scaled = int(
            problem.config.emission_budget * problem.config.scale_factor
        )
        model.Add(e_total <= budget_scaled)


def add_fairness_bounds(
    model: cp_model.CpModel,
    assign: Dict[Tuple[int, int], cp_model.IntVar],
    problem: "FleetProblem",
    active_drivers: List[int],
) -> None:
    """
    Constraint 9: Hard fairness bounds on workload.

        |workload_k − ⌊W̄⌋| ≤ ε   ∀ k

    Where W̄ = M / |K_active| and ε = config.fairness_epsilon.

    This is a hard constraint complementing the soft fairness penalty
    in the objective function.
    """
    n = problem.num_deliveries
    num_active = len(active_drivers)
    eps = problem.config.fairness_epsilon

    mean_floor = n // num_active
    lower = max(0, mean_floor - eps)
    upper = mean_floor + eps + (1 if n % num_active else 0)

    # Critical: if there are enough deliveries for all drivers,
    # guarantee every available driver receives at least 1 delivery.
    # This prevents the optimizer from concentrating work on a subset.
    if n >= num_active:
        lower = max(1, lower)

    for k_idx in range(num_active):
        workload = sum(assign[(j, k_idx)] for j in range(n))
        model.Add(workload >= lower)
        model.Add(workload <= upper)
