"""Single-Y surgery in the Z basis."""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import time
import types

import numpy as np
import scipy.sparse as sp

from decoders.shared.bp_ensemble import BPEnsemble
from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init import decoder as shared_review
from decoders.path_graph_single_Y_UQ_306_54_18_Z_init.half_state import FloodingBP as ShortDecoder


# Graph construction

OUTER_BATCH = 1376

RESCUE_BATCH = 128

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
        if collect_slots:slots.append(np.arange(actual,dtype=np.int32))
        calls+=1;padded+=cap-actual
    return dict(exact=np.concatenate(exact)if exact else np.empty(0,bool),internal=np.concatenate(internal)if internal else np.empty(0,bool),observables=np.concatenate(observables)if observables else np.empty((0,runtime['nobs']),np.uint8),slots=np.concatenate(slots)if slots else np.empty(0,np.int32),calls=calls,padded=padded,timing=timing)

def build_rescues(h, l, probabilities, random_rows, degree_rows):
    import cupy as cp
    import cupyx.scipy.sparse as cusp
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init.flooding_bp import FloodingBP
    channel = np.log((1 - probabilities) / probabilities).astype(np.float32)

    def make(label, rows, iters, hybrid, capacity):
        matrix = h[rows].tocsr()
        assert matrix.nnz * capacity < 2 ** 31
        decoder = FloodingBP(matrix, channel, schedule='layered', n_iters=iters, alpha_schedule='ramp', alpha_max=0.99, alpha_tau=4.0, K=128, algorithm='hybrid', hybrid_sp_iters=hybrid, fast_var_resync=True, var_nwy=4, n_legs=1, dc_pad=int(np.diff(matrix.indptr).max()), dv_pad=int(np.diff(matrix.tocsc().indptr).max()), verbose=False)
        return dict(label=label, rows=rows, decoder=decoder, capacity=capacity)
    stages = [make('T1R1', random_rows, 15, 10, RESCUE_BATCH), make('T1R2', degree_rows, 15, 10, RESCUE_BATCH), make('T1R3', np.arange(h.shape[0]), 15, 10, RESCUE_BATCH)]
    runtime = dict(stages=stages, h_gpu=cusp.csr_matrix(h.astype(np.float32)), l_gpu=cusp.csr_matrix(l.astype(np.float32)), nobs=l.shape[0])
    zero = np.zeros((OUTER_BATCH, h.shape[0]), np.uint8)
    for stage in stages:
        n = stage['capacity']
        r = run_stage(runtime, stage, zero[:n], np.arange(n), collect_slots=False)
        assert r['exact'].all() and r['internal'].all() and (not r['observables'].any())
    return runtime


# Encoded first pass

def buffer_rows(actual, capacity=1024):
    assert capacity == 1024 and 0 < actual <= capacity
    return max(32, 1 << (actual - 1).bit_length())





def csr(z,k):return sp.csr_matrix((z[k+'_data'],z[k+'_indices'],z[k+'_indptr']),shape=tuple(z[k+'_shape']))

def build_first_pass(h,l,p,graph_dir,manifest):
    import cupy as cp
    started=time.monotonic()
    with np.load(Path(graph_dir)/'mapping.npz') as z:
        mapping={k:z[k].copy() for k in z.files}
    with np.load(Path(graph_dir)/'answer.npz') as z:
        ha,pa=csr(z,'h'),z['probs'].copy()
    io=types.SimpleNamespace(h=ha)
    llr=np.log((1-pa)/pa).astype(np.float32)
    decoder=ShortDecoder(ha,llr,schedule="layered",n_iters=4,K=128,n_legs=1,alpha_schedule="ramp",
        alpha_max=1.,alpha_tau=2.,algorithm="hybrid",hybrid_sp_iters=1,offset=0.,fast_var_resync=True,
        var_nwy=8,dc_pad=int(np.diff(ha.indptr).max()),dv_pad=int(np.diff(ha.tocsc().indptr).max()),
        return_posterior=False,base_seed=202611061800,verbose=False)
    decoder._apply_delta.compile()
    # Cache the graph capture shapes.
    decoder._get_or_build_graph(1024)
    cp.cuda.Stream.null.synchronize()
    stage={'label':'T1F','hybrid_first_pass':True,'rows':mapping['a_rows_from_b'],'capacity':1024,'io':io,'decoder':decoder,'b_to_a_gpu':cp.asarray(mapping['b_to_a_columns']),'mapping':mapping,'buffer_rows':buffer_rows,'setup_seconds':time.monotonic()-started,'capture_timers':{'BP_seconds':0.,'syndrome_and_initial_score_seconds':0.,'pack_and_D2H_seconds':0.,'input_H2D_seconds':0.,'graph_shape_setup_seconds':0.}}
    return stage

def capture_first_pass(rt,stage,syndromes,indices):
    import cupy as cp
    assert stage['hybrid_first_pass']and stage['label']=='T1F'
    io=stage['io'];d=stage['decoder'];timers=stage['capture_timers'];rows=stage['rows']
    for start in range(0,len(indices),1024):
        ids=np.asarray(indices[start:start+1024],np.int64);U=len(ids);B=stage['buffer_rows'](U,1024)
        authoritative=np.ascontiguousarray(syndromes[ids]);native=np.ascontiguousarray(authoritative[:,rows])
        inputs=np.zeros((B,io.h.shape[0]),np.uint8);inputs[:U]=native
        cp.cuda.Stream.null.synchronize();tick=time.monotonic();bundle=d._get_or_build_graph(B);cp.cuda.Stream.null.synchronize();timers['graph_shape_setup_seconds']+=time.monotonic()-tick
        tick=time.monotonic();bundle.synd[...]=cp.ascontiguousarray(cp.asarray(inputs).T);cp.cuda.Stream.null.synchronize();timers['input_H2D_seconds']+=time.monotonic()-tick
        tick=time.monotonic();bundle.graph.launch();cp.cuda.Stream.null.synchronize();timers['BP_seconds']+=time.monotonic()-tick
        assert bool(cp.asnumpy(cp.all(cp.isfinite(bundle.posterior)))),'Non-finite exact-A state'
        native_accepted=bundle.residual[:U]==0
        tick=time.monotonic()
        # A→B is an exact column permutation, applied on GPU before packing.
        correction=cp.ascontiguousarray(bundle.correction[stage['b_to_a_gpu'],:U])
        correction_f32=correction.astype(cp.float32)
        replay=((rt.t1['h_gpu']@correction_f32).astype(cp.uint8)&1).T
        exact=cp.all(replay==cp.asarray(authoritative),axis=1)
        assert bool(cp.asnumpy(cp.all((~native_accepted)|exact))),'Accepted correction fails the full parity check in representation B'
        accepted=native_accepted&exact
        prediction=((rt.t1['l_gpu']@correction_f32).astype(cp.uint8)&1).T
        scores=cp.empty(U,cp.float32)
        rt.t1['score_kernel']((U,),(256,),(correction,np.int64(correction.strides[0]//correction.itemsize),rt.t1['score_weights'],np.int32(rt.h.shape[1]),scores))
        cp.cuda.Stream.null.synchronize();timers['syndrome_and_initial_score_seconds']+=time.monotonic()-tick
        tick=time.monotonic();take=cp.asnumpy(cp.flatnonzero(accepted)).astype(np.int64,copy=False)
        if not len(take):
            cp.cuda.Stream.null.synchronize();timers['pack_and_D2H_seconds']+=time.monotonic()-tick
            continue
        packed=cp.empty((len(take),(rt.h.shape[1]+7)//8),cp.uint8)
        rt.t1['pack_kernel'](((packed.shape[1]+255)//256,len(take)),(256,),
            (correction,np.int64(correction.strides[0]//correction.itemsize),np.int32(rt.h.shape[1]),cp.asarray(take,np.int64),np.int32(len(take)),packed))
        hit_ids=ids[take];packed_host=cp.asnumpy(packed);pred_host=cp.asnumpy(prediction[take]);score_host=cp.asnumpy(scores[take])
        cp.cuda.Stream.null.synchronize();timers['pack_and_D2H_seconds']+=time.monotonic()-tick
        yield hit_ids,packed_host,pred_host,score_host


# Syndrome decoding

STAGES=['T1F','T1R1','T1R2','T1R3','T2','T3A','T3C','T3D']

SUPERBLOCK=1376*64

def sha(p):
    h=hashlib.sha256()
    with Path(p).open('rb') as f:
        for block in iter(lambda:f.read(1<<20),b''): h.update(block)
    return h.hexdigest()

def serial(x):
    if isinstance(x,np.ndarray): return x.tolist()
    if isinstance(x,np.generic): return x.item()
    if isinstance(x,Path): return str(x)
    raise TypeError(type(x))

def json_new(p,x):
    with Path(p).open('x') as f: json.dump(x,f,indent=2,sort_keys=True,default=serial,allow_nan=False); f.write('\n')

def load_graph(graph_dir):
    d=Path(graph_dir); manifest=json.loads((d/'graph_manifest.json').read_text())
    for name,want in manifest['artifacts'].items(): assert sha(d/name)==want,(name,want)
    with np.load(d/'graph.npz') as a:
        matrices=[sp.csc_matrix((a[k+'_data'],a[k+'_indices'],a[k+'_indptr']),shape=tuple(a[k+'_shape'])).tocsr()for k in ('h','l')]
        p=a['probs'].copy()
    projection_path=d/manifest['input_detector_projection_file']
    assert sha(projection_path)==manifest['input_detector_projection_sha256']
    with np.load(projection_path,allow_pickle=False) as a:
        selected=sp.csr_matrix((np.ones(len(a['indices']),np.int16),a['indices'],a['indptr']),shape=tuple(a['shape']))
    assert selected.shape==(matrices[0].shape[0],manifest['input_full_detectors'])
    assert selected.shape==(859,1632)and np.all(np.diff(selected.indptr)>0)
    assert selected.has_canonical_format and np.all(selected.data==1)
    with np.load(d/'rows.npz') as a: rows={k:a[k].copy()for k in a.files}
    assert len(p)==matrices[0].shape[1] and matrices[1].shape[0]==53
    return matrices[0],matrices[1],p,selected,rows,manifest

@dataclass
class Runtime:
    graph_dir: str
    h: object
    l: object
    probabilities: np.ndarray
    selected: np.ndarray
    rows: dict
    manifest: dict
    t1: dict
    t2: object
    relay_class: object
    phase_class: object
    cpu: object
    gurobi_pair: object=None
    output_order_binding: str=''
    build_seconds: float=0.

def build_runtime(graph_dir,*,gurobi_pair=None):
    started=time.perf_counter()
    h,l,p,selected,rows,manifest=load_graph(graph_dir)
    t1=build_rescues(h,l,p,rows['random_rows'],rows['degree_rows'])
    t1['stages'].insert(0,build_first_pass(h,l,p,graph_dir,manifest))
    import cupy as cp
    t1['score_weights']=cp.asarray(np.log((1-p)/p).astype(np.float32))
    t1['score_kernel']=cp.RawKernel(r'''
    extern "C" __global__ void score_one_bin(const unsigned char* correction,
       const long long stride,const float* weights,const int columns,float* output) {
       const int shot=blockIdx.x,tid=threadIdx.x; __shared__ float partial[256];
       float value=0.0f;
       for(int k=tid;k<columns;k+=blockDim.x)
          value+=weights[k]*correction[(long long)k*stride+shot];
       partial[tid]=value; __syncthreads();
       for(int step=128;step;step>>=1){if(tid<step)partial[tid]+=partial[tid+step];__syncthreads();}
       if(tid==0)output[shot]=partial[0];
    }''','score_one_bin')
    t1['pack_kernel']=cp.RawKernel(r'''
    extern "C" __global__ void pack_selected_words(const unsigned char* correction,
       const long long stride,const int columns,const long long* selected,
       const int shots,unsigned char* packed) {
       const int row=blockIdx.y,byte=blockIdx.x*256+threadIdx.x;
       const int width=(columns+7)/8;
       if(row>=shots||byte>=width)return;
       unsigned char value=0;const long long shot=selected[row];
       for(int bit=0;bit<8;bit++) {
          int col=byte*8+bit;
          if(col<columns)value|=(correction[(long long)col*stride+shot]&1)<<bit;
       }
       packed[(long long)row*width+byte]=value;
    }''','pack_selected_words')
    from decoders.path_graph_single_Y_UQ_306_54_18_Z_init.layered_relay import RelayPhase,LayeredRelayBP
    phase=RelayPhase('layered_relay',[(1.,0.)],num_sets=40,leg_max_iter=60,gamma0=.1,gamma0_iters=80,gamma_center=.21,gamma_width=.90,alpha=.95,alpha_const=False,tau=5.,quorum=3)
    channel=np.log((1-p)/p).astype(np.float32)
    pads=dict(dc_pad=int(np.diff(h.indptr).max()),dv_pad=int(np.diff(h.tocsc().indptr).max()))
    t2=LayeredRelayBP(h,channel,obs_matrix=l,K=16,phase=phase,batch_size=1024,num_slots=1,prebuild_bundles=False,base_seed=12345,**pads)
    Relay,_,_,_=shared_review.packet_t2_relay_first_exact_hybrid_build_decoder_class()
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init.layered_bp import RelayPhase as ReviewPhase
    cpu = BPEnsemble.for_surgery(Path(graph_dir) / 'graph_csr.npz')
    return Runtime(str(graph_dir),h,l,p,selected,rows,manifest,t1,t2,Relay,ReviewPhase,cpu,gurobi_pair,manifest['output_order_binding'],time.perf_counter()-started)

def unpack_selected(rawpacked,runtime):
    raw=np.asarray(rawpacked,np.uint8)
    width=runtime.manifest['input_full_detectors'];projection=runtime.selected
    assert raw.ndim==2 and raw.shape[1]==(width+7)//8
    assert projection.shape==(runtime.h.shape[0],width)
    assert np.max(np.diff(projection.indptr))<=np.iinfo(np.int16).max
    result=np.empty((len(raw),projection.shape[0]),np.uint8)
    for first in range(0,len(raw),4096):
        last=min(first+4096,len(raw))
        bits=np.unpackbits(raw[first:last],axis=1,count=width,bitorder='little').astype(np.int16)
        result[first:last]=np.asarray((projection@bits.T).T,np.uint8)&1
    return result

def parity(matrix,words):
    return np.asarray((matrix.astype(np.int32)@np.asarray(words,np.int32).T).T,np.uint8)&1

def _capture_t1(rt,stage,syndromes,indices):
    """Capture the packed batch of recovery candidates."""
    import cupy as cp
    cap=stage['capacity']; rows=stage['rows']
    for off in range(0,len(indices),cap):
        inds=indices[off:off+cap]; n=len(inds); authoritative=np.ascontiguousarray(syndromes[inds])
        presented=np.zeros((cap,len(rows)),np.uint8); presented[:n]=authoritative[:,rows]
        b=stage['decoder']._get_or_build_graph(cap); b.synd[...]=cp.asarray(np.ascontiguousarray(presented.T)); b.graph.launch()
        c=b.correction[:,:n]
        replay=((rt.t1['h_gpu']@c.astype(cp.float32)).astype(cp.uint8)&1).T
        exact=cp.all(replay==cp.asarray(authoritative),axis=1)&(b.residual[:n]==0)
        cp.cuda.Stream.null.synchronize(); take=np.flatnonzero(cp.asnumpy(exact))
        observed=((rt.t1['l_gpu']@c.astype(cp.float32)).astype(cp.uint8)&1).T
        scores=cp.empty(n,cp.float32)
        rt.t1['score_kernel']((n,),(256,),(c,np.int64(c.strides[0]//c.itemsize),rt.t1['score_weights'],np.int32(rt.h.shape[1]),scores))
        if not len(take):continue
        packed=cp.empty((len(take),(rt.h.shape[1]+7)//8),cp.uint8)
        rt.t1['pack_kernel'](((packed.shape[1]+255)//256,len(take)),(256,),
            (c,np.int64(c.strides[0]//c.itemsize),np.int32(rt.h.shape[1]),cp.asarray(take,np.int64),np.int32(len(take)),packed))
        yield inds[take],cp.asnumpy(packed),cp.asnumpy(observed[take]),cp.asnumpy(scores[take])

def front_decode(syndromes,rt,*,with_t3,shot_ids):
    """Run the pooled T1 cascade, followed by T2 and, when enabled, T3."""
    import cupy as cp
    n=len(syndromes); corrections=np.zeros((n,(rt.h.shape[1]+7)//8),np.uint8); labels=np.full(n,'',dtype='U5'); timers={}; counts={}; predictions=np.zeros((n,rt.l.shape[0]),np.uint8); scores=np.zeros(n,np.float64)
    weights=np.log((1-rt.probabilities)/rt.probabilities).astype(np.float32)
    first_timers_before=dict(rt.t1['stages'][0].get('capture_timers',{}))
    started=time.perf_counter()
    for lo in range(0,n,SUPERBLOCK):
        active=np.arange(lo,min(lo+SUPERBLOCK,n))
        for label,stage in zip(STAGES[:4],rt.t1['stages']):
            tick=time.perf_counter(); incoming=active.copy();host_seconds=0.;nhits=0
            if label=='T1F':
                batches=capture_first_pass(rt,stage,syndromes,incoming)
            else:batches=_capture_t1(rt,stage,syndromes,incoming)
            for ids,packed,prediction,score in batches:
                host=time.perf_counter();corrections[ids]=packed;labels[ids]=label;predictions[ids]=prediction;scores[ids]=score
                nhits+=len(ids);host_seconds+=time.perf_counter()-host
            active=incoming[labels[incoming]=='']
            timers[label]=timers.get(label,0.)+time.perf_counter()-tick
            timers[label+'_host_storage_seconds']=timers.get(label+'_host_storage_seconds',0.)+host_seconds
            entry=counts.setdefault(label,{'input':0,'accepted':0}); entry['input']+=len(incoming); entry['accepted']+=nhits
    active=np.flatnonzero(labels==''); tick=time.perf_counter(); counts['T2']={'input':len(active),'accepted':0}
    for lo in range(0,len(active),1024):
        inds=active[lo:lo+1024]; result=rt.t2.run(syndromes[inds],run_phase2=True); cp.cuda.Stream.null.synchronize()
        words=np.asarray(result['correction'],np.uint8); good=np.asarray(result['converged'],bool)&np.all(parity(rt.h,words)==syndromes[inds],axis=1)
        predicted=parity(rt.l,words)
        costs=np.asarray(sp.csr_matrix(words)@weights).ravel()
        hit=inds[good];corrections[hit]=np.packbits(words[good],axis=1,bitorder='little');labels[hit]='T2';predictions[hit]=predicted[good];scores[hit]=costs[good]
        counts['T2']['accepted']+=int(good.sum())
    timers['T2']=time.perf_counter()-tick
    if with_t3:
        for label in STAGES[5:]:
            incoming=np.flatnonzero(labels==''); tick=time.perf_counter(); hits=0
            if len(incoming):
                results=[rt.cpu.surgery_stage(label, int(shot_ids[i]), syndromes[i]) for i in incoming]
            else: results=[]
            for i,result in zip(incoming,results):
                if result['conv']:
                    word=np.zeros(rt.h.shape[1],np.uint8); word[result['correction_support']]=1
                    corrections[int(i)]=np.packbits(word,bitorder='little'); labels[i]=label; predictions[i]=result['prediction']; scores[i]=np.asarray(sp.csr_matrix(word[None])@weights).ravel()[0]; hits+=1
            timers[label]=time.perf_counter()-tick; counts[label]={'input':len(incoming),'accepted':hits}
    timers['front_wall_seconds']=time.perf_counter()-started
    timers['T1F_components']={k:value-first_timers_before.get(k,0.)for k,value in rt.t1['stages'][0].get('capture_timers',{}).items()}
    return corrections,labels,counts,timers,predictions,scores

def make_relay(rt,stream,quorum=3,attempt=None):
    seed=12345 if attempt is None else 880301+1000003*attempt
    phase=rt.phase_class('front_z_'+stream,[(1.,0.)],num_sets=40,leg_max_iter=60,gamma0=.1,gamma0_iters=80,gamma_center=.21,gamma_width=.90,alpha=1.,alpha_const=True,tau=5.,quorum=quorum)
    return rt.relay_class(rt.h,np.log((1-rt.probabilities)/rt.probabilities).astype(np.float32),obs_matrix=rt.l,K=16,phase=phase,batch_size=256 if attempt is None else 1,num_slots=1,prebuild_bundles=False,dc_pad=int(np.diff(rt.h.indptr).max()),dv_pad=int(np.diff(rt.h.tocsc().indptr).max()),base_seed=seed)

def reduce_starts(rt,starts):
    cls=shared_review.ReducedCosetGap
    weights=np.log((1-rt.probabilities)/rt.probabilities).astype(np.float32).astype(np.float64)
    predictions=[parity(rt.l,w[None])[0]for w in starts]
    if not np.array_equal(*predictions):
        result=cls(rt.h,rt.l,weights).reduce(*[np.flatnonzero(w)for w in starts])
        if result.get('exact'):
            comp=np.asarray(result['support'],np.int64); revised=[]
            for target,other in ((0,1),(1,0)):
                w=starts[other].copy(); w[comp]^=1
                revised.append(w if weights@w<weights@starts[target]else starts[target])
            for j in range(2):
                assert np.array_equal(parity(rt.h,revised[j][None])[0],parity(rt.h,starts[j][None])[0])
                assert np.array_equal(parity(rt.l,revised[j][None])[0],predictions[j])
            starts=revised
    return starts

def decode(rawpacked,runtime,calibration,*,shot_ids=None,gurobi_pair=None):
    import cupy as cp
    rt = runtime
    assert calibration['graph_sha256']==rt.manifest['graph_sha256']
    n=len(rawpacked); ids=np.arange(n,dtype=np.int64)if shot_ids is None else np.asarray(shot_ids,np.int64)
    assert ids.shape==(n,)and len(np.unique(ids))==n
    syn=unpack_selected(rawpacked,rt); words,labels,_,_,prediction,scores=front_decode(syn,rt,with_t3=True,shot_ids=ids)
    accepted = labels != ''
    candidates = {'primary': [], 'supplemental': []}
    for label in STAGES:
        stats = calibration['stages'].get(label, calibration['stages']['T2'])
        indices = np.flatnonzero(labels == label)
        if label.startswith('T3') or stats['review_all']:
            candidates['primary'].extend(indices)
            continue
        if not np.isfinite(stats['standard_deviation']) or stats['standard_deviation'] <= 0:
            raise ValueError(f"Invalid cost standard deviation for {label}")
        z = (np.asarray(scores[indices], np.float64) - stats['mean']) / stats['standard_deviation']
        candidates['primary'].extend(indices[z >= 4])
        candidates['supplemental'].extend(indices[(z >= 3.5) & (z < 4)])
    callback = gurobi_pair or rt.gurobi_pair
    for stream,indices in candidates.items():
        if not indices: continue
        reviewer=make_relay(rt,stream)
        for lo in range(0,len(indices),256):
            inds=indices[lo:lo+256]; result=reviewer.run(syn[inds],run_phase2=True); cp.cuda.Stream.null.synchronize()
            alternatives=np.asarray(result['correction'],np.uint8); conv=np.asarray(result['converged'],bool)
            for j,i in enumerate(inds):
                incumbent=np.unpackbits(words[i],count=rt.h.shape[1],bitorder='little'); ipred=parity(rt.l,incumbent[None])[0]
                alt=alternatives[j]; exact=np.array_equal(parity(rt.h,alt[None])[0],syn[i]); apred=parity(rt.l,alt[None])[0]
                keep=bool(conv[j])and exact and np.array_equal(ipred,apred)
                if keep: continue
                accepted[i]=False
                if not exact or np.array_equal(incumbent,alt):
                    alt=incumbent.copy()
                    for attempt in range(4):
                        fallback=make_relay(rt,'fallback',quorum=1,attempt=attempt)
                        r=fallback.run(syn[i:i+1],run_phase2=True); cp.cuda.Stream.null.synchronize(); w=np.asarray(r['correction'],np.uint8)[0]
                        if np.array_equal(parity(rt.h,w[None])[0],syn[i])and not np.array_equal(w,incumbent): alt=w; break
                assert all(np.array_equal(parity(rt.h,w[None])[0],syn[i])for w in [incumbent,alt])
                starts=reduce_starts(rt,[incumbent,alt]); assert all(np.array_equal(parity(rt.h,w[None])[0],syn[i])for w in starts)
                payload={'syndrome':syn[i].tolist(),'start0_support':np.flatnonzero(starts[0]).tolist(),'start1_support':np.flatnonzero(starts[1]).tolist(),'global_shot':int(ids[i]),'graph_sha256':rt.manifest['graph_sha256'],'graph_dir':rt.graph_dir,'time_limit_seconds':150,'threads':8}
                if callback is None:
                    continue
                pair = callback(payload)
                if pair.get('status','').startswith('INCOMPLETE')or len(pair.get('branches',[]))!=2:
                    continue
                proposals=[]; weights=np.log((1-rt.probabilities)/rt.probabilities).astype(np.float64)
                assert {int(b['branch'])for b in pair['branches']}=={0,1}
                for b in pair['branches']:
                    w=np.zeros(rt.h.shape[1],np.uint8); support=np.asarray(b['correction_support'],np.int64)
                    assert len(np.unique(support))==len(support)and np.all((support>=0)&(support<len(w))); w[support]=1
                    assert np.array_equal(parity(rt.h,w[None])[0],syn[i])
                    pred=parity(rt.l,w[None])[0]
                    assert np.array_equal(pred,np.asarray(b['prediction'],np.uint8))
                    cost=float(weights@w); assert np.isclose(cost,b['optimized_cost'],rtol=1e-10,atol=1e-8)
                    proposals.append((cost,int(b['branch']),w))
                _,_,winner=min(proposals,key=lambda x:x[:2]); words[i]=np.packbits(winner,bitorder='little'); accepted[i]=True; prediction[i]=parity(rt.l,winner[None])[0]
        del reviewer
    return prediction,accepted

def solve_gurobi_branch(payload,branch,graph_dir=None):
    """Solve the unrestricted CPU branch with a 150-second limit."""
    import gurobipy as gp
    from gurobipy import GRB
    helpers=shared_review
    assert branch in (0,1)and payload['time_limit_seconds']==150 and payload['threads']==8
    h,l,p,_,_,manifest=load_graph(graph_dir or payload['graph_dir']); assert payload['graph_sha256']==manifest['graph_sha256']
    syndrome=np.asarray(payload['syndrome'],np.uint8); start=np.zeros(h.shape[1],np.uint8); support=np.asarray(payload[f'start{branch}_support'],np.int64)
    assert len(np.unique(support))==len(support)and np.all((support>=0)&(support<len(start))); start[support]=1
    assert np.array_equal(helpers._parity(h,start),syndrome)
    weights=np.log((1-p)/p).astype(np.float64); helpers.configure_license(); env=helpers._new_environment(); model=gp.Model('paired_class_review',env=env)
    helpers._configure_model(model,threads=8,time_limit_s=150,seed=20260929+int(payload['global_shot'])%1000000+branch*104729)
    bits,z=helpers._add_exact_parity_model(model,h,syndrome,'correction'); model.setObjective(weights@bits,GRB.MINIMIZE)
    model.NumStart=1; model.Params.StartNumber=0; model.Params.StartNodeLimit=-2
    bits.Start=start.astype(float); z.Start=((np.asarray(h.astype(np.int64)@start).ravel()-syndrome)//2).astype(float)
    order=np.argsort(weights,kind='stable'); priorities=np.ones(h.shape[1],np.int32); priorities[order]=np.maximum(2,100-98*np.arange(h.shape[1])//max(1,h.shape[1]-1))
    bits.VarHintVal=start.astype(float); bits.VarHintPri=priorities; bits.setAttr(GRB.Attr.BranchPriority,priorities)
    trace=[]; started=time.monotonic()
    def callback(current,where):
        if where==GRB.Callback.MIPSOL:
            w=np.rint(np.asarray(current.cbGetSolution(bits))).astype(np.uint8)
            assert np.array_equal(helpers._parity(h,w),syndrome)
            cost=float(weights@w)
            if not trace or cost<trace[-1]['cost']-1e-8: trace.append({'seconds':time.monotonic()-started,'cost':cost,'prediction':helpers._parity(l,w).tolist()})
    try:
        model.optimize(callback); correction=start.copy()
        if model.SolCount:
            candidate=np.rint(np.asarray(bits.X)).astype(np.uint8); assert np.array_equal(helpers._parity(h,candidate),syndrome)
            if weights@candidate<weights@correction: correction=candidate
        return {'status':str(model.Status),'branch':int(branch),'global_shot':int(payload['global_shot']),'graph_sha256':manifest['graph_sha256'],'correction_support':np.flatnonzero(correction).tolist(),'prediction':helpers._parity(l,correction).tolist(),'optimized_cost':float(weights@correction),'start_cost':float(weights@start),'solve_seconds':time.monotonic()-started,'cap_seconds':150,'threads':8,'trace':trace,'logical_class_constraints':False,'best_bound':float(model.ObjBound)}
    finally: model.dispose(); env.dispose()


# Detector-record interface

def predict(model_dir,detectors,first_shot=0):
    runtime=build_runtime(model_dir)
    calibration=json.loads((model_dir/"calibration.json").read_text())
    def adjudicate(payload):
        branches=[solve_gurobi_branch(payload,i) for i in (0,1)]
        return dict(status="COMPLETE",branches=branches)
    ids=np.arange(first_shot,first_shot+len(detectors))
    return decode(np.packbits(detectors,axis=1,bitorder="little"),runtime,calibration,shot_ids=ids,gurobi_pair=adjudicate)
