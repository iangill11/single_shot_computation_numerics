"""Full graph ambiguity resolution from 64 independently seeded relay members."""
import numpy as np,scipy.sparse as sp,hashlib,gc

SCHEDULES = (
    # name, repeats, scale, noise, sets, Tr, g0, T0, center, width, alpha, const, tau
    (
        "n2_tight_many", 32, 1.16, 0.055, 160, 40,
        0.18, 90, 0.38, 0.50, 0.94, True, 8.0,
    ),
    (
        "n2_basin_noise_b", 32, 1.02, 0.125, 184, 38,
        0.13, 88, 0.31, 0.82, 0.89, False, 24.0,
    ),
)

def _csr(saved, prefix: str):
    import numpy as np
    import scipy.sparse as sp

    return sp.csr_matrix(
        (
            saved[f"{prefix}_data"],
            saved[f"{prefix}_indices"],
            saved[f"{prefix}_indptr"],
        ),
        shape=tuple(saved[f"{prefix}_shape"]),
        dtype=np.uint8,
    )

def _seed32(*parts: object) -> int:
    digest = hashlib.blake2s(
        "|".join(map(str, parts)).encode("utf-8"), digest_size=4
    ).digest()
    return int.from_bytes(digest, "little")

def recover(model,full_syn,selected_syn):
    import cupy as cp
    from decoders.shared.gari import LayeredQuorumBP,QuorumPhase
    with np.load(model/'full_gari.npz') as z:
        h=_csr(z,'h');l=_csr(z,'l');probs=z['probs']
        relevant=z['gari_relevant_rows'];priors=z['gari_relevant_priors']
        bounds=z['gari_col_block_bounds'];nd=int(z['gari_n_detectors'])
        layers0=z['gari_layers'];dc=int(z['dc_pad']);dv=int(z['dv_pad'])
    with np.load(model/'permutation.npz') as z:perm=z['permutation']
    with np.load(model/'graph.npz') as z:
        def mat(k):return sp.csc_matrix((z[k+'_data'],z[k+'_indices'],z[k+'_indptr']),shape=tuple(z[k+'_shape']),dtype=np.uint8).tocsr()
        hp,lp,pp=mat('h'),mat('l'),z['probs'].copy()
    lo,hi=map(int,bounds[4:6]);weights=np.log((1-pp)/pp)
    assert np.allclose(priors,pp[perm],rtol=1e-11,atol=1e-15)
    llr=np.log((1-probs)/probs).astype(np.float32)
    weight_llr=np.zeros(h.shape[1],np.float32)
    weight_llr[lo:hi]=np.abs(np.log((1-priors)/priors)).astype(np.float32)
    db=np.linspace(int(layers0[2,0]),int(layers0[2,1]),65,dtype=np.int64)
    layers=[tuple(map(int,r)) for r in layers0[:2]]+[(int(a),int(b)) for a,b in zip(db[:-1],db[1:]) if b>a]
    assert np.array_equal(full_syn[relevant],selected_syn)
    target=np.zeros(h.shape[0],np.uint8);target[:nd]=full_syn
    members=[]
    for spec in SCHEDULES:
        name,repeats,scale,noise,sets,iters,g0,t0,center,width,alpha,const,tau=spec
        phase=QuorumPhase('GARI_'+name,[(scale,noise)],num_sets=sets,leg_max_iter=iters,
            gamma0=g0,gamma0_iters=t0,gamma_center=center,gamma_width=width,alpha=alpha,
            alpha_const=const,tau=tau,quorum=1)
        dec=LayeredQuorumBP(h,llr,obs_matrix=l,K=64,phase=phase,batch_size=16,
            dc_pad=dc,dv_pad=dv,base_seed=_seed32('full-gari-relay',name),
            rebatch=True,num_slots=1,n_warps=32,conv_rows=relevant,weight_llr=weight_llr,layers=layers)
        result=dec.run(np.repeat(target[None,:],repeats,axis=0),run_phase2=True)
        cp.cuda.Stream.null.synchronize()
        for mi,correction in enumerate(np.asarray(result['correction'],np.uint8)):
            answer=np.zeros(hi-lo,np.uint8);answer[perm]=correction[lo:hi]
            res=(np.asarray(hp@answer.astype(np.int32)).ravel()%2)^selected_syn
            obs=np.asarray(lp@answer.astype(np.int32)).ravel()%2
            allres=(np.asarray(h@correction.astype(np.int32)).ravel()%2)^target
            members.append(dict(name=f'{name}_m{mi:03d}',syndrome_residual=int(res.sum()),
                full_gari_residual=int(allres.sum()),answer_weight=int(answer.sum()),
                answer_llr_cost=float(weights@answer),correction_support=np.flatnonzero(answer).tolist(),
                predicted_observables=obs.tolist()))
        del dec,result;gc.collect();cp.get_default_memory_pool().free_all_blocks()
    assert len(members)==64
    chosen=min((x for x in members if x['syndrome_residual']==0),
        key=lambda x:(x['answer_llr_cost'],x['answer_weight'],x['name']),default=None)
    return None if chosen is None else chosen['predicted_observables']
