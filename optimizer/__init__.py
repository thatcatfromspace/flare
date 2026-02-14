"""
FLARE Optimizer — Multi-objective, constraint-aware fleet optimization engine.

Replaces heuristic scoring with a formally modeled CP-SAT optimization problem.
Uses Google OR-Tools CP-SAT solver for mathematically rigorous fleet routing.

Public API:
    FleetOptimizer  — main solver class
    GreedyBaseline  — greedy nearest-neighbor baseline for comparison
    FleetProblem    — problem container (drivers, deliveries, config)
    SolutionResult  — solver output (routes, metrics)
"""

from optimizer.data_model import (
    Driver,
    Delivery,
    OptimizationConfig,
    FleetProblem,
    SolutionResult,
)
from optimizer.solver import FleetOptimizer
from optimizer.baseline import GreedyBaseline

__all__ = [
    "Driver",
    "Delivery",
    "OptimizationConfig",
    "FleetProblem",
    "SolutionResult",
    "FleetOptimizer",
    "GreedyBaseline",
]
