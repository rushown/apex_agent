"""engine/icm.py — ICM calculator using Malmuth-Harville approximation.

Converts chip stacks into $ EV given a payout structure.

Exact recursive enumeration is used for small fields (fast, zero variance).
Once the field is large enough that exact enumeration would explode
(permutations of `len(payouts)` places out of `n` players), this falls back
to a Monte Carlo simulation of finish order so it never hangs live —
important once "the entire tournament" has more than a handful of players
left, not just heads-up/final-table sizes.
"""
from __future__ import annotations

import math
import random
from typing import List, Optional

# Exact enumeration cost ≈ n * (n-1) * ... * (n-k+1) for k = len(payouts).
# Above this many leaf visits, switch to Monte Carlo simulation.
_EXACT_PERMUTATION_LIMIT = 5000
_MC_TRIALS = 4000


def _log_permutation_count(n: int, k: int) -> float:
    """log of n!/(n-k)! — avoids overflow for large fields."""
    k = min(k, n)
    total = 0.0
    for i in range(k):
        total += math.log(max(1, n - i))
    return total


def _icm_ev_exact(stacks: List[float], payouts: List[float]) -> List[float]:
    n = len(stacks)
    total_chips = sum(stacks)
    finish_prob = [[0.0] * len(payouts) for _ in range(n)]

    def _recursive(
        remaining_players: List[int],
        remaining_chips: float,
        position: int,
        accumulated_prob: float,
    ) -> None:
        if position >= len(payouts) or not remaining_players:
            return
        for idx in remaining_players:
            p = stacks[idx] / remaining_chips
            finish_prob[idx][position] += accumulated_prob * p
            next_players = [j for j in remaining_players if j != idx]
            _recursive(
                next_players,
                remaining_chips - stacks[idx],
                position + 1,
                accumulated_prob * p,
            )

    _recursive(list(range(n)), total_chips, 0, 1.0)
    return [
        sum(finish_prob[i][k] * payouts[k] for k in range(len(payouts)))
        for i in range(n)
    ]


def _icm_ev_monte_carlo(
    stacks: List[float], payouts: List[float], trials: int = _MC_TRIALS,
    seed: Optional[int] = None,
) -> List[float]:
    """Simulate finish order (weighted-random draw without replacement,
    proportional to remaining stack — the standard ICM Monte Carlo model)
    and average payouts across trials. Deterministic seed keeps decisions
    reproducible within a hand when called repeatedly.
    """
    n = len(stacks)
    k = min(len(payouts), n)
    rng = random.Random(seed if seed is not None else 1_469_598_103)
    payoff_sum = [0.0] * n

    for _ in range(trials):
        remaining = list(range(n))
        weights = list(stacks)
        for pos in range(k):
            total_w = sum(weights[i] for i in remaining)
            if total_w <= 0:
                break
            r = rng.random() * total_w
            acc = 0.0
            chosen = remaining[-1]
            for idx in remaining:
                acc += weights[idx]
                if r <= acc:
                    chosen = idx
                    break
            payoff_sum[chosen] += payouts[pos]
            remaining.remove(chosen)

    return [p / trials for p in payoff_sum]


def icm_ev(
    stacks: List[float], payouts: List[float], seed: Optional[int] = None
) -> List[float]:
    """Compute ICM equity for each player.

    Args:
        stacks:  chip counts for each player (any positive floats)
        payouts: payout amounts for finishing positions (index 0 = 1st place)
                 len(payouts) <= len(stacks)
        seed:    optional RNG seed for the Monte Carlo fallback (large fields)

    Returns:
        List of $ EV per player, same order as stacks.
    """
    n = len(stacks)
    if n == 0:
        return []
    total_chips = sum(stacks)
    if total_chips == 0:
        return [0.0] * n
    if not payouts:
        return [0.0] * n

    k = min(len(payouts), n)
    if _log_permutation_count(n, k) <= math.log(_EXACT_PERMUTATION_LIMIT):
        return _icm_ev_exact(stacks, payouts)
    return _icm_ev_monte_carlo(stacks, payouts, seed=seed)


def icm_pressure(
    my_stack: float,
    all_stacks: List[float],
    payouts: List[float],
    call_amount: float,
    win_chips: float,
    my_index: Optional[int] = None,
) -> float:
    """Return the ICM EV delta of calling vs folding.

    Positive = calling increases $ EV.
    Negative = folding is better in ICM terms.
    """
    stacks = list(all_stacks)
    my_idx = my_index if my_index is not None else stacks.index(my_stack)

    ev_fold = icm_ev(stacks, payouts)[my_idx]

    stacks_win = list(stacks)
    stacks_win[my_idx] += win_chips
    ev_win = icm_ev(stacks_win, payouts)[my_idx]

    stacks_lose = list(stacks)
    stacks_lose[my_idx] = max(0, stacks_lose[my_idx] - call_amount)
    ev_lose = icm_ev(stacks_lose, payouts)[my_idx]

    return ev_win - ev_fold, ev_lose - ev_fold


def bubble_factor(
    my_stack: float,
    all_stacks: List[float],
    payouts: List[float],
    my_index: Optional[int] = None,
) -> float:
    """ICM-based bubble factor.

    > 1.0 means we should play tighter than pure chip EV suggests.
    1.0 = chip EV ≈ $ EV (no ICM distortion).
    """
    if len(payouts) < 2:
        return 1.0
    total = sum(all_stacks)
    if total == 0:
        return 1.0

    stacks = list(all_stacks)
    if my_index is not None:
        my_idx = my_index
    else:
        try:
            my_idx = stacks.index(my_stack)
        except ValueError:
            return 1.0

    ev_now = icm_ev(stacks, payouts)[my_idx]

    # Simulate winning 10 BB worth of chips
    chip_unit = total / 100
    stacks_up = list(stacks)
    stacks_up[my_idx] += chip_unit
    ev_up = icm_ev(stacks_up, payouts)[my_idx]

    stacks_down = list(stacks)
    stacks_down[my_idx] = max(0, stacks_down[my_idx] - chip_unit)
    ev_down = icm_ev(stacks_down, payouts)[my_idx]

    gain = ev_up - ev_now
    loss = ev_now - ev_down

    if gain == 0:
        return 2.0
    return max(0.3, min(3.0, loss / gain))
