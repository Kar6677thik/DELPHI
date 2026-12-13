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

``run_and_finish`` also runs a step on each policy's outcomes as soon as its replay ends (#302):
the pipeline works the policy's holds through the queue and computes its metrics, so the fast
policies' tails run while DELPHI's replay is still going, not one after another at the end.
The step runs here in the parent, one policy at a time, not in the workers: in the workers
each one built its own evidence index and Chase ledger alongside the replay's pages, which put
about 8 GiB on the `eval` run's peak. The step must not depend on the order policies finish.
For a policy that reads the bank's money (``Policy.reads_money``: B1), the step is also handed
``again``, which replays that policy here with its queue's releases (docs/22 §3, #124).

The entry point is ``delphi.evaluation.pipeline`` (``delphi evaluate``, #124).
"""

from __future__ import annotations

import gc
import multiprocessing
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass

from delphi.evaluation.outcomes import PaymentOutcome
from delphi.evaluation.replay import Policy, Releases, ReplayBase, replay
from delphi.sim.dataset import Dataset
from delphi.sim.response_models import ResponseModels

WORKERS = 4  # docs/22 §1; a deployment sets DELPHI_EVAL_WORKERS (``Settings.eval_workers``)

# Set in each worker by ``_share`` (and in the parent when running in-process).
_SHARED: dict[str, object] = {}

Outcomes = tuple[PaymentOutcome, ...]
Again = Callable[[Releases], Outcomes]
"""Replay the policy again, in this process, with its queue's releases."""


@dataclass(frozen=True, slots=True)
class RunResult:
    outcomes: dict[str, tuple[PaymentOutcome, ...]]  # policy name → its outcomes


def _share(base: ReplayBase, policies: list[Policy], models: ResponseModels, seed: int) -> None:
    _SHARED.update(base=base, policies=policies, models=models, seed=seed)


def _replay_one(index: int) -> tuple[str, Outcomes]:
    base = _SHARED["base"]
    policies = _SHARED["policies"]
    assert isinstance(base, ReplayBase) and isinstance(policies, list)
    policy: Policy = policies[index]
    models = _SHARED["models"]
    seed = _SHARED["seed"]
    assert isinstance(models, ResponseModels) and isinstance(seed, int)
    return policy.name, replay(base, policy, seed=seed, models=models)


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
    return RunResult(
        run_and_finish(dataset, policies, _keep, seed=seed, models=models, workers=workers)
    )


def _keep(name: str, outcomes: Outcomes, again: Again | None) -> Outcomes:
    return outcomes


def run_and_finish[T](
    dataset: Dataset,
    policies: Sequence[Policy],
    finish: Callable[[str, Outcomes, Again | None], T],
    *,
    seed: int,
    models: ResponseModels,
    workers: int = WORKERS,
) -> dict[str, T]:
    """Replay every policy and run ``finish(name, outcomes, again)`` on each in this process, as
    soon as its replay ends, one at a time; the finished results by policy name, in
    ``policies``' order. ``again`` replays a policy that reads the bank's money with releases
    (None for any other policy: its decisions cannot change). B1 and B2 keep no state across
    payments, so a replay again starts from the same policy."""
    names = [p.name for p in policies]
    if len(set(names)) != len(names):
        raise ValueError("policy names must be unique")
    base = ReplayBase.of(dataset, seed=seed, models=models)  # with the OTP draws (#302)
    by_name = {p.name: p for p in policies}

    def again_for(name: str) -> Again | None:
        policy = by_name[name]
        if not policy.reads_money:
            return None

        def again(releases: Releases) -> Outcomes:
            return replay(base, policy, seed=seed, models=models, releases=releases)

        return again

    finished = {
        name: finish(name, outcomes, again_for(name))
        for name, outcomes in _replays(base, policies, seed=seed, models=models, workers=workers)
    }
    return {name: finished[name] for name in names}


def _replays(
    base: ReplayBase,
    policies: Sequence[Policy],
    *,
    seed: int,
    models: ResponseModels,
    workers: int,
) -> Iterator[tuple[str, Outcomes]]:
    """Each policy's outcomes, in the order the replays end."""
    # Built once, before any worker forks: each worker reads it and copies none of it.
    shared = (base, list(policies), models, seed)
    try:
        if workers <= 1:
            _share(*shared)
            for index in range(len(policies)):
                yield _replay_one(index)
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
                    # Every task is submitted before the first result is used, so the workers
                    # fork before the parent builds anything for ``finish``.
                    futures = [pool.submit(_replay_one, i) for i in range(len(policies))]
                    for future in as_completed(futures):
                        yield future.result()
            finally:
                gc.unfreeze()
    finally:
        _SHARED.clear()
