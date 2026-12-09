"""One evaluation run: every policy over the same stream, in parallel (docs/22 §1, #123 PR 4).

Each policy replays the whole stream on its own copy of the bank, so policies are independent
and run in worker processes (``workers``, docs/22 §1: 4). The work is split by policy, not by
customer: a policy's bank state is shared across its customers (payees receive from many
customers, balances move), so splitting one policy's stream would change what it sees. Every
random quantity comes from per-payment streams (#123 plan §3), so the outcomes are the same for
any number of workers; ``test_one_worker_and_four_give_the_same_outcomes`` checks it.

The dataset and the trained sensing are built once in the parent and handed to each worker by
the pool's initializer. With ``fork`` (Linux, macOS) the workers inherit them without a copy at
start. Before forking, the parent's objects are frozen (``gc.freeze``): the workers' cyclic
collector then never scans them, and scanning writes to every object it visits, so without the
freeze each worker copied most of the parent's pages (25 GiB PSS for 4 workers on `eval`,
#302). Reference counts still touch the pages a worker reads. Where ``fork`` does not exist
(Windows), ``spawn`` pickles them to each worker instead: correct, but slower and larger.

``run_and_finish`` also runs a step after each policy's replay, in the same worker (#302): the
pipeline works the policy's holds through the queue and computes its metrics there, so the
fast policies' tails run while DELPHI's replay is still going, not one after another at the
end. The step must give the same result in any process, as the replay does.

The entry point is ``delphi.evaluation.pipeline`` (``delphi evaluate``, #124).
"""

from __future__ import annotations

import gc
import multiprocessing
from collections.abc import Callable, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from typing import cast

from delphi.evaluation.outcomes import PaymentOutcome
from delphi.evaluation.replay import Policy, ReplayBase, replay
from delphi.sim.dataset import Dataset
from delphi.sim.response_models import ResponseModels

WORKERS = 4  # docs/22 §1; a deployment sets DELPHI_EVAL_WORKERS (``Settings.eval_workers``)

# Set in each worker by ``_share`` (and in the parent when running in-process).
_SHARED: dict[str, object] = {}

Outcomes = tuple[PaymentOutcome, ...]


@dataclass(frozen=True, slots=True)
class RunResult:
    outcomes: dict[str, tuple[PaymentOutcome, ...]]  # policy name → its outcomes


def _share(
    base: ReplayBase,
    policies: list[Policy],
    models: ResponseModels,
    seed: int,
    finish: Callable[[str, Outcomes], object] | None,
) -> None:
    _SHARED.update(base=base, policies=policies, models=models, seed=seed, finish=finish)


def _replay_one(index: int) -> tuple[str, object]:
    """Replay one policy, then run ``finish`` on its outcomes if there is one."""
    base = _SHARED["base"]
    policies = _SHARED["policies"]
    assert isinstance(base, ReplayBase) and isinstance(policies, list)
    policy: Policy = policies[index]
    models = _SHARED["models"]
    seed = _SHARED["seed"]
    assert isinstance(models, ResponseModels) and isinstance(seed, int)
    outcomes = replay(base, policy, seed=seed, models=models)
    finish = cast("Callable[[str, Outcomes], object] | None", _SHARED["finish"])
    return policy.name, outcomes if finish is None else finish(policy.name, outcomes)


def start_method() -> str:
    """``fork`` where the platform has it, else ``spawn`` (Windows)."""
    return "fork" if "fork" in multiprocessing.get_all_start_methods() else "spawn"


def run_policies(
    dataset: Dataset,
    policies: Sequence[Policy],
    *,
    seed: int,
    models: ResponseModels,
    workers: int = WORKERS,
) -> RunResult:
    """Replay every policy; ``workers`` > 1 runs them in worker processes."""
    pairs = _run(dataset, policies, None, seed=seed, models=models, workers=workers)
    return RunResult({name: cast(Outcomes, outcomes) for name, outcomes in pairs.items()})


def run_and_finish[T](
    dataset: Dataset,
    policies: Sequence[Policy],
    finish: Callable[[str, Outcomes], T],
    *,
    seed: int,
    models: ResponseModels,
    workers: int = WORKERS,
) -> dict[str, T]:
    """Replay every policy and run ``finish(name, outcomes)`` on each, in the worker that
    replayed it; the finished results by policy name. ``finish`` must pickle under ``spawn``."""
    pairs = _run(dataset, policies, finish, seed=seed, models=models, workers=workers)
    return {name: cast(T, result) for name, result in pairs.items()}


def _run(
    dataset: Dataset,
    policies: Sequence[Policy],
    finish: Callable[[str, Outcomes], object] | None,
    *,
    seed: int,
    models: ResponseModels,
    workers: int,
) -> dict[str, object]:
    names = [p.name for p in policies]
    if len(set(names)) != len(names):
        raise ValueError("policy names must be unique")
    # Built here, once, before any worker forks: each worker reads it and copies none of it.
    shared = (ReplayBase.of(dataset), list(policies), models, seed, finish)
    try:
        if workers <= 1:
            _share(*shared)
            pairs = [_replay_one(i) for i in range(len(policies))]
        else:
            # Collect first, so garbage isn't frozen with the rest; freeze until the workers end.
            gc.collect()
            gc.freeze()
            try:
                with ProcessPoolExecutor(
                    max_workers=workers,
                    mp_context=multiprocessing.get_context(start_method()),
                    initializer=_share,
                    initargs=shared,
                ) as pool:
                    pairs = list(pool.map(_replay_one, range(len(policies))))
            finally:
                gc.unfreeze()
    finally:
        _SHARED.clear()
    return dict(pairs)
