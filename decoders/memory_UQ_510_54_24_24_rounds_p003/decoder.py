"""24-round, 510-qubit full-block memory decoding at p = 0.003."""
import json
from functools import cached_property
from pathlib import Path
import cupy as cp
import cupyx.scipy.sparse as cusp
import numpy as np
from decoders.memory_UQ_306_54_18_18_rounds_p003.belief_propagation import FloodingBP, QuorumPhase, LayeredQuorumBP
from decoders.shared.config import GariPipelineConfig
from decoders.shared.bp_ensemble import BPEnsemble, initialization_graph
from decoders.memory_UQ_510_54_24_24_rounds_p003.relay_repair import resolve

def _seed32(*parts) -> int:
    """Derive a 32-bit seed for NumPy and the C BP kernel from the four-byte BLAKE2b digest of the pipe-separated inputs."""
    import hashlib
    b = b"|".join(str(p).encode() for p in parts)
    return int.from_bytes(hashlib.blake2b(b, digest_size=4).digest(), "big")

class Decoder:
    def __init__(self, model_dir):
        self.root = Path(model_dir)
        settings = json.loads((self.root / "settings.json").read_text())
        self.basis = settings["basis"]
        self.cfg = GariPipelineConfig(stem=self.root.name, **settings["parameters"])
        h,l,p,self.rows,_,self.dc,self.dv = initialization_graph(self.root/"physical.npz", self.root/"gari.npz")
        self.graph = h,l,p,self.rows
        self.llr = np.log((1-p)/p).astype(np.float32)
        self.h_gpu,self.l_gpu = (cusp.csr_matrix(matrix.astype(np.float32)) for matrix in (h,l))

    def flooding(self, relay=False):
        cfg = self.cfg
        prefix = "t1_relay_" if relay else "t1_"
        def value(name):
            return getattr(cfg,prefix+name)
        return FloodingBP(self.graph[0],self.llr,schedule="layered",
            n_iters=value("n_iters"),alpha_schedule="ramp",alpha_max=value("alpha_max"),
            alpha_tau=value("alpha_tau"),K=value("k"),algorithm=value("algorithm"),
            hybrid_sp_iters=value("hybrid_sp_iters"),fast_var_resync=True,var_nwy=value("var_nwy"),
            n_legs=cfg.t1_relay_n_legs if relay else 1,dc_pad=self.dc,dv_pad=self.dv)

    @cached_property
    def primary(self):
        return self.flooding()

    @cached_property
    def relay(self):
        return self.flooding(relay=True)

    @cached_property
    def layered(self):
        c=self.cfg
        phase=QuorumPhase("layered_quorum",list(c.t2_priors),num_sets=c.t2_num_sets,leg_max_iter=c.t2_leg_max_iter,
            gamma0=c.t2_gamma0,gamma0_iters=c.t2_gamma0_iters,gamma_center=c.t2_gamma_center,
            gamma_width=c.t2_gamma_width,alpha=c.t2_alpha,alpha_const=c.t2_alpha_const,tau=c.t2_tau,quorum=c.t2_quorum)
        return LayeredQuorumBP(self.graph[0],self.llr,obs_matrix=self.graph[1],K=c.t2_k,phase=phase,
            batch_size=c.t2_batch_size,num_slots=c.t2_num_slots,prebuild_bundles=False,
            dc_pad=self.dc,dv_pad=self.dv,n_warps=c.t2_n_warps,base_seed=c.t2_relay_base_seed)

    @cached_property
    def cpu_ensemble(self):
        return BPEnsemble(self.root / "gari.npz", self.cfg)

    def cpu(self, bits, gid):
        prediction = self.cpu_ensemble.decode(bits, gid, third_tier=False)
        if prediction is not None:
            return prediction
        return resolve(self.basis,gid,bits,self.root,self.graph)

    def cohort(self, records, first_shot):
        c=self.cfg
        frame=np.zeros((len(records),54),np.uint8)
        good=np.zeros(len(records),bool)
        def apply(indices, width, mode, attempt=0):
            for number,start in enumerate(range(0,len(indices),width)):
                ids=indices[start:start+width]
                syndromes=np.zeros((width,len(self.rows)),np.uint8)
                syndromes[:len(ids)]=records[np.ix_(ids,self.rows)]
                if mode=="layered":
                    result=self.layered.run(syndromes,run_phase2=True)
                    corr=cp.asarray(result["correction"][:len(ids)],dtype=cp.float32)
                else:
                    if mode=="relay":
                        seed=_seed32(c.base_seed,first_shot//100000,attempt,number,"t1-selective-relay")
                        result=self.relay.run(syndromes,seed=seed,return_device_correction=True)
                    else:
                        result=self.primary.run(syndromes,return_device_correction=True)
                    corr=result["correction_device"][:len(ids)].astype(cp.float32)
                accepted=np.asarray(result["converged"],dtype=bool)[:len(ids)].copy()
                if mode!="primary":
                    check=((self.h_gpu@corr.T).astype(cp.uint8)&1).T
                    accepted &= cp.asnumpy(cp.all(check==cp.asarray(syndromes[:len(ids)]),axis=1))
                words=cp.asnumpy(((self.l_gpu@corr.T).astype(cp.uint8)&1).T)
                frame[ids[accepted]]=words[accepted]
                good[ids[accepted]]=True
        apply(np.arange(len(records)),c.t1_shots_per_batch,"primary")
        for attempt in range(c.t1_relay_attempts):
            apply(np.flatnonzero(~good),c.t1_relay_batch_size,"relay",attempt)
        apply(np.flatnonzero(~good),max(c.t2_shots_per_batch,c.t2_batch_size),"layered")
        for i in np.flatnonzero(~good):
            word=self.cpu(records[i],first_shot+int(i))
            if word is not None:
                frame[i],good[i]=word,True
        return frame,good

def predict(model_dir,detectors,first_shot=0):
    if first_shot % 100000:
        raise ValueError("This decoder requires a 100,000-shot cohort boundary")
    model=Decoder(model_dir)
    frame=np.zeros((len(detectors),54),np.uint8)
    good=np.zeros(len(detectors),bool)
    for start in range(0,len(detectors),100000):
        stop=min(len(detectors),start+100000)
        frame[start:stop],good[start:stop]=model.cohort(detectors[start:stop],first_shot+start)
    return frame,good
