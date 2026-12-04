import time
import json
from functools import lru_cache
from pathlib import Path
import numpy as np

PEAK_Z = 3.

COLOR_SCHEDULE = (
    ("original",4,4,1.7,0,1024),
    ("temporal",8,8,2.,0,512),
    ("original",12,8,2.,17,256),
    ("temporal",24,8,3.,17,128),
    ("original",40,8,3.,9973,128),
    ("temporal",48,10,4.,2026,128),
)

def bits64(rows):
    return np.ascontiguousarray(rows).view("<u8").ravel()

PARITY = r"""
extern "C" __global__ void parity(const unsigned char* word, int stride, const int* ptr,
    const int* col, int count, unsigned char* out) {
    int r=blockIdx.x, lane=threadIdx.x, warp=threadIdx.y, b=blockIdx.y*32+lane;
    unsigned x=0;
    if(b<count) for(int e=ptr[r]+warp;e<ptr[r+1];e+=8) x^=word[(long long)col[e]*stride+b];
    __shared__ unsigned reduced[8][32]; reduced[warp][lane]=x; __syncthreads();
    if(warp==0 && b<count) {
        for(int j=1;j<8;++j)x^=reduced[j][lane];
        out[(long long)r*count+b]=(unsigned char)x;
    }
}
extern "C" __global__ void residual_delta(const unsigned char* bad, int stride,
    const int* rows, const int* ptr, const int* col, int count, int* out) {
    int r=blockIdx.x, b=blockIdx.y*blockDim.x+threadIdx.x;
    if(b>=count)return;
    int v=0; for(int j=ptr[r];j<ptr[r+1];++j)v^=bad[(long long)col[j]*stride+b];
    out[(long long)r*count+b]=v-int(bad[(long long)rows[r]*stride+b]);
}
"""

import numpy as np

import scipy.sparse as sp

def load_sparse(path):
    with np.load(path,allow_pickle=False) as z:
        matrices=[sp.csc_matrix((z[p+'_data'],z[p+'_indices'],z[p+'_indptr']),shape=tuple(z[p+'_shape'])).tocsr() for p in ('h','l')]
        return *matrices,np.asarray(z['probabilities'])



CUDA = r'''
extern "C" __global__ void surgery_cost(
 const unsigned char* bits, const unsigned char* accepted,
 const int* ptr, const int* col, const double* weight,
 double* out, int B, int bins) {
 int x=threadIdx.x,lane=threadIdx.y,b=blockIdx.x*32+x,q=blockIdx.y;
 __shared__ double sums[4][32]; double value=0.;
 if(b<B && accepted[b]) for(int j=ptr[q]+lane;j<ptr[q+1];j+=4)
  if(bits[(long long)col[j]*B+b]) value+=weight[j];
 sums[lane][x]=value; __syncthreads();
 if(lane==0 && b<B) out[(long long)b*bins+q]=
  ((sums[0][x]+sums[1][x])+sums[2][x])+sums[3][x];
}
'''


class SurgeryRouting:
    """Route by the largest standardized regional correction cost."""
    def __init__(self, columns, indptr, weights, routing):
        import cupy as cp
        self.cp = cp
        self.col = cp.asarray(columns, dtype=cp.int32)
        self.ptr = cp.asarray(indptr, dtype=cp.int32)
        self.weight = cp.asarray(weights, dtype=cp.float64)
        self.bins = len(indptr) - 1
        assert self.bins == 9
        assert len(columns) == len(weights) == indptr[-1]
        assert np.all(np.diff(indptr) > 0)
        self.mean = cp.asarray(routing["window_mean"], dtype=cp.float64)
        self.inv_sd = cp.asarray(1 / np.asarray(routing["window_standard_deviation"]), dtype=cp.float64)
        self.region = cp.asarray(routing["slice_to_region"], dtype=cp.int32)
        self.quantum = float(routing["quantum"])
        self.cutoff = int(routing["cutoff_quantized_z"])
        self.kernel = cp.RawKernel(CUDA, "surgery_cost", options=("--std=c++11", "--fmad=false"))
        self.kernel.compile()
        self.gids = None

    def bind_gids(self, gids):
        assert gids.dtype == self.cp.int64 and gids.ndim == 1
        self.gids = gids

    def run(self, correction, accepted):
        cp = self.cp
        B = correction.shape[1]
        assert self.gids.shape == (B,)
        cost = cp.empty((B, self.bins), cp.float64)
        self.kernel(
            ((B + 31) // 32, self.bins), (32, 4),
            (correction, accepted, self.ptr, self.col, self.weight, cost, np.int32(B), np.int32(self.bins)),
        )
        z = (cost - self.mean[None, :]) * self.inv_sd[None, :]
        quantized = cp.rint(z / self.quantum).astype(cp.int64)
        peak = cp.argmax(quantized, axis=1).astype(cp.int32)
        score = cp.max(quantized, axis=1)
        eligible = accepted & (score >= self.cutoff)
        return {
            "local_cost": cost, "standardized_cost": z,
            "score": score, "peak": peak,
            "routed_bit": self.region[peak], "eligible": eligible,
        }



def coloring(h,permutation):
    masks=[0]*h.shape[1]
    colors=np.empty(h.shape[0],np.int32)
    for r in permutation:
        columns=h.indices[h.indptr[r]:h.indptr[r+1]]
        used=0
        for v in columns:used|=masks[v]
        bit=(used+1)&~used
        colors[r]=bit.bit_length()-1
        for v in columns:masks[v]|=bit
    order=np.argsort(colors,kind="stable").astype(np.int32)
    counts=np.bincount(colors)
    for rows in np.split(order,np.cumsum(counts)[:-1]):
        cols=h[rows].indices
        if np.unique(cols).size!=len(cols):raise ValueError("Checks in a color touch the same variable")
    return order,counts


@lru_cache(None)
def kernels(bounded):
    import cupy as cp
    source=(Path(__file__).with_name("colored.cu")).read_text()
    module=cp.RawModule(code=source,options=("--std=c++11",f"-DLIMIT_MESSAGES={int(bounded)}"))
    return {name:module.get_function(name) for name in ("sum_product","min_sum","reset","decision")}


class Bundle:
    def __init__(self,h,weights,spec,bounded):
        import cupy as cp
        _,iterations,sp,tau,order_seed,cap=spec
        permutation=np.arange(h.shape[0]) if not order_seed else np.random.default_rng(order_seed).permutation(h.shape[0])
        order,counts=coloring(h,permutation)
        self.schedule=counts
        n,E=h.shape[1],h.nnz
        self.state=(cp.asarray(h.indptr),cp.asarray(h.indices),cp.asarray(order),cp.asarray(weights),
                    cp.empty((cap//32,E,32),cp.float16),cp.empty((cap//32,n,32),cp.float32))
        ptr,col,order,wt,message,post=self.state
        self.correction=cp.empty((n,cap),cp.uint8);self.synd=cp.zeros((h.shape[0],cap),cp.uint8)
        self.lanes=cp.arange(cap,dtype=cp.int64)
        if not np.isfinite(weights).all():raise ValueError("Nonfinite channel LLR")
        k=kernels(bounded);stream=cp.cuda.Stream(non_blocking=True)
        cp.cuda.Stream.null.synchronize()
        scalar=[np.int32(n),np.int32(E),np.int32(cap)]
        starts=np.r_[0,np.cumsum(counts)[:-1]].astype(np.int32)
        # The check kernels in a color share no variables. CUDA graph order
        # makes all outgoing messages visible before the next color starts.
        with stream:
            stream.begin_capture()
            message.fill(0)
            k["reset"](((n*cap+255)//256,),(256,),(wt,post,np.int32(n),np.int32(n*cap)))
            for it in range(iterations):
                kernel=k["sum_product" if it<sp else "min_sum"]
                alpha=np.float32(.99*(1-np.exp(-(it+1)/tau)))
                for off,count in zip(starts,counts):
                    kernel((int(count),cap//32),(32,16),(ptr,col,order,self.synd,off,*scalar,alpha,message,post))
            k["decision"](((n*cap+255)//256,),(256,),(post,self.correction,np.int32(n),np.int32(cap)))
            self.graph=stream.end_capture()

class Front:
    def __init__(self, model):
        schedule=COLOR_SCHEDULE
        import cupy as cp
        import scipy.sparse as sp
        import cupyx.scipy.sparse as cusp
        self.schedule=schedule
        self.h,self.l,p=load_sparse(model/"graph.npz")
        self.hx,lx,px=load_sparse(model/"temporal_xor.npz")
        assert np.array_equal(p,px) and (lx!=self.l).nnz==0 and self.l.shape[0]==63
        with np.load(model/"temporal_xor.npz") as z:
            u=sp.csc_matrix((z["row_transform_data"],z["row_transform_indices"],z["row_transform_indptr"]),shape=z["row_transform_shape"]).tocsr()
        equality=(u@self.h+self.hx).tocsr();equality.sum_duplicates()
        assert not np.any(equality.data & 1)
        self.u=cusp.csr_matrix(u.astype(np.float32))
        self.weights=np.log((1-p)/p).astype(np.float32)
        self.parity=cp.RawModule(code=PARITY).get_function("parity")
        self.matrices=[(mat.shape[0],cp.asarray(mat.indptr),cp.asarray(mat.indices)) for mat in (self.h,self.l)]
        with np.load(model/"bins.npz") as z:
            self.router=SurgeryRouting(z["columns"],z["indptr"],z["weights"],json.loads(Path(model/"routing.json").read_text()))
        self.bundles={}
        self.stats=[dict(inputs=0,valid=0,accepted=0,disagreement=0,seconds=0.) for _ in schedule]

    def bundle(self,stage):
        import cupy as cp
        if stage not in self.bundles:
            view=self.schedule[stage][0]
            h=self.h if view=='original' else self.hx
            b=Bundle(h,self.weights,self.schedule[stage],True)
            self.bundles[stage]=(None,b,b.lanes)
        return self.bundles[stage]

    def solve(self,stage,syndrome):
        import cupy as cp
        view,_,_,_,_,cap=self.schedule[stage]
        _,b,lanes=self.bundle(stage)
        count=len(syndrome)
        syn_gpu=cp.asarray(syndrome)
        b.synd.fill(0)
        b.synd[:,:count]=(self.u@syn_gpu.T.astype(cp.float32)).astype(cp.uint8)&1 if view=="temporal" else syn_gpu.T
        b.graph.launch()
        computed=[]
        for rows,ptr,col in self.matrices:
            out=cp.empty((rows,count),cp.uint8)
            self.parity((rows,(count+31)//32),(32,8),(b.correction,np.int32(cap),ptr,col,np.int32(count),out))
            computed.append(out.T)
        verified=cp.all(computed[0]==syn_gpu,axis=1)
        initial=cp.zeros(cap,cp.bool_)
        initial[:count]=verified
        self.router.bind_gids(lanes)
        score=self.router.run(b.correction,initial)["score"][:count].get()
        pred=bits64(np.packbits(computed[1].get(),axis=1,bitorder="little"))
        return verified.get(),pred,score

    def decode(self,syndromes):
        n=len(syndromes)
        tier=np.zeros(n,np.uint8);pred=np.zeros(n,"<u8");first_view=np.zeros(n,np.int8)
        prior=np.zeros(n,"<u8");conflict=np.zeros(n,bool)
        for step,spec in enumerate(self.schedule):
            started=time.perf_counter()
            ids=np.flatnonzero((tier==0)&~conflict)
            view=1 if spec[0]=="original" else 2
            cap=spec[-1];stats=self.stats[step];stats["inputs"]+=len(ids)
            for lo in range(0,len(ids),cap):
                group=ids[lo:lo+cap]
                exact,words,risk=self.solve(step,syndromes[group])
                use=group[exact];words=words[exact];risk=risk[exact]
                have=first_view[use]!=0
                clash=have & (prior[use]!=words)
                corroborated=have & ~clash & (first_view[use]!=view)
                early=(~have)&(risk<round(PEAK_Z/self.router.quantum))
                done=early|corroborated
                tier[use[done]]=step+1;pred[use[done]]=words[done]
                unseen=~have & ~done
                prior[use[unseen]]=words[unseen];first_view[use[unseen]]=view
                conflict[use[clash]]=True
                stats["valid"]+=len(use);stats["accepted"]+=int(done.sum());stats["disagreement"]+=int(clash.sum())
            stats["seconds"]+=time.perf_counter()-started
        return tier,pred
def predict(model,records,first_shot=0):
    import cupy as cp
    import gc
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_X_init.exchange import relay
    with np.load(model/'coordinates.npz') as mapping:
        selected,full=mapping['selected'],mapping['full']
    def project(bits,rows):
        value=np.ascontiguousarray(bits[:,np.maximum(rows,0)],dtype=np.uint8)
        value[:,rows<0]=0
        return value
    front=Front(model)
    frame=np.zeros((len(records),63),np.uint8)
    good=np.zeros(len(records),bool)
    for lo in range(0,len(records),65536):
        syn=project(records[lo:lo+65536],selected)
        levels,words=front.decode(cp.asarray(syn))
        frame[lo:lo+len(syn)]=np.unpackbits(words.view('u1').reshape(-1,8),axis=1,count=63,bitorder='little')
        good[lo:lo+len(syn)]=levels!=0
    del front
    gc.collect()
    cp.get_default_memory_pool().free_all_blocks()
    active=np.flatnonzero(~good)
    if not len(active):return frame,good
    syn=project(records[active],selected)
    ok,proposals=relay(model,syn,first_shot+active)
    good[active],frame[active]=ok,proposals
    syn,active=syn[~ok],active[~ok]
    if not len(active):return frame,good
    from decoders.shared.bp_ensemble import BPEnsemble

    from decoders.path_graph_same_sector_XX_UQ_306_54_18_X_init.review import paired,ambiguity,ambiguity_gari,full_relay
    gids=active+first_shot
    packed=np.packbits(syn,axis=1,bitorder='little')
    full_packed=np.packbits(project(records[active],full),axis=1,bitorder='little')
    cpu = BPEnsemble.for_surgery(model / 'graph.npz')
    answers=[]
    for j,gid in enumerate(gids):
        for stage in ('T3A','T3C','T3D'):
            r = cpu.surgery_stage(stage, int(gid), syn[j])
            if r['conv']:
                answers.append(dict(global_shot=int(gid),stage=stage,correction_support=r['correction_support'].tolist(),
                                    predicted_observables=r['prediction'].tolist()))
                break
        else:
            resolved,proposed=full_relay(model,gids[j:j+1],packed[j:j+1],full_packed[j:j+1])
            good[active[j]],frame[active[j]]=resolved[0],proposed[0]
    if answers:
        review = paired(model, answers)
        selected_rows, answers = ambiguity(model, review)
        if len(selected_rows):
            answers = ambiguity_gari(model, selected_rows, answers, gids, packed, full_packed)
        for record in answers:
            i = record['global_shot'] - first_shot
            frame[i], good[i] = record['predicted_observables'], True
    return frame,good
