"""
Visualization module for the FLARE fleet optimizer.

Generates route maps and comparison charts using Matplotlib.
Outputs PNG files to the specified directory.
"""

from __future__ import annotations

import os
from typing import List, Dict, Tuple
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.colors as mcolors
import numpy as np

from optimizer.data_model import FleetProblem, SolutionResult, Driver, Delivery


def plot_routes(
    problem: FleetProblem,
    result: SolutionResult,
    title: str,
    filename: str,
) -> None:
    """
    Plot the routes for a given solution on a 2D map.

    - Drivers starting positions: Squares
    - Deliveries (Pickup): Triangles
    - Deliveries (Dropoff): Circles
    - Routes: Lines connecting points
    """
    plt.figure(figsize=(12, 10))
    
    # Define a color map for drivers
    colors = list(mcolors.TABLEAU_COLORS.values())
    
    # Plot all locations first to set bounds
    all_lats = [d.lat for d in problem.drivers]
    all_lons = [d.lon for d in problem.drivers]
    for d in problem.deliveries:
        all_lats.extend([d.pickup_lat, d.drop_lat])
        all_lons.extend([d.pickup_lon, d.drop_lon])
    
    # Add some padding
    lat_min, lat_max = min(all_lats), max(all_lats)
    lon_min, lon_max = min(all_lons), max(all_lons)
    pad = 0.002
    plt.xlim(lon_min - pad, lon_max + pad)
    plt.ylim(lat_min - pad, lat_max + pad)

    # Plot Depot/Pickup locations (simplified assumption: many pickups are at stores)
    # We'll plot unique pickup locations
    pickup_locs = set((d.pickup_lat, d.pickup_lon) for d in problem.deliveries)
    for plat, plon in pickup_locs:
        plt.scatter(plon, plat, marker='^', color='black', s=100, label='Pickup' if 'Pickup' not in plt.gca().get_legend_handles_labels()[1] else "")
        
    delivery_map = {d.id: d for d in problem.deliveries}
    driver_map = {d.id: d for d in problem.drivers}

    # Plot routes per driver
    active_driver_idx = 0
    for driver_id, route_ids in result.routes.items():
        if not route_ids:
            continue
            
        driver = driver_map[driver_id]
        color = colors[active_driver_idx % len(colors)]
        active_driver_idx += 1
        
        # Start point (Driver initial location)
        plt.scatter(driver.lon, driver.lat, marker='s', color=color, s=120, edgecolors='black', label=f"Driver {driver.id}")
        
        # Track current position
        curr_lat, curr_lon = driver.lat, driver.lon
        
        # Draw segments
        path_lats = [curr_lat]
        path_lons = [curr_lon]
        
        for stop_id in route_ids:
            delivery = delivery_map[stop_id]
            
            # Go to pickup
            # In our data model, pickup often same as depot, but let's be general
            # For simplicity in this graph, we draw line to Drag pickup then Dropoff?
            # Or just sequence of stops? 
            # The solver output is sequence of DELIVERIES. 
            # Implies: Driver -> Pickup(j) -> Drop(j) -> Pickup(j+1) -> Drop(j+1)...
            
            # Draw separate lines for Pickup and Dropoff
            
            # 1. To Pickup
            plt.plot([curr_lon, delivery.pickup_lon], [curr_lat, delivery.pickup_lat], color=color, linestyle='--', alpha=0.5)
            
            # 2. To Dropoff (Solid line for the "haul")
            plt.plot([delivery.pickup_lon, delivery.drop_lon], [delivery.pickup_lat, delivery.drop_lat], color=color, linewidth=2, label=f"Route {driver.id}" if f"Route {driver.id}" not in plt.gca().get_legend_handles_labels()[1] else "")
            
            # Plot Dropoff point
            plt.scatter(delivery.drop_lon, delivery.drop_lat, marker='o', color=color, s=80, edgecolors='black')
            # Label the dropoff
            plt.text(delivery.drop_lon, delivery.drop_lat, delivery.id, fontsize=8)

            # Update current
            curr_lat, curr_lon = delivery.drop_lat, delivery.drop_lon

    plt.xlabel("Longitude")
    plt.ylabel("Latitude")
    plt.title(title)
    plt.grid(True, linestyle=':', alpha=0.6)
    
    # Create valid legend handles manually if needed, or rely on matplotlib
    # Removing duplicate labels handled above
    plt.legend(bbox_to_anchor=(1.05, 1), loc='upper left')
    
    plt.tight_layout()
    plt.savefig(filename, dpi=100)
    plt.close()
    print(f"Saved route map to {filename}")


def plot_metrics_comparison(
    greedy: SolutionResult,
    optimized: SolutionResult,
    filename: str
) -> None:
    """
    Generate a bar chart comparing key metrics.
    """
    metrics = ['Total Cost ($)', 'Emissions (lb)', 'Rejection Risk', "Fairness (Jain's)"]
    greedy_vals = [greedy.total_cost, greedy.total_emissions, greedy.total_rejection_risk, greedy.fairness_index]
    opt_vals = [optimized.total_cost, optimized.total_emissions, optimized.total_rejection_risk, optimized.fairness_index]

    x = np.arange(len(metrics))
    width = 0.35

    plt.figure(figsize=(10, 6))
    
    rects1 = plt.bar(x - width/2, greedy_vals, width, label='Greedy', color='gray', alpha=0.7)
    rects2 = plt.bar(x + width/2, opt_vals, width, label='Optimizer', color='#4CAF50')

    plt.ylabel('Value')
    plt.title('Performance Comparison: Greedy Baseline vs CP-SAT Optimizer')
    plt.xticks(x, metrics)
    plt.legend()

    # Add labels
    def autolabel(rects):
        for rect in rects:
            height = rect.get_height()
            plt.annotate(f'{height:.2f}',
                        xy=(rect.get_x() + rect.get_width() / 2, height),
                        xytext=(0, 3),  # 3 points vertical offset
                        textcoords="offset points",
                        ha='center', va='bottom')

    autolabel(rects1)
    autolabel(rects2)

    plt.tight_layout()
    plt.savefig(filename, dpi=100)
    plt.close()
    print(f"Saved metrics chart to {filename}")
