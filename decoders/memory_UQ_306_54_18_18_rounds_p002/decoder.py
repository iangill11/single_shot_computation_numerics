"""Paired BP and full-graph recovery at p = 0.002."""
from __future__ import annotations

import gc
import time
import json
import numpy as np


# Graph presentation

SEEDS = (2026101002, 2026101013)

def load_problem(basis,directory):
    import numpy as np
    import scipy.sparse as sp
    from decoders.memory_UQ_306_54_18_18_rounds_p002.ensemble import _build_init_det_system
    stem=f'c51_fullcheck_306_54_18_xyz_p0.002_r18_{basis.lower()}init_uniform'
    h,l,p,idx,n_det,dc,dv=_build_init_det_system(
        directory/(stem+'_matrices.npz'),directory/(stem+'_gari_matrices.npz'))
    assert h.shape[0] % 19 == 0 and l.shape[0] == 54
    grid=np.arange(h.shape[0]).reshape(19,-1)
    perms=[np.ascontiguousarray(grid[:,np.random.default_rng(seed).permutation(grid.shape[1])].ravel()) for seed in SEEDS]
    return dict(h=h,l=l,p=p,idx=idx,n_det=n_det,dc=dc,dv=dv,perms=perms,
                member_h=[sp.csr_matrix(h[perm]) for perm in perms],stem=stem)


# Paired BP

class Pair:
    def __init__(self, problem, variant, batch=1024, order_seeds=None):
        import cupy as cp
        import cupyx.scipy.sparse as cusp
        import numpy as np
        import scipy.sparse as sp
        from decoders.memory_UQ_306_54_18_18_rounds_p002.belief_propagation import PrefixDecoder as FloodingBP
        self.problem=problem;self.variant=variant;self.batch=batch;self.members=[]
        _,k,iters,sp_iters,alpha=variant
        llr=np.log((1-problem['p'])/problem['p']).astype(np.float32)
        self.lg=cusp.csr_matrix(problem['l'].astype(np.float32))
        perms=problem['perms']
        if order_seeds is not None:
            grid=np.arange(problem['h'].shape[0]).reshape(19,-1)
            perms=[np.ascontiguousarray(grid[:,np.random.default_rng(s).permutation(grid.shape[1])].ravel()) for s in order_seeds]
        tick=time.perf_counter()
        for perm in perms:
            h=sp.csr_matrix(problem['h'][perm])
            decoder=FloodingBP(h,llr,schedule='layered',K=k,n_iters=iters,
                algorithm='hybrid',hybrid_sp_iters=sp_iters,alpha=alpha,dc_pad=problem['dc'],
                dv_pad=problem['dv'],var_nwy=4,verbose=False)
            hg=cusp.csr_matrix(h.astype(np.float32))
            zeros=np.zeros((batch,h.shape[0]),dtype=np.uint8)
            out=decoder.run(zeros,return_device_correction=True)
            corr=out['correction_device'].astype(cp.float32)
            ((hg@corr.T).astype(cp.uint8)&1).get()
            ((self.lg@corr.T).astype(cp.uint8)&1).get()
            self.members.append((perm,decoder,hg))
        cp.cuda.Stream.null.synchronize();self.setup_seconds=time.perf_counter()-tick

    def decode(self, syndrome, with_cost=False):
        import cupy as cp
        import numpy as np
        m=self.problem['h'].shape[0];batch=self.batch
        all_exact=[];all_pred=[];all_cost=[]
        llr=cp.asarray(np.log((1-self.problem['p'])/self.problem['p']).astype(np.float64)) if with_cost else None
        tick=time.perf_counter()
        for perm,decoder,hg in self.members:
            exact=[];pred=[];cost=[]
            padded=np.zeros((batch,m),dtype=np.uint8)
            for start in range(0,len(syndrome),batch):
                n=min(batch,len(syndrome)-start)
                padded.fill(0);padded[:n]=syndrome[start:start+n,perm]
                out=decoder.run(padded,return_device_correction=True)
                correction=out['correction_device'][:n].astype(cp.float32)
                e=cp.all(((hg@correction.T).astype(cp.uint8)&1).T==cp.asarray(padded[:n]),axis=1).get()
                if not np.array_equal(e,out['converged'][:n]):raise RuntimeError('Independent syndrome check mismatch')
                prediction=cp.asnumpy((self.lg@correction.T).astype(cp.uint8)&1).T
                exact.append(e);pred.append(prediction)
                if with_cost:cost.append(cp.asnumpy(out['correction_device'][:n].astype(cp.float64)@llr))
            all_exact.append(np.concatenate(exact) if exact else np.zeros(0,dtype=bool))
            all_pred.append(np.concatenate(pred) if pred else np.zeros((0,54),dtype=np.uint8))
            if with_cost:all_cost.append(np.concatenate(cost) if cost else np.zeros(0))
        cp.cuda.Stream.null.synchronize();seconds=time.perf_counter()-tick
        exact=np.asarray(all_exact);pred=np.asarray(all_pred)
        accepted=exact.all(axis=0)&np.all(pred[0]==pred[1],axis=1)
        result=dict(exact=exact,predicted=pred,accepted=accepted,seconds=seconds,setup_seconds=self.setup_seconds)
        if with_cost:result['cost']=np.asarray(all_cost)
        return result

    def close(self):
        import cupy as cp
        for _,decoder,_ in self.members:decoder._graph_cache.clear()
        self.members.clear();self.lg=None
        gc.collect();cp.get_default_memory_pool().free_all_blocks()


# Consensus

STAGES=[
    ('front_k64_i15_a080',64,15,6,.8),
    ('paired_k112',112,30,10,1.),
    ('rescue_k112_i100_a080',112,100,10,.8),
    ('rescue_k112_i100_a120',112,100,10,1.2),
    ('rescue_k64_i100_a100',64,100,10,1.),
    ('rescue_k112_i100_a060',112,100,10,.6),
]

class Cascade:
    def __init__(self, problem):
        self.problem=problem;self.pairs={}

    def decode(self, syndrome):
        import numpy as np
        accepted=np.zeros(len(syndrome),dtype=bool)
        predicted=np.zeros((len(syndrome),54),dtype=np.uint8)
        stage_ids=np.full(len(syndrome),-1,dtype=np.int16)
        rows=[]
        for stage,variant in enumerate(STAGES):
            ids=np.flatnonzero(~accepted)
            if len(ids)==0:break
            if stage not in self.pairs:
                self.pairs[stage]=Pair(self.problem,variant,batch=1024 if stage==0 else 512)
            target=syndrome if len(ids)==len(syndrome) else syndrome[ids]
            decoded=self.pairs[stage].decode(target)
            chosen=ids[decoded['accepted']]
            accepted[chosen]=True;stage_ids[chosen]=stage
            predicted[chosen]=decoded['predicted'][0][decoded['accepted']]
            rows.append(dict(stage=stage,variant=variant,n_in=len(ids),accepted=len(chosen),
                deferred=int((~accepted).sum()),seconds=decoded['seconds']))
        return dict(accepted=accepted,predicted=predicted,stage_ids=stage_ids,stages=rows)

    def close(self):
        for p in self.pairs.values():p.close()
        self.pairs.clear()


# CPU quorum

def one(args):
    import numpy as np
    from decoders.memory_UQ_306_54_18_18_rounds_p002 import ensemble as p
    syndrome,gid=args
    if not syndrome.any():return dict(gid=int(gid),accepted=True,predicted=[0]*54,label='trivial')
    nv=p._G['n_vars'];llr=p._G['channel_llr'];cfg=p._cfg()
    a,al=p._tier0_quorum_candidate(syndrome,int(gid),nv,llr,cfg)
    if a is None:return dict(gid=int(gid),accepted=False)
    c,cl=p._tier2_quorum_candidate(syndrome,int(gid),nv,llr,cfg)
    if c is None or not np.array_equal(a,c):return dict(gid=int(gid),accepted=False)
    return dict(gid=int(gid),accepted=True,predicted=a.tolist(),label=f'{al}__{cl}')


# Detector record interface

def predict(model_dir, detectors, first_shot=0):
    from decoders.memory_UQ_306_54_18_18_rounds_p002 import ensemble
    from decoders.memory_UQ_306_54_18_18_rounds_p002.full_graph import candidates
    settings = json.loads((model_dir / "settings.json").read_text())
    basis = settings["basis"]
    config = ensemble.GariPipelineConfig(**settings["ensemble"])
    system = load_problem(basis, model_dir)
    decoder = Cascade(system)
    predicted = np.zeros((len(detectors),54), dtype=np.uint8)
    accepted = np.zeros(len(detectors), dtype=bool)
    for i in range(0,len(detectors),250000):
        block = detectors[i:i+250000]
        result = decoder.decode(np.ascontiguousarray(block[:,system["idx"]],dtype=np.uint8))
        predicted[i:i+len(block)] = result["predicted"]
        accepted[i:i+len(block)] = result["accepted"]
    decoder.close()
    if not accepted.all():
        ensemble.load_native()
        ensemble._G.clear()
        ensemble._B.clear()
        ensemble._install_cfg(config)
        ensemble._ensure_init(str(model_dir / (config.stem+"_gari_matrices.npz")))
        ensemble._pool_init()
        for i in np.flatnonzero(~accepted):
            row = one((detectors[i].astype(np.uint8),first_shot+int(i)))
            if row["accepted"]:
                predicted[i],accepted[i] = row["predicted"],True
    for repeats, batch in [(1,32),(8,4),(32,1)]:
        pending = np.flatnonzero(~accepted)
        for lo in range(0,len(pending),batch):
            ids = pending[lo:lo+batch]
            payload = dict(basis=basis,gids=(ids+first_shot).tolist(),syndromes=detectors[ids].astype(np.uint8).tolist())
            for i,row in zip(ids,candidates(payload,model_dir,repeats),strict=True):
                witness = row["selection"]
                if witness is not None:
                    predicted[i] = 0
                    predicted[i,witness["observable_support"]] = 1
                    accepted[i] = True
    return predicted, accepted
