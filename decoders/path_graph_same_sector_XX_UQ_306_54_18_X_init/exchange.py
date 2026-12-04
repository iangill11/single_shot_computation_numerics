"""Quorum agreement and exchange review of deferred X-basis records."""
from __future__ import annotations

from decoders.path_graph_same_sector_XX_UQ_306_54_18_X_init.decoder import load_sparse
from decoders.path_graph_single_Y_UQ_306_54_18_Z_init.layered_relay import RelayPhase
from functools import lru_cache
from decoders.path_graph_same_sector_XX_UQ_306_54_18_X_init.ordered_relay import OrderedRelay
from pathlib import Path
import cupyx.scipy.sparse as cusp
import numpy as np
import time, gc, json, cupy as cp




OLD_INIT = 'for(int j=lane;j<n;j+=32)llr[j]=prior[j];'

NEW_INIT = 'for(int j=lane;j<n;j+=32)llr[j]=prior[(long long)b*n+j];'



ANCHOR = '      float values[17]; float localmin=1e30f;unsigned signs=0;'



packet_checkserial_warp_challenger_KERNEL = """
__device__ __forceinline__ unsigned wxor(unsigned x) {
  for(int d=16;d;d>>=1)x^=__shfl_xor_sync(0xffffffff,x,d); return x;
}
__device__ __forceinline__ float wmin(float x) {
  for(int d=16;d;d>>=1)x=fminf(x,__shfl_xor_sync(0xffffffff,x,d));return x;
}
__device__ __forceinline__ int wmini(int x) {
  for(int d=16;d;d>>=1)x=min(x,__shfl_xor_sync(0xffffffff,x,d));return x;
}
extern "C" __global__ void checkserial_challenge(
 const int* ptr,const int* indices,const int* orders,const float* alpha,
 const unsigned char* syndrome,const float* prior,float* posterior,float* messages,
 unsigned char* correction,int* iterations,int* converged,int* residual,
 const int n,const int m,const int edges,const int shots,const int cap_iters) {
  const int b=blockIdx.x,lane=threadIdx.x; if(b>=shots)return;
  float* llr=posterior+(long long)b*n;
  float* c2v=messages+(long long)b*edges;
  for(int j=lane;j<n;j+=32)llr[j]=prior[j];
  for(int e=lane;e<edges;e+=32)c2v[e]=0.f;
  __syncwarp();
  int last_unsat=-1,used=cap_iters,conv=0,last_res=m;
  for(int it=0;it<cap_iters;it++) {
    for(int ci=0;ci<m;ci++) {
      const int row=orders[it*m+ci],start=ptr[row],degree=ptr[row+1]-start;
      if(degree==0)continue;
      float values[17]; float localmin=1e30f;unsigned signs=0;
      for(int slot=0,k=lane;k<degree;k+=32,slot++) {
        float vv=__fsub_rn(llr[indices[start+k]],c2v[start+k]);values[slot]=vv;
        signs^=__float_as_uint(vv)&0x80000000u;
        localmin=fminf(localmin,fabsf(vv));
      }
      float min1=wmin(localmin);
      // CPU two-stream merge chooses lowest even-index minimum before odd.
      int key=0x7fffffff;
      for(int slot=0,k=lane;k<degree;k+=32,slot++)
        if(fabsf(values[slot])==min1)key=min(key,(k&1)*1024+k);
      key=wmini(key);int argmin=(min1>=1e30f || key==0x7fffffff)?0:key%1024;
      float min2=1e30f;
      for(int slot=0,k=lane;k<degree;k+=32,slot++)if(k!=argmin)min2=fminf(min2,fabsf(values[slot]));
      min2=wmin(min2);
      unsigned sign=wxor(signs)^((unsigned)syndrome[(long long)b*m+row]<<31);
      float a=alpha[it],v1=__fmul_rn(min1,a),v2=__fmul_rn(min2,a);
      for(int slot=0,k=lane;k<degree;k+=32,slot++) {
        float vv=values[slot];unsigned sb=sign^(__float_as_uint(vv)&0x80000000u);
        float oldmessage=__uint_as_float(__float_as_uint(v1)^sb);
        float value=__fadd_rn(vv,oldmessage),newmessage=oldmessage;
        if(k==argmin) {
          newmessage=__uint_as_float(__float_as_uint(v2)^sb);
          value=__fadd_rn(__fsub_rn(value,oldmessage),newmessage);
        }
        llr[indices[start+k]]=value;c2v[start+k]=newmessage;
      }
      __syncwarp();
    }
    int unsat=0;
    // Match CPU cached failed check, then original-row-order early exit.
    for(int scan=-1;scan<m;scan++) {
      int row=scan<0?last_unsat:scan;if(row<0)continue;
      unsigned parity=0;
      for(int e=ptr[row]+lane;e<ptr[row+1];e+=32)parity^=__float_as_uint(llr[indices[e]])>>31;
      parity=wxor(parity);
      if(parity!=syndrome[(long long)b*m+row]) {unsat=1;last_unsat=row;break;}
    }
    if(!unsat) {conv=1;used=it+1;last_res=0;break;}
    last_res=1;
  }
  if(!conv) {
    last_res=0;
    for(int row=0;row<m;row++) {
      unsigned parity=0;
      for(int e=ptr[row]+lane;e<ptr[row+1];e+=32)parity^=(llr[indices[e]]<0.f);
      if(wxor(parity)!=syndrome[(long long)b*m+row])last_res++;
    }
  }
  for(int j=lane;j<n;j+=32)correction[(long long)b*n+j]=(llr[j]<0.f);
  if(lane==0) {iterations[b]=used;converged[b]=conv;residual[b]=last_res;}
}
"""



LARGE_ROW = """
      if(degree>544) {
        float min1=1e30f; unsigned signs=0;
        for(int k=lane;k<degree;k+=32) {
          float vv=__fsub_rn(llr[indices[start+k]],c2v[start+k]);
          min1=fminf(min1,fabsf(vv));
          signs^=__float_as_uint(vv)&0x80000000u;
        }
        min1=wmin(min1);
        int key=0x7fffffff;
        for(int k=lane;k<degree;k+=32) {
          float vv=__fsub_rn(llr[indices[start+k]],c2v[start+k]);
          if(fabsf(vv)==min1)key=min(key,(k&1)*4096+k);
        }
        key=wmini(key);
        int argmin=(min1>=1e30f || key==0x7fffffff)?0:key%4096;
        float min2=1e30f;
        for(int k=lane;k<degree;k+=32)if(k!=argmin) {
          float vv=__fsub_rn(llr[indices[start+k]],c2v[start+k]);
          min2=fminf(min2,fabsf(vv));
        }
        min2=wmin(min2);
        unsigned sign=wxor(signs)^((unsigned)syndrome[(long long)b*m+row]<<31);
        float a=alpha[it],v1=__fmul_rn(min1,a),v2=__fmul_rn(min2,a);
        for(int k=lane;k<degree;k+=32) {
          float vv=__fsub_rn(llr[indices[start+k]],c2v[start+k]);
          unsigned sb=sign^(__float_as_uint(vv)&0x80000000u);
          float oldmessage=__uint_as_float(__float_as_uint(v1)^sb);
          float value=__fadd_rn(vv,oldmessage),newmessage=oldmessage;
          if(k==argmin) {
            newmessage=__uint_as_float(__float_as_uint(v2)^sb);
            value=__fadd_rn(__fsub_rn(value,oldmessage),newmessage);
          }
          llr[indices[start+k]]=value;c2v[start+k]=newmessage;
        }
        __syncwarp();continue;
      }
"""

packet_checkserial_wide_rows_KERNEL = packet_checkserial_warp_challenger_KERNEL.replace(ANCHOR, LARGE_ROW + ANCHOR)



packet_checkserial_batched_prior_wide_rows_KERNEL = packet_checkserial_wide_rows_KERNEL.replace(OLD_INIT, NEW_INIT).replace('(k&1)*4096+k', '(k&1)*8192+k').replace('key%4096', 'key%8192')

class GpuBatchedPriorWideCheckserial:
    """Run ordinary layered min-sum with a separate prior for every shot."""

    def __init__(self, checks, max_iterations=200, alpha_max=0.85, check_seed=9902):
        import cupy as cp
        self.cp = cp
        h = checks.tocsr().astype(np.uint8)
        h.sort_indices()
        assert h.shape[1] < 2 ** 31 and h.nnz < 2 ** 31
        assert int(np.diff(h.indptr).max(initial=0)) <= 8192
        assert np.all(h.data == 1)
        assert isinstance(max_iterations, int) and 1 <= max_iterations <= 200
        for row in range(h.shape[0]):
            indices = h.indices[h.indptr[row]:h.indptr[row + 1]]
            assert len(np.unique(indices)) == len(indices)
        self.n, self.m, self.edges = (h.shape[1], h.shape[0], h.nnz)
        self.max_iterations = max_iterations
        self.ptr = cp.asarray(h.indptr, dtype=cp.int32)
        self.indices = cp.asarray(h.indices, dtype=cp.int32)
        self.orders = cp.asarray(row_orders(self.m, max_iterations, check_seed))
        self.alpha = cp.asarray(np.asarray([alpha_max * (1.0 - np.exp(-(iteration + 1) / 5.0)) for iteration in range(max_iterations)], np.float32))
        self.kernel = cp.RawKernel(packet_checkserial_batched_prior_wide_rows_KERNEL, 'checkserial_challenge', options=('--std=c++11', '--fmad=false'))
        self.kernel.compile()
        tune_solver(self, False, 128)

    def allocate_workspace(self, batch):
        cp = self.cp
        assert isinstance(batch, int) and batch > 0
        return {'posterior': cp.empty((batch, self.n), cp.float32), 'messages': cp.empty((batch, self.edges), cp.float32), 'correction': cp.empty((batch, self.n), cp.uint8), 'iterations': cp.empty(batch, cp.int32), 'converged': cp.empty(batch, cp.int32), 'residual': cp.empty(batch, cp.int32)}

    def run(self, syndrome, prior, *, cap, workspace):
        """Launch without allocation or synchronization on resident inputs."""
        cp = self.cp
        assert syndrome.dtype == cp.uint8 and syndrome.ndim == 2
        batch = int(syndrome.shape[0])
        assert batch > 0 and syndrome.shape == (batch, self.m)
        assert syndrome.flags.c_contiguous
        assert prior.dtype == cp.float32 and prior.shape == (batch, self.n)
        assert prior.flags.c_contiguous
        assert isinstance(cap, int) and 1 <= cap <= self.max_iterations
        shapes = {'posterior': ((batch, self.n), cp.float32), 'messages': ((batch, self.edges), cp.float32), 'correction': ((batch, self.n), cp.uint8), 'iterations': ((batch,), cp.int32), 'converged': ((batch,), cp.int32), 'residual': ((batch,), cp.int32)}
        for name, (shape, dtype) in shapes.items():
            value = workspace[name]
            assert value.shape == shape and value.dtype == dtype
            assert value.flags.c_contiguous
        self.kernel((batch,), (32,), (self.ptr, self.indices, self.orders, self.alpha, syndrome, prior, workspace['posterior'], workspace['messages'], workspace['correction'], workspace['iterations'], workspace['converged'], workspace['residual'], np.int32(self.n), np.int32(self.m), np.int32(self.edges), np.int32(batch), np.int32(cap)))
        return {name: workspace[name] for name in ('correction', 'posterior', 'iterations', 'converged', 'residual')}



def row_orders(n_checks, iterations=40, seed=9902):
    rng = seed or 42
    order = list(range(n_checks))
    result = []
    for _ in range(iterations):
        for i in range(n_checks - 1, 0, -1):
            rng ^= rng << 13 & 4294967295
            rng ^= rng >> 17
            rng ^= rng << 5 & 4294967295
            rng &= 4294967295
            j = rng % (i + 1)
            order[i], order[j] = (order[j], order[i])
        result.append(order.copy())
    return np.asarray(result, np.int32)


# Exchange

COMPACT_CONFIGS = (10, 52, 55, 19, 74, 84)

CLOSURE_CONFIGS = (66, 31, 18)

MAX_BASIS_RESIDUAL = 4

AMBIGUOUS_THIRD_Z = 1.5

TAIL_QUANTILE = 0.95

WINDOW_CONFIG = 32

WINDOW_VARIANT = 26

def all_configs():
    rows = []
    for presentation in ('degree', 'random17', 'random9973'):
        for alpha in (0.55, 0.7, 0.85, 0.97):
            for sigma in (0.0, 0.08, 0.16, 0.28, 0.42):
                rows.append((presentation, alpha, sigma, 60))
    for presentation in ('degree', 'random17', 'random9973'):
        for alpha in (0.65, 0.85, 0.99):
            for sigma in (0.0, 0.18, 0.35):
                rows.append((presentation, alpha, sigma, 160))
    return rows

def load_models(path, sp, np):
    saved = np.load(path, allow_pickle=False)
    result = {}
    for bit in range(9):
        prefix = f'b{bit}_'
        checks = sp.csr_matrix((saved[prefix + 'h_data'], saved[prefix + 'h_indices'], saved[prefix + 'h_indptr']), shape=tuple(map(int, saved[prefix + 'h_shape'])), dtype=np.uint8)
        result[bit] = {'columns': saved[prefix + 'columns'].astype(np.int64), 'weights': saved[prefix + 'weights'].astype(np.float64), 'checks': checks, 'target': saved[prefix + 'target'].astype(np.uint8), 'rows': {name: saved[prefix + 'basis_' + name].astype(np.int64) for name in ('degree', 'random17', 'random9973')}}
    saved.close()
    return result

def review(h, logicals, probabilities, gids, packed, raw_accepted, prediction, single_model_path, window_model_path, bin_model_path, *, x_cal):
    """Compute a review decision from detector inputs."""
    import time
    import cupy as cp
    import numpy as np
    import scipy.sparse as sp
    started = time.perf_counter()
    gids = np.asarray(gids, np.int64)
    packed = np.asarray(packed, np.uint8)
    raw_accepted = np.asarray(raw_accepted, bool)
    prediction = np.asarray(prediction, np.uint8)
    assert len(gids) == len(packed) == len(raw_accepted) == len(prediction)
    assert np.all(gids[1:] > gids[:-1]) if len(gids) > 1 else True
    assert packed.shape[1] == (h.shape[1] + 7) // 8
    compact = load_models(single_model_path, sp, np)
    window = load_models(window_model_path, sp, np)
    with np.load(bin_model_path, allow_pickle=False) as saved:
        bin_columns = saved['columns'].copy()
        bin_ptr = saved['indptr'].copy()
        bin_weights = saved['weights'].copy()
    assert len(bin_ptr) == 10
    local_cost = np.zeros((len(gids), 9), np.float64)
    routing_started = time.perf_counter()
    for start in range(0, len(gids), 512):
        stop = min(start + 512, len(gids))
        corrections = np.unpackbits(packed[start:stop], axis=1, count=h.shape[1], bitorder='little')
        local_cost[start:stop] = np.column_stack([corrections[:, bin_columns[bin_ptr[bit]:bin_ptr[bit + 1]]] @ bin_weights[bin_ptr[bit]:bin_ptr[bit + 1]] for bit in range(9)])
    means = np.asarray(x_cal['window_mean'])
    standard_deviation = np.asarray(x_cal['window_standard_deviation'])
    z = (local_cost - means[None, :]) / standard_deviation[None, :]
    quantized = np.rint(z / 1e-08).astype(np.int64)
    order = np.argsort(-quantized, axis=1, kind='stable')[:, :3]
    top_bits = order.astype(np.int8)
    top_z = np.take_along_axis(z, order, axis=1)
    routed_score = np.take_along_axis(quantized, order[:, :1], axis=1)[:, 0]
    ambiguous = raw_accepted & (top_z[:, 2] >= AMBIGUOUS_THIRD_Z)
    tail_cutoff = int(x_cal['tail_cutoff_quantized'])
    tail = raw_accepted & (routed_score >= tail_cutoff)
    routing_seconds = time.perf_counter() - routing_started
    configs = all_configs()
    veto = np.zeros(len(gids), bool)
    stage = np.zeros(len(gids), np.uint8)
    witness_bit = np.full(len(gids), -1, np.int8)
    witness_first_config = np.full(len(gids), -1, np.int16)
    witness_config = np.full(len(gids), -1, np.int16)
    witness_delta = np.full(len(gids), np.nan, np.float64)
    witness_weight = np.full(len(gids), -1, np.int32)
    compact_shot_calls = 0
    closure_shot_calls = 0
    window_shot_calls = 0
    near_first_words = 0

    def review_group(model, bit, positions, config_index, variant, stage_code, check_seed, closure_decoders=None):
        nonlocal compact_shot_calls, closure_shot_calls
        nonlocal window_shot_calls, near_first_words
        if not len(positions):
            return
        presentation, alpha, sigma, cap = configs[config_index]
        rows = model['rows'][presentation]
        decoder = GpuBatchedPriorWideCheckserial(model['checks'][rows], max_iterations=cap, alpha_max=alpha, check_seed=check_seed)
        target_row = model['target'][rows]
        columns = model['columns']
        local_weights = model['weights']
        batch_cap = 1024 if stage_code == 1 else 256
        for offset in range(0, len(positions), batch_cap):
            ids = positions[offset:offset + batch_cap]
            ids = ids[~veto[ids]]
            if not len(ids):
                continue
            anchors = np.unpackbits(packed[ids], axis=1, count=h.shape[1], bitorder='little')[:, columns].astype(np.uint8)
            signed = local_weights[None, :] * (1.0 - 2.0 * anchors.astype(np.float64))
            if sigma:
                noise = np.empty_like(signed)
                for local, gid in enumerate(gids[ids]):
                    seed = 2026090901 + 104729 * int(gid) + 1009 * config_index + (53 * bit if stage_code == 1 else 65537 * variant)
                    noise[local] = np.exp(sigma * np.random.default_rng(seed).standard_normal(len(columns)))
                prior = np.ascontiguousarray(signed * noise, np.float32)
            else:
                prior = np.ascontiguousarray(signed, np.float32)
            target_gpu = cp.asarray(np.ascontiguousarray(np.repeat(target_row[None, :], len(ids), axis=0), np.uint8))
            result = decoder.run(target_gpu, cp.asarray(prior), cap=cap, workspace=decoder.allocate_workspace(len(ids)))
            loop_gpu = result['correction']
            delta_gpu = cp.sum(loop_gpu * cp.asarray(signed), axis=1, dtype=cp.float64)
            converged_gpu = result['converged'].astype(cp.bool_)
            candidate = cp.asnumpy(converged_gpu & (delta_gpu < -1e-09))
            compact_shot_calls += len(ids) if stage_code == 1 else 0
            window_shot_calls += len(ids) if stage_code == 2 else 0
            residual_gpu = result['residual']
            if stage_code == 1 and closure_decoders is not None:
                near = cp.asnumpy(~converged_gpu & (delta_gpu < -1e-09) & (residual_gpu > 0) & (residual_gpu <= MAX_BASIS_RESIDUAL))
            else:
                near = np.zeros(len(ids), bool)
            if np.any(candidate):
                loops = cp.asnumpy(loop_gpu[candidate])
                deltas = cp.asnumpy(delta_gpu[candidate])
                candidate_ids = ids[candidate]
                full = np.asarray(model['checks'] @ loops.astype(np.int32).T).T.astype(np.uint8) & 1
                exact = np.all(full == model['target'][None, :], axis=1)
                for local, index in enumerate(candidate_ids):
                    if not exact[local]:
                        continue
                    loop = np.zeros(h.shape[1], np.uint8)
                    loop[columns] = loops[local]
                    assert not np.any(np.asarray(h @ loop.astype(np.int32)).ravel().astype(np.uint8) & 1)
                    change = np.asarray(logicals @ loop.astype(np.int32)).ravel().astype(np.uint8) & 1
                    expected = np.zeros(logicals.shape[0], np.uint8)
                    expected[bit] = 1
                    assert np.array_equal(change, expected)
                    veto[index] = True
                    stage[index] = stage_code
                    witness_bit[index] = bit
                    witness_config[index] = config_index
                    witness_delta[index] = deltas[local]
                    witness_weight[index] = int(loops[local].sum())
            if not np.any(near):
                continue
            first_words = cp.asnumpy(loop_gpu[near])
            near_ids = ids[near]
            near_signed = signed[near]
            near_first_words += len(near_ids)
            replay = np.asarray(model['checks'] @ first_words.astype(np.int32).T).T.astype(np.uint8) & 1
            residual = replay ^ model['target'][None, :]
            incremental = near_signed * (1.0 - 2.0 * first_words.astype(np.float64))
            for closure_config, values in closure_decoders.items():
                closure_rows, closure_decoder, closure_sigma, closure_cap = values
                active = np.flatnonzero(~veto[near_ids])
                if not len(active):
                    break
                repair_prior = incremental[active].copy()
                if closure_sigma:
                    for j, near_local in enumerate(active):
                        gid = gids[near_ids[near_local]]
                        seed = 2026091701 + 104729 * int(gid) + 1009 * closure_config + 65537 * config_index + 53 * bit
                        repair_prior[j] *= np.exp(closure_sigma * np.random.default_rng(seed).standard_normal(len(columns)))
                closure_result = closure_decoder.run(cp.asarray(np.ascontiguousarray(residual[active][:, closure_rows], np.uint8)), cp.asarray(np.ascontiguousarray(repair_prior, np.float32)), cap=closure_cap, workspace=closure_decoder.allocate_workspace(len(active)))
                closure_shot_calls += len(active)
                closed = cp.asnumpy(closure_result['converged']).astype(bool)
                if not np.any(closed):
                    continue
                repairs = cp.asnumpy(closure_result['correction'])[closed]
                closed_active = active[closed]
                finals = first_words[closed_active] ^ repairs
                full = np.asarray(model['checks'] @ finals.astype(np.int32).T).T.astype(np.uint8) & 1
                exact = np.all(full == model['target'][None, :], axis=1)
                deltas = np.sum(near_signed[closed_active] * finals, axis=1)
                for local, near_local in enumerate(closed_active):
                    if not exact[local] or deltas[local] >= -1e-09:
                        continue
                    index = near_ids[near_local]
                    loop = np.zeros(h.shape[1], np.uint8)
                    loop[columns] = finals[local]
                    assert not np.any(np.asarray(h @ loop.astype(np.int32)).ravel().astype(np.uint8) & 1)
                    change = np.asarray(logicals @ loop.astype(np.int32)).ravel().astype(np.uint8) & 1
                    expected = np.zeros(logicals.shape[0], np.uint8)
                    expected[bit] = 1
                    assert np.array_equal(change, expected)
                    veto[index] = True
                    stage[index] = 3
                    witness_bit[index] = bit
                    witness_first_config[index] = config_index
                    witness_config[index] = closure_config
                    witness_delta[index] = deltas[local]
                    witness_weight[index] = int(finals[local].sum())
    compact_started = time.perf_counter()
    for bit in range(9):
        selected = raw_accepted & ((top_bits[:, 0] == bit) | ambiguous & ((top_bits[:, 1] == bit) | (top_bits[:, 2] == bit)))
        positions = np.flatnonzero(selected)
        closure_decoders = {}
        for closure_config in CLOSURE_CONFIGS:
            presentation, alpha, sigma, cap = configs[closure_config]
            rows = compact[bit]['rows'][presentation]
            decoder = GpuBatchedPriorWideCheckserial(compact[bit]['checks'][rows], max_iterations=cap, alpha_max=alpha, check_seed=20260917 + 7919 * closure_config + 104729 * bit)
            closure_decoders[closure_config] = (rows, decoder, sigma, cap)
        for config_index in COMPACT_CONFIGS:
            review_group(compact[bit], bit, positions, config_index, 0, 1, 20260909 + 7919 * config_index + 104729 * bit, closure_decoders)
        del closure_decoders
    cp.cuda.Stream.null.synchronize()
    compact_seconds = time.perf_counter() - compact_started
    window_started = time.perf_counter()
    for bit in range(9):
        positions = np.flatnonzero(tail & (top_bits[:, 0] == bit))
        review_group(window[bit], bit, positions, WINDOW_CONFIG, WINDOW_VARIANT, 2, 20260909 + 7919 * WINDOW_CONFIG)
    cp.cuda.Stream.null.synchronize()
    window_seconds = time.perf_counter() - window_started
    final_accepted = raw_accepted & ~veto
    return {'accepted': final_accepted, 'veto': veto, 'stage': stage, 'top_bits': top_bits, 'top_z': top_z, 'routed_score': routed_score, 'witness_bit': witness_bit, 'witness_first_config': witness_first_config, 'witness_config': witness_config, 'witness_delta': witness_delta, 'witness_weight': witness_weight, 'routing': {'window_mean': means.tolist(), 'window_standard_deviation': standard_deviation.tolist(), 'quantum': 1e-08, 'tail_quantile': TAIL_QUANTILE, 'tail_cutoff_quantized': tail_cutoff, 'raw_accepted': int(raw_accepted.sum()), 'ambiguous': int(ambiguous.sum()), 'window_tail': int(tail.sum())}, 'stats': {'compact_veto': int(np.count_nonzero(stage == 1)), 'window_veto': int(np.count_nonzero(stage == 2)), 'residual_closure_veto': int(np.count_nonzero(stage == 3)), 'compact_shot_calls': compact_shot_calls, 'closure_shot_calls': closure_shot_calls, 'window_shot_calls': window_shot_calls, 'near_first_words': near_first_words, 'routing_seconds': routing_seconds, 'compact_seconds': compact_seconds, 'window_seconds': window_seconds, 'elapsed_seconds': time.perf_counter() - started}}


# Tune

@lru_cache(None)
def kernel(masked):
    import cupy as cp
    src = Path(__file__).with_name('local_review.cu').read_text()
    k = cp.RawKernel(src, 'review_bp', options=('--std=c++11', '--fmad=false', f'-DMASKED={int(masked)}'))
    k.compile()
    max_shared = cp.cuda.runtime.getDeviceProperties(0)['sharedMemPerBlockOptin']
    k.max_dynamic_shared_size_bytes = max_shared - k.shared_size_bytes
    return k

def tune_solver(solver, masked, threads):
    """Configure the kernel launch dimensions."""
    shared = (solver.n + int(np.diff(solver.ptr.get()).max(initial=0))) * 4
    k = kernel(masked)
    if shared > k.max_dynamic_shared_size_bytes:
        return

    def launch(grid, block, args):
        k(grid, (threads,), args, shared_mem=shared)
    solver.kernel = launch


# Choice

def _select_min_already_agreeing(result):
    """Choose the cheapest agreeing correction for each accepted logical word."""
    import numpy as np
    accepted = np.asarray(result['accepted'], bool)
    q2 = np.asarray(result['q2_accepted'], bool)
    packed = np.asarray(result['correction_packed'], np.uint8).copy()
    cost = np.asarray(result['cost'], np.float64).copy()
    selected_stage = np.full(len(accepted), -1, np.int8)
    saved = result['saved']
    assert len(saved) in (2, 5)
    q2_rows = np.flatnonzero(q2)
    if q2_rows.size:
        a_cost = np.asarray(saved[0]['channel_cost'], np.float64)[q2_rows]
        c_cost = np.asarray(saved[1]['channel_cost'], np.float64)[q2_rows]
        use_c_local = c_cost < a_cost
        use_c = q2_rows[use_c_local]
        if use_c.size:
            packed[use_c] = np.asarray(saved[1]['correction_packed'], np.uint8)[use_c]
            cost[use_c] = c_cost[use_c_local]
        selected_stage[q2_rows] = use_c_local.astype(np.int8)
    fallback = np.flatnonzero(~q2)
    if fallback.size:
        assert len(saved) == 5
        q3_local = np.flatnonzero(accepted[fallback])
        q3_rows = fallback[q3_local]
        if q3_rows.size:
            q3_cost = np.column_stack([np.asarray(saved[index]['channel_cost'], np.float64)[q3_local] for index in (2, 3, 4)])
            choice = np.argmin(q3_cost, axis=1)
            for stage_choice, saved_index in enumerate((2, 3, 4)):
                local_mask = choice == stage_choice
                rows_for_stage = q3_rows[local_mask]
                if rows_for_stage.size:
                    packed[rows_for_stage] = np.asarray(saved[saved_index]['correction_packed'], np.uint8)[q3_local[local_mask]]
                    cost[rows_for_stage] = q3_cost[local_mask, stage_choice]
            selected_stage[q3_rows] = (2 + choice).astype(np.int8)
    result = dict(result)
    result['correction_packed'] = packed
    result['cost'] = cost
    result['selected_stage'] = selected_stage
    return result


# Quorum

def decode(runtime, syndrome, gids):
    import time, numpy as np, cupy as cp
    runtime.update(syndrome=syndrome, gids=gids)
    n = len(gids)
    indices = np.arange(n)
    started = time.perf_counter()
    saved = []
    stats = []
    if not n:
        return dict(accepted=np.zeros(0, bool), prediction=np.zeros((0, runtime['l'].shape[0]), np.uint8), correction_packed=np.zeros((0, (runtime['h'].shape[1] + 7) // 8), np.uint8), cost=np.zeros(0), q2_accepted=np.zeros(0, bool), seconds=0.0, saved=[])
    a = runtime['stage']('candidate', 'A', 2, indices)
    c = runtime['stage']('candidate', 'C', 2, indices)
    stats.extend([a[3], c[3]])
    saved.extend([a[4], c[4]])
    accepted = a[0] & c[0] & cp.all(a[1] == c[1], axis=1)
    q2 = accepted.copy()
    prediction = a[1].copy()
    correction = a[2]
    del c
    fallback = cp.flatnonzero(~accepted)
    host = fallback.get()
    if len(host):
        aa = runtime['stage']('candidate', 'A', 3, indices[host])
        bb = runtime['stage']('candidate', 'B', 3, indices[host])
        cc = runtime['stage']('candidate', 'C', 3, indices[host])
        stats.extend([aa[3], bb[3], cc[3]])
        saved.extend([aa[4], bb[4], cc[4]])
        accepted[fallback] = aa[0] & bb[0] & cc[0] & cp.all(aa[1] == bb[1], axis=1) & cp.all(aa[1] == cc[1], axis=1)
        prediction[fallback] = aa[1]
        correction[:, fallback] = aa[2]
        del aa, bb, cc
    packed = runtime['gpu_pack'](correction).get()
    cost = runtime['gpu_cost'](correction, n).get()
    return dict(accepted=accepted.get(), prediction=prediction.get(), correction_packed=packed, cost=cost, q2_accepted=q2.get(), seconds=time.perf_counter() - started, saved=saved, stages=stats)


# Entry

def quorum(model, syndrome, gids):
    h, l, p = load_sparse(model / 'graph.npz')
    weights = np.log((1 - p) / p)
    channel = weights.astype(np.float32)
    hg = cusp.csr_matrix(h.astype(np.float32))
    lg = cusp.csr_matrix(l.astype(np.float32))
    weight_gpu = cp.asarray(weights)
    cost_kernel = cp.RawKernel("""
    extern "C" __global__ void channel_cost(const unsigned char* bits,
        const double* weight, double* out, const int n, const int B, const int count) {
        const int x=threadIdx.x, lane=threadIdx.y, b=blockIdx.x*32+x;
        __shared__ double sums[4][32];
        double value=0.;
        if (b<count) for(int j=lane;j<n;j+=4)
            if(bits[(long long)j*B+b]) value+=weight[j];
        sums[lane][x]=value; __syncthreads();
        if(lane==0 && b<count) out[b]=((sums[0][x]+sums[1][x])+sums[2][x])+sums[3][x];
    }""", 'channel_cost', options=('--std=c++11',))

    def gpu_cost(bits, count):
        assert bits.dtype == cp.uint8 and bits.flags.c_contiguous
        result = cp.empty(count, cp.float64)
        cost_kernel(((count + 31) // 32,), (32, 4), (bits, weight_gpu, result, np.int32(h.shape[1]), np.int32(bits.shape[1]), np.int32(count)))
        return result
    pack_kernel = cp.RawKernel("""
    extern "C" __global__ void pack_correction(const unsigned char* bits,
        unsigned char* out, int n, int stride, int count, int bytes_per_shot) {
        long long idx=(long long)blockIdx.x*blockDim.x+threadIdx.x;
        if(idx >= (long long)count*bytes_per_shot) return;
        int b=idx/bytes_per_shot, byte=idx%bytes_per_shot;
        unsigned char packed=0;
        for(int k=0;k<8;k++) {
            int j=byte*8+k;
            if(j<n && bits[(long long)j*stride+b]) packed |= (1u<<k);
        }
        out[idx]=packed;
    }""", 'pack_correction', options=('--std=c++11',))

    def gpu_pack(bits):
        n, count = bits.shape
        assert bits.dtype == cp.uint8 and (count == 1 or bits.strides[1] == 1)
        byte_count = (n + 7) // 8
        packed = cp.empty((count, byte_count), cp.uint8)
        pack_kernel(((count * byte_count + 255) // 256,), (256,), (bits, packed, np.int32(n), np.int32(bits.strides[0]), np.int32(count), np.int32(byte_count)))
        return packed
    identity = np.arange(h.shape[0])
    orders = {'A': identity, 'B': np.argsort(np.diff(h.indptr), kind='stable'), 'C': identity[::-1]}
    seeds = {'A': 12345, 'B': 456789, 'C': 8675309}
    policy = dict(num_sets=40, leg_max_iter=60, gamma0=0.1, gamma0_iters=80, gamma_center=0.21, gamma_width=0.9, alpha=1.0, alpha_const=True, tau=5.0)
    policy.update(alpha=0.95, alpha_const=False, tau=5.0)
    cache = {}
    runs = []
    first = {}

    def stage(arm, label, quorum, indices):
        order = orders[label]
        k = 16 if quorum == 2 else 32
        capacity = 2048 if quorum == 2 or label == 'A' else 512
        key = (quorum, label)
        if key not in cache:
            matrix = h[order].tocsr()
            phase = RelayPhase('layered_relay', [(1.0, 0.0)], quorum=quorum, **policy)
            cache[key] = OrderedRelay(matrix, channel, obs_matrix=l, K=k, phase=phase, batch_size=capacity, num_slots=1, prebuild_bundles=False, dc_pad=int(np.diff(matrix.indptr).max()), dv_pad=int(np.diff(matrix.tocsc().indptr).max()), base_seed=seeds[label])
        cp.cuda.Stream.null.synchronize()
        started = time.monotonic()
        result = cache[key].run_decisions(syndrome[indices][:, order], run_phase2=True)
        cp.cuda.Stream.null.synchronize()
        del cache[key]
        gc.collect()
        cp.get_default_memory_pool().free_all_blocks()
        seconds = time.monotonic() - started
        verify = time.monotonic()
        correction = cp.ascontiguousarray(cp.asarray(result['correction'], dtype=cp.uint8).T)
        count = len(indices)
        verify_batch = 512
        residual = cp.empty(count, dtype=cp.int64)
        prediction = cp.empty((count, l.shape[0]), dtype=cp.uint8)
        cost = cp.empty(count, dtype=cp.float64)
        packed = cp.empty((count, (h.shape[1] + 7) // 8), dtype=cp.uint8)
        target = np.asarray(syndrome[indices], dtype=np.uint8)
        for lo in range(0, count, verify_batch):
            hi = min(count, lo + verify_batch)
            block = cp.ascontiguousarray(correction[:, lo:hi])
            block_f = block.astype(cp.float32)
            residual[lo:hi] = cp.count_nonzero(((hg @ block_f).astype(cp.uint8) & 1).T != cp.asarray(target[lo:hi]), axis=1)
            prediction[lo:hi] = ((lg @ block_f).astype(cp.uint8) & 1).T
            cost[lo:hi] = gpu_cost(block, hi - lo)
            packed[lo:hi] = gpu_pack(block)
            del block, block_f
        conv = cp.asarray(result['converged'], dtype=cp.bool_)
        exact = conv & (residual == 0)
        assert not bool(cp.any(conv & (residual != 0)).get())
        saved = dict(global_shot=gids[indices], exact=cp.asnumpy(exact), prediction=cp.asnumpy(prediction), channel_cost=cp.asnumpy(cost), original_residual=cp.asnumpy(residual), n_conv=result['n_conv'], internal_unanimity_converged=result['converged'], quorum=np.array(quorum), correction_packed=cp.asnumpy(packed))
        cp.cuda.Stream.null.synchronize()
        verification = time.monotonic() - verify
        return (exact, prediction, correction, dict(label=f'q{quorum}_{label}', input=len(indices), decode_seconds=seconds, verification_seconds=verification), saved)
    return decode(dict(stage=stage, l=l, gpu_pack=gpu_pack, gpu_cost=gpu_cost), syndrome, gids)

def relay(model, syndrome, gids):
    raw = _select_min_already_agreeing(quorum(model, syndrome, gids))
    h, l, p = load_sparse(model / 'graph.npz')
    cal = json.loads((model / 'exchange.json').read_text())
    result = review(h, l, p, gids, raw['correction_packed'], raw['accepted'], raw['prediction'], model / 'exchange.npz', model / 'window.npz', model / 'bins.npz', x_cal=cal)
    return (result['accepted'], raw['prediction'])
