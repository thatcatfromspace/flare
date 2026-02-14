"""
Objective function builder for the FLARE fleet optimizer.

Constructs the multi-objective cost function for the CP-SAT model using
weighted-sum scalarization. All values are scaled to integers.

Mathematical formulation:
    Minimize Z = α·C_total + β·E_total + γ·R_risk + δ·F_variance

    C_total = Σ_k Σ_(i,j) cost(i,j,k) · x_{i,j,k}
    E_total = Σ_k Σ_(i,j) co2_per_mile(k) · dist(i,j) · x_{i,j,k}
    R_risk  = Σ_k Σ_j (1 − accept_prob(j,k)) · x_assign(j,k)
    F_var   = Σ_k max(0, workload_k − W̄ − ε) + max(0, W̄ − ε − workload_k)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Dict, List, Tuple

from ortools.sat.python import cp_model

if TYPE_CHECKING:
    from optimizer.data_model import FleetProblem


def add_cost_objective(
    model: cp_model.CpModel,
    x: Dict[Tuple[int, int, int], cp_model.IntVar],
    problem: "FleetProblem",
    active_drivers: List[int],
    driver_start_cost: List[List[int]],
) -> cp_model.IntVar:
    """
    Build C_total: total operational cost of all assignments.

    C_total = Σ_k [ start_cost(k, first_delivery)
              + Σ_(i,j) dist(i,j) · cost_per_mile(k) · x_{i,j,k} ]

    The cost_per_mile is vehicle-specific and pre-scaled.

    Returns:
        CP-SAT IntVar representing total cost (scaled).
    """
    scale = problem.config.scale_factor
    n = problem.num_deliveries
    terms = []

    for k_idx, k in enumerate(active_drivers):
        driver = problem.drivers[k]
        # cost_per_mile scaled to integer
        cpm = int(driver.cost_per_mile * scale)

        # Cost of arcs between deliveries (nodes 1..M in dist_matrix)
        for i in range(n):
            for j in range(n):
                if i == j:
                    continue
                node_i = i + 1  # +1 because node 0 = depot
                node_j = j + 1
                arc_dist = problem.dist_matrix[node_i][node_j]
                # cost = dist × cost_per_mile / scale (both already scaled)
                arc_cost = (arc_dist * cpm) // scale
                if arc_cost > 0:
                    terms.append(arc_cost * x[(i, j, k_idx)])

        # Cost from driver start to each delivery (depot arc)
        for j in range(n):
            start_dist = driver_start_cost[k_idx][j]
            arc_cost = (start_dist * cpm) // scale
            if arc_cost > 0:
                # x from depot: use depot arc variable if exists
                if (-1, j, k_idx) in x:
                    terms.append(arc_cost * x[(-1, j, k_idx)])

    c_total = model.NewIntVar(0, 10**9, "c_total")
    if terms:
        model.Add(c_total == sum(terms))
    else:
        model.Add(c_total == 0)
    return c_total


def add_emission_objective(
    model: cp_model.CpModel,
    x: Dict[Tuple[int, int, int], cp_model.IntVar],
    problem: "FleetProblem",
    active_drivers: List[int],
    driver_start_cost: List[List[int]],
) -> cp_model.IntVar:
    """
    Build E_total: total CO₂ emissions across all routes.

    E_total = Σ_k co2_per_mile(k) · Σ_(i,j) dist(i,j) · x_{i,j,k}

    Returns:
        CP-SAT IntVar representing total emissions (scaled).
    """
    scale = problem.config.scale_factor
    n = problem.num_deliveries
    terms = []

    for k_idx, k in enumerate(active_drivers):
        driver = problem.drivers[k]
        co2 = int(driver.co2_per_mile * scale)

        for i in range(n):
            for j in range(n):
                if i == j:
                    continue
                node_i = i + 1
                node_j = j + 1
                arc_dist = problem.dist_matrix[node_i][node_j]
                emission = (arc_dist * co2) // scale
                if emission > 0:
                    terms.append(emission * x[(i, j, k_idx)])

        # Depot → first delivery emissions
        for j in range(n):
            start_dist = driver_start_cost[k_idx][j]
            emission = (start_dist * co2) // scale
            if emission > 0:
                if (-1, j, k_idx) in x:
                    terms.append(emission * x[(-1, j, k_idx)])

    e_total = model.NewIntVar(0, 10**9, "e_total")
    if terms:
        model.Add(e_total == sum(terms))
    else:
        model.Add(e_total == 0)
    return e_total


def add_rejection_risk_objective(
    model: cp_model.CpModel,
    assign: Dict[Tuple[int, int], cp_model.IntVar],
    problem: "FleetProblem",
    active_drivers: List[int],
) -> cp_model.IntVar:
    """
    Build R_risk: total expected rejection risk.

    R_risk = Σ_k Σ_j (1 − accept_prob(j, k)) · assign(j, k)

    accept_prob comes from the pre-computed ML model predictions stored
    in driver.acceptance_probs. If not available, uses a default based
    on driver reliability.

    Returns:
        CP-SAT IntVar representing total rejection risk (scaled).
    """
    scale = problem.config.scale_factor
    n = problem.num_deliveries
    terms = []

    for k_idx, k in enumerate(active_drivers):
        driver = problem.drivers[k]
        for j in range(n):
            # Get acceptance probability for delivery j
            accept_p = driver.acceptance_probs.get(
                j, driver.reliability / 100.0
            )
            rejection = 1.0 - accept_p
            rejection_scaled = int(rejection * scale)
            if rejection_scaled > 0:
                terms.append(rejection_scaled * assign[(j, k_idx)])

    r_risk = model.NewIntVar(0, 10**9, "r_risk")
    if terms:
        model.Add(r_risk == sum(terms))
    else:
        model.Add(r_risk == 0)
    return r_risk


def add_fairness_objective(
    model: cp_model.CpModel,
    assign: Dict[Tuple[int, int], cp_model.IntVar],
    problem: "FleetProblem",
    active_drivers: List[int],
) -> cp_model.IntVar:
    """
    Build F_variance: linearized workload fairness penalty.

    We define workload_k = Σ_j assign(j, k).
    Let W̄ = M / |K_active| (mean workload, may be fractional — we use bounds).

    F_variance is the sum of absolute deviations from the mean:
        F_var = Σ_k |workload_k − W̄|

    Linearized via:  for each k, introduce slack_k ≥ 0 such that:
        slack_k ≥ workload_k − ceil(W̄)
        slack_k ≥ floor(W̄) - workload_k
        F_var = Σ_k slack_k

    This penalizes any driver with workload deviating from the mean.

    Returns:
        CP-SAT IntVar representing fairness penalty (scaled ×100 for precision).
    """
    n = problem.num_deliveries
    num_active = len(active_drivers)
    scale = 100  # fairness scaling

    # Mean workload bounds
    mean_floor = n // num_active
    mean_ceil = mean_floor + (1 if n % num_active else 0)

    workloads = []
    slacks = []

    for k_idx in range(num_active):
        wk = model.NewIntVar(0, n, f"workload_{k_idx}")
        model.Add(wk == sum(assign[(j, k_idx)] for j in range(n)))
        workloads.append(wk)

        # |wk - mean| linearization via absolute value
        slack = model.NewIntVar(0, n * scale, f"fairness_slack_{k_idx}")
        diff_pos = model.NewIntVar(0, n, f"diff_pos_{k_idx}")
        diff_neg = model.NewIntVar(0, n, f"diff_neg_{k_idx}")

        # wk = mean_floor + diff_pos - diff_neg
        model.Add(wk == mean_floor + diff_pos - diff_neg)
        # slack = (diff_pos + diff_neg) × scale
        model.Add(slack == (diff_pos + diff_neg) * scale)

        slacks.append(slack)

    f_var = model.NewIntVar(0, n * num_active * scale, "f_variance")
    model.Add(f_var == sum(slacks))
    return f_var


def build_composite_objective(
    model: cp_model.CpModel,
    c_total: cp_model.IntVar,
    e_total: cp_model.IntVar,
    r_risk: cp_model.IntVar,
    f_var: cp_model.IntVar,
    config,
) -> None:
    """
    Build the weighted composite objective:

        Minimize Z = α·C_total + β·E_total + γ·R_risk + δ·F_variance

    All terms are already scaled to integer ranges. The weights further
    differentiate priorities.
    """
    model.Minimize(
        config.alpha_cost * c_total
        + config.beta_emission * e_total
        + config.gamma_rejection * r_risk
        + config.delta_fairness * f_var
    )
