"""Pooled syndrome-exact BP with GPU scoring of all 18 surgery windows."""
import numpy as np,time
import hashlib, json


OUTER_BATCH = 1376

RESCUE_BATCH = 128

def build_runtime(h,l,probabilities,random_rows,degree_rows):
    import cupy as cp
    import cupyx.scipy.sparse as cusp
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init.flooding_bp import FloodingBP
    channel=np.log((1-probabilities)/probabilities).astype(np.float32)
    def make(label,rows,iters,hybrid,capacity):
        matrix=h[rows].tocsr();assert matrix.nnz*capacity<2**31
        decoder=FloodingBP(matrix,channel,schedule='layered',n_iters=iters,alpha_schedule='ramp',alpha_max=.99,alpha_tau=4.,K=128,algorithm='hybrid',hybrid_sp_iters=hybrid,fast_var_resync=True,var_nwy=4,n_legs=1,dc_pad=int(np.diff(matrix.indptr).max()),dv_pad=int(np.diff(matrix.tocsc().indptr).max()),verbose=False)
        return dict(label=label,rows=rows,decoder=decoder,capacity=capacity)
    stages=[make('T1F',random_rows,8,3,OUTER_BATCH),make('T1R1',random_rows,15,10,RESCUE_BATCH),make('T1R2',degree_rows,15,10,RESCUE_BATCH),make('T1R3',np.arange(h.shape[0]),15,10,RESCUE_BATCH)]
    runtime=dict(stages=stages,h_gpu=cusp.csr_matrix(h.astype(np.float32)),l_gpu=cusp.csr_matrix(l.astype(np.float32)),nobs=l.shape[0])
    return runtime

def run_stage(runtime,stage,syndromes,indices,collect_slots=True):
    import cupy as cp
    exact=[];internal=[];observables=[];slots=[];timing={k:0. for k in ['pack_h2d','bp','h_replay','logical','d2h']};calls=0;padded=0
    cap=stage['capacity'];rows=stage['rows']
    for off in range(0,len(indices),cap):
        inds=indices[off:off+cap];actual=len(inds);authoritative=np.ascontiguousarray(syndromes[inds]);target=authoritative[:,rows]
        presented=np.zeros((cap,len(rows)),np.uint8);presented[:actual]=target
        t=time.perf_counter();bundle=stage['decoder']._get_or_build_graph(cap);authg=cp.asarray(authoritative);bundle.synd[...]=cp.asarray(np.ascontiguousarray(presented.T));cp.cuda.Stream.null.synchronize();timing['pack_h2d']+=time.perf_counter()-t
        t=time.perf_counter();bundle.graph.launch();cp.cuda.Stream.null.synchronize();timing['bp']+=time.perf_counter()-t
        correction=bundle.correction[:,:actual]
        t=time.perf_counter();replay=((runtime['h_gpu']@correction.astype(cp.float32)).astype(cp.uint8)&1).T;internal_good=bundle.residual[:actual]==0;eg=cp.all(replay==authg,axis=1)&internal_good;cp.cuda.Stream.null.synchronize();timing['h_replay']+=time.perf_counter()-t
        t=time.perf_counter();og=((runtime['l_gpu']@correction.astype(cp.float32)).astype(cp.uint8)&1).T;cp.cuda.Stream.null.synchronize();timing['logical']+=time.perf_counter()-t
        t=time.perf_counter();exact.append(cp.asnumpy(eg));internal.append(cp.asnumpy(internal_good));observables.append(cp.asnumpy(og));timing['d2h']+=time.perf_counter()-t
        runtime['capture'](stage['label'], inds, correction,exact[-1],observables[-1],authoritative)
        if collect_slots:slots.append(np.arange(actual,dtype=np.int32))
        calls+=1;padded+=cap-actual
    return dict(exact=np.concatenate(exact)if exact else np.empty(0,bool),internal=np.concatenate(internal)if internal else np.empty(0,bool),observables=np.concatenate(observables)if observables else np.empty((0,runtime['nobs']),np.uint8),slots=np.concatenate(slots)if slots else np.empty(0,np.int32),calls=calls,padded=padded,timing=timing)

def decode_pooled(runtime,syndromes):
    n=len(syndromes);accepted=np.zeros(n,bool);stage_code=np.zeros(n,np.int8);slot=np.full(n,-1,np.int32);prediction=np.zeros((n,runtime['nobs']),np.uint8);active=np.arange(n);reports=[];started=time.perf_counter()
    for si,stage in enumerate(runtime['stages'],1):
        t=time.perf_counter();incoming=active.copy();r=run_stage(runtime,stage,syndromes,incoming);hit=incoming[r['exact']]
        accepted[hit]=True;stage_code[hit]=si;slot[hit]=r['slots'][r['exact']];prediction[hit]=r['observables'][r['exact']];active=incoming[~r['exact']]
        reports.append(dict(stage=stage['label'],input=len(incoming),accepted=len(hit),deferred=len(active),decoder_calls=r['calls'],padded_slots=r['padded'],timing=r['timing'],seconds=time.perf_counter()-t))
    return dict(accepted=accepted,stage=stage_code,slot=slot,prediction=prediction,deferred=active,reports=reports,seconds=time.perf_counter()-started)

SCORE_KERNEL=r"""
    extern "C" __global__ void surgery_scores(
        const unsigned char* correction, const long long stride,
        const int* indptr, const int* indices, const float* weights,
        const int shots, float* output) {
        const int shot = blockIdx.x;
        const int bin = blockIdx.y;
        const int tid = threadIdx.x;
        __shared__ float partial[256];
        float value = 0.0f;
        for (int k = indptr[bin] + tid; k < indptr[bin + 1]; k += blockDim.x) {
            value += weights[k] * correction[(long long)indices[k] * stride + shot];
        }
        partial[tid] = value;
        __syncthreads();
        for (int step = 128; step; step >>= 1) {
            if (tid < step) partial[tid] += partial[tid + step];
            __syncthreads();
        }
        if (tid == 0) output[(long long)shot * 18 + bin] = partial[0];
    }
    """
