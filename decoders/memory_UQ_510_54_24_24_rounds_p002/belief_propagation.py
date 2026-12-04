"""GPU parity checks, messages and schedules."""
from __future__ import annotations

import threading
from dataclasses import dataclass
import numpy as np
import scipy.sparse as sp
import cupy as cp
from pathlib import Path
from functools import lru_cache
import ctypes as ct
from hashlib import sha256
import os
import subprocess
import tempfile


# Layered relay belief propagation

_DC_PAD = 160

_DV_PAD = 24

_BWARP = 32

_N_WARPS = 32

_REBATCH_BUCKETS = (32, 64, 96, 128, 256, 512)

_NONTEMPLATED_KERNELS_SRC = r"""
extern "C" __global__ void residual_count(
    const float* __restrict__ posterior,         // (n, B)
    const int*   __restrict__ c_neighbors_real,  // (m, dc_max_real)
    const int*   __restrict__ c_valid_real,      // (m, dc_max_real)
    const unsigned char* __restrict__ synd,      // (m, B)
    const int B, const int m, const int n, const int DC_REAL,
    int* __restrict__ residual,                  // (B,)
    unsigned char* __restrict__ unsat            // (m, B)
) {
    int c = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || c >= m) return;
    const int* nbr = c_neighbors_real + (long long)c * DC_REAL;
    const int* val = c_valid_real + (long long)c * DC_REAL;
    int s = 0;
    for (int k = 0; k < DC_REAL; k++) {
        int v = nbr[k];
        if (val[k] && v < n) {
            if (posterior[(long long)v * B + b] < 0.0f) s ^= 1;
        }
    }
    int s_target = synd[(long long)c * B + b];
    int u = (s != s_target) ? 1 : 0;
    unsat[(long long)c * B + b] = (unsigned char)u;
    if (u) atomicAdd(residual + b, 1);
}

// math to residual_count, but block x indexes into conv_rows (length n_rel)
// instead of covering all m rows. Rows outside the subset never contribute
// to `residual`, so per-leg "converged" becomes the subset rule.
extern "C" __global__ void residual_count_idx(
    const float* __restrict__ posterior,         // (n, B)
    const int*   __restrict__ c_neighbors_real,  // (m, dc_max_real)
    const int*   __restrict__ c_valid_real,      // (m, dc_max_real)
    const unsigned char* __restrict__ synd,      // (m, B)
    const int*   __restrict__ conv_rows,         // (n_rel,)
    const int B, const int n_rel, const int n, const int DC_REAL,
    int* __restrict__ residual,                  // (B,)
    unsigned char* __restrict__ unsat            // (m, B) — subset rows only
) {
    int k_row = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || k_row >= n_rel) return;
    int c = conv_rows[k_row];
    const int* nbr = c_neighbors_real + (long long)c * DC_REAL;
    const int* val = c_valid_real + (long long)c * DC_REAL;
    int s = 0;
    for (int k = 0; k < DC_REAL; k++) {
        int v = nbr[k];
        if (val[k] && v < n) {
            if (posterior[(long long)v * B + b] < 0.0f) s ^= 1;
        }
    }
    int s_target = synd[(long long)c * B + b];
    int u = (s != s_target) ? 1 : 0;
    unsat[(long long)c * B + b] = (unsigned char)u;
    if (u) atomicAdd(residual + b, 1);
}

// Per-shot correction weight: w[b] = sum_v (posterior[v,b] < 0) * chan_w[v].
// One block per shot; threads stride over variables; shared-mem reduction.
extern "C" __global__ void compute_weight(
    const float* __restrict__ posterior,  // (n, B)
    const float* __restrict__ chan_w,      // (n,)  (weight vector, all >= 0)
    const int n, const int B,
    float* __restrict__ weight             // (B,)
) {
    int b = blockIdx.x;
    if (b >= B) return;
    int tid = threadIdx.x;
    int nthreads = blockDim.x;
    float local = 0.0f;
    for (int v = tid; v < n; v += nthreads) {
        if (posterior[(long long)v * B + b] < 0.0f) local += chan_w[v];
    }
    extern __shared__ float sdata[];
    sdata[tid] = local;
    __syncthreads();
    for (int s = nthreads / 2; s > 0; s >>= 1) {
        if (tid < s) sdata[tid] += sdata[tid + s];
        __syncthreads();
    }
    if (tid == 0) weight[b] = sdata[0];
}

// ---- selection: leg-0 init ----
//   best_res[b]    = residual[b]
//   n_conv[b]      = (residual==0) ? 1 : 0
//   best_weight[b] = (residual==0) ? weight[b] : +inf
//   found[b]       = (n_conv >= stop_nconv)
extern "C" __global__ void select_perb_init(
    const int* __restrict__ residual, const float* __restrict__ weight,
    const int B, const int stop_nconv,
    int* __restrict__ best_res, float* __restrict__ best_weight,
    int* __restrict__ n_conv, unsigned char* __restrict__ found
) {
    int b = blockIdx.x * blockDim.x + threadIdx.x;
    if (b >= B) return;
    int r = residual[b];
    bool conv = (r == 0);
    best_res[b] = r;
    int nc = conv ? 1 : 0;
    n_conv[b] = nc;
    best_weight[b] = conv ? weight[b] : 3.4e38f;
    found[b] = (nc >= stop_nconv) ? 1 : 0;
}

// ---- selection: leg-0 per-(v,b) init ----
//   best_post = current_post = posterior; corr = (posterior < 0)
extern "C" __global__ void select_var_init(
    const float* __restrict__ posterior, const int n, const int B,
    float* __restrict__ best_post, float* __restrict__ current_post,
    unsigned char* __restrict__ corr
) {
    int v = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || v >= n) return;
    long long off = (long long)v * B + b;
    float p = posterior[off];
    best_post[off]    = p;
    current_post[off] = p;
    corr[off] = (p < 0.0f) ? 1 : 0;
}

// ---- selection: leg-N per-(v,b) step (reads PRE-step per-shot scalars) ----
// Must run BEFORE select_perb_step in the same stream (intra-stream ordering).
//   take_conv = (residual==0) && (weight < best_weight)
//   take_nc   = (residual!=0) && (n_conv==0) && (residual < best_res)
//   if take_conv||take_nc: best_post = posterior; corr = (posterior<0)
//   current_post = posterior   unless the shot is frozen AFTER this leg
extern "C" __global__ void select_var_step(
    const float* __restrict__ posterior,
    const int*   __restrict__ residual,
    const float* __restrict__ weight,
    const int*   __restrict__ best_res,
    const float* __restrict__ best_weight,
    const int*   __restrict__ n_conv,
    const unsigned char* __restrict__ found,
    const int stop_nconv, const int n, const int B,
    float* __restrict__ best_post,
    float* __restrict__ current_post,
    unsigned char* __restrict__ corr
) {
    int v = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || v >= n) return;
    if (found[b]) return;            // frozen: no updates
    int r = residual[b];
    float w = weight[b];
    int nc = n_conv[b];
    bool conv = (r == 0);
    bool take_conv = conv && (w < best_weight[b]);
    bool take_nc   = (!conv) && (nc == 0) && (r < best_res[b]);
    long long off = (long long)v * B + b;
    float p = posterior[off];
    if (take_conv || take_nc) {
        best_post[off] = p;
        corr[off] = (p < 0.0f) ? 1 : 0;
    }
    int nc_after = nc + (conv ? 1 : 0);
    bool frozen_after = (nc_after >= stop_nconv);
    if (!frozen_after) current_post[off] = p;
}

// ---- selection: leg-N per-shot step (runs AFTER select_var_step) ----
extern "C" __global__ void select_perb_step(
    const int* __restrict__ residual, const float* __restrict__ weight,
    const int B, const int stop_nconv,
    int* __restrict__ best_res, float* __restrict__ best_weight,
    int* __restrict__ n_conv, unsigned char* __restrict__ found
) {
    int b = blockIdx.x * blockDim.x + threadIdx.x;
    if (b >= B) return;
    if (found[b]) return;
    int r = residual[b];
    float w = weight[b];
    int nc = n_conv[b];
    bool conv = (r == 0);
    bool take_conv = conv && (w < best_weight[b]);
    bool take_nc   = (!conv) && (nc == 0) && (r < best_res[b]);
    if (take_conv) best_weight[b] = w;
    if (take_nc)   best_res[b] = r;
    if (conv) { nc += 1; n_conv[b] = nc; }
    found[b] = (nc >= stop_nconv) ? 1 : 0;
}
"""

_TEMPLATED_KERNELS_SRC = r"""
#define DC_PAD {dc_pad}
#define DV_PAD {dv_pad}
#define BW {bwarp}
#define N_WARPS {n_warps}
#define LB_MIN_BLOCKS {lb_min_blocks}

extern "C" __global__ __launch_bounds__(BW * N_WARPS, LB_MIN_BLOCKS)
void layered_check_compute_inplace(
    const int*   __restrict__ c2e,
    const int*   __restrict__ c_neigh,
    const int*   __restrict__ check_order,
    const int*   __restrict__ c_degrees,
    const unsigned char* __restrict__ synd,
    const float alpha,
    const int B, const int m, const int n, const int E,
    const int layer_start,
    const float* __restrict__ posterior,
    float* __restrict__ c2v
) {{
    int c_pos = layer_start + blockIdx.x;
    if (c_pos >= m) return;
    int c = check_order[c_pos];
    int dc_c = c_degrees[c];

    int tx  = threadIdx.x;
    int wid = threadIdx.y;
    int b   = blockIdx.y * BW + tx;

    int k_start = (dc_c * wid) / N_WARPS;
    int k_end   = (dc_c * (wid + 1)) / N_WARPS;

    extern __shared__ unsigned char smem_raw[];
    int*   sh_c2e         = (int*)smem_raw;
    int*   sh_nbr         = sh_c2e + DC_PAD;
    float* part_min1      = (float*)(sh_nbr + DC_PAD);
    float* part_min2      = part_min1 + N_WARPS * BW;
    int*   part_argmin1   = (int*)(part_min2 + N_WARPS * BW);
    int*   part_count_neg = part_argmin1 + N_WARPS * BW;

    int total_threads = BW * N_WARPS;
    int linear_tid = wid * BW + tx;
    for (int i = linear_tid; i < dc_c; i += total_threads) {{
        sh_c2e[i] = c2e[c * DC_PAD + i];
        sh_nbr[i] = c_neigh[c * DC_PAD + i];
    }}
    __syncthreads();

    if (b >= B) return;
    int s_idx = synd[(long long)c * B + b];

    float min1 = 1e30f, min2 = 1e30f;
    int argmin1 = -1;
    unsigned long long my_signs = 0ULL;
    int slice_idx = 0;
    #pragma unroll 4
    for (int k = k_start; k < k_end; k++) {{
        int e = sh_c2e[k];
        int v_idx = sh_nbr[k];
        float v = posterior[(long long)v_idx * B + b] - c2v[(long long)e * B + b];
        my_signs |= ((unsigned long long)(v < 0.0f) << slice_idx);
        float av = fabsf(v);
        if (av < min1) {{ min2 = min1; min1 = av; argmin1 = k; }}
        else if (av < min2) {{ min2 = av; }}
        slice_idx++;
    }}
    int count_neg = __popcll(my_signs);

    part_min1     [wid * BW + tx] = min1;
    part_min2     [wid * BW + tx] = min2;
    part_argmin1  [wid * BW + tx] = argmin1;
    part_count_neg[wid * BW + tx] = count_neg;
    __syncthreads();

    if (wid == 0) {{
        #pragma unroll
        for (int w = 1; w < N_WARPS; w++) {{
            float w_min1      = part_min1     [w * BW + tx];
            float w_min2      = part_min2     [w * BW + tx];
            int   w_argmin1   = part_argmin1  [w * BW + tx];
            int   w_count_neg = part_count_neg[w * BW + tx];
            count_neg += w_count_neg;
            if (w_min1 < min1) {{
                float new_min2 = (min1 < w_min2) ? min1 : w_min2;
                min1 = w_min1; argmin1 = w_argmin1; min2 = new_min2;
            }} else if (w_min1 == min1) {{
                int new_argmin1 = (w_argmin1 < argmin1) ? w_argmin1 : argmin1;
                float new_min2 = (min2 < w_min2) ? min2 : w_min2;
                if (w_min1 < new_min2) new_min2 = w_min1;
                argmin1 = new_argmin1; min2 = new_min2;
            }} else {{
                float new_min2 = (min2 < w_min1) ? min2 : w_min1;
                min2 = new_min2;
            }}
        }}
        part_min1     [tx] = min1;
        part_min2     [tx] = min2;
        part_argmin1  [tx] = argmin1;
        part_count_neg[tx] = count_neg;
    }}
    __syncthreads();

    min1      = part_min1     [tx];
    min2      = part_min2     [tx];
    argmin1   = part_argmin1  [tx];
    count_neg = part_count_neg[tx];

    int parity = (count_neg + s_idx) & 1;
    float pre = (parity ? -alpha : alpha);

    int slice_idx2 = 0;
    #pragma unroll 4
    for (int k = k_start; k < k_end; k++) {{
        int e = sh_c2e[k];
        float min_excl = (k == argmin1) ? min2 : min1;
        float sign_k = ((my_signs >> slice_idx2) & 1ULL) ? -1.0f : 1.0f;
        float new_msg = pre * sign_k * min_excl;
        c2v[(long long)e * B + b] = new_msg;
        slice_idx2++;
    }}
}}

extern "C" __global__ void layered_var_resync_subset(
    const float* __restrict__ c2v,
    const int*   __restrict__ v2e,
    const float* __restrict__ prior,
    const int*   __restrict__ subset_idx,
    const int B, const int n_layer, const int E, const int DV_unused,
    float* __restrict__ posterior
) {{
    int blk = blockIdx.x;
    if (blk >= n_layer) return;
    int v = subset_idx[blk];
    int tx = threadIdx.x;
    int b = blockIdx.y * BW + tx;

    extern __shared__ int sh_v2e[];
    #pragma unroll
    for (int i = 0; i < (DV_PAD + BW - 1) / BW; i++) {{
        int kk = tx + i * BW;
        if (kk < DV_PAD) {{
            sh_v2e[kk] = v2e[v * DV_PAD + kk];
        }}
    }}
    __syncthreads();

    if (b >= B) return;
    float sum = 0.0f;
    #pragma unroll
    for (int k = 0; k < DV_PAD; k++) {{
        sum += c2v[(long long)sh_v2e[k] * B + b];
    }}
    posterior[(long long)v * B + b] = prior[(long long)v * B + b] + sum;
}}

//   bias = Lambda(t) = (1 - gamma[v]) * prior_in[v,b] + gamma[v] * M_prev[v,b]
//   prior_out[v,b] = bias                 (per-iteration bias for resyncs)
//   posterior[v,b] = bias + sum_e(c2v)    (seeds the layered sweep this iter)
extern "C" __global__ void memory_iter_init(
    const float* __restrict__ prior_in,   // Lambda0 (n, B)
    const float* __restrict__ M_prev,      // (n, B)
    const float* __restrict__ gamma,       // (n,)
    const float* __restrict__ c2v,         // (E+1, B)
    const int*   __restrict__ v2e,         // (n, DV_PAD)
    const int B, const int n, const int E,
    float* __restrict__ prior_out,         // (n, B)
    float* __restrict__ posterior          // (n, B)
) {{
    int v = blockIdx.x;
    int b = blockIdx.y * BW + threadIdx.x;
    if (b >= B || v >= n) return;
    long long off = (long long)v * B + b;
    float g = gamma[v];
    float bias = (1.0f - g) * prior_in[off] + g * M_prev[off];
    float sum = 0.0f;
    const int* e = v2e + (long long)v * DV_PAD;
    #pragma unroll
    for (int k = 0; k < DV_PAD; k++) {{
        sum += c2v[(long long)e[k] * B + b];
    }}
    prior_out[off] = bias;
    posterior[off] = bias + sum;
}}
"""

def _build_arrays(H, dc_pad: int, dv_pad: int):
    if sp.issparse(H):
        csr = H.tocsr().astype(np.uint8)
    else:
        csr = sp.csr_matrix(np.asarray(H, dtype=np.uint8))
    csr.sort_indices()
    csr.eliminate_zeros()
    m, n = csr.shape
    indptr = csr.indptr.astype(np.int32)
    indices = csr.indices.astype(np.int32)
    nnz = csr.nnz
    dc_real = int(np.diff(indptr).max())
    if dc_real > dc_pad:
        raise ValueError(f"dc_max={dc_real} > dc_pad={dc_pad}")
    csc = csr.tocsc()
    csc_indptr = csc.indptr.astype(np.int32)
    csc_indices = csc.indices.astype(np.int32)
    dv_real = int(np.diff(csc_indptr).max())
    if dv_real > dv_pad:
        raise ValueError(f"dv_max={dv_real} > dv_pad={dv_pad}")

    edge_v = indices
    c2e = np.full((m, dc_pad), nnz, dtype=np.int32)
    c_neigh_padded = np.full((m, dc_pad), n, dtype=np.int32)
    c_neighbors = np.full((m, dc_real), n, dtype=np.int32)
    c_valid = np.zeros((m, dc_real), dtype=np.int32)
    for c in range(m):
        s, e = indptr[c], indptr[c + 1]
        d = e - s
        c2e[c, :d] = np.arange(s, e)
        c_neigh_padded[c, :d] = indices[s:e]
        c_neighbors[c, :d] = indices[s:e]
        c_valid[c, :d] = 1

    v2e = np.full((n, dv_pad), nnz, dtype=np.int32)
    counts = np.zeros(n, dtype=np.int32)
    for ei in range(nnz):
        v = edge_v[ei]
        v2e[v, counts[v]] = ei
        counts[v] += 1

    v_checks = np.full((n, dv_real), m, dtype=np.int32)
    v_valid = np.zeros((n, dv_real), dtype=np.int32)
    for v in range(n):
        s, e = csc_indptr[v], csc_indptr[v + 1]
        v_checks[v, :e - s] = csc_indices[s:e]
        v_valid[v, :e - s] = 1

    return dict(
        m=m, n=n, nnz=nnz, dc_pad=dc_pad, dv_pad=dv_pad, dc_real=dc_real,
        dv_real=dv_real,
        edge_v=edge_v, c2e=c2e, v2e=v2e,
        c_neigh_padded=c_neigh_padded,
        c_neighbors=c_neighbors, c_valid=c_valid,
        v_checks=v_checks, v_valid=v_valid,
    )

def _alpha_schedule(max_iter: int, alpha_max: float, tau: float,
                    const: bool) -> np.ndarray:
    """Build the per-iteration damping schedule."""
    if const:
        return np.full(max_iter, np.float32(alpha_max), dtype=np.float32)
    return np.array(
        [alpha_max * (1.0 - np.exp(-(t + 1) / tau)) for t in range(max_iter)],
        dtype=np.float32,
    )

def _layer_ranges(m: int, K: int):
    if K < 1 or K > m:
        raise ValueError(f"K must satisfy 1<=K<=m; got K={K}, m={m}")
    base = m // K
    rem = m - base * K
    ranges = []
    s = 0
    for k in range(K):
        sz = base + (1 if k < rem else 0)
        ranges.append((s, s + sz))
        s += sz
    return ranges

def _validate_layers(layers, m: int):
    """Explicit layers must exactly tile [0, m): every row in exactly one
    range. Processing ORDER is the list order (need not be ascending)."""
    norm = [(int(s), int(e)) for (s, e) in layers]
    for s, e in norm:
        if not (0 <= s < e <= m):
            raise ValueError(f"layer range ({s}, {e}) out of bounds for m={m}")
    by_start = sorted(norm)
    cursor = 0
    for s, e in by_start:
        if s != cursor:
            raise ValueError(
                f"explicit layers must tile [0, {m}) exactly; gap/overlap at "
                f"row {cursor} (next range starts at {s})")
        cursor = e
    if cursor != m:
        raise ValueError(
            f"explicit layers must tile [0, {m}) exactly; coverage ends at "
            f"{cursor}")
    return norm

def _build_layer_touched_vars_from_ranges(H: sp.spmatrix, layer_ranges):
    """Per-layer touched-variable subsets, in the given (processing) order."""
    H = sp.csr_matrix(H)
    K = len(layer_ranges)
    pieces = []
    offsets = np.zeros(K + 1, dtype=np.int32)
    for k, (ls, le) in enumerate(layer_ranges):
        rows = H[ls:le]
        v_uniq = np.unique(rows.indices).astype(np.int32)
        pieces.append(v_uniq)
        offsets[k + 1] = offsets[k] + v_uniq.size
    flat = np.concatenate(pieces) if pieces else np.empty(0, dtype=np.int32)
    return flat.astype(np.int32), offsets

def _bucket_size(target: int, buckets=_REBATCH_BUCKETS) -> int:
    for b in buckets:
        if b >= target:
            return b
    return buckets[-1]

@dataclass
class QuorumPhase:
    """One ordered relay leg followed by num_sets disordered legs."""
    name: str
    priors: list
    num_sets: int = 40            # disordered relay legs (after leg 0)
    leg_max_iter: int = 60
    gamma0: float = 0.1           # ordered memory strength for leg 0
    gamma0_iters: int = 80
    gamma_center: float = 0.21    # disordered γ ~ U[center−width/2, center+width/2]
    gamma_width: float = 0.90
    alpha: float = 1.0            # min-sum α base (alpha_iteration_scaling_factor)
    alpha_const: bool = True
    tau: float = 5.0              # exp-ramp time constant (only if alpha_const=False)
    quorum: int = 2               # collect exactly this many converged legs (this
                                  # IS the freeze threshold), accept iff all agree
                                  # on the coset, else NC.

    @property
    def n_runs(self) -> int:
        return self.num_sets + 1  # leg 0 + disordered legs

QUORUM_PHASE = QuorumPhase(
    "layered_quorum", [(1.0, 0.0)],
    num_sets=40, leg_max_iter=60,
    gamma0=0.1, gamma0_iters=80,
    gamma_center=0.21, gamma_width=0.90,
    alpha=1.0, alpha_const=True, quorum=2,
)

@dataclass
class _GraphBundle:
    """Per-(slot, B) bundle: persistent device buffers + 2 cuda graphs."""
    leg0_graph: object
    legN_graph: object
    # BP working buffers
    synd: cp.ndarray
    prior_in: cp.ndarray   # Λ₀ — immutable channel-scaled prior
    prior: cp.ndarray      # per-iteration bias Λ(t) (written by memory_iter_init)
    c2v: cp.ndarray
    posterior: cp.ndarray
    m_prev: cp.ndarray     # M(t-1) (warm-started across legs)
    # Residual / weight outputs
    residual: cp.ndarray
    unsat: cp.ndarray
    weight: cp.ndarray     # (B,) current-leg correction weight
    # Persistent selection accumulators
    best_post: cp.ndarray
    best_res: cp.ndarray
    best_weight: cp.ndarray  # (B,) min weight among converged legs
    n_conv: cp.ndarray       # (B,) number of converged legs so far
    corr: cp.ndarray
    found: cp.ndarray
    current_post: cp.ndarray
    # Per-leg memory vector (host writes per leg)
    gamma: cp.ndarray
    B: int

class LayeredQuorumBP:
    """Layered belief propagation with configurable check order and coset-quorum acceptance."""

    BASE_SEED = 12345
    record_cosets = True

    def __init__(
        self,
        H,
        channel_llr,
        *,
        obs_matrix,
        K: int = 64,
        phase: QuorumPhase = QUORUM_PHASE,
        batch_size: int = 64,
        dc_pad: int = _DC_PAD,
        dv_pad: int = _DV_PAD,
        base_seed: int = 12345,
        rebatch: bool = True,
        rebatch_buckets: tuple = _REBATCH_BUCKETS,
        num_slots: int = 1,
        prebuild_bundles: bool = False,
        n_warps: int = _N_WARPS,
        lb_min_blocks: int | None = 1,
        conv_rows=None,
        weight_llr=None,
        layers=None,
    ):
        if num_slots < 1:
            raise ValueError(f"num_slots must be >= 1; got {num_slots}")
        if int(phase.quorum) < 1:
            raise ValueError(f"quorum must be >= 1; got {phase.quorum}")

        arr = _build_arrays(H, dc_pad, dv_pad)
        self.m = arr["m"]
        self.n = arr["n"]
        self.E = arr["nnz"]
        self.dc_pad = arr["dc_pad"]
        self.dv_pad = arr["dv_pad"]
        self.dc_real = arr["dc_real"]
        self.dv_real = arr["dv_real"]
        self.channel_llr = np.ascontiguousarray(channel_llr, dtype=np.float32)
        self.K = K
        self.phase = phase

        # Observable / logical matrix on the GPU (cuSPARSE), for per-leg coset
        # labels ob = L @ ê (mod 2).
        import cupyx.scipy.sparse as cusp
        L_csr = sp.csr_matrix(obs_matrix)
        self.k = int(L_csr.shape[0])
        self._L_gpu = cusp.csr_matrix(L_csr.astype(np.float32))
        self.batch_size = batch_size
        self.BASE_SEED = base_seed
        self.rebatch = bool(rebatch)
        self.rebatch_buckets = tuple(rebatch_buckets)
        self.num_slots = int(num_slots)

        if int(n_warps) < 1 or (int(n_warps) & (int(n_warps) - 1)) != 0:
            raise ValueError(f"n_warps must be a positive power of 2; got {n_warps}")
        self.n_warps = int(n_warps)
        max_elems_per_warp = (int(self.dc_pad) + self.n_warps - 1) // self.n_warps
        if max_elems_per_warp > 64:
            raise ValueError(
                f"n_warps={self.n_warps} too small for dc_pad={self.dc_pad}: "
                f"max_elems_per_warp={max_elems_per_warp} exceeds 64-bit sign cache."
            )
        if lb_min_blocks is None:
            self.lb_min_blocks = max(1, 2048 // (self.n_warps * _BWARP))
        else:
            self.lb_min_blocks = int(lb_min_blocks)

        if layers is not None:
            self._layers = _validate_layers(layers, self.m)
        else:
            self._layers = _layer_ranges(self.m, self.K)

        if conv_rows is not None:
            cr = np.ascontiguousarray(np.asarray(conv_rows, dtype=np.int32))
            if cr.ndim != 1 or cr.size == 0:
                raise ValueError("conv_rows must be a non-empty 1-D index array")
            if int(cr.min()) < 0 or int(cr.max()) >= self.m:
                raise ValueError(
                    f"conv_rows indices out of range [0, {self.m})")
            self._conv_rows_d = cp.asarray(cr)
            self.n_conv_rows = int(cr.size)
        else:
            self._conv_rows_d = None
            self.n_conv_rows = self.m

        # Read-only device matrix arrays (shared across slots).
        self._c2e_d = cp.asarray(arr["c2e"])
        self._c_neigh_padded_d = cp.asarray(arr["c_neigh_padded"])
        self._v2e_d = cp.asarray(arr["v2e"])
        self._c_neighbors_d = cp.asarray(arr["c_neighbors"])
        self._c_valid_d = cp.asarray(arr["c_valid"])
        self._v_checks_d = cp.asarray(arr["v_checks"])
        self._v_valid_d = cp.asarray(arr["v_valid"])

        H_csr = sp.csr_matrix(H)
        c_degrees = np.diff(H_csr.indptr).astype(np.int32)
        self._c_degrees_d = cp.asarray(c_degrees)

        flat, offsets = _build_layer_touched_vars_from_ranges(H, self._layers)
        self._touched_flat_d = cp.asarray(flat)
        self._touched_offsets = offsets

        self._check_order_d = cp.arange(self.m, dtype=cp.int32)

        # Modules.
        self._mod = cp.RawModule(code=_NONTEMPLATED_KERNELS_SRC)
        self._resid = self._mod.get_function("residual_count")
        self._resid_idx = self._mod.get_function("residual_count_idx")
        self._weight = self._mod.get_function("compute_weight")
        self._sel_perb_init = self._mod.get_function("select_perb_init")
        self._sel_perb_step = self._mod.get_function("select_perb_step")
        self._sel_var_init = self._mod.get_function("select_var_init")
        self._sel_var_step = self._mod.get_function("select_var_step")

        src = _TEMPLATED_KERNELS_SRC.format(
            dc_pad=int(self.dc_pad), dv_pad=int(self.dv_pad), bwarp=int(_BWARP),
            n_warps=int(self.n_warps), lb_min_blocks=int(self.lb_min_blocks),
        )
        self._tmod = cp.RawModule(code=src)
        self._lcompute = self._tmod.get_function("layered_check_compute_inplace")
        self._lresync_sub = self._tmod.get_function("layered_var_resync_subset")
        self._mem_init = self._tmod.get_function("memory_iter_init")

        smem_check = self._smem_check()
        if smem_check > 48 * 1024:
            cap = int(cp.cuda.Device().attributes.get(
                "MaxSharedMemoryPerBlockOptin", 0))
            if cap and smem_check > cap:
                raise RuntimeError(
                    f"check kernel needs {smem_check} B of dynamic shmem but "
                    f"device opt-in cap is {cap} B.")
            self._lcompute.max_dynamic_shared_size_bytes = smem_check

        # Per-slot streams + graph caches.
        self._slot_streams = [
            cp.cuda.Stream(non_blocking=True) for _ in range(self.num_slots)
        ]
        self._slot_graph_caches: list[dict[tuple, _GraphBundle]] = [
            {} for _ in range(self.num_slots)
        ]
        self._channel_llr_d = cp.asarray(self.channel_llr)
        if weight_llr is not None:
            wl = np.ascontiguousarray(np.asarray(weight_llr, dtype=np.float32))
            if wl.shape != (self.n,):
                raise ValueError(
                    f"weight_llr must have shape ({self.n},); got {wl.shape}")
            self._weight_vec_d = cp.asarray(wl)
        else:
            self._weight_vec_d = self._channel_llr_d

        if c_degrees.size:
            print(
                f"[layered quorum] dc: min={int(c_degrees.min())} avg={float(c_degrees.mean()):.1f} "
                f"max={int(c_degrees.max())} DC_PAD={int(self.dc_pad)} "
                f"N_WARPS={self.n_warps} lb={self.lb_min_blocks} "
                f"num_sets={phase.num_sets} Tr={phase.leg_max_iter} T0={phase.gamma0_iters} "
                f"gamma0={phase.gamma0} gctr={phase.gamma_center} gwid={phase.gamma_width} "
                f"alpha={phase.alpha} const={phase.alpha_const} "
                f"quorum={phase.quorum} num_slots={self.num_slots} "
                f"conv_rows={self.n_conv_rows}/{self.m} "
                f"layers={len(self._layers)} "
                f"weight_vec={'custom' if weight_llr is not None else 'channel_llr'}"
            )

        # α schedules: leg 0 (T₀) and disordered legs (Tᵣ).
        self._alpha0 = _alpha_schedule(
            phase.gamma0_iters, phase.alpha, phase.tau, phase.alpha_const)
        self._alphaN = _alpha_schedule(
            phase.leg_max_iter, phase.alpha, phase.tau, phase.alpha_const)

        self._gamma_lo = float(phase.gamma_center - phase.gamma_width / 2.0)
        self._gamma_hi = float(phase.gamma_center + phase.gamma_width / 2.0)

        if prebuild_bundles:
            import time as _time
            t_pb = _time.perf_counter()
            n_built = 0
            for slot in range(self.num_slots):
                with self._slot_streams[slot]:
                    for B in self.rebatch_buckets:
                        self._get_bundle(slot, int(B))
                        n_built += 1
            print(f"[layered quorum] prebuilt {n_built} bundles in "
                  f"{_time.perf_counter() - t_pb:.1f}s")

    # ---- shared-memory sizes -------------------------------------------------

    def _smem_check(self) -> int:
        return (2 * self.dc_pad + 4 * self.n_warps * _BWARP) * 4

    def _smem_resync(self) -> int:
        return self.dv_pad * 4

    # ---- BP graph building ---------------------------------------------------

    def _build_bundle(self, B: int) -> _GraphBundle:
        """Allocate persistent buffers + capture leg-0 and leg-N graphs."""
        m, n, E = self.m, self.n, self.E

        synd_d = cp.zeros((m, B), dtype=cp.uint8)
        prior_in_d = cp.zeros((n, B), dtype=cp.float32)
        prior_d = cp.zeros((n, B), dtype=cp.float32)
        c2v_d = cp.zeros((E + 1, B), dtype=cp.float32)
        posterior_d = cp.zeros((n, B), dtype=cp.float32)
        m_prev_d = cp.zeros((n, B), dtype=cp.float32)
        residual_d = cp.zeros((B,), dtype=cp.int32)
        unsat_d = cp.zeros((m, B), dtype=cp.uint8)
        weight_d = cp.zeros((B,), dtype=cp.float32)
        best_post_d = cp.zeros((n, B), dtype=cp.float32)
        best_res_d = cp.zeros((B,), dtype=cp.int32)
        best_weight_d = cp.zeros((B,), dtype=cp.float32)
        n_conv_d = cp.zeros((B,), dtype=cp.int32)
        corr_d = cp.zeros((n, B), dtype=cp.uint8)
        found_d = cp.zeros((B,), dtype=cp.uint8)
        current_post_d = cp.zeros((n, B), dtype=cp.float32)
        gamma_d = cp.zeros((n,), dtype=cp.float32)

        gy = (B + _BWARP - 1) // _BWARP
        check_block = (_BWARP, self.n_warps)
        resync_block = (_BWARP,)
        smem_check = self._smem_check()
        smem_resync = self._smem_resync()
        layer_ranges = self._layers
        offsets = self._touched_offsets
        quorum_nconv = np.int32(self.phase.quorum)

        pb_block = (64,)
        pb_grid = ((B + 63) // 64,)
        w_block = (256,)
        w_smem = 256 * 4

        def _capture_bp_iters(alpha_np):
            """Per-iteration memory BP. M_prev must be seeded before this call;
            c2v is reset here (messages do not warm-start, only marginals)."""
            c2v_d.fill(0)
            n_iters = int(alpha_np.shape[0])
            for it in range(n_iters):
                a = float(alpha_np[it])
                # Λ(t) = (1-γ)Λ₀ + γ M(t-1); posterior = Λ(t) + Σc2v.
                self._mem_init(
                    (n, gy), (_BWARP,),
                    (
                        prior_in_d, m_prev_d, gamma_d, c2v_d, self._v2e_d,
                        np.int32(B), np.int32(n), np.int32(E),
                        prior_d, posterior_d,
                    ),
                )
                for k_layer, (ls, le) in enumerate(layer_ranges):
                    self._lcompute(
                        (le - ls, gy), check_block,
                        (
                            self._c2e_d, self._c_neigh_padded_d,
                            self._check_order_d, self._c_degrees_d,
                            synd_d, np.float32(a),
                            np.int32(B), np.int32(m), np.int32(n), np.int32(E),
                            np.int32(ls),
                            posterior_d, c2v_d,
                        ),
                        shared_mem=smem_check,
                    )
                    off0 = int(offsets[k_layer])
                    off1 = int(offsets[k_layer + 1])
                    n_layer = off1 - off0
                    if n_layer == 0:
                        continue
                    subset_view = self._touched_flat_d[off0:off1]
                    self._lresync_sub(
                        (n_layer, gy), resync_block,
                        (
                            c2v_d, self._v2e_d, prior_d, subset_view,
                            np.int32(B), np.int32(n_layer), np.int32(E),
                            np.int32(self.dv_pad),
                            posterior_d,
                        ),
                        shared_mem=smem_resync,
                    )
                # M(t) <- posterior, for next iteration's memory term.
                m_prev_d[...] = posterior_d

        def _capture_residual_weight():
            residual_d.fill(0)
            if self._conv_rows_d is not None:
                self._resid_idx(
                    (self.n_conv_rows, gy), (_BWARP,),
                    (
                        posterior_d, self._c_neighbors_d, self._c_valid_d,
                        synd_d, self._conv_rows_d,
                        np.int32(B), np.int32(self.n_conv_rows), np.int32(n),
                        np.int32(self.dc_real),
                        residual_d, unsat_d,
                    ),
                )
            else:
                self._resid(
                    (m, gy), (_BWARP,),
                    (
                        posterior_d, self._c_neighbors_d, self._c_valid_d,
                        synd_d,
                        np.int32(B), np.int32(m), np.int32(n),
                        np.int32(self.dc_real),
                        residual_d, unsat_d,
                    ),
                )
            weight_d.fill(0)
            self._weight(
                (B,), w_block,
                (
                    posterior_d, self._weight_vec_d,
                    np.int32(n), np.int32(B), weight_d,
                ),
                shared_mem=w_smem,
            )

        # ---- leg-0 graph: M_prev = Λ₀ (cold), ordered gamma0, init state ----
        cap0 = cp.cuda.Stream(non_blocking=True)
        with cap0:
            cap0.begin_capture()
            m_prev_d[...] = prior_in_d          # M(0) = channel prior
            _capture_bp_iters(self._alpha0)
            _capture_residual_weight()
            self._sel_var_init(
                (n, gy), (_BWARP,),
                (posterior_d, np.int32(n), np.int32(B),
                 best_post_d, current_post_d, corr_d),
            )
            self._sel_perb_init(
                pb_grid, pb_block,
                (residual_d, weight_d, np.int32(B), quorum_nconv,
                 best_res_d, best_weight_d, n_conv_d, found_d),
            )
            graph0 = cap0.end_capture()

        # ---- leg-N graph: M_prev = current_post (warm-start), select step ----
        capN = cp.cuda.Stream(non_blocking=True)
        with capN:
            capN.begin_capture()
            m_prev_d[...] = current_post_d       # warm-start marginals
            _capture_bp_iters(self._alphaN)
            _capture_residual_weight()
            # var_step reads PRE-step scalars; perb_step writes them after.
            self._sel_var_step(
                (n, gy), (_BWARP,),
                (
                    posterior_d, residual_d, weight_d,
                    best_res_d, best_weight_d, n_conv_d, found_d,
                    quorum_nconv, np.int32(n), np.int32(B),
                    best_post_d, current_post_d, corr_d,
                ),
            )
            self._sel_perb_step(
                pb_grid, pb_block,
                (residual_d, weight_d, np.int32(B), quorum_nconv,
                 best_res_d, best_weight_d, n_conv_d, found_d),
            )
            graphN = capN.end_capture()

        return _GraphBundle(
            leg0_graph=graph0, legN_graph=graphN,
            synd=synd_d, prior_in=prior_in_d, prior=prior_d,
            c2v=c2v_d, posterior=posterior_d, m_prev=m_prev_d,
            residual=residual_d, unsat=unsat_d, weight=weight_d,
            best_post=best_post_d, best_res=best_res_d, best_weight=best_weight_d,
            n_conv=n_conv_d, corr=corr_d, found=found_d,
            current_post=current_post_d, gamma=gamma_d, B=B,
        )

    def _get_bundle(self, slot: int, B: int) -> _GraphBundle:
        cache = self._slot_graph_caches[slot]
        bundle = cache.get(B)
        if bundle is None:
            bundle = self._build_bundle(B)
            cache[B] = bundle
        return bundle

    # ---- prior generation (CPU, thread-safe) ---------------------------------

    def _gen_prior_single(self, n_shots, scale, noise_std, seed_offset):
        n_var = self.n
        if noise_std == 0.0:
            return np.tile((self.channel_llr * scale)[:, None], (1, n_shots))
        priors = np.empty((n_var, n_shots), dtype=np.float32)
        for si in range(n_shots):
            seed = (self.BASE_SEED + seed_offset + si * 997) & 0xFFFFFFFF
            rng = np.random.default_rng(seed)
            noise = rng.normal(0, noise_std, size=n_var).astype(np.float32)
            priors[:, si] = self.channel_llr * scale * (1.0 + noise)
        return priors

    # ---- core: _run_phase with stream pipelining + rebatching ----------------

    def _run_phase(self, syndromes, phase, batch_size):
        n_shots = syndromes.shape[0]
        n_var = self.n

        out_conv = np.zeros(n_shots, dtype=bool)
        out_res = np.full(n_shots, 999999, dtype=np.int32)
        out_weight = np.full(n_shots, np.inf, dtype=np.float64)
        out_corr = np.zeros((n_shots, n_var), dtype=np.uint8)
        out_llr = np.zeros((n_shots, n_var), dtype=np.float32)
        out_variant = np.full(n_shots, -1, dtype=np.int32)
        out_nconv = np.zeros(n_shots, dtype=np.int32)

        remaining_idx = np.arange(n_shots)

        for prior_idx, (scale, noise_std) in enumerate(phase.priors):
            if len(remaining_idx) == 0:
                break
            R = len(remaining_idx)
            rem_syndromes = syndromes[remaining_idx]

            conv_R = np.zeros(R, dtype=bool)
            best_res_R = np.full(R, 999999, dtype=np.int32)
            best_w_R = np.full(R, np.inf, dtype=np.float64)
            best_corr_R = np.zeros((R, n_var), dtype=np.uint8)
            best_llr_R = np.zeros((R, n_var), dtype=np.float32)
            nconv_R = np.zeros(R, dtype=np.int32)

            chunk_starts = list(range(0, R, batch_size))

            if self.num_slots == 1 or len(chunk_starts) == 1:
                with self._slot_streams[0]:
                    for chunk_start in chunk_starts:
                        self._run_chunk_legs(
                            0, rem_syndromes, chunk_start, batch_size,
                            prior_idx, scale, noise_std, phase,
                            conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R,
                            nconv_R,
                        )
            else:
                slot_chunk_starts = [
                    chunk_starts[s::self.num_slots] for s in range(self.num_slots)
                ]
                threads = []
                worker_excs: list = [None] * self.num_slots
                for slot in range(self.num_slots):
                    t = threading.Thread(
                        target=self._slot_worker,
                        args=(
                            slot, slot_chunk_starts[slot], rem_syndromes,
                            batch_size, prior_idx, scale, noise_std, phase,
                            conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R,
                            nconv_R, worker_excs,
                        ),
                    )
                    threads.append(t)
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                for exc in worker_excs:
                    if exc is not None:
                        raise exc

            out_nconv[remaining_idx] = nconv_R

            # Converged shots: keep the global min-weight correction.
            cg = remaining_idx[conv_R]
            if cg.size:
                loc = np.where(conv_R)[0]
                better = best_w_R[loc] < out_weight[cg]
                upd_loc = loc[better]
                upd_g = cg[better]
                out_conv[upd_g] = True
                out_res[upd_g] = 0
                out_weight[upd_g] = best_w_R[upd_loc]
                out_corr[upd_g] = best_corr_R[upd_loc]
                out_llr[upd_g] = best_llr_R[upd_loc]
                out_variant[upd_g] = prior_idx
                # already-converged shots stay converged
                out_conv[cg] = True

            # Never-converged shots: min-residual fallback; carry to next prior.
            nc = ~conv_R
            ncg = remaining_idx[nc]
            if ncg.size:
                loc = np.where(nc)[0]
                imp = (~out_conv[ncg]) & (best_res_R[loc] < out_res[ncg])
                upd_loc = loc[imp]
                upd_g = ncg[imp]
                out_res[upd_g] = best_res_R[upd_loc]
                out_corr[upd_g] = best_corr_R[upd_loc]
                out_llr[upd_g] = best_llr_R[upd_loc]
            remaining_idx = ncg

        return {
            "converged": out_conv, "best_llr": out_llr, "best_res": out_res,
            "best_weight": out_weight, "best_corr": out_corr,
            "variant_idx": out_variant, "n_conv": out_nconv,
        }

    def _slot_worker(self, slot, my_chunk_starts, rem_syndromes, batch_size,
                     prior_idx, scale, noise_std, phase,
                     conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R,
                     nconv_R, worker_excs):
        try:
            with self._slot_streams[slot]:
                for chunk_start in my_chunk_starts:
                    self._run_chunk_legs(
                        slot, rem_syndromes, chunk_start, batch_size,
                        prior_idx, scale, noise_std, phase,
                        conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R,
                        nconv_R,
                    )
        except BaseException as e:  # noqa: BLE001
            worker_excs[slot] = e

    def _sample_gamma_sched(self, prior_idx, n_runs, seed_extra):
        """Draw a disordered-γ schedule for one batch on device.

        Returns a (n_runs, n) array; row `leg` is the γ vector broadcast across
        all shots in disordered leg `leg` (row 0 unused — leg 0 uses gamma0).
        The seed mixes in `seed_extra` (the batch's chunk_start) so different
        batches get independent γ draws while remaining reproducible run-to-run.
        """
        legs = cp.empty((n_runs, self.n), dtype=cp.float32)
        for leg in range(1, n_runs):
            seed = (self.BASE_SEED + prior_idx * 100003 + leg * 7919
                    + int(seed_extra) * 2654435761) & 0xFFFFFFFF
            g = np.random.default_rng(seed).uniform(
                self._gamma_lo, self._gamma_hi, size=self.n).astype(np.float32)
            legs[leg] = cp.asarray(g)
        return legs

    def _run_chunk_legs(self, slot, rem_syndromes, chunk_start, batch_size,
                        prior_idx, scale, noise_std, phase,
                        conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R,
                        nconv_R):
        n_var = self.n
        R = rem_syndromes.shape[0]
        chunk_end = min(chunk_start + batch_size, R)
        cs = chunk_end - chunk_start
        synd_chunk = rem_syndromes[chunk_start:chunk_end]
        synd_mB = np.ascontiguousarray(synd_chunk.T)  # (m, cs)
        seed_off = prior_idx * 10000 + chunk_start

        B = cs
        bundle = self._get_bundle(slot, B)

        bundle.synd[...] = cp.asarray(synd_mB)
        if noise_std == 0.0:
            bundle.prior_in[...] = cp.broadcast_to(
                self._channel_llr_d[:, None] * np.float32(scale), (n_var, B))
        else:
            priors_nB = self._gen_prior_single(cs, scale, noise_std, seed_off)
            bundle.prior_in[...] = cp.asarray(priors_nB)

        quorum = int(phase.quorum)
        # Per shot: cosets recorded for its converged legs (capped at `quorum`).
        rec_cosets: list[list[bytes]] = [[] for _ in range(cs)]
        n_rec = np.zeros(cs, dtype=np.int32)

        def _capture_cosets(bnd, l2p):
            """Record this leg's coset for every newly-converged live shot that
            has not yet reached `quorum`. Computes ob = L @ ê (mod 2) on the GPU
            and copies only the tiny (k,) labels to host."""
            res = cp.asnumpy(bnd.residual)                     # (Bcur,)
            conv_cols = np.nonzero(res == 0)[0]
            if conv_cols.size == 0:
                return
            gl = l2p[conv_cols] - chunk_start                  # chunk-local idx
            keep = n_rec[gl] < quorum
            conv_cols = conv_cols[keep]
            gl = gl[keep]
            if conv_cols.size == 0:
                return
            cols_d = cp.asarray(conv_cols)
            corr_gpu = (bnd.posterior[:, cols_d] < 0.0).astype(cp.float32)  # (n, nc)
            coset_gpu = (self._L_gpu @ corr_gpu).astype(cp.uint8) & 1       # (k, nc)
            coset_h = cp.asnumpy(coset_gpu).T                  # (nc, k)
            for j in range(conv_cols.size):
                gi = int(gl[j])
                rec_cosets[gi].append(coset_h[j].tobytes())
                n_rec[gi] += 1

        # Leg 0: ordered gamma0.
        bundle.gamma[...] = cp.full(n_var, np.float32(phase.gamma0))
        bundle.leg0_graph.launch(stream=self._slot_streams[slot])

        live_to_prior = np.arange(chunk_start, chunk_start + cs, dtype=np.int32)
        if self.record_cosets:
            _capture_cosets(bundle, live_to_prior)
        # Resample γ for THIS batch (keyed by chunk_start) — different batches
        # get independent γ draws.
        gamma_sched = self._sample_gamma_sched(prior_idx, phase.n_runs, chunk_start)

        for leg in range(1, phase.n_runs):
            live_count = int((bundle.found == 0).sum().get())
            if live_count == 0:
                break

            if self.rebatch and live_count < B:
                target_B = _bucket_size(live_count, self.rebatch_buckets)
                if live_count <= target_B < B:
                    bundle, B, live_to_prior = self._rebatch(
                        slot, bundle, target_B, live_to_prior,
                        conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R,
                        nconv_R)

            # Disordered i.i.d. γ for this leg (may be negative). Drawn for this
            # batch above, keyed by (prior_idx, chunk_start, leg).
            bundle.gamma[...] = gamma_sched[leg]

            bundle.legN_graph.launch(stream=self._slot_streams[slot])
            if self.record_cosets:
                _capture_cosets(bundle, live_to_prior)

        # Scatter remaining columns to per-prior result arrays.
        best_post_h = cp.asnumpy(bundle.best_post)
        best_res_h = cp.asnumpy(bundle.best_res)
        best_w_h = cp.asnumpy(bundle.best_weight).astype(np.float64)
        corr_h = cp.asnumpy(bundle.corr)
        nconv_h = cp.asnumpy(bundle.n_conv)
        conv_h = nconv_h >= 1

        best_llr_R[live_to_prior] = best_post_h.T
        best_res_R[live_to_prior] = best_res_h
        best_w_R[live_to_prior] = best_w_h
        best_corr_R[live_to_prior] = corr_h.T
        conv_R[live_to_prior] = conv_h
        nconv_R[live_to_prior] = nconv_h

        conv_quorum = np.zeros(cs, dtype=bool)
        for i in range(cs):
            cs_list = rec_cosets[i]
            if len(cs_list) >= quorum and len(set(cs_list)) == 1:
                conv_quorum[i] = True
        conv_R[chunk_start:chunk_start + cs] = conv_quorum

    def _rebatch(self, slot, old_bundle, target_B, live_to_prior,
                 conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R, nconv_R):
        """Slice active and padding columns into a smaller batch."""
        B = old_bundle.B
        live_idx_d = cp.where(old_bundle.found == 0)[0]
        frozen_idx_d = cp.where(old_bundle.found != 0)[0]
        live_count = int(live_idx_d.size)
        n_pad = target_B - live_count
        pad_idx_d = frozen_idx_d[:n_pad]
        new_order_d = cp.concatenate([live_idx_d, pad_idx_d])

        dropped_idx_d = frozen_idx_d[n_pad:]
        if dropped_idx_d.size > 0:
            dropped_idx_h = cp.asnumpy(dropped_idx_d)
            dp = live_to_prior[dropped_idx_h]
            best_llr_R[dp] = cp.asnumpy(old_bundle.best_post[:, dropped_idx_d]).T
            best_res_R[dp] = cp.asnumpy(old_bundle.best_res[dropped_idx_d])
            best_w_R[dp] = cp.asnumpy(
                old_bundle.best_weight[dropped_idx_d]).astype(np.float64)
            best_corr_R[dp] = cp.asnumpy(old_bundle.corr[:, dropped_idx_d]).T
            nconv_dropped = cp.asnumpy(old_bundle.n_conv[dropped_idx_d])
            nconv_R[dp] = nconv_dropped
            conv_R[dp] = nconv_dropped >= 1

        new_bundle = self._get_bundle(slot, target_B)
        new_bundle.synd[...] = old_bundle.synd[:, new_order_d]
        new_bundle.prior_in[...] = old_bundle.prior_in[:, new_order_d]
        new_bundle.best_post[...] = old_bundle.best_post[:, new_order_d]
        new_bundle.best_res[...] = old_bundle.best_res[new_order_d]
        new_bundle.best_weight[...] = old_bundle.best_weight[new_order_d]
        new_bundle.n_conv[...] = old_bundle.n_conv[new_order_d]
        new_bundle.corr[...] = old_bundle.corr[:, new_order_d]
        new_bundle.current_post[...] = old_bundle.current_post[:, new_order_d]
        new_bundle.found[...] = cp.concatenate([
            cp.zeros(live_count, dtype=cp.uint8),
            cp.ones(n_pad, dtype=cp.uint8),
        ])

        new_order_h = cp.asnumpy(new_order_d)
        return new_bundle, target_B, live_to_prior[new_order_h]

    # ---- top-level entry point -----------------------------------------------

    def run(self, syndromes, *, run_phase2: bool = True):
        """Decode a batch of syndromes."""
        syndromes = np.asarray(syndromes, dtype=np.uint8)
        n_shots = syndromes.shape[0]

        p = self._run_phase(syndromes, self.phase, self.batch_size)

        conv = p["converged"]
        config = np.array(["NC"] * n_shots, dtype=object)
        for i in range(n_shots):
            vi = int(p["variant_idx"][i])
            if conv[i] and 0 <= vi < len(self.phase.priors):
                ps = self.phase.priors[vi][0]
                config[i] = f"{self.phase.name}_p{ps}"

        return {
            "converged": conv,
            "correction": p["best_corr"],
            "posterior_llr": p["best_llr"],
            "best_residual": p["best_res"],
            "best_weight": p["best_weight"],
            "n_conv": p["n_conv"],
            "config": config,
        }


# Flooding belief propagation

FLOOD_TEMPLATED_KERNELS_SRC = r"""
#define DC_PAD {dc_pad}
#define DV_PAD {dv_pad}
#define BW {bwarp}
#define N_WARPS {n_warps}

extern "C" __global__ __launch_bounds__(BW * N_WARPS, 2)
void layered_check_compute_inplace(
    const int*   __restrict__ c2e,
    const int*   __restrict__ c_neigh,
    const int*   __restrict__ check_order,
    const int*   __restrict__ c_degrees,
    const unsigned char* __restrict__ synd,
    const float alpha,
    const float offset,
    const float llr_clip,
    const int B, const int m, const int n, const int E,
    const int layer_start,
    const float* __restrict__ posterior,
    float* __restrict__ c2v
) {{
    int c_pos = layer_start + blockIdx.x;
    if (c_pos >= m) return;
    int c = check_order[c_pos];
    int dc_c = c_degrees[c];

    int tx  = threadIdx.x;
    int wid = threadIdx.y;
    int b   = blockIdx.y * BW + tx;

    int k_start = (dc_c * wid) / N_WARPS;
    int k_end   = (dc_c * (wid + 1)) / N_WARPS;

    extern __shared__ unsigned char smem_raw[];
    int*   sh_c2e         = (int*)smem_raw;
    int*   sh_nbr         = sh_c2e + DC_PAD;
    float* part_min1      = (float*)(sh_nbr + DC_PAD);
    float* part_min2      = part_min1 + N_WARPS * BW;
    int*   part_argmin1   = (int*)(part_min2 + N_WARPS * BW);
    int*   part_count_neg = part_argmin1 + N_WARPS * BW;

    int total_threads = BW * N_WARPS;
    int linear_tid = wid * BW + tx;
    for (int i = linear_tid; i < dc_c; i += total_threads) {{
        sh_c2e[i] = c2e[c * DC_PAD + i];
        sh_nbr[i] = c_neigh[c * DC_PAD + i];
    }}
    __syncthreads();

    if (b >= B) return;
    int s_idx = synd[(long long)c * B + b];

    float min1 = 1e30f, min2 = 1e30f;
    int argmin1 = -1;
    unsigned my_signs = 0u;
    int slice_idx = 0;
    for (int k = k_start; k < k_end; k++) {{
        int e = sh_c2e[k];
        int v_idx = sh_nbr[k];
        float v = posterior[(long long)v_idx * B + b] - c2v[(long long)e * B + b];
        v = fminf(fmaxf(v, -llr_clip), llr_clip);
        my_signs |= ((unsigned)(v < 0.0f) << slice_idx);
        float av = fabsf(v);
        if (av < min1) {{ min2 = min1; min1 = av; argmin1 = k; }}
        else if (av < min2) {{ min2 = av; }}
        slice_idx++;
    }}
    int count_neg = __popc(my_signs);

    part_min1     [wid * BW + tx] = min1;
    part_min2     [wid * BW + tx] = min2;
    part_argmin1  [wid * BW + tx] = argmin1;
    part_count_neg[wid * BW + tx] = count_neg;
    __syncthreads();

    if (wid == 0) {{
        #pragma unroll
        for (int w = 1; w < N_WARPS; w++) {{
            float w_min1      = part_min1     [w * BW + tx];
            float w_min2      = part_min2     [w * BW + tx];
            int   w_argmin1   = part_argmin1  [w * BW + tx];
            int   w_count_neg = part_count_neg[w * BW + tx];
            count_neg += w_count_neg;
            if (w_min1 < min1) {{
                float new_min2 = (min1 < w_min2) ? min1 : w_min2;
                min1 = w_min1; argmin1 = w_argmin1; min2 = new_min2;
            }} else if (w_min1 == min1) {{
                int new_argmin1 = (w_argmin1 < argmin1) ? w_argmin1 : argmin1;
                float new_min2 = (min2 < w_min2) ? min2 : w_min2;
                if (w_min1 < new_min2) new_min2 = w_min1;
                argmin1 = new_argmin1; min2 = new_min2;
            }} else {{
                float new_min2 = (min2 < w_min1) ? min2 : w_min1;
                min2 = new_min2;
            }}
        }}
        part_min1     [tx] = min1;
        part_min2     [tx] = min2;
        part_argmin1  [tx] = argmin1;
        part_count_neg[tx] = count_neg;
    }}
    __syncthreads();

    min1      = part_min1     [tx];
    min2      = part_min2     [tx];
    argmin1   = part_argmin1  [tx];
    count_neg = part_count_neg[tx];

    int parity = (count_neg + s_idx) & 1;
    float pre = (parity ? -alpha : alpha);

    int slice_idx2 = 0;
    for (int k = k_start; k < k_end; k++) {{
        int e = sh_c2e[k];
        float min_excl = (k == argmin1) ? min2 : min1;
        // Offset min-sum: subtract a positive offset to approximate
        // sum-product. With offset=0 this is pure min-sum. Typical
        // offset values are 0.5 - 1.5 depending on check degree.
        min_excl = fmaxf(min_excl - offset, 0.0f);
        float sign_k = ((my_signs >> slice_idx2) & 1u) ? -1.0f : 1.0f;
        float new_msg = pre * sign_k * min_excl;
        c2v[(long long)e * B + b] = new_msg;
        slice_idx2++;
    }}
}}

extern "C" __global__ __launch_bounds__(BW * N_WARPS, 2)
void sum_product_check_compute_inplace(
    const int*   __restrict__ c2e,
    const int*   __restrict__ c_neigh,
    const int*   __restrict__ check_order,
    const int*   __restrict__ c_degrees,
    const unsigned char* __restrict__ synd,
    const float alpha,
    const float offset_unused,
    const float llr_clip,
    const int B, const int m, const int n, const int E,
    const int layer_start,
    const float* __restrict__ posterior,
    float* __restrict__ c2v
) {{
    // Sum-product BP check update in log-tanh domain.
    //
    //   For each check c with neighbors V and syndrome s_c, the c->v_i
    //   message is:
    //       L_{{c->v_i}} = (-1)^s_c * prod_{{j!=i}} sign(L_{{v_j->c}}) *
    //                      g( sum_{{j!=i}} g(|L_{{v_j->c}}|) )
    //   where g(x) = -log(tanh(x/2)) is involutive on x > 0. Equivalent
    //   to L = 2 * artanh( prod tanh(|L|/2) ) but numerically safer.
    //
    //   Two-pass implementation: pass 1 accumulates total_sum_g and
    //   total_count_neg across edges; pass 2 recomputes per-edge g and
    //   uses the exclusion formula sum_excl = total_sum_g - g_e.
    int c_pos = layer_start + blockIdx.x;
    if (c_pos >= m) return;
    int c = check_order[c_pos];
    int dc_c = c_degrees[c];

    int tx  = threadIdx.x;
    int wid = threadIdx.y;
    int b   = blockIdx.y * BW + tx;

    int k_start = (dc_c * wid) / N_WARPS;
    int k_end   = (dc_c * (wid + 1)) / N_WARPS;

    extern __shared__ unsigned char smem_raw[];
    int*   sh_c2e         = (int*)smem_raw;
    int*   sh_nbr         = sh_c2e + DC_PAD;
    float* part_sum_g     = (float*)(sh_nbr + DC_PAD);
    int*   part_count_neg = (int*)(part_sum_g + N_WARPS * BW);

    int total_threads = BW * N_WARPS;
    int linear_tid = wid * BW + tx;
    for (int i = linear_tid; i < dc_c; i += total_threads) {{
        sh_c2e[i] = c2e[c * DC_PAD + i];
        sh_nbr[i] = c_neigh[c * DC_PAD + i];
    }}
    __syncthreads();

    if (b >= B) return;
    int s_idx = synd[(long long)c * B + b];

    // Pass 1: accumulate sum_g and sign bits over our slice.
    float my_sum_g = 0.0f;
    unsigned my_signs = 0u;
    int slice_idx = 0;
    for (int k = k_start; k < k_end; k++) {{
        int e = sh_c2e[k];
        int v_idx = sh_nbr[k];
        float v = posterior[(long long)v_idx * B + b] - c2v[(long long)e * B + b];
        v = fminf(fmaxf(v, -llr_clip), llr_clip);
        my_signs |= ((unsigned)(v < 0.0f) << slice_idx);
        float av = fabsf(v);
        if (av < 1e-12f) av = 1e-12f;
        float t = tanhf(av * 0.5f);
        if (t > 0.99999988f) t = 0.99999988f;
        float g = -__logf(t);
        my_sum_g += g;
        slice_idx++;
    }}
    int my_count_neg = __popc(my_signs);

    part_sum_g    [wid * BW + tx] = my_sum_g;
    part_count_neg[wid * BW + tx] = my_count_neg;
    __syncthreads();

    // Cross-warp reduction (warp 0 reduces over all warps).
    if (wid == 0) {{
        #pragma unroll
        for (int w = 1; w < N_WARPS; w++) {{
            my_sum_g     += part_sum_g    [w * BW + tx];
            my_count_neg += part_count_neg[w * BW + tx];
        }}
        part_sum_g    [tx] = my_sum_g;
        part_count_neg[tx] = my_count_neg;
    }}
    __syncthreads();

    float total_sum_g = part_sum_g[tx];
    int   total_count_neg = part_count_neg[tx];

    int parity = (total_count_neg + s_idx) & 1;
    float pre = (parity ? -alpha : alpha);

    // Pass 2: write outputs using exclusion (recompute g).
    int slice_idx2 = 0;
    for (int k = k_start; k < k_end; k++) {{
        int e = sh_c2e[k];
        int v_idx = sh_nbr[k];
        float v = posterior[(long long)v_idx * B + b] - c2v[(long long)e * B + b];
        v = fminf(fmaxf(v, -llr_clip), llr_clip);
        float av = fabsf(v);
        if (av < 1e-12f) av = 1e-12f;
        float t = tanhf(av * 0.5f);
        if (t > 0.99999988f) t = 0.99999988f;
        float g = -__logf(t);
        float s_excl = total_sum_g - g;
        if (s_excl < 1e-12f) s_excl = 1e-12f;
        float t2 = tanhf(s_excl * 0.5f);
        if (t2 > 0.99999988f) t2 = 0.99999988f;
        float mag_out = -__logf(t2);
        float sign_k = ((my_signs >> slice_idx2) & 1u) ? -1.0f : 1.0f;
        float new_msg = pre * sign_k * mag_out;
        c2v[(long long)e * B + b] = new_msg;
        slice_idx2++;
    }}
}}

extern "C" __global__ void layered_var_resync_subset(
    const float* __restrict__ c2v,
    const int*   __restrict__ v2e,
    const float* __restrict__ prior,
    const int*   __restrict__ subset_idx,
    const int B, const int n_layer, const int E, const int DV_unused,
    float* __restrict__ posterior
) {{
    int blk = blockIdx.x;
    if (blk >= n_layer) return;
    int v = subset_idx[blk];
    int tx = threadIdx.x;
    int b = blockIdx.y * BW + tx;

    extern __shared__ int sh_v2e[];
    #pragma unroll
    for (int i = 0; i < (DV_PAD + BW - 1) / BW; i++) {{
        int kk = tx + i * BW;
        if (kk < DV_PAD) {{
            sh_v2e[kk] = v2e[v * DV_PAD + kk];
        }}
    }}
    __syncthreads();

    if (b >= B) return;
    float sum = 0.0f;
    #pragma unroll
    for (int k = 0; k < DV_PAD; k++) {{
        sum += c2v[(long long)sh_v2e[k] * B + b];
    }}
    posterior[(long long)v * B + b] = prior[(long long)v * B + b] + sum;
}}

// Multi-warp var resync kernel.
//
// (32, 8) = 256 threads = 8 warps. Grid.y = ceil(B / (BW * NWY)).
//
// Each block processes one variable across BW*NWY batch slots. Its warps interleave reads of c2v.
//
// `sh_v2e` is shared across warps in the same block (single shared
// allocation), loaded once per block.
//
// Coalescing: each warp reads c2v[e * B + b_warp..b_warp+31] which
// is 32 consecutive fp32 = 128 bytes = one cache line. Coalesced.
extern "C" __global__ void layered_var_resync_subset_mw(
    const float* __restrict__ c2v,
    const int*   __restrict__ v2e,
    const float* __restrict__ prior,
    const int*   __restrict__ subset_idx,
    const int B, const int n_layer, const int E, const int DV_unused,
    float* __restrict__ posterior
) {{
    int blk = blockIdx.x;
    if (blk >= n_layer) return;
    int v = subset_idx[blk];
    int tx = threadIdx.x;
    int wy = threadIdx.y;
    int nwy = blockDim.y;
    int b = blockIdx.y * (BW * nwy) + wy * BW + tx;

    extern __shared__ int sh_v2e[];
    int linear_tid = wy * BW + tx;
    int total_threads = BW * nwy;
    #pragma unroll
    for (int i = linear_tid; i < DV_PAD; i += total_threads) {{
        sh_v2e[i] = v2e[v * DV_PAD + i];
    }}
    __syncthreads();

    if (b >= B) return;
    float sum = 0.0f;
    #pragma unroll
    for (int k = 0; k < DV_PAD; k++) {{
        sum += c2v[(long long)sh_v2e[k] * B + b];
    }}
    posterior[(long long)v * B + b] = prior[(long long)v * B + b] + sum;
}}
"""


# Sparse graph matrices

def matrices(data):
    H=sp.csr_matrix((np.ones(len(data['h_indices']),np.uint8),data['h_indices'],data['h_indptr']),shape=tuple(data['h_shape']))
    L=sp.csr_matrix((np.ones(len(data['l_indices']),np.uint8),data['l_indices'],data['l_indptr']),shape=tuple(data['l_shape']))
    return H,L


# Parity and logical-word checks

AUDIT_CUDA = r"""
extern "C" __global__ void initialize(
    const unsigned char* syndrome, unsigned* residual, unsigned* logical,
    int checks, int batch, int words, int logical_words
) {
    int shot = blockIdx.y*blockDim.x + threadIdx.x;
    int word = blockIdx.x;
    if (shot >= batch) return;
    if (word < logical_words) logical[word*batch + shot] = 0;
    if (word >= words) return;
    unsigned value = 0;
    for (int i=0; i<32 && 32*word+i<checks; i++)
        value |= unsigned(syndrome[(32*word+i)*batch + shot]) << i;
    residual[word*batch + shot] = value;
}

template<typename T> __device__ bool selected(T value);
template<> __device__ bool selected<float>(float value) {return value < 0;}
template<> __device__ bool selected<unsigned char>(unsigned char value) {return value != 0;}

template<typename T> __global__ void apply_support(
    const T* correction, const int* hptr, const int* hrows,
    const int* lptr, const int* lrows, unsigned* residual, unsigned* logical,
    int batch, int columns, int tiled
) {
    int stride = blockDim.x * gridDim.x;
    for (int offset = blockIdx.x*blockDim.x + threadIdx.x; offset < columns*batch; offset += stride) {
        if (!selected(correction[offset])) continue;
        int column = tiled ? (offset/32)%columns : offset/batch;
        int shot = tiled ? (offset/(columns*32))*32 + (offset&31) : offset-column*batch;
        for (int e=hptr[column]; e<hptr[column+1]; e++) {
            int row = hrows[e];
            atomicXor(residual + (row>>5)*batch + shot, unsigned(1) << (row&31));
        }
        for (int e=lptr[column]; e<lptr[column+1]; e++) {
            int row = lrows[e];
            atomicXor(logical + (row>>5)*batch + shot, unsigned(1) << (row&31));
        }
    }
}

extern "C" __global__ void finish(
    const unsigned* residual, const unsigned* logical, int* invalid,
    unsigned char* prediction, int batch, int words, int observables
) {
    int shot = blockIdx.x*blockDim.x + threadIdx.x;
    if (shot >= batch) return;
    unsigned unsatisfied = 0;
    for (int i=0; i<words; i++) unsatisfied |= residual[i*batch + shot];
    invalid[shot] = (unsatisfied != 0);
    for (int q=0; q<observables; q++)
        prediction[q*batch + shot] = (logical[(q>>5)*batch + shot] >> (q&31)) & 1;
}
"""

def load_inputs(root, basis):
    with np.load(Path(root) / "inputs" / f"{basis}.npz") as arrays:
        return dict(arrays)

class SparseParityAudit:
    """Check actual correction support against every compact detector and logical."""

    def __init__(self, h, l, batch):
        self.checks, self.columns = h.shape
        self.observables = l.shape[0]
        self.batch = batch
        if self.columns * batch >= 1 << 31:
            raise ValueError("Parity audit batch is too large for its correction index")
        h_columns, l_columns = h.tocsc(), l.tocsc()
        self.hp = cp.asarray(h_columns.indptr, dtype=cp.int32)
        self.hr = cp.asarray(h_columns.indices, dtype=cp.int32)
        self.lp = cp.asarray(l_columns.indptr, dtype=cp.int32)
        self.lr = cp.asarray(l_columns.indices, dtype=cp.int32)
        self.syndrome_words = (self.checks + 31)//32
        self.logical_words = (self.observables + 31)//32
        self.residual = cp.empty((self.syndrome_words, batch), cp.uint32)
        self.logical = cp.empty((self.logical_words, batch), cp.uint32)
        module = cp.RawModule(
            code=AUDIT_CUDA, options=("--std=c++11",),
            name_expressions=("apply_support<float>", "apply_support<unsigned char>"),
        )
        self.initialize = module.get_function("initialize")
        self.apply_posterior = module.get_function("apply_support<float>")
        self.apply_bits = module.get_function("apply_support<unsigned char>")
        self.finish = module.get_function("finish")

    def emit(self, correction, syndrome, invalid, prediction, *, posterior, tiled=False):
        batch = np.int32(self.batch)
        word_count = np.int32(self.syndrome_words)
        lanes = (self.batch + 127)//128
        self.initialize(
            (max(self.syndrome_words, self.logical_words), lanes), (128,),
            (syndrome, self.residual, self.logical, np.int32(self.checks),
             batch, word_count, np.int32(self.logical_words)),
        )
        apply = self.apply_posterior if posterior else self.apply_bits
        tiles = min(4096, (self.columns*self.batch + 255)//256)
        apply(
            (tiles,), (256,), (correction, self.hp, self.hr, self.lp, self.lr,
                              self.residual, self.logical, batch, np.int32(self.columns),np.int32(tiled)),
        )
        self.finish(
            (lanes,), (128,), (self.residual, self.logical, invalid, prediction,
                              batch, word_count, np.int32(self.observables)),
        )

    def check_correction(self, correction, syndrome):
        corr = cp.ascontiguousarray(correction.T, dtype=cp.uint8)
        synd = cp.asarray(np.ascontiguousarray(syndrome.T), dtype=cp.uint8)
        invalid = cp.empty(self.batch, cp.int32)
        prediction = cp.empty((self.observables, self.batch), cp.uint8)
        self.emit(corr, synd, invalid, prediction, posterior=False)
        return dict(converged=cp.asnumpy(invalid)==0, prediction=cp.asnumpy(prediction).T)

def cpu_audit(h, l, syndrome, correction, result):
    """Check physical witnesses against the CSR detector and logical maps."""
    audited = np.all((h @ correction.T).T % 2 == syndrome, axis=1)
    prediction = (l @ correction.T).T % 2
    if not np.array_equal(audited, result["converged"]):
        raise ValueError("GPU and CPU disagree on compact syndrome parity")
    if not np.array_equal(prediction, result["prediction"]):
        raise ValueError("GPU and CPU disagree on a logical prediction")


# Conflict-free check schedule

def coloring(h, seed):
    """Greedy coloring and a full verification of the no-shared-variable invariant."""
    masks = [0]*h.shape[1]
    colors = np.empty(h.shape[0],np.int32)
    order = np.arange(h.shape[0]) if not seed else np.random.default_rng(seed).permutation(h.shape[0])
    for r in order:
        neighbors = h.indices[h.indptr[r]:h.indptr[r+1]]
        used = 0
        for v in neighbors:
            used |= masks[v]
        bit = (used+1) & ~used
        colors[r] = bit.bit_length()-1
        for v in neighbors:
            masks[v] |= bit
    order = np.argsort(colors,kind="stable").astype(np.int32)
    counts = np.bincount(colors)
    for group in np.split(order,np.cumsum(counts)[:-1]):
        columns = h[group].indices
        if len(np.unique(columns))!=len(columns):
            raise ValueError("Two checks in one color share a variable")
    return order, counts

@lru_cache(maxsize=12)
def check_kernels(dc, warps, tiled):
    source = FLOOD_TEMPLATED_KERNELS_SRC.split('extern "C" __global__ void layered_var_resync_subset')[0]
    source = source.format(dc_pad=dc,dv_pad=24,bwarp=32,n_warps=warps)
    if (dc+warps-1)//warps>32:
        raise ValueError("A check slice exceeds the sign cache")
    source = source.replace("const float* __restrict__ posterior", "float* __restrict__ posterior")
    source = source.replace("float* __restrict__ c2v", "__half* __restrict__ c2v")
    source = source.replace("- c2v[(long long)e * B + b]", "- __half2float(c2v[(long long)e * B + b])")
    base = "c2v[(long long)e * B + b] = new_msg;"
    if source.count(base)!=2:
        raise ValueError("Unexpected baseline CUDA template")
    source = source.replace(base, """
        const long long loc = (long long)e * B + b;
        const long long variable = (long long)sh_nbr[k] * B + b;
        __half rounded = __float2half_rn(fminf(24.f,fmaxf(-24.f,new_msg)));
        posterior[variable] += __half2float(rounded) - __half2float(c2v[loc]);
        c2v[loc] = rounded;""")
    if tiled:
        for var in ("e","v_idx","sh_nbr[k]"):
            limit = "E" if var=="e" else "n"
            source = source.replace("(long long)"+var+" * B + b",
                                    f"((long long)blockIdx.y*{limit}+{var})*32+tx")
    source = source.replace("tanhf(", "fast_tanh(")
    header = """
#include <cuda_fp16.h>
__device__ __forceinline__ float fast_tanh(float x) {
    float y; asm("tanh.approx.f32 %0, %1;" : "=f"(y) : "f"(x)); return y;
}
"""
    module = cp.RawModule(code=header+source)
    return (module.get_function("sum_product_check_compute_inplace"),
            module.get_function("layered_check_compute_inplace"))

class ColorGraph:
    def __init__(self,h,l,data,seed):
        self.h,self.l = h,l
        self.m,self.n = h.shape
        self.edges = h.nnz
        order,counts = coloring(h,seed)
        self.ranges = [(int(i),int(n)) for i,n in zip(np.r_[0,np.cumsum(counts)[:-1]],counts)]
        self.dc = int(np.diff(h.indptr).max())
        edge_ids = np.zeros((self.m,self.dc),np.int32)
        neighbors = np.zeros_like(edge_ids)
        for c in range(self.m):
            start,end = h.indptr[c:c+2]
            edge_ids[c,:end-start] = np.arange(start,end)
            neighbors[c,:end-start] = h.indices[start:end]
        self.arrays = tuple(cp.asarray(x) for x in (edge_ids,neighbors,order,np.diff(h.indptr).astype("i4")))
        p = data["probs"]
        self.prior = cp.asarray(np.log((1-p)/p).astype("f4"))

class ColorState:
    def __init__(self,graph,batch,*,warps=16,tiled=True,sp_iters=6,tau=3.,alpha=.99):
        if batch%32 or graph.n*batch>=1<<31:
            raise ValueError("Invalid colored BP batch")
        self.topology = graph
        self.batch,self.tiled = batch,tiled
        self.sp_iters,self.tau,self.alpha = sp_iters,tau,alpha
        self.warps = warps
        self.ksp,self.kms = check_kernels(graph.dc,warps,tiled)
        def shape(rows):
            return (batch//32,rows,32) if tiled else (rows,batch)
        self.messages = cp.empty(shape(graph.edges),cp.float16)
        self.post = cp.empty(shape(graph.n),cp.float32)
        self.synd = cp.zeros((graph.m,batch),cp.uint8)
        self.invalid = cp.empty(batch,cp.int32)
        self.prediction = cp.empty((graph.l.shape[0],batch),cp.uint8)
        self.audit = SparseParityAudit(graph.h,graph.l,batch)
        self.stream = cp.cuda.Stream(non_blocking=True)
        self.captures = {}
        self.post[:] = graph.prior[None,:,None] if tiled else graph.prior[:,None]
        self.messages.fill(0)
        self.audit.emit(self.post,self.synd,self.invalid,self.prediction,posterior=True,tiled=tiled)
        cp.cuda.Stream.null.synchronize()

    def capture(self,begin,end):
        key = (begin,end)
        if key in self.captures:
            return self.captures[key]
        g = self.topology
        with self.stream:
            self.stream.begin_capture()
            if begin==0:
                self.messages.fill(0)
                self.post[:] = g.prior[None,:,None] if self.tiled else g.prior[:,None]
            for iteration in range(begin,end):
                sp = iteration < self.sp_iters
                alpha = np.float32(self.alpha*(1-np.exp(-(iteration+1)/self.tau)))
                shared = (2*g.dc+(2 if sp else 4)*self.warps*32)*4
                kernel = self.ksp if sp else self.kms
                for off,count in g.ranges:
                    kernel((count,self.batch//32),(32,self.warps),
                           (*g.arrays,self.synd,alpha,np.float32(0),np.float32(64),
                            np.int32(self.batch),np.int32(g.m),np.int32(g.n),np.int32(g.edges),
                            np.int32(off),self.post,self.messages),shared_mem=shared)
            self.audit.emit(self.post,self.synd,self.invalid,self.prediction,posterior=True,tiled=self.tiled)
            captured = self.stream.end_capture()
        self.captures[key] = captured
        return captured

    def corrected_bits(self,count):
        if self.tiled:
            if count>32:
                raise ValueError("Witness sample spans tiles")
            values = self.post[0,:,:count]
        else:
            values = self.post[:,:count]
        return cp.asnumpy((values<0).T.astype(cp.uint8))

    def set_syndrome(self,syndrome):
        self.synd.set(np.ascontiguousarray(syndrome.T))
        cp.cuda.Stream.null.synchronize()

    def run(self,graph):
        graph.launch(stream=self.stream)
        self.stream.synchronize()
        return cp.asnumpy(self.invalid)==0, cp.asnumpy(self.prediction).T


# Low-weight residual search

@lru_cache(None)
def native():
    src=Path(__file__).with_name("residual.cpp")
    binary=Path(tempfile.gettempdir())/("memory-residual-"+sha256(src.read_bytes()).hexdigest()[:18]+".so")
    if not binary.exists():
        tmp=binary.with_suffix(f".{os.getpid()}.partial")
        subprocess.run(["c++","-std=c++17","-O3","-march=native","-shared","-fPIC",str(src),"-o",str(tmp)],check=True)
        tmp.replace(binary)
    lib=ct.CDLL(str(binary))
    lib.model_create.argtypes=[ct.c_int]+[ct.c_void_p]*4
    lib.model_create.restype=ct.c_void_p
    lib.model_error.restype=ct.c_char_p
    lib.model_free.argtypes=[ct.c_void_p]
    lib.finish_batch.argtypes=[ct.c_void_p,ct.c_void_p,ct.c_int,ct.c_int,ct.c_int]+[ct.c_void_p]*3
    lib.finish_batch.restype=ct.c_int
    return lib

class ResidualDecoder:
    def __init__(self,h,l):
        if h.shape[0]!=8500 or l.shape!=(54,h.shape[1]):
            raise ValueError("The vertical completion applies only to the verified C85 memory graph")
        h,l=h.tocsc(),l.tocsc()
        arrays=[np.ascontiguousarray(a,dtype=np.int32) for a in (h.indptr,h.indices,l.indptr,l.indices)]
        self.lib=native()
        self.model=self.lib.model_create(h.shape[1],*[x.ctypes.data for x in arrays])
        if not self.model:
            raise ValueError("C85 factorization: "+self.lib.model_error().decode())

    def close(self):
        if self.model:
            self.lib.model_free(self.model)
            self.model=None

    def solve(self,residual,limit=6,pairs=True):
        residual=np.ascontiguousarray(residual,dtype=np.uint32)
        if residual.ndim!=2 or residual.shape[1]!=266 or not 1<=limit<=20:
            raise ValueError("Invalid compact residual shape or bound")
        n=len(residual)
        counts=np.empty(n,"i4")
        edits=np.full((n,limit),-1,"i4")
        logical=np.zeros(n,"u8")
        status=self.lib.finish_batch(self.model,residual.ctypes.data,n,limit,int(pairs),
                                     counts.ctypes.data,edits.ctypes.data,logical.ctypes.data)
        if status:
            raise ValueError(f"Exact physical correction audit failed ({status})")
        return counts,edits,logical
