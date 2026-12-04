"""Sample memory, path-graph surgery, or CCZ preparation from a packaged circuit."""
from pathlib import Path
import argparse
import hashlib
import json
import numpy as np
import stim
from functools import lru_cache
from collections import Counter
import ctypes
import subprocess
import sys
import tempfile

from decoders.ccz_common.factory_tools import PhysicsCache
from circuit_io import CATALOG, ROOT, matches_sample_sidecar, output_path, save_records


def _record_word(record):
    if isinstance(record, np.ndarray):
        words = record.astype(record.dtype.newbyteorder('<'), copy=False)
        return int.from_bytes(words.tobytes(), 'little')
    return int(record)


def _sites(mask):
    while mask:
        bit = mask & -mask
        yield bit.bit_length() - 1
        mask ^= bit


def _xor(values):
    result = 0
    for value in values:
        result ^= value
    return result


def _independent(rows):
    """Select independent binary rows in their original order."""
    pivots = {}
    independent = []
    for row in rows:
        value = row
        while value:
            pivot = value.bit_length() - 1
            if pivot not in pivots:
                pivots[pivot] = value
                independent.append(row)
                break
            value ^= pivots[pivot]
    return independent


def _rref(rows):
    """Reduce bit-packed binary rows using their highest set bit as pivot."""
    basis = {}
    for value in rows:
        while value:
            pivot = value.bit_length() - 1
            if pivot not in basis:
                basis[pivot] = value
                break
            value ^= basis[pivot]
    for pivot in sorted(basis):
        for other in basis:
            if other > pivot and (basis[other] >> pivot) & 1:
                basis[other] ^= basis[pivot]
    return list(basis.values())


def _dual(rows,n):
    a=list(rows);r=[1<<j for j in range(len(a))];pivots=[];rank=0
    for q in range(n):
        p=next((j for j in range(rank,len(a)) if a[j]>>q&1),None)
        if p is None:continue
        a[p],a[rank]=a[rank],a[p];r[p],r[rank]=r[rank],r[p]
        for j in range(len(a)):
            if j!=rank and a[j]>>q&1:a[j]^=a[rank];r[j]^=r[rank]
        pivots.append(q);rank+=1
        if rank==len(a):break
    if rank!=len(a):raise ValueError('Dependent source coordinates')
    return [sum(((v>>j)&1)<<q for v,q in zip(r,pivots)) for j in range(rank)]


def compile_circuit(path):
    path=Path(path);sidecar=path if path.name.endswith('.T.json') else path.with_suffix('.T.json')
    sidecar_bytes = sidecar.read_bytes()
    m = json.loads(sidecar_bytes)
    stim_path = sidecar.parent / m['stim_file']
    if path != sidecar and not path.samefile(stim_path):
        raise ValueError(f"{sidecar.name} names a different Stim circuit")
    stim_bytes = stim_path.read_bytes()
    fingerprint = hashlib.sha256(stim_bytes).hexdigest()
    sidecar_hash = hashlib.sha256(sidecar_bytes).hexdigest()
    for spec in CATALOG.values():
        if spec['sha256'] == fingerprint and not matches_sample_sidecar(spec, sidecar_hash):
            raise ValueError(f"Unexpected T layer for {stim_path.name}")
    lines = stim_bytes.decode().splitlines()
    split=m['insert_before_stim_line_1_based']-1;ops=[];count=0;cut=None;detectors=[];records=[]
    for line_index,line in enumerate(lines):
        if line_index==split:cut=len(ops)
        for op in stim.Circuit(line):
            if not isinstance(op,stim.CircuitInstruction):raise ValueError('Factory circuits must be flat')
            name=op.name;targets=op.targets_copy();tag=str(op.tag)
            if name=='DETECTOR':detectors.append(_xor(1<<(count+t.value) for t in targets))
            ops.append((op,count,tag))
            if name in ('M','MX','MY','MR','MRX','MRY'):
                for t in targets:records.append(dict(qubit=t.value,tag=tag,op=len(ops)-1));count+=1
            elif name=='MPAD':
                for t in targets:records.append(dict(qubit=None,tag=tag,op=len(ops)-1));count+=1
    if cut is None:raise ValueError('Invalid T insertion')
    source=list(m['source_qubits']);native=list(m['native_receiver_qubit_indices']);n=len(source)
    parse=lambda key:[int(row,0) for row in m[key]]
    gs=_independent(parse('source_X_checks'));G=gs+parse('source_logical_X');H=_independent(parse('source_Z_checks'))
    if len(_independent(G))!=len(G) or len(G)+len(H)!=n:raise ValueError('Invalid CSS source basis')
    if 'source_X_readout_parities' in m:
        readout=[int(row,0) for row in m['source_X_readout_parities']]
    else:
        by_qubit={r['qubit']:j for j,r in enumerate(records) if r['op']>=cut and r['qubit'] in source}
        if len(by_qubit)!=n:raise ValueError('Missing source X readout definitions')
        readout=[1<<by_qubit[q] for q in source]
    if len(readout)!=n:raise ValueError('One X-readout parity is required per source coordinate')
    readout_basis={}
    for q,row in enumerate(readout):
        if row.bit_length()>count:raise ValueError('Source X readout references a missing measurement')
        word,coordinates=row,1<<q
        while word:
            pivot=word.bit_length()-1
            if pivot not in readout_basis:readout_basis[pivot]=(word,coordinates);break
            value,coefficient=readout_basis[pivot];word^=value;coordinates^=coefficient
        if not word:raise ValueError('Source X readouts are dependent')
    def source_coordinates(word):
        coordinates=0
        while word:
            pivot=word.bit_length()-1
            if pivot not in readout_basis:return None
            value,coefficient=readout_basis[pivot];word^=value;coordinates^=coefficient
        return coordinates
    selected=[detectors[j] for j in m['postselect_zero_detector_indices']]
    source_tests=[row for row in selected if row and source_coordinates(row) is not None]
    final_physical=[source_coordinates(row) for row in source_tests]
    if set(_rref(final_physical))!=set(_rref(gs)):raise ValueError('Final source tests do not span source X stabilizers')
    final=[row for row in source_tests if any(records[j]['tag']=='tail' for j in _sites(row))]
    hard=_rref([row for row in selected if row not in final])
    rx=_independent(parse('receiver_X_evaluation_rows'));rz=_independent(parse('receiver_Z_evaluation_rows'))
    px=parse('receiver_protected_X');pz=parse('receiver_protected_Z');flags=parse('recovery_record_parities')
    sizes=dict(ND=len(hard),NX=len(rz),NZ=len(rx),NFLAGS=len(flags),LATENT=len(H),NBETA=len(G),STABS=len(gs))
    L={};offset=0
    for key,size in (('D',len(hard)),('SX',len(rz)),('SZ',len(rx)),('META',len(flags)),('H',len(H)),('BETA',len(G)),('LX',3),('LZ',3)):
        L[key]=offset;offset+=size
    L.update(sizes,WIDTH=offset)
    physical=max([0]+[t.value for op,_,_ in ops for t in op.targets_copy() if t.is_qubit_target])+1
    x=[0]*physical;z=[0]*physical;record=[0]*count
    for j,q in enumerate(native):
        x[q]=sum(((row>>j)&1)<<(L['SX']+k) for k,row in enumerate(rz))|sum(((row>>j)&1)<<(L['LX']+k) for k,row in enumerate(pz))
        z[q]=sum(((row>>j)&1)<<(L['SZ']+k) for k,row in enumerate(rx))|sum(((row>>j)&1)<<(L['LZ']+k) for k,row in enumerate(px))
    for shift,rr in ((L['D'],hard),(L['META'],flags)):
        for k,row in enumerate(rr):
            for j in _sites(row):record[j]^=1<<(shift+k)
    for q,parity in enumerate(readout):
        column=sum(((row>>q)&1)<<(L['BETA']+k) for k,row in enumerate(gs))
        for j in _sites(parity):record[j]^=column
    virtual=m['source_virtual_X_frame_from_records'] or m['negate_T_sign_if_xor_of_measurement_records_is_one']
    virtual={int(q):list(v) for q,v in virtual.items()};rows=[]

    def reverse(op,index,tag):
        name=op.name;t=op.targets_copy();args=op.gate_args_copy()
        def save(atoms,qubits,p,part=0):
            if not tag:raise ValueError('No sampling stage tag at noisy instruction '+str(index))
            previous=ops[index-1][0].name if index else name
            primitive='M' if name.startswith('M') else 'T' if index==cut and name=='DEPOLARIZE1' else previous
            rows.append(dict(p=float(p),atoms=atoms,gate=name,primitive=primitive,qubits=qubits,stage=tag,operation=index,part=part))
        if name in ('DEPOLARIZE1','X_ERROR','Y_ERROR','Z_ERROR'):
            for j,a in enumerate(t):
                q=a.value;atoms=[x[q],z[q]] if name=='DEPOLARIZE1' else [x[q] if name=='X_ERROR' else z[q] if name=='Z_ERROR' else x[q]^z[q]]
                save(atoms,[q],args[0],j)
        elif name=='DEPOLARIZE2':
            for j,(a,b) in enumerate(zip(t[::2],t[1::2])):save([x[a.value],z[a.value],x[b.value],z[b.value]],[a.value,b.value],args[0],j)
        elif name in ('M','MX','MY','MR','MRX','MRY'):
            for j,a in reversed(list(enumerate(t))):
                q=a.value;r=ops[index][1]+j
                if args and args[0]:save([record[r]],[q],args[0],j)
                if name.startswith('MR'):x[q]=z[q]=0
                if name.endswith('X'):z[q]^=record[r]
                elif name.endswith('Y'):x[q]^=record[r];z[q]^=record[r]
                else:x[q]^=record[r]
        elif name in ('R','RX','RY'):
            for a in t:x[a.value]=z[a.value]=0
        elif name=='H':
            for a in t:q=a.value;x[q],z[q]=z[q],x[q]
        elif name in ('S','S_DAG'):
            for a in t:x[a.value]^=z[a.value]
        elif name in ('CX','CZ','CY'):
            for a,b in reversed(list(zip(t[::2],t[1::2]))):
                q=b.value
                if a.is_measurement_record_target:record[ops[index][1]+a.value]^=x[q] if name=='CX' else z[q] if name=='CZ' else x[q]^z[q]
                elif name=='CX':x[a.value]^=x[q];z[q]^=z[a.value]
                elif name=='CZ':x[a.value]^=z[q];x[q]^=z[a.value]
                else:x[q]^=z[q];x[a.value]^=x[q];z[q]^=z[a.value];x[q]^=z[q]
        elif name not in ('X','Y','Z','DETECTOR','OBSERVABLE_INCLUDE','TICK','QUBIT_COORDS','SHIFT_COORDS','MPAD'):raise ValueError('Unsupported factory instruction '+name)

    # Pull observables back through the Clifford tail. A source record that
    # changes a T sign is an X frame on both sides of the T gate.
    for i in range(len(ops)-1,cut-1,-1):reverse(ops[i][0],i,ops[i][2])
    for q,rr in virtual.items():
        for j in rr:record[j]^=x[q]
    tail_x=[x[q] for q in source];tail_z=[z[q] for q in source]
    source_lc=[(value>>L['LX'])&7 for value in tail_x];dual=_dual(G,n);k=len(G)-len(gs)
    v=[sum(((_xor(tail_z[q] for q in _sites(dual[len(gs)+a]))>>(L['LZ']+j))&1)<<a for a in range(k)) for j in range(3)]
    protected_z=[int(row,0) for row in m['source_protected_Z']] if m['source_protected_Z'] is not None else [sum(((word>>j)&1)<<q for q,word in enumerate(source_lc)) for j in range(3)]
    f=[sum(((row&zz).bit_count()&1)<<a for a,row in enumerate(G[len(gs):])) for zz in protected_z]
    if [[(a&b).bit_count()&1 for b in f] for a in v]!=[[1,0,0],[0,1,0],[0,0,1]]:raise ValueError('Protected source and receiver coordinates disagree')
    old_logical=G[len(gs):];protected=[_xor(old_logical[a] for a in _sites(row)) for row in v]
    candidates=[row^_xor(protected[j] for j in range(3) if f[j]>>a&1) for a,row in enumerate(old_logical)]
    spectators=_independent(gs+protected+candidates)[len(gs)+3:]
    G=gs+spectators+protected
    if len(G)!=L['NBETA']:raise ValueError('Protected logical decomposition changed rank')
    # At the cut, source X is specified by its Z syndrome, and source Z
    # by its commutations with the encoded-plus state's X generators.
    sxmask=((1<<L['NX'])-1)<<L['SX'];hardmask=(1<<L['ND'])-1
    for j,q in enumerate(source):
        x[q]=(tail_x[j]&(sxmask|hardmask))|sum(((row>>j)&1)<<(L['H']+a) for a,row in enumerate(H))
        z[q]=(tail_z[j]&hardmask)|sum(((row>>j)&1)<<(L['BETA']+a) for a,row in enumerate(G))
    for q,rr in virtual.items():
        for j in rr:record[j]^=x[q]
    for i in range(cut-1,-1,-1):reverse(ops[i][0],i,ops[i][2])
    rows.sort(key=lambda row:(row['operation'],row['part']))
    stages={tag:[row for row in rows if row['stage']==tag] for tag in sorted({row['stage'] for row in rows})}
    cells=sorted([tag for tag in stages if tag.startswith('cell:')],key=lambda tag:int(tag.split(':')[1]))
    receivers=sorted([tag for tag in stages if tag.startswith('receiver:')],key=lambda tag:int(tag.split(':')[1]))
    if set(stages)!=set(cells+receivers+['source','tail']):raise ValueError('Unknown sampling stage tags')
    def tags(row):return {records[j]['tag'] for j in _sites(row)}
    masks={tag:sum(1<<j for j,row in enumerate(hard) if tags(row)=={tag}) for tag in cells+receivers}
    source_mask=sum(1<<j for j,row in enumerate(hard) if tags(row)<=set(cells+['source']))
    for group,mask in [({tag},masks[tag]) for tag in cells+receivers]+[(set(cells+['source']),source_mask)]:
        if any(atom&mask for tag,bank in stages.items() if tag not in group for row in bank for atom in row['atoms']):
            raise ValueError('An early postselection parity depends on another sampling stage')
    t=[0]*n
    for q in m['T_qubits']:t[source.index(q)]=1
    for q in m['T_DAG_qubits']:t[source.index(q)]=-1
    return dict(circuit=stim_path.name, stim_sha256=fingerprint, sidecar_sha256=sidecar_hash,
                layout=L,cells=[stages[tag] for tag in cells],outer=stages['source'],receivers=[stages[tag] for tag in receivers],tail=stages['tail'],cell_masks=[masks[tag] for tag in cells],source_mask=source_mask,receiver_masks=[masks[tag] for tag in receivers],hard_mask=(1<<len(hard))-1,
                math=dict(n=n,G=G,H=H,t=t,source_lc=source_lc,stabs=len(gs)),observables=dict(receiver_X=rx,receiver_Z=rz,protected_X=px,protected_Z=pz),hard_rows=hard,readout_parities=readout,rows=rows)


def lin(columns,word):
    result=0
    while word:
        bit=word&-word;result^=int(columns[bit.bit_length()-1]);word^=bit
    return result


def pauli(code):
    x,z=code&7,code>>3;matrix=np.zeros((8,8),complex)
    for j in range(8):matrix[j^x,j]=(1,1j,-1,-1j)[(x&z).bit_count()%4]*(-1 if (z&j).bit_count()&1 else 1)
    return matrix

MAGIC=np.ones(8,complex)/np.sqrt(8);MAGIC[7]*=-1
PAULIS=np.asarray([pauli(code) for code in range(64)])
TARGETS=np.asarray([p@MAGIC for p in PAULIS])


class Physics(PhysicsCache):
    cached_methods = {"compile": 65536, "_grade": 65536, "density": 4096}

    def __init__(self,math):
        super().__init__()
        self.G=math['G'];self.H=math['H'];self.n=math['n'];self.t=math['t'];self.lc=math['source_lc'];self.stabs=math['stabs']
        self.ng=len(self.G);self.nh=len(self.H);self.protected=self.ng-3
        self.gc=[sum(((row>>q)&1)<<j for j,row in enumerate(self.G)) for q in range(self.n)]
        hc=[sum(((row>>q)&1)<<j for j,row in enumerate(self.H)) for q in range(self.n)]
        self.basis={}
        for q,value in enumerate(hc):
            x=1<<q
            while value:
                pivot=value.bit_length()-1
                if pivot not in self.basis:self.basis[pivot]=(value,x);break
                other,sites=self.basis[pivot];value^=other;x^=sites
        assert len(self.basis)==self.nh and self.ng+self.nh==self.n
        self.beta_mask=((1<<self.stabs)-1)|(7<<self.protected)
        self.observables=[]
        for code in range(64):
            p=stim.PauliString(self.ng)
            for j in range(3):p[self.protected+j]='Y' if ((code&7)&(code>>3))>>j&1 else 'X' if code>>j&1 else 'Z' if code>>(j+3)&1 else 'I'
            self.observables.append(p)

    def representative(self,h):
        x=0
        while h:
            other,sites=self.basis[h.bit_length()-1];h^=other;x^=sites
        return x

    def compile(self,h):
        # Moving X^x through signed T gives S^{-t*x} on the source code.
        # B is the polarization of its quadratic phase in G coordinates.
        x=self.representative(h);active=[q for q in range(self.n) if (x>>q&1) and self.t[q]&1];B=[0]*self.ng
        for q in active:
            v=self.gc[q]
            for j in range(self.ng):
                if v>>j&1:B[j]^=v
        def Q(v):return -sum(int(self.t[q]) for q in active if (self.gc[q]&v).bit_count()&1)%4
        # The null relations among measured X rows fix their deterministic
        # parities. The other outcomes are equiprobable.
        basis={};conditions=[]
        for j in range(self.stabs):
            v,a=B[j],1<<j
            while v:
                k=v.bit_length()-1
                if k not in basis:basis[k]=(v,a);break
                b,c=basis[k];v^=b;a^=c
            if not v:
                value=Q(a);assert not value%2;conditions.append((a,value//2))
        orbit=queries=signs=None
        for candidate in range(8):
            qq=[];ss=[]
            for i in range(3):
                target=0
                for j in range(3):
                    if i!=j and candidate>>(3-i-j)&1:target^=1<<(self.protected+j)
                v,a=target^B[self.protected+i],1<<(self.protected+i)
                while v and v.bit_length()-1 in basis:
                    b,c=basis[v.bit_length()-1];v^=b;a^=c
                if v or Q(a)%2:break
                qq.append(a);ss.append(Q(a)//2^((candidate&~(1<<i)).bit_count()==2))
            if len(qq)==3:orbit=candidate^lin(self.lc,x);queries=qq;signs=ss;break
        return dict(x=x,B=B,linear=[Q(1<<j) for j in range(self.ng)],conditions=conditions,probability=2.**(len(conditions)-self.stabs),orbit=orbit,queries=queries,signs=signs)

    def grade(self,h,beta):return self._grade(h,beta&self.beta_mask)

    def _grade(self,h,beta):
        p=self.compile(h)
        if any(((a&beta).bit_count()&1)!=v for a,v in p['conditions']):return 0.,None
        if p['orbit'] is not None:
            z=sum((((a&beta).bit_count()&1)^s)<<i for i,(a,s) in enumerate(zip(p['queries'],p['signs'])))
            return p['probability'],p['orbit']|(z<<3)
        return p['probability'],None

    def density(self,h,beta):
        beta&=self.beta_mask;p=self.compile(h);probability,orbit=self.grade(h,beta)
        if not probability:raise ValueError('Zero-probability branch')
        if orbit is not None:return np.outer(TARGETS[orbit],TARGETS[orbit].conj())
        sim=stim.TableauSimulator();sim.h(*range(self.ng))
        for j,power in enumerate(p['linear']):
            if power:sim.do(stim.CircuitInstruction({1:'S',2:'Z',3:'S_DAG'}[power],[j]))
        for j,row in enumerate(p['B']):
            for k in range(j):
                if row>>k&1:sim.cz(j,k)
        for j in range(self.ng):
            if beta>>j&1:sim.z(j)
        for j in range(self.stabs):sim.postselect_x(j,desired_value=False)
        characters=np.asarray([sim.peek_observable_expectation(p) for p in self.observables])
        rho=np.einsum('p,pij->ij',characters,PAULIS)/8
        ccz=np.ones(8);ccz[7]=-1;rho=ccz[:,None]*rho*ccz[None,:]
        carry=lin(self.lc,p['x']);order=np.arange(8)^carry
        return rho[order][:,order]


@lru_cache(maxsize=None)
def native_library(source=None):
    source=Path(source or Path(__file__).with_name('sample.cpp'))
    suffix='.dylib' if sys.platform=='darwin' else '.so'
    with tempfile.TemporaryDirectory() as tmp:
        binary=Path(tmp)/('sample'+suffix)
        subprocess.run(['c++','-O3','-std=c++17','-fPIC','-dynamiclib' if sys.platform=='darwin' else '-shared',str(source),'-o',str(binary)],check=True)
        lib=ctypes.CDLL(str(binary))
    P=ctypes.c_void_p;U=ctypes.c_uint32;W=ctypes.c_uint64
    lib.sampler_create.argtypes=[U,U,P,P,P,W];lib.sampler_create.restype=P
    lib.sampler_destroy.argtypes=[P];lib.sampler_state.argtypes=[P];lib.sampler_state.restype=W
    lib.sampler_restore.argtypes=[P,W];lib.sampler_draw.argtypes=[P,W,P,P]
    lib.factory_sample.argtypes=[P,U,U,W,U,P,P,P,P];lib.factory_sample.restype=W
    return lib


class NativeSampler:
    def __init__(self,stages,masks,ncells,nreceivers,width,seed=0,source=None):
        self.w=(width+63)//64;self.ncells=ncells;self.nr=nreceivers;self.lib=native_library(source)
        assert len(stages)==ncells+nreceivers+2 and len(masks)==ncells+nreceivers+1
        self.ptrs=[];rng=np.random.default_rng(seed);self.counts=Counter()
        for rows in stages:
            probability=np.asarray([r.get('p',r.get('probability')) for r in rows],np.float64)
            if not np.all(np.isfinite(probability)&(probability>=0)&(probability<=1)):raise ValueError('Invalid probability')
            size=np.asarray([len(r['atoms']) for r in rows],np.uint32)
            if np.any(size<1) or np.any(size>4):raise ValueError('Expected one to four Pauli generators per location')
            atoms=np.zeros((len(rows),4,self.w),np.uint64)
            for i,row in enumerate(rows):
                for j,value in enumerate(row['atoms']):atoms[i,j]=np.frombuffer(int(value).to_bytes(8*self.w,'little'),'<u8')
            self.ptrs.append(self.lib.sampler_create(len(rows),self.w,probability.ctypes.data,size.ctypes.data,atoms.ctypes.data,int(rng.integers(0,2**63))))
        self.stages=(ctypes.c_void_p*len(self.ptrs))(*self.ptrs)
        self.masks=np.asarray([np.frombuffer(int(m).to_bytes(8*self.w,'little'),'<u8') for m in masks],dtype=np.uint64)
    def sample(self,n):
        output=np.empty((n,self.w),np.uint64);faults=np.empty(n,np.uint32)
        if n==0:return output,faults
        counts=np.zeros(self.ncells+3+2*self.nr,np.uint64)
        returned=int(self.lib.factory_sample(self.stages,self.ncells,self.nr,n,self.w,self.masks.ctypes.data,output.ctypes.data,faults.ctypes.data,counts.ctypes.data))
        for j in range(self.ncells):self.counts[f'cell_{j}_attempts']+=int(counts[j]);self.counts[f'cell_{j}_passes']+=n
        self.counts['source_attempts']+=int(counts[self.ncells]);self.counts['source_passes']+=int(counts[self.ncells+1])
        for j in range(self.nr):self.counts[f'receiver_{j}_attempts']+=int(counts[self.ncells+2+2*j]);self.counts[f'receiver_{j}_passes']+=int(counts[self.ncells+3+2*j])
        self.counts['coupled_attempts']+=int(counts[-1])
        return output[:returned],faults[:returned]
    def draw(self,index,n):
        output=np.empty((n,self.w),np.uint64);faults=np.empty(n,np.uint32)
        self.lib.sampler_draw(self.ptrs[index],n,output.ctypes.data,faults.ctypes.data)
        return output,faults
    def state(self):return [int(self.lib.sampler_state(p)) for p in self.ptrs]
    def restore(self,states):
        if len(states)!=len(self.ptrs):raise ValueError('Wrong number of stage states')
        for p,s in zip(self.ptrs,states):self.lib.sampler_restore(p,s)
    def __del__(self):
        for p in getattr(self,'ptrs',[]):self.lib.sampler_destroy(p)
        self.ptrs=[]

class FastSampler:
    def __init__(self,circuit,seed=0,noise_scale=1):
        self.model=compile_circuit(circuit) if not isinstance(circuit,dict) else circuit
        m=self.model;self.layout=m['layout'];self.physics=Physics(m['math']);self.rng=np.random.default_rng(seed)
        stages=m['cells']+[m['outer']]+m['receivers']+[m['tail']]
        if noise_scale!=1:stages=[[dict(p=r['p']*noise_scale,atoms=r['atoms']) for r in bank] for bank in stages]
        masks=m['cell_masks']+[m['source_mask']]+m['receiver_masks']
        self.native=NativeSampler(stages,masks,len(m['cells']),len(m['receivers']),self.layout['WIDTH'],int(self.rng.integers(0,2**63)))
        self.counts=self.native.counts
        self.hmask=(1<<self.layout['LATENT'])-1;self.bmask=(1<<self.layout['NBETA'])-1
        self.hard=np.frombuffer(int(m['hard_mask']).to_bytes(8*self.native.w,'little'),'<u8')

    def sample(self,n):
        values,faults=self.native.sample(n)
        keep=~np.any(values&self.hard,axis=1);values=values[keep];faults=faults[keep]
        raw=values.astype('<u8',copy=False).tobytes();step=8*self.native.w;selected=[];orbits=[];L=self.layout
        for j,offset in enumerate(range(0,len(raw),step)):
            word=int.from_bytes(raw[offset:offset+step],'little')
            probability,orbit=self.physics.grade((word>>L['H'])&self.hmask,(word>>L['BETA'])&self.bmask)
            if self.rng.random()>=probability:continue
            selected.append(j)
            physical=((word>>L['LX'])&7)|(((word>>L['LZ'])&7)<<3)
            orbits.append(-1 if orbit is None else orbit^physical)
        self.counts['accepted']+=len(selected)
        return values[selected],faults[selected],np.asarray(orbits,np.int16)

    def public(self,record):
        word=_record_word(record)
        return {name:(word>>self.layout[offset])&((1<<self.layout[size])-1) for name,offset,size in [('X_syndrome','SZ','NZ'),('Z_syndrome','SX','NX'),('recovery','META','NFLAGS')]}

    def density(self,record):
        word=_record_word(record);L=self.layout
        rho=self.physics.density((word>>L['H'])&self.hmask,(word>>L['BETA'])&self.bmask)
        p=PAULIS[((word>>L['LX'])&7)|(((word>>L['LZ'])&7)<<3)]
        return p@rho@p.conj().T


def with_memory_error_rate(circuit, p):
    """Set the common DEPOLARIZE1/2 probability, including in REPEAT blocks."""
    if not 0 <= p <= 1:
        raise ValueError('Memory error rate must be between 0 and 1')
    embedded_rates = set()

    def rewrite(block):
        result = stim.Circuit()
        for instruction in block:
            if isinstance(instruction, stim.CircuitRepeatBlock):
                body = rewrite(instruction.body_copy())
                result.append(stim.CircuitRepeatBlock(instruction.repeat_count, body, tag=instruction.tag))
            elif instruction.name in ('DEPOLARIZE1', 'DEPOLARIZE2'):
                embedded_rates.update(instruction.gate_args_copy())
                result.append(instruction.name, instruction.targets_copy(), p, tag=instruction.tag)
            else:
                if stim.gate_data(instruction.name).is_noisy_gate and instruction.gate_args_copy():
                    raise ValueError('--p requires uniform DEPOLARIZE1/2 noise')
                result.append(instruction)
        return result

    result = rewrite(circuit)
    if len(embedded_rates) != 1:
        raise ValueError('--p requires one common noise probability in the input circuit')
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('circuit',type=Path,help='A .stim path from decode.py list')
    parser.add_argument('--shots',type=int,default=1000,help='Accepted factory outputs, or memory/surgery samples')
    parser.add_argument('--seed',type=int,default=0)
    parser.add_argument('--noise-scale',type=float,default=1.)
    parser.add_argument('--p',type=float,help='Set the absolute depolarizing probability of a uniform-noise memory circuit')
    parser.add_argument('--output',type=Path,help='Optional compact NumPy .npz sample file')
    args=parser.parse_args()
    if not 0 <= args.seed < 2**64:
        parser.error("The seed must be an unsigned 64-bit integer")
    if args.shots<0 or not np.isfinite(args.noise_scale) or args.noise_scale<0:
        parser.error('Shot count and noise scale must be finite and nonnegative')
    if args.output:
        try:
            args.output = output_path(args.output, args.circuit)
        except ValueError as error:
            parser.error(str(error))
    if not args.circuit.name.endswith('.T.json') and not args.circuit.with_suffix('.T.json').exists():
        raw = args.circuit.read_bytes()
        fingerprint = hashlib.sha256(raw).hexdigest()
        if any(s['sha256'] == fingerprint and 'sidecar_sha256' in s for s in CATALOG.values()):
            parser.error('This CCZ circuit requires its matching .T.json file')
        c = stim.Circuit(raw.decode())
        circuit_name = args.circuit.name
        if args.noise_scale != 1:
            parser.error('--noise-scale applies to factory circuits')
        if args.p is not None:
            original=c
            try:
                c=with_memory_error_rate(c,args.p)
            except ValueError as error:
                parser.error(str(error))
            if c != original:
                # Resolve the actual noisy circuit, including basis, round count and gate order.
                fingerprint=hashlib.sha256(str(c).encode()).hexdigest()
                circuit_name = f'{args.circuit.stem}_rescaled_p{args.p:g}.stim'
                for spec in CATALOG.values():
                    if spec['p']==args.p and spec['circuit'].startswith('circuits/memory/'):
                        if c == stim.Circuit.from_file(str(ROOT/spec['circuit'])):
                            circuit_name = Path(spec['circuit']).name
                            fingerprint=spec['sha256']
                            break
        d,o=c.compile_detector_sampler(seed=args.seed).sample(args.shots,separate_observables=True)
        if args.output:save_records(args.output,detectors=d,observables=o,seed=np.uint64(args.seed),circuit=circuit_name,circuit_sha256=fingerprint,p=-1. if args.p is None else args.p)
        print(json.dumps(dict(shots=args.shots,detectors=c.num_detectors,observables=c.num_observables)));return
    if args.p is not None:
        parser.error('Use --noise-scale for factory circuits')
    sampler=FastSampler(args.circuit,args.seed,args.noise_scale);accepted=0;records=[];faults=[];orbits=[]
    while accepted<args.shots:
        v,f,p=sampler.sample(min(65536,max(1000,2*(args.shots-accepted))));take=min(len(v),args.shots-accepted);accepted+=take
        if args.output:records.append(v[:take]);faults.append(f[:take]);orbits.append(p[:take])
    if args.output:
        packed=np.concatenate(records) if records else np.empty((0,sampler.native.w),np.uint64)
        save_records(
            args.output, records=packed,
            faults=np.concatenate(faults) if faults else np.empty(0, np.uint32),
            orbit=np.concatenate(orbits) if orbits else np.empty(0, np.int16),
            layout=json.dumps(sampler.layout), circuit=sampler.model['circuit'], noise_scale=args.noise_scale, seed=np.uint64(args.seed),
            sidecar_sha256=sampler.model['sidecar_sha256'], stim_sha256=sampler.model['stim_sha256'],
        )
    print(json.dumps(dict(sampler.counts,outputs=accepted)))


if __name__=='__main__':main()
