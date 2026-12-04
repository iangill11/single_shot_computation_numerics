"""Native belief propagation and relay decoding on memory and surgery graphs."""
from threading import Lock

import numpy as np
import scipy.sparse as sp

from decoders.ccz_common.factory_tools import compiled_bp
from decoders.shared.config import GariPipelineConfig

def initialization_graph(xyz_npz_path: str, gari_npz_path: str):
    """Build the detector system for the initialization basis."""

    with np.load(xyz_npz_path) as d:
        H = sp.csr_matrix(
            (d["h_data"], d["h_indices"], d["h_indptr"]),
            shape=tuple(d["h_shape"]))
        L = sp.csr_matrix(
            (d["l_data"], d["l_indices"], d["l_indptr"]),
            shape=tuple(d["l_shape"]))
        probs = d["probs"].astype(np.float64)
    det_width = int(H.shape[0])

    with np.load(gari_npz_path) as g:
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

def _schedule_alpha(max_iter, alpha_max, tau):
    return np.array([alpha_max * (1.0 - np.exp(-(t + 1) / tau))
                     for t in range(max_iter)], dtype=np.float32)

def _seed32(*parts) -> int:
    """Derive a 32-bit seed for NumPy and the C BP kernel from the four-byte BLAKE2b digest of the pipe-separated inputs."""
    import hashlib
    b = b"|".join(str(p).encode() for p in parts)
    return int.from_bytes(hashlib.blake2b(b, digest_size=4).digest(), "big")

def _load_lib():
    import ctypes
    so_path = compiled_bp("checkserial_bp")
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
    so_path = compiled_bp("relay_mem_bp")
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


class BPEnsemble:
    """Own the graph and native message buffers for one circuit and basis."""

    def __init__(self, matrices_npz_path, cfg, *, gari=True):
        self.cfg = cfg
        self.gari = gari
        self.lock = Lock()

        with np.load(matrices_npz_path) as d:
            required = {"h_data", "h_indices", "h_indptr", "h_shape",
                        "probs", "l_data", "l_indices", "l_indptr", "l_shape"}
            missing = required - set(d.files)
            assert not missing, f"matrices npz missing keys: {missing}"

            def matrix(prefix):
                shape = tuple(d[prefix + '_shape'])
                indptr = d[prefix + '_indptr'].astype(np.int32)
                compressed = sp.csr_matrix if len(indptr) == shape[0] + 1 else sp.csc_matrix
                return compressed((d[prefix + '_data'].astype(np.uint8), d[prefix + '_indices'].astype(np.int32),
                                   indptr), shape=shape).tocsr()

            H_csr, L_csr = matrix('h'), matrix('l')
            probs = d['probs'].astype(np.float64)
            channel_llr = np.log((1.0 - probs) / probs).astype(np.float32)
            n_checks, n_vars = H_csr.shape
            if gari:
                # Detector rows precede the zero-syndrome consistency rows.
                required_gari = {"gari_n_detectors", "gari_relevant_rows",
                                 "gari_relevant_priors", "gari_col_block_bounds",
                                 "gari_answer_block"}
                missing_gari = required_gari - set(d.files)
                assert not missing_gari, (
                    f"Missing GARI matrix fields: {missing_gari}")
                n_det_rows = int(d["gari_n_detectors"])

                # Auxiliary fault columns carry zero weight under half-syndrome acceptance.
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
            else:
                n_det_rows = n_checks
                rel_rows = slice(None)
                H_rel = H_csr
                weight_llr = np.abs(channel_llr)
        self.graph = {
            'lib': _load_lib(),
            'relay_lib': _load_relay_lib(),
            'H_csr': H_csr, 'L_csr': L_csr,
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
        }
        nv, nnz, nc = self.graph['n_vars'], self.graph['nnz'], self.graph['n_checks']
        self.buffers = {
            'llr': np.empty(nv, dtype=np.float32),
            'c2v': np.empty(nnz, dtype=np.float32),
            'check_order': np.empty(nc, dtype=np.int32),
            'decoding': np.empty(nv, dtype=np.uint8),
            # relay-memory scratch (relay_mem_bp_decode)
            'm_prev': np.empty(nv, dtype=np.float32),
            'lambda_prev': np.empty(nv, dtype=np.float32),
        }

    @classmethod
    def for_surgery(cls, matrix_path):
        cfg = GariPipelineConfig(stem=matrix_path.stem, base_seed=42, phase2_quorum=2,
                                 phase2_use_memory=True, phase2_alpha_max=0.90)
        return cls(matrix_path, cfg, gari=False)

    def _syndrome(self, bits):
        bits = np.ascontiguousarray(bits, dtype=np.uint8)
        if bits.shape != (self.graph['n_det_rows'],):
            raise ValueError("Incorrect CPU syndrome width")
        return bits

    def _checked_prediction(self, syndrome, correction):
        observed = np.asarray(self.graph['H_rel'] @ correction).ravel() & 1
        target = self._pad_synd(syndrome)[self.graph['rel_rows']]
        if not np.array_equal(observed, target):
            raise ValueError("CPU correction disagrees with the relevant detector syndrome")
        return self._predict_obs(correction)

    def decode(self, syndrome, gid, *, third_tier=True):
        """Return the memory logical correction, or None if the ensemble is unresolved."""
        syndrome = self._syndrome(syndrome)
        steps = [self._tier0_step, self._tier2_step]
        if third_tier:
            steps.append(self._tier3_step)
        with self.lock:
            for step in steps:
                correction = step(syndrome, int(gid), self.graph['n_vars'], self.graph['channel_llr'], self.cfg)
                if correction is not None:
                    return self._checked_prediction(syndrome, correction)
        return None

    def surgery_stage(self, stage, gid, syndrome):
        """Return the physical support and logical bits selected by one surgery stage."""
        step = {'T3A': self._tier0_step, 'T3C': self._tier2_step, 'T3D': self._tier3_step}[stage]
        syndrome = self._syndrome(syndrome)
        with self.lock:
            if stage != 'T3D' and not syndrome.any():
                correction = np.zeros(self.graph['n_vars'], np.uint8)
            else:
                correction = step(syndrome, int(gid), self.graph['n_vars'], self.graph['channel_llr'], self.cfg)
            if correction is None:
                return dict(conv=False)
            return dict(conv=True, prediction=self._checked_prediction(syndrome, correction),
                        correction_support=np.flatnonzero(correction))

    def _pad_synd(self, syndrome):
        """Zero-extend a detector-space syndrome to the decode width (GARI
        consistency rows expect zero syndrome bits). Idempotent: no-op when the
        syndrome already has n_checks bits."""
        if not self.graph['synd_pad'] or syndrome.shape[-1] == self.graph['n_checks']:
            return syndrome
        return np.ascontiguousarray(np.concatenate(
            [syndrome, np.zeros(self.graph['synd_pad'], dtype=syndrome.dtype)]))

    def _rel_residual(self, llr, syndrome):
        """Count the relevant rows where the hard decision disagrees with the syndrome. A zero count satisfies the GARI acceptance rule for the answer block."""
        corr = (llr < 0).astype(np.int32)
        pred = np.asarray(self.graph['H_rel'] @ corr).ravel() & 1
        return int(np.count_nonzero(
            pred != syndrome[self.graph['rel_rows']].astype(np.int32)))

    def _call_bp(self, syndrome, prior, iter_count, alpha, seed):
        """Wrap the C checkserial_bp_decode_fast kernel.

        GARI half-acceptance: the kernel's internal stop is full-row, so on a
        kernel-NC result we re-test the final hard decision against the
        relevant rows only and accept if they are satisfied. The returned
        residual is the RELEVANT-row unsat count (the NC-ranking signal)."""
        import ctypes
        lib = self.graph['lib']
        syndrome = self._pad_synd(syndrome)
        nc, nv = self.graph['n_checks'], self.graph['n_vars']
        oi = ctypes.c_int(0)
        oc = ctypes.c_int(0)
        orr = ctypes.c_int(0)
        lib.checkserial_bp_decode_fast(
            self.graph['h_indptr'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
            self.graph['h_indices'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
            nc, nv, self.graph['nnz'],
            syndrome.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
            prior.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            iter_count, alpha.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            ctypes.c_float(0.0), 1, ctypes.c_uint(seed),
            self.buffers['llr'].ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            self.buffers['c2v'].ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            self.buffers['check_order'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
            self.buffers['decoding'].ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
            ctypes.byref(oi), ctypes.byref(oc), ctypes.byref(orr),
        )
        if not self.gari:
            return oc.value, orr.value, self.buffers['llr'].copy()
        if oc.value:
            return 1, 0, self.buffers['llr'].copy()
        # GARI half-acceptance on the final hard decision (see _rel_residual).
        rel_res = self._rel_residual(self.buffers['llr'], syndrome)
        return (1 if rel_res == 0 else 0), rel_res, self.buffers['llr'].copy()

    def _call_relay_bp(self, syndrome, prior, iter_count, alpha, seed, gamma, m_init):
        """Call the native belief-propagation kernel with the supplied marginal."""
        import ctypes
        lib = self.graph['relay_lib']
        syndrome = self._pad_synd(syndrome)
        nc, nv = self.graph['n_checks'], self.graph['n_vars']
        oi = ctypes.c_int(0)
        oc = ctypes.c_int(0)
        orr = ctypes.c_int(0)
        P_F = ctypes.POINTER(ctypes.c_float)
        g_ptr = gamma.ctypes.data_as(P_F) if gamma is not None else None
        mi_ptr = m_init.ctypes.data_as(P_F) if m_init is not None else None
        lib.relay_mem_bp_decode(
            self.graph['h_indptr'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
            self.graph['h_indices'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
            nc, nv, self.graph['nnz'],
            syndrome.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
            prior.ctypes.data_as(P_F),
            iter_count, alpha.ctypes.data_as(P_F),
            ctypes.c_float(0.0), 1, ctypes.c_uint(seed),
            self.buffers['llr'].ctypes.data_as(P_F),
            self.buffers['c2v'].ctypes.data_as(P_F),
            self.buffers['check_order'].ctypes.data_as(ctypes.POINTER(ctypes.c_int)),
            g_ptr, mi_ptr,
            self.buffers['m_prev'].ctypes.data_as(P_F),
            self.buffers['lambda_prev'].ctypes.data_as(P_F),
            self.buffers['decoding'].ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
            ctypes.byref(oi), ctypes.byref(oc), ctypes.byref(orr),
        )
        if not self.gari:
            return oc.value, orr.value, self.buffers['llr'].copy()
        if oc.value:
            return 1, 0, self.buffers['llr'].copy()
        # GARI half-acceptance on the final hard decision (see _rel_residual).
        rel_res = self._rel_residual(self.buffers['llr'], syndrome)
        return (1 if rel_res == 0 else 0), rel_res, self.buffers['llr'].copy()

    def _relay_bp_mem(self, syndrome, prior_scale, num_sets, set_iters, alpha,
                      gamma0_iters, alpha0, gamma0, gamma_center, gamma_width,
                      seed_base, shot_idx, base_llr=None, stop_nconv=5,
                      votes=None, quorum=1):
        """Run relay belief propagation with per-iteration memory and a warm-start marginal."""
        nv = self.graph['n_vars']
        channel_llr = self.graph['channel_llr']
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
            conv, res, llr = self._call_relay_bp(syndrome, Lambda0, iters, a, seed,
                                            gamma, m_init)
            if conv:
                corr = (llr < 0).astype(np.uint8)
                coset = tuple(self._predict_obs(corr))
                converged.append((corr, self._correction_cost(corr), coset))
                if votes is not None:
                    votes[coset] = votes.get(coset, 0) + 1
                    if votes[coset] >= quorum:
                        return converged, best_res, best_llr, coset
                n_conv += 1
                if n_conv >= stop_nconv:
                    break
            elif res < best_res:
                best_res, best_llr = res, llr.copy()
            m_init = llr.copy()  # marginal warm-start for the next leg
        return converged, best_res, best_llr, None

    def _relay_bp(self, syndrome, prior_scale, n_runs, iter_per_run, alpha,
                  seed_base, shot_idx, base_llr=None):
        """Multi-leg relay BP: each leg uses the previous leg's posterior re-mixed
        with the channel prior via per-variable random gamma weights.

        Returns (converged: bool, correction or None, best_residual: int, best_llr).
        """
        nv = self.graph['n_vars']
        H_csr, H_csr_T = self.graph['H_csr'], self.graph['H_csr_T']
        channel_llr = self.graph['channel_llr']
        syndrome = self._pad_synd(syndrome)  # near-unsat mask compares over all rows

        scaled_llr = base_llr if base_llr is not None else channel_llr * prior_scale
        current_prior = scaled_llr.copy()
        rng = np.random.RandomState(_seed32(seed_base, shot_idx, "gamma"))
        best_res, best_llr = 999999, None

        for run in range(n_runs):
            seed = _seed32(seed_base, shot_idx, run)
            if run == 0:
                run_prior = current_prior.copy()
            else:
                pred_dec = (current_prior < 0).astype(np.uint8)
                pred_synd = np.asarray(
                    (H_csr @ pred_dec.astype(np.int32)) % 2).ravel().astype(np.uint8)
                unsat = (pred_synd != syndrome).astype(np.float32)
                near_unsat = np.asarray(H_csr_T @ unsat).ravel()
                near_mask = (near_unsat > 0.5)
                gamma_wide = rng.uniform(0.0, 6.0, size=nv).astype(np.float32)
                gamma_narrow = rng.uniform(0.5, 1.5, size=nv).astype(np.float32)
                gamma = np.where(near_mask, gamma_wide, gamma_narrow)
                clipped_prior = np.clip(current_prior, -1e30, 1e30)
                run_prior = scaled_llr + (clipped_prior - scaled_llr) * gamma

            conv, res, llr = self._call_bp(syndrome, run_prior, iter_per_run, alpha, seed)
            if conv:
                return True, (llr < 0).astype(np.uint8), 0, llr
            if res < best_res:
                best_res, best_llr = res, llr.copy()
            current_prior = llr.copy()

        return False, None, best_res, best_llr

    def _predict_obs(self, correction):
        """Predicted logical-flip vector L @ c % 2 as uint8."""
        L = self.graph['L_csr']
        return np.asarray(
            L @ correction.astype(np.int32) % 2).ravel().astype(np.uint8)

    def _correction_cost(self, correction):
        """LLR-weighted Hamming cost over the GARI ANSWER BLOCK ONLY:
        sum(weight_llr[i]) over bits where correction[i] == 1. weight_llr is the
        |combined ē-block prior llr| at the answer columns and 0 elsewhere
        (set by the graph priors) — under half-acceptance the auxiliary blocks of
        a correction are not guaranteed consistent, so they must not be costed."""
        return float(
            (self.graph['weight_llr'].astype(np.float64) * correction).sum())

    def _tier0_step(self, syndrome, gid, nv, channel_llr, cfg):
        """Return a correction at the configured convergence or logical-quorum threshold."""
        alpha0 = self.graph['alpha_phase0']
        iters0 = cfg.phase0_iters

        # Without quorum voting, use the first converged variant.
        if not getattr(cfg, 'phase0_require_quorum', False):
            for vi, (label, scale, noise_std, seed_offset) in enumerate(
                    cfg.phase0_variants):
                seed = _seed32(cfg.base_seed, "phase0", seed_offset, gid, vi)
                if noise_std > 0:
                    rng = np.random.default_rng(seed)
                    noise = rng.normal(0, noise_std, size=nv).astype(np.float32)
                    prior = np.ascontiguousarray(
                        channel_llr * scale * (1.0 + noise))
                else:
                    prior = np.ascontiguousarray(channel_llr * scale)
                conv, _residual, llr = self._call_bp(
                    syndrome, prior, iters0, alpha0, seed)
                if conv:
                    correction = (llr < 0).astype(np.uint8)
                    return correction
            return None

        quorum = int(cfg.phase0_quorum)
        seeds_per_variant = int(cfg.phase0_seeds_per_variant)
        votes = {}
        for vi, (label, scale, noise_std, seed_offset) in enumerate(
                cfg.phase0_variants):
            for si in range(seeds_per_variant):
                # Replica zero uses the phase-0 seed.  Extra replicas
                # add an explicit component without perturbing that reference leg.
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
                conv, _residual, llr = self._call_bp(
                    syndrome, prior, iters0, alpha0, seed)
                if not conv:
                    continue
                correction = (llr < 0).astype(np.uint8)
                obs_pred = self._predict_obs(correction)
                coset_key = obs_pred.tobytes()
                votes[coset_key] = votes.get(coset_key, 0) + 1
                if votes[coset_key] >= quorum:
                    return correction
        return None

    def _tier2_step(self, syndrome, gid, nv, channel_llr, cfg):
        """Apply the second-tier belief-propagation schedule."""
        if not getattr(cfg, 'phase2_use_memory', False):
            return self._tier2_independent_variants(syndrome, gid, nv, channel_llr, cfg)

        alpha2 = self.graph['alpha_phase2']
        alpha0 = _schedule_alpha(cfg.phase2_gamma0_iters,
                                 cfg.phase2_alpha_max, cfg.phase2_tau)
        quorum = max(1, int(cfg.phase2_quorum))
        stop_nconv = max(int(cfg.phase2_stop_nconv), quorum)

        def _variant_prior(pi, ps, noise_std):
            if noise_std > 0:
                rng_thm = np.random.default_rng(
                    _seed32(cfg.base_seed, "phase2_noise", pi, gid))
                noise = rng_thm.normal(0, noise_std, size=nv).astype(np.float32)
                return np.ascontiguousarray(channel_llr * ps * (1.0 + noise))
            return None

        if quorum > 1:
            # Online first-to-quorum across legs and variants.
            votes: dict = {}
            for pi, (ps, noise_std) in enumerate(cfg.phase2_variants):
                seed_base = _seed32(cfg.base_seed, "phase2_mem", pi)
                bl = _variant_prior(pi, ps, noise_std)

                converged, _res, _llr, hit = self._relay_bp_mem(
                    syndrome, ps, cfg.phase2_runs, cfg.phase2_iters, alpha2,
                    cfg.phase2_gamma0_iters, alpha0, cfg.phase2_gamma0,
                    cfg.phase2_gamma_center, cfg.phase2_gamma_width,
                    seed_base, gid, base_llr=bl, stop_nconv=stop_nconv,
                    votes=votes, quorum=quorum)
                if hit is not None:
                    return converged[-1][0]
            return None

        # A quorum of one pools all converged legs across variants.
        pool = []
        for pi, (ps, noise_std) in enumerate(cfg.phase2_variants):
            seed_base = _seed32(cfg.base_seed, "phase2_mem", pi)
            bl = _variant_prior(pi, ps, noise_std)
            converged, _res, _llr, _hit = self._relay_bp_mem(
                syndrome, ps, cfg.phase2_runs, cfg.phase2_iters, alpha2,
                cfg.phase2_gamma0_iters, alpha0, cfg.phase2_gamma0,
                cfg.phase2_gamma_center, cfg.phase2_gamma_width,
                seed_base, gid, base_llr=bl, stop_nconv=stop_nconv)

            for (corr, cost, coset) in converged:
                pool.append((cost, corr))

        if not pool:
            return None

        pool.sort(key=lambda x: x[0])  # min-weight first
        _, best_corr = pool[0]
        return best_corr

    def _tier2_independent_variants(self, syndrome, gid, nv, channel_llr, cfg):
        """Six variants × relay(phase2_runs × phase2_iters).

        Default: first-converged-variant wins. If cfg.phase2_min_cost_select, runs
        ALL variants and accepts the min LLR-cost converged correction.
        """
        alpha2 = self.graph['alpha_phase2']
        min_cost = bool(getattr(cfg, 'phase2_min_cost_select', False))
        best_cost, best_corr = np.inf, None
        for pi, (ps, noise_std) in enumerate(cfg.phase2_variants):
            seed_base = _seed32(cfg.base_seed, "phase2", pi)
            if noise_std > 0:
                rng_thm = np.random.default_rng(
                    _seed32(cfg.base_seed, "phase2_noise", pi, gid))
                noise = rng_thm.normal(0, noise_std, size=nv).astype(np.float32)
                bl = np.ascontiguousarray(channel_llr * ps * (1.0 + noise))
            else:
                bl = None
            conv, correction, _res, _llr = self._relay_bp(
                syndrome, ps, cfg.phase2_runs, cfg.phase2_iters,
                alpha2, seed_base, gid, base_llr=bl)
            if conv:
                if not min_cost:
                    # Accept the first converged variant.
                    return correction
                cost = self._correction_cost(correction)
                if cost < best_cost:
                    best_cost, best_corr = cost, correction
                # no early return: evaluate all variants, keep min-cost
        return best_corr

    def _tier3_step(self, syndrome, gid, nv, channel_llr, cfg):
        """Return the first converged correction across the third-tier relay configurations."""
        for vi, variant in enumerate(cfg.phase3_single_variants):
            label, ps, iters, noise_std, alpha_max, n_seeds_override = variant
            if n_seeds_override is not None:
                n_seeds = n_seeds_override
            else:
                n_seeds = cfg.phase3_n_seeds_default if noise_std > 0 else 1
            alpha = _schedule_alpha(iters, alpha_max, cfg.phase3_tau)
            for si in range(n_seeds):
                seed = _seed32(cfg.base_seed, "phase3_single", vi, si, gid)
                if noise_std > 0:
                    rng = np.random.default_rng(seed)
                    noise = rng.normal(0, noise_std, size=nv).astype(np.float32)
                    prior = np.ascontiguousarray(channel_llr * ps * (1.0 + noise))
                else:
                    prior = np.ascontiguousarray(channel_llr * ps)
                conv, _residual, llr = self._call_bp(syndrome, prior, iters, alpha, seed)
                if conv:
                    correction = (llr < 0).astype(np.uint8)
                    return correction
        return None
