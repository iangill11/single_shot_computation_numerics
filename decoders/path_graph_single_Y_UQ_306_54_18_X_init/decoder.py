"""Single-Y surgery in the X basis."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decoders.path_graph_single_Y_UQ_306_54_18_Z_init.half_state import FloodingBP as HalfBP
from decoders.path_graph_single_Y_UQ_306_54_18_X_init.native_bp import FloodingBP as FullBP
from numba import njit
from pathlib import Path
import cupy as cp
import hashlib
import inspect
import json
import numpy as np
from decoders.path_graph_single_Y_UQ_306_54_18_X_init import osd
import re
import types




APPLY = """
extern "C" __global__ void apply_delta(
 const float* delta,const int* vertices,const int* ptr,const int* edges,
 const int offset,const int count,const int B,float* posterior) {
 int j=offset+blockIdx.x;
 int b=blockIdx.y*(32*blockDim.y)+threadIdx.y*32+threadIdx.x;
 if(b>=B || blockIdx.x>=count)return;
 float sum=0.f;
 for(int k=ptr[j];k<ptr[j+1];++k)sum+=delta[(long long)edges[k]*B+b];
 posterior[(long long)vertices[j]*B+b]+=sum;
}
"""

def install_quorum_delta_updates(dec, h, extended):
    import cupy as cp
    sparse_info = sparse_kernels_install(dec, h, extended, short_checks=False)
    h = h.tocsr(copy=True)
    assert h.has_canonical_format
    assert np.array_equal(cp.asnumpy(dec._check_order_d), np.arange(h.shape[0]))
    c2e = cp.asnumpy(dec._c2e_d).reshape(h.shape[0], dec.dc_pad)
    for row in range(h.shape[0]):
        lo, hi = h.indptr[row:row + 2]
        assert np.array_equal(c2e[row, :hi - lo], np.arange(lo, hi))
    vertices, ptr, edges, offsets = ([], [0], [], [0])
    for lo, hi in dec._layers:
        a, b = (h.indptr[lo], h.indptr[hi])
        vs, es = (h.indices[a:b], np.arange(a, b, dtype=np.int32))
        order = np.argsort(vs, kind='stable')
        vs, es = (vs[order], es[order])
        unique, starts, counts = np.unique(vs, return_index=True, return_counts=True)
        vertices.extend(unique.tolist())
        for start, count in zip(starts, counts):
            edges.extend(es[start:start + count].tolist())
            ptr.append(len(edges))
        offsets.append(len(vertices))
    assert sorted(edges) == list(range(dec.E))
    assert np.array_equal(vertices, cp.asnumpy(dec._touched_flat_d))
    assert np.array_equal(offsets, dec._touched_offsets)
    vd, pd, ed = [cp.asarray(x, dtype=cp.int32) for x in (vertices, ptr, edges)]
    apply = cp.RawKernel(APPLY, 'apply_delta')
    template = extended._TEMPLATED_KERNELS_SRC
    signature = """float* __restrict__ c2v
) {{"""
    write = 'c2v[(long long)e * B + b] = new_msg;'
    assert template.count(signature) == template.count(write) == 1
    template = template.replace(signature, """float* __restrict__ c2v, float* __restrict__ delta
) {{""")
    template = template.replace(write, """delta[(long long)e * B + b] = new_msg - c2v[(long long)e * B + b];
        """ + write)
    modules, kernels = ([], {})
    for warps in (2, dec.n_warps):
        src = template.format(dc_pad=dec.dc_pad, dv_pad=dec.dv_pad, bwarp=32, n_warps=warps, lb_min_blocks=1)
        if warps == 2:
            src = src.replace('sh_nbr         = sh_c2e + DC_PAD;', 'sh_nbr         = sh_c2e + 64;')
            src = src.replace('part_min1      = (float*)(sh_nbr + DC_PAD);', 'part_min1      = (float*)(sh_nbr + 64);')
        module = cp.RawModule(code=src)
        kernel = module.get_function('layered_check_compute_inplace')
        mem = (2 * (64 if warps == 2 else dec.dc_pad) + 4 * warps * 32) * 4
        if mem > 48 * 1024:
            kernel.max_dynamic_shared_size_bytes = mem
        modules.append(module)
        kernels[warps] = (kernel, mem)
    degree = np.diff(h.indptr)
    short = {lo: hi - lo for lo, hi in dec._layers[:2] if int(degree[lo:hi].max()) <= 64}
    layer_of_start = {lo: i for i, (lo, hi) in enumerate(dec._layers)}
    buffers, pending = ({}, [None])
    original_build = dec._build_bundle

    def build(self, B):
        buffers[B] = cp.empty((dec.E + 1, B), dtype=cp.float32)
        return original_build(B)

    def check(grid, block, args, **kwargs):
        B, lo = (int(args[6]), int(args[10]))
        pending[0] = layer_of_start[lo]
        warps = 2 if lo in short and int(grid[0]) == short[lo] else dec.n_warps
        kernel, memory = kernels[warps]
        kwargs['shared_mem'] = memory
        return kernel(grid, (32, warps), tuple(args) + (buffers[B],), **kwargs)

    def resync(grid, block, args, **kwargs):
        layer, B, count = (pending[0], int(args[4]), int(args[5]))
        assert layer is not None and offsets[layer + 1] - offsets[layer] == count
        return apply((count, (B + 255) // 256), (32, 8), (buffers[B], vd, pd, ed, np.int32(offsets[layer]), np.int32(count), np.int32(B), args[-1]))
    dec._build_bundle = types.MethodType(build, dec)
    dec._lcompute, dec._lresync_sub = (check, resync)
    dec._delta_adapter = (modules, kernels, apply, vd, pd, ed, buffers, original_build)
    return dict(sparse=sparse_info, canonical_resync_every_memory_iteration=True, short_UV_layers=short)


# Sparse kernels

sparse_kernels_SOURCE = """
extern "C" __global__ void memory_ragged(
 const float* prior_in,const float* M_prev,const float* gamma,
 const float* c2v,const int* v2e,const int B,const int n,const int E,
 float* prior_out,float* posterior,const int* degree,const int stride) {
 int v=blockIdx.x,b=blockIdx.y*32+threadIdx.x;
 if(b>=B || v>=n)return;
 long long off=(long long)v*B+b;
 float g=gamma[v];
 float bias=(1.0f-g)*prior_in[off]+g*M_prev[off];
 float sum=0.0f;
 const int* e=v2e+(long long)v*stride;
 for(int k=0;k<degree[v];k++)sum+=c2v[(long long)e[k]*B+b];
 prior_out[off]=bias;posterior[off]=bias+sum;
}
extern "C" __global__ void resync_ragged(
 const float* c2v,const int* v2e,const float* prior,const int* subset,
 const int B,const int count,const int E,const int stride,
 float* posterior,const int* degree) {
 int j=blockIdx.x,b=blockIdx.y*32+threadIdx.x;
 if(j>=count || b>=B)return;
 int v=subset[j];float sum=0.0f;
 const int* e=v2e+(long long)v*stride;
 for(int k=0;k<degree[v];k++)sum+=c2v[(long long)e[k]*B+b];
 posterior[(long long)v*B+b]=prior[(long long)v*B+b]+sum;
}
"""

def sparse_kernels_install(decoder, h, extended, *, short_checks=True):
    import cupy as cp
    h = h.tocsr()
    degree = np.bincount(h.indices, minlength=h.shape[1]).astype(np.int32)
    degrees_d = cp.asarray(degree)
    module = cp.RawModule(code=sparse_kernels_SOURCE)
    mem = module.get_function('memory_ragged')
    resync = module.get_function('resync_ragged')
    stride = np.int32(decoder.dv_pad)
    old_mem, old_resync, old_check = (decoder._mem_init, decoder._lresync_sub, decoder._lcompute)

    def mem_call(grid, block, args, **kwargs):
        return mem(grid, block, tuple(args) + (degrees_d, stride), **kwargs)

    def resync_call(grid, block, args, **kwargs):
        kwargs.pop('shared_mem', None)
        return resync(grid, block, tuple(args) + (degrees_d,), **kwargs)
    decoder._mem_init = mem_call
    decoder._lresync_sub = resync_call
    roots = {}
    low_module = None
    if short_checks:
        assert np.array_equal(cp.asnumpy(decoder._check_order_d), np.arange(h.shape[0]))
        dc = np.diff(h.indptr)
        for lo, hi in decoder._layers[:2]:
            assert int(dc[lo:hi].max()) <= 64
            roots[int(lo)] = int(hi - lo)
        src = extended._TEMPLATED_KERNELS_SRC.format(dc_pad=decoder.dc_pad, dv_pad=decoder.dv_pad, bwarp=32, n_warps=2, lb_min_blocks=1)
        a = 'sh_nbr         = sh_c2e + DC_PAD;'
        b = 'part_min1      = (float*)(sh_nbr + DC_PAD);'
        assert src.count(a) == 1 and src.count(b) == 1
        src = src.replace(a, 'sh_nbr         = sh_c2e + 64;')
        src = src.replace(b, 'part_min1      = (float*)(sh_nbr + 64);')
        low_module = cp.RawModule(code=src)
        low = low_module.get_function('layered_check_compute_inplace')

        def check_call(grid, block, args, **kwargs):
            start = int(args[10])
            if start in roots and int(grid[0]) == roots[start]:
                kwargs['shared_mem'] = (2 * 64 + 4 * 2 * 32) * 4
                return low(grid, (32, 2), args, **kwargs)
            return old_check(grid, block, args, **kwargs)
        decoder._lcompute = check_call
    decoder._sparse_adapter = (module, low_module, degrees_d, old_mem, old_resync, old_check)
    return dict(variable_degree_mean=float(degree.mean()), variable_degree_max=int(degree.max()), padded_variable_stride=int(decoder.dv_pad), short_UV_layers=roots)


# Gpu parity

class ExactParity:

    def __init__(self, h, l, relevant):
        import cupy as cp
        import cupyx.scipy.sparse as cusp
        for matrix in (h, l):
            assert np.isin(matrix.data, [0, 1]).all()
            assert int(np.diff(matrix.indptr).max(initial=0)) < 2 ** 24
        self.cp = cp
        self.h = h
        self.H = cusp.csr_matrix(h.astype(np.float32))
        self.L = cusp.csr_matrix(l.astype(np.float32))
        self.R = cp.asarray(relevant, dtype=cp.int64)

    def run(self, words, target):
        cp = self.cp
        assert words.dtype == np.uint8 and words.ndim == 2 and (words.shape == (len(target), self.h.shape[1]))
        x = cp.ascontiguousarray(cp.asarray(words).T, dtype=cp.float32)
        parity = ((self.H @ x).astype(cp.uint32) & 1).astype(cp.uint8) ^ cp.asarray(np.ascontiguousarray(target.T))
        prediction = cp.asnumpy(((self.L @ x).astype(cp.uint32) & 1).astype(cp.uint8)).T
        return prediction, cp.asnumpy(cp.sum(parity[self.R], axis=0, dtype=cp.int32))


# Flat variables

flat_variables_SOURCE = """
extern "C" __global__ void memory_flat(
 const float* prior_in,const float* M_prev,const float* gamma,
 const float* c2v,const int* v2e,const int B,const int n,const int E,
 float* prior_out,float* posterior,const int* degree,const int stride) {
 long long flat=(long long)blockIdx.x*blockDim.x+threadIdx.x;
 if(flat>=(long long)n*B)return;
 int v=flat/B,b=flat%B;
 long long off=(long long)v*B+b;
 float g=gamma[v];
 float bias=(1.0f-g)*prior_in[off]+g*M_prev[off];
 float sum=0.0f;
 const int* e=v2e+(long long)v*stride;
 for(int k=0;k<degree[v];k++)sum+=c2v[(long long)e[k]*B+b];
 prior_out[off]=bias;posterior[off]=bias+sum;
}
extern "C" __global__ void resync_flat(
 const float* c2v,const int* v2e,const float* prior,const int* subset,
 const int B,const int count,const int E,const int stride,
 float* posterior,const int* degree) {
 long long flat=(long long)blockIdx.x*blockDim.x+threadIdx.x;
 if(flat>=(long long)count*B)return;
 int j=flat/B,b=flat%B;
 int v=subset[j];float sum=0.0f;
 const int* e=v2e+(long long)v*stride;
 for(int k=0;k<degree[v];k++)sum+=c2v[(long long)e[k]*B+b];
 posterior[(long long)v*B+b]=prior[(long long)v*B+b]+sum;
}
extern "C" __global__ void delta_flat(
 const float* delta,const int* vertices,const int* ptr,const int* edges,
 const int offset,const int count,const int B,float* posterior) {
 long long flat=(long long)blockIdx.x*blockDim.x+threadIdx.x;
 if(flat>=(long long)count*B)return;
 int j=offset+flat/B,b=flat%B;
 float sum=0.f;
 for(int k=ptr[j];k<ptr[j+1];++k)sum+=delta[(long long)edges[k]*B+b];
 posterior[(long long)vertices[j]*B+b]+=sum;
}
"""

def flat_variables_install(dec, h, extended, runtime):
    import cupy as cp
    assert runtime in ('delta', 'original') and dec.n_warps == 32 and (dec.num_slots == 1) and dec.rebatch
    old_mem, old_resync = (dec._mem_init, dec._lresync_sub)
    mc = inspect.getclosurevars(old_mem).nonlocals
    rc = inspect.getclosurevars(old_resync).nonlocals
    assert {'degrees_d', 'stride', 'mem'} <= mc.keys()
    if runtime == 'delta':
        assert {'pending', 'offsets', 'buffers', 'vd', 'pd', 'ed'} <= rc.keys()
    else:
        assert {'degrees_d', 'resync'} <= rc.keys()
    module = cp.RawModule(code=flat_variables_SOURCE)
    memory = module.get_function('memory_flat')
    resync = module.get_function('resync_flat')
    delta = module.get_function('delta_flat')
    _ = (memory.attributes, resync.attributes, delta.attributes)

    def mem_call(grid, block, args, **kwargs):
        B, n = (int(args[5]), int(args[6]))
        return memory(((n * B + 255) // 256,), (256,), tuple(args) + (mc['degrees_d'], mc['stride']), **kwargs)

    def resync_call(grid, block, args, **kwargs):
        B, count = (int(args[4]), int(args[5]))
        kwargs.pop('shared_mem', None)
        if runtime == 'delta':
            layer = rc['pending'][0]
            assert layer is not None and rc['offsets'][layer + 1] - rc['offsets'][layer] == count
            arguments = (rc['buffers'][B], rc['vd'], rc['pd'], rc['ed'], np.int32(rc['offsets'][layer]), np.int32(count), np.int32(B), args[-1])
            return delta(((count * B + 255) // 256,), (256,), arguments, **kwargs)
        return resync(((count * B + 255) // 256,), (256,), tuple(args) + (rc['degrees_d'],), **kwargs)
    dec._mem_init, dec._lresync_sub = (mem_call, resync_call)
    dec._flat_variables_adapter = (module, old_mem, old_resync)


# Check width

_CACHE = {}

def check_width_install(dec, h, extended, runtime):
    import cupy as cp
    assert runtime in ('delta', 'original') and dec.n_warps == 32 and (dec.num_slots == 1) and dec.rebatch
    assert np.array_equal(cp.asnumpy(dec._check_order_d), np.arange(h.shape[0]))
    old = dec._lcompute
    closure = inspect.getclosurevars(old).nonlocals
    roots = {int(lo): int(hi - lo) for lo, hi in dec._layers[:2]}
    dc = np.diff(h.indptr)
    assert all((int(dc[lo:lo + count].max()) <= 64 for lo, count in roots.items()))
    if runtime == 'delta':
        assert {'pending', 'layer_of_start', 'buffers', 'kernels'} <= closure.keys()
        assert set(closure['kernels']) == {2, 32}
    else:
        assert closure['roots'] == roots
    template = extended._TEMPLATED_KERNELS_SRC
    if runtime == 'delta':
        signature = """float* __restrict__ c2v
) {{"""
        write = 'c2v[(long long)e * B + b] = new_msg;'
        assert template.count(signature) == template.count(write) == 1
        template = template.replace(signature, """float* __restrict__ c2v, float* __restrict__ delta
) {{""")
        template = template.replace(write, """delta[(long long)e * B + b] = new_msg - c2v[(long long)e * B + b];
        """ + write)
    signature = hashlib.sha256(template.encode()).hexdigest()
    held = {}
    old_build = dec._build_bundle

    def compile_kernel(B, warps):
        width = 1 << (B - 1).bit_length()
        key = (signature, dec.dc_pad, dec.dv_pad, width, warps)
        if key not in _CACHE:
            src = template.format(dc_pad=dec.dc_pad, dv_pad=dec.dv_pad, bwarp=width, n_warps=warps, lb_min_blocks=1)
            if warps == 2:
                a = 'sh_nbr         = sh_c2e + DC_PAD;'
                b = 'part_min1      = (float*)(sh_nbr + DC_PAD);'
                assert src.count(a) == src.count(b) == 1
                src = src.replace(a, 'sh_nbr         = sh_c2e + 64;').replace(b, 'part_min1      = (float*)(sh_nbr + 64);')
            module = cp.RawModule(code=src)
            kernel = module.get_function('layered_check_compute_inplace')
            mem = (2 * (64 if warps == 2 else dec.dc_pad) + 4 * warps * width) * 4
            if mem > 48 * 1024:
                kernel.max_dynamic_shared_size_bytes = mem
            _CACHE[key] = (module, kernel, mem)
        held[key] = _CACHE[key][0]
        return _CACHE[key]

    def build(self, B):
        if B <= 16:
            for warps in (2, 32):
                compile_kernel(B, warps)
        return old_build(B)

    def check(grid, block, args, **kwargs):
        B, lo = (int(args[6]), int(args[10]))
        if B > 16:
            return old(grid, block, args, **kwargs)
        width = 1 << (B - 1).bit_length()
        warps = 2 if lo in roots and int(grid[0]) == roots[lo] else 32
        key = (signature, dec.dc_pad, dec.dv_pad, width, warps)
        assert key in _CACHE, 'Compile outside graph capture'
        module, kernel, mem = _CACHE[key]
        if runtime == 'delta':
            closure['pending'][0] = closure['layer_of_start'][lo]
            args = tuple(args) + (closure['buffers'][B],)
        kwargs['shared_mem'] = mem
        return kernel((int(grid[0]), (B + width - 1) // width), (width, warps), args, **kwargs)
    import types
    dec._build_bundle = types.MethodType(build, dec)
    dec._lcompute = check
    dec._check_width_adapter = (old, old_build, held, signature)


# Bank seeds

DOMAIN = 'Y_X_GARI_Q2_RARE_BANK_V1'

SCHEMA_VERSION = 1

BANK_ORDER = (1, 2, 3, 4, 5, 6, 7, 8)

NUM_SETS = 64

MODULUS = 1 << 32

MAX_NONCES = 4096

VENDOR_PRIOR_INDEX = 0

VENDOR_CHUNK_START = 0

class SeedBankDerivationError(ValueError):
    """All bounded nonce candidates overlap a previously reserved schedule."""

def _integer(name, value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f'{name} must be an integer in [{minimum}, {maximum}]')
    return value

def _circuit_digest(value):
    if not isinstance(value, str) or re.fullmatch('[0-9a-f]{64}', value) is None:
        raise ValueError('circuit_sha256 must be exactly 64 lowercase hexadecimal characters')
    return value

def vendor_leg_seed(base_seed, leg, *, prior_index=0, chunk_start=0):
    """Compute the disordered leg seed with unsigned 32-bit wraparound. Bank derivation uses a prior index and chunk offset of zero."""
    _integer('base_seed', base_seed, 0, MODULUS - 1)
    _integer('leg', leg, 1, NUM_SETS)
    _integer('prior_index', prior_index, 0, MODULUS - 1)
    _integer('chunk_start', chunk_start, 0, MODULUS - 1)
    return base_seed + prior_index * 100003 + leg * 7919 + chunk_start * 2654435761 & MODULUS - 1

def vendor_leg_seeds(base_seed):
    """The actual 64 gamma seeds for the fixed one-prior, one-call bank."""
    return tuple((vendor_leg_seed(base_seed, leg) for leg in range(1, NUM_SETS + 1)))

def canonical_seed_input(circuit_sha256, physical_chunk_seed, bank_index, nonce):
    """Canonical ASCII JSON bytes; the full uint64 physical seed is preserved."""
    _circuit_digest(circuit_sha256)
    _integer('physical_chunk_seed', physical_chunk_seed, 0, (1 << 64) - 1)
    _integer('bank_index', bank_index, BANK_ORDER[0], BANK_ORDER[-1])
    _integer('nonce', nonce, 0, MAX_NONCES - 1)
    payload = dict(domain=DOMAIN, schema_version=SCHEMA_VERSION, circuit_sha256=circuit_sha256, physical_chunk_seed=physical_chunk_seed, bank_index=bank_index, nonce=nonce, num_sets=NUM_SETS, vendor_prior_index=VENDOR_PRIOR_INDEX, vendor_chunk_start=VENDOR_CHUNK_START)
    return json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode('ascii')

def _seed_from_canonical(payload):
    return int.from_bytes(hashlib.sha256(payload).digest()[:4], 'little')

def overlaps_reserved_gamma_seeds(base_seed, reserved_gamma_seeds):
    """Detect shifted overlaps even when base seeds themselves are distinct."""
    reserved = set(reserved_gamma_seeds)
    for seed in reserved:
        _integer('reserved_gamma_seed', seed, 0, MODULUS - 1)
    return not reserved.isdisjoint(vendor_leg_seeds(base_seed))

@dataclass(frozen=True)
class BankSeed:
    bank_index: int
    nonce: int
    base_seed: int
    canonical_input_sha256: str
    gamma_leg_seeds: tuple[int, ...]

    def as_dict(self):
        return dict(bank_index=self.bank_index, nonce=self.nonce, base_seed=self.base_seed, canonical_input_sha256=self.canonical_input_sha256, gamma_leg_seeds=list(self.gamma_leg_seeds))

def derive_banks(circuit_sha256, physical_chunk_seed, *, bank_order=BANK_ORDER, max_nonces=MAX_NONCES):
    """Reserve the chunk-seed schedule first, then choose eight banks in order. Reserve each bank’s 64 disordered leg seeds before selecting the next bank."""
    _circuit_digest(circuit_sha256)
    _integer('physical_chunk_seed', physical_chunk_seed, 0, (1 << 64) - 1)
    if type(bank_order) is not tuple or bank_order != BANK_ORDER:
        raise ValueError('bank_order must be exactly the tuple (1, 2, 3, 4, 5, 6, 7, 8)')
    _integer('max_nonces', max_nonces, 1, MAX_NONCES)
    original_base_seed = physical_chunk_seed & MODULUS - 1
    reserved = set(vendor_leg_seeds(original_base_seed))
    result = []
    for bank_index in bank_order:
        for nonce in range(max_nonces):
            payload = canonical_seed_input(circuit_sha256, physical_chunk_seed, bank_index, nonce)
            base_seed = _seed_from_canonical(payload)
            if overlaps_reserved_gamma_seeds(base_seed, reserved):
                continue
            seeds = vendor_leg_seeds(base_seed)
            result.append(BankSeed(bank_index, nonce, base_seed, hashlib.sha256(payload).hexdigest(), seeds))
            reserved.update(seeds)
            break
        else:
            raise SeedBankDerivationError(f'No disjoint seed for bank {bank_index} in {max_nonces} nonces')
    return tuple(result)


# Candidate adapter

def checked_candidates(h, l, weights, syndrome, supports):
    weights = np.asarray(weights, np.float64)
    classes = {}
    for label, support in supports:
        support = np.asarray(support, np.int64)
        if len(np.unique(support)) != len(support) or np.any(support < 0) or np.any(support >= h.shape[1]):
            raise ValueError('Invalid correction support')
        word = np.zeros(h.shape[1], np.uint8)
        word[support] = 1
        if np.any((np.asarray(h @ word.astype(np.int32)).ravel() % 2).astype(np.uint8) ^ syndrome):
            raise ValueError('Candidate violates complete H')
        prediction = (np.asarray(l @ word.astype(np.int32)).ravel() % 2).astype(np.uint8)
        logical = int.from_bytes(np.packbits(prediction, bitorder='little').tobytes(), 'little')
        cost = float(weights[support].sum(dtype=np.float64))
        record = dict(label=label, support=support.tolist(), prediction=prediction.tolist(), full_channel_cost=cost, support_count=len(support), logical_class=logical)
        if logical not in classes or cost < classes[logical]['full_channel_cost']:
            classes[logical] = record
    choices = sorted(classes.values(), key=lambda c: (c['full_channel_cost'], c['label']))
    if not choices:
        raise ValueError('No complete-H-consistent candidate')
    return dict(best=choices[0], retained_distinct_class_candidates=choices, second_distinct_class_gap=None if len(choices) < 2 else choices[1]['full_channel_cost'] - choices[0]['full_channel_cost'])

def repair_candidate(state, syndrome, posterior, *, method='OSD0', incumbent=None):
    posterior = np.asarray(posterior, np.float64)
    if posterior.shape != (state['h'].shape[1],) or not np.isfinite(posterior).all():
        raise ValueError('Invalid posterior')
    sources = []
    if incumbent is not None:
        incumbent = np.asarray(incumbent, np.uint8)
        if incumbent.shape != posterior.shape or not np.isin(incumbent, [0, 1]).all():
            raise ValueError('Invalid incumbent')
        if not np.any((np.asarray(state['h'] @ incumbent.astype(np.int32)).ravel() % 2).astype(np.uint8) ^ syndrome):
            sources.append(('retained_complete_H_incumbent', np.flatnonzero(incumbent)))
    if method == 'OSD0':
        hard = (posterior < 0).astype(np.uint8)
        residual = (np.asarray(state['h'] @ hard.astype(np.int32)).ravel() % 2).astype(np.uint8) ^ syndrome
        correction, stats = repair(state['hw'], residual, np.abs(posterior))
        hard[correction] ^= 1
        sources.append(('original_OSD0', np.flatnonzero(hard)))
    elif method == 'OSD1':
        candidates, stats = osd.repair_channel_list(state['hw'], state['lw'], syndrome, posterior, state['weights'], retain_classes=8)
        sources.extend(candidates)
    else:
        raise ValueError('Unknown method')
    result = checked_candidates(state['h'], state['l'], state['weights'], syndrome, sources)
    result['original_helper_stats'] = stats
    result['method'] = method
    return result


# Osd0 column basis

def column_words(matrix):
    matrix = matrix.tocsc()
    return [sum((1 << int(r) for r in matrix.indices[matrix.indptr[j]:matrix.indptr[j + 1]])) for j in range(matrix.shape[1])]

def vector_word(vector):
    return int.from_bytes(np.packbits(np.asarray(vector, dtype=np.uint8), bitorder='little').tobytes(), 'little')

def repair(words, residual, reliability, *, early_stop=True, record_order=False):
    """Return repair-column IDs and elimination statistics; no truth inputs."""
    reliability = np.asarray(reliability)
    if not np.isfinite(reliability).all():
        raise ValueError('Nonfinite BP reliability')
    if np.any(reliability < 0):
        raise ValueError('Reliability must be abs(posterior)')
    target = vector_word(residual)
    original_target = target
    coefficients = 0
    basis = {}
    basis_columns = []
    examined = 0
    ordered_columns = []
    if not target and early_stop:
        return (np.empty(0, np.int64), dict(columns_examined=0, basis_size=0))
    for raw in np.argsort(reliability, kind='stable'):
        col = int(raw)
        examined += 1
        value = words[col]
        expression = 0
        if record_order:
            ordered_columns.append(col)
        while value:
            pivot = value.bit_length() - 1
            old = basis.get(pivot)
            if old is None:
                expression ^= 1 << len(basis_columns)
                basis[pivot] = (value, expression)
                basis_columns.append(col)
                break
            value ^= old[0]
            expression ^= old[1]
        while target:
            item = basis.get(target.bit_length() - 1)
            if item is None:
                break
            target ^= item[0]
            coefficients ^= item[1]
        if not target and early_stop:
            break
    if target:
        raise ValueError('Residual syndrome outside matrix image')
    selected = []
    replayed = 0
    while coefficients:
        k = (coefficients & -coefficients).bit_length() - 1
        coefficients &= coefficients - 1
        col = basis_columns[k]
        selected.append(col)
        replayed ^= words[col]
    assert replayed == original_target
    diagnostic = dict(columns_examined=examined, basis_size=len(basis_columns))
    if record_order:
        diagnostic['ordered_columns'] = ordered_columns
    return (np.asarray(sorted(selected), np.int64), diagnostic)



SIGMA = 5.0

ALPHA_PER_WINDOW = 0.0001

COMPARISON_TOLERANCE = 1e-08

def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()

@njit(nogil=True, cache=False)
def _packed_scores(packed, weights, bucket_index, membership, bit_lookup):
    nrows = len(packed)
    nbuckets, nwindows = membership.shape
    result = np.zeros((nrows, nwindows), np.float64)
    for row in range(nrows):
        buckets = np.zeros(nbuckets, np.float64)
        for byte_index in range(packed.shape[1]):
            value = int(packed[row, byte_index])
            while value:
                low = value & -value
                column = 8 * byte_index + bit_lookup[low]
                if column < len(weights):
                    buckets[bucket_index[column]] += weights[column]
                value ^= low
        for b in range(nbuckets):
            if buckets[b] != 0:
                for window in range(nwindows):
                    if membership[b, window]:
                        result[row, window] += buckets[b]
    return result

class RoundGuard:

    @classmethod
    def from_constants(cls, path):
        path = Path(path)
        metadata = json.loads(path.with_suffix('.json').read_text())
        if _sha(path) != metadata['constants_sha256']:
            raise ValueError('Guard constants checksum mismatch')
        self = cls()
        with np.load(path, allow_pickle=False) as z:
            self.weights = z['weights'].copy()
            self.bucket_index = z['bucket_index'].copy()
            self.origin_patterns = z['origin_patterns'].copy()
            self.membership = z['membership'].copy()
            self.thresholds = z['thresholds'].copy()
            self.means = z['means'].copy()
            self.sds = z['sds'].copy()
            self.window_names = z['window_names'].tolist()
            policy = json.loads(str(z['policy_json']))
            self.policy_sha256 = str(z['policy_sha256'])
        if hashlib.sha256(_canonical(policy)).hexdigest() != self.policy_sha256:
            raise ValueError('Guard policy checksum mismatch')
        if metadata['policy_sha256'] != self.policy_sha256:
            raise ValueError('Guard metadata policy mismatch')
        assert policy['sigma'] == SIGMA and policy['alpha_per_window'] == ALPHA_PER_WINDOW
        assert policy['comparison_tolerance'] == COMPARISON_TOLERANCE
        assert self.membership.shape == (len(self.origin_patterns), 13)
        assert len(self.weights) == len(self.bucket_index)
        assert np.all(np.isfinite(self.thresholds))
        self.metadata = metadata
        self._bit_lookup = np.zeros(256, np.int16)
        for bit in range(8):
            self._bit_lookup[1 << bit] = bit
        return self

    def _scores(self, packed):
        packed = np.asarray(packed)
        if packed.dtype != np.uint8 or packed.ndim != 2 or packed.shape[1] != (len(self.weights) + 7) // 8:
            raise ValueError('Expected packed uint8 correction rows, little-endian bits, exact model width')
        return _packed_scores(np.ascontiguousarray(packed), self.weights, self.bucket_index, self.membership, self._bit_lookup)

    def check_packed(self, packed):
        """Return one routing flag per packed correction word."""
        scores = self._scores(packed)
        return np.any(scores >= self.thresholds[None, :] - COMPARISON_TOLERANCE, axis=1)

    def score_packed(self, packed):
        """Return the per-window scores, threshold crossings, and per-shot trigger."""
        scores = self._scores(packed)
        hits = scores >= self.thresholds[None, :] - COMPARISON_TOLERANCE
        return dict(trigger=np.any(hits, axis=1), window_trigger=hits, window_scores=scores)

    def check_support(self, support):
        support = np.asarray(support)
        if support.ndim != 1 or (len(support) and (not np.issubdtype(support.dtype, np.integer))):
            raise ValueError('Expected one integer support vector')
        support = support.astype(np.int64)
        if np.any(support < 0) or np.any(support >= len(self.weights)) or len(np.unique(support)) != len(support):
            raise ValueError('Invalid or repeated correction support column')
        buckets = np.bincount(self.bucket_index[support], weights=self.weights[support], minlength=len(self.origin_patterns))
        scores = buckets @ self.membership
        hits = scores >= self.thresholds - COMPARISON_TOLERANCE
        return dict(trigger=bool(np.any(hits)), windows=[name for name, hit in zip(self.window_names, hits) if hit], window_trigger=hits.tolist(), window_scores=scores.tolist(), thresholds=self.thresholds.tolist(), policy_sha256=self.policy_sha256)


# Pipeline perf

def csr(z, k):
    import scipy.sparse as sp
    return sp.csr_matrix((z[k + '_data'], z[k + '_indices'], z[k + '_indptr']), shape=tuple(z[k + '_shape']))


# Joint

RARE_LABELS = tuple((f'rare_original_320_sets64_bank{i}' for i in range(1, 9)))

def joint_model(root):
    from decoders.shared import gari as extended
    with np.load(root / 'joint.npz') as z:
        h, l, p = (csr(z, 'h'), csr(z, 'l'), z['probs'].copy())
        relevant = z['gari_relevant_rows'].copy()
        native = z['gari_layers'].copy()
        nd = int(z['gari_n_detectors'])
        bounds = z['gari_col_block_bounds']
        answer = {'ebarZ': 3, 'ebarX': 4}[str(z['gari_answer_block'])]
        a, zend = map(int, bounds[answer:answer + 2])
        rp = z['gari_relevant_priors'].copy()
    with np.load(root / 'projection.npz') as z:
        projection = z['selected_original_detector_ids'].copy()
    with np.load(root / 'answer.npz') as z:
        answer_h, answer_l = (csr(z, 'h'), csr(z, 'l'))
        if tuple(z['full_gari_answer_column_bounds']) != (a, zend):
            raise ValueError('The answer and joint graphs select different fault columns')
    llr = np.log((1 - p) / p).astype(np.float32)
    weight = np.zeros(h.shape[1], np.float32)
    exact_weight = np.log((1 - rp) / rp).astype(np.float64)
    weight[a:zend] = np.abs(exact_weight).astype(np.float32)
    cuts = np.linspace(int(native[2, 0]), int(native[2, 1]), 65, dtype=np.int64)
    layers = [tuple(map(int, r)) for r in native[:2]] + [(int(x), int(y)) for x, y in zip(cuts[:-1], cuts[1:]) if y > x]
    model = dict(h=h, l=l, p=p, relevant=relevant, native=native, nd=nd, a=a, zend=zend, rp=rp, projection=projection, answer_h=answer_h, answer_l=answer_l, llr=llr, weight=weight, exact_weight=exact_weight, layers=tuple(layers), extended=extended)
    model.update(dc_pad=int(np.diff(h.indptr).max()), dv_pad=int(np.diff(h.tocsc().indptr).max()))
    return model

def confirm(root, plan, ids, raw, packed, prediction, accepted, costs, counts, stages, candidates_by_shot, seed, answer_projection):
    import cupy as cp
    model = joint_model(root)
    h, l = model['h'], model['l']
    relevant, nd = model['relevant'], model['nd']
    a, zend = model['a'], model['zend']
    projection, answer_h, answer_l = (model[name] for name in ('projection', 'answer_h', 'answer_l'))
    llr, weight, exact_weight, layers, extended = (model[name] for name in ('llr', 'weight', 'exact_weight', 'layers', 'extended'))
    selected = np.unpackbits(raw[ids], axis=1, count=raw.shape[1] * 8, bitorder='little')[:, projection]
    parity = ExactParity(h, l, relevant)
    choices = {int(gid): {int(c['logical_class']): dict(c) for c in candidates_by_shot[int(gid)]} for gid in ids}
    confirmations = {int(gid): set() for gid in ids}
    regular = [tuple(row) for row in plan['phases']]
    units = [(r, i, n, int(seed % 2 ** 32), f'{r}_{i}' + (f'_sets{n}' if n != 16 else '')) for r, i, n in regular]
    banks = derive_banks(plan['circuit_sha256'], int(seed))
    units.extend((('original', 320, 64, bank.base_seed, RARE_LABELS[i]) for i, bank in enumerate(banks)))
    for index, (runtime, iterations, num_sets, base_seed, label) in enumerate(units):
        incoming = np.asarray([i for i, gid in enumerate(ids) if not accepted[int(gid)]], np.int64)
        if not len(incoming):
            break
        phase = extended.QuorumPhase('joint_fixed_warning_confirmation', [(1.0, 0.0)], num_sets=num_sets, leg_max_iter=iterations, gamma0=0.1, gamma0_iters=iterations, gamma_center=0.21, gamma_width=0.9, alpha=0.95, alpha_const=False, tau=5.0, quorum=2)
        B = 32 if num_sets > 16 else 512 if len(incoming) > 64 else 64 if len(incoming) > 32 else 32
        dec = extended.LayeredQuorumBP(h, llr, obs_matrix=l, phase=phase, batch_size=B, dc_pad=model['dc_pad'], dv_pad=model['dv_pad'], base_seed=base_seed, rebatch=True, num_slots=1, n_warps=32, conv_rows=relevant, weight_llr=weight, layers=layers)
        if runtime == 'delta':
            install_quorum_delta_updates(dec, h, extended)
        else:
            sparse_kernels_install(dec, h, extended)
        check_width_install(dec, h, extended, runtime)
        flat_variables_install(dec, h, extended, runtime)
        for lo in range(0, len(incoming), B):
            loc = incoming[lo:lo + B]
            U = len(loc)
            target = np.zeros((U, h.shape[0]), np.uint8)
            target[:U, :nd] = selected[loc]
            r = dec.run(target)
            cp.cuda.runtime.deviceSynchronize()
            words = np.asarray(r['correction'][:U], np.uint8)
            answer_words = words[:, a:zend]
            pred, residual_counts = parity.run(words, target)
            check = np.asarray((answer_l.astype(np.int32) @ answer_words.astype(np.int32).T).T % 2, np.uint8)
            if not np.array_equal(pred, check):
                raise ValueError('Joint and answer graphs predict different logical bits')
            valid = np.asarray(r['converged'][:U], bool)
            if residual_counts[valid].any() or np.any(np.asarray(r['n_conv'][:U])[valid] < 2):
                raise ValueError('Joint recovery failed its syndrome or quorum check')
            for j in np.flatnonzero(valid):
                gid = int(ids[loc[j]])
                logical = int.from_bytes(np.packbits(pred[j], bitorder='little').tobytes(), 'little')
                confirmations[gid].add(logical)
                support = np.flatnonzero(answer_words[j])
                cost = float(exact_weight[support].sum(dtype=np.float64))
                candidate = dict(label=f'joint_{label}_q2', support=support.tolist(), prediction=pred[j].tolist(), full_channel_cost=cost, support_count=len(support), logical_class=logical)
                if logical not in choices[gid] or cost < choices[gid][logical]['full_channel_cost']:
                    choices[gid][logical] = candidate
                ranked = sorted(choices[gid].values(), key=lambda c: (c['full_channel_cost'], c['label']))
                best = ranked[0]
                word = np.zeros(answer_h.shape[1], np.uint8)
                word[best['support']] = 1
                expected = np.unpackbits(raw[gid], count=raw.shape[1] * 8, bitorder='little')[answer_projection]
                if not np.array_equal(np.asarray(answer_h @ word.astype(np.int32)).ravel() % 2, expected):
                    raise ValueError('Selected correction disagrees with the answer syndrome')
                packed[gid] = np.packbits(word, bitorder='little')
                prediction[gid] = best['prediction']
                costs[gid] = best['full_channel_cost']
                counts[gid] = best['support_count']
                accepted[gid] = int(best['logical_class']) in confirmations[gid]
                if accepted[gid]:
                    stages[gid] = 5 + index
        del dec
        cp.get_default_memory_pool().free_all_blocks()


_pack_corrections = cp.ElementwiseKernel(
    'raw uint8 corrections, int32 batch_size, int32 variables', 'uint8 packed',
    """
    int shot = i % batch_size;
    int first = (i / batch_size) * 8;
    unsigned char byte = 0;
    for (int bit = 0; bit < 8 && first + bit < variables; ++bit) {
        byte |= corrections[(first + bit) * (long long)batch_size + shot] << bit;
    }
    packed = byte;
    """, 'pack_y_corrections')


@njit(nogil=True)
def _summarize_corrections(packed, logical_columns):
    labels = np.zeros(len(packed), np.uint64)
    counts = np.zeros(len(packed), np.int64)
    for shot in range(len(packed)):
        for byte in range(packed.shape[1]):
            value = int(packed[shot, byte])
            bit = 0
            while value:
                if value & 1:
                    labels[shot] ^= logical_columns[8 * byte + bit]
                    counts[shot] += 1
                value >>= 1
                bit += 1
    return labels, counts


# Entry

def predict(root, records, first_shot=0, seed=0):
    settings = json.loads((root / 'settings.json').read_text())
    cut = settings['thresholds']
    with np.load(root / 'answer.npz') as z:
        h, l, p = (csr(z, 'h'), csr(z, 'l'), z['probs'].copy())
        projection = z['relevant_original_detector_indices']
    selected = np.empty((len(records), len(projection)), dtype=np.uint8)
    for start in range(0, len(records), 128):
        selected[start:start + 128] = records[start:start + 128, projection]
    logical_columns = np.zeros(l.shape[1], dtype=np.uint64)
    for row in range(l.shape[0]):
        cols = slice(l.indptr[row], l.indptr[row + 1])
        odd = (l.data[cols] & 1).astype(bool)
        np.bitwise_xor.at(logical_columns, l.indices[cols][odd], np.uint64(1) << np.uint64(row))
    shifts = np.arange(l.shape[0], dtype=np.uint64)
    llr = np.log((1 - p) / p).astype(np.float32)
    weights = np.log((1 - p) / p).astype(np.float64)
    weight = cp.asarray(weights)
    guard = RoundGuard.from_constants(root / 'guard.npz')
    n = len(records)
    resolved = np.zeros(n, bool)
    words = np.zeros((n, (h.shape[1] + 7) // 8), np.uint8)
    prediction = np.zeros((n, l.shape[0]), np.uint8)
    costs = np.zeros(n, float)
    counts = np.zeros(n, np.int64)
    stages = np.zeros(n, np.int64)
    warned = np.zeros(n, bool)
    specs = ((4, 128, 2), (10, 128, 2), (40, 128, 10), (80, 256, 10))
    decoders = {}

    def run(ids, stage, with_posterior=False):
        if stage not in decoders:
            iterations, k, sp = specs[stage]
            cls = FullBP if stage else HalfBP
            decoders[stage] = cls(h, llr, schedule='layered', n_iters=iterations, K=k, n_legs=1, alpha_schedule='ramp', alpha_max=1.0, alpha_tau=2.0, algorithm='hybrid', hybrid_sp_iters=sp, offset=0.0, fast_var_resync=True, var_nwy=8, dc_pad=int(np.diff(h.indptr).max()), dv_pad=int(np.diff(h.tocsc().indptr).max()), return_posterior=False, base_seed=202611061800, verbose=False)
        b = max(32, 1 << (len(ids) - 1).bit_length())
        bundle = decoders[stage]._get_or_build_graph(b)
        inputs = np.zeros((b, h.shape[0]), np.uint8)
        inputs[:len(ids)] = selected[ids]
        bundle.synd[...] = cp.ascontiguousarray(cp.asarray(inputs).T)
        bundle.graph.launch()
        cp.cuda.Stream.null.synchronize()
        if not bool(cp.all(cp.isfinite(bundle.posterior))):
            raise ValueError('Nonfinite BP posterior')
        if with_posterior:
            return cp.asnumpy(cp.ascontiguousarray(bundle.posterior[:, :len(ids)].T))
        good = cp.asnumpy(bundle.residual[:len(ids)]) == 0
        hits = ids[good]
        if len(hits):
            byte_count = words.shape[1]
            packed = _pack_corrections(bundle.correction, np.int32(b), np.int32(h.shape[1]), size=byte_count * b)
            corrections = cp.asnumpy(packed.reshape(byte_count, b)[:, :len(ids)].T)[good]
            labels, support_counts = _summarize_corrections(corrections, logical_columns)
            costs[hits] = cp.asnumpy(cp.sum(bundle.correction[:, :len(ids)] * weight[:, None], axis=0, dtype=cp.float64))[good]
            counts[hits] = support_counts
            prediction[hits] = (labels[:, None] >> shifts) & np.uint64(1)
            words[hits] = corrections
            resolved[hits] = True
            stages[hits] = stage
            warned[hits] = (costs[hits] >= cut['review_cost'] - 1e-08) | (counts[hits] >= cut['review_count']) | guard.check_packed(words[hits])

    def review_groups():
        # Keep posterior batches in increasing shot order across front cohorts.
        waiting = []
        for lo in range(0, n, 65536):
            stop = min(n, lo + 65536)
            for stage in range(4):
                positions = lo + np.flatnonzero(~resolved[lo:stop])
                for j in range(0, len(positions), 1024):
                    run(positions[j:j + 1024], stage)
            waiting.extend(lo + np.flatnonzero(warned[lo:stop] | ~resolved[lo:stop]))
            full = len(waiting) - len(waiting) % 1024
            for offset in range(0, full, 1024):
                yield np.asarray(waiting[offset:offset + 1024], dtype=np.int64)
            waiting = waiting[full:]
        if waiting:
            yield np.asarray(waiting, dtype=np.int64)

    candidates_by_shot = {}
    state = None

    def repair_one(entry):
        gid, post = entry
        incumbent = np.unpackbits(words[gid], count=h.shape[1], bitorder='little') if resolved[gid] else None
        return gid, repair_candidate(state, selected[gid], post, method='OSD1', incumbent=incumbent)

    def accept_review(gid, result):
        best = result['best']
        gap = result['second_distinct_class_gap']
        changed = resolved[gid] and np.any(prediction[gid] != best['prediction'])
        high = not resolved[gid] and (best['full_channel_cost'] >= cut['native_BP_failed_review_cost'] - 1e-08 or best['support_count'] >= cut['native_BP_failed_review_count'])
        flagged = high or changed or gap is None or (gap <= 30.0) or (best['full_channel_cost'] >= cut['extreme_cost']) or (best['support_count'] >= cut['extreme_count']) or guard.check_support(best['support'])['trigger']
        word = np.zeros(h.shape[1], np.uint8)
        word[best['support']] = 1
        words[gid] = np.packbits(word, bitorder='little')
        prediction[gid] = best['prediction']
        costs[gid], counts[gid], stages[gid] = (best['full_channel_cost'], best['support_count'], 4)
        resolved[gid] = not flagged
        candidates_by_shot[int(gid)] = result['retained_distinct_class_candidates']

    # Each worker reads a different shot. Only the caller updates the outputs.
    with ThreadPoolExecutor(max_workers=8) as pool:
        pending_reviews = ()
        for group in review_groups():
            posterior = run(group, 3, True)
            for gid, result in pending_reviews:
                accept_review(gid, result)
            entries = iter(zip(group, posterior))
            if state is None:
                # Build the shared immutable OSD tables before starting the workers.
                state = dict(h=h, l=l, hw=tuple(column_words(h)), lw=tuple(column_words(l)), weights=weights)
                accept_review(*repair_one(next(entries)))
            pending_reviews = pool.map(repair_one, entries)
        for gid, result in pending_reviews:
            accept_review(gid, result)
    pending = np.flatnonzero(~resolved)
    if len(pending):
        confirm(root, settings, pending, np.packbits(records, axis=1, bitorder='little'), words, prediction, resolved, costs, counts, stages, candidates_by_shot, seed, projection)
    return (prediction, resolved)
