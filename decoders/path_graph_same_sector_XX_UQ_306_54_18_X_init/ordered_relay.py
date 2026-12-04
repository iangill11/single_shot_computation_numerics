"""Ordered strict-reset relay and compact quorum voting."""
import threading
import cupy as cp,numpy as np
from unittest.mock import patch
from decoders.path_graph_single_Y_UQ_306_54_18_Z_init import layered_relay as vendor
from decoders.path_graph_single_Y_UQ_306_54_18_Z_init.layered_relay import _BWARP, _GraphBundle, _bucket_size, _layer_ranges

CUDA = r"""
struct Event {int var, begin, first, stop, end;};
extern "C" __global__ void bias(const float* prior, const float* previous, const float* gamma,
    const float* sums, int first, int B, float* bias_out, float* posterior) {
    int v=blockIdx.x, b=blockIdx.y*blockDim.x+threadIdx.x;
    if(b>=B)return;
    long long slot=(long long)v*B+b; float g=gamma[v];
    float value=(1.0f-g)*prior[slot]+g*previous[slot];
    bias_out[slot]=value;
    posterior[slot]=__fadd_rn(value,first ? 0.f : sums[slot]);
}
template<bool first> __device__ __forceinline__ void resync(const Event* events,int offset,int B,
    const float* msg,const float* prior,float* sums,float* posterior) {
    int b=blockIdx.y*blockDim.x+threadIdx.x; if(b>=B)return;
    Event s=events[offset+blockIdx.x]; long long slot=(long long)s.var*B+b;
    float sum=s.first==s.begin?0.f:sums[slot];
    for(int j=s.first;j<s.stop;j++)sum=__fadd_rn(sum,msg[(long long)j*B+b]);
    sums[slot]=sum;
    if(!first) for(int j=s.stop;j<s.end;j++)sum=__fadd_rn(sum,msg[(long long)j*B+b]);
    posterior[slot]=__fadd_rn(prior[slot],sum);
}
#define ARGS const Event* e,int off,int B,const float* m,const float* p,float* s,float* post
extern "C" __global__ void first(ARGS){resync<true>(e,off,B,m,p,s,post);}
extern "C" __global__ void later(ARGS){resync<false>(e,off,B,m,p,s,post);}
"""

def layout(matrix,layers):
    h=matrix.tocsr(copy=True)
    h.sort_indices();h.eliminate_zeros()
    ptr=h.tocsc().indptr.astype(np.int32)
    pos=np.empty(h.nnz+1,np.int32)
    pos[np.argsort(h.indices,kind="stable")]=np.arange(h.nnz,dtype=np.int32)
    pos[-1]=h.nnz
    cursor=ptr[:-1].copy()
    offsets,events=[0],[]
    for lo,hi in layers:
        cols,counts=np.unique(h.indices[h.indptr[lo]:h.indptr[hi]],return_counts=True)
        start=cursor[cols];stop=start+counts.astype(np.int32)
        events.append(np.column_stack((cols,ptr[cols],start,stop,ptr[cols+1])).astype(np.int32))
        cursor[cols]=stop
        offsets.append(offsets[-1]+len(cols))
    assert np.array_equal(cursor,ptr[1:])
    return pos,np.concatenate(events),offsets

def graph_arrays(H,dc_pad,dv_pad):
    import scipy.sparse as sp
    h=sp.csr_matrix(H,dtype=np.uint8,copy=True)
    h.sort_indices();h.eliminate_zeros()
    m,n=h.shape;ind=h.indices;ptr=h.indptr;nnz=h.nnz
    csrrow=np.repeat(np.arange(m,dtype=np.int32),np.diff(ptr))
    rank=np.arange(nnz,dtype=np.int32)-ptr[csrrow]
    colptr=h.tocsc().indptr
    col=np.repeat(np.arange(n,dtype=np.int32),np.diff(colptr))
    colrank=np.arange(nnz,dtype=np.int32)-colptr[col]
    order=np.argsort(ind,kind="stable").astype(np.int32)
    dc=int(np.diff(ptr).max());dv=int(np.diff(colptr).max())
    assert dc<=dc_pad and dv<=dv_pad
    def padded(shape,rows,ranks,data,default):
        a=np.full(shape,default,np.int32);a[rows,ranks]=data;return a
    return dict(m=m,n=n,nnz=nnz,dc_pad=dc_pad,dv_pad=dv_pad,dc_real=dc,dv_real=dv,edge_v=ind,
        c2e=padded((m,dc_pad),csrrow,rank,np.arange(nnz,dtype=np.int32),nnz),
        c_neigh_padded=padded((m,dc_pad),csrrow,rank,ind,n),
        c_neighbors=padded((m,dc),csrrow,rank,ind,n),c_valid=padded((m,dc),csrrow,rank,1,0),
        v2e=padded((n,dv_pad),col,colrank,order,nnz),v_checks=padded((n,dv),col,colrank,csrrow[order],m),
        v_valid=padded((n,dv),col,colrank,1,0))

KERNEL_SOURCE = r'''
extern "C" __global__ void reset_after_exact(
    float* current, const float* prior, const int* residual,
    const int* nconv, int n, int B, int quorum) {
    int idx = blockIdx.x * blockDim.x + threadIdx.x;
    if (idx >= n * B) return;
    int b = idx % B;
    if (residual[b] == 0 && nconv[b] > 0 && nconv[b] < quorum)
        current[idx] = prior[idx];
}
'''

class OrderedRelay(vendor.LayeredRelayBP):
    def _build_bundle(self, B: int) -> _GraphBundle:
        """Allocate persistent buffers + capture leg-0 and leg-N graphs."""
        m, n, E = self.m, self.n, self.E
        reset_kernel = self._reset_kernel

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

        x_sum = cp.zeros((n,B),cp.float32)
        gy = (B + _BWARP - 1) // _BWARP
        check_block = (_BWARP, self.n_warps)
        resync_block = (_BWARP,)
        smem_check = self._smem_check()
        smem_resync = self._smem_resync()
        layer_ranges = _layer_ranges(m, self.K)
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
                self._x_bias((n,(B+127)//128),(128,),
                    (prior_in_d,m_prev_d if it == 0 else posterior_d,gamma_d,x_sum,np.int32(it==0),
                     np.int32(B),prior_d,posterior_d))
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
                    lo,hi = self._x_offsets[k_layer:k_layer+2]
                    if hi>lo:
                        self._x_updates[int(it>0)]((hi-lo,(B+127)//128),(128,),
                            (self._x_events,np.int32(lo),np.int32(B),c2v_d,prior_d,x_sum,posterior_d))


        def _capture_residual_weight():
            residual_d.fill(0)
            self._resid(
                (m, gy), (_BWARP,),
                (
                    posterior_d, self._c_neighbors_d, self._c_valid_d, synd_d,
                    np.int32(B), np.int32(m), np.int32(n), np.int32(self.dc_real),
                    residual_d, unsat_d,
                ),
            )
            weight_d.fill(0)
            self._weight(
                (B,), w_block,
                (
                    posterior_d, self._channel_llr_d,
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
            reset_kernel(
                ((n * B + 255) // 256,), (256,),
                (current_post_d, prior_in_d, residual_d, n_conv_d,
                 np.int32(n), np.int32(B), quorum_nconv),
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
            reset_kernel(
                ((n * B + 255) // 256,), (256,),
                (current_post_d, prior_in_d, residual_d, n_conv_d,
                 np.int32(n), np.int32(B), quorum_nconv),
            )
            graphN = capN.end_capture()

        result = _GraphBundle(
            leg0_graph=graph0, legN_graph=graphN,
            synd=synd_d, prior_in=prior_in_d, prior=prior_d,
            c2v=c2v_d, posterior=posterior_d, m_prev=m_prev_d,
            residual=residual_d, unsat=unsat_d, weight=weight_d,
            best_post=best_post_d, best_res=best_res_d, best_weight=best_weight_d,
            n_conv=n_conv_d, corr=corr_d, found=found_d,
            current_post=current_post_d, gamma=gamma_d, B=B,
        )
        result.x_sum = x_sum
        return result

    def _decision_phase(self, syndromes, phase, batch_size):
        n_shots = syndromes.shape[0]
        n_var = self.n

        out_conv = np.zeros(n_shots, dtype=bool)
        out_res = np.full(n_shots, 999999, dtype=np.int32)
        out_weight = np.full(n_shots, np.inf, dtype=np.float64)
        out_corr = np.zeros((n_shots, n_var), dtype=np.uint8)
        out_llr = None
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
            best_llr_R = None
            nconv_R = np.zeros(R, dtype=np.int32)

            chunk_starts = list(range(0, R, batch_size))

            if self.num_slots == 1 or len(chunk_starts) == 1:
                with self._slot_streams[0]:
                    for chunk_start in chunk_starts:
                        self._decision_chunk(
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
            
            remaining_idx = ncg

        return {
            "converged": out_conv, "best_llr": out_llr, "best_res": out_res,
            "best_weight": out_weight, "best_corr": out_corr,
            "variant_idx": out_variant, "n_conv": out_nconv,
        }
    def _decision_chunk(self, slot, rem_syndromes, chunk_start, batch_size,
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
                    bundle, B, live_to_prior = self._decision_rebatch(
                        slot, bundle, target_B, live_to_prior,
                        conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R,
                        nconv_R)

            # Disordered i.i.d. γ for this leg (may be negative). Drawn for this
            # batch above, keyed by (prior_idx, chunk_start, leg).
            bundle.gamma[...] = gamma_sched[leg]

            bundle.legN_graph.launch(stream=self._slot_streams[slot])
            _capture_cosets(bundle, live_to_prior)

        # Scatter remaining columns to per-prior result arrays.
    
        best_res_h = cp.asnumpy(bundle.best_res)
        best_w_h = cp.asnumpy(bundle.best_weight).astype(np.float64)
        corr_h = cp.asnumpy(bundle.corr)
        nconv_h = cp.asnumpy(bundle.n_conv)
        conv_h = nconv_h >= 1

    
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
    def _decision_rebatch(self, slot, old_bundle, target_B, live_to_prior,
                 conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R, nconv_R):
        """Slice live + padded frozen columns into a smaller-B bundle."""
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
    def __init__(self,matrix,*args,**kwargs):
        assert kwargs["prebuild_bundles"] is False
        import cupy as cp
        self._reset_kernel=cp.RawKernel(KERNEL_SOURCE,'reset_after_exact')
        self._reset_kernel.compile()
        module=cp.RawModule(code=CUDA)
        kernels=[module.get_function(k) for k in ('bias','first','later')]
        with patch.object(vendor,"_build_arrays",graph_arrays):
            super().__init__(matrix,*args,**kwargs)
        pos,events,self._x_offsets=layout(matrix,vendor._layer_ranges(self.m,self.K))
        self._c2e_d=cp.asarray(pos[self._c2e_d.get()])
        self._x_events=cp.asarray(events)
        self._x_bias=kernels[0]
        self._x_updates=kernels[1:]
    def run_decisions(self,syndromes,run_phase2=True):
        assert self.num_slots==1
        p=self._decision_phase(np.asarray(syndromes,np.uint8),self.phase,self.batch_size)
        return dict(correction=p["best_corr"],converged=p["converged"],n_conv=p["n_conv"])
