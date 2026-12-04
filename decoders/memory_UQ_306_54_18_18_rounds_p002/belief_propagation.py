"""GPU BP messages and row schedules."""
from __future__ import annotations

from dataclasses import dataclass
import cupy as cp
import numpy as np
import scipy.sparse as sp
import threading



# Gpu cuda flooding bp t1 fastvar

gpu_cuda_flooding_bp_t1_fastvar_DC_PAD = 160

gpu_cuda_flooding_bp_t1_fastvar_DV_PAD = 24

gpu_cuda_flooding_bp_t1_fastvar_BWARP = 32

gpu_cuda_flooding_bp_t1_fastvar_N_WARPS = 32

gpu_cuda_flooding_bp_t1_fastvar_NONTEMPLATED_KERNELS_SRC = """
extern "C" __global__ void residual_count(
    const float* __restrict__ posterior,
    const int*   __restrict__ c_neighbors_real,
    const int*   __restrict__ c_valid_real,
    const unsigned char* __restrict__ synd,
    const int B, const int m, const int n, const int DC_REAL,
    int* __restrict__ residual,
    unsigned char* __restrict__ unsat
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

extern "C" __global__ void var_near_unsat(
    const unsigned char* __restrict__ unsat,
    const int* __restrict__ v_checks,
    const int* __restrict__ v_valid,
    const int B, const int n, const int m, const int DV_REAL,
    unsigned char* __restrict__ near_mask
) {
    int v = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || v >= n) return;
    const int* nbr = v_checks + (long long)v * DV_REAL;
    const int* val = v_valid + (long long)v * DV_REAL;
    int any = 0;
    for (int k = 0; k < DV_REAL; k++) {
        int c = nbr[k];
        if (val[k] && c < m && unsat[(long long)c * B + b]) { any = 1; break; }
    }
    near_mask[(long long)v * B + b] = (unsigned char)any;
}

extern "C" __global__ void apply_relay_shared(
    const float* __restrict__ scaled_prior,
    const float* __restrict__ current,
    const unsigned char* __restrict__ mask,
    const float* __restrict__ gw,
    const float* __restrict__ gn,
    const int B, const int n,
    float* __restrict__ new_prior
) {
    int v = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || v >= n) return;
    long long off = (long long)v * B + b;
    float gamma = mask[off] ? gw[v] : gn[v];
    float p = scaled_prior[off];
    new_prior[off] = p + (current[off] - p) * gamma;
}

extern "C" __global__ void scale_prior(
    const float* __restrict__ channel_llr,
    const int B, const int n, const float scale,
    float* __restrict__ scaled_prior
) {
    int v = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || v >= n) return;
    scaled_prior[(long long)v * B + b] = channel_llr[v] * scale;
}

extern "C" __global__ void init_prior_override(
    const float* __restrict__ channel_llr,
    const float* __restrict__ prior_override,
    const int*   __restrict__ use_prior_override,
    const int B, const int n, const float scale,
    float* __restrict__ prior
) {
    int v = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || v >= n) return;
    long long off = (long long)v * B + b;
    prior[off] = use_prior_override[0]
        ? prior_override[off]
        : channel_llr[v] * scale;
}

extern "C" __global__ void mark_better(
    const int* __restrict__ residual_new,
    int* __restrict__ residual_best,
    unsigned char* __restrict__ better,
    const int B
) {
    int b = blockIdx.x * blockDim.x + threadIdx.x;
    if (b >= B) return;
    unsigned char use_new = residual_new[b] < residual_best[b];
    better[b] = use_new;
    if (use_new) residual_best[b] = residual_new[b];
}

extern "C" __global__ void copy_better(
    const float* __restrict__ posterior_new,
    const unsigned char* __restrict__ better,
    float* __restrict__ posterior_best,
    const int B, const int n
) {
    // All variable blocks read the same per-shot decision from mark_better.
    int v = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || v >= n) return;
    if (better[b]) {
        long long off = (long long)v * B + b;
        posterior_best[off] = posterior_new[off];
    }
}

extern "C" __global__ void zero_buffer_f32(
    float* __restrict__ buf,
    const long long n_elems
) {
    long long i = (long long)blockIdx.x * blockDim.x + threadIdx.x;
    if (i < n_elems) buf[i] = 0.0f;
}

extern "C" __global__ void zero_buffer_i32(
    int* __restrict__ buf,
    const long long n_elems
) {
    long long i = (long long)blockIdx.x * blockDim.x + threadIdx.x;
    if (i < n_elems) buf[i] = 0;
}

extern "C" __global__ void hard_decision(
    const float* __restrict__ posterior,  // (n, B)
    const int B, const int n,
    unsigned char* __restrict__ correction  // (n, B) uint8
) {
    // correction[v, b] = (posterior[v, b] < 0) ? 1 : 0
    long long v = blockIdx.x;
    long long b = (long long)blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || v >= n) return;
    long long off = v * B + b;
    correction[off] = (posterior[off] < 0.0f) ? 1 : 0;
}
"""

gpu_cuda_flooding_bp_t1_fastvar_TEMPLATED_KERNELS_SRC = """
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

def gpu_cuda_flooding_bp_t1_fastvar_build_arrays(H, dc_pad: int, dv_pad: int):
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
        raise ValueError(f'dc_max={dc_real} > dc_pad={dc_pad}')
    csc = csr.tocsc()
    csc_indptr = csc.indptr.astype(np.int32)
    csc_indices = csc.indices.astype(np.int32)
    dv_real = int(np.diff(csc_indptr).max())
    if dv_real > dv_pad:
        raise ValueError(f'dv_max={dv_real} > dv_pad={dv_pad}')
    edge_v = indices
    c2e = np.full((m, dc_pad), nnz, dtype=np.int32)
    c_neigh_padded = np.full((m, dc_pad), n, dtype=np.int32)
    c_neighbors = np.full((m, dc_real), n, dtype=np.int32)
    c_valid = np.zeros((m, dc_real), dtype=np.int32)
    for c in range(m):
        s, e = (indptr[c], indptr[c + 1])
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
        s, e = (csc_indptr[v], csc_indptr[v + 1])
        v_checks[v, :e - s] = csc_indices[s:e]
        v_valid[v, :e - s] = 1
    return dict(m=m, n=n, nnz=nnz, dc_pad=dc_pad, dv_pad=dv_pad, dc_real=dc_real, dv_real=dv_real, edge_v=edge_v, c2e=c2e, v2e=v2e, c_neigh_padded=c_neigh_padded, c_neighbors=c_neighbors, c_valid=c_valid, v_checks=v_checks, v_valid=v_valid)

def gpu_cuda_flooding_bp_t1_fastvar_layer_ranges(m: int, K: int):
    if K < 1 or K > m:
        raise ValueError(f'K must satisfy 1<=K<=m; got K={K}, m={m}')
    base = m // K
    rem = m - base * K
    ranges = []
    s = 0
    for k in range(K):
        sz = base + (1 if k < rem else 0)
        ranges.append((s, s + sz))
        s += sz
    return ranges

def _build_layer_touched_vars(H, K: int):
    H = sp.csr_matrix(H)
    m = H.shape[0]
    layer_ranges = gpu_cuda_flooding_bp_t1_fastvar_layer_ranges(m, K)
    pieces = []
    offsets = np.zeros(K + 1, dtype=np.int32)
    for k, (ls, le) in enumerate(layer_ranges):
        rows = H[ls:le]
        v_uniq = np.unique(rows.indices).astype(np.int32)
        pieces.append(v_uniq)
        offsets[k + 1] = offsets[k] + v_uniq.size
    flat = np.concatenate(pieces) if pieces else np.empty(0, dtype=np.int32)
    return (flat.astype(np.int32), offsets)

@dataclass
class _T1GraphBundle:
    graph: object
    synd: cp.ndarray
    channel_llr: cp.ndarray
    prior_override: cp.ndarray
    use_prior_override: cp.ndarray
    prior: cp.ndarray
    c2v: cp.ndarray
    posterior: cp.ndarray
    residual: cp.ndarray
    unsat: cp.ndarray
    near_mask: cp.ndarray
    gw_per_leg: list
    gn_per_leg: list
    posterior_best: cp.ndarray
    residual_best: cp.ndarray
    better_mask: cp.ndarray
    correction: cp.ndarray
    leg_corrections: cp.ndarray | None
    leg_residuals: cp.ndarray | None
    B: int

class FloodingBP:
    """Fixed-iteration GPU belief propagation.

    Fixed n_iters BP iterations, no early-exit, single CUDA graph per
    batch size B. Either flooding (default) or layered (K=64) schedule.

    converged[i] is True iff ``(H @ correction[i]) % 2 == syndrome[i]``.
    The decoder never returns a converged-but-wrong-syndrome answer.
    Logical-error counting is the caller's responsibility (compare
    L @ correction with the true observable).
    """
    BASE_SEED = 12345

    def __init__(self, H, channel_llr, *, schedule: str='flooding', n_iters: int=8, alpha: float | np.ndarray=1.0, alpha_schedule: str | None=None, alpha_max: float=0.9, alpha_tau: float=5.0, K: int=64, n_legs: int=1, prior_scales: tuple=(1.0, 0.8, 1.2), gw_max: float=6.0, gn_lo: float=0.5, gn_hi: float=1.5, algorithm: str='min_sum', hybrid_sp_iters: int=6, offset: float=0.0, message_clip: float | None=None, fast_var_resync: bool=True, var_nwy: int=4, dc_pad: int=gpu_cuda_flooding_bp_t1_fastvar_DC_PAD, dv_pad: int=gpu_cuda_flooding_bp_t1_fastvar_DV_PAD, return_posterior: bool=False, record_legs: bool=False, base_seed: int=12345, verbose: bool=True):
        """Configure the belief-propagation schedule.

        ``alpha`` may be a scalar (constant per-iter damping) or a 1D
        array of length ``n_iters`` (per-iter schedule). Alternatively,
        pass ``alpha_schedule="ramp"`` to use the schedule
        ``alpha_max * (1 - exp(-(t+1)/tau))`` with the given
        ``alpha_max`` and ``alpha_tau``.

        ``n_legs > 1`` enables a relay-BP cascade. Between legs, the
        prior is updated by the ``apply_relay_shared`` kernel using
        per-call random gw/gn vectors. Each leg uses ``prior_scales``
        cyclically to bias the prior. The best (lowest-residual)
        posterior across all legs is reported.
        """
        if schedule not in ('flooding', 'layered'):
            raise ValueError(f"schedule must be 'flooding' or 'layered'; got {schedule!r}")
        if algorithm not in ('min_sum', 'sum_product', 'hybrid'):
            raise ValueError(f"algorithm must be 'min_sum', 'sum_product', or 'hybrid'; got {algorithm!r}")
        if n_iters < 1:
            raise ValueError(f'n_iters must be >= 1; got {n_iters}')
        self.schedule = schedule
        self.n_iters = int(n_iters)
        if alpha_schedule == 'ramp':
            self.alpha = np.array([alpha_max * (1.0 - np.exp(-(t + 1) / alpha_tau)) for t in range(self.n_iters)], dtype=np.float32)
        elif alpha_schedule is None:
            arr = np.asarray(alpha, dtype=np.float32)
            if arr.ndim == 0:
                self.alpha = np.full(self.n_iters, float(arr), dtype=np.float32)
            elif arr.shape == (self.n_iters,):
                self.alpha = arr.astype(np.float32, copy=True)
            else:
                raise ValueError(f'alpha must be scalar or shape ({self.n_iters},); got shape {arr.shape}')
        else:
            raise ValueError(f"alpha_schedule must be None or 'ramp'; got {alpha_schedule!r}")
        self.K = int(K)
        self.n_legs = max(1, int(n_legs))
        self.prior_scales = tuple((float(s) for s in prior_scales))
        if not self.prior_scales:
            self.prior_scales = (1.0,)
        self.gw_max = float(gw_max)
        self.gn_lo = float(gn_lo)
        self.gn_hi = float(gn_hi)
        self.algorithm = algorithm
        self.hybrid_sp_iters = int(hybrid_sp_iters)
        self.offset = float(offset)
        self.message_clip = np.float32(1e+30) if message_clip is None else np.float32(message_clip)
        if not np.isfinite(self.message_clip) or self.message_clip <= 0:
            raise ValueError('message_clip must be a finite positive number')
        self.fast_var_resync = bool(fast_var_resync)
        self.var_nwy = int(var_nwy)
        self.return_posterior = bool(return_posterior)
        self.record_legs = bool(record_legs)
        arr = gpu_cuda_flooding_bp_t1_fastvar_build_arrays(H, dc_pad, dv_pad)
        self.m = arr['m']
        self.n = arr['n']
        self.E = arr['nnz']
        self.dc_pad = arr['dc_pad']
        self.dv_pad = arr['dv_pad']
        self.dc_real = arr['dc_real']
        self.dv_real = arr['dv_real']
        self.channel_llr = np.ascontiguousarray(channel_llr, dtype=np.float32)
        self.BASE_SEED = base_seed
        self._c2e_d = cp.asarray(arr['c2e'])
        self._c_neigh_padded_d = cp.asarray(arr['c_neigh_padded'])
        self._v2e_d = cp.asarray(arr['v2e'])
        self._c_neighbors_d = cp.asarray(arr['c_neighbors'])
        self._c_valid_d = cp.asarray(arr['c_valid'])
        self._v_checks_d = cp.asarray(arr['v_checks'])
        self._v_valid_d = cp.asarray(arr['v_valid'])
        H_csr = sp.csr_matrix(H)
        c_degrees = np.diff(H_csr.indptr).astype(np.int32)
        self._c_degrees_d = cp.asarray(c_degrees)
        if schedule == 'layered':
            flat, offsets = _build_layer_touched_vars(H, self.K)
            self._touched_flat_d = cp.asarray(flat)
            self._touched_offsets = offsets
            self._all_vars_d = None
        else:
            self._touched_flat_d = None
            self._touched_offsets = None
            self._all_vars_d = cp.arange(self.n, dtype=cp.int32)
        self._check_order_d = cp.arange(self.m, dtype=cp.int32)
        self._mod = cp.RawModule(code=gpu_cuda_flooding_bp_t1_fastvar_NONTEMPLATED_KERNELS_SRC)
        self._resid = self._mod.get_function('residual_count')
        self._near = self._mod.get_function('var_near_unsat')
        self._relay = self._mod.get_function('apply_relay_shared')
        self._scale_prior = self._mod.get_function('scale_prior')
        self._init_prior_override = self._mod.get_function('init_prior_override')
        self._mark_better = self._mod.get_function('mark_better')
        self._copy_better = self._mod.get_function('copy_better')
        self._zero_f32 = self._mod.get_function('zero_buffer_f32')
        self._zero_i32 = self._mod.get_function('zero_buffer_i32')
        self._hard_decision = self._mod.get_function('hard_decision')
        src = gpu_cuda_flooding_bp_t1_fastvar_TEMPLATED_KERNELS_SRC.format(dc_pad=int(self.dc_pad), dv_pad=int(self.dv_pad), bwarp=int(gpu_cuda_flooding_bp_t1_fastvar_BWARP), n_warps=int(gpu_cuda_flooding_bp_t1_fastvar_N_WARPS))
        self._tmod = cp.RawModule(code=src)
        self._lcompute_ms = self._tmod.get_function('layered_check_compute_inplace')
        self._lcompute_sp = self._tmod.get_function('sum_product_check_compute_inplace')
        if algorithm == 'sum_product':
            self._lcompute = self._lcompute_sp
        elif algorithm == 'min_sum':
            self._lcompute = self._lcompute_ms
        else:
            self._lcompute = self._lcompute_sp
        self._lresync_single_warp = self._tmod.get_function('layered_var_resync_subset')
        self._lresync_sub_mw = self._tmod.get_function('layered_var_resync_subset_mw')
        self._lresync_sub = self._lresync_sub_mw if self.fast_var_resync else self._lresync_single_warp
        smem_ms = self._smem_check_for('min_sum')
        smem_sp = self._smem_check_for('sum_product')
        smem_max = max(smem_ms, smem_sp)
        if smem_max > 48 * 1024:
            cap = int(cp.cuda.Device().attributes.get('MaxSharedMemoryPerBlockOptin', 0))
            if cap and smem_max > cap:
                raise RuntimeError(f'check kernel needs {smem_max} B of dynamic shmem but device opt-in cap is {cap} B (dc_pad={self.dc_pad}, BWARP={gpu_cuda_flooding_bp_t1_fastvar_BWARP}, N_WARPS={gpu_cuda_flooding_bp_t1_fastvar_N_WARPS}).')
            if smem_ms > 48 * 1024:
                self._lcompute_ms.max_dynamic_shared_size_bytes = smem_ms
            if smem_sp > 48 * 1024:
                self._lcompute_sp.max_dynamic_shared_size_bytes = smem_sp
        self._graph_cache: dict[int, _T1GraphBundle] = {}
        if verbose:
            if self.alpha.std() < 1e-06:
                alpha_str = f'alpha={float(self.alpha[0]):.3f}'
            else:
                alpha_str = f'alpha=[{self.alpha[0]:.3f}..{self.alpha[-1]:.3f}]'
            print(f'[T1] algorithm={self.algorithm} schedule={schedule} n_iters={self.n_iters} {alpha_str} K={self.K} n_legs={self.n_legs} prior_scales={self.prior_scales}')
            print(f'[T1] H={self.m}x{self.n} nnz={self.E} dc_real={self.dc_real} dv_real={self.dv_real} dc_pad={self.dc_pad} dv_pad={self.dv_pad}')

    def _smem_check(self) -> int:
        return max(self._smem_check_for('min_sum'), self._smem_check_for('sum_product'))

    def _smem_check_for(self, algo: str) -> int:
        n_partials = 2 if algo == 'sum_product' else 4
        return (2 * self.dc_pad + n_partials * gpu_cuda_flooding_bp_t1_fastvar_N_WARPS * gpu_cuda_flooding_bp_t1_fastvar_BWARP) * 4

    def _smem_resync(self) -> int:
        return self.dv_pad * 4

    def _emit_one_bp_solve(self, bundle, B: int) -> None:
        """Capture the configured number of check and variable updates in a CUDA graph."""
        m, n, E = (self.m, self.n, self.E)
        gy = (B + gpu_cuda_flooding_bp_t1_fastvar_BWARP - 1) // gpu_cuda_flooding_bp_t1_fastvar_BWARP
        check_block = (gpu_cuda_flooding_bp_t1_fastvar_BWARP, gpu_cuda_flooding_bp_t1_fastvar_N_WARPS)
        if self.fast_var_resync:
            nwy = self.var_nwy
            resync_block = (gpu_cuda_flooding_bp_t1_fastvar_BWARP, nwy)
            resync_gy = (B + gpu_cuda_flooding_bp_t1_fastvar_BWARP * nwy - 1) // (gpu_cuda_flooding_bp_t1_fastvar_BWARP * nwy)
        else:
            resync_block = (gpu_cuda_flooding_bp_t1_fastvar_BWARP,)
            resync_gy = gy
        smem_resync = self._smem_resync()
        for it in range(self.n_iters):
            a = float(self.alpha[it])
            if self.algorithm == 'hybrid':
                if it < self.hybrid_sp_iters:
                    cur_kernel = self._lcompute_sp
                    cur_smem = self._smem_check_for('sum_product')
                else:
                    cur_kernel = self._lcompute_ms
                    cur_smem = self._smem_check_for('min_sum')
            else:
                cur_kernel = self._lcompute
                cur_smem = self._smem_check_for(self.algorithm)
            smem_check = cur_smem
            if self.schedule == 'flooding':
                cur_kernel((m, gy), check_block, (self._c2e_d, self._c_neigh_padded_d, self._check_order_d, self._c_degrees_d, bundle.synd, np.float32(a), np.float32(self.offset), self.message_clip, np.int32(B), np.int32(m), np.int32(n), np.int32(E), np.int32(0), bundle.posterior, bundle.c2v), shared_mem=smem_check)
                self._lresync_sub((n, resync_gy), resync_block, (bundle.c2v, self._v2e_d, bundle.prior, self._all_vars_d, np.int32(B), np.int32(n), np.int32(E), np.int32(self.dv_pad), bundle.posterior), shared_mem=smem_resync)
            else:
                layer_ranges = gpu_cuda_flooding_bp_t1_fastvar_layer_ranges(m, self.K)
                offsets = self._touched_offsets
                for k_layer, (ls, le) in enumerate(layer_ranges):
                    cur_kernel((le - ls, gy), check_block, (self._c2e_d, self._c_neigh_padded_d, self._check_order_d, self._c_degrees_d, bundle.synd, np.float32(a), np.float32(self.offset), self.message_clip, np.int32(B), np.int32(m), np.int32(n), np.int32(E), np.int32(ls), bundle.posterior, bundle.c2v), shared_mem=smem_check)
                    off0 = int(offsets[k_layer])
                    off1 = int(offsets[k_layer + 1])
                    n_layer = off1 - off0
                    if n_layer == 0:
                        continue
                    subset_view = self._touched_flat_d[off0:off1]
                    self._lresync_sub((n_layer, resync_gy), resync_block, (bundle.c2v, self._v2e_d, bundle.prior, subset_view, np.int32(B), np.int32(n_layer), np.int32(E), np.int32(self.dv_pad), bundle.posterior), shared_mem=smem_resync)

    def _build_graph(self, B: int) -> _T1GraphBundle:
        m = self.m
        n = self.n
        E = self.E
        synd_d = cp.zeros((m, B), dtype=cp.uint8)
        prior_d = cp.zeros((n, B), dtype=cp.float32)
        channel_d = cp.asarray(self.channel_llr)
        prior_override_d = cp.zeros((n, B), dtype=cp.float32)
        use_prior_override_d = cp.zeros((1,), dtype=cp.int32)
        c2v_d = cp.zeros((E + 1, B), dtype=cp.float32)
        posterior_d = cp.zeros((n, B), dtype=cp.float32)
        residual_d = cp.zeros((B,), dtype=cp.int32)
        unsat_d = cp.zeros((m, B), dtype=cp.uint8)
        near_d = cp.zeros((n, B), dtype=cp.uint8)
        posterior_best_d = cp.zeros((n, B), dtype=cp.float32)
        residual_best_d = cp.zeros((B,), dtype=cp.int32)
        better_mask_d = cp.zeros((B,), dtype=cp.uint8)
        correction_d = cp.zeros((n, B), dtype=cp.uint8)
        leg_corrections_d = cp.zeros((self.n_legs, n, B), dtype=cp.uint8) if self.record_legs else None
        leg_residuals_d = cp.zeros((self.n_legs, B), dtype=cp.int32) if self.record_legs else None
        gw_per_leg = [cp.zeros((n,), dtype=cp.float32) for _ in range(self.n_legs)]
        gn_per_leg = [cp.zeros((n,), dtype=cp.float32) for _ in range(self.n_legs)]
        bundle = _T1GraphBundle(graph=None, synd=synd_d, channel_llr=channel_d, prior_override=prior_override_d, use_prior_override=use_prior_override_d, prior=prior_d, c2v=c2v_d, posterior=posterior_d, residual=residual_d, unsat=unsat_d, near_mask=near_d, gw_per_leg=gw_per_leg, gn_per_leg=gn_per_leg, posterior_best=posterior_best_d, residual_best=residual_best_d, better_mask=better_mask_d, correction=correction_d, leg_corrections=leg_corrections_d, leg_residuals=leg_residuals_d, B=B)
        gy = (B + gpu_cuda_flooding_bp_t1_fastvar_BWARP - 1) // gpu_cuda_flooding_bp_t1_fastvar_BWARP
        threads_per_block = 256
        c2v_blocks = (E + 1) * B
        c2v_grid = (c2v_blocks + threads_per_block - 1) // threads_per_block
        capture_stream = cp.cuda.Stream(non_blocking=True)
        with capture_stream:
            capture_stream.begin_capture()
            self._init_prior_override((n, gy), (gpu_cuda_flooding_bp_t1_fastvar_BWARP,), (channel_d, prior_override_d, use_prior_override_d, np.int32(B), np.int32(n), np.float32(self.prior_scales[0]), prior_d))
            posterior_d[...] = prior_d
            self._zero_f32((c2v_grid,), (threads_per_block,), (c2v_d, np.int64(c2v_blocks)))
            self._zero_i32(((B + 255) // 256,), (256,), (residual_best_d, np.int64(B)))
            for leg in range(self.n_legs):
                self._emit_one_bp_solve(bundle, B)
                self._zero_i32(((B + 255) // 256,), (256,), (residual_d, np.int64(B)))
                self._resid((m, gy), (gpu_cuda_flooding_bp_t1_fastvar_BWARP,), (posterior_d, self._c_neighbors_d, self._c_valid_d, synd_d, np.int32(B), np.int32(m), np.int32(n), np.int32(self.dc_real), residual_d, unsat_d))
                if self.record_legs:
                    leg_residuals_d[leg, ...] = residual_d
                    self._hard_decision((n, gy), (gpu_cuda_flooding_bp_t1_fastvar_BWARP,), (posterior_d, np.int32(B), np.int32(n), leg_corrections_d[leg]))
                if leg == 0:
                    posterior_best_d[...] = posterior_d
                    residual_best_d[...] = residual_d
                else:
                    self._mark_better(((B + 255) // 256,), (256,), (residual_d, residual_best_d, better_mask_d, np.int32(B)))
                    self._copy_better((n, gy), (gpu_cuda_flooding_bp_t1_fastvar_BWARP,), (posterior_d, better_mask_d, posterior_best_d, np.int32(B), np.int32(n)))
                if leg < self.n_legs - 1:
                    self._near((n, gy), (gpu_cuda_flooding_bp_t1_fastvar_BWARP,), (unsat_d, self._v_checks_d, self._v_valid_d, np.int32(B), np.int32(n), np.int32(m), np.int32(self.dv_real), near_d))
                    scale_next = float(self.prior_scales[(leg + 1) % len(self.prior_scales)])
                    self._scale_prior((n, gy), (gpu_cuda_flooding_bp_t1_fastvar_BWARP,), (channel_d, np.int32(B), np.int32(n), np.float32(scale_next), prior_d))
                    self._relay((n, gy), (gpu_cuda_flooding_bp_t1_fastvar_BWARP,), (prior_d, posterior_d, near_d, gw_per_leg[leg], gn_per_leg[leg], np.int32(B), np.int32(n), prior_d))
                    posterior_d[...] = prior_d
                    self._zero_f32((c2v_grid,), (threads_per_block,), (c2v_d, np.int64(c2v_blocks)))
            posterior_d[...] = posterior_best_d
            residual_d[...] = residual_best_d
            self._hard_decision((n, gy), (gpu_cuda_flooding_bp_t1_fastvar_BWARP,), (posterior_d, np.int32(B), np.int32(n), correction_d))
            graph = capture_stream.end_capture()
        bundle.graph = graph
        return bundle

    def _get_or_build_graph(self, B: int) -> _T1GraphBundle:
        bundle = self._graph_cache.get(B)
        if bundle is None:
            bundle = self._build_graph(B)
            self._graph_cache[B] = bundle
        return bundle

    def run(self, syndromes, priors=None, *, run_phase2=None, seed=None, return_device_correction=False):
        """Decode a batch of syndromes."""
        del run_phase2
        syndromes = np.asarray(syndromes, dtype=np.uint8)
        B = syndromes.shape[0]
        if syndromes.shape[1] != self.m:
            raise ValueError(f'syndrome shape {syndromes.shape} != (B={B}, m={self.m})')
        bundle = self._get_or_build_graph(B)
        synd_mB = np.ascontiguousarray(syndromes.T)
        bundle.synd[...] = cp.asarray(synd_mB)
        if priors is None:
            bundle.use_prior_override[...] = 0
        else:
            prior_h = np.asarray(priors, dtype=np.float32)
            if prior_h.shape == (self.n,):
                prior_h = np.broadcast_to(prior_h, (B, self.n))
            if prior_h.shape != (B, self.n):
                raise ValueError(f'prior shape {prior_h.shape} must be (n={self.n},) or (B={B}, n={self.n})')
            bundle.prior_override[...] = cp.asarray(np.ascontiguousarray(prior_h.T))
            bundle.use_prior_override[...] = 1
        if self.n_legs > 1:
            seed_use = self.BASE_SEED if seed is None else int(seed)
            rng = np.random.default_rng(seed_use)
            for leg in range(self.n_legs):
                gw_h = rng.uniform(0.0, self.gw_max, size=self.n).astype(np.float32)
                gn_h = rng.uniform(self.gn_lo, self.gn_hi, size=self.n).astype(np.float32)
                bundle.gw_per_leg[leg][...] = cp.asarray(gw_h)
                bundle.gn_per_leg[leg][...] = cp.asarray(gn_h)
            self.BASE_SEED = self.BASE_SEED * 1103515245 + 12345 & 4294967295
        bundle.graph.launch()
        cp.cuda.Stream.null.synchronize()
        residual_h = cp.asnumpy(bundle.residual)
        converged = residual_h == 0
        config = np.array(['T1' if c else 'NC' for c in converged], dtype=object)
        out = {'converged': converged, 'best_residual': residual_h, 'config': config, 'n_iters_used': self.n_iters}
        if return_device_correction:
            out['correction_device'] = bundle.correction.T
            if self.record_legs:
                out['leg_corrections_device'] = bundle.leg_corrections.transpose(0, 2, 1)
        else:
            out['correction'] = cp.asnumpy(bundle.correction).T
            if self.record_legs:
                out['leg_corrections'] = cp.asnumpy(bundle.leg_corrections).transpose(0, 2, 1)
        if self.record_legs:
            out['leg_residuals'] = cp.asnumpy(bundle.leg_residuals)
        if self.return_posterior:
            out['posterior_llr'] = cp.asnumpy(bundle.posterior).T
        else:
            out['posterior_llr'] = np.empty((B, 0), dtype=np.float32)
        return out



layered_quorum_DC_PAD = 160

layered_quorum_DV_PAD = 24

layered_quorum_BWARP = 32

layered_quorum_N_WARPS = 32

_REBATCH_BUCKETS = (32, 64, 96, 128, 256, 512)

layered_quorum_NONTEMPLATED_KERNELS_SRC = """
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

layered_quorum_TEMPLATED_KERNELS_SRC = """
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

def layered_quorum_build_arrays(H, dc_pad: int, dv_pad: int):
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
        raise ValueError(f'dc_max={dc_real} > dc_pad={dc_pad}')
    csc = csr.tocsc()
    csc_indptr = csc.indptr.astype(np.int32)
    csc_indices = csc.indices.astype(np.int32)
    dv_real = int(np.diff(csc_indptr).max())
    if dv_real > dv_pad:
        raise ValueError(f'dv_max={dv_real} > dv_pad={dv_pad}')
    edge_v = indices
    c2e = np.full((m, dc_pad), nnz, dtype=np.int32)
    c_neigh_padded = np.full((m, dc_pad), n, dtype=np.int32)
    c_neighbors = np.full((m, dc_real), n, dtype=np.int32)
    c_valid = np.zeros((m, dc_real), dtype=np.int32)
    for c in range(m):
        s, e = (indptr[c], indptr[c + 1])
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
        s, e = (csc_indptr[v], csc_indptr[v + 1])
        v_checks[v, :e - s] = csc_indices[s:e]
        v_valid[v, :e - s] = 1
    return dict(m=m, n=n, nnz=nnz, dc_pad=dc_pad, dv_pad=dv_pad, dc_real=dc_real, dv_real=dv_real, edge_v=edge_v, c2e=c2e, v2e=v2e, c_neigh_padded=c_neigh_padded, c_neighbors=c_neighbors, c_valid=c_valid, v_checks=v_checks, v_valid=v_valid)

def _alpha_schedule(max_iter: int, alpha_max: float, tau: float, const: bool) -> np.ndarray:
    """Build the per-iteration damping schedule."""
    if const:
        return np.full(max_iter, np.float32(alpha_max), dtype=np.float32)
    return np.array([alpha_max * (1.0 - np.exp(-(t + 1) / tau)) for t in range(max_iter)], dtype=np.float32)

def layered_quorum_layer_ranges(m: int, K: int):
    if K < 1 or K > m:
        raise ValueError(f'K must satisfy 1<=K<=m; got K={K}, m={m}')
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
    norm = [(int(s), int(e)) for s, e in layers]
    for s, e in norm:
        if not 0 <= s < e <= m:
            raise ValueError(f'layer range ({s}, {e}) out of bounds for m={m}')
    by_start = sorted(norm)
    cursor = 0
    for s, e in by_start:
        if s != cursor:
            raise ValueError(f'explicit layers must tile [0, {m}) exactly; gap/overlap at row {cursor} (next range starts at {s})')
        cursor = e
    if cursor != m:
        raise ValueError(f'explicit layers must tile [0, {m}) exactly; coverage ends at {cursor}')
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
    return (flat.astype(np.int32), offsets)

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
    num_sets: int = 40
    leg_max_iter: int = 60
    gamma0: float = 0.1
    gamma0_iters: int = 80
    gamma_center: float = 0.21
    gamma_width: float = 0.9
    alpha: float = 1.0
    alpha_const: bool = True
    tau: float = 5.0
    quorum: int = 2

    @property
    def n_runs(self) -> int:
        return self.num_sets + 1

QUORUM_PHASE = QuorumPhase('layered_quorum', [(1.0, 0.0)], num_sets=40, leg_max_iter=60, gamma0=0.1, gamma0_iters=80, gamma_center=0.21, gamma_width=0.9, alpha=1.0, alpha_const=True, quorum=2)

@dataclass
class _GraphBundle:
    """Per-(slot, B) bundle: persistent device buffers + 2 cuda graphs."""
    leg0_graph: object
    legN_graph: object
    synd: cp.ndarray
    prior_in: cp.ndarray
    prior: cp.ndarray
    c2v: cp.ndarray
    posterior: cp.ndarray
    m_prev: cp.ndarray
    residual: cp.ndarray
    unsat: cp.ndarray
    weight: cp.ndarray
    best_post: cp.ndarray
    best_res: cp.ndarray
    best_weight: cp.ndarray
    n_conv: cp.ndarray
    corr: cp.ndarray
    found: cp.ndarray
    current_post: cp.ndarray
    gamma: cp.ndarray
    B: int

class LayeredQuorumBP:
    """Layered belief propagation with configurable check order and coset-quorum acceptance."""
    BASE_SEED = 12345
    record_cosets = True

    def __init__(self, H, channel_llr, *, obs_matrix, K: int=64, phase: QuorumPhase=QUORUM_PHASE, batch_size: int=64, dc_pad: int=layered_quorum_DC_PAD, dv_pad: int=layered_quorum_DV_PAD, base_seed: int=12345, rebatch: bool=True, rebatch_buckets: tuple=_REBATCH_BUCKETS, num_slots: int=1, prebuild_bundles: bool=False, n_warps: int=layered_quorum_N_WARPS, lb_min_blocks: int | None=1, conv_rows=None, weight_llr=None, layers=None):
        if num_slots < 1:
            raise ValueError(f'num_slots must be >= 1; got {num_slots}')
        if int(phase.quorum) < 1:
            raise ValueError(f'quorum must be >= 1; got {phase.quorum}')
        arr = layered_quorum_build_arrays(H, dc_pad, dv_pad)
        self.m = arr['m']
        self.n = arr['n']
        self.E = arr['nnz']
        self.dc_pad = arr['dc_pad']
        self.dv_pad = arr['dv_pad']
        self.dc_real = arr['dc_real']
        self.dv_real = arr['dv_real']
        self.channel_llr = np.ascontiguousarray(channel_llr, dtype=np.float32)
        self.K = K
        self.phase = phase
        import cupyx.scipy.sparse as cusp
        L_csr = sp.csr_matrix(obs_matrix)
        self.k = int(L_csr.shape[0])
        self._L_gpu = cusp.csr_matrix(L_csr.astype(np.float32))
        self.batch_size = batch_size
        self.BASE_SEED = base_seed
        self.rebatch = bool(rebatch)
        self.rebatch_buckets = tuple(rebatch_buckets)
        self.num_slots = int(num_slots)
        if int(n_warps) < 1 or int(n_warps) & int(n_warps) - 1 != 0:
            raise ValueError(f'n_warps must be a positive power of 2; got {n_warps}')
        self.n_warps = int(n_warps)
        max_elems_per_warp = (int(self.dc_pad) + self.n_warps - 1) // self.n_warps
        if max_elems_per_warp > 64:
            raise ValueError(f'n_warps={self.n_warps} too small for dc_pad={self.dc_pad}: max_elems_per_warp={max_elems_per_warp} exceeds 64-bit sign cache.')
        if lb_min_blocks is None:
            self.lb_min_blocks = max(1, 2048 // (self.n_warps * layered_quorum_BWARP))
        else:
            self.lb_min_blocks = int(lb_min_blocks)
        if layers is not None:
            self._layers = _validate_layers(layers, self.m)
        else:
            self._layers = layered_quorum_layer_ranges(self.m, self.K)
        if conv_rows is not None:
            cr = np.ascontiguousarray(np.asarray(conv_rows, dtype=np.int32))
            if cr.ndim != 1 or cr.size == 0:
                raise ValueError('conv_rows must be a non-empty 1-D index array')
            if int(cr.min()) < 0 or int(cr.max()) >= self.m:
                raise ValueError(f'conv_rows indices out of range [0, {self.m})')
            self._conv_rows_d = cp.asarray(cr)
            self.n_conv_rows = int(cr.size)
        else:
            self._conv_rows_d = None
            self.n_conv_rows = self.m
        self._c2e_d = cp.asarray(arr['c2e'])
        self._c_neigh_padded_d = cp.asarray(arr['c_neigh_padded'])
        self._v2e_d = cp.asarray(arr['v2e'])
        self._c_neighbors_d = cp.asarray(arr['c_neighbors'])
        self._c_valid_d = cp.asarray(arr['c_valid'])
        self._v_checks_d = cp.asarray(arr['v_checks'])
        self._v_valid_d = cp.asarray(arr['v_valid'])
        H_csr = sp.csr_matrix(H)
        c_degrees = np.diff(H_csr.indptr).astype(np.int32)
        self._c_degrees_d = cp.asarray(c_degrees)
        flat, offsets = _build_layer_touched_vars_from_ranges(H, self._layers)
        self._touched_flat_d = cp.asarray(flat)
        self._touched_offsets = offsets
        self._check_order_d = cp.arange(self.m, dtype=cp.int32)
        self._mod = cp.RawModule(code=layered_quorum_NONTEMPLATED_KERNELS_SRC)
        self._resid = self._mod.get_function('residual_count')
        self._resid_idx = self._mod.get_function('residual_count_idx')
        self._weight = self._mod.get_function('compute_weight')
        self._sel_perb_init = self._mod.get_function('select_perb_init')
        self._sel_perb_step = self._mod.get_function('select_perb_step')
        self._sel_var_init = self._mod.get_function('select_var_init')
        self._sel_var_step = self._mod.get_function('select_var_step')
        src = layered_quorum_TEMPLATED_KERNELS_SRC.format(dc_pad=int(self.dc_pad), dv_pad=int(self.dv_pad), bwarp=int(layered_quorum_BWARP), n_warps=int(self.n_warps), lb_min_blocks=int(self.lb_min_blocks))
        self._tmod = cp.RawModule(code=src)
        self._lcompute = self._tmod.get_function('layered_check_compute_inplace')
        self._lresync_sub = self._tmod.get_function('layered_var_resync_subset')
        self._mem_init = self._tmod.get_function('memory_iter_init')
        smem_check = self._smem_check()
        if smem_check > 48 * 1024:
            cap = int(cp.cuda.Device().attributes.get('MaxSharedMemoryPerBlockOptin', 0))
            if cap and smem_check > cap:
                raise RuntimeError(f'check kernel needs {smem_check} B of dynamic shmem but device opt-in cap is {cap} B.')
            self._lcompute.max_dynamic_shared_size_bytes = smem_check
        self._slot_streams = [cp.cuda.Stream(non_blocking=True) for _ in range(self.num_slots)]
        self._slot_graph_caches: list[dict[tuple, _GraphBundle]] = [{} for _ in range(self.num_slots)]
        self._channel_llr_d = cp.asarray(self.channel_llr)
        if weight_llr is not None:
            wl = np.ascontiguousarray(np.asarray(weight_llr, dtype=np.float32))
            if wl.shape != (self.n,):
                raise ValueError(f'weight_llr must have shape ({self.n},); got {wl.shape}')
            self._weight_vec_d = cp.asarray(wl)
        else:
            self._weight_vec_d = self._channel_llr_d
        if c_degrees.size:
            print(f"[layered quorum] dc: min={int(c_degrees.min())} avg={float(c_degrees.mean()):.1f} max={int(c_degrees.max())} DC_PAD={int(self.dc_pad)} N_WARPS={self.n_warps} lb={self.lb_min_blocks} num_sets={phase.num_sets} Tr={phase.leg_max_iter} T0={phase.gamma0_iters} gamma0={phase.gamma0} gctr={phase.gamma_center} gwid={phase.gamma_width} alpha={phase.alpha} const={phase.alpha_const} quorum={phase.quorum} num_slots={self.num_slots} conv_rows={self.n_conv_rows}/{self.m} layers={len(self._layers)} weight_vec={('custom' if weight_llr is not None else 'channel_llr')}")
        self._alpha0 = _alpha_schedule(phase.gamma0_iters, phase.alpha, phase.tau, phase.alpha_const)
        self._alphaN = _alpha_schedule(phase.leg_max_iter, phase.alpha, phase.tau, phase.alpha_const)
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
            print(f'[layered quorum] prebuilt {n_built} bundles in {_time.perf_counter() - t_pb:.1f}s')

    def _smem_check(self) -> int:
        return (2 * self.dc_pad + 4 * self.n_warps * layered_quorum_BWARP) * 4

    def _smem_resync(self) -> int:
        return self.dv_pad * 4

    def _build_bundle(self, B: int) -> _GraphBundle:
        """Allocate persistent buffers + capture leg-0 and leg-N graphs."""
        m, n, E = (self.m, self.n, self.E)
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
        gy = (B + layered_quorum_BWARP - 1) // layered_quorum_BWARP
        check_block = (layered_quorum_BWARP, self.n_warps)
        resync_block = (layered_quorum_BWARP,)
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
                self._mem_init((n, gy), (layered_quorum_BWARP,), (prior_in_d, m_prev_d, gamma_d, c2v_d, self._v2e_d, np.int32(B), np.int32(n), np.int32(E), prior_d, posterior_d))
                for k_layer, (ls, le) in enumerate(layer_ranges):
                    self._lcompute((le - ls, gy), check_block, (self._c2e_d, self._c_neigh_padded_d, self._check_order_d, self._c_degrees_d, synd_d, np.float32(a), np.int32(B), np.int32(m), np.int32(n), np.int32(E), np.int32(ls), posterior_d, c2v_d), shared_mem=smem_check)
                    off0 = int(offsets[k_layer])
                    off1 = int(offsets[k_layer + 1])
                    n_layer = off1 - off0
                    if n_layer == 0:
                        continue
                    subset_view = self._touched_flat_d[off0:off1]
                    self._lresync_sub((n_layer, gy), resync_block, (c2v_d, self._v2e_d, prior_d, subset_view, np.int32(B), np.int32(n_layer), np.int32(E), np.int32(self.dv_pad), posterior_d), shared_mem=smem_resync)
                m_prev_d[...] = posterior_d

        def _capture_residual_weight():
            residual_d.fill(0)
            if self._conv_rows_d is not None:
                self._resid_idx((self.n_conv_rows, gy), (layered_quorum_BWARP,), (posterior_d, self._c_neighbors_d, self._c_valid_d, synd_d, self._conv_rows_d, np.int32(B), np.int32(self.n_conv_rows), np.int32(n), np.int32(self.dc_real), residual_d, unsat_d))
            else:
                self._resid((m, gy), (layered_quorum_BWARP,), (posterior_d, self._c_neighbors_d, self._c_valid_d, synd_d, np.int32(B), np.int32(m), np.int32(n), np.int32(self.dc_real), residual_d, unsat_d))
            weight_d.fill(0)
            self._weight((B,), w_block, (posterior_d, self._weight_vec_d, np.int32(n), np.int32(B), weight_d), shared_mem=w_smem)
        cap0 = cp.cuda.Stream(non_blocking=True)
        with cap0:
            cap0.begin_capture()
            m_prev_d[...] = prior_in_d
            _capture_bp_iters(self._alpha0)
            _capture_residual_weight()
            self._sel_var_init((n, gy), (layered_quorum_BWARP,), (posterior_d, np.int32(n), np.int32(B), best_post_d, current_post_d, corr_d))
            self._sel_perb_init(pb_grid, pb_block, (residual_d, weight_d, np.int32(B), quorum_nconv, best_res_d, best_weight_d, n_conv_d, found_d))
            graph0 = cap0.end_capture()
        capN = cp.cuda.Stream(non_blocking=True)
        with capN:
            capN.begin_capture()
            m_prev_d[...] = current_post_d
            _capture_bp_iters(self._alphaN)
            _capture_residual_weight()
            self._sel_var_step((n, gy), (layered_quorum_BWARP,), (posterior_d, residual_d, weight_d, best_res_d, best_weight_d, n_conv_d, found_d, quorum_nconv, np.int32(n), np.int32(B), best_post_d, current_post_d, corr_d))
            self._sel_perb_step(pb_grid, pb_block, (residual_d, weight_d, np.int32(B), quorum_nconv, best_res_d, best_weight_d, n_conv_d, found_d))
            graphN = capN.end_capture()
        return _GraphBundle(leg0_graph=graph0, legN_graph=graphN, synd=synd_d, prior_in=prior_in_d, prior=prior_d, c2v=c2v_d, posterior=posterior_d, m_prev=m_prev_d, residual=residual_d, unsat=unsat_d, weight=weight_d, best_post=best_post_d, best_res=best_res_d, best_weight=best_weight_d, n_conv=n_conv_d, corr=corr_d, found=found_d, current_post=current_post_d, gamma=gamma_d, B=B)

    def _get_bundle(self, slot: int, B: int) -> _GraphBundle:
        cache = self._slot_graph_caches[slot]
        bundle = cache.get(B)
        if bundle is None:
            bundle = self._build_bundle(B)
            cache[B] = bundle
        return bundle

    def _gen_prior_single(self, n_shots, scale, noise_std, seed_offset):
        n_var = self.n
        if noise_std == 0.0:
            return np.tile((self.channel_llr * scale)[:, None], (1, n_shots))
        priors = np.empty((n_var, n_shots), dtype=np.float32)
        for si in range(n_shots):
            seed = self.BASE_SEED + seed_offset + si * 997 & 4294967295
            rng = np.random.default_rng(seed)
            noise = rng.normal(0, noise_std, size=n_var).astype(np.float32)
            priors[:, si] = self.channel_llr * scale * (1.0 + noise)
        return priors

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
                        self._run_chunk_legs(0, rem_syndromes, chunk_start, batch_size, prior_idx, scale, noise_std, phase, conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R, nconv_R)
            else:
                slot_chunk_starts = [chunk_starts[s::self.num_slots] for s in range(self.num_slots)]
                threads = []
                worker_excs: list = [None] * self.num_slots
                for slot in range(self.num_slots):
                    t = threading.Thread(target=self._slot_worker, args=(slot, slot_chunk_starts[slot], rem_syndromes, batch_size, prior_idx, scale, noise_std, phase, conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R, nconv_R, worker_excs))
                    threads.append(t)
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                for exc in worker_excs:
                    if exc is not None:
                        raise exc
            out_nconv[remaining_idx] = nconv_R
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
                out_conv[cg] = True
            nc = ~conv_R
            ncg = remaining_idx[nc]
            if ncg.size:
                loc = np.where(nc)[0]
                imp = ~out_conv[ncg] & (best_res_R[loc] < out_res[ncg])
                upd_loc = loc[imp]
                upd_g = ncg[imp]
                out_res[upd_g] = best_res_R[upd_loc]
                out_corr[upd_g] = best_corr_R[upd_loc]
                out_llr[upd_g] = best_llr_R[upd_loc]
            remaining_idx = ncg
        return {'converged': out_conv, 'best_llr': out_llr, 'best_res': out_res, 'best_weight': out_weight, 'best_corr': out_corr, 'variant_idx': out_variant, 'n_conv': out_nconv}

    def _slot_worker(self, slot, my_chunk_starts, rem_syndromes, batch_size, prior_idx, scale, noise_std, phase, conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R, nconv_R, worker_excs):
        try:
            with self._slot_streams[slot]:
                for chunk_start in my_chunk_starts:
                    self._run_chunk_legs(slot, rem_syndromes, chunk_start, batch_size, prior_idx, scale, noise_std, phase, conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R, nconv_R)
        except BaseException as e:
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
            seed = self.BASE_SEED + prior_idx * 100003 + leg * 7919 + int(seed_extra) * 2654435761 & 4294967295
            g = np.random.default_rng(seed).uniform(self._gamma_lo, self._gamma_hi, size=self.n).astype(np.float32)
            legs[leg] = cp.asarray(g)
        return legs

    def _run_chunk_legs(self, slot, rem_syndromes, chunk_start, batch_size, prior_idx, scale, noise_std, phase, conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R, nconv_R):
        n_var = self.n
        R = rem_syndromes.shape[0]
        chunk_end = min(chunk_start + batch_size, R)
        cs = chunk_end - chunk_start
        synd_chunk = rem_syndromes[chunk_start:chunk_end]
        synd_mB = np.ascontiguousarray(synd_chunk.T)
        seed_off = prior_idx * 10000 + chunk_start
        B = cs
        bundle = self._get_bundle(slot, B)
        bundle.synd[...] = cp.asarray(synd_mB)
        if noise_std == 0.0:
            bundle.prior_in[...] = cp.broadcast_to(self._channel_llr_d[:, None] * np.float32(scale), (n_var, B))
        else:
            priors_nB = self._gen_prior_single(cs, scale, noise_std, seed_off)
            bundle.prior_in[...] = cp.asarray(priors_nB)
        quorum = int(phase.quorum)
        rec_cosets: list[list[bytes]] = [[] for _ in range(cs)]
        n_rec = np.zeros(cs, dtype=np.int32)

        def _capture_cosets(bnd, l2p):
            """Record this leg's coset for every newly-converged live shot that
            has not yet reached `quorum`. Computes ob = L @ ê (mod 2) on the GPU
            and copies only the tiny (k,) labels to host."""
            res = cp.asnumpy(bnd.residual)
            conv_cols = np.nonzero(res == 0)[0]
            if conv_cols.size == 0:
                return
            gl = l2p[conv_cols] - chunk_start
            keep = n_rec[gl] < quorum
            conv_cols = conv_cols[keep]
            gl = gl[keep]
            if conv_cols.size == 0:
                return
            cols_d = cp.asarray(conv_cols)
            corr_gpu = (bnd.posterior[:, cols_d] < 0.0).astype(cp.float32)
            coset_gpu = (self._L_gpu @ corr_gpu).astype(cp.uint8) & 1
            coset_h = cp.asnumpy(coset_gpu).T
            for j in range(conv_cols.size):
                gi = int(gl[j])
                rec_cosets[gi].append(coset_h[j].tobytes())
                n_rec[gi] += 1
        bundle.gamma[...] = cp.full(n_var, np.float32(phase.gamma0))
        bundle.leg0_graph.launch(stream=self._slot_streams[slot])
        live_to_prior = np.arange(chunk_start, chunk_start + cs, dtype=np.int32)
        if self.record_cosets:
            _capture_cosets(bundle, live_to_prior)
        gamma_sched = self._sample_gamma_sched(prior_idx, phase.n_runs, chunk_start)
        for leg in range(1, phase.n_runs):
            live_count = int((bundle.found == 0).sum().get())
            if live_count == 0:
                break
            if self.rebatch and live_count < B:
                target_B = _bucket_size(live_count, self.rebatch_buckets)
                if live_count <= target_B < B:
                    bundle, B, live_to_prior = self._rebatch(slot, bundle, target_B, live_to_prior, conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R, nconv_R)
            bundle.gamma[...] = gamma_sched[leg]
            bundle.legN_graph.launch(stream=self._slot_streams[slot])
            if self.record_cosets:
                _capture_cosets(bundle, live_to_prior)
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

    def _rebatch(self, slot, old_bundle, target_B, live_to_prior, conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R, nconv_R):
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
            best_w_R[dp] = cp.asnumpy(old_bundle.best_weight[dropped_idx_d]).astype(np.float64)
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
        new_bundle.found[...] = cp.concatenate([cp.zeros(live_count, dtype=cp.uint8), cp.ones(n_pad, dtype=cp.uint8)])
        new_order_h = cp.asnumpy(new_order_d)
        return (new_bundle, target_B, live_to_prior[new_order_h])

    def run(self, syndromes, *, run_phase2: bool=True):
        """Decode a batch of syndromes."""
        syndromes = np.asarray(syndromes, dtype=np.uint8)
        n_shots = syndromes.shape[0]
        p = self._run_phase(syndromes, self.phase, self.batch_size)
        conv = p['converged']
        config = np.array(['NC'] * n_shots, dtype=object)
        for i in range(n_shots):
            vi = int(p['variant_idx'][i])
            if conv[i] and 0 <= vi < len(self.phase.priors):
                ps = self.phase.priors[vi][0]
                config[i] = f'{self.phase.name}_p{ps}'
        return {'converged': conv, 'correction': p['best_corr'], 'posterior_llr': p['best_llr'], 'best_residual': p['best_res'], 'best_weight': p['best_weight'], 'n_conv': p['n_conv'], 'config': config}


# Exact var resync

SOURCE = """
extern "C" __global__ void exact_var_resync(
    const float* __restrict__ c2v, const int* __restrict__ v2e,
    const float* __restrict__ prior, const int* __restrict__ subset,
    const int B, const int count, const int E, const int DV,
    float* __restrict__ posterior, const int* __restrict__ degrees,
    const int* __restrict__ starts, const int* __restrict__ ends,
    float* __restrict__ prefix, const int use_prefix
) {
    const int item=blockIdx.x;
    if(item>=count) return;
    const int v=subset[item];
    const int tx=threadIdx.x, wy=threadIdx.y;
    const int b=blockIdx.y*(32*blockDim.y)+32*wy+tx;
    const int degree=degrees[v];
    extern __shared__ int edges[];
    for(int k=wy*32+tx;k<degree;k+=32*blockDim.y)
        edges[k]=v2e[v*DV+k];
    __syncthreads();
    if(b>=B) return;
    const long long loc=(long long)v*B+b;
    float sum=0.0f;
    int pivot=0;
    if(use_prefix) {
        const int begin=starts[item]; pivot=ends[item];
        if(begin) sum=prefix[loc];
        for(int k=begin;k<pivot;k++)
            sum=__fadd_rn(sum,c2v[(long long)edges[k]*B+b]);
        prefix[loc]=sum;
    }
    for(int k=pivot;k<degree;k++)
        sum=__fadd_rn(sum,c2v[(long long)edges[k]*B+b]);
    if(degree<DV) sum=__fadd_rn(sum,0.0f);
    posterior[loc]=__fadd_rn(prior[loc],sum);
}
"""

class ExactVarResync:
    """RawKernel-compatible adapter, retaining arrays for captured graph lifetime."""

    def __init__(self, decoder, *, use_prefix=True, unroll=False, packed=False):
        import cupy as cp
        import numpy as np
        _layer_ranges = gpu_cuda_flooding_bp_t1_fastvar_layer_ranges
        if decoder.schedule != 'layered':
            raise ValueError('Only fixed ascending layered sweeps are supported')
        if not np.array_equal(cp.asnumpy(decoder._check_order_d), np.arange(decoder.m)):
            raise ValueError('Edge indices must follow the fixed physical row order')
        v2e = cp.asnumpy(decoder._v2e_d)
        if not np.all(v2e[:, 1:] >= v2e[:, :-1]):
            raise ValueError('Incident edges must appear in increasing row order')
        degrees = np.sum(v2e != decoder.E, axis=1).astype(np.int32)
        flat = cp.asnumpy(decoder._touched_flat_d)
        offsets = decoder._touched_offsets
        row_edges = np.concatenate(([0], np.cumsum(cp.asnumpy(decoder._c_degrees_d))))
        starts = np.empty(len(flat), dtype=np.int32)
        ends = np.empty_like(starts)
        last_end = np.zeros(decoder.n, dtype=np.int32)
        for i, (ls, le) in enumerate(_layer_ranges(decoder.m, decoder.K)):
            lo, hi = (int(offsets[i]), int(offsets[i + 1]))
            vs = flat[lo:hi]
            incident = v2e[vs]
            starts[lo:hi] = np.sum(incident < row_edges[ls], axis=1)
            ends[lo:hi] = np.sum(incident < row_edges[le], axis=1)
            if not np.array_equal(starts[lo:hi], last_end[vs]):
                raise ValueError('Prefix is not contiguous between touched layers')
            if np.any(ends[lo:hi] <= starts[lo:hi]):
                raise ValueError('Touched variable has no edge in its layer')
            last_end[vs] = ends[lo:hi]
        if not np.array_equal(last_end, degrees):
            raise ValueError('Final prefix does not cover every incident edge')
        self.decoder = decoder
        self.use_prefix = use_prefix
        self.packed = packed
        self.degrees = cp.asarray(degrees)
        self.starts = cp.asarray(starts)
        self.ends = cp.asarray(ends)
        self.prefixes = {}
        self.base_ptr = decoder._touched_flat_d.data.ptr
        source = SOURCE.replace('if(use_prefix)', f'if({int(use_prefix)})')
        if unroll:
            source = source.replace('for(int k=begin;k<pivot;k++)', f'#pragma unroll\n        for(int k=0;k<{decoder.dv_pad};k++) if(k>=begin && k<pivot)')
            source = source.replace('for(int k=pivot;k<degree;k++)', f'#pragma unroll\n    for(int k=0;k<{decoder.dv_pad};k++) if(k>=pivot && k<degree)')
        if packed:
            source = source.replace('const int item=blockIdx.x;', 'const int item=blockIdx.x*blockDim.y+threadIdx.y;')
            source = source.replace('const int b=blockIdx.y*(32*blockDim.y)+32*wy+tx;', 'const int b=blockIdx.y*32+tx;')
            source = source.replace("""extern __shared__ int edges[];
    for(int k=wy*32+tx;k<degree;k+=32*blockDim.y)
        edges[k]=v2e[v*DV+k];
    __syncthreads();""", '')
            source = source.replace('edges[k]', 'v2e[v*DV+k]')
        self.kernel = cp.RawKernel(source, 'exact_var_resync', options=('--std=c++11',))
        self.kernel.compile()
        self.metadata = dict(touches=len(flat), mean_degree=float(degrees.mean()), total_original_adds=int(len(flat) * decoder.dv_pad), total_degree_adds=int(degrees[flat].sum()), total_prefix_adds=int((degrees[flat] - starts).sum()), contiguous_prefix_invariants=True, unroll=unroll, packed=packed)

    def __call__(self, grid, block, args, **kwargs):
        import cupy as cp
        import numpy as np
        b = int(args[4])
        count = int(args[5])
        offset = (args[3].data.ptr - self.base_ptr) // 4
        if b not in self.prefixes:
            raise RuntimeError('Call reserve(batch) before capturing the graph')
        if self.packed:
            grid = ((count + 7) // 8, (b + 31) // 32)
            block = (32, 8)
            kwargs['shared_mem'] = 0
        self.kernel(grid, block, args + (self.degrees, self.starts[offset:offset + count], self.ends[offset:offset + count], self.prefixes[b], np.int32(self.use_prefix)), **kwargs)

    def reserve(self, batch):
        import cupy as cp
        if batch not in self.prefixes:
            self.prefixes[batch] = cp.empty((self.decoder.n, batch), dtype=cp.float32)


# Prefix

class PrefixDecoder(FloodingBP):
    _c51_exact_prefix = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._exact_prefix_adapter = ExactVarResync(self)
        self._lresync_sub = self._exact_prefix_adapter

    def _build_graph(self, batch):
        self._exact_prefix_adapter.reserve(batch)
        return super()._build_graph(batch)
