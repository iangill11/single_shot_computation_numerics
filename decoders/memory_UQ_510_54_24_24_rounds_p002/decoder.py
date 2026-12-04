"""510-qubit full-block memory decoder."""
from __future__ import annotations

from decoders.memory_UQ_510_54_24_24_rounds_p002.belief_propagation import ColorGraph, ColorState, load_inputs, matrices, cpu_audit, ResidualDecoder, QuorumPhase, LayeredQuorumBP
from hashlib import sha256
import json
from pathlib import Path
from functools import cached_property
from decoders.shared.config import GariPipelineConfig
from decoders.shared.bp_ensemble import BPEnsemble
import cupy as cp
import numpy as np
import scipy.sparse as sp
from hashlib import file_digest


# GPU syndrome decoding

def logical_words(bits):
    if bits.ndim!=2 or bits.shape[1]!=54:
        raise ValueError("A complete memory logical word has 54 bits")
    lower=np.packbits(bits,axis=1,bitorder="little")
    return np.pad(lower,((0,0),(0,1))).copy().view("<u8").ravel()

class MemoryPolicy:
    def __init__(self,root,basis,settings):
        self.root=Path(root)
        meta=json.loads((self.root/"inputs/manifest.json").read_text())["cases"][basis]
        for name,digest in [(basis+".npz",meta["graph_sha256"]),(basis+".stim",meta["circuit_sha256"])]:
            if sha256(((self.root/meta["circuit"] if name.endswith(".stim") else self.root/"inputs"/name)).read_bytes()).hexdigest()!=digest:
                raise ValueError(f"Input digest mismatch for {name}")
        data=self.data=load_inputs(root,basis)
        self.h,self.l=matrices(data)
        self.ht=self.h.T.tocsr();self.lt=self.l.T.tocsr()
        self.rows=data["init_rows"]
        self.basis=basis;self.settings=settings
        self.finisher=ResidualDecoder(self.h,self.l)
        self.t2_settings=meta["t2"]
        self.t2=None
        self.witness_checked=set()
        self.states=[]
        for order,size,sp_iters,tau,end in [
            (0,settings["batch"],4,2.5,settings["opening"]),
            (15843,settings["second_batch"],6,3.0,settings["second"]),
        ]:
            topo=ColorGraph(self.h,self.l,data,order)
            state=ColorState(topo,size,sp_iters=sp_iters,tau=tau,alpha=.90 if basis=="X" else .99)
            self.states.append((state,state.capture(0,end)))

    def compact(self,packed):
        if packed.ndim!=2 or packed.shape[1]!=2040 or packed.dtype!=np.uint8:
            raise ValueError("Expected the full 16,320-bit circuit syndrome")
        return np.unpackbits(packed,axis=1,bitorder="little")[:,self.rows]

    def colored(self,state_index,packed,ids,stage,word):
        state,graph=self.states[state_index]
        limit=self.settings["opening_limit" if state_index==0 else "second_limit"]
        for start in range(0,len(ids),state.batch):
            selected=ids[start:start+state.batch]
            n=len(selected)
            synd=self.compact(packed[selected])
            if n!=state.batch:
                synd=np.pad(synd,((0,state.batch-n),(0,0)))
            state.set_syndrome(synd)

            exact,prediction=state.run(graph)
            base=logical_words(prediction[:n])
            if state_index not in self.witness_checked:
                w=min(8,n)
                cpu_audit(self.h,self.l,synd[:w],state.corrected_bits(w),
                          dict(converged=exact[:w],prediction=prediction[:w]))
                self.witness_checked.add(state_index)

            missing=np.flatnonzero(~exact[:n])
            resolved=exact[:n].copy()
            if len(missing):
                # Transfer the packed 8,500-bit residual, then recheck every
                # proposed edit against all rows of the original fault matrix.
                residual=cp.asnumpy(state.audit.residual).T[missing]
                counts,_,delta=self.finisher.solve(residual,limit)
                good=counts>=0
                chosen=missing[good]
                base[chosen]^=delta[good]
                resolved[chosen]=True
                stage[selected[chosen]]=2+2*state_index
            stage[selected[exact[:n]]]=1+2*state_index
            word[selected[resolved]]=base[resolved]


    def full_check_relay(self):
        if self.t2 is None:
            cfg=self.t2_settings
            phase=QuorumPhase(
                "full_check_relay",cfg["priors"],num_sets=cfg["num_sets"],leg_max_iter=cfg["leg_iterations"],
                gamma0=cfg["gamma0"],gamma0_iters=cfg["gamma0_iterations"],
                gamma_center=cfg["gamma_center"],gamma_width=cfg["gamma_width"],
                alpha=cfg["alpha"],alpha_const=cfg["alpha_constant"],tau=cfg["tau"],quorum=cfg["quorum"],
            )
            p=self.data["probs"]
            self.t2=LayeredQuorumBP(
                self.h,np.log((1-p)/p).astype("f4"),obs_matrix=self.l,K=cfg["k"],phase=phase,
                batch_size=cfg["inner_batch_size"],num_slots=cfg["num_slots"],prebuild_bundles=False,
                dc_pad=int(self.data["dc_pad"]),dv_pad=int(self.data["dv_pad"]),
                n_warps=cfg["n_warps"],base_seed=12345,
            )
        return self.t2

    def relay(self,packed,ids,stage,word):
        if not len(ids):
            return
        decoder=self.full_check_relay()
        batch=self.t2_settings["outer_batch_size"]
        for start in range(0,len(ids),batch):
            selected=ids[start:start+batch]
            synd=self.compact(packed[selected])
            raw=decoder.run(synd)
            corr=sp.csr_matrix(np.asarray(raw["correction"],dtype="u1"))
            verified=np.all((corr@self.ht).toarray()%2==synd,axis=1)
            accepted=np.asarray(raw["converged"],bool)
            if np.any(accepted&~verified):
                raise ValueError("Layered BP returned a correction with the wrong syndrome")
            pred=logical_words((corr@self.lt).toarray()%2)
            stage[selected[accepted]]=5
            word[selected[accepted]]=pred[accepted]

    def decode(self,packed):
        count=len(packed)
        stage=np.zeros(count,"u1");word=np.zeros(count,"<u8")
        self.colored(0,packed,np.arange(count),stage,word)
        self.colored(1,packed,np.flatnonzero(stage==0),stage,word)
        self.relay(packed,np.flatnonzero(stage==0),stage,word)
        return stage,word

    @cached_property
    def cpu_ensemble(self):
        settings = json.loads((self.root / "inputs/ensemble_settings.json").read_text())[self.basis]
        manifest = json.loads((self.root / "inputs/manifest.json").read_text())["cases"][self.basis]
        matrix = self.root / "dem" / (manifest["stem"] + "_gari_matrices.npz")
        with matrix.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != manifest["gari_sha256"]:
                raise ValueError("Full GARI matrix checksum mismatch")
        return BPEnsemble(matrix, GariPipelineConfig(**settings))


# Detector-record interface

def predict(model_dir, detectors, first_shot=0):
    """Return the 54 predicted logical bits and a resolution mask for each full syndrome."""
    root = Path(model_dir)
    settings = json.loads((root / 'settings.json').read_text())
    basis = settings['basis']
    model = MemoryPolicy(root, basis, settings['policy'])
    predictions = np.zeros((len(detectors), 54), dtype=np.uint8)
    resolved = np.zeros(len(detectors), dtype=bool)
    for start in range(0, len(detectors), 32768):
        block = detectors[start:start + 32768]
        packed = np.packbits(block, axis=1, bitorder='little')
        stage, words = model.decode(packed)
        for i in np.flatnonzero(stage == 0):
            prediction = model.cpu_ensemble.decode(block[i], first_shot + start + int(i))
            if prediction is not None:
                stage[i], words[i] = 6, logical_words(prediction[None, :])[0]
        stop = start + len(block)
        predictions[start:stop] = np.unpackbits(words.astype('<u8').view('u1').reshape(-1, 8), axis=1, bitorder='little')[:, :54]
        resolved[start:stop] = stage != 0
    return predictions, resolved
