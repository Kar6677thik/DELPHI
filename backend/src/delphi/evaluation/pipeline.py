"""One evaluation, end to end (docs/22 §1, #124): generate the profile, train sensing, replay
every policy, work each policy's holds through the investigation queue, compute the metrics
with their CIs, and render the report.

The steps are the modules' own; this joins them in the docs/22 §1 order:

1. ``generate_dataset``, in memory;
2. ``train_and_score``: the sensing prior of every stream payment;
3. ``run_and_finish``: B1, B2, DELPHI and its two ablations, each on its own bank, and steps
   4–7 for each policy in the parent, one policy at a time, as soon as its replay ends (#302);
4. the queue (§3), per policy, with an evidence oracle over that policy's holds:
   - B1 and B2 work the full checklist in FIFO order, from the sensing prior;
   - DELPHI and its ablations follow the planner, in SLA-then-expected-loss order, from the
     session's posterior;
5. ``settle``: released holds execute, confirmed frauds are declined, and each disposition
   gives its labels. A released hold debits its payer when its case releases it. For a policy
   whose decisions read the bank's money (B1), that changes what it decides later, so it is
   replayed again with its releases, and steps 4–5 run again, until the releases stop changing
   (``settle_to_fixed_point``). The other policies read no money: their first pass is final;
   their ledger books the releases in step 6;
6. ``chase_policy``: Chase and the manual baseline on every executed fraud with a complaint
   (``delphi.evaluation.chase``), on the policy's ledger;
7. ``evaluate_policy``: the §4 metrics with cluster-bootstrap CIs;
8. ``render_report``: the §5–6 markdown.

Labels: the label coverage the report states is over held payments (docs/12 §4), and a held
payment's labels are the ones its case gives when disposed (§3). The simulator's later labels
(docs/14 §7, complaints about executed payments) enter no reported metric, so the stream's
labels are the queue's.

Each policy's oracle indexes only its own holds. A hold's evidence depends only on its own
payer, payee and devices (``index_bank``), and its outreach answer on its own keyed stream, so
the outcomes are the ones one oracle over every policy's holds gave.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from uuid import UUID

from delphi.chase.tracer import LedgerMove
from delphi.engine import CompiledProfile, compile_profile
from delphi.evaluation.chase import chase_policy, chase_world, history_tail
from delphi.evaluation.config import EvaluationConfig
from delphi.evaluation.delphi_policy import Delphi
from delphi.evaluation.evidence import ReferenceWindow, build_oracle
from delphi.evaluation.harness import WORKERS, Again, run_and_finish
from delphi.evaluation.metrics import Estimate, evaluate_policy
from delphi.evaluation.outcomes import FinalStatus, LabelRecord, PaymentOutcome
from delphi.evaluation.queue import (
    QUEUED_DECISIONS,
    EvidenceOracle,
    Investigate,
    Order,
    by_sla_then_expected_loss,
    checklist,
    fifo,
    held_payments,
    navigator,
    run_queue,
    settle,
)
from delphi.evaluation.replay import B1, B2, Policy, Releases
from delphi.evaluation.report import Reproducibility, render_report
from delphi.evaluation.sensing import HarnessSensing, train_and_score
from delphi.evaluation.stream import eval_stream
from delphi.guardian.api import session_prior
from delphi.kb.canonical import content_sha256
from delphi.kb.model import KnowledgeBase
from delphi.sim.dataset import Dataset, generate_dataset
from delphi.sim.generator_config import GeneratorConfig
from delphi.sim.history import Payment
from delphi.sim.labels import LabelConfig, load_label_config
from delphi.sim.response_models import ResponseModels

GUARDIAN = "GUARDIAN_PAYMENT"
CASE = "CASE_PAYMENT_HOLD"
POLICY_NAMES = ("B1", "B2", "DELPHI", "DELPHI-myopic", "DELPHI-no-active")  # docs/22 §2
BASELINES = frozenset({"B1", "B2"})  # the checklist investigators; every other policy is DELPHI's


@dataclass(frozen=True, slots=True)
class Evaluation:
    """One run's results: each policy's settled outcomes, labels and metrics."""

    outcomes: Mapping[str, tuple[PaymentOutcome, ...]]
    labels: Mapping[str, tuple[LabelRecord, ...]]
    results: Mapping[str, Mapping[str, Estimate]]


MYOPIC = "DELPHI-myopic"  # the ablation that plans with lookahead depth 1 (ADR-0005)


def policies(
    kb: KnowledgeBase, config: GeneratorConfig, profile: CompiledProfile, sensing: HarnessSensing
) -> list[Policy]:
    """docs/22 §2: the baselines, DELPHI, and its two ablations."""
    inputs = sensing.inputs
    return [
        B1(config, kb.config.classifiers.new_device_days),
        B2(config, profile, inputs),
        Delphi(kb, profile, inputs),
        Delphi.myopic(kb, profile, sensing=inputs),
        Delphi.no_active(kb, profile, sensing=inputs),
    ]


def sensing_prior(
    profile: CompiledProfile, sensing: HarnessSensing
) -> Callable[[UUID], Mapping[str, float]]:
    """A payment's sensing prior by hypothesis: the belief a B1 or B2 case opens with (§3)."""

    def prior(payment_id: UUID) -> Mapping[str, float]:
        built = session_prior(profile, sensing.inputs[payment_id]).prior
        return dict(zip(profile.hypotheses, map(float, built), strict=True))

    return prior


def investigation(
    policy: str,
    case: CompiledProfile,
    kb: KnowledgeBase,
    oracle: EvidenceOracle,
    config: EvaluationConfig,
    *,
    seed: int,
) -> tuple[Investigate, Order]:
    """How ``policy``'s holds are worked (§3): the checklist in FIFO order for the baselines,
    the planner in SLA-then-expected-loss order for DELPHI and its ablations."""
    if policy in BASELINES:
        return checklist(case, kb, oracle, config.queue), fifo
    if policy == MYOPIC:  # docs/22 §2: depth 1 in the investigation too, not only the Guardian
        case = replace(case, lookahead_depth=1)
    return (
        navigator(case, kb, oracle, config.queue, seed=seed),
        by_sla_then_expected_loss(case, kb),
    )


@dataclass(frozen=True, slots=True)
class _Finished:
    """One policy's steps 4–7: its settled outcomes, labels and metrics."""

    outcomes: tuple[PaymentOutcome, ...]
    labels: tuple[LabelRecord, ...]
    results: Mapping[str, Estimate]


@dataclass(frozen=True, slots=True)
class _Finish:
    """Steps 4–7 for one policy, run as soon as its replay ends (``run_and_finish``)."""

    dataset: Dataset
    kb: KnowledgeBase
    generator: GeneratorConfig
    models: ResponseModels
    config: EvaluationConfig
    guardian: CompiledProfile
    case: CompiledProfile
    sensing: HarnessSensing
    seed: int
    until: datetime
    payments: Mapping[UUID, Payment]  # the stream's payments, by id
    tail: tuple[LedgerMove, ...]  # the history's last ledger entries (``history_tail``)
    labels: LabelConfig
    reference: ReferenceWindow  # every policy's oracle reads it alike: built once (#302)

    def settle(
        self, name: str, outcomes: tuple[PaymentOutcome, ...]
    ) -> tuple[list[PaymentOutcome], list[LabelRecord]]:
        """Steps 4–5: the policy's holds worked through its queue, and settled."""
        held = {o.payment_id for o in outcomes if o.decision in QUEUED_DECISIONS}
        oracle = build_oracle(
            self.dataset,
            self.kb,
            self.models,
            seed=self.seed,
            payments=held,
            reference=self.reference,
        )
        prior = sensing_prior(self.guardian, self.sensing)
        investigate, order = investigation(
            name, self.case, self.kb, oracle, self.config, seed=self.seed
        )
        resolutions = run_queue(
            held_payments(outcomes, prior), investigate, order, self.config.queue, until=self.until
        )
        return settle(outcomes, resolutions)

    def __call__(
        self, name: str, outcomes: tuple[PaymentOutcome, ...], again: Again | None
    ) -> _Finished:
        done, given = settle_to_fixed_point(
            name,
            outcomes,
            self.settle,
            again,
            max_passes=self.config.max_replay_passes,
        )
        settled = tuple(done)
        chases = chase_policy(
            self.dataset,
            settled,
            payments=self.payments,
            tail=self.tail,
            world=chase_world(self.dataset, self.generator),
            generator=self.generator,
            labels=self.labels,
            kb=self.kb,
            config=self.config.chase,
            until=self.until,
        )
        results = evaluate_policy(
            done,
            given,
            kb_hypotheses=frozenset(self.kb.hypotheses),
            config=self.config,
            chases=chases,
        )
        return _Finished(settled, tuple(given), results)


def released(settled: Collection[PaymentOutcome]) -> dict[UUID, datetime]:
    """The holds a policy's queue released, and when (docs/22 §3)."""
    return {
        o.payment_id: o.resolved_at
        for o in settled
        if o.held_at is not None
        and o.resolved_at is not None
        and o.final_status is FinalStatus.EXECUTED
    }


Settle = Callable[[str, tuple[PaymentOutcome, ...]], tuple[list[PaymentOutcome], list[LabelRecord]]]


def settle_to_fixed_point(
    name: str,
    outcomes: tuple[PaymentOutcome, ...],
    settle: Settle,
    again: Again | None,
    *,
    max_passes: int,
) -> tuple[list[PaymentOutcome], list[LabelRecord]]:
    """Steps 4–5 until the replay and the queue agree (docs/22 §3, #124). A released hold debits
    its payer when its case releases it; for a policy whose decisions read the bank's money
    (``again`` is given), that can change its later decisions, so it is replayed with the
    releases, and its queue run again, until a replay with releases ``R`` gives a queue that
    releases ``R``. Then the money the replay moved is the money the policy's ledger books."""
    done, given = settle(name, outcomes)
    if again is None:
        return done, given
    replayed_with: Releases = {}
    for _ in range(max_passes - 1):
        now = released(done)
        if now == replayed_with:
            return done, given
        outcomes = again(now)
        replayed_with = now
        done, given = settle(name, outcomes)
    if released(done) == replayed_with:
        return done, given
    raise RuntimeError(
        f"{name}: the queue's releases still changed after {max_passes} replays (docs/22 §3)"
    )


def evaluate_dataset(
    dataset: Dataset,
    kb: KnowledgeBase,
    generator: GeneratorConfig,
    models: ResponseModels,
    config: EvaluationConfig,
    *,
    seed: int,
    workers: int = WORKERS,
    names: Collection[str] = POLICY_NAMES,
) -> Evaluation:
    """Steps 2–7 on a generated dataset, for the policies ``names``."""
    guardian = compile_profile(kb, GUARDIAN)
    case = compile_profile(kb, CASE)
    sensing = train_and_score(dataset, kb, generator)
    chosen = [p for p in policies(kb, generator, guardian, sensing) if p.name in names]
    window = generator.profiles[dataset.population.profile].window_days or 0
    until = dataset.population.history_end + timedelta(days=window)
    # The Chase inputs every policy shares, built once (the world is built per policy: its
    # ledger is the policy's own).
    payments = {i.payment.id: i.payment for i in eval_stream(dataset)}
    finish = _Finish(
        dataset,
        kb,
        generator,
        models,
        config,
        guardian,
        case,
        sensing,
        seed,
        until,
        payments,
        tuple(history_tail(dataset)),
        load_label_config(),
        ReferenceWindow.of(dataset),
    )
    finished = run_and_finish(dataset, chosen, finish, seed=seed, models=models, workers=workers)
    return Evaluation(
        {name: f.outcomes for name, f in finished.items()},
        {name: f.labels for name, f in finished.items()},
        {name: f.results for name, f in finished.items()},
    )


def report_of(
    run: Evaluation,
    kb: KnowledgeBase,
    config: EvaluationConfig,
    *,
    dataset: str,
    seeds: Mapping[str, int],
    generator_version: int,
    git_sha: str,
    on: date,
) -> str:
    """Step 7: the docs/22 §5–6 report of ``run``."""
    reproducibility = Reproducibility(
        dataset_id=dataset,
        generator_version=str(generator_version),
        seeds=dict(seeds),
        kb_version=kb.name,
        kb_sha256=content_sha256(kb),
        git_sha=git_sha,
    )
    return render_report(
        run.results, targets=config.targets, reproducibility=reproducibility, on=on
    )


def evaluate(
    profile: str,
    kb: KnowledgeBase,
    generator: GeneratorConfig,
    models: ResponseModels,
    config: EvaluationConfig,
    *,
    seed: int,
    generator_version: int,
    git_sha: str,
    on: date,
    workers: int = WORKERS,
) -> tuple[Evaluation, str]:
    """docs/22 §1 on ``profile``: the run and its report."""
    dataset = generate_dataset(generator, profile, kb=kb)
    run = evaluate_dataset(dataset, kb, generator, models, config, seed=seed, workers=workers)
    report = report_of(
        run,
        kb,
        config,
        dataset=f"{profile} profile, generated in memory",
        seeds={
            "dataset": generator.profiles[profile].seed,
            "replay": seed,
            "bootstrap": config.bootstrap.seed,
        },
        generator_version=generator_version,
        git_sha=git_sha,
        on=on,
    )
    return run, report
