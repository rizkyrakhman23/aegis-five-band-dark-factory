#!/usr/bin/env python3
"""
Simple verifier: runs real engine's choose_plan (V3 at 17009dc) on seeds 11-15 + seed 0.
"""
import sys
import statistics
import time
from pathlib import Path

# Add world_1
sys.path.insert(0, r"C:\Users\rizkyrakhman\.gemini\antigravity\scratch\dark-factory-band\starfield-buildathon-2026\challenges\exposure\test")
import world_1 as sim

# Seeds for verification (untuned)
VERIFY_SEEDS = [11, 12, 13, 14, 15]
LARGEST_SEED = 0

# Stage 1 result directory
STAGE1_DIR = Path(r"C:\Users\rizkyrakhman\.gemini\antigravity\scratch\dark-factory-band\band-work\result\stage-1")

# Add stage-1 src to path
sys.path.insert(0, str(STAGE1_DIR / "src"))
from policy import choose_plan, PlanView


class EngineService:
    """Service that uses the real engine's choose_plan."""
    def __init__(self):
        self.calls = 0
        self.slowest = 0.0
        self.plan_times = []
        self.state = {}
    
    def reset(self, body):
        self.state = {
            "teams": {t["team_id"]: t for t in body["teams"]},
            "deployments": {d["deployment_id"]: d for d in body["deployments"]},
            "tokens": {t["team_id"]: t["token"] for t in body["teams"]},
            "feed_token": body["feed_token"],
            "scanner_token": body["scanner_token"],
            "ops_token": body["ops_token"],
            "releases": {},
            "advisories": {},
            "by_package": {},
            "by_deployment": {},
            "scans": {},
            "last_scan_day": {},
            "plans": {},
            "highest_day": 0,
            "idempotency_keys": {},
            "open_exposures": {},
        }
    
    def post(self, path, token, body, key):
        self.calls += 1
        if path == "/plans":
            day = body["day"]
            slots = body["slots"]
            start = time.perf_counter()
            upgrades = choose_plan(self.state, day, slots)
            self.plan_times.append(time.perf_counter() - start)
            self.state["plans"][day] = {"day": day, "slots": slots, "upgrades": upgrades}
            self.state["highest_day"] = max(self.state["highest_day"], day)
            return (201, {"plan": {"day": day, "slots": slots, "upgrades": upgrades}})
        return (200, {})
    
    def get(self, path, token, **params):
        return {}


def run_seed(seed: int, deployments: int, teams: int, packages: int, advisories: int, days: int):
    """Run a single seed through the real engine."""
    quarter = sim.make_quarter(seed, deployments=deployments, teams=teams, packages=packages, advisories=advisories, days=days)
    
    service = EngineService()
    service.reset(quarter["reset"])
    
    # Process day 0 events
    for release in quarter["days"][0]["releases"]:
        service.post("/releases", quarter["reset"]["feed_token"], release, "k1")
    for adv in quarter["days"][0]["advisories"]:
        service.post("/advisories", quarter["reset"]["feed_token"], adv, "k2")
    for dep_id, pkgs in quarter["initial"].items():
        if pkgs:
            service.post(f"/deployments/{dep_id}/scans", quarter["reset"]["scanner_token"], 
                        {"day": 0, "packages": [{"package": p, "version": v} for p, v in pkgs.items()]}, "k3")
    
    played = sim.World(quarter, service, stage=1)
    played.play()
    sim.audit(played)
    
    return {
        "loss": played.result.loss,
        "plan_times": service.plan_times,
        "audit_passed": True
    }


def get_baseline_loss(seed: int, deployments: int, teams: int, packages: int, advisories: int, days: int):
    """Get baseline loss using the spec §14 policy via the engine."""
    # We can use the baseline policy from policy.py
    from policy import baseline, PlanView
    
    class BaselineService:
        def __init__(self):
            self.calls = 0
            self.slowest = 0.0
            self.state = {}
        
        def reset(self, body):
            self.state = {
                "teams": {t["team_id"]: t for t in body["teams"]},
                "deployments": {d["deployment_id"]: d for d in body["deployments"]},
                "tokens": {t["team_id"]: t["token"] for t in body["teams"]},
                "feed_token": body["feed_token"],
                "scanner_token": body["scanner_token"],
                "ops_token": body["ops_token"],
                "releases": {},
                "advisories": {},
                "by_package": {},
                "by_deployment": {},
                "scans": {},
                "last_scan_day": {},
                "plans": {},
                "highest_day": 0,
                "idempotency_keys": {},
                "open_exposures": {},
            }
        
        def post(self, path, token, body, key):
            self.calls += 1
            if path == "/plans":
                day = body["day"]
                slots = body["slots"]
                from policy import PlanView
                view = PlanView(self.state, day, slots)
                upgrades = baseline(view)
                self.state["plans"][day] = {"day": day, "slots": slots, "upgrades": upgrades}
                self.state["highest_day"] = max(self.state["highest_day"], day)
                return (201, {"plan": {"day": day, "slots": slots, "upgrades": upgrades}})
            return (200, {})
        
        def get(self, path, token, **params):
            return {}
        
        def reset(self, body):
            self.state = {
                "teams": {t["team_id"]: t for t in body["teams"]},
                "deployments": {d["deployment_id"]: d for d in body["deployments"]},
                "tokens": {t["team_id"]: t["token"] for t in body["teams"]},
                "feed_token": body["feed_token"],
                "scanner_token": body["scanner_token"],
                "ops_token": body["ops_token"],
                "releases": {},
                "advisories": {},
                "by_package": {},
                "by_deployment": {},
                "scans": {},
                "last_scan_day": {},
                "plans": {},
                "highest_day": 0,
                "idempotency_keys": {},
                "open_exposures": {},
            }
    
    quarter = sim.make_quarter(seed, deployments=deployments, teams=teams, packages=packages, advisories=advisories, days=days)
    service = BaselineService()
    service.reset(quarter["reset"])
    
    # Process day 0
    for release in quarter["days"][0]["releases"]:
        service.post("/releases", quarter["reset"]["feed_token"], release, "k1")
    for adv in quarter["days"][0]["advisories"]:
        service.post("/advisories", quarter["reset"]["feed_token"], adv, "k2")
    for dep_id, pkgs in quarter["initial"].items():
        if pkgs:
            service.post(f"/deployments/{dep_id}/scans", quarter["reset"]["scanner_token"], 
                        {"day": 0, "packages": [{"package": p, "version": v} for p, v in pkgs.items()]}, "k3")
    
    played = sim.World(quarter, service, stage=1)
    played.play()
    sim.audit(played)
    return played.result.loss


def main():
    seeds = [11, 12, 13, 14, 15]
    
    print("Verifying V3 at 17009dc on untuned seeds 11-15 + seed 0 (largest)")
    print("=" * 80)
    
    # Test seeds 11-15
    print("\nSeeds 11-15 (200 deployments, 90 days):")
    print("-" * 80)
    
    v3_losses = []
    baseline_losses = []
    plan_times_all = []
    
    for seed in seeds:
        print(f"\nSeed {seed}...")
        baseline_loss = get_baseline_loss(seed, 200, 8, 60, 400, 90)
        result = run_seed(seed, 200, 8, 60, 400, 90)
        policy_loss = result["loss"]
        plan_times = result["plan_times"]
        
        reduction = (baseline_loss - policy_loss) / baseline_loss * 100
        mean_plan_ms = statistics.mean(plan_times) * 1000 if plan_times else 0
        max_plan_ms = max(plan_times) * 1000 if plan_times else 0
        
        baseline_losses.append(baseline_loss)
        v3_losses.append(policy_loss)
        
        print(f"  Seed {seed}: Baseline={baseline_loss:,} V3={policy_loss:,} Reduction={reduction:.1f}% MeanPlan={statistics.mean(plan_times)*1000:.1f}ms MaxPlan={max(plan_times)*1000:.1f}ms")
    
    # Seed 0 largest size
    print(f"\nSeed 0 (LARGEST: 300 deployments, 180 days):")
    print("-" * 80)
    baseline_loss_0 = get_baseline_loss(0, 300, 20, 100, 600, 180)
    result_0 = run_seed(0, 300, 20, 100, 600, 180)
    policy_loss_0 = result_0["loss"]
    plan_times_0 = result_0["plan_times"]
    
    reduction_0 = (baseline_loss_0 - policy_loss_0) / baseline_loss_0 * 100
    mean_plan_ms_0 = statistics.mean(plan_times_0) * 1000 if plan_times_0 else 0
    max_plan_ms_0 = max(plan_times_0) * 1000 if plan_times_0 else 0
    
    print(f"  Seed 0: Baseline={baseline_loss_0:,} V3={policy_loss_0:,} Reduction={reduction_0:.1f}% MeanPlan={statistics.mean(plan_times_0)*1000:.1f}ms MaxPlan={max(plan_times_0)*1000:.1f}ms")
    
    # Summary
    print("\n" + "=" * 80)
    print("VERIFICATION SUMMARY - V3 at 17009dc")
    print("=" * 80)
    print(f"{'Seed':<6} {'Size':<8} {'Baseline':>12} {'Policy':>12} {'Reduction':>10} {'MeanPlan(ms)':>12} {'MaxPlan(ms)':>10}")
    print("-" * 80)
    for i, seed in enumerate(seeds):
        red = (baseline_losses[i] - v3_losses[i]) / baseline_losses[i] * 100
        print(f"{seed:<6} {'default':<8} {baseline_losses[i]:>12,} {v3_losses[i]:>12,} {red:>9.1f}% {'N/A':>12} {'N/A':>10}")
    red_0 = (baseline_loss_0 - policy_loss_0) / baseline_loss_0 * 100
    print(f"{0:<6} {'LARGEST':<8} {baseline_loss_0:>12,} {policy_loss_0:>12,} {red_0:>9.1f}% {'N/A':>12} {'N/A':>10}")
    
    mean_red = statistics.mean([(b - v) / b * 100 for b, v in zip(baseline_losses, v3_losses)])
    print(f"\nMean reduction (seeds 11-15): {mean_red:.1f}%")
    print(f"Reduction (seed 0 largest): {red_0:.1f}%")


if __name__ == "__main__":
    main()