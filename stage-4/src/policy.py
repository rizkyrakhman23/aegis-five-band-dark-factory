"""The plan-making entry points: which upgrades go on a day's plan (stage-1 §1, §10, §14 and the
stage-2 "Plans", "Yanked releases" and "Freezes" rules, stage-3 rules 3 and 4).

A *policy* reads the fleet through `planview.PlanView` and proposes upgrades as dicts
`{"deployment_id", "ecosystem", "package", "version"}`. `choose_plan` then runs `finish`, which
keeps what rule 3 allows and completes the plan to a fixed point of rules 3 and 4
(`planning.Planner`), so a policy can be swapped by replacing `PLAN_POLICY` without touching the
API or the storage and without any chance of breaking a rule.

Contract of a policy: `policy(view) -> list[dict] | (list, extras)`, pure and deterministic (a
replay never recomputes a plan, but the same fleet must yield the same plan), bounded by the
view's work meter (`view.tick`, `view.late()`), never by the clock. `extras` are proposals that
only fill slots nothing else needs.

Slots: upgrades of one non-`plain` package to one version share a slot, whatever the number of
deployments; every `plain` upgrade takes a slot of its own (`planning.slot_cost`).

Policies: `baseline` is the starting policy of stage-1 §14 with stage 3's gating; `joint.joint`
(the active one) prices slots by the loss they avoid and adds a dependency bundle.
"""
from __future__ import annotations

from typing import Callable, Optional

from .joint import joint
from .planning import Planner, check_upgrades, lawful, slot_cost, upgrade  # noqa: F401  pylint: disable=unused-import
from .planview import PlanView, candidates  # noqa: F401  pylint: disable=unused-import


def baseline(view: PlanView) -> list:
    """The starting policy of stage-1 §14 with stage 3's rule-3 gating: no proposal of its own,
    `finish` walks the exposures by rank."""
    return finish(view, [])


def finish(view: PlanView, chosen: list, extras=()) -> list:
    """Make `chosen` obey rules 3 and 4: keep what rule 3 allows, then add upgrades the way
    the starting policy does (single upgrades by rank, then the smallest set of one deployment's
    upgrades that closes an exposure) until no upgrade or set that fits would close one. `extras`
    are proposals that matter only once nothing closes an exposure any more: they join if they
    are lawful and fit, and the plan is completed again."""
    planner = Planner(view)
    planner.seed(chosen)
    rows = candidates(view, view.slots - planner.spent, planner.used)
    planner.complete(rows)
    if extras and planner.spent < view.slots:
        planner.seed(list(extras))
        planner.complete(rows)
    return planner.upgrades


# The active policy. `finish` still guards it (rules 3 and 4).
PLAN_POLICY: Callable[[PlanView], list] = joint


def choose_plan(state, day: int, slots: int, policy: Optional[Callable] = None) -> list:
    """The plan for `day`: the policy's choice made lawful by `finish`. A policy returns a list
    of upgrades, or `(upgrades, extras)` where `extras` only fill slots nothing else needs."""
    if not slots:
        return []
    view, policy = PlanView(state, day, slots), policy or PLAN_POLICY
    chosen = policy(view)
    if policy is baseline:
        return chosen
    core, extras = chosen if isinstance(chosen, tuple) else (chosen, ())
    return finish(view, core, extras)
