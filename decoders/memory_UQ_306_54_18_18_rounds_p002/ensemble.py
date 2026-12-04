"""Compact and full-check CPU ensemble for 306-qubit memory."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import os
import dataclasses
import pathlib
from typing import Optional


# Native belief propagation

@lru_cache(maxsize=1)
def load_native():
    """Build the CPU belief-propagation kernels for this process."""
    folder = TemporaryDirectory()
    for stem in ('checkserial_bp', 'relay_mem_bp'):
        output = Path(folder.name) / (stem + '.so')
        source = Path(__file__).resolve().parents[1] / 'shared' / (stem + '.c')
        subprocess.run(['cc', '-O3', '-ffast-math', '-shared', '-fPIC', source, '-o', output, '-lm'], check=True)
        os.environ[stem.upper() + '_SO'] = str(output)
    return folder


# Numerical ensemble

from decoders.shared.config import GariPipelineConfig


_G: dict = {}   # cfg, matrices, C lib, alpha schedules, LSD cache

_B: dict = {}   # per-process mutable buffers (llr, c2v, ...)

def _cfg() -> "GariPipelineConfig":
    """Accessor for the active GariPipelineConfig. Stages must call
    _install_cfg(cfg) before any helper that calls this runs."""
    return _G['cfg']

def _install_cfg(cfg) -> None:
    """Store the configuration in the module state shared by the CPU ensemble helpers."""
    _G['cfg'] = cfg

def _schedule_alpha(max_iter, alpha_max, tau):
    import numpy as np
    return np.array([alpha_max * (1.0 - np.exp(-(t + 1) / tau))
                     for t in range(max_iter)], dtype=np.float32)

def _seed32(*parts) -> int:
    """Derive a 32-bit seed for NumPy and the C BP kernel from the four-byte BLAKE2b digest of the pipe-separated inputs."""
    import hashlib
    b = b"|".join(str(p).encode() for p in parts)
    return int.from_bytes(hashlib.blake2b(b, digest_size=4).digest(), "big")

def _build_init_det_system(xyz_npz_path: str, gari_npz_path: str):
    """Build the detector system for the initialization basis."""
    import numpy as np
    import scipy.sparse as sp

    d = np.load(xyz_npz_path)
    H = sp.csr_matrix(
        (d["h_data"], d["h_indices"], d["h_indptr"]),
        shape=tuple(d["h_shape"]))
    L = sp.csr_matrix(
        (d["l_data"], d["l_indices"], d["l_indptr"]),
        shape=tuple(d["l_shape"]))
    probs = d["probs"].astype(np.float64)
    det_width = int(H.shape[0])

    g = np.load(gari_npz_path)
    required = {"gari_is_x_detector", "gari_init_basis"}
    missing = required - set(g.files)
    assert not missing, (
        f"Initialization-basis projection requires GARI fields {missing}")
    mask = g["gari_is_x_detector"].astype(bool)
    init_basis = str(g["gari_init_basis"])
    assert mask.shape[0] == det_width, (
        f"gari_is_x_detector length {mask.shape[0]} != original H rows "
        f"{det_width}; GARI npz was built from a different DEM")
    init_idx = np.where(mask if init_basis == "X" else ~mask)[0].astype(
        np.int64)

    H_rows = H[init_idx, :].tocsc()
    H_rows.sort_indices()
    L_csc = L.tocsc()
    L_csc.sort_indices()
    hi, hp = H_rows.indices, H_rows.indptr
    li, lp = L_csc.indices, L_csc.indptr

    groups: dict = {}        # (h_sig, l_sig) -> merged column index
    merged_p: list = []
    merged_h: list = []
    merged_l: list = []
    for j in range(H.shape[1]):
        h_sig = tuple(hi[hp[j]:hp[j + 1]])
        l_sig = tuple(li[lp[j]:lp[j + 1]])
        if not h_sig and not l_sig:
            continue
        k = groups.get((h_sig, l_sig))
        p = float(probs[j])
        if k is None:
            groups[(h_sig, l_sig)] = len(merged_p)
            merged_p.append(p)
            merged_h.append(h_sig)
            merged_l.append(l_sig)
        else:
            q = merged_p[k]
            merged_p[k] = q * (1.0 - p) + p * (1.0 - q)

    n_merged = len(merged_p)

    def _csc_from_sigs(sigs, n_rows):
        lens = np.fromiter((len(s) for s in sigs), dtype=np.int64,
                           count=n_merged)
        indptr = np.concatenate([[0], np.cumsum(lens)]).astype(np.int32)
        indices = np.fromiter(
            (r for s in sigs for r in s), dtype=np.int32, count=int(lens.sum()))
        data = np.ones(int(lens.sum()), dtype=np.uint8)
        return sp.csc_matrix((data, indices, indptr),
                             shape=(n_rows, n_merged)).tocsr()

    H_init = _csc_from_sigs(merged_h, len(init_idx))
    L_init = _csc_from_sigs(merged_l, int(L.shape[0]))
    priors = np.asarray(merged_p, dtype=np.float64)
    dc_pad = int(np.diff(H_init.indptr).max())
    dv_pad = int(np.diff(H_init.tocsc().indptr).max())
    return H_init, L_init, priors, init_idx, det_width, dc_pad, dv_pad

def _load_lib():
    import ctypes
    from decoders.ccz_common.factory_tools import bp_library_path
    so_path = bp_library_path("checkserial_bp", "CHECKSERIAL_BP_SO")
    lib = ctypes.CDLL(so_path)
    lib.checkserial_bp_decode_fast.restype = None
    lib.checkserial_bp_decode_fast.argtypes = [
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.POINTER(ctypes.c_uint8), ctypes.POINTER(ctypes.c_float),
        ctypes.c_int, ctypes.POINTER(ctypes.c_float),
        ctypes.c_float, ctypes.c_int, ctypes.c_uint,
        ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_uint8),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    return lib

def _load_relay_lib():
    """Load the native relay belief-propagation library."""
    import ctypes
    from decoders.ccz_common.factory_tools import bp_library_path
    so_path = bp_library_path("relay_mem_bp", "RELAY_MEM_BP_SO")
    lib = ctypes.CDLL(so_path)
    lib.relay_mem_bp_decode.restype = None
    lib.relay_mem_bp_decode.argtypes = [
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.POINTER(ctypes.c_uint8), ctypes.POINTER(ctypes.c_float),
        ctypes.c_int, ctypes.POINTER(ctypes.c_float),
        ctypes.c_float, ctypes.c_int, ctypes.c_uint,
        ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_int),
        # relay-memory: gamma, m_init, m_prev, lambda_prev
        ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    return lib

def _ensure_init(matrices_npz_path: str) -> None:
    """Load the matrices and native BP library on first use in this process."""
    if _G.get('_ready'):
        return
    saved_cfg = _G.get('cfg')
    if saved_cfg is None:
        raise RuntimeError(
            "_ensure_init called before _G['cfg'] was set; each stage must "
            "do _G['cfg'] = cfg at entry before calling helpers.")
    _G.clear()
    _G['cfg'] = saved_cfg
    import numpy as np
    import scipy.sparse as sp

    d = np.load(matrices_npz_path)
    required = {"h_data", "h_indices", "h_indptr", "h_shape",
                "probs", "l_data", "l_indices", "l_indptr", "l_shape"}
    missing = required - set(d.files)
    assert not missing, f"matrices npz missing keys: {missing}"

    # matrices npz is saved as CSR (h_indptr length = n_rows+1); build CSR
    # first and convert to CSC.
    H_csr = sp.csr_matrix(
        (d['h_data'].astype(np.uint8), d['h_indices'].astype(np.int32),
         d['h_indptr'].astype(np.int32)), shape=tuple(d['h_shape']))
    H_csc = H_csr.tocsc()
    probs = d['probs'].astype(np.float64)
    channel_llr = np.log((1.0 - probs) / probs).astype(np.float32)
    L_csr = sp.csr_matrix(
        (d['l_data'].astype(np.uint8), d['l_indices'].astype(np.int32),
         d['l_indptr'].astype(np.int32)), shape=tuple(d['l_shape']))
    n_checks, n_vars = H_csr.shape

    cfg = saved_cfg
    # GARI npz: detector rows come first, then zero-syndrome consistency
    # rows. Stage artifacts stay n_det_rows wide; _pad_synd() zero-extends
    # at the decode boundary.
    required_gari = {"gari_n_detectors", "gari_relevant_rows",
                     "gari_relevant_priors", "gari_col_block_bounds",
                     "gari_answer_block"}
    missing_gari = required_gari - set(d.files)
    assert not missing_gari, (
        f"Missing GARI matrix fields: {missing_gari}")
    n_det_rows = int(d["gari_n_detectors"])

    # ---- relevant-half acceptance bundle (the GARI accept rule) ----------
    # accept  <=> H[rel_rows] @ corr == syndrome[rel_rows]  (D_X·ē_Z = s_X)
    # weight  = sum over the answer block of |combined-prior llr| — the aux
    #           blocks of a half-accepted correction are NOT guaranteed
    #           consistent, so cost/min-weight must never read them.
    rel_rows = d["gari_relevant_rows"].astype(np.int64)
    H_rel = H_csr[rel_rows]
    rel_p = np.clip(d["gari_relevant_priors"].astype(np.float64),
                    1e-300, 0.5 - 1e-12)
    cb = d["gari_col_block_bounds"]
    answer_block = str(d["gari_answer_block"])
    block_idx = {"eZ": 0, "eX": 1, "eY": 2, "ebarZ": 3, "ebarX": 4}[answer_block]
    ans_lo, ans_hi = int(cb[block_idx]), int(cb[block_idx + 1])
    weight_llr = np.zeros(n_vars, dtype=np.float32)
    weight_llr[ans_lo:ans_hi] = np.abs(
        np.log((1.0 - rel_p) / rel_p)).astype(np.float32)

    _G.update({
        'lib': _load_lib(),
        'relay_lib': _load_relay_lib(),
        'H_csr': H_csr, 'H_csc': H_csc, 'L_csr': L_csr,
        'H_csr_T': H_csr.T.tocsr(),     # relay BP "near unsat-check" mask
        'h_indptr': np.ascontiguousarray(H_csr.indptr, dtype=np.int32),
        'h_indices': np.ascontiguousarray(H_csr.indices, dtype=np.int32),
        'probs': probs,
        'channel_llr': np.ascontiguousarray(channel_llr),
        'n_checks': n_checks, 'n_vars': n_vars, 'nnz': H_csr.nnz,
        'n_det_rows': n_det_rows, 'synd_pad': n_checks - n_det_rows,
        'rel_rows': rel_rows, 'H_rel': H_rel, 'weight_llr': weight_llr,
        'alpha_phase0': _schedule_alpha(cfg.phase0_iters, cfg.phase0_alpha_max, cfg.phase0_tau),
        'alpha_phase2': _schedule_alpha(cfg.phase2_iters, cfg.phase2_alpha_max, cfg.phase2_tau),
        '_ready': True,
    })

def _init_buffers() -> None:
    """Allocate per-process mutable buffers. Called once per subprocess."""
    import numpy as np
    nv, nnz, nc = _G['n_vars'], _G['nnz'], _G['n_checks']
    _B.update({
        'llr': np.empty(nv, dtype=np.float32),
        'c2v': np.empty(nnz, dtype=np.float32),
        'check_order': np.empty(nc, dtype=np.int32),
        'decoding': np.empty(nv, dtype=np.uint8),
        # relay-memory scratch (relay_mem_bp_decode)
        'm_prev': np.empty(nv, dtype=np.float32),
        'lambda_prev': np.empty(nv, dtype=np.float32),
    })

def _pool_init():
    """Subprocess initializer: clear and re-allocate mutable buffers."""
    _B.clear()
    _init_buffers()

def _pad_synd(syndrome):
    """Zero-extend a detector-space syndrome to the decode width (GARI
    consistency rows expect zero syndrome bits). Idempotent: no-op when the
    syndrome already has n_checks bits."""
    import numpy as np
    if not _G['synd_pad'] or syndrome.shape[-1] == _G['n_checks']:
        return syndrome
    return np.ascontiguousarray(np.concatenate(
        [syndrome, np.zeros(_G['synd_pad'], dtype=syndrome.dtype)]))

def _rel_residual(llr, syndrome):
    """Count the relevant rows where the hard decision disagrees with the syndrome. A zero count satisfies the GARI acceptance rule for the answer block."""
    import numpy as np
    corr = (llr < 0).astype(np.int32)
    pred = np.asarray(_G['H_rel'] @ corr).ravel() & 1
    return int(np.count_nonzero(
        pred != syndrome[_G['rel_rows']].astype(np.int32)))

def _call_bp(syndrome, prior, iter_count, alpha, seed):
    """Wrap the C checkserial_bp_decode_fast kernel.

    GARI half-acceptance: the kernel's internal stop is full-row, so on a
    kernel-NC result we re-test the final hard decision against the
    relevant rows only and accept if they are satisfied. The returned
    residual is the RELEVANT-row unsat count (the NC-ranking signal)."""
    import ctypes
    lib = _G['lib']
    syndrome = _pad_synd(syndrome)
    nc, nv = _G['n_checks'], _G['n_vars']
    oi = ctypes.c_int(0)
    oc = ctypes.c_int(0)
    orr = ctypes.c_int(0)
    lib.checkserial_bp_decode_fast(
        _G['h_indptr'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
        _G['h_indices'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
        nc, nv, _G['nnz'],
        syndrome.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        prior.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        iter_count, alpha.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        ctypes.c_float(0.0), 1, ctypes.c_uint(seed),
        _B['llr'].ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        _B['c2v'].ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        _B['check_order'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
        _B['decoding'].ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        ctypes.byref(oi), ctypes.byref(oc), ctypes.byref(orr),
    )
    if oc.value:
        return 1, 0, _B['llr'].copy()
    # GARI half-acceptance on the final hard decision (see _rel_residual).
    rel_res = _rel_residual(_B['llr'], syndrome)
    return (1 if rel_res == 0 else 0), rel_res, _B['llr'].copy()

def _call_relay_bp(syndrome, prior, iter_count, alpha, seed, gamma, m_init):
    """Call the native belief-propagation kernel with the supplied marginal."""
    import ctypes
    lib = _G['relay_lib']
    syndrome = _pad_synd(syndrome)
    nc, nv = _G['n_checks'], _G['n_vars']
    oi = ctypes.c_int(0)
    oc = ctypes.c_int(0)
    orr = ctypes.c_int(0)
    P_F = ctypes.POINTER(ctypes.c_float)
    g_ptr = gamma.ctypes.data_as(P_F) if gamma is not None else None
    mi_ptr = m_init.ctypes.data_as(P_F) if m_init is not None else None
    lib.relay_mem_bp_decode(
        _G['h_indptr'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
        _G['h_indices'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
        nc, nv, _G['nnz'],
        syndrome.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        prior.ctypes.data_as(P_F),
        iter_count, alpha.ctypes.data_as(P_F),
        ctypes.c_float(0.0), 1, ctypes.c_uint(seed),
        _B['llr'].ctypes.data_as(P_F),
        _B['c2v'].ctypes.data_as(P_F),
        _B['check_order'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
        g_ptr, mi_ptr,
        _B['m_prev'].ctypes.data_as(P_F),
        _B['lambda_prev'].ctypes.data_as(P_F),
        _B['decoding'].ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        ctypes.byref(oi), ctypes.byref(oc), ctypes.byref(orr),
    )
    if oc.value:
        return 1, 0, _B['llr'].copy()
    # GARI half-acceptance on the final hard decision (see _rel_residual).
    rel_res = _rel_residual(_B['llr'], syndrome)
    return (1 if rel_res == 0 else 0), rel_res, _B['llr'].copy()

def _relay_bp_mem(syndrome, prior_scale, num_sets, set_iters, alpha,
                  gamma0_iters, alpha0, gamma0, gamma_center, gamma_width,
                  seed_base, shot_idx, base_llr=None, stop_nconv=5,
                  votes=None, quorum=1, tag=None):
    """Run relay belief propagation with per-iteration memory and a warm-start marginal."""
    import numpy as np
    nv = _G['n_vars']
    channel_llr = _G['channel_llr']
    Lambda0 = np.ascontiguousarray(
        base_llr if base_llr is not None else channel_llr * prior_scale,
        dtype=np.float32)
    rng = np.random.RandomState(_seed32(seed_base, shot_idx, "gamma"))
    lo = gamma_center - gamma_width / 2.0
    hi = gamma_center + gamma_width / 2.0

    converged = []
    best_res, best_llr = 999999, None
    m_init = None  # leg 0 cold start
    n_conv = 0
    for leg in range(num_sets + 1):
        if leg == 0:
            gamma = np.full(nv, np.float32(gamma0))
            iters, a = gamma0_iters, alpha0
        else:
            gamma = rng.uniform(lo, hi, size=nv).astype(np.float32)
            iters, a = set_iters, alpha
        seed = _seed32(seed_base, shot_idx, leg)
        conv, res, llr = _call_relay_bp(syndrome, Lambda0, iters, a, seed,
                                        gamma, m_init)
        if conv:
            corr = (llr < 0).astype(np.uint8)
            coset = tuple(_predict_obs(corr))
            converged.append((corr, _correction_cost(corr), coset))
            if votes is not None:
                v = votes.setdefault(coset, [0, tag])
                v[0] += 1
                if v[0] >= quorum:
                    return converged, best_res, best_llr, coset
            n_conv += 1
            if n_conv >= stop_nconv:
                break
        elif res < best_res:
            best_res, best_llr = res, llr.copy()
        m_init = llr.copy()  # marginal warm-start for the next leg
    return converged, best_res, best_llr, None

def _predict_obs(correction):
    """Predicted logical-flip vector L @ c % 2 as uint8."""
    import numpy as np
    L = _G['L_csr']
    return np.asarray(
        L @ correction.astype(np.int32) % 2).ravel().astype(np.uint8)

def _correction_cost(correction):
    """LLR-weighted Hamming cost over the GARI ANSWER BLOCK ONLY:
    sum(weight_llr[i]) over bits where correction[i] == 1. weight_llr is the
    |combined ē-block prior llr| at the answer columns and 0 elsewhere
    (built in _ensure_init) — under half-acceptance the auxiliary blocks of
    a correction are not guaranteed consistent, so they must not be costed."""
    import numpy as np
    return float(
        (_G['weight_llr'].astype(np.float64) * correction).sum())

def _tier0_quorum_candidate(syndrome, gid, nv, channel_llr, cfg):
    """Return the truth-blind T3A quorum coset and label, or ``(None, None)``.

    This is the phase-0 quorum branch above without truth classification. It
    exists so the paired T3 gate can compare independently produced cosets
    before any result is accepted.
    """
    import numpy as np
    if not cfg.phase0_require_quorum:
        raise RuntimeError("paired T3 requires phase0_require_quorum")
    alpha0 = _G['alpha_phase0']
    quorum = int(cfg.phase0_quorum)
    votes = {}
    for vi, (label, scale, noise_std, seed_offset) in enumerate(
            cfg.phase0_variants):
        for si in range(int(cfg.phase0_seeds_per_variant)):
            seed = (_seed32(cfg.base_seed, "phase0", seed_offset, gid, vi)
                    if si == 0 else
                    _seed32(cfg.base_seed, "phase0", seed_offset, gid, vi,
                            "quorum_replica", si))
            if noise_std > 0:
                rng = np.random.default_rng(seed)
                noise = rng.normal(0, noise_std, size=nv).astype(np.float32)
                prior = np.ascontiguousarray(
                    channel_llr * scale * (1.0 + noise))
            else:
                prior = np.ascontiguousarray(channel_llr * scale)
            conv, _residual, llr = _call_bp(
                syndrome, prior, cfg.phase0_iters, alpha0, seed)
            if not conv:
                continue
            obs_pred = _predict_obs((llr < 0).astype(np.uint8))
            key = tuple(int(value) for value in obs_pred)
            votes[key] = votes.get(key, 0) + 1
            if votes[key] >= quorum:
                return obs_pred, f"T3A_q{quorum}_{label}_s{si}"
    return None, None

def _tier2_quorum_candidate(syndrome, gid, nv, channel_llr, cfg):
    """Return the truth-blind protected T3C quorum coset and label."""
    import numpy as np
    if not cfg.phase2_use_memory or int(cfg.phase2_quorum) < 2:
        raise RuntimeError("paired T3 requires protected phase2 quorum")
    alpha2 = _G['alpha_phase2']
    alpha0 = _schedule_alpha(
        cfg.phase2_gamma0_iters, cfg.phase2_alpha_max, cfg.phase2_tau)
    quorum = int(cfg.phase2_quorum)
    stop_nconv = max(int(cfg.phase2_stop_nconv), quorum)
    votes = {}
    for pi, (prior_scale, noise_std) in enumerate(cfg.phase2_variants):
        base_llr = None
        if noise_std > 0:
            rng = np.random.default_rng(
                _seed32(cfg.base_seed, "phase2_noise", pi, gid))
            noise = rng.normal(0, noise_std, size=nv).astype(np.float32)
            base_llr = np.ascontiguousarray(
                channel_llr * prior_scale * (1.0 + noise))
        seed_base = _seed32(cfg.base_seed, "phase2_mem", pi)
        tag = (f"T3C_p{prior_scale}" if noise_std == 0
               else f"T3C_p{prior_scale}_t{noise_std}")
        _conv, _res, _llr, hit = _relay_bp_mem(
            syndrome, prior_scale, cfg.phase2_runs, cfg.phase2_iters,
            alpha2, cfg.phase2_gamma0_iters, alpha0, cfg.phase2_gamma0,
            cfg.phase2_gamma_center, cfg.phase2_gamma_width,
            seed_base, gid, base_llr=base_llr, stop_nconv=stop_nconv,
            votes=votes, quorum=quorum, tag=tag)
        if hit is not None:
            return np.asarray(hit, dtype=np.uint8), votes[hit][1]
    return None, None
