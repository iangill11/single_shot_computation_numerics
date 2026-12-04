"""Find a cheaper competing surgery class when OSD0 has a small readout gap."""

from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from multiprocessing import get_context
from time import monotonic
import faulthandler
import json
import warnings

import numpy as np
from scipy import sparse as sp
from scipy.optimize import Bounds, LinearConstraint, milp

from decoders.path_graph_single_X_UQ_306_54_18_X_init.decoder import MatchingCompletion
from decoders.path_graph_single_X_UQ_306_54_18_X_init.decoder import ReadoutGap

READOUT_GAP = 32.
SHORTLIST = 48
SOLVE_SECONDS = 1.5
CONFIRM_SHORTLIST = 96
CONFIRM_SECONDS = 8.
MIN_COST_ADVANTAGE = 5.
REVIEWED_SHORTLIST = 128
REVIEWED_CLASS_GAP = 5.
_MODELS = {}


def _parity(word, matrix):
    return (word @ matrix.T).toarray().astype(np.uint8) & 1


class ReadoutRegion:
    """Exact parity inside one fixed region, with every other logical bit fixed."""

    def __init__(self, bit, columns, h, logical, weights):
        self.bit = bit
        self.columns = columns
        checks = h[:, columns].tocsr()
        self.checks = checks[checks.getnnz(axis=1) != 0]
        requested = logical[:, columns].tocsr()
        fixed_bits = np.flatnonzero((requested.getnnz(axis=1) != 0) & (np.arange(logical.shape[0]) != bit))
        self.matrix = sp.vstack((self.checks, requested[fixed_bits], requested[bit]), format="csr")
        self.degree = self.checks.getnnz(axis=0)
        self.norm = np.sqrt(self.degree)
        self.weights = weights[columns]

    def shortlist(self, local, count):
        graphlike = self.degree <= 2
        touched = self.checks[:, graphlike & local.astype(bool)].getnnz(axis=1) > 0
        overlap = (self.checks.T @ ((self.checks @ local) & 1)).astype(np.float64)
        nearby = self.checks.T @ touched.astype(np.uint8)
        eligible = np.flatnonzero(~graphlike & ~local.astype(bool))
        score = (overlap - .5 * self.degree) / self.norm
        near_score = score + nearby / self.norm
        first = eligible[np.argsort(-score[eligible], kind="stable")[:count]]
        second = eligible[np.argsort(-near_score[eligible], kind="stable")[:count]]
        return np.unique(np.r_[np.flatnonzero(graphlike | local.astype(bool)), first, second])

    def solve(self, local, kept, flip, seconds):
        target = (self.matrix @ local) & 1
        target[-1] ^= flip
        matrix = self.matrix[:, kept]
        nonempty = matrix.getnnz(axis=1) > 0
        matrix = matrix[nonempty].tocsr()
        target = target[nonempty]
        n, m = len(kept), len(target)
        equations = sp.hstack((matrix, -2 * sp.eye(m, format="csr")), format="csc")
        bound = Bounds(0, np.r_[np.ones(n), np.ceil(matrix.getnnz(axis=1) / 2)])
        result = milp(np.r_[self.weights[kept], np.zeros(m)], integrality=np.ones(n + m),
                      bounds=bound, constraints=LinearConstraint(equations, target, target),
                      options={"time_limit": seconds, "threads": 1, "mip_rel_gap": 0.})
        if result.status not in (0, 1, 2) or (not flip and result.status == 2):
            raise ValueError(f"Regional solver rejected the parity model: {result.message}")
        if result.x is None:
            return result, None
        word = np.rint(result.x[:n]).astype(np.uint8)
        if not np.array_equal((matrix @ word) & 1, target):
            raise ValueError("Readout proposal does not reproduce the regional parity")
        return result, word

    def rival(self, anchor, reviewed=False, *, required=False):
        local = np.isin(self.columns, anchor, assume_unique=True).astype(np.uint8)
        if required:
            kept = self.shortlist(local, REVIEWED_SHORTLIST)
            result, word = self.solve(local, kept, True, CONFIRM_SECONDS)
            if word is None:
                return None, result.status, "reviewed_no_solution"
            outside = np.setdiff1d(anchor, self.columns, assume_unique=True)
            support = np.sort(np.r_[outside, self.columns[kept[word != 0]]])
            improvement = float(self.weights @ local - self.weights[kept] @ word)
            return (support, improvement, None), result.status, "reviewed_small_gap"
        kept = self.shortlist(local, SHORTLIST)
        result, word = self.solve(local, kept, True, SOLVE_SECONDS)
        if word is None:
            return None, result.status, "no_solution"
        cost = float(self.weights[kept] @ word)
        improvement = float(self.weights @ local - cost)
        if improvement < MIN_COST_ADVANTAGE:
            return None, result.status, "small_improvement"
        # Competing words must beat the incumbent class after searching both
        # classes. A timeout with no lower bound cannot establish this.
        wider = self.shortlist(local, CONFIRM_SHORTLIST)
        same, _ = self.solve(local, wider, False, CONFIRM_SECONDS)
        lower = getattr(same, "mip_dual_bound", None)
        reason = "confirmed"
        if lower is None or not np.isfinite(lower) or lower - cost < MIN_COST_ADVANTAGE:
            if not reviewed:
                return None, result.status, "unconfirmed"
            # Relay agreement can leave competing classes within a small gap.
            # Use the same expanded columns for both classes before deferring.
            kept = np.union1d(self.shortlist(local, REVIEWED_SHORTLIST), kept[word != 0])
            result, word = self.solve(local, kept, True, CONFIRM_SECONDS)
            if word is None:
                return None, result.status, "reviewed_no_solution"
            cost = float(self.weights[kept] @ word)
            improvement = float(self.weights @ local - cost)
            same, _ = self.solve(local, kept, False, CONFIRM_SECONDS)
            lower = getattr(same, "mip_dual_bound", None)
            if (improvement < MIN_COST_ADVANTAGE or lower is None or not np.isfinite(lower)
                    or cost - lower > REVIEWED_CLASS_GAP):
                return None, result.status, "reviewed_classes_separated"
            reason = "reviewed_close_classes"
        outside = np.setdiff1d(anchor, self.columns, assume_unique=True)
        support = np.sort(np.r_[outside, self.columns[kept[word != 0]]])
        return (support, improvement, float(lower - cost)), result.status, reason

    def polish_incumbent(self, anchor, alternative):
        """Optimize the incumbent word with the same detector and logical parities."""
        local = np.isin(self.columns, anchor, assume_unique=True).astype(np.uint8)
        alternative_columns = np.flatnonzero(np.isin(self.columns, alternative, assume_unique=True))
        kept = np.union1d(self.shortlist(local, SHORTLIST), alternative_columns)
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Unrecognized options detected:", category=RuntimeWarning)
            _, word = self.solve(local, kept, False, SOLVE_SECONDS)
        if word is None or self.weights[kept] @ word >= self.weights @ local - 1e-9:
            return None
        outside = np.setdiff1d(anchor, self.columns, assume_unique=True)
        return np.sort(np.r_[outside, self.columns[kept[word != 0]]])


def _initialize(models):
    global _MODELS
    _MODELS = models
    # SciPy forwards the HiGHS thread limit to the solver.
    warnings.filterwarnings("ignore", message="Unrecognized options detected:", category=RuntimeWarning)


def _solve(job):
    bit, support, reviewed, required = job
    return _MODELS[bit].rival(support, reviewed=reviewed, required=required)


def _solve_isolated(job):

    with isolate_regional_solves():
        return _solve(job)


def _run_jobs(jobs, models, workers, solve):
    with ProcessPoolExecutor(max_workers=min(workers, len(jobs)), mp_context=get_context("spawn"),
                             initializer=_initialize, initargs=(models,)) as pool:
        return list(pool.map(solve, jobs, chunksize=4))


def challenge(h, logical, weights, anchors, eligible, relay_reviewed, model_path, *, front_gap, workers=4):
    """Return one strongest verified competing word per selected shot."""
    start = monotonic()
    eligible = np.asarray(eligible, dtype=np.int64)
    front_gap = np.asarray(front_gap)
    gap = ReadoutGap(MatchingCompletion(h, logical, weights))
    # Revisit a reviewed region when both confidence checks leave a small gap.
    uncertain = front_gap[eligible] < READOUT_GAP
    allowed = ~relay_reviewed[eligible] | uncertain[:, None]
    _, exact, match_cells = gap.margins(anchors[eligible], below=READOUT_GAP, eligible_regions=allowed)
    rows, bits = np.nonzero(allowed & (exact < READOUT_GAP))
    jobs = list(zip(eligible[rows].tolist(), bits.tolist()))
    models = {}
    with np.load(model_path, allow_pickle=False) as saved:
        for bit in np.unique(bits):
            models[bit] = ReadoutRegion(bit, saved[f"b{bit}_columns"], h, logical, weights)

    outcomes = {}
    confirmations = {}
    best = {}
    if jobs:
        spawn_jobs = []
        for row, bit in jobs:
            reviewed = bool(relay_reviewed[row, bit])
            required = reviewed and front_gap[row] <= REVIEWED_CLASS_GAP
            spawn_jobs.append((bit, anchors[row].indices, reviewed, required))
        try:
            solved = _run_jobs(spawn_jobs, models, workers, _solve)
        except BrokenProcessPool:
            solved = _run_jobs(spawn_jobs, models, workers, _solve_isolated)
        for (row, bit), (_, anchor, _, required), (result, status, reason) in zip(jobs, spawn_jobs, solved, strict=True):
            outcomes[int(status)] = outcomes.get(int(status), 0) + 1
            if result is None and required:
                support = gap.competing_support(anchor, bit)
                result = (support, float(weights[anchor].sum() - weights[support].sum()), None)
                reason = "reviewed_graphlike_start"
            confirmations[reason] = confirmations.get(reason, 0) + 1
            if result is None:
                continue
            support, improvement, advantage = result
            word = sp.csr_matrix((np.ones(len(support), np.uint8), (np.zeros(len(support), int), support)),
                                 shape=(1, h.shape[1]))
            delta = np.flatnonzero(_parity(word, logical) ^ _parity(anchors[row], logical))
            if not np.array_equal(_parity(word, h), _parity(anchors[row], h)):
                raise ValueError("Readout proposal does not reproduce the original detector syndrome")
            if not len(delta):
                continue
            if delta.tolist() != [bit]:
                raise ValueError("Readout proposal changed an unexpected logical bit")
            if row not in best or improvement > best[row]["improvement"]:
                best[row] = dict(bit=bit, support=support, improvement=improvement,
                                 shortlisted_cost_advantage=advantage, evidence=reason)
    report = dict(eligible=len(eligible), matched_cells=match_cells, regions=len(jobs),
                  reviewed_regions=sum(int(relay_reviewed[row, bit]) for row, bit in jobs),
                  challenger_shots=len(best), solver_status_counts=outcomes,
                  confirmation_counts=confirmations, elapsed_seconds=monotonic()-start,
                  readout_gap_cutoff=READOUT_GAP, min_shortlisted_cost_advantage=MIN_COST_ADVANTAGE,
                  reviewed_front_gap_cutoff=READOUT_GAP, reviewed_class_gap_cutoff=REVIEWED_CLASS_GAP)
    return best, report


def _solve_milp(args, kwargs):
    from scipy.optimize import milp

    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Unrecognized options detected:", category=RuntimeWarning)
        return milp(*args, **kwargs)


def _worker_pool():
    return ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn"),
                               initializer=faulthandler.enable)


@contextmanager
def isolate_regional_solves():
    """Run HiGHS in a worker process and retry a crashed solve with presolve off."""
    global milp

    original = milp
    pool = None
    recoveries = []

    def solve(*args, **kwargs):
        nonlocal pool
        if pool is None:
            pool = _worker_pool()
        options = kwargs["options"]
        timeout = options["time_limit"] + 35
        try:
            return pool.submit(_solve_milp, args, kwargs).result(timeout=timeout)
        except BrokenProcessPool:
            pool.shutdown(cancel_futures=True)
            pool = _worker_pool()
            backup = dict(kwargs, options=dict(options, presolve=False))
            result = pool.submit(_solve_milp, args, backup).result(timeout=timeout)
            record = dict(event="highs_native_recovery", presolve=False, status=int(result.status),
                          feasible=result.x is not None)
            recoveries.append(record)
            print(json.dumps(record), flush=True)
            return result

    milp = solve
    try:
        yield recoveries
    finally:
        milp = original
        if pool is not None:
            pool.shutdown(cancel_futures=True)
