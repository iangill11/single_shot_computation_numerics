"""306-qubit full-block memory decoder."""
from __future__ import annotations

from decoders.memory_UQ_306_54_18_18_rounds_p001.belief_propagation import DeltaLayered, matrices, QuorumPhase, LayeredQuorumBP, FloodingBP
from pathlib import Path
import json
import numpy as np
import cupy as cp
import hashlib
import os
from decoders.shared.config import GariPipelineConfig
from decoders.shared.bp_ensemble import BPEnsemble, initialization_graph


# GPU syndrome decoding

AUDIT_SOURCE=r'''
extern "C" __global__ void audit_corr(const int* ptr,const int* cols,
const unsigned char* corr,const unsigned char* synd,int* res,int B) {
 int c=blockIdx.x,b=blockIdx.y*blockDim.x+threadIdx.x;if(b>=B)return;
 int v=synd[(long long)c*B+b];
 for(int e=ptr[c];e<ptr[c+1];e++)v^=corr[(long long)cols[e]*B+b];
 if(v)atomicAdd(res+b,1);
}
extern "C" __global__ void audit_logical(const int* ptr,const int* cols,
const unsigned char* corr,unsigned char* pred,int B) {
 int q=blockIdx.x,b=blockIdx.y*blockDim.x+threadIdx.x;if(b>=B)return;int v=0;
 for(int e=ptr[q];e<ptr[q+1];e++)v^=corr[(long long)cols[e]*B+b];
 pred[(long long)q*B+b]=v;
}
'''

class Decoder:
    def __init__(self,root,basis,plan):
        self.basis=basis;self.plan=plan;self.batch=plan['batch_shots'];self.root=Path(root)
        self.data=dict(np.load(self.root/'inputs'/f'{basis}.npz'))
        self.H,self.L=matrices(self.data);self.idx=self.data['init_idx']
        p=self.data['probs'];self.llr=np.log((1-p)/p).astype(np.float32)
        self.ordered_data=dict(np.load(self.root/'ordered_inputs'/f'{basis}.npz'))
        self.oH,self.oL=matrices(self.ordered_data)
        assert np.array_equal(self.ordered_data['init_idx'],self.idx)
        p=self.ordered_data['probs'];self.ollr=np.log((1-p)/p).astype(np.float32)
        args=dict(layers=128,sp_iters=2,ramp=2.,parallel_warps=32,half_messages=True,fast_tanh=True)
        self.parent=DeltaLayered(self.data,batch=self.batch,iterations=5,**args)
        self.cont=DeltaLayered(self.data,batch=256,iterations=3,iteration_start=5,reset=False,**args)
        self.deep=DeltaLayered(self.data,batch=128,iterations=12,iteration_start=8,reset=False,**args)
        self.hp=cp.asarray(self.H.indptr);self.hc=cp.asarray(self.H.indices)
        self.lp=cp.asarray(self.L.indptr);self.lc=cp.asarray(self.L.indices)
        self.ohp=cp.asarray(self.oH.indptr);self.ohc=cp.asarray(self.oH.indices)
        self.olp=cp.asarray(self.oL.indptr);self.olc=cp.asarray(self.oL.indices)
        module=cp.RawModule(code=AUDIT_SOURCE)
        self.audit_corr=module.get_function('audit_corr');self.audit_logical=module.get_function('audit_logical')
        self.t2=None;self.full_check_bp=None;self.verified_stages=set();self.continuation_verified=False

    @staticmethod
    def corr_getter(node):
        def get(indices):
            ii=cp.asarray(np.asarray(indices,dtype=np.int32))
            return cp.asnumpy((node.post[:,ii]<0).T.astype(cp.uint8))
        return get

    def front(self,synd,consume,check_stop):
        """consume observes outputs or raises; it cannot change acceptance/routing."""
        result=self.parent.run(synd)
        consume('T1_initial',np.arange(len(synd)),result,self.corr_getter(self.parent))
        rejected=np.flatnonzero(~result['converged'])
        for k in range(0,len(rejected),256):
            check_stop();indices=rejected[k:k+256]
            rescue=self.cont.continue_from(self.parent,indices)
            consume('T1_continuation',indices,rescue,self.corr_getter(self.cont))
            remaining=np.flatnonzero(~rescue['converged'])
            for j in range(0,len(remaining),128):
                check_stop();sub=remaining[j:j+128]
                last=self.deep.continue_from(self.cont,sub)
                consume('T1_deep',indices[sub],last,self.corr_getter(self.deep))
                rescue['converged'][sub]=last['converged'];rescue['prediction'][sub]=last['prediction']
            result['converged'][indices]=rescue['converged'];result['prediction'][indices]=rescue['prediction']
        return result

    def check_output(self,stage,synd,result,get_corr):
        """Cross-check up to 16 GPU predictions and syndrome flags on the CPU the first time each stage returns."""
        if stage in self.verified_stages:return
        n=min(16,len(result['converged']));corr=get_corr(np.arange(n))
        original=stage in ['T1_full_check','T2']
        H,L=(self.oH,self.oL) if original else (self.H,self.L)
        exact=np.all((H@corr.T).T%2==synd[:n],axis=1)
        pred=(L@corr.T).T%2
        if not np.array_equal(pred,result['prediction'][:n]):raise ValueError(stage+' CPU/GPU logical mismatch')
        if stage.startswith('T1'):
            if not np.array_equal(exact,result['converged'][:n]):raise ValueError(stage+' CPU/GPU syndrome mismatch')
        else:
            if not np.array_equal(exact,result['exact'][:n]):raise ValueError(stage+' CPU/GPU syndrome mismatch')
        self.verified_stages.add(stage)

    def relay(self,synd):
        key='t2';decoder=getattr(self,key)
        if decoder is None:
            phase=QuorumPhase('full_check_relay',[(1.,0.)],num_sets=12,leg_max_iter=40,gamma0=.1,gamma0_iters=20 if self.basis=='X' else 40,gamma_center=.21,gamma_width=.9,alpha=1.,alpha_const=True,tau=5.,quorum=3)
            batch=256 if self.basis=='X' else 512;seed=12345
            decoder=LayeredQuorumBP(self.oH,self.ollr,obs_matrix=self.oL,K=32,phase=phase,batch_size=batch,num_slots=1,prebuild_bundles=False,dc_pad=int(np.diff(self.oH.indptr).max()),dv_pad=24,n_warps=8,base_seed=seed)
            setattr(self,key,decoder)
        raw=decoder.run(synd);corr=raw['correction'];B=len(synd)
        cg=cp.asarray(np.ascontiguousarray(corr.T));sg=cp.asarray(np.ascontiguousarray(synd.T))
        residual=cp.zeros(B,cp.int32);pred=cp.empty((54,B),cp.uint8)
        self.audit_corr((self.oH.shape[0],(B+127)//128),(128,),(self.ohp,self.ohc,cg,sg,residual,np.int32(B)))
        self.audit_logical((54,(B+127)//128),(128,),(self.olp,self.olc,cg,pred,np.int32(B)))
        return dict(converged=raw['converged'],prediction=cp.asnumpy(pred).T,exact=cp.asnumpy(residual)==0,correction=corr)

    def full_check_front(self,synd):
        """Decode pending syndromes in full-column order."""
        if self.full_check_bp is None:
            cfg=json.loads((self.root/'ensemble_settings.json').read_text())[self.basis]
            self.full_check_bp=FloodingBP(self.oH,self.ollr,
                schedule='layered',n_iters=cfg['t1_n_iters'],alpha_schedule='ramp',
                alpha_max=cfg['t1_alpha_max'],alpha_tau=cfg['t1_alpha_tau'],K=cfg['t1_k'],
                algorithm=cfg['t1_algorithm'],hybrid_sp_iters=cfg['t1_hybrid_sp_iters'],
                fast_var_resync=True,var_nwy=cfg['t1_var_nwy'],n_legs=1,
                dc_pad=int(np.diff(self.oH.indptr).max()),dv_pad=24)
        if len(synd)!=2048:raise ValueError('Full-check BP uses fixed 2048-row batches')
        raw=self.full_check_bp.run(synd,return_device_correction=True)
        corr=raw['correction_device'];B=len(synd)
        residual=cp.zeros(B,cp.int32);pred=cp.empty((54,B),cp.uint8)
        cg=cp.ascontiguousarray(corr.T);sg=cp.asarray(np.ascontiguousarray(synd.T))
        self.audit_corr((self.oH.shape[0],(B+127)//128),(128,),(self.ohp,self.ohc,cg,sg,residual,np.int32(B)))
        self.audit_logical((54,(B+127)//128),(128,),(self.olp,self.olc,cg,pred,np.int32(B)))
        def get_corr(ii):return cp.asnumpy(corr[cp.asarray(ii,dtype=cp.int32)])
        return dict(converged=raw['converged'],prediction=cp.asnumpy(pred).T,exact=cp.asnumpy(residual)==0),get_corr


# CPU ensemble and logical prediction

def matrix_directory(root):
    """Expand the two numeric arrays on first CPU referral, into a process-safe cache."""
    import fcntl
    import shutil
    import tempfile
    import zipfile
    volume = Path(root) / 'matrices.zip'
    with volume.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    cache = Path(os.environ.get('QEC_DECODER_CACHE', Path.home() / '.cache/qec-decoders'))
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / digest
    with (cache / (digest + '.lock')).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not target.is_dir():
            with tempfile.TemporaryDirectory(dir=cache) as scratch, zipfile.ZipFile(volume) as bundle:
                folder = Path(scratch) / 'models'
                dem = folder / 'dem'
                dem.mkdir(parents=True)
                for item in bundle.infolist():
                    if Path(item.filename).name != item.filename or not item.filename.endswith('_matrices.npz'):
                        raise ValueError('Unexpected entry in matrix bundle')
                    with bundle.open(item) as source, (dem / item.filename).open('wb') as dest:
                        shutil.copyfileobj(source, dest)
                folder.rename(target)
    return target


def initialize(root,full_model,basis,plan):
    cfg=GariPipelineConfig(**json.loads((Path(root)/'ensemble_settings.json').read_text())[basis])
    meta=plan['full_matrices'][basis];path=Path(full_model)/meta['path']
    if hashlib.sha256(path.read_bytes()).hexdigest()!=meta['sha256']:raise ValueError('Full-check GARI input hash mismatch')
    # Verify the column ordering used to compare physical corrections.
    full=Path(full_model)/'dem'/(cfg.stem+'_matrices.npz')
    H,L,probs,idx,width,dc,dv=initialization_graph(str(full),str(path))
    d=dict(np.load(Path(root)/'ordered_inputs'/f'{basis}.npz'))
    for matrix,prefix in [(H,'h'),(L,'l')]:
        assert tuple(matrix.shape)==tuple(d[prefix+'_shape'])
        assert np.array_equal(matrix.indptr,d[prefix+'_indptr'])
        assert np.array_equal(matrix.indices,d[prefix+'_indices'])
    assert np.array_equal(idx,d['init_idx'])
    assert np.allclose(probs,d['probs'],rtol=0,atol=1e-15)
    assert np.array_equal(np.log((1-probs)/probs).astype(np.float32),np.log((1-d['probs'])/d['probs']).astype(np.float32))
    return BPEnsemble(path, cfg), (H, L, probs, idx)


def decode_tail(ensemble, compact, bits, gid):
    prediction = ensemble.decode(bits, gid)
    if prediction is not None:
        return prediction
    from decoders.shared.parity_ip import _solve_ip_gurobi
    H,L,probs,idx=compact;s=bits[idx]
    clipped=np.clip(probs,1e-300,0.5-1e-12)
    llr=np.log((1-clipped)/clipped)
    ip=_solve_ip_gurobi(H,np.abs(llr),s,L,time_limit=ensemble.cfg.t3f_ip_full_time_limit_s)
    accepted=bool(ip['has_solution'] and (ip['status_name']=='OPTIMAL' or (ip['mip_gap'] is not None and ip['mip_gap']<ensemble.cfg.t3f_ip_full_gap_threshold)))
    if not accepted:
        return None
    correction = ip['x'].astype(np.uint8)
    if not np.array_equal(H @ correction.astype(np.int32) % 2, s):
        raise ValueError("Invalid IP syndrome correction")
    return np.asarray(L @ correction.astype(np.int32) % 2).ravel().astype(np.uint8)


# Detector-record interface

def predict(model_dir, detectors, first_shot=0):
    """Run the compact-check front, the full-check relay, and the syndrome-constrained tail."""
    root = Path(model_dir)
    plan = json.loads((root / 'settings.json').read_text())
    basis = plan['basis']
    decoder = Decoder(root, basis, plan)
    tail = None
    predictions = np.zeros((len(detectors), 54), dtype=np.uint8)
    resolved = np.zeros(len(detectors), dtype=bool)

    def accept(ids, result):
        exact = result['converged'][:len(ids)]
        if 'exact' in result and not np.all(result['exact'][:len(ids)][exact]):
            raise ValueError('Invalid syndrome in a converged BP decision')
        predictions[ids[exact]] = result['prediction'][:len(ids)][exact]
        resolved[ids[exact]] = True

    for start in range(0, len(detectors), plan['chunk_shots']):
        stop = min(start + plan['chunk_shots'], len(detectors))
        ids = np.arange(start, stop)
        for label, width in [('compact', plan['batch_shots']), ('full', 2048), ('relay', 256 if basis == 'X' else 512)]:
            pending = ids[~resolved[ids]]
            for lo in range(0, len(pending), width):
                rows = pending[lo:lo + width]
                padded = np.resize(rows, width)
                syndrome = np.ascontiguousarray(detectors[padded][:, decoder.idx], dtype=np.uint8)
                if label == 'compact':
                    def check(stage, indices, result, correction):
                        decoder.check_output(stage, syndrome[indices], result, correction)
                    result = decoder.front(syndrome, check, lambda: None)
                elif label == 'full':
                    result, correction = decoder.full_check_front(syndrome)
                    decoder.check_output('T1_full_check', syndrome, result, correction)
                else:
                    result = decoder.relay(syndrome)
                    decoder.check_output('T2', syndrome, result, lambda ii: result['correction'][ii])
                accept(rows, result)
        for i in ids[~resolved[ids]]:
            if tail is None:
                tail = initialize(root, matrix_directory(root), basis, plan)
            prediction = decode_tail(*tail, detectors[i], first_shot + int(i))
            if prediction is not None:
                predictions[i], resolved[i] = prediction, True
    return predictions, resolved
