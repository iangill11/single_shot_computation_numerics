"""Minimal CPU BP runtime used by the window T3A/C/D adapter."""

from __future__ import annotations

import ctypes
import hashlib
import os
from dataclasses import dataclass

import numpy as np


MAX_CORRECTION_WEIGHT = 128

def cpu_quality_ok(llr):
    return bool(np.isfinite(llr).all() and np.count_nonzero(llr < 0) <= MAX_CORRECTION_WEIGHT)


PHASE0_VARIANTS = (
    ("std", 1.0, 0.0, 0),
    ("rnd", 1.0, 0.0, 1_000_000),
    ("opt", 0.8, 0.0, 100_000),
    ("pes", 1.2, 0.0, 200_000),
    ("thm", 1.0, 0.2, 300_000),
)

PHASE2_VARIANTS = (
    (1.0, 0.0),
    (0.8, 0.0),
    (1.2, 0.0),
    (1.0, 0.2),
    (0.8, 0.2),
    (1.2, 0.2),
)

PHASE3_VARIANTS = (
    ("gc1", 0.8, 1000, 0.3, 0.99, None),
    ("gc2", 0.6, 1000, 0.1, 0.9, None),
    ("gc3", 0.7, 500, 0.2, 0.99, None),
    ("gc5", 0.6, 200, 0.1, 0.8, None),
    ("gc6", 1.2, 500, 0.3, 0.9, None),
    ("gc7", 1.1, 1000, 0.2, 0.9, None),
    ("gc8", 1.5, 1000, 0.2, 0.9, None),
    ("gc9", 0.5, 200, 0.2, 0.9, None),
    ("gc10", 1.1, 500, 0.3, 0.8, None),
    ("gc11", 1.3, 500, 0.0, 0.99, None),
    ("gc12", 0.5, 1000, 0.1, 0.8, None),
    ("gc13", 0.5, 1000, 0.3, 0.95, None),
)


@dataclass(frozen=True)
class T3Config:
    base_seed: int
    phase0_variants: tuple = PHASE0_VARIANTS
    phase0_iters: int = 100
    phase0_alpha_max: float = 0.99
    phase0_tau: float = 5.0
    phase0_quorum: int = 3
    phase0_seeds_per_variant: int = 2
    phase2_variants: tuple = PHASE2_VARIANTS
    phase2_runs: int = 40
    phase2_iters: int = 100
    phase2_alpha_max: float = 0.90
    phase2_tau: float = 5.0
    phase2_gamma0: float = 0.1
    phase2_gamma0_iters: int = 80
    phase2_gamma_center: float = 0.21
    phase2_gamma_width: float = 0.90
    phase2_stop_nconv: int = 5
    phase2_quorum: int = 3
    phase3_tau: float = 5.0
    phase3_single_variants: tuple = PHASE3_VARIANTS
    phase3_n_seeds_default: int = 10


G: dict = {}
B: dict = {}


def schedule_alpha(max_iter: int, alpha_max: float, tau: float) -> np.ndarray:
    return np.asarray(
        [alpha_max * (1.0 - np.exp(-(iteration + 1) / tau)) for iteration in range(max_iter)],
        dtype=np.float32,
    )


def seed32(*parts) -> int:
    payload = b"|".join(str(part).encode() for part in parts)
    return int.from_bytes(hashlib.blake2b(payload, digest_size=4).digest(), "big")


def load_checkserial_lib():
    from decoders.ccz_common.factory_tools import bp_library_path
    path = bp_library_path("checkserial_bp", "CHECKSERIAL_BP_SO")
    lib = ctypes.CDLL(path)
    lib.checkserial_bp_decode_fast.restype = None
    lib.checkserial_bp_decode_fast.argtypes = [
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.POINTER(ctypes.c_float),
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_float),
        ctypes.c_float,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    return lib


def load_relay_lib():
    from decoders.ccz_common.factory_tools import bp_library_path
    path = bp_library_path("relay_mem_bp", "RELAY_MEM_BP_SO")
    lib = ctypes.CDLL(path)
    lib.relay_mem_bp_decode.restype = None
    lib.relay_mem_bp_decode.argtypes = [
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.POINTER(ctypes.c_float),
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_float),
        ctypes.c_float,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    return lib


def init_buffers() -> None:
    variables, nnz, checks = G["n_vars"], G["nnz"], G["n_checks"]
    B.update(
        llr=np.empty(variables, dtype=np.float32),
        c2v=np.empty(nnz, dtype=np.float32),
        check_order=np.empty(checks, dtype=np.int32),
        decoding=np.empty(variables, dtype=np.uint8),
        m_prev=np.empty(variables, dtype=np.float32),
        lambda_prev=np.empty(variables, dtype=np.float32),
    )


def pool_init() -> None:
    B.clear()
    init_buffers()


def predict_update(correction: np.ndarray) -> np.ndarray:
    return np.asarray(G["update"] @ correction.astype(np.int32) % 2).ravel().astype(np.uint8)


def _residual(llr: np.ndarray, syndrome: np.ndarray) -> int:
    correction = (llr < 0).astype(np.int32)
    predicted = np.asarray(G["H_csr"] @ correction).ravel() & 1
    return int(np.count_nonzero(predicted != syndrome.astype(np.int32)))


def call_bp(syndrome, prior, iterations, alpha, seed):
    syndrome = np.ascontiguousarray(syndrome, dtype=np.uint8)
    prior = np.ascontiguousarray(prior, dtype=np.float32)
    checks, variables = G["n_checks"], G["n_vars"]
    out_iter = ctypes.c_int(0)
    out_converged = ctypes.c_int(0)
    out_residual = ctypes.c_int(0)
    G["lib"].checkserial_bp_decode_fast(
        G["h_indptr"].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
        G["h_indices"].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
        checks,
        variables,
        G["nnz"],
        syndrome.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        prior.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        iterations,
        alpha.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        ctypes.c_float(0.0),
        1,
        ctypes.c_uint(seed),
        B["llr"].ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        B["c2v"].ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        B["check_order"].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
        B["decoding"].ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        ctypes.byref(out_iter),
        ctypes.byref(out_converged),
        ctypes.byref(out_residual),
    )
    residual = _residual(B["llr"], syndrome)

    return int(residual == 0 and cpu_quality_ok(B["llr"])), residual, B["llr"].copy()


def _call_relay(syndrome, prior, iterations, alpha, seed, gamma, marginal):
    syndrome = np.ascontiguousarray(syndrome, dtype=np.uint8)
    prior = np.ascontiguousarray(prior, dtype=np.float32)
    checks, variables = G["n_checks"], G["n_vars"]
    out_iter = ctypes.c_int(0)
    out_converged = ctypes.c_int(0)
    out_residual = ctypes.c_int(0)
    float_pointer = ctypes.POINTER(ctypes.c_float)
    marginal_pointer = marginal.ctypes.data_as(float_pointer) if marginal is not None else None
    G["relay_lib"].relay_mem_bp_decode(
        G["h_indptr"].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
        G["h_indices"].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
        checks,
        variables,
        G["nnz"],
        syndrome.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        prior.ctypes.data_as(float_pointer),
        iterations,
        alpha.ctypes.data_as(float_pointer),
        ctypes.c_float(0.0),
        1,
        ctypes.c_uint(seed),
        B["llr"].ctypes.data_as(float_pointer),
        B["c2v"].ctypes.data_as(float_pointer),
        B["check_order"].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
        gamma.ctypes.data_as(float_pointer),
        marginal_pointer,
        B["m_prev"].ctypes.data_as(float_pointer),
        B["lambda_prev"].ctypes.data_as(float_pointer),
        B["decoding"].ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        ctypes.byref(out_iter),
        ctypes.byref(out_converged),
        ctypes.byref(out_residual),
    )
    residual = _residual(B["llr"], syndrome)

    return int(residual == 0 and cpu_quality_ok(B["llr"])), residual, B["llr"].copy()


def relay_bp_memory(
    syndrome,
    prior_scale,
    num_sets,
    set_iters,
    alpha,
    gamma0_iters,
    alpha0,
    gamma0,
    gamma_center,
    gamma_width,
    seed_base,
    shot_index,
    *,
    base_llr=None,
    stop_nconv=5,
    votes=None,
    quorum=1,
    tag=None,
):
    variables = G["n_vars"]
    channel_llr = G["channel_llr"]
    initial = np.ascontiguousarray(
        base_llr if base_llr is not None else channel_llr * prior_scale,
        dtype=np.float32,
    )
    rng = np.random.RandomState(seed32(seed_base, shot_index, "gamma"))
    low = gamma_center - gamma_width / 2.0
    high = gamma_center + gamma_width / 2.0
    converged = []
    best_residual, best_llr = 999999, None
    marginal = None
    convergence_count = 0
    for leg in range(num_sets + 1):
        if leg == 0:
            gamma = np.full(variables, np.float32(gamma0))
            iterations, leg_alpha = gamma0_iters, alpha0
        else:
            gamma = rng.uniform(low, high, size=variables).astype(np.float32)
            iterations, leg_alpha = set_iters, alpha
        converged_leg, residual, llr = _call_relay(
            syndrome,
            initial,
            iterations,
            leg_alpha,
            seed32(seed_base, shot_index, leg),
            gamma,
            marginal,
        )
        if converged_leg:
            correction = (llr < 0).astype(np.uint8)
            coset = tuple(predict_update(correction))
            cost = float((np.abs(channel_llr) * correction).sum())
            converged.append((correction, cost, coset))
            if votes is not None:
                vote = votes.setdefault(coset, [0, tag])
                vote[0] += 1
                if vote[0] >= quorum:
                    return converged, best_residual, best_llr, coset
            convergence_count += 1
            if convergence_count >= stop_nconv:
                break
        elif residual < best_residual:
            best_residual, best_llr = residual, llr.copy()
        marginal = llr.copy()
    return converged, best_residual, best_llr, None


__all__ = [
    "B",
    "G",
    "T3Config",
    "call_bp",
    "init_buffers",
    "load_checkserial_lib",
    "load_relay_lib",
    "pool_init",
    "predict_update",
    "relay_bp_memory",
    "schedule_alpha",
    "seed32",
]
