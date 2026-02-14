"""
Data model for the FLARE fleet optimization problem.

Defines all data structures used by the solver, constraints, and objective
modules. All distances are in miles, times in minutes, weights in pounds.

Mathematical notation mapping:
    Driver k  ∈ K = {0, ..., N-1}
    Delivery j ∈ J = {0, ..., M-1}
    Node set V = {depot} ∪ J ∪ {return_depot}
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import List, Optional, Dict, Tuple

from geopy.distance import geodesic


# ---------------------------------------------------------------------------
# Emission factors (lb CO₂ per gallon / kWh)
# ---------------------------------------------------------------------------
# EPA: 8.887 kg CO₂ / gallon gasoline ≈ 19.6 lb
# EPA: 10.16 kg CO₂ / gallon diesel ≈ 22.4 lb
# US grid average: ~0.4 kg CO₂ / kWh ≈ 0.88 lb
_CO2_LB_PER_GALLON_PETROL = 19.6
_CO2_LB_PER_GALLON_DIESEL = 22.4
_CO2_LB_PER_KWH = 0.88


def compute_co2_per_mile(
    vehicle_type: str,
    mpg: Optional[float] = None,
    kWh_per_100km: Optional[float] = None,
) -> float:
    """
    Compute CO₂ emissions in pounds per mile for a given vehicle.

    For ICE vehicles:  co2/mile = (1/mpg) × emission_factor_per_gallon
    For electric/bike: co2/mile = (kWh/mile) × grid_emission_factor
    """
    if vehicle_type in ("petrol", "hybrid"):
        if mpg and mpg > 0:
            return (1.0 / mpg) * _CO2_LB_PER_GALLON_PETROL
        return 0.5  # fallback
    if vehicle_type == "diesel":
        if mpg and mpg > 0:
            return (1.0 / mpg) * _CO2_LB_PER_GALLON_DIESEL
        return 0.5
    if vehicle_type in ("electric", "bike"):
        if kWh_per_100km and kWh_per_100km > 0:
            kWh_per_mile = (kWh_per_100km / 100.0) * 1.60934
            return kWh_per_mile * _CO2_LB_PER_KWH
        return 0.05  # very low fallback for electric
    return 0.5  # unknown vehicle type


# ---------------------------------------------------------------------------
# Core data classes
# ---------------------------------------------------------------------------


@dataclass
class Driver:
    """
    Represents driver k with vehicle characteristics and telemetry.

    Attributes:
        id: Unique driver identifier.
        lat, lon: Current GPS position.
        vehicle_type: One of 'petrol', 'diesel', 'hybrid', 'electric', 'bike'.
        capacity_lbs: Maximum cargo weight in pounds.
        mpg: Miles per gallon (ICE vehicles).
        kWh_per_100km: Energy consumption (electric vehicles).
        max_hours: Maximum working hours (in minutes for solver).
        acceptance_prob: Pre-computed acceptance probability for each delivery
                         index (from ML model). Maps delivery_index → prob.
        co2_per_mile: Computed CO₂ emissions per mile (pounds).
        cost_per_mile: Operational cost per mile (USD).
        available: Whether driver is currently available.
        reliability: Reliability score [0, 100].
    """

    id: str
    lat: float
    lon: float
    vehicle_type: str
    capacity_lbs: float
    mpg: Optional[float] = None
    kWh_per_100km: Optional[float] = None
    max_hours_min: int = 480  # 8 hours default, in minutes
    acceptance_probs: Dict[int, float] = field(default_factory=dict)
    co2_per_mile: float = 0.0
    cost_per_mile: float = 0.15  # base operational cost $/mile
    available: bool = True
    reliability: float = 90.0

    def __post_init__(self):
        if self.co2_per_mile == 0.0:
            self.co2_per_mile = compute_co2_per_mile(
                self.vehicle_type, self.mpg, self.kWh_per_100km
            )


@dataclass
class Delivery:
    """
    Represents delivery j with location, demand, and time constraints.

    Attributes:
        id: Unique delivery identifier.
        pickup_lat/lon: Pickup (depot/store) coordinates.
        drop_lat/lon: Drop-off coordinates.
        demand_lbs: Package weight in pounds.
        deadline_min: Latest allowed arrival time from start of planning
                      horizon, in minutes.
        traffic_delay_min: Additional travel time due to traffic (minutes).
        weather_delay_factor: Multiplicative weather penalty [0, 1].
        service_time_min: Time spent at delivery location (minutes).
    """

    id: str
    pickup_lat: float
    pickup_lon: float
    drop_lat: float
    drop_lon: float
    demand_lbs: float
    deadline_min: int = 240  # 4 hours default
    traffic_delay_min: float = 0.0
    weather_delay_factor: float = 0.0
    service_time_min: int = 5  # 5 min service per stop


@dataclass
class OptimizationConfig:
    """
    Configuration for the multi-objective optimizer.

    Weights (α, β, γ, δ) control the relative importance of each objective
    term. All are applied after normalization to [0, 1000] integer range.

    Mathematical reference:
        Z = α·C_total + β·E_total + γ·R_risk + δ·F_variance
    """

    # Objective weights (should sum to 100 for interpretability)
    alpha_cost: int = 40        # Weight for total cost
    beta_emission: int = 25     # Weight for total emissions
    gamma_rejection: int = 20   # Weight for rejection risk
    delta_fairness: int = 30    # Weight for workload fairness

    # Fairness constraint: max deviation from mean workload (in deliveries)
    fairness_epsilon: int = 1

    # Optional emission budget (total lb CO₂, 0 = no budget)
    emission_budget: float = 0.0

    # Scaling multiplier for converting floats → integers (CP-SAT requirement)
    scale_factor: int = 1000

    # Solver time limit in seconds
    solver_time_limit_sec: float = 30.0

    # Average speed for travel time estimation (mph)
    avg_speed_mph: float = 25.0


@dataclass
class SolutionResult:
    """
    Output of the optimizer or baseline solver.

    Attributes:
        routes: Mapping driver_id → ordered list of delivery IDs.
        total_cost: Total operational cost (USD).
        total_emissions: Total CO₂ emissions (pounds).
        total_rejection_risk: Sum of (1 − acceptance_prob) over assignments.
        fairness_index: Jain's fairness index ∈ (0, 1].
        workload_per_driver: Mapping driver_id → number of deliveries.
        solve_time_sec: Wall-clock solve time.
        status: Solver status string.
        all_deliveries_assigned: Whether every delivery was assigned.
        constraint_violations: List of any constraint violations found.
    """

    routes: Dict[str, List[str]] = field(default_factory=dict)
    total_cost: float = 0.0
    total_emissions: float = 0.0
    total_rejection_risk: float = 0.0
    fairness_index: float = 0.0
    workload_per_driver: Dict[str, int] = field(default_factory=dict)
    solve_time_sec: float = 0.0
    status: str = "UNKNOWN"
    all_deliveries_assigned: bool = False
    constraint_violations: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Distance / travel-time matrix builder
# ---------------------------------------------------------------------------


def build_distance_matrix(
    drivers: List[Driver],
    deliveries: List[Delivery],
    config: OptimizationConfig,
) -> Tuple[List[List[int]], List[List[int]]]:
    """
    Build pairwise distance (miles×scale) and travel-time (minutes×scale) matrices.

    Node ordering:
        [0..N-1]     = driver start positions (one "depot" per driver)
        [N..N+M-1]   = delivery drop-off locations
        [N+M..N+2M-1]= delivery pickup locations (used for pickup→dropoff arcs)

    For simplicity in the CP-SAT formulation, we model a simplified graph:
        - Node 0 = virtual depot (centroid of all pickups)
        - Nodes 1..M = deliveries (drop-off locations)

    Distance includes weather penalty: effective_dist = dist × (1 + weather_factor)
    Travel time includes traffic delay: time = (dist / speed) × 60 + traffic_delay

    Returns:
        (distance_matrix, time_matrix) — both scaled to integers.
    """
    num_deliveries = len(deliveries)
    num_drivers = len(drivers)
    # Total nodes: 1 depot + M deliveries
    n = 1 + num_deliveries
    scale = config.scale_factor

    # Depot location = first delivery's pickup (all share same depot in sample data)
    if deliveries:
        depot_lat = deliveries[0].pickup_lat
        depot_lon = deliveries[0].pickup_lon
    else:
        depot_lat, depot_lon = 0.0, 0.0

    # Collect node coordinates: [depot, delivery1_drop, delivery2_drop, ...]
    nodes = [(depot_lat, depot_lon)]
    for d in deliveries:
        nodes.append((d.drop_lat, d.drop_lon))

    # Weather factors per delivery (index 0 = depot has factor 0)
    weather_factors = [0.0]
    traffic_delays = [0.0]
    for d in deliveries:
        weather_factors.append(d.weather_delay_factor)
        traffic_delays.append(d.traffic_delay_min)

    dist_matrix = [[0] * n for _ in range(n)]
    time_matrix = [[0] * n for _ in range(n)]

    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            raw_dist = geodesic(nodes[i], nodes[j]).miles
            # Apply weather penalty to the destination node
            weather_mult = 1.0 + weather_factors[j]
            effective_dist = raw_dist * weather_mult

            # Travel time in minutes
            if config.avg_speed_mph > 0:
                travel_time = (raw_dist / config.avg_speed_mph) * 60.0
            else:
                travel_time = 0.0
            # Add traffic delay at destination
            effective_time = travel_time + traffic_delays[j]

            dist_matrix[i][j] = int(effective_dist * scale)
            time_matrix[i][j] = int(effective_time * scale)

    return dist_matrix, time_matrix


def compute_driver_delivery_distances(
    drivers: List[Driver],
    deliveries: List[Delivery],
    config: OptimizationConfig,
) -> List[List[int]]:
    """
    Compute distance from each driver's current position to each delivery's
    pickup location. Used for driver-specific depot-to-first-delivery cost.

    Returns:
        driver_to_delivery[k][j] = scaled distance from driver k to delivery j's pickup.
    """
    scale = config.scale_factor
    result = []
    for driver in drivers:
        row = []
        for delivery in deliveries:
            dist = geodesic(
                (driver.lat, driver.lon),
                (delivery.pickup_lat, delivery.pickup_lon),
            ).miles
            row.append(int(dist * scale))
        result.append(row)
    return result


# ---------------------------------------------------------------------------
# Fleet problem container
# ---------------------------------------------------------------------------


@dataclass
class FleetProblem:
    """
    Complete problem instance for the fleet optimizer.

    Aggregates all inputs needed by the solver:
    - drivers and deliveries
    - precomputed distance/time matrices
    - configuration (weights, constraints, limits)
    """

    drivers: List[Driver]
    deliveries: List[Delivery]
    config: OptimizationConfig = field(default_factory=OptimizationConfig)
    dist_matrix: List[List[int]] = field(default_factory=list)
    time_matrix: List[List[int]] = field(default_factory=list)
    driver_to_delivery: List[List[int]] = field(default_factory=list)

    def build_matrices(self):
        """Precompute distance and time matrices from raw coordinates."""
        self.dist_matrix, self.time_matrix = build_distance_matrix(
            self.drivers, self.deliveries, self.config
        )
        self.driver_to_delivery = compute_driver_delivery_distances(
            self.drivers, self.deliveries, self.config
        )

    @property
    def num_drivers(self) -> int:
        return len(self.drivers)

    @property
    def num_deliveries(self) -> int:
        return len(self.deliveries)

    def validate(self) -> List[str]:
        """Check problem instance for obvious issues."""
        errors = []
        if not self.drivers:
            errors.append("No drivers provided")
        if not self.deliveries:
            errors.append("No deliveries provided")
        avail = [d for d in self.drivers if d.available]
        if not avail:
            errors.append("No available drivers")
        total_capacity = sum(d.capacity_lbs for d in avail)
        total_demand = sum(d.demand_lbs for d in self.deliveries)
        if total_demand > total_capacity:
            errors.append(
                f"Total demand ({total_demand} lbs) exceeds total fleet "
                f"capacity ({total_capacity} lbs)"
            )
        return errors


def jains_fairness_index(workloads: List[int]) -> float:
    """
    Compute Jain's fairness index for a set of workloads.

        J(x₁,...,xₙ) = (Σ xᵢ)² / (n · Σ xᵢ²)

    Returns value in (0, 1]. Perfect fairness = 1.0.
    """
    if not workloads:
        return 1.0
    n = len(workloads)
    s = sum(workloads)
    sq = sum(x * x for x in workloads)
    if sq == 0:
        return 1.0
    return (s * s) / (n * sq)
