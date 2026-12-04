from __future__ import annotations
from dataclasses import dataclass

import numpy as np

import scipy.sparse as sp

import cupy as cp

DELTA_KERNEL = """#include <cuda_fp16.h>

extern "C" __global__ void apply_layer_deltas(const __half* delta,const int* vertices,const int* ptr,const int* edges,const int offset,const int count,const int B,__half* posterior){
 const int j=offset+blockIdx.x;
 const int b=blockIdx.y*(32*blockDim.y)+threadIdx.y*32+threadIdx.x;
 if(b>=B || blockIdx.x>=count)return;
 float sum=0.f;
 for(int k=ptr[j];k<ptr[j+1];++k)sum+=__half2float(delta[(long long)edges[k]*B+b]);
 posterior[(long long)vertices[j]*B+b]=__half2float(posterior[(long long)vertices[j]*B+b])+sum;
}
"""

_DC_PAD = 160

_DV_PAD = 24

_BWARP = 32

_N_WARPS = 8

_NONTEMPLATED_KERNELS_SRC = """#include <cuda_fp16.h>

extern "C" __global__ void residual_count(
    const __half* __restrict__ posterior,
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
            if (__half2float(posterior[(long long)v * B + b]) < 0.0f) s ^= 1;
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
    const __half* __restrict__ scaled_prior,
    const __half* __restrict__ current,
    const unsigned char* __restrict__ mask,
    const float* __restrict__ gw,
    const float* __restrict__ gn,
    const int B, const int n,
    __half* __restrict__ new_prior
) {
    int v = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || v >= n) return;
    long long off = (long long)v * B + b;
    float gamma = mask[off] ? gw[v] : gn[v];
    float p = __half2float(scaled_prior[off]);
    new_prior[off] = p + (__half2float(current[off]) - p) * gamma;
}

extern "C" __global__ void scale_prior(
    const __half* __restrict__ channel_llr,
    const int B, const int n, const float scale,
    __half* __restrict__ scaled_prior
) {
    int v = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || v >= n) return;
    scaled_prior[(long long)v * B + b] = __half2float(channel_llr[v]) * scale;
}

extern "C" __global__ void copy_better(
    const __half* __restrict__ posterior_new,
    const int* __restrict__ residual_new,
    __half* __restrict__ posterior_best,
    int* __restrict__ residual_best,
    const int B, const int n
) {
    // For each shot, if residual_new[b] < residual_best[b], copy posterior
    // and residual. Block layout: (n_blocks, gy) where each thread handles
    // one (v, b) pair. Decision is per-shot (per b), shared across v.
    int v = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || v >= n) return;
    if (residual_new[b] < residual_best[b]) {
        long long off = (long long)v * B + b;
        posterior_best[off] = __half2float(posterior_new[off]);
        // Residual changes in a separate kernel, after all posterior copies finish.
    }
}

extern "C" __global__ void zero_buffer_f32(
    __half* __restrict__ buf,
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
    const __half* __restrict__ posterior,  // (n, B)
    const int B, const int n,
    unsigned char* __restrict__ correction  // (n, B) uint8
) {
    // correction[v, b] = (__half2float(posterior[v, b]) < 0) ? 1 : 0
    long long v = blockIdx.x;
    long long b = (long long)blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || v >= n) return;
    long long off = v * B + b;
    correction[off] = (__half2float(posterior[off]) < 0.0f) ? 1 : 0;
}
"""

_TEMPLATED_KERNELS_SRC = """#include <cuda_fp16.h>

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
    const int B, const int m, const int n, const int E,
    const int layer_start,
    const __half* __restrict__ posterior,
    __half* __restrict__ c2v, __half* __restrict__ delta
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
    int count_neg = 0;
    for (int k = k_start; k < k_end; k++) {{
        int e = sh_c2e[k];
        int v_idx = sh_nbr[k];
        float v = __half2float(posterior[(long long)v_idx * B + b])
                - __half2float(c2v[(long long)e * B + b]);
        count_neg += (v < 0.0f);
        float av = fabsf(v);
        if (av < min1) {{ min2 = min1; min1 = av; argmin1 = k; }}
        else if (av < min2) {{ min2 = av; }}
    }}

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

    for (int k = k_start; k < k_end; k++) {{
        int e = sh_c2e[k];
        int v_idx = sh_nbr[k];
        float v = __half2float(posterior[(long long)v_idx * B + b])
                - __half2float(c2v[(long long)e * B + b]);
        float min_excl = (k == argmin1) ? min2 : min1;
        // Offset min-sum: subtract a positive offset to approximate
        // sum-product. With offset=0 this is pure min-sum. Typical
        // offset values are 0.5 - 1.5 depending on check degree.
        min_excl = fmaxf(min_excl - offset, 0.0f);
        float sign_k = (v < 0.0f) ? -1.0f : 1.0f;
        float new_msg = pre * sign_k * min_excl;
 new_msg=__half2float(__float2half_rn(new_msg));
        delta[(long long)e * B + b] = new_msg - __half2float(c2v[(long long)e * B + b]);
        c2v[(long long)e * B + b] = new_msg;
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
    const int B, const int m, const int n, const int E,
    const int layer_start,
    const __half* __restrict__ posterior,
    __half* __restrict__ c2v, __half* __restrict__ delta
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

    // Pass 1: accumulate sum_g and the negative-sign count.  Do not cache
    // signs in a fixed-width integer: high-degree compact-init rows can give
    // each warp more than 64 edges.
    float my_sum_g = 0.0f;
    int my_count_neg = 0;
    for (int k = k_start; k < k_end; k++) {{
        int e = sh_c2e[k];
        int v_idx = sh_nbr[k];
        float v = __half2float(posterior[(long long)v_idx * B + b])
                - __half2float(c2v[(long long)e * B + b]);
        my_count_neg += (v < 0.0f);
        float av = fabsf(v);
        if (av < 1e-12f) av = 1e-12f;
        float t = tanhf(av * 0.5f);
        if (t > 0.99999988f) t = 0.99999988f;
        float g = -__logf(t);
        my_sum_g += g;
    }}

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
    for (int k = k_start; k < k_end; k++) {{
        int e = sh_c2e[k];
        int v_idx = sh_nbr[k];
        float v = __half2float(posterior[(long long)v_idx * B + b])
                - __half2float(c2v[(long long)e * B + b]);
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
        float sign_k = (v < 0.0f) ? -1.0f : 1.0f;
        float new_msg = pre * sign_k * mag_out;
 new_msg=__half2float(__float2half_rn(new_msg));
        delta[(long long)e * B + b] = new_msg - __half2float(c2v[(long long)e * B + b]);
        c2v[(long long)e * B + b] = new_msg;
    }}
}}

extern "C" __global__ void layered_var_resync_subset(
    const __half* __restrict__ c2v,
    const int*   __restrict__ v2e,
    const __half* __restrict__ prior,
    const int*   __restrict__ subset_idx,
    const int B, const int n_layer, const int E, const int DV_unused,
    __half* __restrict__ posterior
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
        sum += __half2float(c2v[(long long)sh_v2e[k] * B + b]);
    }}
    posterior[(long long)v * B + b] = __half2float(prior[(long long)v * B + b]) + sum;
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
// Coalescing: each warp reads __half2float(c2v[e * B + b_warp..b_warp+31]) which
// is 32 consecutive fp32 = 128 bytes = one cache line. Coalesced.
extern "C" __global__ void layered_var_resync_subset_mw(
    const __half* __restrict__ c2v,
    const int*   __restrict__ v2e,
    const __half* __restrict__ prior,
    const int*   __restrict__ subset_idx,
    const int B, const int n_layer, const int E, const int DV_unused,
    __half* __restrict__ posterior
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
        sum += __half2float(c2v[(long long)sh_v2e[k] * B + b]);
    }}
    posterior[(long long)v * B + b] = __half2float(prior[(long long)v * B + b]) + sum;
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

def _layer_ranges(m: int, K: int):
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
    layer_ranges = _layer_ranges(m, K)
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
    correction: cp.ndarray
    B: int
    delta: cp.ndarray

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

    def __init__(self, H, channel_llr, *, schedule: str='flooding', n_iters: int=8, alpha: float | np.ndarray=1.0, alpha_schedule: str | None=None, alpha_max: float=0.9, alpha_tau: float=5.0, K: int=64, n_legs: int=1, prior_scales: tuple=(1.0, 0.8, 1.2), gw_max: float=6.0, gn_lo: float=0.5, gn_hi: float=1.5, algorithm: str='min_sum', hybrid_sp_iters: int=6, offset: float=0.0, fast_var_resync: bool=True, var_nwy: int=4, dc_pad: int=_DC_PAD, dv_pad: int=_DV_PAD, return_posterior: bool=False, base_seed: int=12345, verbose: bool=True):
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
        self.fast_var_resync = bool(fast_var_resync)
        self.var_nwy = int(var_nwy)
        self.return_posterior = bool(return_posterior)
        arr = _build_arrays(H, dc_pad, dv_pad)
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
        self._mod = cp.RawModule(code=_NONTEMPLATED_KERNELS_SRC)
        self._resid = self._mod.get_function('residual_count')
        self._near = self._mod.get_function('var_near_unsat')
        self._relay = self._mod.get_function('apply_relay_shared')
        self._scale_prior = self._mod.get_function('scale_prior')
        self._minimum_residual = cp.RawKernel(STABLE_RELAY_RESIDUAL, 'stable_relay_residual')
        self._copy_better = self._mod.get_function('copy_better')
        self._zero_f32 = self._mod.get_function('zero_buffer_f32')
        self._zero_i32 = self._mod.get_function('zero_buffer_i32')
        self._hard_decision = self._mod.get_function('hard_decision')
        src = _TEMPLATED_KERNELS_SRC.format(dc_pad=int(self.dc_pad), dv_pad=int(self.dv_pad), bwarp=int(_BWARP), n_warps=int(_N_WARPS))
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
                raise RuntimeError(f'check kernel needs {smem_max} B of dynamic shmem but device opt-in cap is {cap} B (dc_pad={self.dc_pad}, BWARP={_BWARP}, N_WARPS={_N_WARPS}).')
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
        self._prepare_delta_updates(H)

    def _smem_check(self) -> int:
        return max(self._smem_check_for('min_sum'), self._smem_check_for('sum_product'))

    def _smem_check_for(self, algo: str) -> int:
        n_partials = 2 if algo == 'sum_product' else 4
        return (2 * self.dc_pad + n_partials * _N_WARPS * _BWARP) * 4

    def _smem_resync(self) -> int:
        return self.dv_pad * 4

    def _build_graph(self, B: int) -> _T1GraphBundle:
        m = self.m
        n = self.n
        E = self.E
        synd_d = cp.zeros((m, B), dtype=cp.uint8)
        prior_d = cp.zeros((n, B), dtype=cp.float16)
        channel_d = cp.asarray(self.channel_llr, dtype=cp.float16)
        c2v_d = cp.zeros((E + 1, B), dtype=cp.float16)
        posterior_d = cp.zeros((n, B), dtype=cp.float16)
        residual_d = cp.zeros((B,), dtype=cp.int32)
        unsat_d = cp.zeros((m, B), dtype=cp.uint8)
        near_d = cp.zeros((n, B), dtype=cp.uint8)
        posterior_best_d = cp.zeros((n, B), dtype=cp.float16)
        residual_best_d = cp.zeros((B,), dtype=cp.int32)
        correction_d = cp.zeros((n, B), dtype=cp.uint8)
        gw_per_leg = [cp.zeros((n,), dtype=cp.float32) for _ in range(self.n_legs)]
        gn_per_leg = [cp.zeros((n,), dtype=cp.float32) for _ in range(self.n_legs)]
        bundle = _T1GraphBundle(graph=None, synd=synd_d, channel_llr=channel_d, prior=prior_d, c2v=c2v_d, posterior=posterior_d, residual=residual_d, unsat=unsat_d, near_mask=near_d, gw_per_leg=gw_per_leg, gn_per_leg=gn_per_leg, posterior_best=posterior_best_d, residual_best=residual_best_d, correction=correction_d, B=B, delta=cp.empty((E + 1, B), dtype=cp.float16))
        gy = (B + _BWARP - 1) // _BWARP
        threads_per_block = 256
        c2v_blocks = (E + 1) * B
        c2v_grid = (c2v_blocks + threads_per_block - 1) // threads_per_block
        capture_stream = cp.cuda.Stream(non_blocking=True)
        with capture_stream:
            capture_stream.begin_capture()
            self._scale_prior((n, gy), (_BWARP,), (channel_d, np.int32(B), np.int32(n), np.float32(self.prior_scales[0]), prior_d))
            posterior_d[...] = prior_d
            self._zero_f32((c2v_grid,), (threads_per_block,), (c2v_d, np.int64(c2v_blocks)))
            self._zero_i32(((B + 255) // 256,), (256,), (residual_best_d, np.int64(B)))
            for leg in range(self.n_legs):
                self._emit_one_bp_solve(bundle, B)
                self._zero_i32(((B + 255) // 256,), (256,), (residual_d, np.int64(B)))
                self._resid((m, gy), (_BWARP,), (posterior_d, self._c_neighbors_d, self._c_valid_d, synd_d, np.int32(B), np.int32(m), np.int32(n), np.int32(self.dc_real), residual_d, unsat_d))
                if leg == 0:
                    posterior_best_d[...] = posterior_d
                    residual_best_d[...] = residual_d
                else:
                    self._copy_better((n, gy), (_BWARP,), (posterior_d, residual_d, posterior_best_d, residual_best_d, np.int32(B), np.int32(n)))
                    self._minimum_residual(((B + 255) // 256,), (256,), (residual_d, residual_best_d, np.int32(B)))
                if leg < self.n_legs - 1:
                    self._near((n, gy), (_BWARP,), (unsat_d, self._v_checks_d, self._v_valid_d, np.int32(B), np.int32(n), np.int32(m), np.int32(self.dv_real), near_d))
                    scale_next = float(self.prior_scales[(leg + 1) % len(self.prior_scales)])
                    self._scale_prior((n, gy), (_BWARP,), (channel_d, np.int32(B), np.int32(n), np.float32(scale_next), prior_d))
                    self._relay((n, gy), (_BWARP,), (prior_d, posterior_d, near_d, gw_per_leg[leg], gn_per_leg[leg], np.int32(B), np.int32(n), prior_d))
                    posterior_d[...] = prior_d
                    self._zero_f32((c2v_grid,), (threads_per_block,), (c2v_d, np.int64(c2v_blocks)))
            posterior_d[...] = posterior_best_d
            residual_d[...] = residual_best_d
            self._hard_decision((n, gy), (_BWARP,), (posterior_d, np.int32(B), np.int32(n), correction_d))
            graph = capture_stream.end_capture()
        bundle.graph = graph
        return bundle

    def _get_or_build_graph(self, B: int) -> _T1GraphBundle:
        bundle = self._graph_cache.get(B)
        if bundle is None:
            bundle = self._build_graph(B)
            self._graph_cache[B] = bundle
        return bundle

    def run(self, syndromes, priors=None, *, run_phase2=None, seed=None, correction_columns=None, return_confidence=False):
        """Decode a batch of syndromes."""
        del run_phase2, priors
        syndromes = np.asarray(syndromes, dtype=np.uint8)
        B = syndromes.shape[0]
        if syndromes.shape[1] != self.m:
            raise ValueError(f'syndrome shape {syndromes.shape} != (B={B}, m={self.m})')
        bundle = self._get_or_build_graph(B)
        synd_mB = np.ascontiguousarray(syndromes.T)
        bundle.synd[...] = cp.asarray(synd_mB)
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
        correction_d = bundle.correction
        if correction_columns is not None:
            correction_d = correction_d[correction_columns]
        correction = cp.asnumpy(correction_d).T
        converged = residual_h == 0
        config = np.array(['T1' if c else 'NC' for c in converged], dtype=object)
        out = {'converged': converged, 'correction': correction, 'best_residual': residual_h, 'config': config, 'n_iters_used': self.n_iters}
        if return_confidence:
            abs_posterior = cp.abs(bundle.posterior)
            out['confidence'] = {'min_abs_posterior': cp.asnumpy(cp.min(abs_posterior, axis=0)), 'mean_exp_neg_abs_posterior': cp.asnumpy(cp.mean(cp.exp(-abs_posterior), axis=0)), 'count_abs_lt_0p5': cp.asnumpy(cp.sum(abs_posterior < 0.5, axis=0)), 'count_abs_lt_1': cp.asnumpy(cp.sum(abs_posterior < 1.0, axis=0)), 'count_abs_lt_2': cp.asnumpy(cp.sum(abs_posterior < 2.0, axis=0)), 'count_abs_lt_4': cp.asnumpy(cp.sum(abs_posterior < 4.0, axis=0)), 'hard_decision_channel_cost': cp.asnumpy(cp.sum(bundle.correction * cp.abs(bundle.channel_llr)[:, None], axis=0))}
        if self.return_posterior:
            out['posterior_llr'] = cp.asnumpy(bundle.posterior).T
        else:
            out['posterior_llr'] = np.empty((B, 0), dtype=np.float32)
        return out

    def _prepare_delta_updates(self, H):
        assert self.schedule == 'layered'
        matrix = sp.csr_matrix(H, dtype=np.uint8)
        matrix.sort_indices()
        matrix.eliminate_zeros()
        assert matrix.nnz == self.E
        vertices = []
        ptr = [0]
        edges = []
        offsets = [0]
        for ls, le in _layer_ranges(self.m, self.K):
            lo, hi = (matrix.indptr[ls], matrix.indptr[le])
            edge_ids = np.arange(lo, hi, dtype=np.int32)
            variables = matrix.indices[lo:hi]
            order = np.argsort(variables, kind='stable')
            variables = variables[order]
            edge_ids = edge_ids[order]
            unique, starts, counts = np.unique(variables, return_index=True, return_counts=True)
            vertices.extend(unique.tolist())
            for start, count in zip(starts, counts):
                edges.extend(edge_ids[start:start + count].tolist())
                ptr.append(len(edges))
            offsets.append(len(vertices))
        assert len(edges) == self.E and sorted(edges) == list(range(self.E))
        self._delta_vertices = cp.asarray(vertices, dtype=cp.int32)
        self._delta_ptr = cp.asarray(ptr, dtype=cp.int32)
        self._delta_edges = cp.asarray(edges, dtype=cp.int32)
        self._delta_offsets = offsets
        self._apply_delta = cp.RawKernel(DELTA_KERNEL, 'apply_layer_deltas')

    def _emit_one_bp_solve(self, bundle, B):
        gy = (B + _BWARP - 1) // _BWARP
        resync_gy = (B + _BWARP * self.var_nwy - 1) // (_BWARP * self.var_nwy)
        for it in range(self.n_iters):
            if self.algorithm == 'hybrid':
                mode = 'sum_product' if it < self.hybrid_sp_iters else 'min_sum'
            else:
                mode = self.algorithm
            kernel = self._lcompute_sp if mode == 'sum_product' else self._lcompute_ms
            smem = self._smem_check_for(mode)
            layers = list(enumerate(_layer_ranges(self.m, self.K)))
            if getattr(self, 'alternating', False) and it % 2:
                layers.reverse()
            for layer, (ls, le) in layers:
                kernel((le - ls, gy), (_BWARP, _N_WARPS), (self._c2e_d, self._c_neigh_padded_d, self._check_order_d, self._c_degrees_d, bundle.synd, np.float32(self.alpha[it]), np.float32(self.offset), np.int32(B), np.int32(self.m), np.int32(self.n), np.int32(self.E), np.int32(ls), bundle.posterior, bundle.c2v, bundle.delta), shared_mem=smem)
                off = self._delta_offsets[layer]
                count = self._delta_offsets[layer + 1] - off
                if count:
                    self._apply_delta((count, resync_gy), (_BWARP, self.var_nwy), (bundle.delta, self._delta_vertices, self._delta_ptr, self._delta_edges, np.int32(off), np.int32(count), np.int32(B), bundle.posterior))

STABLE_RELAY_RESIDUAL = """
extern "C" __global__ void stable_relay_residual(const int* incoming, int* best, const int B) {
 int b=blockIdx.x*blockDim.x+threadIdx.x; if(b<B && incoming[b]<best[b])best[b]=incoming[b];
}
"""
