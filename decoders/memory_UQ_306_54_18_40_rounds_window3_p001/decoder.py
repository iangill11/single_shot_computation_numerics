"""Three-round window decoder for 40-round X memory."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from scipy import sparse
import cupy as cp
import gc
import json
import numpy as np
import os
import scipy.sparse as sp
import subprocess
import tempfile
import threading
import time, hashlib



# Fast relay

fast_relay_CUDA = """
extern "C" __global__ void bad_checks(const int* p,const int* c,
 const float* post,const unsigned char* synd,unsigned char* bad,int B) {
 int row=blockIdx.x,b=blockIdx.y*blockDim.x+threadIdx.x;if(b>=B)return;
 int v=synd[(long long)row*B+b];
 for(int e=p[row];e<p[row+1];e++)v^=post[(long long)c[e]*B+b]<0.f;
 bad[(long long)row*B+b]=v;
}
extern "C" __global__ void relay_prior(const int* p,const int* c,
 const unsigned char* bad,const float* post,const float* llr,
 const float* gw,const float* gn,const int* selected,float* next,
 int oldB,int B,float scale,float clip) {
 int v=blockIdx.x,b=blockIdx.y*blockDim.x+threadIdx.x;if(b>=B)return;
 int old=selected[b],near=0;
 for(int j=p[v];j<p[v+1];j++)near|=bad[(long long)c[j]*oldB+old];
 float base=llr[v]*scale;
 float value=base+(post[(long long)v*oldB+old]-base)*(near?gw[v]:gn[v]);
 next[(long long)v*B+b]=fminf(clip,fmaxf(-clip,value));
}
"""

class AdaptiveRelay:

    def __init__(self, s, batch=512, iterations=30, layers=16, warps=8, sp_iters=10, legs=9):
        self.s = s
        self.B = batch
        self.legs = legs
        kw = dict(batch=batch, iterations=iterations, layers=layers, parallel_warps=warps, sp_iters=sp_iters, alpha=0.99, ramp=4.0, half_messages=True, fast_tanh=True, reset=False)
        self.a = DeltaLayered(data_for(s), **kw)
        self.b = DeltaLayered(data_for(s), **kw)
        self.bad = cp.empty((s.h.shape[0], batch), cp.uint8)
        hc = s.h.tocsc()
        self.vp = cp.asarray(hc.indptr.astype(np.int32))
        self.vc = cp.asarray(hc.indices.astype(np.int32))
        self.work = cp.empty_like(self.a.post)
        mod = cp.RawModule(code=fast_relay_CUDA)
        self.mark = mod.get_function('bad_checks')
        self.relay = mod.get_function('relay_prior')

    def run(self, ss, seed, audit=None):
        n = len(ss)
        assert n <= self.B
        ok = np.zeros(n, bool)
        pred = np.zeros((n, self.s.update.shape[0]), np.uint8)
        ids = np.arange(n)
        padded = np.zeros((self.B, self.s.h.shape[0]), np.uint8)
        padded[:n] = ss
        parent = self.a
        parent.msg.fill(0)
        parent.post[:] = parent.prior[:, None]
        r = parent.run(padded)
        counts = []
        if audit:
            audit(parent, r, padded)
        rng = np.random.default_rng(seed)
        for leg in range(self.legs):
            raw = r['converged'][:len(ids)]
            quality = r['quality_ok'][:len(ids)]
            good = raw & quality
            ok[ids[good]] = True
            pred[ids[good]] = r['prediction'][:len(ids)][good]
            counts.append({'leg': leg, 'input': len(ids), 'accepted': int(good.sum()), 'quality_rejected': int((raw & ~quality).sum())})
            remaining = np.flatnonzero(~good)
            if not len(remaining) or leg == self.legs - 1:
                break
            ids = ids[remaining]
            child = self.b if parent is self.a else self.a
            sel = cp.asarray(np.resize(remaining, self.B).astype(np.int32))
            self.mark((parent.M, (self.B + 127) // 128), (128,), (parent.hp, parent.hc, parent.post, parent.synd, self.bad, np.int32(self.B)))
            gw = cp.asarray(rng.uniform(0.0, 6.0, parent.N).astype(np.float32))
            gn = cp.asarray(rng.uniform(0.5, 1.5, parent.N).astype(np.float32))
            scale = [1.0, 0.9, 1.1][(leg + 1) % 3]
            self.relay((parent.N, (self.B + 127) // 128), (128,), (self.vp, self.vc, self.bad, parent.post, parent.prior, gw, gn, sel, self.work, np.int32(self.B), np.int32(self.B), np.float32(scale), np.float32(64.0)))
            child.post[:] = self.work
            child.msg.fill(0)
            child_ss = cp.asnumpy(parent.synd[:, sel]).T
            r = child.run(child_ss)
            if audit:
                audit(child, r, child_ss)
            parent = child
        return (ok, pred, counts)


# Fast kernel source

fast_kernel_source_TEMPLATED_KERNELS_SRC = """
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


# Disjoint window sector r40

N_LOGICALS = 54

disjoint_window_sector_r40_N_CHECKS_PER_TIME = 204

N_MEASUREMENT_ROUNDS = 40

N_DETECTOR_TIMES = N_MEASUREMENT_ROUNDS + 1

N_FULL_DETECTORS = 2 * disjoint_window_sector_r40_N_CHECKS_PER_TIME * N_MEASUREMENT_ROUNDS

BLOCK_ROUNDS = 3

BLOCK_STARTS = tuple(range(0, N_MEASUREMENT_ROUNDS, BLOCK_ROUNDS))

COMPACT_SCHEMA_VERSION = 1

def x_detector_rows_by_time() -> tuple[np.ndarray, ...]:
    """Original-DEM row indices of the X family at all 41 boundaries."""
    rows: list[np.ndarray] = []
    cursor = 0
    rows.append(np.arange(cursor, cursor + disjoint_window_sector_r40_N_CHECKS_PER_TIME, dtype=np.int64))
    cursor += disjoint_window_sector_r40_N_CHECKS_PER_TIME
    for _ in range(1, N_MEASUREMENT_ROUNDS):
        rows.append(np.arange(cursor, cursor + disjoint_window_sector_r40_N_CHECKS_PER_TIME, dtype=np.int64))
        cursor += 2 * disjoint_window_sector_r40_N_CHECKS_PER_TIME
    rows.append(np.arange(cursor, cursor + disjoint_window_sector_r40_N_CHECKS_PER_TIME, dtype=np.int64))
    cursor += disjoint_window_sector_r40_N_CHECKS_PER_TIME
    if cursor != N_FULL_DETECTORS:
        raise AssertionError(cursor)
    return tuple(rows)

class C51DisjointWindowModelR40:
    """Exact compact-X graph and commit-all map for the r=40 circuit."""

    def __init__(self, matrices_npz: str | Path):
        with np.load(Path(matrices_npz)) as data:
            if 'compact_schema_version' in data.files:
                self._load_compact(data)
            else:
                self._build_from_original(data)
        self._finish_metadata()

    def _load_compact(self, data: np.lib.npyio.NpzFile) -> None:
        schema = int(data['compact_schema_version'])
        if schema != COMPACT_SCHEMA_VERSION:
            raise ValueError(f'unsupported compact schema {schema}')
        self.h = _load_csr(data, 'h')
        self.l = _load_csr(data, 'l')
        self.priors = data['probs'].astype(np.float64)
        self.detector_rows = data['detector_rows'].astype(np.int64)
        self.owner = data['owner'].astype(np.int16)
        self.end = data['end'].astype(np.int16)

    def _build_from_original(self, data: np.lib.npyio.NpzFile) -> None:
        h_original = _load_csr(data, 'h')
        l_original = _load_csr(data, 'l')
        original_priors = data['probs'].astype(np.float64)
        if h_original.shape != (N_FULL_DETECTORS, original_priors.size):
            raise ValueError(f'expected full H=({N_FULL_DETECTORS}, n), got {h_original.shape} with {original_priors.size} priors')
        if l_original.shape != (N_LOGICALS, h_original.shape[1]):
            raise ValueError(f'expected L=({N_LOGICALS}, n), got {l_original.shape}')
        self.detector_rows = np.concatenate(x_detector_rows_by_time())
        h_rows = h_original[self.detector_rows].tocsc()
        h_rows.sort_indices()
        l_csc = l_original.tocsc()
        l_csc.sort_indices()
        hi, hp = (h_rows.indices, h_rows.indptr)
        li, lp = (l_csc.indices, l_csc.indptr)
        groups: dict[tuple[tuple[int, ...], tuple[int, ...]], int] = {}
        merged_p: list[float] = []
        merged_h: list[tuple[int, ...]] = []
        merged_l: list[tuple[int, ...]] = []
        for column in range(h_original.shape[1]):
            h_signature = tuple((int(x) for x in hi[hp[column]:hp[column + 1]]))
            l_signature = tuple((int(x) for x in li[lp[column]:lp[column + 1]]))
            if not h_signature and (not l_signature):
                continue
            key = (h_signature, l_signature)
            probability = float(original_priors[column])
            merged = groups.get(key)
            if merged is None:
                groups[key] = len(merged_p)
                merged_p.append(probability)
                merged_h.append(h_signature)
                merged_l.append(l_signature)
            else:
                previous = merged_p[merged]
                merged_p[merged] = previous * (1.0 - probability) + probability * (1.0 - previous)

        def from_signatures(signatures: list[tuple[int, ...]], n_rows: int) -> sparse.csr_matrix:
            lengths = np.fromiter((len(signature) for signature in signatures), dtype=np.int64, count=len(signatures))
            indptr = np.concatenate([[0], np.cumsum(lengths)]).astype(np.int32)
            indices = np.fromiter((row for signature in signatures for row in signature), dtype=np.int32, count=int(lengths.sum()))
            return sparse.csc_matrix((np.ones(indices.size, dtype=np.uint8), indices, indptr), shape=(n_rows, len(signatures))).tocsr()
        self.h = from_signatures(merged_h, self.detector_rows.size)
        self.l = from_signatures(merged_l, N_LOGICALS)
        self.priors = np.asarray(merged_p, dtype=np.float64)

    def _finish_metadata(self) -> None:
        expected_rows = N_DETECTOR_TIMES * disjoint_window_sector_r40_N_CHECKS_PER_TIME
        if self.h.shape != (expected_rows, self.priors.size):
            raise ValueError(f'unexpected compact H {self.h.shape}; priors={self.priors.size}')
        if self.l.shape != (N_LOGICALS, self.h.shape[1]):
            raise ValueError(f'unexpected compact L {self.l.shape}')
        expected_detector_rows = np.concatenate(x_detector_rows_by_time())
        if not np.array_equal(self.detector_rows, expected_detector_rows):
            raise ValueError('compact detector-row map is not canonical X-family order')
        self.rows_by_time = tuple((np.arange(time * disjoint_window_sector_r40_N_CHECKS_PER_TIME, (time + 1) * disjoint_window_sector_r40_N_CHECKS_PER_TIME, dtype=np.int64) for time in range(N_DETECTOR_TIMES)))
        hc = self.h.tocsc()
        degrees = np.diff(hc.indptr)
        if np.any(degrees == 0):
            raise ValueError('compact mechanism has no detector support')
        compact_row_time = np.repeat(np.arange(N_DETECTOR_TIMES, dtype=np.int16), disjoint_window_sector_r40_N_CHECKS_PER_TIME)
        support_times = compact_row_time[hc.indices]
        calculated_owner = np.minimum.reduceat(support_times, hc.indptr[:-1])
        calculated_end = np.maximum.reduceat(support_times, hc.indptr[:-1])
        if hasattr(self, 'owner'):
            if not np.array_equal(self.owner, calculated_owner):
                raise ValueError('cached compact owner metadata changed')
            if not np.array_equal(self.end, calculated_end):
                raise ValueError('cached compact end metadata changed')
        else:
            self.owner = calculated_owner.astype(np.int16)
            self.end = calculated_end.astype(np.int16)
        max_span = int(np.max(self.end - self.owner))
        if max_span > 1:
            raise ValueError(f'one-step carry requires adjacent-time mechanisms; observed span={max_span}')

    def save_compact(self, path: str | Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, np.ndarray] = {'compact_schema_version': np.asarray(COMPACT_SCHEMA_VERSION), 'probs': self.priors.astype(np.float64), 'detector_rows': self.detector_rows.astype(np.int64), 'owner': self.owner.astype(np.int16), 'end': self.end.astype(np.int16)}
        _save_csr(payload, 'h', self.h)
        _save_csr(payload, 'l', self.l)
        np.savez(path, **payload)
        return path

    def build_block(self, start: int, *, recompact_projection: bool=True, block_rounds: int=BLOCK_ROUNDS) -> SectorWindow:
        if block_rounds <= 0:
            raise ValueError('block_rounds must be positive')
        valid_starts = tuple(range(0, N_MEASUREMENT_ROUNDS, block_rounds))
        if start not in valid_starts:
            raise ValueError(f'invalid disjoint block start {start}')
        end = min(start + block_rounds, N_MEASUREMENT_ROUNDS)
        final = end == N_MEASUREMENT_ROUNDS
        compact_rows = np.concatenate(self.rows_by_time[start:end + 1])
        detector_rows = self.detector_rows[compact_rows]
        if final:
            active = np.flatnonzero(self.owner >= start)
        else:
            active = np.flatnonzero((self.owner >= start) & (self.owner <= end))
        active_owner = self.owner[active]
        committed_mask = np.ones(active.size, dtype=bool) if final else active_owner < end
        commit = np.flatnonzero(committed_mask)
        raw_h = self.h[compact_rows][:, active].tocsr()
        response = [self.l[:, active[commit]]]
        if not final:
            response.append(self.h[self.rows_by_time[end]][:, active[commit]])
        committed = sparse.vstack(response, format='coo')
        raw_update = sparse.coo_matrix((np.ones(committed.nnz, dtype=np.uint8), (committed.row, commit[committed.col])), shape=(committed.shape[0], active.size)).tocsr()
        if recompact_projection:
            hc = raw_h.tocsc()
            uc = raw_update.tocsc()
            groups: dict[tuple[bytes, bytes, bool], int] = {}
            representatives: list[int] = []
            merged_priors: list[float] = []
            merged_owners: list[int] = []
            raw_to_variable = np.empty(active.size, dtype=np.int32)
            for column in range(active.size):
                key = (hc.indices[hc.indptr[column]:hc.indptr[column + 1]].tobytes(), uc.indices[uc.indptr[column]:uc.indptr[column + 1]].tobytes(), bool(committed_mask[column]))
                merged = groups.get(key)
                probability = float(self.priors[active[column]])
                if merged is None:
                    merged = len(representatives)
                    groups[key] = merged
                    representatives.append(column)
                    merged_priors.append(probability)
                    merged_owners.append(int(active_owner[column]))
                else:
                    previous = merged_priors[merged]
                    merged_priors[merged] = previous * (1.0 - probability) + probability * (1.0 - previous)
                raw_to_variable[column] = merged
            representatives_array = np.asarray(representatives, dtype=np.int64)
            h = raw_h[:, representatives_array].tocsr()
            update = raw_update[:, representatives_array].tocsr()
            priors = np.asarray(merged_priors, dtype=np.float64)
            owners = np.asarray(merged_owners, dtype=np.int16)
        else:
            h = raw_h
            update = raw_update
            priors = self.priors[active]
            owners = active_owner
            raw_to_variable = np.arange(active.size, dtype=np.int32)
        result = SectorWindow(start=int(start), width=int(end - start + 1), final=bool(final), detector_rows=detector_rows, h=h, update=update, priors=priors, variable_indices=active, raw_to_variable=raw_to_variable, owners=owners, recompacted=bool(recompact_projection), raw_variable_count=int(active.size), dc_pad=int(np.diff(h.indptr).max()), dv_pad=int(np.diff(h.tocsc().indptr).max()))
        self.verify_block(result, committed_mask=committed_mask, seed=0)
        return result

    def verify_block(self, block: SectorWindow, *, committed_mask: np.ndarray, seed: int, samples: int=3) -> None:
        """Check projected syndrome and committed state against the full graph."""
        rng = np.random.default_rng(seed + 1777 * block.start + block.width)
        active = block.variable_indices
        compact_rows = np.concatenate(self.rows_by_time[block.start:block.end + 1])
        committed = active[committed_mask]
        for _ in range(samples):
            error = (rng.random(active.size) < min(0.01, 256.0 / active.size)).astype(np.uint8)
            projected = np.zeros(block.h.shape[1], dtype=np.uint8)
            np.bitwise_xor.at(projected, block.raw_to_variable, error)
            got_syndrome = np.asarray(block.h @ projected).ravel().astype(np.uint8) & 1
            expected_syndrome = np.asarray(self.h[compact_rows][:, active] @ error).ravel().astype(np.uint8) & 1
            if not np.array_equal(got_syndrome, expected_syndrome):
                raise AssertionError('disjoint block detector response changed')
            response = [self.l[:, committed]]
            if not block.final:
                response.append(self.h[self.rows_by_time[block.end]][:, committed])
            expected_update = np.asarray(sparse.vstack(response, format='csr') @ error[committed_mask]).ravel().astype(np.uint8) & 1
            got_update = np.asarray(block.update @ projected).ravel().astype(np.uint8) & 1
            if not np.array_equal(got_update, expected_update):
                raise AssertionError('disjoint block committed response changed')


# Window t3

_POOL_DECODER = None

_POOL_STAGE = None

def _pool_init() -> None:
    if _POOL_DECODER is None:
        raise RuntimeError('window T3 pool decoder was not initialized')
    _POOL_DECODER.pipeline.pool_init()

def _pool_decode_one(task):
    position, syndrome, gid = task
    answer = _POOL_DECODER.decode_stage(syndrome, gid=int(gid), stage=_POOL_STAGE)
    return (int(position), answer)

class WindowT3Decoder:
    """Decode one compact window with the incoming boundary state."""

    @staticmethod
    def preflight() -> None:
        from decoders.memory_UQ_306_54_18_40_rounds_window3_p001 import cpu_bp as pipeline
        pipeline.load_checkserial_lib()
        pipeline.load_relay_lib()

    def __init__(self, h, update, priors, *, base_seed: int):
        from decoders.memory_UQ_306_54_18_40_rounds_window3_p001 import cpu_bp as pipeline
        self.pipeline = pipeline
        self.h = sparse.csr_matrix(h, dtype=np.uint8)
        self.update = sparse.csr_matrix(update, dtype=np.uint8)
        self.priors = np.asarray(priors, dtype=np.float64)
        self.channel_llr = np.log((1.0 - self.priors) / self.priors).astype(np.float32)
        self.cfg = pipeline.T3Config(base_seed=int(base_seed))
        g = pipeline.G
        g.clear()
        g.update({'cfg': self.cfg, 'lib': pipeline.load_checkserial_lib(), 'relay_lib': pipeline.load_relay_lib(), 'H_csr': self.h, 'H_csc': self.h.tocsc(), 'update': self.update, 'H_csr_T': self.h.T.tocsr(), 'h_indptr': np.ascontiguousarray(self.h.indptr, dtype=np.int32), 'h_indices': np.ascontiguousarray(self.h.indices, dtype=np.int32), 'probs': self.priors, 'channel_llr': np.ascontiguousarray(self.channel_llr), 'n_checks': int(self.h.shape[0]), 'n_vars': int(self.h.shape[1]), 'nnz': int(self.h.nnz), 'n_det_rows': int(self.h.shape[0]), 'synd_pad': 0, 'rel_rows': np.arange(self.h.shape[0], dtype=np.int64), 'H_rel': self.h, 'weight_llr': np.abs(self.channel_llr), 'alpha_phase0': pipeline.schedule_alpha(self.cfg.phase0_iters, self.cfg.phase0_alpha_max, self.cfg.phase0_tau), 'alpha_phase2': pipeline.schedule_alpha(self.cfg.phase2_iters, self.cfg.phase2_alpha_max, self.cfg.phase2_tau), '_ready': True})
        pipeline.B.clear()
        pipeline.init_buffers()

    def _coset(self, correction: np.ndarray) -> np.ndarray:
        if not np.array_equal(np.asarray(self.h @ correction).ravel() & 1, self._current_syndrome):
            raise AssertionError('CPU fallback returned a correction with nonzero window residual')
        return np.asarray(self.pipeline.predict_update(correction), dtype=np.uint8)

    def _t3a(self, syndrome: np.ndarray, gid: int) -> np.ndarray | None:
        p, cfg = (self.pipeline, self.cfg)
        alpha = p.G['alpha_phase0']
        votes: dict[bytes, int] = {}
        answers: dict[bytes, np.ndarray] = {}
        for vi, (_label, scale, noise_std, seed_offset) in enumerate(cfg.phase0_variants):
            for replica in range(int(cfg.phase0_seeds_per_variant)):
                seed = p.seed32(cfg.base_seed, 'phase0', seed_offset, gid, vi) if replica == 0 else p.seed32(cfg.base_seed, 'phase0', seed_offset, gid, vi, 'quorum_replica', replica)
                if noise_std > 0:
                    noise = np.random.default_rng(seed).normal(0, noise_std, size=self.h.shape[1]).astype(np.float32)
                    prior = np.ascontiguousarray(self.channel_llr * scale * (1.0 + noise))
                else:
                    prior = np.ascontiguousarray(self.channel_llr * scale)
                converged, _residual, llr = p.call_bp(syndrome, prior, cfg.phase0_iters, alpha, seed)
                if not converged:
                    continue
                coset = self._coset((llr < 0).astype(np.uint8))
                key = coset.tobytes()
                answers[key] = coset
                votes[key] = votes.get(key, 0) + 1
                if votes[key] >= int(cfg.phase0_quorum):
                    return answers[key]
        return None

    def _t3c(self, syndrome: np.ndarray, gid: int) -> np.ndarray | None:
        p, cfg = (self.pipeline, self.cfg)
        alpha = p.G['alpha_phase2']
        alpha0 = p.schedule_alpha(cfg.phase2_gamma0_iters, cfg.phase2_alpha_max, cfg.phase2_tau)
        quorum = max(1, int(cfg.phase2_quorum))
        stop_nconv = max(int(cfg.phase2_stop_nconv), quorum)
        votes: dict = {}
        for vi, (scale, noise_std) in enumerate(cfg.phase2_variants):
            if noise_std > 0:
                noise_seed = p.seed32(cfg.base_seed, 'phase2_noise', vi, gid)
                noise = np.random.default_rng(noise_seed).normal(0, noise_std, size=self.h.shape[1]).astype(np.float32)
                base_llr = np.ascontiguousarray(self.channel_llr * scale * (1.0 + noise))
            else:
                base_llr = None
            _converged, _residual, _llr, hit = p.relay_bp_memory(syndrome, scale, cfg.phase2_runs, cfg.phase2_iters, alpha, cfg.phase2_gamma0_iters, alpha0, cfg.phase2_gamma0, cfg.phase2_gamma_center, cfg.phase2_gamma_width, p.seed32(cfg.base_seed, 'phase2_mem', vi), gid, base_llr=base_llr, stop_nconv=stop_nconv, votes=votes, quorum=quorum, tag=f'window_p{scale}_t{noise_std}')
            if hit is not None:
                return np.asarray(hit, dtype=np.uint8)
        return None

    def _t3d(self, syndrome: np.ndarray, gid: int) -> np.ndarray | None:
        p, cfg = (self.pipeline, self.cfg)
        for vi, variant in enumerate(cfg.phase3_single_variants):
            _label, scale, iterations, noise_std, alpha_max, seeds_override = variant
            n_seeds = int(seeds_override) if seeds_override is not None else cfg.phase3_n_seeds_default if noise_std > 0 else 1
            alpha = p.schedule_alpha(iterations, alpha_max, cfg.phase3_tau)
            for replica in range(n_seeds):
                seed = p.seed32(cfg.base_seed, 'phase3_single', vi, replica, gid)
                if noise_std > 0:
                    noise = np.random.default_rng(seed).normal(0, noise_std, size=self.h.shape[1]).astype(np.float32)
                    prior = np.ascontiguousarray(self.channel_llr * scale * (1.0 + noise))
                else:
                    prior = np.ascontiguousarray(self.channel_llr * scale)
                converged, _residual, llr = p.call_bp(syndrome, prior, iterations, alpha, seed)
                if converged:
                    return self._coset((llr < 0).astype(np.uint8))
        return None

    def decode_stage(self, syndrome: np.ndarray, *, gid: int, stage: str) -> np.ndarray | None:
        syndrome = np.ascontiguousarray(np.asarray(syndrome, dtype=np.uint8))
        self._current_syndrome = syndrome.copy()
        if syndrome.shape != (self.h.shape[0],):
            raise ValueError((syndrome.shape, self.h.shape[0]))
        if not syndrome.any():
            return np.zeros(self.update.shape[0], dtype=np.uint8)
        dispatch = {'T3A': self._t3a, 'T3C': self._t3c, 'T3D': self._t3d}
        try:
            method = dispatch[stage.upper()]
        except KeyError as exc:
            raise ValueError(f'unknown T3 stage {stage!r}') from exc
        return method(syndrome, gid)

def decode_stage_parallel(h, update, priors, syndromes: np.ndarray, gids: np.ndarray, *, stage: str, base_seed: int, processes: int=64) -> tuple[np.ndarray, np.ndarray]:
    """Decode one T3 stage with a pool of forked worker processes."""
    import multiprocessing as mp
    global _POOL_DECODER, _POOL_STAGE
    syndromes = np.ascontiguousarray(np.asarray(syndromes, dtype=np.uint8))
    gids = np.asarray(gids, dtype=np.int64)
    if syndromes.ndim != 2 or gids.shape != (syndromes.shape[0],):
        raise ValueError((syndromes.shape, gids.shape))
    stage = stage.upper()
    if stage not in {'T3A', 'T3C', 'T3D'}:
        raise ValueError(stage)
    _POOL_DECODER = WindowT3Decoder(h, update, priors, base_seed=base_seed)
    _POOL_STAGE = stage
    n_input = syndromes.shape[0]
    accepted = np.zeros(n_input, dtype=bool)
    updates = np.zeros((n_input, _POOL_DECODER.update.shape[0]), dtype=np.uint8)
    if not n_input:
        return (accepted, updates)
    tasks = [(index, syndromes[index], int(gids[index])) for index in range(n_input)]
    context = mp.get_context('fork')
    pool_size = min(int(processes), int(n_input))
    chunksize = max(1, int(n_input) // max(1, 4 * pool_size))
    with context.Pool(processes=pool_size, initializer=_pool_init) as pool:
        results = pool.map(_pool_decode_one, tasks, chunksize=chunksize)
    for position, answer in results:
        if answer is not None:
            accepted[position] = True
            updates[position] = np.asarray(answer, dtype=np.uint8)
    return (accepted, updates)



_DC_PAD = 160

_DV_PAD = 24

_BWARP = 32

_N_WARPS = 32

_REBATCH_BUCKETS = (32, 64, 96, 128, 256, 512)

_NONTEMPLATED_KERNELS_SRC = """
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

def _alpha_schedule(max_iter: int, alpha_max: float, tau: float, const: bool) -> np.ndarray:
    """Build the per-iteration damping schedule."""
    if const:
        return np.full(max_iter, np.float32(alpha_max), dtype=np.float32)
    return np.array([alpha_max * (1.0 - np.exp(-(t + 1) / tau)) for t in range(max_iter)], dtype=np.float32)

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

    def __init__(self, H, channel_llr, *, obs_matrix, K: int=64, phase: QuorumPhase=QUORUM_PHASE, batch_size: int=64, dc_pad: int=_DC_PAD, dv_pad: int=_DV_PAD, base_seed: int=12345, rebatch: bool=True, rebatch_buckets: tuple=_REBATCH_BUCKETS, num_slots: int=1, prebuild_bundles: bool=False, n_warps: int=_N_WARPS, lb_min_blocks: int | None=1, conv_rows=None, weight_llr=None, layers=None):
        if num_slots < 1:
            raise ValueError(f'num_slots must be >= 1; got {num_slots}')
        if int(phase.quorum) < 1:
            raise ValueError(f'quorum must be >= 1; got {phase.quorum}')
        arr = _build_arrays(H, dc_pad, dv_pad)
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
        self._mod = cp.RawModule(code=_NONTEMPLATED_KERNELS_SRC)
        self._resid = self._mod.get_function('residual_count')
        self._resid_idx = self._mod.get_function('residual_count_idx')
        self._weight = self._mod.get_function('compute_weight')
        self._sel_perb_init = self._mod.get_function('select_perb_init')
        self._sel_perb_step = self._mod.get_function('select_perb_step')
        self._sel_var_init = self._mod.get_function('select_var_init')
        self._sel_var_step = self._mod.get_function('select_var_step')
        src = layered_quorum_TEMPLATED_KERNELS_SRC.format(dc_pad=int(self.dc_pad), dv_pad=int(self.dv_pad), bwarp=int(_BWARP), n_warps=int(self.n_warps), lb_min_blocks=int(self.lb_min_blocks))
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
        return (2 * self.dc_pad + 4 * self.n_warps * _BWARP) * 4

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
                self._mem_init((n, gy), (_BWARP,), (prior_in_d, m_prev_d, gamma_d, c2v_d, self._v2e_d, np.int32(B), np.int32(n), np.int32(E), prior_d, posterior_d))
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
                self._resid_idx((self.n_conv_rows, gy), (_BWARP,), (posterior_d, self._c_neighbors_d, self._c_valid_d, synd_d, self._conv_rows_d, np.int32(B), np.int32(self.n_conv_rows), np.int32(n), np.int32(self.dc_real), residual_d, unsat_d))
            else:
                self._resid((m, gy), (_BWARP,), (posterior_d, self._c_neighbors_d, self._c_valid_d, synd_d, np.int32(B), np.int32(m), np.int32(n), np.int32(self.dc_real), residual_d, unsat_d))
            weight_d.fill(0)
            self._weight((B,), w_block, (posterior_d, self._weight_vec_d, np.int32(n), np.int32(B), weight_d), shared_mem=w_smem)
        cap0 = cp.cuda.Stream(non_blocking=True)
        with cap0:
            cap0.begin_capture()
            m_prev_d[...] = prior_in_d
            _capture_bp_iters(self._alpha0)
            _capture_residual_weight()
            self._sel_var_init((n, gy), (_BWARP,), (posterior_d, np.int32(n), np.int32(B), best_post_d, current_post_d, corr_d))
            self._sel_perb_init(pb_grid, pb_block, (residual_d, weight_d, np.int32(B), quorum_nconv, best_res_d, best_weight_d, n_conv_d, found_d))
            graph0 = cap0.end_capture()
        capN = cp.cuda.Stream(non_blocking=True)
        with capN:
            capN.begin_capture()
            m_prev_d[...] = current_post_d
            _capture_bp_iters(self._alphaN)
            _capture_residual_weight()
            self._sel_var_step((n, gy), (_BWARP,), (posterior_d, residual_d, weight_d, best_res_d, best_weight_d, n_conv_d, found_d, quorum_nconv, np.int32(n), np.int32(B), best_post_d, current_post_d, corr_d))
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


# T1 large graph adapter

def enable_64bit_edge_offsets(t1_module, *, enabled: bool=False) -> int:
    """Configure 64-bit offsets in the generated CUDA source."""
    if not enabled:
        return 0
    source = t1_module._TEMPLATED_KERNELS_SRC
    replacements = (('c2v[e * B + b]', 'c2v[(long long)e * B + b]', 5), ('c2v[sh_v2e[k] * B + b]', 'c2v[(long long)sh_v2e[k] * B + b]', 2))
    if all((new in source and old not in source for old, new, _ in replacements)):
        return 0
    changed = 0
    for old, new, expected in replacements:
        observed = source.count(old)
        if observed != expected:
            raise RuntimeError(f'T1 CUDA template mismatch: expected {expected} occurrences of {old!r}, found {observed}')
        source = source.replace(old, new)
        changed += observed
    t1_module._TEMPLATED_KERNELS_SRC = source
    return changed

def enable_deterministic_relay_best_copy(t1_module, *, enabled: bool=False) -> int:
    """Use separate CUDA kernels to select a relay leg and copy its posterior."""
    if not enabled:
        return 0
    source = t1_module._NONTEMPLATED_KERNELS_SRC
    marker = 'deterministic_relay_best_copy'
    if marker in source:
        return 0
    start_token = 'extern "C" __global__ void copy_better('
    end_token = 'extern "C" __global__ void zero_buffer_f32('
    start = source.find(start_token)
    end = source.find(end_token, start)
    if start < 0 or end < 0:
        raise RuntimeError('T1 relay copy kernel could not be located')
    replacement = """// deterministic_relay_best_copy
extern "C" __global__ void copy_better(
    const float* __restrict__ posterior_new,
    const int* __restrict__ residual_new,
    float* __restrict__ posterior_best,
    int* __restrict__ residual_best,
    const int B, const int n
) {
    if (blockIdx.x != 0) return;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B) return;
    if (residual_new[b] < residual_best[b]) {
        for (int v = 0; v < n; v++) {
            long long off = (long long)v * B + b;
            posterior_best[off] = posterior_new[off];
        }
        residual_best[b] = residual_new[b];
    }
}

"""
    t1_module._NONTEMPLATED_KERNELS_SRC = source[:start] + replacement + source[end:]
    return 1


# Window sector

window_sector_N_CHECKS_PER_TIME = 204

def _load_csr(data: np.lib.npyio.NpzFile, prefix: str) -> sparse.csr_matrix:
    return sparse.csr_matrix((data[f'{prefix}_data'].astype(np.uint8), data[f'{prefix}_indices'].astype(np.int32), data[f'{prefix}_indptr'].astype(np.int32)), shape=tuple((int(value) for value in data[f'{prefix}_shape'])))

def _save_csr(payload: dict[str, np.ndarray], prefix: str, matrix) -> None:
    matrix = sparse.csr_matrix(matrix, dtype=np.uint8)
    matrix.sort_indices()
    payload[f'{prefix}_data'] = matrix.data.astype(np.uint8)
    payload[f'{prefix}_indices'] = matrix.indices.astype(np.int32)
    payload[f'{prefix}_indptr'] = matrix.indptr.astype(np.int32)
    payload[f'{prefix}_shape'] = np.asarray(matrix.shape, dtype=np.int32)

@dataclass(frozen=True)
class SectorWindow:
    start: int
    width: int
    final: bool
    detector_rows: np.ndarray
    h: sparse.csr_matrix
    update: sparse.csr_matrix
    priors: np.ndarray
    variable_indices: np.ndarray
    raw_to_variable: np.ndarray
    owners: np.ndarray
    recompacted: bool
    raw_variable_count: int
    dc_pad: int
    dv_pad: int

    @property
    def end(self) -> int:
        return self.start + self.width - 1

    @property
    def next_time_width(self) -> int:
        return 0 if self.final else window_sector_N_CHECKS_PER_TIME

    def decode_syndrome(self, detector_samples: np.ndarray, carry: np.ndarray) -> np.ndarray:
        detector_samples = np.asarray(detector_samples, dtype=np.uint8)
        carry = np.asarray(carry, dtype=np.uint8)
        if detector_samples.ndim != 2:
            raise ValueError('detector_samples must be a 2-D batch')
        expected = (detector_samples.shape[0], window_sector_N_CHECKS_PER_TIME)
        if carry.shape != expected:
            raise ValueError(f'carry shape {carry.shape} != {expected}')
        out = detector_samples[:, self.detector_rows].copy()
        out[:, :window_sector_N_CHECKS_PER_TIME] ^= carry
        return out

    def correction_update(self, correction: np.ndarray) -> np.ndarray:
        correction = np.asarray(correction, dtype=np.uint8)
        if correction.ndim != 2 or correction.shape[1] != self.h.shape[1]:
            raise ValueError(f'correction shape {correction.shape} incompatible with {self.h.shape[1]} variables')
        return np.asarray(self.update @ correction.T).T.astype(np.uint8) & 1


# Fast bp

fast_bp_CUDA = """
extern "C" __global__ void check_update(
 const int* ptr,const int* cols,const unsigned char* synd,
 const float* post,unsigned char* signs,float* lo,float* hi,
 int* winner,unsigned char* parity,int B,int M,float alpha) {
 int c=blockIdx.x,b=blockIdx.y*blockDim.x+threadIdx.x;
 if(b>=B)return;
 long long cb=(long long)c*B+b;
 float oldlo=lo[cb],oldhi=hi[cb];int oldwin=winner[cb];
 int oldpar=parity[cb];float a=1.e20f,d=1.e20f;int win=-1;
 int par=synd[cb];
 for(int e=ptr[c];e<ptr[c+1];e++) {
   long long eb=(long long)e*B+b;
   float old=(oldwin==e?oldhi:oldlo);
   if(oldpar^signs[eb])old=-old;
   float q=post[(long long)cols[e]*B+b]-old;
   int s=q<0.f;signs[eb]=s;par^=s;float v=fabsf(q);
   if(v<a){d=a;a=v;win=e;}else if(v<d)d=v;
 }
 lo[cb]=alpha*a;hi[cb]=alpha*d;winner[cb]=win;parity[cb]=par;
}
extern "C" __global__ void variable_update(
 const int* ptr,const int* edges,const int* checks,
 const float* prior,const unsigned char* signs,const float* lo,
 const float* hi,const int* winner,const unsigned char* parity,
 float* post,int B,int N) {
 int v=blockIdx.x,b=blockIdx.y*blockDim.x+threadIdx.x;
 if(b>=B)return;float q=prior[v];
 for(int k=ptr[v];k<ptr[v+1];k++) {
   int e=edges[k],c=checks[e];long long cb=(long long)c*B+b;
   float msg=(winner[cb]==e?hi[cb]:lo[cb]);
   if(parity[cb]^signs[(long long)e*B+b])msg=-msg;
   q+=msg;
 }
 post[(long long)v*B+b]=q;
}
extern "C" __global__ void verify(
 const int* ptr,const int* cols,const unsigned char* synd,
 const float* post,int* residual,int B,int M) {
 int c=blockIdx.x,b=blockIdx.y*blockDim.x+threadIdx.x;
 if(b>=B)return;int s=synd[(long long)c*B+b];
 for(int e=ptr[c];e<ptr[c+1];e++)s^=post[(long long)cols[e]*B+b]<0.f;
 if(s)atomicAdd(residual+b,1);
}
extern "C" __global__ void logical(
 const int* ptr,const int* cols,const float* post,
 unsigned char* pred,int B,int Q) {
 int q=blockIdx.x,b=blockIdx.y*blockDim.x+threadIdx.x;
 if(b>=B)return;int s=0;
 for(int e=ptr[q];e<ptr[q+1];e++)s^=post[(long long)cols[e]*B+b]<0.f;
 pred[(long long)q*B+b]=s;
}
"""

class CompressedFlooding:

    def __init__(self, data, batch=256, iterations=12, alpha=0.8, ramp=0.0):
        self.data = data
        self.M, self.N = map(int, data['h_shape'])
        self.E = len(data['h_indices'])
        self.Q = int(data['l_shape'][0])
        self.B = batch
        self.iterations = iterations
        self.alpha = alpha
        self.ramp = ramp
        self.hp = cp.asarray(data['h_indptr'])
        self.hc = cp.asarray(data['h_indices'])
        self.vp = cp.asarray(data['v_indptr'])
        self.ve = cp.asarray(data['v_edges'])
        self.ec = cp.asarray(np.repeat(np.arange(self.M, dtype=np.int32), np.diff(data['h_indptr'])))
        self.lp = cp.asarray(data['l_indptr'])
        self.lc = cp.asarray(data['l_indices'])
        p = data['probs']
        self.prior = cp.asarray(np.log((1 - p) / p).astype(np.float32))
        self.synd = cp.empty((self.M, batch), cp.uint8)
        self.post = cp.empty((self.N, batch), cp.float32)
        self.signs = cp.zeros((self.E, batch), cp.uint8)
        self.lo = cp.zeros((self.M, batch), cp.float32)
        self.hi = cp.zeros_like(self.lo)
        self.winner = cp.zeros((self.M, batch), cp.int32)
        self.parity = cp.zeros((self.M, batch), cp.uint8)
        self.residual = cp.zeros(batch, cp.int32)
        self.pred = cp.empty((self.Q, batch), cp.uint8)
        mod = cp.RawModule(code=fast_bp_CUDA, options=('--std=c++11',))
        self.check = mod.get_function('check_update')
        self.var = mod.get_function('variable_update')
        self.verify = mod.get_function('verify')
        self.logical = mod.get_function('logical')
        self.stream = cp.cuda.Stream(non_blocking=True)
        self._emit()
        cp.cuda.Stream.null.synchronize()
        with self.stream:
            self.stream.begin_capture()
            self._emit()
            self.graph = self.stream.end_capture()

    def _emit(self):
        B = self.B
        gy = (B + 127) // 128
        block = (128,)
        self.signs.fill(0)
        self.lo.fill(0)
        self.hi.fill(0)
        self.winner.fill(-1)
        self.parity.fill(0)
        self.post[:] = self.prior[:, None]
        for i in range(self.iterations):
            a = self.alpha * (1 - np.exp(-(i + 1) / self.ramp)) if self.ramp else self.alpha
            self.check((self.M, gy), block, (self.hp, self.hc, self.synd, self.post, self.signs, self.lo, self.hi, self.winner, self.parity, np.int32(B), np.int32(self.M), np.float32(a)))
            self.var((self.N, gy), block, (self.vp, self.ve, self.ec, self.prior, self.signs, self.lo, self.hi, self.winner, self.parity, self.post, np.int32(B), np.int32(self.N)))
        self.residual.fill(0)
        self.verify((self.M, gy), block, (self.hp, self.hc, self.synd, self.post, self.residual, np.int32(B), np.int32(self.M)))
        self.logical((self.Q, gy), block, (self.lp, self.lc, self.post, self.pred, np.int32(B), np.int32(self.Q)))

    def run(self, syndromes, correction=False):
        if syndromes.shape != (self.B, self.M):
            raise ValueError(syndromes.shape)
        self.synd.set(np.ascontiguousarray(syndromes.T))
        cp.cuda.Stream.null.synchronize()
        self.graph.launch(stream=self.stream)
        self.stream.synchronize()
        out = dict(converged=cp.asnumpy(self.residual) == 0, prediction=cp.asnumpy(self.pred).T)
        out['weight'] = cp.asnumpy(cp.count_nonzero(self.post < 0, axis=0))
        out['quality_ok'] = (out['weight'] <= MAX_CORRECTION_WEIGHT) & cp.asnumpy(cp.all(cp.isfinite(self.post), axis=0))
        if correction:
            out['correction'] = cp.asnumpy(self.post < 0).T.astype(np.uint8)
        return out

def matrices(data):
    H = sp.csr_matrix((np.ones(len(data['h_indices']), np.uint8), data['h_indices'], data['h_indptr']), shape=tuple(data['h_shape']))
    L = sp.csr_matrix((np.ones(len(data['l_indices']), np.uint8), data['l_indices'], data['l_indptr']), shape=tuple(data['l_shape']))
    return (H, L)

DELTA_CUDA = """
extern "C" __global__ void delta_check(
 const int* ptr,const int* cols,const unsigned char* synd,
 const float* post,float* msg,float* delta,int B,int start,
 float alpha,int sp) {
 int c=start+blockIdx.x,b=blockIdx.y*blockDim.x+threadIdx.x;
 if(b>=B)return;
 float lo=1.e20f,hi=1.e20f,total=0.f;int win=-1,par=synd[(long long)c*B+b];
 for(int e=ptr[c];e<ptr[c+1];e++) {
   float q=post[(long long)cols[e]*B+b]-msg[(long long)e*B+b];
   par^=q<0.f;float a=fabsf(q);
   if(sp)total+=-logf(fmaxf(1.e-7f,tanhf(.5f*a)));
   else if(a<lo){hi=lo;lo=a;win=e;}else if(a<hi)hi=a;
 }
 for(int e=ptr[c];e<ptr[c+1];e++) {
   long long eb=(long long)e*B+b;
   float old=msg[eb],q=post[(long long)cols[e]*B+b]-old;
   float value;
   if(sp){
     float term=-logf(fmaxf(1.e-7f,tanhf(.5f*fabsf(q))));
     float z=fminf(.9999999f,expf(-fmaxf(0.f,total-term)));
     value=log1pf(z)-log1pf(-z);
   }else value=e==win?hi:lo;
   value*=alpha;if(par^(q<0.f))value=-value;
   msg[eb]=value;delta[eb]=value-old;
 }
}
extern "C" __global__ void delta_var(
 const int* vars,const int* ptr,const int* edges,
 const float* delta,float* post,int B,int start,int count) {
 int k=start+blockIdx.x,b=blockIdx.y*blockDim.x+threadIdx.x;
 if(b>=B)return;float value=0.f;
 for(int t=ptr[k];t<ptr[k+1];t++)value+=delta[(long long)edges[t]*B+b];
 post[(long long)vars[k]*B+b]+=value;
}
"""

class DeltaLayered:
    """Hybrid BP using layer-local delta reductions, with no atomics."""

    def __init__(self, data, batch=512, iterations=7, alpha=0.99, ramp=4.0, layers=16, sp_iters=3, parallel_warps=0, half_messages=False, iteration_start=0, reset=True, integer_messages=False, fast_tanh=False):
        self.data = data
        self.B = batch
        self.M, self.N = map(int, data['h_shape'])
        self.Q = int(data['l_shape'][0])
        self.E = len(data['h_indices'])
        self.hp = cp.asarray(data['h_indptr'])
        self.hc = cp.asarray(data['h_indices'])
        self.lp = cp.asarray(data['l_indptr'])
        self.lc = cp.asarray(data['l_indices'])
        p = data['probs']
        self.prior = cp.asarray(np.log((1 - p) / p).astype(np.float32))
        self.synd = cp.zeros((self.M, batch), cp.uint8)
        self.post = cp.empty((self.N, batch), cp.float32)
        if half_messages and (not parallel_warps):
            raise ValueError('half messages require parallel checks')
        if integer_messages and (half_messages or not parallel_warps):
            raise ValueError('integer messages require parallel checks and no half storage')
        self.msg = cp.zeros((self.E, batch), cp.int8 if integer_messages else cp.float16 if half_messages else cp.float32)
        self.delta = cp.empty(self.msg.shape, cp.int16 if integer_messages else self.msg.dtype)
        self.residual = cp.zeros(batch, cp.int32)
        self.pred = cp.empty((self.Q, batch), cp.uint8)
        H, L = matrices(data)
        indices = []
        ptr = [0]
        vs = []
        self.ranges = []
        step = (self.M + layers - 1) // layers
        for start in range(0, self.M, step):
            end = min(start + step, self.M)
            v0 = len(vs)
            e0, e1 = map(int, H.indptr[[start, end]])
            sub = sp.csr_matrix((np.arange(e0, e1, dtype=np.int32) + 1, H.indices[e0:e1], H.indptr[start:end + 1] - e0), shape=(end - start, self.N)).tocsc()
            for v in np.flatnonzero(np.diff(sub.indptr)):
                es = sub.data[sub.indptr[v]:sub.indptr[v + 1]] - 1
                vs.append(v)
                indices.extend(es)
                ptr.append(len(indices))
            self.ranges.append((start, end, v0, len(vs) - v0))
        self.vars = cp.asarray(np.array(vs, np.int32))
        self.ptr = cp.asarray(np.array(ptr, np.int32))
        self.edges = cp.asarray(np.array(indices, np.int32))
        delta_src = DELTA_CUDA.replace('const float* delta,float* post', 'const __half* delta,float* post') if half_messages else DELTA_CUDA
        if half_messages:
            delta_src = delta_src.replace('value+=delta[(long long)edges[t]*B+b]', 'value+=__half2float(delta[(long long)edges[t]*B+b])')
        if integer_messages:
            delta_src = delta_src.replace('const float* delta,float* post', 'const short* delta,float* post').replace('value+=delta[(long long)edges[t]*B+b]', 'value+=.125f*(float)delta[(long long)edges[t]*B+b]')
        mod = cp.RawModule(code=("""#include <cuda_fp16.h>
""" if half_messages else '') + delta_src + fast_bp_CUDA, options=('--std=c++11',))
        self.check = mod.get_function('delta_check')
        self.var = mod.get_function('delta_var')
        self.verify = mod.get_function('verify')
        self.logical = mod.get_function('logical')
        self.parallel_warps = parallel_warps
        if parallel_warps:
            assert 'const float llr_clip' in fast_kernel_source_TEMPLATED_KERNELS_SRC
            dc = int(np.diff(H.indptr).max())
            self.dc = dc
            src = fast_kernel_source_TEMPLATED_KERNELS_SRC.format(dc_pad=dc, dv_pad=24, bwarp=32, n_warps=parallel_warps)
            for term in ('min_excl', 'mag_out'):
                old = 'float new_msg = pre * sign_k * ' + term + ';'
                assert src.count(old) == 1
                src = src.replace(old, 'float new_msg = fminf(64.f,fmaxf(-64.f,pre * sign_k * ' + term + '));')
            if fast_tanh:
                src = src.replace('tanhf(', 'fast_tanh(')
                src = """__device__ __forceinline__ float fast_tanh(float x) {
                    float y; asm("tanh.approx.f32 %0, %1;" : "=f"(y) : "f"(x)); return y;
                }
                """ + src
            signature = """float* __restrict__ c2v
) {"""
            assert src.count(signature) == 2
            src = src.replace(signature, """float* __restrict__ c2v, float* __restrict__ delta
) {""")
            write = 'c2v[(long long)e * B + b] = new_msg;'
            assert src.count(write) == 2
            src = src.replace(write, """delta[(long long)e * B + b] = new_msg - c2v[(long long)e * B + b];
""" + write)
            if half_messages:
                src = """#include <cuda_fp16.h>
""" + src
                src = src.replace('float* __restrict__ c2v, float* __restrict__ delta', '__half* __restrict__ c2v, __half* __restrict__ delta')
                src = src.replace('- c2v[(long long)e * B + b]', '- __half2float(c2v[(long long)e * B + b])')
                src = src.replace('delta[(long long)e * B + b] = new_msg - c2v[(long long)e * B + b];', """new_msg=__half2float(__float2half_rn(new_msg));
 delta[(long long)e * B + b] = new_msg - __half2float(c2v[(long long)e * B + b]);""")
            if integer_messages:
                src = src.replace('float* __restrict__ c2v, float* __restrict__ delta', 'signed char* __restrict__ c2v, short* __restrict__ delta')
                src = src.replace("""delta[(long long)e * B + b] = new_msg - c2v[(long long)e * B + b];
""" + write, """int quant=max(-127,min(127,__float2int_rn(new_msg*8.f)));
 delta[(long long)e * B + b]=quant-(int)c2v[(long long)e * B + b];
 c2v[(long long)e * B + b]=(signed char)quant;""")
                src = src.replace('- c2v[(long long)e * B + b]', '- (.125f*(float)c2v[(long long)e * B + b])')
            src = src.replace('unsigned my_signs = 0u;', 'unsigned long long my_signs = 0ull;').replace('((unsigned)(v < 0.0f) << slice_idx)', '((unsigned long long)(v < 0.0f) << slice_idx)').replace('__popc(my_signs)', '__popcll(my_signs)')
            assert (dc + parallel_warps - 1) // parallel_warps <= 64
            parallel_mod = cp.RawModule(code=src)
            self.parallel_ms = parallel_mod.get_function('layered_check_compute_inplace')
            self.parallel_sp = parallel_mod.get_function('sum_product_check_compute_inplace')
            padded_edges = np.zeros((self.M, dc), np.int32)
            padded_cols = np.zeros_like(padded_edges)
            for c in range(self.M):
                e0, e1 = map(int, H.indptr[c:c + 2])
                padded_edges[c, :e1 - e0] = np.arange(e0, e1)
                padded_cols[c, :e1 - e0] = H.indices[e0:e1]
            self.pe = cp.asarray(padded_edges)
            self.pc = cp.asarray(padded_cols)
            self.order = cp.arange(self.M, dtype=cp.int32)
            self.degrees = cp.asarray(np.diff(H.indptr).astype(np.int32))
        self.iterations = iterations
        self.alpha = alpha
        self.ramp = ramp
        self.sp_iters = sp_iters
        self.iteration_start = iteration_start
        self.reset = reset
        self.stream = cp.cuda.Stream(non_blocking=True)
        self._emit()
        cp.cuda.Stream.null.synchronize()
        with self.stream:
            self.stream.begin_capture()
            self._emit()
            self.graph = self.stream.end_capture()

    def _emit(self):
        B = self.B
        gy = (B + 127) // 128
        block = (128,)
        if self.reset:
            self.msg.fill(0)
            self.post[:] = self.prior[:, None]
        for i in range(self.iterations):
            i = i + self.iteration_start
            a = self.alpha * (1 - np.exp(-(i + 1) / self.ramp)) if self.ramp else self.alpha
            for start, end, vstart, count in self.ranges:
                if self.parallel_warps:
                    kernel = self.parallel_sp if i < self.sp_iters else self.parallel_ms
                    shared = (2 * self.dc + (2 if i < self.sp_iters else 4) * self.parallel_warps * 32) * 4
                    kernel((end - start, (B + 31) // 32), (32, self.parallel_warps), (self.pe, self.pc, self.order, self.degrees, self.synd, np.float32(a), np.float32(0), np.float32(1e+30), np.int32(B), np.int32(self.M), np.int32(self.N), np.int32(self.E), np.int32(start), self.post, self.msg, self.delta), shared_mem=shared)
                else:
                    self.check((end - start, gy), block, (self.hp, self.hc, self.synd, self.post, self.msg, self.delta, np.int32(B), np.int32(start), np.float32(a), np.int32(i < self.sp_iters)))
                self.var((count, gy), block, (self.vars, self.ptr, self.edges, self.delta, self.post, np.int32(B), np.int32(vstart), np.int32(count)))
        self.residual.fill(0)
        self.verify((self.M, gy), block, (self.hp, self.hc, self.synd, self.post, self.residual, np.int32(B), np.int32(self.M)))
        self.logical((self.Q, gy), block, (self.lp, self.lc, self.post, self.pred, np.int32(B), np.int32(self.Q)))
    run = CompressedFlooding.run

    def continue_from(self, parent, columns):
        """Continue parent states in a compact batch; padded copies are ignored."""
        columns = np.asarray(columns, dtype=np.int32)
        if not 0 < len(columns) <= self.B:
            raise ValueError(len(columns))
        selected = np.resize(columns, self.B)
        ii = cp.asarray(selected)
        self.post[:] = parent.post[:, ii]
        self.msg[:] = parent.msg[:, ii]
        self.synd[:] = parent.synd[:, ii]
        cp.cuda.Stream.null.synchronize()
        self.graph.launch(stream=self.stream)
        self.stream.synchronize()
        return dict(converged=(cp.asnumpy(self.residual) == 0)[:len(columns)], prediction=cp.asnumpy(self.pred).T[:len(columns)])


# Decode

HERE = Path(__file__).resolve().parent

def cpu_tail(system, syndromes, shot_ids):
    resolved = np.zeros(len(syndromes), dtype=bool)
    updates = np.zeros((len(syndromes), system.update.shape[0]), dtype=np.uint8)
    for stage in ('T3A', 'T3C', 'T3D'):
        pending = np.flatnonzero(~resolved)
        if not len(pending):
            break
        good, pred = decode_stage_parallel(system.h, system.update, system.priors, syndromes[pending], shot_ids[pending], stage=stage, base_seed=2026080601, processes=8)
        resolved[pending[good]] = True
        updates[pending[good]] = pred[good]
    return (resolved, updates, {})

def decode(detectors, first_shot=0):
    if first_shot < 0:
        raise ValueError('Expected a nonnegative shot offset')
    cfg = json.loads((HERE / 'policy.json').read_text())
    size = cfg['cohort_shots']
    offset = first_shot % size
    count = len(detectors)
    if count <= size - offset:
        return _decode_cohort(detectors, offset, cfg)
    frame = np.empty((count, N_LOGICALS), dtype=np.uint8)
    active = np.empty(count, dtype=bool)
    start = 0
    while start < count:
        stop = min(count, start + size - offset)
        frame[start:stop], active[start:stop] = _decode_cohort(detectors[start:stop], offset, cfg)
        start, offset = stop, 0
    return frame, active


def _decode_cohort(detectors, first_shot, cfg):
    count = len(detectors)
    if detectors.ndim != 2 or detectors.shape[1] not in (N_FULL_DETECTORS, (N_FULL_DETECTORS + 7) // 8):
        raise ValueError(f'Expected {N_FULL_DETECTORS} detector bits or little-endian packed bytes per shot')
    if detectors.dtype not in (np.bool_, np.uint8):
        raise ValueError('Expected boolean bits or uint8 bytes')
    packed = detectors.shape[1] != N_FULL_DETECTORS
    if packed and detectors.dtype != np.uint8:
        raise ValueError('Packed detectors must have dtype uint8')
    if not packed and detectors.dtype == np.uint8 and np.any(detectors > 1):
        raise ValueError('Unpacked detectors must contain only 0 or 1')
    frame = np.zeros((count, N_LOGICALS), dtype=np.uint8)
    carry = np.zeros((count, disjoint_window_sector_r40_N_CHECKS_PER_TIME), dtype=np.uint8)
    active = np.ones(count, dtype=bool)
    if not count:
        return (frame, active)
    import cupy as cp
    model = C51DisjointWindowModelR40(HERE / 'graph.npz')
    with tempfile.TemporaryDirectory() as build:
        original = {}
        try:
            for name in ('checkserial_bp', 'relay_mem_bp'):
                key = name.upper() + '_SO'
                original[key] = os.environ.get(key)
                lib = Path(build) / (name + '.so')
                subprocess.run(['cc', '-O3', '-ffast-math', '-shared', '-fPIC', '-o', str(lib), str(HERE.parent / 'shared' / (name + '.c')), '-lm'], check=True)
                os.environ[key] = str(lib)
            decoder = signature = None
            for start in BLOCK_STARTS:
                pending = np.flatnonzero(active)
                if not len(pending):
                    break
                block = model.build_block(start)
                rows = block.detector_rows
                if packed:
                    s = detectors[:, rows // 8] >> (rows % 8).astype(np.uint8) & 1
                else:
                    s = detectors[:, rows]
                s = np.ascontiguousarray(s, dtype=np.uint8)
                s[:, :disjoint_window_sector_r40_N_CHECKS_PER_TIME] ^= carry
                key = fingerprint(block)
                if key != signature:
                    del decoder
                    gc.collect()
                    cp.get_default_memory_pool().free_all_blocks()
                    decoder = BlockDecoder(block, cfg['config'])
                    signature = key
                decoder.s = block
                good, pred, _ = decoder.decode(s[pending], first_shot + pending, cpu_tail)
                accepted = pending[good]
                active[pending[~good]] = False
                frame[accepted] ^= pred[good, :N_LOGICALS]
                carry.fill(0)
                if not block.final:
                    carry[accepted] = pred[good, N_LOGICALS:]
        finally:
            for key, value in original.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
    return (frame, active)


from decoders.memory_UQ_306_54_18_40_rounds_window3_p001.cpu_bp import MAX_CORRECTION_WEIGHT


# Resident decoder

def fingerprint(s):
    h = hashlib.sha256()
    for a in [s.h.indptr, s.h.indices, s.update.indptr, s.update.indices, s.priors]:
        h.update(a.tobytes())
    return h.hexdigest()

def data_for(s):
    return dict(h_shape=np.array(s.h.shape), h_indptr=s.h.indptr.astype(np.int32), h_indices=s.h.indices.astype(np.int32), l_shape=np.array(s.update.shape), l_indptr=s.update.indptr.astype(np.int32), l_indices=s.update.indices.astype(np.int32), probs=s.priors)

class BlockDecoder:

    def __init__(self, system, config):
        import cupy as cp
        assert not config.get('continuation', 0), 'Continuation requires quality-gate validation'
        self.s = system
        self.cfg = config
        self.cp = cp
        self.audits = 0
        self.front = DeltaLayered(data_for(system), batch=config['batch'], iterations=config['iterations'], layers=config['layers'], sp_iters=config['sp_iters'], ramp=config['ramp'], alpha=config['alpha'], parallel_warps=config['warps'], half_messages=True, fast_tanh=True)
        self.follow = None
        self.replicas = {}
        self.t2 = None
        self.relay = None
        if config.get('continuation', 0):
            self.follow = DeltaLayered(data_for(system), batch=config['follow_batch'], iterations=config['continuation'], layers=config['layers'], sp_iters=config['sp_iters'], ramp=config['ramp'], alpha=config['alpha'], parallel_warps=config['warps'], half_messages=True, fast_tanh=True, iteration_start=config['iterations'], reset=False)

    def cpu_audit(self, engine, result, syndrome, count=16):
        """Independent sparse integer check of actual correction and carried state."""
        n = min(count, len(syndrome))
        corr = self.cp.asnumpy(engine.post[:, :n] < 0).T.astype(np.uint8)
        exact = np.all((self.s.h @ corr.T).T % 2 == syndrome[:n], axis=1)
        update = (self.s.update @ corr.T).T % 2
        assert np.array_equal(exact, result['converged'][:n])
        assert np.array_equal(update, result['prediction'][:n])
        assert bool(self.cp.isfinite(engine.post).all())
        self.audits += n

    def decode(self, syndrome, gids, tail):
        s = self.s
        cfg = self.cfg
        cp = self.cp
        n = len(syndrome)
        batch = cfg['batch']
        accepted = np.zeros(n, bool)
        updates = np.zeros((n, s.update.shape[0]), np.uint8)
        stats = {}
        started = time.perf_counter()
        front_accepted = follow_accepted = front_quality_rejected = 0
        for begin in range(0, n, batch):
            actual = min(batch, n - begin)
            ss = np.zeros((batch, s.h.shape[0]), np.uint8)
            ss[:actual] = syndrome[begin:begin + actual]
            r = self.front.run(ss)
            if begin == 0:
                self.cpu_audit(self.front, r, ss)
            raw = r['converged'][:actual]
            quality = r['quality_ok'][:actual]
            front_quality_rejected += int((raw & ~quality).sum())
            ok = (raw & quality).copy()
            pred = r['prediction'][:actual].copy()
            front_accepted += int(ok.sum())
            if self.follow is not None:
                remain = np.flatnonzero(~ok)
                for k in range(0, len(remain), cfg['follow_batch']):
                    sub = remain[k:k + cfg['follow_batch']]
                    rr = self.follow.continue_from(self.front, sub)
                    if begin == 0 and k == 0:
                        self.cpu_audit(self.follow, rr, ss[sub])
                    good = rr['converged']
                    ok[sub[good]] = True
                    pred[sub[good]] = rr['prediction'][good]
                    follow_accepted += int(good.sum())
            accepted[begin:begin + actual] = ok
            updates[begin:begin + actual] = pred
        stats['fast'] = {'accepted': front_accepted, 'continuation_accepted': follow_accepted, 'quality_rejected': front_quality_rejected, 'seconds': time.perf_counter() - started}
        remaining = np.flatnonzero(~accepted)
        if len(remaining) and cfg.get('adaptive_relay', True):
            if self.relay is None:
                self.relay = AdaptiveRelay(s, batch=512, iterations=30, layers=16, warps=8, sp_iters=10, legs=9)
            t = time.perf_counter()
            count = 0
            legs = []
            for k in range(0, len(remaining), 512):
                sub = remaining[k:k + 512]
                good, pred, leg_counts = self.relay.run(syndrome[sub], seed=202611160301 + s.start * 1000003 + int(gids[sub[0]]), audit=self.cpu_audit if k == 0 else None)
                updates[sub[good]] = pred[good]
                accepted[sub[good]] = True
                count += int(good.sum())
                legs.append(leg_counts)
            stats['adaptive_relay'] = {'input': len(remaining), 'accepted': count, 'seconds': time.perf_counter() - t, 'leg_counts': [{'leg': j, 'input': sum((b[j]['input'] for b in legs if len(b) > j)), 'accepted': sum((b[j]['accepted'] for b in legs if len(b) > j))} for j in range(9)]}
            remaining = np.flatnonzero(~accepted)
        if len(remaining):
            from decoders.memory_UQ_306_54_18_40_rounds_window3_p001.flooding_bp import FloodingBP
            from decoders.memory_UQ_306_54_18_40_rounds_window3_p001 import flooding_bp as flooding
            enable_64bit_edge_offsets(flooding, enabled=True)
            enable_deterministic_relay_best_copy(flooding, enabled=True)
            for replica, offset in enumerate([97531, 295151]):
                if not len(remaining):
                    break
                key = replica
                if key not in self.replicas:
                    self.replicas[key] = FloodingBP(s.h, np.log((1 - s.priors) / s.priors).astype(np.float32), schedule='layered', n_iters=30, alpha_schedule='ramp', alpha_max=0.99, alpha_tau=4.0, K=128, algorithm='hybrid', hybrid_sp_iters=10, fast_var_resync=True, var_nwy=4, n_legs=9, prior_scales=(1.0, 0.9, 1.1), base_seed=2026080601 + offset + s.start, dc_pad=s.dc_pad, dv_pad=s.dv_pad, verbose=False)
                dec = self.replicas[key]
                t = time.perf_counter()
                count = 0
                for k in range(0, len(remaining), 256):
                    sub = remaining[k:k + 256]
                    ss = np.zeros((256, s.h.shape[0]), np.uint8)
                    ss[:len(sub)] = syndrome[sub]
                    r = dec.run(ss, seed=2026080601 + offset + s.start + int(gids[sub[0]]))
                    corr = r['correction'][:len(sub)]
                    exact = np.all((s.h @ corr.T).T % 2 == syndrome[sub], axis=1) & (np.count_nonzero(corr, axis=1) <= MAX_CORRECTION_WEIGHT)
                    if exact.any():
                        good = sub[exact]
                        updates[good] = (s.update @ corr[exact].T).T % 2
                        accepted[good] = True
                        count += len(good)
                stats['replica_' + str(replica + 1)] = {'input': len(remaining), 'accepted': count, 'seconds': time.perf_counter() - t}
                remaining = np.flatnonzero(~accepted)
        if len(remaining):
            t = time.perf_counter()
            if self.t2 is None:
                phase = QuorumPhase('W3_disjoint_q3', [(1.0, 0.0)], num_sets=12, leg_max_iter=40, gamma0=0.1, gamma0_iters=40, gamma_center=0.21, gamma_width=0.4, alpha=1.0, alpha_const=True, tau=5.0, quorum=3)
                self.t2 = LayeredQuorumBP(s.h, np.log((1 - s.priors) / s.priors).astype(np.float32), obs_matrix=s.update, K=64, phase=phase, batch_size=128, num_slots=1, prebuild_bundles=False, n_warps=8, dc_pad=s.dc_pad, dv_pad=s.dv_pad)
            count = 0
            for k in range(0, len(remaining), 256):
                sub = remaining[k:k + 256]
                ss = np.zeros((256, s.h.shape[0]), np.uint8)
                ss[:len(sub)] = syndrome[sub]
                r = self.t2.run(ss, run_phase2=True)
                corr = r['correction'][:len(sub)]
                exact = np.all((s.h @ corr.T).T % 2 == syndrome[sub], axis=1) & np.asarray(r['converged'][:len(sub)], bool) & (np.count_nonzero(corr, axis=1) <= MAX_CORRECTION_WEIGHT)
                if exact.any():
                    good = sub[exact]
                    updates[good] = (s.update @ corr[exact].T).T % 2
                    accepted[good] = True
                    count += len(good)
            stats['T2'] = {'input': len(remaining), 'accepted': count, 'seconds': time.perf_counter() - t}
            remaining = np.flatnonzero(~accepted)
        if len(remaining):
            t = time.perf_counter()
            good, pred, tail_stats = tail(s, syndrome[remaining], gids[remaining])
            accepted[remaining[good]] = True
            updates[remaining[good]] = pred[good]
            stats['CPU_T3'] = {'input': len(remaining), 'accepted': int(good.sum()), 'wait_seconds': time.perf_counter() - t, **tail_stats}
        stats['input'] = n
        stats['accepted'] = int(accepted.sum())
        stats['unresolved'] = int((~accepted).sum())
        stats['seconds'] = time.perf_counter() - started
        return (accepted, updates, stats)


# Api

def predict(model_dir, detectors, first_shot=0):
    return decode(detectors, first_shot)
