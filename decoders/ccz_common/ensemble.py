"""CPU belief propagation and ordered statistics ensemble for factory recovery."""
import dataclasses, json, os, pathlib, time
from typing import Optional
import numpy as np
_G, _B = {}, {}
from decoders.shared.config import GariPipelineConfig, _DEFAULT_PHASE3_SINGLE_VARIANTS

def _cfg() -> 'GariPipelineConfig':
    """Accessor for the active GariPipelineConfig. Stages must call
    _install_cfg(cfg) before any helper that calls this runs."""
    return _G['cfg']

def _install_cfg(cfg) -> None:
    """Store the configuration in the module state shared by the CPU ensemble helpers."""
    _G['cfg'] = cfg

def _schedule_alpha(max_iter, alpha_max, tau):
    import numpy as np
    return np.array([alpha_max * (1.0 - np.exp(-(t + 1) / tau)) for t in range(max_iter)], dtype=np.float32)

def _seed32(*parts) -> int:
    """Derive a 32-bit seed for NumPy and the C BP kernel from the four-byte BLAKE2b digest of the pipe-separated inputs."""
    import hashlib
    b = b'|'.join((str(p).encode() for p in parts))
    return int.from_bytes(hashlib.blake2b(b, digest_size=4).digest(), 'big')

def _load_lib():
    import ctypes
    from decoders.ccz_common.factory_tools import bp_library_path
    so_path = bp_library_path("checkserial_bp", "CHECKSERIAL_BP_SO")
    lib = ctypes.CDLL(so_path)
    lib.checkserial_bp_decode_fast.restype = None
    lib.checkserial_bp_decode_fast.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int), ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_uint8), ctypes.POINTER(ctypes.c_float), ctypes.c_int, ctypes.POINTER(ctypes.c_float), ctypes.c_float, ctypes.c_int, ctypes.c_uint, ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_uint8), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
    return lib

def _load_relay_lib():
    """Load the native relay belief-propagation library."""
    import ctypes
    from decoders.ccz_common.factory_tools import bp_library_path
    so_path = bp_library_path("relay_mem_bp", "RELAY_MEM_BP_SO")
    lib = ctypes.CDLL(so_path)
    lib.relay_mem_bp_decode.restype = None
    lib.relay_mem_bp_decode.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int), ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_uint8), ctypes.POINTER(ctypes.c_float), ctypes.c_int, ctypes.POINTER(ctypes.c_float), ctypes.c_float, ctypes.c_int, ctypes.c_uint, ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_uint8), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
    return lib

def _init_buffers() -> None:
    """Allocate per-process mutable buffers. Called once per subprocess."""
    import numpy as np
    nv, nnz, nc = (_G['n_vars'], _G['nnz'], _G['n_checks'])
    _B.update({'llr': np.empty(nv, dtype=np.float32), 'c2v': np.empty(nnz, dtype=np.float32), 'check_order': np.empty(nc, dtype=np.int32), 'decoding': np.empty(nv, dtype=np.uint8), 'm_prev': np.empty(nv, dtype=np.float32), 'lambda_prev': np.empty(nv, dtype=np.float32)})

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
    return np.ascontiguousarray(np.concatenate([syndrome, np.zeros(_G['synd_pad'], dtype=syndrome.dtype)]))

def _rel_residual(llr, syndrome):
    """Count the relevant rows where the hard decision disagrees with the syndrome. A zero count satisfies the GARI acceptance rule for the answer block."""
    import numpy as np
    corr = (llr < 0).astype(np.int32)
    pred = np.asarray(_G['H_rel'] @ corr).ravel() & 1
    return int(np.count_nonzero(pred != syndrome[_G['rel_rows']].astype(np.int32)))

def _call_bp(syndrome, prior, iter_count, alpha, seed):
    """Wrap the C checkserial_bp_decode_fast kernel.

    GARI half-acceptance: the kernel's internal stop is full-row, so on a
    kernel-NC result we re-test the final hard decision against the
    relevant rows only and accept if they are satisfied. The returned
    residual is the RELEVANT-row unsat count (the NC-ranking signal)."""
    import ctypes
    lib = _G['lib']
    syndrome = _pad_synd(syndrome)
    nc, nv = (_G['n_checks'], _G['n_vars'])
    oi = ctypes.c_int(0)
    oc = ctypes.c_int(0)
    orr = ctypes.c_int(0)
    lib.checkserial_bp_decode_fast(_G['h_indptr'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)), _G['h_indices'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)), nc, nv, _G['nnz'], syndrome.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)), prior.ctypes.data_as(ctypes.POINTER(ctypes.c_float)), iter_count, alpha.ctypes.data_as(ctypes.POINTER(ctypes.c_float)), ctypes.c_float(0.0), 1, ctypes.c_uint(seed), _B['llr'].ctypes.data_as(ctypes.POINTER(ctypes.c_float)), _B['c2v'].ctypes.data_as(ctypes.POINTER(ctypes.c_float)), _B['check_order'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)), _B['decoding'].ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)), ctypes.byref(oi), ctypes.byref(oc), ctypes.byref(orr))
    if oc.value:
        return (1, 0, _B['llr'].copy())
    rel_res = _rel_residual(_B['llr'], syndrome)
    return (1 if rel_res == 0 else 0, rel_res, _B['llr'].copy())

def _call_relay_bp(syndrome, prior, iter_count, alpha, seed, gamma, m_init):
    """Call the native belief-propagation kernel with the supplied marginal."""
    import ctypes
    lib = _G['relay_lib']
    syndrome = _pad_synd(syndrome)
    nc, nv = (_G['n_checks'], _G['n_vars'])
    oi = ctypes.c_int(0)
    oc = ctypes.c_int(0)
    orr = ctypes.c_int(0)
    P_F = ctypes.POINTER(ctypes.c_float)
    g_ptr = gamma.ctypes.data_as(P_F) if gamma is not None else None
    mi_ptr = m_init.ctypes.data_as(P_F) if m_init is not None else None
    lib.relay_mem_bp_decode(_G['h_indptr'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)), _G['h_indices'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)), nc, nv, _G['nnz'], syndrome.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)), prior.ctypes.data_as(P_F), iter_count, alpha.ctypes.data_as(P_F), ctypes.c_float(0.0), 1, ctypes.c_uint(seed), _B['llr'].ctypes.data_as(P_F), _B['c2v'].ctypes.data_as(P_F), _B['check_order'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)), g_ptr, mi_ptr, _B['m_prev'].ctypes.data_as(P_F), _B['lambda_prev'].ctypes.data_as(P_F), _B['decoding'].ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)), ctypes.byref(oi), ctypes.byref(oc), ctypes.byref(orr))
    if oc.value:
        return (1, 0, _B['llr'].copy())
    rel_res = _rel_residual(_B['llr'], syndrome)
    return (1 if rel_res == 0 else 0, rel_res, _B['llr'].copy())

def _relay_bp_mem(syndrome, prior_scale, num_sets, set_iters, alpha, gamma0_iters, alpha0, gamma0, gamma_center, gamma_width, seed_base, shot_idx, base_llr=None, stop_nconv=5, votes=None, quorum=1, tag=None):
    """Run relay belief propagation with per-iteration memory and a warm-start marginal."""
    import numpy as np
    nv = _G['n_vars']
    channel_llr = _G['channel_llr']
    Lambda0 = np.ascontiguousarray(base_llr if base_llr is not None else channel_llr * prior_scale, dtype=np.float32)
    rng = np.random.RandomState(_seed32(seed_base, shot_idx, 'gamma'))
    lo = gamma_center - gamma_width / 2.0
    hi = gamma_center + gamma_width / 2.0
    converged = []
    best_res, best_llr = (999999, None)
    m_init = None
    n_conv = 0
    for leg in range(num_sets + 1):
        if leg == 0:
            gamma = np.full(nv, np.float32(gamma0))
            iters, a = (gamma0_iters, alpha0)
        else:
            gamma = rng.uniform(lo, hi, size=nv).astype(np.float32)
            iters, a = (set_iters, alpha)
        seed = _seed32(seed_base, shot_idx, leg)
        conv, res, llr = _call_relay_bp(syndrome, Lambda0, iters, a, seed, gamma, m_init)
        if conv:
            corr = (llr < 0).astype(np.uint8)
            coset = tuple(_predict_obs(corr))
            converged.append((corr, _correction_cost(corr), coset))
            if votes is not None:
                v = votes.setdefault(coset, [0, tag])
                v[0] += 1
                if v[0] >= quorum:
                    return (converged, best_res, best_llr, coset)
            n_conv += 1
            if n_conv >= stop_nconv:
                break
        elif res < best_res:
            best_res, best_llr = (res, llr.copy())
        m_init = llr.copy()
    return (converged, best_res, best_llr, None)

def _relay_bp(syndrome, prior_scale, n_runs, iter_per_run, alpha, seed_base, shot_idx, base_llr=None):
    """Multi-leg relay BP: each leg uses the previous leg's posterior re-mixed
    with the channel prior via per-variable random gamma weights.

    Returns (converged: bool, correction or None, best_residual: int, best_llr).
    """
    import numpy as np
    nv = _G['n_vars']
    H_csr, H_csr_T = (_G['H_csr'], _G['H_csr'].T.tocsr())
    channel_llr = _G['channel_llr']
    syndrome = _pad_synd(syndrome)
    scaled_llr = base_llr if base_llr is not None else channel_llr * prior_scale
    current_prior = scaled_llr.copy()
    rng = np.random.RandomState(_seed32(seed_base, shot_idx, 'gamma'))
    best_res, best_llr = (999999, None)
    for run in range(n_runs):
        seed = _seed32(seed_base, shot_idx, run)
        if run == 0:
            run_prior = current_prior.copy()
        else:
            pred_dec = (current_prior < 0).astype(np.uint8)
            pred_synd = np.asarray(H_csr @ pred_dec.astype(np.int32) % 2).ravel().astype(np.uint8)
            unsat = (pred_synd != syndrome).astype(np.float32)
            near_unsat = np.asarray(H_csr_T @ unsat).ravel()
            near_mask = near_unsat > 0.5
            gamma_wide = rng.uniform(0.0, 6.0, size=nv).astype(np.float32)
            gamma_narrow = rng.uniform(0.5, 1.5, size=nv).astype(np.float32)
            gamma = np.where(near_mask, gamma_wide, gamma_narrow)
            clipped_prior = np.clip(current_prior, -1e+30, 1e+30)
            run_prior = scaled_llr + (clipped_prior - scaled_llr) * gamma
        conv, res, llr = _call_bp(syndrome, run_prior, iter_per_run, alpha, seed)
        if conv:
            return (True, (llr < 0).astype(np.uint8), 0, llr)
        if res < best_res:
            best_res, best_llr = (res, llr.copy())
        current_prior = llr.copy()
    return (False, None, best_res, best_llr)

def _predict_obs(correction):
    """Predicted logical-flip vector L @ c % 2 as uint8."""
    import numpy as np
    L = _G['L_csr']
    return np.asarray(L @ correction.astype(np.int32) % 2).ravel().astype(np.uint8)

def _correction_cost(correction):
    """LLR-weighted Hamming cost over the GARI ANSWER BLOCK ONLY:
    sum(weight_llr[i]) over bits where correction[i] == 1. weight_llr is the
    |combined ē-block prior llr| at the answer columns and 0 elsewhere
    (built in _ensure_init) — under half-acceptance the auxiliary blocks of
    a correction are not guaranteed consistent, so they must not be costed."""
    import numpy as np
    return float((_G['weight_llr'].astype(np.float64) * correction).sum())

def _check_obs(correction, true_obs):
    """Return whether the predicted observables (L @ c modulo 2) differ from true_obs."""
    import numpy as np
    obs_pred = _predict_obs(correction)
    return bool(np.any(obs_pred != true_obs))

def _le_split_from_obs(obs_pred, true_obs, n_meas):
    """Per-shot LE classification for the measured/unmeasured observable split.

    Returns ``(le_measured, le_unmeasured)`` bools: did any observable in rows
    ``[:n_meas]`` (measured/time-like) disagree with truth, and did any in rows
    ``[n_meas:]`` (surviving/unmeasured) disagree. ``le_measured or
    le_unmeasured`` equals the usual total-LE bool. Caller guards on
    ``n_meas > 0``."""
    import numpy as np
    diff = np.asarray(obs_pred, np.uint8) != np.asarray(true_obs, np.uint8)
    return (bool(diff[:n_meas].any()), bool(diff[n_meas:].any()))

def _classify_obs(obs_pred, true_obs):
    """Return ``(le_bool, le_class)`` from a predicted observable vector.

    ``le_class`` is a 2-bit mask: bit0 = a measured (row [:n]) observable
    failed, bit1 = an unmeasured (row [n:]) observable failed, where
    ``n = cfg.n_measured_observables``. When n == 0 the class is always 0
    (no split requested) and only the total ``le_bool`` is meaningful."""
    import numpy as np
    obs_pred = np.asarray(obs_pred, np.uint8)
    true_obs = np.asarray(true_obs, np.uint8)
    le = bool(np.any(obs_pred != true_obs))
    n_meas = int(_cfg().n_measured_observables)
    if n_meas <= 0:
        return (le, 0)
    m, u = _le_split_from_obs(obs_pred, true_obs, n_meas)
    return (le, int(m) | int(u) << 1)

def _check_obs_classified(correction, true_obs):
    """``(le_bool, le_class)`` for a correction (predicts obs first)."""
    return _classify_obs(_predict_obs(correction), true_obs)

def _tier0_step(syndrome, true_obs, gid, nv, channel_llr, cfg):
    """T3A — Tier 0 / P0. 5 standalone variants × phase0_iters.

    The default path returns on the first converged variant.  The optional
    quorum path returns only when one predicted observable coset reaches the
    configured vote count.  Both return ``(status, label, le, le_class)``.
    Tier-0 NC posteriors are not accumulated."""
    import numpy as np
    alpha0 = _G['alpha_phase0']
    iters0 = cfg.phase0_iters
    if not getattr(cfg, 'phase0_require_quorum', False):
        for vi, (label, scale, noise_std, seed_offset) in enumerate(cfg.phase0_variants):
            seed = _seed32(cfg.base_seed, 'phase0', seed_offset, gid, vi)
            if noise_std > 0:
                rng = np.random.default_rng(seed)
                noise = rng.normal(0, noise_std, size=nv).astype(np.float32)
                prior = np.ascontiguousarray(channel_llr * scale * (1.0 + noise))
            else:
                prior = np.ascontiguousarray(channel_llr * scale)
            conv, _residual, llr = _call_bp(syndrome, prior, iters0, alpha0, seed)
            if conv:
                correction = (llr < 0).astype(np.uint8)
                le, le_class = _check_obs_classified(correction, true_obs)
                return ('solved', f'T3A_{label}', le, le_class)
        return ('nc', None, None, 0)
    quorum = int(cfg.phase0_quorum)
    seeds_per_variant = int(cfg.phase0_seeds_per_variant)
    votes = {}
    for vi, (label, scale, noise_std, seed_offset) in enumerate(cfg.phase0_variants):
        for si in range(seeds_per_variant):
            seed = _seed32(cfg.base_seed, 'phase0', seed_offset, gid, vi) if si == 0 else _seed32(cfg.base_seed, 'phase0', seed_offset, gid, vi, 'quorum_replica', si)
            if noise_std > 0:
                rng = np.random.default_rng(seed)
                noise = rng.normal(0, noise_std, size=nv).astype(np.float32)
                prior = np.ascontiguousarray(channel_llr * scale * (1.0 + noise))
            else:
                prior = np.ascontiguousarray(channel_llr * scale)
            conv, _residual, llr = _call_bp(syndrome, prior, iters0, alpha0, seed)
            if not conv:
                continue
            correction = (llr < 0).astype(np.uint8)
            obs_pred = _predict_obs(correction)
            coset_key = obs_pred.tobytes()
            votes[coset_key] = votes.get(coset_key, 0) + 1
            if votes[coset_key] >= quorum:
                le, le_class = _classify_obs(obs_pred, true_obs)
                return ('solved', f'T3A_q{quorum}_{label}_s{si}', le, le_class)
    return ('nc', None, None, 0)

def _tier0_quorum_candidate(syndrome, gid, nv, channel_llr, cfg):
    """Return the truth-blind T3A quorum coset and label, or ``(None, None)``.

    This is the phase-0 quorum branch above without truth classification. It
    exists so the paired T3 gate can compare independently produced cosets
    before any result is accepted.
    """
    import numpy as np
    if not cfg.phase0_require_quorum:
        raise RuntimeError('paired T3 requires phase0_require_quorum')
    alpha0 = _G['alpha_phase0']
    quorum = int(cfg.phase0_quorum)
    votes = {}
    for vi, (label, scale, noise_std, seed_offset) in enumerate(cfg.phase0_variants):
        for si in range(int(cfg.phase0_seeds_per_variant)):
            seed = _seed32(cfg.base_seed, 'phase0', seed_offset, gid, vi) if si == 0 else _seed32(cfg.base_seed, 'phase0', seed_offset, gid, vi, 'quorum_replica', si)
            if noise_std > 0:
                rng = np.random.default_rng(seed)
                noise = rng.normal(0, noise_std, size=nv).astype(np.float32)
                prior = np.ascontiguousarray(channel_llr * scale * (1.0 + noise))
            else:
                prior = np.ascontiguousarray(channel_llr * scale)
            conv, _residual, llr = _call_bp(syndrome, prior, cfg.phase0_iters, alpha0, seed)
            if not conv:
                continue
            obs_pred = _predict_obs((llr < 0).astype(np.uint8))
            key = tuple((int(value) for value in obs_pred))
            votes[key] = votes.get(key, 0) + 1
            if votes[key] >= quorum:
                return (obs_pred, f'T3A_q{quorum}_{label}_s{si}')
    return (None, None)

def _tier2_quorum_candidate(syndrome, gid, nv, channel_llr, cfg):
    """Return the truth-blind protected T3C quorum coset and label."""
    import numpy as np
    if not cfg.phase2_use_memory or int(cfg.phase2_quorum) < 2:
        raise RuntimeError('paired T3 requires protected phase2 quorum')
    alpha2 = _G['alpha_phase2']
    alpha0 = _schedule_alpha(cfg.phase2_gamma0_iters, cfg.phase2_alpha_max, cfg.phase2_tau)
    quorum = int(cfg.phase2_quorum)
    stop_nconv = max(int(cfg.phase2_stop_nconv), quorum)
    votes = {}
    for pi, (prior_scale, noise_std) in enumerate(cfg.phase2_variants):
        base_llr = None
        if noise_std > 0:
            rng = np.random.default_rng(_seed32(cfg.base_seed, 'phase2_noise', pi, gid))
            noise = rng.normal(0, noise_std, size=nv).astype(np.float32)
            base_llr = np.ascontiguousarray(channel_llr * prior_scale * (1.0 + noise))
        seed_base = _seed32(cfg.base_seed, 'phase2_mem', pi)
        tag = f'T3C_p{prior_scale}' if noise_std == 0 else f'T3C_p{prior_scale}_t{noise_std}'
        _conv, _res, _llr, hit = _relay_bp_mem(syndrome, prior_scale, cfg.phase2_runs, cfg.phase2_iters, alpha2, cfg.phase2_gamma0_iters, alpha0, cfg.phase2_gamma0, cfg.phase2_gamma_center, cfg.phase2_gamma_width, seed_base, gid, base_llr=base_llr, stop_nconv=stop_nconv, votes=votes, quorum=quorum, tag=tag)
        if hit is not None:
            return (np.asarray(hit, dtype=np.uint8), votes[hit][1])
    return (None, None)

def _tier2_step(syndrome, true_obs, gid, nv, channel_llr, cfg):
    """Apply the second-tier belief-propagation schedule."""
    if not getattr(cfg, 'phase2_use_memory', False):
        return _tier2_independent_variants(syndrome, true_obs, gid, nv, channel_llr, cfg)
    import numpy as np
    alpha2 = _G['alpha_phase2']
    alpha0 = _schedule_alpha(cfg.phase2_gamma0_iters, cfg.phase2_alpha_max, cfg.phase2_tau)
    quorum = max(1, int(cfg.phase2_quorum))
    stop_nconv = max(int(cfg.phase2_stop_nconv), quorum)

    def _variant_prior(pi, ps, noise_std):
        if noise_std > 0:
            rng_thm = np.random.default_rng(_seed32(cfg.base_seed, 'phase2_noise', pi, gid))
            noise = rng_thm.normal(0, noise_std, size=nv).astype(np.float32)
            return np.ascontiguousarray(channel_llr * ps * (1.0 + noise))
        return None
    if quorum > 1:
        votes: dict = {}
        for pi, (ps, noise_std) in enumerate(cfg.phase2_variants):
            seed_base = _seed32(cfg.base_seed, 'phase2_mem', pi)
            bl = _variant_prior(pi, ps, noise_std)
            tag = f'T3C_p{ps}' if noise_std == 0 else f'T3C_p{ps}_t{noise_std}'
            _conv, _res, _llr, hit = _relay_bp_mem(syndrome, ps, cfg.phase2_runs, cfg.phase2_iters, alpha2, cfg.phase2_gamma0_iters, alpha0, cfg.phase2_gamma0, cfg.phase2_gamma_center, cfg.phase2_gamma_width, seed_base, gid, base_llr=bl, stop_nconv=stop_nconv, votes=votes, quorum=quorum, tag=tag)
            if hit is not None:
                le, le_class = _classify_obs(hit, true_obs)
                return ('solved', votes[hit][1], le, le_class)
        return ('nc', None, None, 0)
    pool = []
    for pi, (ps, noise_std) in enumerate(cfg.phase2_variants):
        seed_base = _seed32(cfg.base_seed, 'phase2_mem', pi)
        bl = _variant_prior(pi, ps, noise_std)
        converged, _res, _llr, _hit = _relay_bp_mem(syndrome, ps, cfg.phase2_runs, cfg.phase2_iters, alpha2, cfg.phase2_gamma0_iters, alpha0, cfg.phase2_gamma0, cfg.phase2_gamma_center, cfg.phase2_gamma_width, seed_base, gid, base_llr=bl, stop_nconv=stop_nconv)
        tag = f'T3C_p{ps}' if noise_std == 0 else f'T3C_p{ps}_t{noise_std}'
        for corr, cost, coset in converged:
            pool.append((cost, corr, coset, tag))
    if not pool:
        return ('nc', None, None, 0)
    pool.sort(key=lambda x: x[0])
    best_cost, best_corr, best_coset, best_tag = pool[0]
    le, le_class = _check_obs_classified(best_corr, true_obs)
    return ('solved', best_tag, le, le_class)

def _tier2_independent_variants(syndrome, true_obs, gid, nv, channel_llr, cfg):
    """Six variants × relay(phase2_runs × phase2_iters).

    Default: first-converged-variant wins. If cfg.phase2_min_cost_select, runs
    ALL variants and accepts the min LLR-cost converged correction.
    """
    import numpy as np
    alpha2 = _G['alpha_phase2']
    min_cost = bool(getattr(cfg, 'phase2_min_cost_select', False))
    best_cost, best_corr, best_tag = (np.inf, None, None)
    for pi, (ps, noise_std) in enumerate(cfg.phase2_variants):
        seed_base = _seed32(cfg.base_seed, 'phase2', pi)
        if noise_std > 0:
            rng_thm = np.random.default_rng(_seed32(cfg.base_seed, 'phase2_noise', pi, gid))
            noise = rng_thm.normal(0, noise_std, size=nv).astype(np.float32)
            bl = np.ascontiguousarray(channel_llr * ps * (1.0 + noise))
        else:
            bl = None
        conv, correction, _res, _llr = _relay_bp(syndrome, ps, cfg.phase2_runs, cfg.phase2_iters, alpha2, seed_base, gid, base_llr=bl)
        if conv:
            tag = f'T3C_p{ps}' if noise_std == 0 else f'T3C_p{ps}_t{noise_std}'
            if not min_cost:
                le, le_class = _check_obs_classified(correction, true_obs)
                return ('solved', tag, le, le_class)
            cost = _correction_cost(correction)
            if cost < best_cost:
                best_cost, best_corr, best_tag = (cost, correction, tag)
    if best_corr is not None:
        le, le_class = _check_obs_classified(best_corr, true_obs)
        return ('solved', best_tag, le, le_class)
    return ('nc', None, None, 0)

def _tier3_step(syndrome, true_obs, gid, nv, channel_llr, cfg):
    """Return the first converged correction across the third-tier relay configurations."""
    import numpy as np
    for vi, variant in enumerate(cfg.phase3_single_variants):
        label, ps, iters, noise_std, alpha_max, n_seeds_override = variant
        if n_seeds_override is not None:
            n_seeds = n_seeds_override
        else:
            n_seeds = cfg.phase3_n_seeds_default if noise_std > 0 else 1
        alpha = _schedule_alpha(iters, alpha_max, cfg.phase3_tau)
        for si in range(n_seeds):
            seed = _seed32(cfg.base_seed, 'phase3_single', vi, si, gid)
            if noise_std > 0:
                rng = np.random.default_rng(seed)
                noise = rng.normal(0, noise_std, size=nv).astype(np.float32)
                prior = np.ascontiguousarray(channel_llr * ps * (1.0 + noise))
            else:
                prior = np.ascontiguousarray(channel_llr * ps)
            conv, _residual, llr = _call_bp(syndrome, prior, iters, alpha, seed)
            if conv:
                correction = (llr < 0).astype(np.uint8)
                le, le_class = _check_obs_classified(correction, true_obs)
                return ('solved', f'T3D_{label}_s{si}', le, le_class)
    return ('nc', None, None, 0)
