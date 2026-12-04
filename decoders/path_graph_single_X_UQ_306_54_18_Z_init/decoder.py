"""Decode a full Z-basis record from the eighteen single-X surgeries."""
from pathlib import Path
import gc
import json

import numpy as np
import scipy.sparse as sp
from decoders.shared.bp_ensemble import BPEnsemble

from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init import decoder as shared
from decoders.path_graph_single_Y_UQ_306_54_18_Z_init import layered_relay
from decoders.path_graph_single_X_UQ_306_54_18_Z_init.pooled import build_runtime, decode_pooled, SCORE_KERNEL, OUTER_BATCH
from decoders.path_graph_single_X_UQ_306_54_18_Z_init.windows import review_windows, parity
from decoders.path_graph_single_X_UQ_306_54_18_Z_init.gari import recover

def paired_starts(gid, flags, syndrome, weights):
    if len(flags)==1:
        starts,predictions=flags[0]
    else:
        candidates={}
        base=flags[0][1][0]
        for supports,frames in flags:
            for support,pred in zip(supports,frames):
                candidates[tuple(support)]=(support,pred,float(weights[support].sum()))
        order=lambda result:(result[2],tuple(result[0]))
        first=min((v for v in candidates.values() if np.array_equal(v[1],base)),key=order)
        others=[v for v in candidates.values() if not np.array_equal(v[1],base)]
        if not others:others=[v for v in candidates.values() if not np.array_equal(v[0],first[0])]
        second=min(others,key=order) if others else first
        starts,predictions=[first[0],second[0]],[first[1],second[1]]
    return dict(gid=gid,syndrome=np.flatnonzero(syndrome),start0=starts[0],start1=starts[1],
                prediction0=predictions[0],prediction1=predictions[1])

def predict(model,records,first_shot=0):
    import cupy as cp
    h,l,p=shared.load_sparse(model/'graph.npz')
    rows=np.load(model/'projection.npy')
    n=len(records)
    prediction=np.zeros((n,l.shape[0]),np.uint8)
    resolved=np.zeros(n,bool)
    groups=[[],[],[]]
    stage_order=['T1F','T1R1','T1R2','T1R3','T2','T3A','T3C','T3D']
    calibration=json.loads((model/'calibration.json').read_text())
    with np.load(model/'bins.npz') as d:bins=d['bin_weights'].astype(np.float32)
    window_bins=sp.csr_matrix(bins.T)
    gpu_bins=tuple(cp.asarray(v) for v in (window_bins.indptr,window_bins.indices,window_bins.data))
    kernel=cp.RawKernel(SCORE_KERNEL,'surgery_scores')
    def offer(idx,label,word,pred,syndrome,z,force=False):
        peak=int(np.argmax(z))
        for bit in range(18):
            if bit==peak and (force or z[bit]>=3.5):
                group=0 if force or z[bit]>=4. else 1
            elif bit!=peak and z[bit]>=3.5:
                group=2
            else:continue
            groups[group].append(dict(gid=first_shot+idx,stage=label,bit=bit,z=z[bit],
                stream='supplemental' if group==1 else 'primary',correction=word,prediction=pred,syndrome=syndrome))
    def standardized(label,cost):
        c=calibration.get(label,calibration['T2'])
        return (cost-np.array(c['mean']))/np.array(c['standard_deviation'])
    def capture(label,inds,word,exact,frames,syndromes):
        scores=cp.empty((len(inds),18),cp.float32)
        kernel((len(inds),18),(256,),(word,np.int64(word.strides[0]//word.itemsize),*gpu_bins,np.int32(len(inds)),scores))
        z=standardized(label,scores.get().astype(np.float64))
        for position in np.flatnonzero(exact & (z.max(axis=1)>=3.5)):
            offer(lo+int(inds[position]),label,word[:,position].get(),frames[position],syndromes[position],z[position])
    with np.load(model/'rows.npz') as d:
        engine=build_runtime(h,l,p,d['random_rows'],d['degree_rows'])
    engine['capture']=capture
    for lo in range(0,n,64*OUTER_BATCH):
        bits=np.ascontiguousarray(records[lo:lo+64*OUTER_BATCH,rows],dtype=np.uint8)
        out=decode_pooled(engine,bits)
        prediction[lo:lo+len(bits)]=out['prediction']
        resolved[lo:lo+len(bits)]=out['accepted']
    del engine
    gc.collect()
    cp.get_default_memory_pool().free_all_blocks()
    remaining=np.flatnonzero(~resolved)
    if len(remaining):
        weights=np.log((1-p)/p).astype(np.float32)
        phase=layered_relay.RelayPhase('layered_relay',[(1.,0.)],num_sets=40,leg_max_iter=60,
            gamma0=.1,gamma0_iters=80,gamma_center=.21,gamma_width=.90,alpha=.95,alpha_const=False,tau=5.,quorum=3)
        relay=layered_relay.LayeredRelayBP(h,weights,obs_matrix=l,K=16,phase=phase,batch_size=1024,
            num_slots=1,prebuild_bundles=False,dc_pad=int(np.diff(h.indptr).max()),dv_pad=int(np.diff(h.tocsc().indptr).max()),base_seed=12345)
        for off in range(0,len(remaining),1024):
            idx=remaining[off:off+1024]
            syndromes=np.asarray(records[np.ix_(idx,rows)],dtype=np.uint8)
            out=relay.run(syndromes,run_phase2=True)
            words=sp.csr_matrix(np.asarray(out['correction'],np.uint8))
            exact=np.asarray(out['converged'],bool)&np.all(parity(words,h)==syndromes,axis=1)
            prediction[idx]=parity(words,l)
            resolved[idx]=exact
            scores=standardized('T2',np.asarray(words@bins,dtype=np.float64))
            for i in np.flatnonzero(exact & (scores.max(axis=1)>=3.5)):
                offer(idx[i],'T2',words[i].toarray().ravel(),prediction[idx[i]],syndromes[i],scores[i])
        del relay
        gc.collect()
        cp.get_default_memory_pool().free_all_blocks()
    remaining=np.flatnonzero(~resolved)
    if len(remaining):
        cpu = BPEnsemble.for_surgery(model / 'graph.npz')
        for i in remaining:
            syndrome=np.asarray(records[i,rows],np.uint8)
            for stage in ('T3A','T3C','T3D'):
                result = cpu.surgery_stage(stage, first_shot + int(i), syndrome)
                if result['conv']:
                    word=np.zeros(h.shape[1],np.uint8)
                    word[result['correction_support']]=1
                    prediction[i],resolved[i]=result['prediction'],True
                    score=standardized(stage,np.asarray(sp.csr_matrix(word[None])@bins,dtype=np.float64)[0])
                    offer(int(i),stage,word,prediction[i],syndrome,score,True)
                    break
            if not resolved[i]:
                frame=recover(model,np.asarray(records[i],np.uint8),syndrome)
                if frame is not None:prediction[i],resolved[i]=frame,True
    if any(groups):
        for group in groups:
            group.sort(key=lambda r:(min(stage_order.index(r['stage']),5),r['gid'],r['bit']))
        pairs=review_windows(model,h,l,p,groups)
        weights=np.log((1-p)/p).astype(np.float64)
        for gid,flags in pairs.items():
            i=gid-first_shot
            pair=paired_starts(gid,flags,records[i,rows],weights)
            answers=[shared.solve_pair(pair,branch,model,seed_base=20260929,improvement=0.) for branch in (0,1)]
            prediction[i]=min(answers,key=lambda v:v[:2])[2]
    return prediction,resolved
