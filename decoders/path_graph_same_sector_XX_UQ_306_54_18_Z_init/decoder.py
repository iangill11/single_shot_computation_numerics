"""Physical syndrome decoding for same-sector XX surgery in the Z basis."""
from __future__ import annotations

from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init.flooding_bp import FloodingBP
from functools import lru_cache
from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init.layered_bp import RelayPhase
from decoders.shared.bp_ensemble import BPEnsemble
from decoders.shared.parity_ip import configure_license
import cupy as cp
import hashlib
import inspect
import numpy as np
import time
import scipy.sparse as sp
import textwrap
import types



# Ordered prefix

SOURCE = """
struct Event { int var, begin, first, next, end; };
template<bool first_sweep> __device__ __forceinline__ void update(
    const Event *events, int offset, int batch, const float *messages,
    const float *prior, float *prefix, float *posterior) {
    const Event s = events[offset + blockIdx.x];
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= batch) return;
    const long long slot = (long long)s.var * batch + b;
    float sum = s.first == s.begin ? 0.0f : prefix[slot];
    for (int e = s.first; e < s.next; ++e)
        sum = __fadd_rn(sum, messages[(long long)e * batch + b]);
    if (s.next < s.end) prefix[slot] = sum;
    if (!first_sweep)
        for (int e = s.next; e < s.end; ++e)
            sum = __fadd_rn(sum, messages[(long long)e * batch + b]);
    posterior[slot] = __fadd_rn(prior[slot], sum);
}
extern "C" __global__ void first(const Event *a, int o, int b, const float *m,
    const float *p, float *c, float *post) { update<true>(a,o,b,m,p,c,post); }
extern "C" __global__ void later(const Event *a, int o, int b, const float *m,
    const float *p, float *c, float *post) { update<false>(a,o,b,m,p,c,post); }
"""

def install(decoder, matrix, capacity, block=128, signs=False, tile=0, registers=False, tree=False):
    import cupy as cp
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init import flooding_bp as old
    assert decoder.n_legs == 1 and decoder.algorithm == 'hybrid' and (decoder.schedule == 'layered')
    assert not decoder._graph_cache
    h = matrix.tocsr(copy=True)
    h.sort_indices()
    ptr = h.tocsc().indptr.astype(np.int32)
    cursor = ptr[:-1].copy()
    order = np.argsort(h.indices, kind='stable')
    position = np.empty(h.nnz + 1, np.int32)
    position[order] = np.arange(h.nnz, dtype=np.int32)
    position[-1] = h.nnz
    decoder._c2e_d = cp.asarray(position[decoder._c2e_d.get()])
    layer_ranges = old._layer_ranges(decoder.m, decoder.K)
    events, offsets = ([], [0])
    for lo, hi in layer_ranges:
        var, counts = np.unique(h.indices[h.indptr[lo]:h.indptr[hi]], return_counts=True)
        start = cursor[var]
        stop = start + counts.astype(np.int32)
        events.append(np.column_stack((var, ptr[var], start, stop, ptr[var + 1])).astype(np.int32))
        offsets.append(offsets[-1] + len(var))
        cursor[var] = stop
    assert np.array_equal(cursor, ptr[1:])
    decoder._events = cp.asarray(np.concatenate(events))
    decoder._prefix = cp.empty((h.shape[1], capacity), dtype=cp.float32)
    var_source = SOURCE
    if tile:
        assert capacity % tile == 0 and tile % 32 == 0 and (decoder.prior_scales[0] == 1.0)
        var_source = var_source.replace('const long long slot = (long long)s.var * batch + b;', f'const int lane = b % {tile}; const int t = b / {tile};\nconst long long slot = ((long long)t * {h.shape[1]} + s.var) * {tile} + lane;\nmessages += (long long)t * {h.nnz + 1} * {tile};')
        var_source = var_source.replace('(long long)e * batch + b', f'(long long)e * {tile} + lane')
        var_source = var_source.replace('prior[slot]', 'prior[s.var]')
        decoder._tiled_post = cp.empty((capacity // tile, h.shape[1], tile), dtype=cp.float32)
    module = cp.RawModule(code=var_source)
    kernels = [module.get_function(name) for name in ('first', 'later')]
    min_warps = 32
    min_check = decoder._lcompute_ms
    sp_check = decoder._lcompute_sp

    def tiled_source(src):
        if not tile:
            return src
        for name in ('layered_check_compute_inplace', 'sum_product_check_compute_inplace'):
            lo = src.index('void ' + name + '(')
            hi = src.find('extern "C"', lo)
            if hi < 0:
                hi = len(src)
            part = src[lo:hi]
            anchor = 'int b   = blockIdx.y * BW + tx;'
            assert part.count(anchor) == 1
            part = part.replace(anchor, anchor + f'\n    int lane=b%{tile}; int t=b/{tile}; ' + f'posterior+=(long long)t*n*{tile}; c2v+=(long long)t*(E+1)*{tile};')
            for var in ('v_idx', 'e'):
                a = f'(long long){var} * B + b'
                assert a in part
                part = part.replace(a, f'(long long){var} * {tile} + lane')
            src = src[:lo] + part + src[hi:]
        return src
    if tile:
        standard = tiled_source(old._TEMPLATED_KERNELS_SRC.format(dc_pad=decoder.dc_pad, dv_pad=decoder.dv_pad, bwarp=32, n_warps=32))
        standard_mod = cp.RawModule(code=standard)
        min_check = standard_mod.get_function('layered_check_compute_inplace')
        sp_check = standard_mod.get_function('sum_product_check_compute_inplace')
    first_sp = sp_check
    if registers:
        src = old._TEMPLATED_KERNELS_SRC.format(dc_pad=decoder.dc_pad, dv_pad=decoder.dv_pad, bwarp=32, n_warps=32)
        lo = src.index('void sum_product_check_compute_inplace')
        hi = src.index('extern "C"', lo)
        part = src[lo:hi]
        anchor = 'float my_sum_g = 0.0f;'
        items = (decoder.dc_real + 31) // 32
        part = part.replace(anchor, anchor + f'\n    float values[{items}];')
        repeat = 'for (int k = k_start; k < k_end; k++) {'
        assert part.count(repeat) == 2
        part = part.replace(repeat, f'#pragma unroll\n    for (int item=0;item<{items};item++) {{\n        int k=k_start+item; if(k>=k_end)continue;')
        part = part.replace('my_sum_g += g;', 'my_sum_g += g; values[item]=v<0.f?-g:g;')
        a = part.rindex('        int v_idx = sh_nbr[k];')
        b = part.index('        float s_excl =', a)
        part = part[:a] + """        float v=values[item]; float g=fabsf(v);
""" + part[b:]
        src = tiled_source(src[:lo] + part + src[hi:]).replace('__launch_bounds__(BW * N_WARPS, 2)', '__launch_bounds__(BW * N_WARPS, 1)')
        sp_check = cp.RawModule(code=src).get_function('sum_product_check_compute_inplace')
        lo = src.index('void sum_product_check_compute_inplace')
        hi = src.index('extern "C"', lo)
        part = src[lo:hi]
        a = part.index('float v = posterior[')
        b = part.index(';', a)
        expression = part[a:b]
        assert ' - c2v[' in expression
        part = part[:a] + expression.split(' - c2v[')[0].rstrip() + part[b:]
        first_sp = cp.RawModule(code=src[:lo] + part + src[hi:]).get_function('sum_product_check_compute_inplace')
    if signs:
        min_warps = 16
        assert (decoder.dc_real + min_warps - 1) // min_warps <= 64
        src = old._TEMPLATED_KERNELS_SRC.format(dc_pad=decoder.dc_pad, dv_pad=decoder.dv_pad, bwarp=32, n_warps=min_warps)
        lo = src.index('void layered_check_compute_inplace')
        hi = src.index('extern "C"', lo)
        part = src[lo:hi]
        first = 'int count_neg = 0;'
        assert part.count(first) == 1
        part = part.replace(first, first + """
    unsigned long long signs=0;""")
        first = 'count_neg += (v < 0.0f);'
        part = part.replace(first, first + """
        signs |= ((unsigned long long)(v<0.0f)) << (k-k_start);""")
        second = part.rindex('        int v_idx = sh_nbr[k];')
        end = part.index('        float min_excl', second)
        part = part[:second] + part[end:]
        part = part.replace('float sign_k = (v < 0.0f) ? -1.0f : 1.0f;', 'float sign_k = ((signs >> (k-k_start)) & 1) ? -1.0f : 1.0f;')
        if tree:
            a = part.index('    if (wid == 0) {', part.index('part_min1     [wid'))
            z = part.index('    min1      = part_min1', a)
            part = part[:a] + MIN_TREE + part[z:]
        minmod = cp.RawModule(code=tiled_source(src[:lo] + part + src[hi:]))
        min_check = minmod.get_function('layered_check_compute_inplace')

    def emit(self, bundle, B):
        assert B == capacity and B % old._BWARP == 0
        post = bundle.posterior
        prior = bundle.prior
        if tile:
            post = self._tiled_post
            post[...] = bundle.channel_llr[None, :, None]
            prior = bundle.channel_llr
        check_block = (old._BWARP, old._N_WARPS)
        for it, alpha in enumerate(self.alpha[:self.n_iters]):
            sp = it < self.hybrid_sp_iters
            check = (first_sp if it == 0 else sp_check) if sp else min_check
            smem = self._smem_check_for('sum_product') if sp else (2 * self.dc_pad + 4 * min_warps * 32) * 4
            for layer, (ls, le) in enumerate(layer_ranges):
                check((le - ls, B // old._BWARP), check_block if sp else (32, min_warps), (self._c2e_d, self._c_neigh_padded_d, self._check_order_d, self._c_degrees_d, bundle.synd, np.float32(alpha), np.float32(self.offset), np.int32(B), np.int32(self.m), np.int32(self.n), np.int32(self.E), np.int32(ls), post, bundle.c2v), shared_mem=smem)
                count = offsets[layer + 1] - offsets[layer]
                if count:
                    kernels[int(it > 0)]((count, (B + block - 1) // block), (block,), (self._events, np.int32(offsets[layer]), np.int32(B), bundle.c2v, prior, self._prefix, post))
        if tile:
            bundle.posterior.reshape(self.n, B // tile, tile)[...] = post.transpose(1, 0, 2)
    decoder._emit_one_bp_solve = types.MethodType(emit, decoder)

MIN_TREE = """
    #pragma unroll
    for(int offset=N_WARPS/2;offset>0;offset>>=1){
        if(wid<offset){
            int p=(wid+offset)*BW+tx;
            float a1=part_min1[p],a2=part_min2[p]; int ai=part_argmin1[p];
            if(a1<min1){min2=fminf(min1,a2);min1=a1;argmin1=ai;}
            else if(a1==min1){min2=min1;argmin1=min(ai,argmin1);}
            else min2=fminf(min2,a1);
            count_neg+=part_count_neg[p];
            p=wid*BW+tx;
            part_min1[p]=min1;part_min2[p]=min2;part_argmin1[p]=argmin1;part_count_neg[p]=count_neg;
        }
        __syncthreads();
    }
"""


# Exact legs

class Leg:

    def __init__(self, decoder, bundle, kind):
        self.decoder = decoder
        self.bundle = bundle
        self.kind = kind

    def launch(self, stream):
        root = self.bundle
        graphs = root.sections[self.kind]
        graphs[0].launch(stream=stream)
        self._continue(root, 1, stream)
        graphs[-1].launch(stream=stream)

    def _continue(self, bundle, section, stream):
        if section == 3:
            return
        remaining = cp.flatnonzero(bundle.leg_exact == 0)
        n = remaining.size
        if n == 0:
            return
        width = 32 * ((n + 31) // 32)
        if width * 3 <= bundle.B * 2:
            width = next((x for x in (32, 64, 128, 256, 512, 1024) if x >= width), width)
        if width * 3 > bundle.B * 2:
            bundle.sections[self.kind][section].launch(stream=stream)
            self._continue(bundle, section + 1, stream)
            return
        small = self.decoder._get_bundle(0, width)
        gather = remaining if n == width else cp.pad(remaining, (0, width - n), mode='edge')
        for name in ('synd', 'prior_in', 'c2v', 'm_prev', 'posterior'):
            getattr(small, name)[...] = getattr(bundle, name)[:, gather]
        small.gamma[...] = bundle.gamma
        small.leg_exact.fill(0)
        small.leg_weight.fill(np.float32(3.4e+38))
        small.sections[self.kind][section].launch(stream=stream)
        self._continue(small, section + 1, stream)
        for name in ('posterior', 'leg_post'):
            getattr(bundle, name)[:, remaining] = getattr(small, name)[:, :n]
        for name in ('residual', 'weight', 'leg_exact', 'leg_weight'):
            getattr(bundle, name)[remaining] = getattr(small, name)[:n]

def enable(decoder, frozen_source, fast=False):
    """Segment the BP iterations at fixed checkpoints and retain the first exact correction."""
    if decoder.num_slots != 1 or decoder.checkpoint_interval != 1:
        raise ValueError('The configuration requires one slot and a check on every sweep')
    namespace = dict(decoder._build_bundle.__func__.__globals__)
    source = frozen_source

    def replace(old, new):
        nonlocal source
        if source.count(old) != 1:
            raise ValueError('Unrecognized graph source: ' + old)
        source = source.replace(old, new)
    if fast:
        from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init import layered_bp as vendor
        raw = vendor._NONTEMPLATED_KERNELS_SRC
        raw = raw[raw.index('extern "C" __global__ void compute_weight'):raw.index('// Capture the first exact')]
        raw = raw.replace('float* __restrict__ weight', 'const int* resid, const unsigned char* exact, int last, float* __restrict__ weight')
        raw = raw.replace('if (b >= B) return;', 'if (b >= B || (!last && (resid[b] || exact[b]))) return;')
        decoder._weight = cp.RawKernel(raw, 'compute_weight')
        decoder._weight.compile()
        replace('                _capture_residual_weight()', '                _capture_residual_weight(it + 1 == n_iters)')
        replace('    def _capture_residual_weight():', '    def _capture_residual_weight(last):')
        replace('np.int32(n), np.int32(B), weight_d,', 'np.int32(n), np.int32(B), residual_d, leg_exact_d, np.int32(last), weight_d,')
        decoder._resid = cp.RawKernel(RESIDUAL, 'residual')
        decoder._resid.compile()
        replace("""(m, gy), (_BWARP,),
            (
                posterior_d, self._c_neighbors_d, self._c_valid_d, synd_d,""", """(m, gy), (32, 8),
            (
                posterior_d, self._c_neighbors_d, self._c_degrees_d, synd_d,""")
    replace('def _capture_bp_iters(alpha_np, checkpoints=False):', 'def _capture_bp_iters(alpha_np, start, stop, checkpoints=False):')
    start = source.index('        c2v_d.fill(0)')
    end = source.index('        n_iters = ', start)
    reset = source[start:end]
    source = source[:start] + """        if start == 0:
""" + textwrap.indent(reset, '    ') + source[end:]
    replace('for it in range(n_iters):', 'for it in range(start, stop):')
    for kind in ('0', 'N'):
        stream = 'cap' + kind
        alpha = 'self._alpha' + kind
        steps = []
        for seq, (a, b) in enumerate((('0', '12'), ('12', '28'), ('28', 'len(' + alpha + ')'))):
            steps.extend([f'_capture_bp_iters({alpha}, {a}, {b}, checkpoints=True)', f'part{kind}_{seq} = {stream}.end_capture()', f'{stream}.begin_capture()'])
        replace(f'        _capture_bp_iters({alpha}, checkpoints=True)', textwrap.indent("""
""".join(steps), '        '))
    replace('    return _GraphBundle(', '    result = _GraphBundle(')
    source += """
    result.sections = ((part0_0, part0_1, part0_2, graph0),
                       (partN_0, partN_1, partN_2, graphN))
    result.leg0_graph = _exact_leg(self, result, 0)
    result.legN_graph = _exact_leg(self, result, 1)
    return result
"""
    namespace['_exact_leg'] = Leg
    exec(compile(source, '<segmented first-exact graph>', 'exec'), namespace)
    import types
    decoder._build_bundle = types.MethodType(namespace['_build_bundle'], decoder)
    decoder._sample_gamma_sched = lru_cache(maxsize=2)(decoder._sample_gamma_sched)

RESIDUAL = """
extern "C" __global__ void residual(const float* post,const int* nbr,
    const int* degrees,const unsigned char* syndrome,int B,int m,int n,int width,
    int* residual,unsigned char* unsat) {
    int c=blockIdx.x,b=blockIdx.y*32+threadIdx.x,w=threadIdx.y;
    int x=0;
    if(b<B)
        for(int j=w;j<degrees[c];j+=8)
            x^=(post[(long long)nbr[(long long)c*width+j]*B+b]<0.f);
    __shared__ int parts[8][32];
    parts[w][threadIdx.x]=x;
    __syncthreads();
    if(w==0 && b<B){
        for(int i=1;i<8;i++) x^=parts[i][threadIdx.x];
        int u=x^syndrome[(long long)c*B+b];
        unsat[(long long)c*B+b]=u;
        if(u) atomicAdd(residual+b,1);
    }
}
"""


# Packet t2 first exact hybrid strict reset

packet_t2_first_exact_hybrid_strict_reset_KERNEL_SOURCE = """
extern "C" __global__ void reset_after_exact(
    float* current, const float* prior, const int* residual,
    const int* nconv, int n, int B, int quorum) {
    int idx = blockIdx.x * blockDim.x + threadIdx.x;
    if (idx >= n * B) return;
    int b = idx % B;
    if (residual[b] == 0 && nconv[b] > 0 && nconv[b] < quorum)
        current[idx] = prior[idx];
}
"""

def packet_t2_first_exact_hybrid_strict_reset_build_decoder_class():
    import cupy as cp
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init import layered_bp as vendor
    original = textwrap.dedent(inspect.getsource(vendor.LayeredRelayBP._build_bundle))
    source = original
    anchor = """    m, n, E = self.m, self.n, self.E
"""
    assert source.count(anchor) == 1
    source = source.replace(anchor, anchor + """    reset_kernel = _packet_reset_kernel
""")
    call = """        reset_kernel(
            ((n * B + 255) // 256,), (256,),
            (current_post_d, prior_in_d, residual_d, n_conv_d,
             np.int32(n), np.int32(B), quorum_nconv),
        )
"""
    for name in ['graph0', 'graphN']:
        anchor = f'        {name} = cap{name[-1]}.end_capture()\n'
        assert source.count(anchor) == 1
        source = source.replace(anchor, call + anchor)
    kernel = cp.RawKernel(packet_t2_first_exact_hybrid_strict_reset_KERNEL_SOURCE, 'reset_after_exact')
    kernel.compile()
    namespace = dict(vars(vendor), _packet_reset_kernel=kernel)
    exec(compile(source, '<first-exact strict-reset bundle>', 'exec'), namespace)
    cls = type('PacketT2FirstExactStrictReset', (vendor.LayeredRelayBP,), {'_build_bundle': namespace['_build_bundle']})
    metadata = {'variant': 'first_exact_hybrid_per_leg_strict_reset', 'checkpoint_iterations': 1, 'acceptance': 'three-leg coset consensus; the first intermediate exact correction may replace the returned correction only in that coset', 'original_bundle_sha256': hashlib.sha256(original.encode()).hexdigest(), 'modified_bundle_sha256': hashlib.sha256(source.encode()).hexdigest(), 'kernel_sha256': hashlib.sha256(packet_t2_first_exact_hybrid_strict_reset_KERNEL_SOURCE.encode()).hexdigest()}
    return (cls, kernel, metadata, source)



RESET_SOURCE = """
extern "C" __global__ void reset_after_exact(
    float* current, const float* prior, const int* residual,
    const int* nconv, int n, int B, int quorum) {
    int idx = blockIdx.x * blockDim.x + threadIdx.x;
    if (idx >= n * B) return;
    int b = idx % B;
    if (residual[b] == 0 && nconv[b] > 0 && nconv[b] < quorum)
        current[idx] = prior[idx];
}
"""

def packet_t2_order_first_exact_cold_reset_build_decoder_class():
    import cupy as cp
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init import layered_bp as vendor
    original = textwrap.dedent(inspect.getsource(vendor.LayeredRelayBP._build_bundle))
    source = original
    anchor = """    m, n, E = self.m, self.n, self.E
"""
    assert source.count(anchor) == 1
    source = source.replace(anchor, anchor + """    memory_bias_kernel = _packet_memory_bias_kernel
""" + """    reset_kernel = _packet_reset_kernel
""", 1)
    anchor = """        c2v_d.fill(0)
"""
    assert source.count(anchor) == 1
    source = source.replace(anchor, anchor + """        posterior_d[...] = prior_in_d
""", 1)
    anchor = """            self._mem_init(
"""
    assert source.count(anchor) == 1
    source = source.replace(anchor, """            memory_bias_kernel(
""", 1)
    reset_call = """        reset_kernel(
            ((n * B + 255) // 256,), (256,),
            (current_post_d, prior_in_d, residual_d, n_conv_d,
             np.int32(n), np.int32(B), quorum_nconv),
        )
"""
    for graph_name in ('graph0', 'graphN'):
        anchor = f'        {graph_name} = cap{graph_name[-1]}.end_capture()\n'
        assert source.count(anchor) == 1
        source = source.replace(anchor, reset_call + anchor, 1)
    bias_kernel = cp.RawKernel(packet_t2_relay_first_exact_hybrid_KERNEL_SOURCE, 'memory_bias_init')
    reset_kernel = cp.RawKernel(RESET_SOURCE, 'reset_after_exact')
    bias_kernel.compile()
    reset_kernel.compile()
    namespace = dict(vars(vendor), _packet_memory_bias_kernel=bias_kernel, _packet_reset_kernel=reset_kernel)
    exec(compile(source, '<order cold-reset first-exact bundle>', 'exec'), namespace)
    cls = type('PacketT2OrderFirstExactColdReset', (vendor.LayeredRelayBP,), {'_build_bundle': namespace['_build_bundle']})
    metadata = {'variant': 'ordered_first_exact_hybrid_cold_after_exact', 'leg_start_v2c': 'channel_prior', 'memory_application': 'bias_for_post_layer_resync_not_precheck_overwrite', 'relayed_state_after_nonexact': 'final_posterior_marginal', 'relayed_state_after_exact': 'channel_prior', 'original_bundle_sha256': hashlib.sha256(original.encode()).hexdigest(), 'modified_bundle_sha256': hashlib.sha256(source.encode()).hexdigest(), 'bias_kernel_sha256': hashlib.sha256(packet_t2_relay_first_exact_hybrid_KERNEL_SOURCE.encode()).hexdigest(), 'reset_kernel_sha256': hashlib.sha256(RESET_SOURCE.encode()).hexdigest()}
    return (cls, (bias_kernel, reset_kernel), metadata, source)



packet_t2_relay_first_exact_hybrid_KERNEL_SOURCE = """
extern "C" __global__ void memory_bias_init(
    const float* __restrict__ prior_in,
    const float* __restrict__ memory_marginal,
    const float* __restrict__ gamma,
    const float* __restrict__ c2v_unused,
    const int* __restrict__ v2e_unused,
    const int B, const int n, const int E_unused,
    float* __restrict__ prior_out,
    float* __restrict__ posterior_unchanged
) {
    int v = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || v >= n) return;
    long long off = (long long)v * B + b;
    float g = gamma[v];
    prior_out[off] = (1.0f - g) * prior_in[off]
                   + g * memory_marginal[off];
}
"""

def packet_t2_relay_first_exact_hybrid_build_decoder_class():
    """Return a decoder whose leg boundary and first sweep match Relay-BP."""
    import cupy as cp
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init import layered_bp as vendor
    original = textwrap.dedent(inspect.getsource(vendor.LayeredRelayBP._build_bundle))
    source = original
    anchor = """    m, n, E = self.m, self.n, self.E
"""
    assert source.count(anchor) == 1
    source = source.replace(anchor, anchor + """    memory_bias_kernel = _packet_memory_bias_kernel
""", 1)
    anchor = """        c2v_d.fill(0)
"""
    assert source.count(anchor) == 1
    source = source.replace(anchor, anchor + """        posterior_d[...] = prior_in_d
""", 1)
    anchor = """            self._mem_init(
"""
    assert source.count(anchor) == 1
    source = source.replace(anchor, """            memory_bias_kernel(
""", 1)
    kernel = cp.RawKernel(packet_t2_relay_first_exact_hybrid_KERNEL_SOURCE, 'memory_bias_init')
    kernel.compile()
    namespace = dict(vars(vendor), _packet_memory_bias_kernel=kernel)
    exec(compile(source, '<ordered first-exact relay bundle>', 'exec'), namespace)
    cls = type('PacketT2RelayFirstExactHybrid', (vendor.LayeredRelayBP,), {'_build_bundle': namespace['_build_bundle']})
    metadata = {'variant': 'ordered_warm_first_exact_hybrid_layered', 'leg_start_v2c': 'channel_prior', 'leg_start_c2v': 'zero', 'relayed_state': 'first_exact_posterior_marginal', 'memory_application': 'bias_for_post_layer_resync_not_precheck_overwrite', 'original_bundle_sha256': hashlib.sha256(original.encode()).hexdigest(), 'modified_bundle_sha256': hashlib.sha256(source.encode()).hexdigest(), 'kernel_sha256': hashlib.sha256(packet_t2_relay_first_exact_hybrid_KERNEL_SOURCE.encode()).hexdigest()}
    return (cls, kernel, metadata, source)


# Five packet decoder common

def load_sparse(path):
    with np.load(path, allow_pickle=False) as z:
        matrices = [sp.csc_matrix((z[p + '_data'], z[p + '_indices'], z[p + '_indptr']), shape=tuple(z[p + '_shape'])).tocsr() for p in ('h', 'l')]
        return (*matrices, np.asarray(z['probabilities']))

def parity(errors, matrix):
    return np.asarray((errors @ matrix.T).toarray(), dtype=np.uint8) & 1



_OLD_SIGNATURE = """const int* ptr,const int* indices,const int* orders,const float* alpha,
 const unsigned char* syndrome"""

_NEW_SIGNATURE = """const int* ptr,const int* indices,const int* orders,const float* alpha,
 const int* config_id,const int* config_caps,const unsigned char* syndrome"""



OLD_INIT = 'for(int j=lane;j<n;j+=32)llr[j]=prior[j];'

NEW_INIT = 'for(int j=lane;j<n;j+=32)llr[j]=prior[(long long)b*n+j];'



ANCHOR = '      float values[17]; float localmin=1e30f;unsigned signs=0;'



packet_checkserial_warp_challenger_KERNEL = """
__device__ __forceinline__ unsigned wxor(unsigned x) {
  for(int d=16;d;d>>=1)x^=__shfl_xor_sync(0xffffffff,x,d); return x;
}
__device__ __forceinline__ float wmin(float x) {
  for(int d=16;d;d>>=1)x=fminf(x,__shfl_xor_sync(0xffffffff,x,d));return x;
}
__device__ __forceinline__ int wmini(int x) {
  for(int d=16;d;d>>=1)x=min(x,__shfl_xor_sync(0xffffffff,x,d));return x;
}
extern "C" __global__ void checkserial_challenge(
 const int* ptr,const int* indices,const int* orders,const float* alpha,
 const unsigned char* syndrome,const float* prior,float* posterior,float* messages,
 unsigned char* correction,int* iterations,int* converged,int* residual,
 const int n,const int m,const int edges,const int shots,const int cap_iters) {
  const int b=blockIdx.x,lane=threadIdx.x; if(b>=shots)return;
  float* llr=posterior+(long long)b*n;
  float* c2v=messages+(long long)b*edges;
  for(int j=lane;j<n;j+=32)llr[j]=prior[j];
  for(int e=lane;e<edges;e+=32)c2v[e]=0.f;
  __syncwarp();
  int last_unsat=-1,used=cap_iters,conv=0,last_res=m;
  for(int it=0;it<cap_iters;it++) {
    for(int ci=0;ci<m;ci++) {
      const int row=orders[it*m+ci],start=ptr[row],degree=ptr[row+1]-start;
      if(degree==0)continue;
      float values[17]; float localmin=1e30f;unsigned signs=0;
      for(int slot=0,k=lane;k<degree;k+=32,slot++) {
        float vv=__fsub_rn(llr[indices[start+k]],c2v[start+k]);values[slot]=vv;
        signs^=__float_as_uint(vv)&0x80000000u;
        localmin=fminf(localmin,fabsf(vv));
      }
      float min1=wmin(localmin);
      // CPU two-stream merge chooses lowest even-index minimum before odd.
      int key=0x7fffffff;
      for(int slot=0,k=lane;k<degree;k+=32,slot++)
        if(fabsf(values[slot])==min1)key=min(key,(k&1)*1024+k);
      key=wmini(key);int argmin=(min1>=1e30f || key==0x7fffffff)?0:key%1024;
      float min2=1e30f;
      for(int slot=0,k=lane;k<degree;k+=32,slot++)if(k!=argmin)min2=fminf(min2,fabsf(values[slot]));
      min2=wmin(min2);
      unsigned sign=wxor(signs)^((unsigned)syndrome[(long long)b*m+row]<<31);
      float a=alpha[it],v1=__fmul_rn(min1,a),v2=__fmul_rn(min2,a);
      for(int slot=0,k=lane;k<degree;k+=32,slot++) {
        float vv=values[slot];unsigned sb=sign^(__float_as_uint(vv)&0x80000000u);
        float oldmessage=__uint_as_float(__float_as_uint(v1)^sb);
        float value=__fadd_rn(vv,oldmessage),newmessage=oldmessage;
        if(k==argmin) {
          newmessage=__uint_as_float(__float_as_uint(v2)^sb);
          value=__fadd_rn(__fsub_rn(value,oldmessage),newmessage);
        }
        llr[indices[start+k]]=value;c2v[start+k]=newmessage;
      }
      __syncwarp();
    }
    int unsat=0;
    // Match CPU cached failed check, then original-row-order early exit.
    for(int scan=-1;scan<m;scan++) {
      int row=scan<0?last_unsat:scan;if(row<0)continue;
      unsigned parity=0;
      for(int e=ptr[row]+lane;e<ptr[row+1];e+=32)parity^=__float_as_uint(llr[indices[e]])>>31;
      parity=wxor(parity);
      if(parity!=syndrome[(long long)b*m+row]) {unsat=1;last_unsat=row;break;}
    }
    if(!unsat) {conv=1;used=it+1;last_res=0;break;}
    last_res=1;
  }
  if(!conv) {
    last_res=0;
    for(int row=0;row<m;row++) {
      unsigned parity=0;
      for(int e=ptr[row]+lane;e<ptr[row+1];e+=32)parity^=(llr[indices[e]]<0.f);
      if(wxor(parity)!=syndrome[(long long)b*m+row])last_res++;
    }
  }
  for(int j=lane;j<n;j+=32)correction[(long long)b*n+j]=(llr[j]<0.f);
  if(lane==0) {iterations[b]=used;converged[b]=conv;residual[b]=last_res;}
}
"""



LARGE_ROW = """
      if(degree>544) {
        float min1=1e30f; unsigned signs=0;
        for(int k=lane;k<degree;k+=32) {
          float vv=__fsub_rn(llr[indices[start+k]],c2v[start+k]);
          min1=fminf(min1,fabsf(vv));
          signs^=__float_as_uint(vv)&0x80000000u;
        }
        min1=wmin(min1);
        int key=0x7fffffff;
        for(int k=lane;k<degree;k+=32) {
          float vv=__fsub_rn(llr[indices[start+k]],c2v[start+k]);
          if(fabsf(vv)==min1)key=min(key,(k&1)*4096+k);
        }
        key=wmini(key);
        int argmin=(min1>=1e30f || key==0x7fffffff)?0:key%4096;
        float min2=1e30f;
        for(int k=lane;k<degree;k+=32)if(k!=argmin) {
          float vv=__fsub_rn(llr[indices[start+k]],c2v[start+k]);
          min2=fminf(min2,fabsf(vv));
        }
        min2=wmin(min2);
        unsigned sign=wxor(signs)^((unsigned)syndrome[(long long)b*m+row]<<31);
        float a=alpha[it],v1=__fmul_rn(min1,a),v2=__fmul_rn(min2,a);
        for(int k=lane;k<degree;k+=32) {
          float vv=__fsub_rn(llr[indices[start+k]],c2v[start+k]);
          unsigned sb=sign^(__float_as_uint(vv)&0x80000000u);
          float oldmessage=__uint_as_float(__float_as_uint(v1)^sb);
          float value=__fadd_rn(vv,oldmessage),newmessage=oldmessage;
          if(k==argmin) {
            newmessage=__uint_as_float(__float_as_uint(v2)^sb);
            value=__fadd_rn(__fsub_rn(value,oldmessage),newmessage);
          }
          llr[indices[start+k]]=value;c2v[start+k]=newmessage;
        }
        __syncwarp();continue;
      }
"""

packet_checkserial_wide_rows_KERNEL = packet_checkserial_warp_challenger_KERNEL.replace(ANCHOR, LARGE_ROW + ANCHOR)



packet_checkserial_batched_prior_wide_rows_KERNEL = packet_checkserial_wide_rows_KERNEL.replace(OLD_INIT, NEW_INIT).replace('(k&1)*4096+k', '(k&1)*8192+k').replace('key%4096', 'key%8192')



packet_multiconfig_batched_prior_wide_rows_KERNEL = packet_checkserial_batched_prior_wide_rows_KERNEL.replace(_OLD_SIGNATURE, _NEW_SIGNATURE).replace('const int b=blockIdx.x,lane=threadIdx.x; if(b>=shots)return;', """const int b=blockIdx.x,lane=threadIdx.x; if(b>=shots)return;
  const int cfg=config_id[b],local_cap=min(cap_iters,config_caps[cfg]);""").replace('const int row=orders[it*m+ci]', 'const int row=orders[((long long)cfg*max_iters+it)*m+ci]').replace('float a=alpha[it]', 'float a=alpha[(long long)cfg*max_iters+it]').replace('int last_unsat=-1,used=cap_iters,conv=0,last_res=m;', 'int last_unsat=-1,used=local_cap,conv=0,last_res=m;').replace('for(int it=0;it<cap_iters;it++)', 'for(int it=0;it<local_cap;it++)').replace('const int n,const int m,const int edges,const int shots,const int cap_iters', 'const int n,const int m,const int edges,const int shots,const int cap_iters,const int max_iters')

class GpuMultiConfigBatchedPriorWideCheckserial:
    """Run many deterministic BP configurations in one launch."""

    def __init__(self, checks, orders_by_config, alpha_max_by_config, caps_by_config, *, max_iterations=200):
        import cupy as cp
        self.cp = cp
        h = checks.tocsr().astype(np.uint8)
        h.sort_indices()
        assert h.shape[1] < 2 ** 31 and h.nnz < 2 ** 31
        assert int(np.diff(h.indptr).max(initial=0)) <= 8192
        assert np.all(h.data == 1)
        assert isinstance(max_iterations, int) and 1 <= max_iterations <= 200
        for row in range(h.shape[0]):
            indices = h.indices[h.indptr[row]:h.indptr[row + 1]]
            assert len(np.unique(indices)) == len(indices)
        orders = np.asarray(orders_by_config, np.int32)
        alphas = np.asarray(alpha_max_by_config, np.float32)
        caps = np.asarray(caps_by_config, np.int32)
        assert orders.ndim == 3
        assert orders.shape[1:] == (max_iterations, h.shape[0])
        assert alphas.shape == caps.shape == (orders.shape[0],)
        assert np.all((caps >= 1) & (caps <= max_iterations))
        expected_sum = h.shape[0] * (h.shape[0] - 1) // 2
        expected_square_sum = h.shape[0] * (h.shape[0] - 1) * (2 * h.shape[0] - 1) // 6
        assert int(orders.min(initial=0)) >= 0
        assert int(orders.max(initial=0)) < h.shape[0]
        assert np.all(orders.astype(np.int64).sum(axis=2) == expected_sum)
        assert np.all(np.square(orders.astype(np.int64)).sum(axis=2) == expected_square_sum)
        alpha_schedule = np.stack([alpha_max * (1.0 - np.exp(-(np.arange(max_iterations, dtype=np.float32) + 1.0) / 5.0)) for alpha_max in alphas]).astype(np.float32)
        self.n, self.m, self.edges = (h.shape[1], h.shape[0], h.nnz)
        self.max_iterations = max_iterations
        self.num_configs = orders.shape[0]
        self.ptr = cp.asarray(h.indptr, dtype=cp.int32)
        self.indices = cp.asarray(h.indices, dtype=cp.int32)
        self.orders = cp.asarray(np.ascontiguousarray(orders))
        self.alpha = cp.asarray(np.ascontiguousarray(alpha_schedule))
        self.config_caps = cp.asarray(caps)
        self.kernel = cp.RawKernel(packet_multiconfig_batched_prior_wide_rows_KERNEL, 'checkserial_challenge', options=('--std=c++11', '--fmad=false'))
        self.kernel.compile()

    def allocate_workspace(self, batch):
        cp = self.cp
        assert isinstance(batch, int) and batch > 0
        return {'posterior': cp.empty((batch, self.n), cp.float32), 'messages': cp.empty((batch, self.edges), cp.float32), 'correction': cp.empty((batch, self.n), cp.uint8), 'iterations': cp.empty(batch, cp.int32), 'converged': cp.empty(batch, cp.int32), 'residual': cp.empty(batch, cp.int32)}

    def run(self, syndrome, prior, config_id, *, cap, workspace):
        """Launch a mixed-configuration batch without host synchronization."""
        cp = self.cp
        assert syndrome.dtype == cp.uint8 and syndrome.ndim == 2
        batch = int(syndrome.shape[0])
        assert batch > 0 and syndrome.shape == (batch, self.m)
        assert syndrome.flags.c_contiguous
        assert prior.dtype == cp.float32 and prior.shape == (batch, self.n)
        assert prior.flags.c_contiguous
        assert config_id.dtype == cp.int32 and config_id.shape == (batch,)
        assert config_id.flags.c_contiguous
        assert isinstance(cap, int) and 1 <= cap <= self.max_iterations
        shapes = {'posterior': ((batch, self.n), cp.float32), 'messages': ((batch, self.edges), cp.float32), 'correction': ((batch, self.n), cp.uint8), 'iterations': ((batch,), cp.int32), 'converged': ((batch,), cp.int32), 'residual': ((batch,), cp.int32)}
        for name, (shape, dtype) in shapes.items():
            value = workspace[name]
            assert value.shape == shape and value.dtype == dtype
            assert value.flags.c_contiguous
        self.kernel((batch,), (32,), (self.ptr, self.indices, self.orders, self.alpha, config_id, self.config_caps, syndrome, prior, workspace['posterior'], workspace['messages'], workspace['correction'], workspace['iterations'], workspace['converged'], workspace['residual'], np.int32(self.n), np.int32(self.m), np.int32(self.edges), np.int32(batch), np.int32(cap), np.int32(self.max_iterations)))
        return {name: workspace[name] for name in ('correction', 'posterior', 'iterations', 'converged', 'residual')}



packet_stateless_lognormal_prior_KERNEL = """
__device__ __forceinline__ unsigned long long splitmix64(unsigned long long x) {
  x += 0x9e3779b97f4a7c15ULL;
  x = (x ^ (x >> 30)) * 0xbf58476d1ce4e5b9ULL;
  x = (x ^ (x >> 27)) * 0x94d049bb133111ebULL;
  return x ^ (x >> 31);
}
extern "C" __global__ void stateless_lognormal_prior(
 const float* base,const long long* case_id,const float* sigma,
 const unsigned long long* seed,float* output,const int batch,const int n) {
  const long long flat=(long long)blockIdx.x*blockDim.x+threadIdx.x;
  const long long total=(long long)batch*n;
  if(flat>=total)return;
  const int row=(int)(flat/n),j=(int)(flat-(long long)row*n);
  const float value=base[case_id[row]*(long long)n+j];
  const float scale=sigma[row];
  if(scale==0.f) { output[flat]=value; return; }
  const unsigned long long key=seed[row] ^
      (0xd1b54a32d192ed03ULL*(unsigned long long)(j+1));
  const unsigned long long h1=splitmix64(key);
  const unsigned long long h2=splitmix64(key^0x94d049bb133111ebULL);
  const float u1=((float)((h1>>40)+1ULL))*(1.0f/16777217.0f);
  const float u2=((float)((h2>>40)+1ULL))*(1.0f/16777217.0f);
  const float z=sqrtf(-2.0f*logf(u1))*cosf(6.283185307179586f*u2);
  output[flat]=value*expf(scale*z);
}
"""

class GpuStatelessLognormalPrior:

    def __init__(self):
        import cupy as cp
        self.cp = cp
        self.kernel = cp.RawKernel(packet_stateless_lognormal_prior_KERNEL, 'stateless_lognormal_prior', options=('--std=c++11', '--fmad=false'))
        self.kernel.compile()

    def run(self, base, case_id, sigma, seed, output=None):
        cp = self.cp
        assert base.dtype == cp.float32 and base.ndim == 2 and base.flags.c_contiguous
        assert case_id.dtype == cp.int64 and case_id.ndim == 1 and case_id.flags.c_contiguous
        batch = int(case_id.shape[0])
        assert batch > 0
        assert sigma.dtype == cp.float32 and sigma.shape == (batch,) and sigma.flags.c_contiguous
        assert seed.dtype == cp.uint64 and seed.shape == (batch,) and seed.flags.c_contiguous
        n = int(base.shape[1])
        if output is None:
            output = cp.empty((batch, n), cp.float32)
        assert output.dtype == cp.float32 and output.shape == (batch, n)
        assert output.flags.c_contiguous
        threads = 256
        blocks = (batch * n + threads - 1) // threads
        self.kernel((blocks,), (threads,), (base, case_id, sigma, seed, output, np.int32(batch), np.int32(n)))
        return output



def row_orders(n_checks, iterations=40, seed=9902):
    rng = seed or 42
    order = list(range(n_checks))
    result = []
    for _ in range(iterations):
        for i in range(n_checks - 1, 0, -1):
            rng ^= rng << 13 & 4294967295
            rng ^= rng >> 17
            rng ^= rng << 5 & 4294967295
            rng &= 4294967295
            j = rng % (i + 1)
            order[i], order[j] = (order[j], order[i])
        result.append(order.copy())
    return np.asarray(result, np.int32)


# Screen

class DecisionAudit:

    def __init__(self):
        self.hashes = {}

    def add(self, name, value):
        if name not in self.hashes:
            self.hashes[name] = hashlib.sha256()
        self.hashes[name].update(np.ascontiguousarray(value).tobytes())

    def hexdigest(self):
        return hashlib.sha256(b''.join((k.encode() + self.hashes[k].digest() for k in sorted(self.hashes)))).hexdigest()

PARITY = """
extern "C" __global__ void parity(const unsigned char *word, int stride,
    const int *ptr, const int *col, int actual, unsigned char *out) {
    const int r=blockIdx.x, lane=threadIdx.x, warp=threadIdx.y;
    int b=blockIdx.y*32+lane;
    unsigned x=0;
    if(b<actual)
        for(int e=ptr[r]+warp; e<ptr[r+1]; e+=8)
            x^=word[(long long)col[e]*stride+b];
    __shared__ unsigned v[8][32];
    v[warp][lane]=x; __syncthreads();
    if(!warp && b<actual) {
        for(int i=1;i<8;i++) x^=v[i][lane];
        out[(long long)r*actual+b]=(unsigned char)x;
    }
}
"""

class Decoder:

    def __init__(self, model):
        variant = 'prefix_sections_fast_tile128'
        self.variant = variant
        self.segmented = variant.startswith('prefix_sections')
        self.fast = variant.startswith('prefix_sections_fast')
        self.review_cap = 512 if self.fast else 256
        self.h, self.l, self.p = load_sparse(model / 'graph.npz')
        rows = dict(np.load(model / 'rows.npz'))
        self.geo = dict(np.load(model / 'geo.npz'))
        self.weights = np.log((1.0 - self.p) / self.p)
        self.channel = self.weights.astype(np.float32)
        self.labels = ['T1F', 'T1R1', 'T1R2', 'T1R3', 'T2']
        self.stages = []
        hs, ls = (self.h, self.l)
        for label, order, iters, hybrid, cap in (('T1F', rows['random_rows'], 8, 3, 1376), ('T1R1', rows['random_rows'], 15, 10, 128), ('T1R2', rows['degree_rows'], 15, 10, 128), ('T1R3', np.arange(hs.shape[0]), 15, 10, 128)):
            mat = hs[order].tocsr()
            if self.fast and label == 'T1F':
                cap = 2048
            dec = FloodingBP(mat, self.channel, schedule='layered', n_iters=iters, alpha_schedule='ramp', alpha_max=0.99, alpha_tau=4.0, K=128, algorithm='hybrid', hybrid_sp_iters=hybrid, fast_var_resync=True, var_nwy=4, n_legs=1, dc_pad=int(np.diff(mat.indptr).max()), dv_pad=int(np.diff(mat.tocsc().indptr).max()), verbose=False)
            if variant != 'reference':
                tile = int(variant.split('_tile')[-1]) if '_tile' in variant and label == 'T1F' else 0
                install(dec, mat, cap, signs=self.fast, tile=tile)
            bundle = dec._get_or_build_graph(cap)
            missing = np.setdiff1d(np.arange(hs.shape[0]), order)
            replay = sp.vstack([hs[missing], ls], format='csr')
            self.stages.append((label, order, cap, dec, bundle, missing, cp.asarray(replay.indptr), cp.asarray(replay.indices)))
        self.score = cp.RawKernel("""
        extern "C" __global__ void surgery_scores(
            const unsigned char* correction, const long long stride,
            const int* indptr, const int* indices, const float* weights,
            const int shots, const int bins, float* output) {
            const int shot = blockIdx.x;
            const int bin = blockIdx.y;
            const int tid = threadIdx.x;
            __shared__ float partial[256];
            float value = 0.0f;
            for (int k = indptr[bin] + tid; k < indptr[bin + 1]; k += blockDim.x) {
                value += weights[k] * correction[(long long)indices[k] * stride + shot];
            }
            partial[tid] = value;
            __syncthreads();
            for (int step = 128; step; step >>= 1) {
                if (tid < step) partial[tid] += partial[tid + step];
                __syncthreads();
            }
            if (tid == 0) output[(long long)shot * bins + bin] = partial[0];
        }
        """, 'surgery_scores')
        self.parity = cp.RawKernel(PARITY, 'parity')
        self.binargs = tuple((cp.asarray(self.geo[key]) for key in ('bin_ptr', 'bin_idx', 'bin_weight')))
        self.bin_matrix = sp.csr_matrix((self.geo['bin_weight'], self.geo['bin_idx'], self.geo['bin_ptr']), shape=(9, hs.shape[1])).toarray().T
        if variant == 'reference':
            import cupyx.scipy.sparse as csp
            self.h_gpu = csp.csr_matrix(hs.astype(np.float32))
            self.l_gpu = csp.csr_matrix(ls.astype(np.float32))
        self.t2 = {}
        self.relay = {}
        self.relay_early = {}
        self.prefix_counts = [0, 0]

    def _vote(self, cost, label):
        z = (cost.astype(np.float64) - self.geo[label + '_mean']) / self.geo[label + '_sd']
        bit = z.argmax(axis=1)
        score = z[np.arange(len(z)), bit]
        return (bit, score)

    def _t1(self, syn, gids, stages, pred, routes, selected, audit):
        active = np.arange(len(syn))
        for si, (label, order, cap, dec, bundle, missing, ptr, col) in enumerate(self.stages, 1):
            failed = []
            for off in range(0, len(active), cap):
                ids = active[off:off + cap]
                n = len(ids)
                auth = syn[ids]
                if self.fast:
                    if n < cap:
                        bundle.synd.fill(0)
                    bundle.synd[:, :n] = cp.asarray(auth).T[cp.asarray(order)]
                else:
                    presented = np.zeros((cap, len(order)), np.uint8)
                    presented[:n] = auth[:, order]
                    bundle.synd[...] = cp.asarray(np.ascontiguousarray(presented.T))
                bundle.graph.launch()
                correction = bundle.correction
                if self.variant == 'reference':
                    dense = correction[:, :n].astype(cp.float32)
                    replay = ((self.h_gpu @ dense).astype(cp.uint8) & 1).T
                    obs = ((self.l_gpu @ dense).astype(cp.uint8) & 1).T
                    good = (bundle.residual[:n] == 0) & cp.all(replay == cp.asarray(auth), axis=1)
                else:
                    nr = len(missing) + self.l.shape[0]
                    bits = cp.empty((nr, n), cp.uint8)
                    self.parity((nr, (n + 31) // 32), (32, 8), (correction, np.int32(cap), ptr, col, np.int32(n), bits))
                    good = bundle.residual[:n] == 0
                    if len(missing):
                        good &= cp.all(bits[:len(missing)].T == cp.asarray(auth[:, missing]), axis=1)
                    obs = bits[len(missing):].T
                costs = cp.empty((n, 9), cp.float32)
                self.score((n, 9), (256,), (correction, np.int64(cap), *self.binargs, np.int32(n), np.int32(9), costs))
                exact = cp.asnumpy(good)
                observed = cp.asnumpy(obs)
                cost = cp.asnumpy(costs)
                rb, z = self._vote(cost, label)
                stages[ids[exact]] = si
                pred[ids[exact]] = observed[exact]
                take = np.flatnonzero(exact & (z >= 3.0))
                routes[ids[take]] = rb[take]
                if len(take):
                    rr, cc = cp.nonzero(correction[:, cp.asarray(take)].T)
                    rr, cc = (cp.asnumpy(rr), cp.asnumpy(cc).astype(np.int32))
                    edges = np.r_[0, np.cumsum(np.bincount(rr, minlength=len(take)))]
                    selected.extend(((int(ids[ix]), int(rb[ix]), cc[a:b].copy()) for ix, a, b in zip(take, edges[:-1], edges[1:])))
                if audit is not None:
                    audit.add(label + '_id', np.asarray(gids[ids], dtype='<i8'))
                    audit.add(label + '_accepted', exact)
                    audit.add(label + '_logical', observed)
                    audit.add(label + '_scores', cost)
                    for low in range(0, n, 128):
                        words = cp.asnumpy(correction[:, low:min(n, low + 128)].T)
                        audit.add(label + '_corrections', np.packbits(words, axis=1))
                failed.append(ids[~exact])
            active = np.concatenate(failed) if failed else np.empty(0, np.int64)
        return active

    def _get_t2(self, name):
        if name not in self.t2:
            cls, _, _, source = (packet_t2_order_first_exact_cold_reset_build_decoder_class if name == 'primary' else packet_t2_first_exact_hybrid_strict_reset_build_decoder_class)()
            phase = RelayPhase('Z_ORDER_' + name.upper(), [(1.0, 0.0)], num_sets=40, leg_max_iter=60, gamma0=0.1, gamma0_iters=80, gamma_center=0.21, gamma_width=0.9, alpha=0.95, alpha_const=False, tau=5.0, hybrid_sp_iters=10, checkpoint_interval=1, quorum=3)
            h = self.h
            self.t2[name] = cls(h, self.channel, obs_matrix=self.l, K=16, phase=phase, batch_size=1024, num_slots=1, prebuild_bundles=False, dc_pad=int(np.diff(h.indptr).max()), dv_pad=int(np.diff(h.tocsc().indptr).max()), base_seed=12345)
            if self.segmented:
                enable(self.t2[name], source, fast=self.fast)
        return self.t2[name]

    def _second(self, syn, active, stages, pred, routes, selected, audit):
        for name in ('primary', 'cold_restart'):
            if not len(active):
                break
            failed = []
            dec = self._get_t2(name)
            for off in range(0, len(active), 1024):
                ids = active[off:off + 1024]
                n = len(ids)
                padded = np.zeros((1024, self.h.shape[0]), np.uint8)
                padded[:n] = syn[ids]
                decoded = dec.run(padded, run_phase2=True)
                corr = sp.csr_matrix(np.asarray(decoded['correction'], np.uint8)[:n])
                good = np.asarray(decoded['converged'], bool)[:n] & np.all(parity(corr, self.h) == syn[ids], axis=1)
                pred[ids[good]] = parity(corr[good], self.l)
                stages[ids[good]] = 5 if name == 'primary' else 6
                cost = np.asarray(corr @ self.bin_matrix)
                rb, z = self._vote(cost, 'T2')
                for k in np.flatnonzero(good & (z >= 3.0)):
                    routes[ids[k]] = rb[k]
                    selected.append((int(ids[k]), int(rb[k]), corr.indices[corr.indptr[k]:corr.indptr[k + 1]].copy()))
                if audit is not None:
                    for tag, value in (('good', good), ('length', np.diff(corr.indptr)), ('columns', corr.indices), ('cost', cost)):
                        audit.add('t2_' + name + '_' + tag, value)
                failed.append(ids[~good])
            active = np.concatenate(failed)
        return active

    def _get_relay(self, bit):
        if bit not in self.relay:
            rs, cs = (self.geo[f'r{bit}'], self.geo[f'c{bit}'])
            h = self.h[rs][:, cs].tocsr()
            l = self.l[:, cs].tocsr()
            cls, _, _, source = packet_t2_relay_first_exact_hybrid_build_decoder_class()
            phase = RelayPhase(f'front_z_b{bit}', [(1.0, 0.0)], num_sets=40, leg_max_iter=60, gamma0=0.1, gamma0_iters=80, gamma_center=0.21, gamma_width=0.9, alpha=1.0, alpha_const=True, tau=5.0, quorum=3)
            dec = cls(h, self.channel[cs], obs_matrix=l, K=16, phase=phase, batch_size=self.review_cap, num_slots=1, prebuild_bundles=False, dc_pad=int(np.diff(h.indptr).max()), dv_pad=int(np.diff(h.tocsc().indptr).max()), base_seed=12345 + 104729 * bit)
            if self.segmented:
                enable(dec, source, fast=self.fast)
            mapping = np.full(self.h.shape[1], -1, np.int32)
            mapping[cs] = np.arange(len(cs), dtype=np.int32)
            self.relay[bit] = (dec, h, l, cs, mapping)
        return self.relay[bit]

    def _relay_result(self, bit, full, h, l, cs, syndrome):
        if self.fast:
            size = next((w for w in (32, 64, 128, 256, 512) if w >= len(syndrome)))
            padded = np.zeros((size, h.shape[0]), np.uint8)
            padded[:len(syndrome)] = syndrome
            result = full.run(padded, run_phase2=True)
            return {k: result[k][:len(syndrome)] for k in ('converged', 'correction')}
        if self.variant != 'prefix12':
            return full.run(syndrome, run_phase2=True)
        if bit not in self.relay_early:
            import copy
            from functools import lru_cache
            phase = copy.copy(full.phase)
            assert phase.quorum == 3 and phase.alpha_const and (phase.checkpoint_interval == 1)
            phase.num_sets = 2
            phase.gamma0_iters = phase.leg_max_iter = 12
            early = type(full)(h, self.channel[cs], obs_matrix=l, K=16, phase=phase, batch_size=256, num_slots=1, prebuild_bundles=False, dc_pad=int(np.diff(h.indptr).max()), dv_pad=int(np.diff(h.tocsc().indptr).max()), base_seed=12345 + 104729 * bit)
            early._sample_gamma_sched = lru_cache(maxsize=2)(early._sample_gamma_sched)
            full._sample_gamma_sched = lru_cache(maxsize=2)(full._sample_gamma_sched)
            self.relay_early[bit] = early
        n = len(syndrome)
        padded = np.zeros((256, h.shape[0]), np.uint8)
        padded[:n] = syndrome
        r = self.relay_early[bit].run(padded, run_phase2=True)
        good = r['converged'][:n].copy()
        assert np.all(r['n_conv'][:n][good] == 3)
        word = r['correction'][:n].copy()
        rest = np.flatnonzero(~good)
        self.prefix_counts[0] += int(good.sum())
        self.prefix_counts[1] += len(rest)
        if len(rest):
            size = next((b for b in (32, 64, 128, 256) if b >= len(rest)))
            other = np.zeros((size, h.shape[0]), np.uint8)
            other[:len(rest)] = syndrome[rest]
            result = full.run(other, run_phase2=True)
            good[rest] = result['converged'][:len(rest)]
            word[rest] = result['correction'][:len(rest)]
        return dict(converged=good, correction=word)

    def _reviews(self, syn, gids, pred, selected, audit):
        pairs = []
        pending = []
        counts = []
        pending_records = []
        for bit in range(9):
            rows = [v for v in selected if v[1] == bit]
            counts.append(len(rows))
            if not rows:
                continue
            dec, h, l, cs, mapping = self._get_relay(bit)
            for off in range(0, len(rows), self.review_cap):
                batch = rows[off:off + self.review_cap]
                anchor_indices = [mapping[ix][mapping[ix] >= 0] for _, _, ix in batch]
                ptr = np.r_[0, np.cumsum([len(ix) for ix in anchor_indices])]
                ix = np.concatenate(anchor_indices)
                anchor = sp.csr_matrix((np.ones(len(ix), np.uint8), ix, ptr), shape=(len(batch), len(cs)))
                syn0 = parity(anchor, h)
                result = self._relay_result(bit, dec, h, l, cs, syn0)
                corr = sp.csr_matrix(np.asarray(result['correction'], np.uint8))
                converged = np.asarray(result['converged'], bool)
                exact = np.all(parity(corr, h) == syn0, axis=1)
                assert np.all(~converged | exact)
                delta = parity(corr, l) ^ parity(anchor, l)
                if audit is not None:
                    for tag, value in (('length', np.diff(corr.indptr)), ('columns', corr.indices), ('converged', converged), ('delta', delta)):
                        audit.add('relay_' + str(bit) + '_' + tag, value)
                for j in np.flatnonzero(~converged | np.any(delta, axis=1)):
                    i, _, a = batch[j]
                    gid = int(gids[i])
                    if exact[j] and delta[j].any():
                        alternate = np.sort(np.r_[a[mapping[a] < 0], cs[corr.indices[corr.indptr[j]:corr.indptr[j + 1]]]]).astype(np.int32)
                        w = sp.csr_matrix((np.ones(len(alternate), np.uint8), alternate, [0, len(alternate)]), shape=(1, self.h.shape[1]))
                        other = parity(w, self.l)[0]
                        if np.array_equal(parity(w, self.h)[0], syn[i]) and np.any(other != pred[i]):
                            pairs.append(dict(gid=gid, bit=bit, start0=a.tolist(), start1=alternate.tolist(), prediction0=pred[i].tolist(), prediction1=other.tolist(), syndrome=np.flatnonzero(syn[i]).tolist()))
                            continue
                    pending.append(gid)
                    pending_records.append(dict(gid=gid, bit=bit, incumbent_support=a.tolist(), incumbent_prediction=pred[i].tolist(), converged=bool(converged[j]), local_exact=bool(exact[j]), local_support=cs[corr.indices[corr.indptr[j]:corr.indptr[j + 1]]].tolist(), logical_delta=delta[j].tolist()))
        return (pairs, pending, counts, pending_records)

    def decode(self, syn, gids, compare=False):
        started = time.perf_counter()
        previous = self.prefix_counts.copy()
        stages = np.zeros(len(syn), np.int8)
        pred = np.zeros((len(syn), self.l.shape[0]), np.uint8)
        routes = np.full(len(syn), -1, np.int8)
        selected = []
        audit = DecisionAudit() if compare else None
        residual = self._t1(syn, gids, stages, pred, routes, selected, audit)
        cp.cuda.Stream.null.synchronize()
        t1 = time.perf_counter()
        tail = self._second(syn, residual, stages, pred, routes, selected, audit)
        cp.cuda.Stream.null.synchronize()
        t2 = time.perf_counter()
        pairs, pending, counts, pending_records = self._reviews(syn, gids, pred, selected, audit)
        cp.cuda.Stream.null.synchronize()
        end = time.perf_counter()
        return dict(stages=stages, pred=pred, routes=routes, pairs=pairs, review_pending=pending, t3_gids=gids[tail].tolist(), window_counts=counts, t2_input=len(residual), pending_records=pending_records, relay_prefix=[i - j for i, j in zip(self.prefix_counts, previous)], audit=audit.hexdigest() if compare else None, seconds=dict(t1=t1 - started, t2=t2 - t1, review=end - t2, total=end - started))


# Pending

def exact_starts(record, packed, model):
    import cupy as cp
    import scipy.sparse as sp
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init.layered_bp import RelayPhase
    h, l, prob = load_sparse(model / 'graph.npz')
    gid, bit = (record['gid'], record['bit'])
    with np.load(model / 'geo.npz') as g:
        rows, cols = (g[f'r{bit}'], g[f'c{bit}'])
    local_h, local_l = (h[rows][:, cols].tocsr(), l[:, cols].tocsr())
    channel = np.log((1.0 - prob) / prob).astype(np.float32)
    weights = channel.astype(np.float64)
    word = np.zeros(h.shape[1], np.uint8)
    word[record['incumbent_support']] = 1
    candidate = dict(correction=word, prediction=np.asarray(record['incumbent_prediction'], np.uint8), syndrome=np.unpackbits(np.frombuffer(packed, np.uint8), count=h.shape[0], bitorder='little'))
    assert np.array_equal(parity(sp.csr_matrix(word[None]), h)[0], candidate['syndrome'])
    assert np.array_equal(parity(sp.csr_matrix(word[None]), l)[0], candidate['prediction'])
    anchor = word[None, cols]
    original_local = np.isin(cols, record['local_support']).astype(np.uint8)[None]
    target = parity(sp.csr_matrix(anchor), local_h)
    exact = np.all(parity(sp.csr_matrix(original_local), local_h) == target, axis=1)
    assert bool(exact[0]) == record['local_exact'] and (not record['converged'])
    logical = l
    Relay = packet_t2_relay_first_exact_hybrid_build_decoder_class()[0]
    relay_decode_seconds = 0.0
    geometries = {bit: (rows, cols, local_h, local_l)}
    columns = cols
    j = off = 0
    words = original_local
    incumbent = word[None]
    local_syndrome = target
    reducer = ReducedCosetGap(h, l, weights)

    def dense_parity(dense, matrix):
        return (sp.csr_matrix(dense.astype(np.int32)) @ matrix.T.astype(np.int32)).toarray().astype(np.uint8) & 1

    def fallback_exact(bit, local_h, local_l, local_syndrome, incumbent_local):
        nonlocal relay_decode_seconds
        for attempt in range(4):
            phase = RelayPhase(f'front_z_fallback_b{bit}_{attempt}', [(1.0, 0.0)], num_sets=40, leg_max_iter=60, gamma0=0.1, gamma0_iters=80, gamma_center=0.21, gamma_width=0.9, alpha=1.0, alpha_const=True, tau=5.0, quorum=1)
            decoder = Relay(local_h, channel[geometries[bit][1]], obs_matrix=local_l, K=16, phase=phase, batch_size=1, num_slots=1, prebuild_bundles=False, dc_pad=int(np.diff(local_h.indptr).max()), dv_pad=int(np.diff(local_h.tocsc().indptr).max()), base_seed=880301 + 104729 * bit + 1000003 * attempt)
            tick = time.monotonic()
            result = decoder.run(local_syndrome[None], run_phase2=True)
            cp.cuda.Stream.null.synchronize()
            relay_decode_seconds += time.monotonic() - tick
            word = np.asarray(result['correction'], np.uint8)[0]
            exact = np.array_equal(dense_parity(word[None], local_h)[0], local_syndrome)
            del decoder
            if exact and (not np.array_equal(word, incumbent_local)):
                return (word, True)
        return (incumbent_local.copy(), False)
    local_word = words[j]
    local_exact = bool(exact[j])
    if not local_exact or np.array_equal(local_word, anchor[off + j]):
        local_word, local_exact = fallback_exact(bit, local_h, local_l, local_syndrome[off + j], anchor[off + j])
    alternate = incumbent[off + j].copy()
    alternate[columns] = local_word
    full_exact = np.array_equal(parity(sp.csr_matrix(alternate[None]), h)[0], candidate['syndrome'])
    if not full_exact:
        alternate = incumbent[off + j].copy()
    alternate_prediction = parity(sp.csr_matrix(alternate[None]), logical)[0]
    incumbent = candidate['correction'].astype(np.uint8)
    starts = [np.flatnonzero(incumbent).astype(np.int32), np.flatnonzero(alternate).astype(np.int32)]
    predictions = [candidate['prediction'].astype(np.uint8), alternate_prediction.astype(np.uint8)]
    reduction = None
    if not np.array_equal(predictions[0], predictions[1]):
        reduction = reducer.reduce(starts[0], starts[1])
        if reduction.get('exact'):
            component = np.asarray(reduction['support'], np.int64)
            refined = []
            for target, other in ((0, 1), (1, 0)):
                support = np.setxor1d(starts[other], component).astype(np.int32)
                if weights[support].sum() < weights[starts[target]].sum():
                    refined.append(support)
                else:
                    refined.append(starts[target])
            starts = refined
            for j in range(2):
                word = np.zeros(h.shape[1], np.uint8)
                word[starts[j]] = 1
                assert np.array_equal(parity(sp.csr_matrix(word[None]), h)[0], candidate['syndrome'])
                predictions[j] = parity(sp.csr_matrix(word[None]), logical)[0]
    for support, prediction in zip(starts, predictions):
        vec = sp.csr_matrix((np.ones(len(support), np.uint8), support, [0, len(support)]), shape=(1, h.shape[1]))
        assert np.array_equal(parity(vec, h)[0], candidate['syndrome'])
        assert np.array_equal(parity(vec, l)[0], prediction)
    return dict(gid=gid, bit=bit, syndrome=np.flatnonzero(candidate['syndrome']).tolist(), start0=starts[0].tolist(), start1=starts[1].tolist(), prediction0=predictions[0].tolist(), prediction1=predictions[1].tolist())



DEFAULT_ABSOLUTE_GAP_CUTOFF = 5.0

ENUMERATION_LIMIT = 65536

def _bits(value):
    while value:
        bit = value & -value
        yield (bit.bit_length() - 1)
        value ^= bit

class ReducedCosetGap:

    def __init__(self, h, logical, weights):
        self.h = h.tocsc()
        self.logical = logical.tocsc()
        self.weights = np.asarray(weights, np.float64)

    def _logical_mask(self, columns):
        mask = 0
        for c in columns:
            for bit in self.logical.indices[self.logical.indptr[c]:self.logical.indptr[c + 1]]:
                mask ^= 1 << int(bit)
        return mask

    def _components(self, columns):
        parent = list(range(len(columns)))
        owners = {}

        def root(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        for j, c in enumerate(columns):
            for row in self.h.indices[self.h.indptr[c]:self.h.indptr[c + 1]]:
                if int(row) in owners:
                    parent[root(j)] = root(owners[int(row)])
                else:
                    owners[int(row)] = j
        groups = {}
        for j, c in enumerate(columns):
            groups.setdefault(root(j), []).append(int(c))
        return list(groups.values())

    def _kernel(self, columns):
        rows = {}
        for j, c in enumerate(columns):
            for row in self.h.indices[self.h.indptr[c]:self.h.indptr[c + 1]]:
                rows[int(row)] = rows.get(int(row), 0) ^ 1 << j
        pivots = {}
        for value in rows.values():
            while value:
                pivot = (value & -value).bit_length() - 1
                if pivot not in pivots:
                    pivots[pivot] = value
                    break
                value ^= pivots[pivot]
        basis = []
        for free in sorted(set(range(len(columns))) - set(pivots)):
            value = 1 << free
            for pivot in sorted(pivots, reverse=True):
                if (pivots[pivot] & value).bit_count() & 1:
                    value ^= 1 << pivot
            basis.append(value)
        return basis

    def reduce(self, a, b, enumeration_limit=ENUMERATION_LIMIT):
        a, b = (np.unique(np.asarray(a, np.int64)), np.unique(np.asarray(b, np.int64)))
        if self.weights[a].sum() > self.weights[b].sum():
            a, b = (b, a)
        xor = np.setxor1d(a, b)
        if np.any(np.asarray(self.h[:, xor].sum(axis=1)).ravel().astype(np.int64) % 2):
            raise ValueError('Candidates must have the same detector syndrome')
        target = self._logical_mask(xor)
        if not target:
            raise ValueError('Candidates must belong to distinct full logical classes')
        components = []
        needed = 0
        for columns in self._components(xor):
            basis = self._kernel(columns)
            masks = [self._logical_mask((columns[j] for j in _bits(v))) for v in basis]
            if any(masks):
                needed += 1 << len(basis)
                components.append((columns, basis, masks))
        if needed > enumeration_limit:
            return dict(exact=False, reason='enumeration_limit', enumeration_states=needed)
        signed = self.weights.copy()
        signed[a] *= -1
        total = {0: (0, 0.0, ())}
        for columns, basis, masks in components:
            value = mask = 0
            cost = 0.0
            table = {0: (0, 0.0, 0)}
            for step in range(1, 1 << len(basis)):
                changed = (step & -step).bit_length() - 1
                toggled = basis[changed]
                for j in _bits(toggled):
                    cost += signed[columns[j]] * (-1 if value >> j & 1 else 1)
                value ^= toggled
                mask ^= masks[changed]
                candidate = (value.bit_count(), float(cost), value)
                if mask not in table or candidate[:2] < table[mask][:2]:
                    table[mask] = candidate
            if len(total) * len(table) > enumeration_limit:
                return dict(exact=False, reason='combination_limit', enumeration_states=needed)
            combined = {}
            for am, (aw, ac, ass) in total.items():
                for bm, (bw, bc, value) in table.items():
                    candidate = (aw + bw, ac + bc, ass + tuple((columns[j] for j in _bits(value))))
                    if am ^ bm not in combined or candidate[:2] < combined[am ^ bm][:2]:
                        combined[am ^ bm] = candidate
            total = combined
        weight, _, support = total[target]
        support = sorted(map(int, support))
        delta = float(self.weights[np.setxor1d(a, support)].sum() - self.weights[a].sum())
        return dict(exact=True, enumeration_states=needed, flip_weight=int(weight), signed_flip_cost=delta, absolute_gap=abs(delta), support=support, logical_bits=list(_bits(target)), xor_weight=len(xor))

    def plan(self, selected_records, all_records=None, cutoff=DEFAULT_ABSOLUTE_GAP_CUTOFF):
        """Add two isolated classes when the initial costs are close."""
        if not np.isfinite(cutoff) or cutoff < 0:
            raise ValueError('Absolute gap cutoff must be finite and nonnegative')
        records = list(selected_records if all_records is None else all_records)
        best = {}
        for r in records:
            key = tuple(map(int, r['prediction']))
            if key not in best or r['cost'] < best[key]['cost']:
                best[key] = r
        ordered = sorted(best.values(), key=lambda r: (r['cost'], tuple(r['prediction'])))
        if len(ordered) < 2:
            return dict(mode='combined', reason='one_class', cutoff=float(cutoff), jobs=[dict(name='combined', records=list(selected_records))])
        a, b = ordered[:2]
        reduced = self.reduce(a['support'], b['support'])
        split = not reduced['exact'] or reduced['absolute_gap'] <= cutoff
        if not split:
            return dict(mode='combined', reason='gap_above_cutoff', cutoff=float(cutoff), reduction=reduced, jobs=[dict(name='combined', records=list(selected_records))])
        refined = []
        for target, other in ((a, b), (b, a)):
            result = dict(target)
            if reduced['exact']:
                support = np.setxor1d(other['support'], reduced['support'])
                cost = float(self.weights[support].sum())
                if cost < target['cost']:
                    result.update(support=support, cost=cost, source=str(target['source']) + '/xor_refined')
            refined.append(result)
        return dict(mode='isolated_pair', reason='small_absolute_gap' if reduced['exact'] else 'reduction_budget_exceeded', cutoff=float(cutoff), reduction=reduced, jobs=[dict(name=f'class_{j}', records=[r]) for j, r in enumerate(refined)])


# Scout

SCOUT_CAP = 20

TOLERANCE = 1e-09

GPU_TRAJECTORY_BATCH = 12000

def all_configs():
    """Return the three banks of independent configurations."""
    base = []
    for presentation in ('degree', 'random17', 'random9973'):
        for alpha in (0.55, 0.7, 0.85, 0.97):
            for sigma in (0.0, 0.08, 0.16, 0.28, 0.42):
                base.append((presentation, alpha, sigma, 60))
    for presentation in ('degree', 'random17', 'random9973'):
        for alpha in (0.65, 0.85, 0.99):
            for sigma in (0.0, 0.18, 0.35):
                base.append((presentation, alpha, sigma, 160))
    if len(base) != 87:
        raise RuntimeError('inherited complete bank changed')
    complete = [(*row, index) for index, row in enumerate(base)]
    complete.extend(((presentation, alpha, -sigma, cap, index) for index, (presentation, alpha, sigma, cap) in enumerate(base) if sigma != 0.0))
    if len(complete) != 153:
        raise RuntimeError('antithetic completion changed')
    tail = []
    family_index = len(base)
    for presentation in ('degree', 'random17', 'random9973'):
        for alpha in (0.55, 0.7, 0.85, 0.97):
            for sigma in (-0.42, 0.42):
                tail.append((presentation, alpha, sigma, 60, family_index))
            family_index += 1
    for presentation in ('degree', 'random17', 'random9973'):
        for alpha in (0.65, 0.85, 0.99):
            for sigma in (-0.35, 0.35):
                tail.append((presentation, alpha, sigma, 160, family_index))
            family_index += 1
    if len(tail) != 42:
        raise RuntimeError('aggressive-tail family changed')
    escape = []
    family_index = 200
    for presentation in ('degree', 'random17', 'random9973'):
        for alpha in (0.85, 0.97):
            for sigma in (-0.42, 0.42):
                escape.append((presentation, alpha, sigma, 60, family_index))
            family_index += 1
    if len(escape) != 12:
        raise RuntimeError('escape family changed')
    rows = [(*row, bank) for bank in range(2) for row in complete]
    rows.extend(((*row, bank) for bank in range(2, 8) for row in tail))
    rows.extend(((*row, bank) for bank in range(8, 32) for row in escape))
    if len(rows) != 846:
        raise RuntimeError('Expected 32 bank configurations')
    return tuple(rows)

CONFIGS = all_configs()

def require(condition, message):
    if not condition:
        raise RuntimeError(message)

def review_cpu_corrections(gids, supports, syndromes, predictions, model):
    count = len(gids)
    import gc
    import cupy as cp
    import numpy as np
    import scipy.sparse as sp

    def parity(matrix, vectors):
        values = (sp.csr_matrix(vectors.astype(np.int32)) @ matrix.T.astype(np.int32)).toarray()
        return values.astype(np.uint8) & 1

    def load_models(path):
        saved = np.load(path, allow_pickle=False)
        result = {}
        for bit in range(9):
            prefix = f'b{bit}_'
            checks = sp.csr_matrix((saved[prefix + 'h_data'], saved[prefix + 'h_indices'], saved[prefix + 'h_indptr']), shape=tuple(map(int, saved[prefix + 'h_shape'])), dtype=np.uint8)
            result[bit] = {'columns': saved[prefix + 'columns'].astype(np.int64), 'weights': saved[prefix + 'weights'].astype(np.float64), 'checks': checks, 'target': saved[prefix + 'target'].astype(np.uint8), 'rows': {name: saved[prefix + 'basis_' + name].astype(np.int64) for name in ('degree', 'random17', 'random9973')}}
        saved.close()
        return result
    h, logicals, probabilities = load_sparse(model / 'graph.npz')
    weights = np.log((1.0 - probabilities) / probabilities).astype(np.float64)
    models = load_models(model / 'models.npz')
    incumbent = np.zeros((count, h.shape[1]), np.uint8)
    for i, support in enumerate(supports):
        incumbent[i, support] = 1
    require(np.array_equal(parity(h, incumbent), syndromes), 'CPU correction has the wrong syndrome')
    require(np.array_equal(parity(logicals, incumbent), predictions), 'CPU correction has the wrong logical action')
    local_incumbent_cost = np.zeros((count, 9), np.float64)
    for bit in range(9):
        model = models[bit]
        local_incumbent_cost[:, bit] = incumbent[:, model['columns']] @ model['weights']
    deep_route = np.zeros((count, 9), bool)
    for case_index in range(count):
        deep_route[case_index, np.argsort(-local_incumbent_cost[case_index], kind='stable')[:3]] = True
    best_exchanges = [None] * count
    numerical_equivalence_checked = False

    def register(case_index, bit, local_loop):
        model = models[bit]
        loop = np.zeros(h.shape[1], np.uint8)
        loop[model['columns']] = local_loop
        require(not np.any(parity(h, loop[None, :])[0]), 'candidate is not full-H exact')
        logical = parity(logicals, loop[None, :])[0]
        expected = np.zeros(logicals.shape[0], np.uint8)
        expected[36 + bit] = 1
        require(np.array_equal(logical, expected), 'candidate has wrong logical action')
        signed = weights * (1.0 - 2.0 * incumbent[case_index].astype(np.float64))
        delta = float(signed @ loop)
        if delta >= -TOLERANCE:
            return
        previous = best_exchanges[case_index]
        if previous is None or delta < previous[0]:
            best_exchanges[case_index] = (delta, 36 + bit, np.flatnonzero(loop))
    prior_generator = GpuStatelessLognormalPrior()

    def trajectory_slices(size):
        for start in range(0, size, GPU_TRAJECTORY_BATCH):
            yield slice(start, min(start + GPU_TRAJECTORY_BATCH, size))

    def make_prior_device(base_device, case_ids, global_configs, bit):
        sigma = np.asarray([CONFIGS[int(i)][2] for i in global_configs], np.float32)
        seeds = np.asarray([2026090901 + 104729 * int(gids[int(case_index)]) + 1009 * int(CONFIGS[int(config_index)][4]) + 53 * bit + 32452843 * int(CONFIGS[int(config_index)][5]) for case_index, config_index in zip(case_ids, global_configs, strict=True)], np.uint64)
        return prior_generator.run(base_device, cp.asarray(np.ascontiguousarray(case_ids, np.int64)), cp.asarray(sigma), cp.asarray(seeds))
    for bit in range(9):
        model = models[bit]
        columns = model['columns']
        anchors = incumbent[:, columns]
        signed = model['weights'][None, :] * (1.0 - 2.0 * anchors.astype(np.float64))
        signed_device = cp.asarray(np.ascontiguousarray(signed, np.float32))
        for presentation_index, presentation in enumerate(('degree', 'random17', 'random9973')):
            globals_for_presentation = np.asarray([index for index, config in enumerate(CONFIGS) if config[0] == presentation], np.int32)
            rows = model['rows'][presentation]
            checks = model['checks'][rows]
            banks = sorted({int(CONFIGS[int(index)][5]) for index in globals_for_presentation})
            orders_by_bank = {bank: row_orders(checks.shape[0], 160, 20260909 + 15485863 * presentation_index + 104729 * bit + 32452843 * bank) for bank in banks}
            orders = np.stack([orders_by_bank[int(CONFIGS[int(index)][5])] for index in globals_for_presentation])
            decoder = GpuMultiConfigBatchedPriorWideCheckserial(checks, orders, [CONFIGS[int(index)][1] for index in globals_for_presentation], [CONFIGS[int(index)][3] for index in globals_for_presentation], max_iterations=160)
            active = np.flatnonzero(deep_route[:, bit]).astype(np.int64)
            case_ids = np.tile(active, len(globals_for_presentation))
            global_configs = np.repeat(globals_for_presentation, len(active)).astype(np.int32)
            local_configs = np.repeat(np.arange(len(globals_for_presentation), dtype=np.int32), len(active))
            for batch_slice in trajectory_slices(len(case_ids)):
                batch_case_ids = case_ids[batch_slice]
                batch_global_configs = global_configs[batch_slice]
                batch_local_configs = local_configs[batch_slice]
                prior = make_prior_device(signed_device, batch_case_ids, batch_global_configs, bit)
                syndrome = np.repeat(model['target'][rows][None, :], len(batch_case_ids), axis=0)
                result = decoder.run(cp.asarray(np.ascontiguousarray(syndrome, np.uint8)), prior, cp.asarray(batch_local_configs), cap=SCOUT_CAP, workspace=decoder.allocate_workspace(len(batch_case_ids)))
                cp.cuda.Stream.null.synchronize()
                words = cp.asnumpy(result['correction']).astype(np.uint8)
                converged = cp.asnumpy(result['converged']).astype(bool)
                reported = cp.asnumpy(result['residual']).astype(np.int64)
                delta = np.sum(signed[batch_case_ids] * words, axis=1)
                for local_row in np.flatnonzero(converged & (delta < -TOLERANCE)):
                    register(int(batch_case_ids[local_row]), bit, words[local_row])
                if not numerical_equivalence_checked and presentation == 'degree':
                    target_global = int(globals_for_presentation[0])
                    select = np.flatnonzero(batch_global_configs == target_global)[:128]
                    if len(select):
                        reference = decoder.run(cp.asarray(np.ascontiguousarray(syndrome[select], np.uint8)), cp.ascontiguousarray(prior[select]), cp.ascontiguousarray(cp.asarray(batch_local_configs[select], cp.int32)), cap=SCOUT_CAP, workspace=decoder.allocate_workspace(len(select)))
                        cp.cuda.Stream.null.synchronize()
                        require(np.array_equal(cp.asnumpy(reference['correction']), words[select]), 'mixed kernel correction mismatch')
                        require(np.array_equal(cp.asnumpy(reference['residual']), reported[select]), 'mixed kernel residual mismatch')
                        require(np.array_equal(cp.asnumpy(reference['converged']).astype(bool), converged[select]), 'mixed kernel batch-invariance convergence mismatch')
                        numerical_equivalence_checked = True
                        del reference
                del result, prior
                gc.collect()
                cp.get_default_memory_pool().free_all_blocks()
            del decoder
    pairs = []
    for i, best in enumerate(best_exchanges):
        if best is None:
            pairs.append(None)
            continue
        _, observable, exchange = best
        alternate = incumbent[i].copy()
        alternate[exchange] ^= 1
        logical = predictions[i].copy()
        logical[observable] ^= 1
        pairs.append(dict(gid=int(gids[i]), start0=supports[i], start1=np.flatnonzero(alternate),
                          prediction0=predictions[i], prediction1=logical, syndrome=np.flatnonzero(syndromes[i])))
    return pairs


# Judge

def solve_pair(pair, branch, model_dir, seed_base=20261004, improvement=1e-8):
    import gurobipy as gp
    from gurobipy import GRB
    support = np.array(pair[f'start{branch}'], np.int32)
    frozen_prediction = np.array(pair[f'prediction{branch}'], np.uint8)
    h, logical, probabilities = load_sparse(model_dir / 'graph.npz')
    syndrome = np.zeros(h.shape[0], np.uint8)
    syndrome[pair['syndrome']] = 1
    weights = np.log((1.0 - probabilities) / probabilities).astype(np.float64)
    start = np.zeros(h.shape[1], np.uint8)
    start[support] = 1
    assert np.array_equal(_parity(h, start), syndrome)
    assert np.array_equal(_parity(logical, start), frozen_prediction)
    configure_license()
    environment = _new_environment()
    model = gp.Model(f"z3_pair150_{pair['gid']}_{branch}", env=environment)
    _configure_model(model, threads=8, time_limit_s=150.0, seed=seed_base + pair['gid'] % 1000000 + branch * 104729)
    bits, parity_variables = _add_exact_parity_model(model, h, syndrome, 'correction')
    model.setObjective(weights @ bits, GRB.MINIMIZE)
    totals = np.asarray(h.astype(np.int64) @ start).ravel()
    model.NumStart = 1
    model.Params.StartNumber = 0
    model.Params.StartNodeLimit = -2
    bits.Start = start.astype(np.float64)
    parity_variables.Start = ((totals - syndrome) // 2).astype(np.float64)
    order = np.argsort(weights, kind='stable')
    priorities = np.ones(h.shape[1], np.int32)
    priorities[order] = np.maximum(2, 100 - 98 * np.arange(h.shape[1]) // max(1, h.shape[1] - 1))
    bits.VarHintVal = start.astype(float)
    bits.VarHintPri = priorities
    bits.setAttr(GRB.Attr.BranchPriority, priorities)
    try:
        model.optimize()
        word = start
        if model.SolCount:
            candidate = np.rint(np.asarray(bits.X)).astype(np.uint8)
            if not np.array_equal(_parity(h, candidate), syndrome):
                raise ValueError('Integer correction fails the syndrome check')
            if float(weights @ candidate) < float(weights @ start) - improvement:
                word = candidate
        return (float(weights @ word), branch, _parity(logical, word))
    finally:
        model.dispose()
        environment.dispose()


# Gurobi helpers

def _parity(matrix, vector):
    import numpy as np
    return np.asarray(matrix @ vector.astype(np.int64)).ravel().astype(np.uint8) & 1

def _new_environment():
    import gurobipy as gp
    environment = gp.Env(empty=True)
    environment.setParam('OutputFlag', 0)
    environment.start()
    return environment

def _add_exact_parity_model(model, h, target, name: str):
    import gurobipy as gp
    import numpy as np
    import scipy.sparse as sp
    from gurobipy import GRB
    bits = model.addMVar(h.shape[1], vtype=GRB.BINARY, name=name)
    degrees = np.diff(h.indptr)
    parity = model.addMVar(h.shape[0], vtype=GRB.INTEGER, lb=0.0, ub=np.ceil(degrees / 2.0).astype(np.float64), name=f'{name}_parity')
    matrix = sp.hstack((h.astype(np.float64), -2.0 * sp.eye(h.shape[0], format='csr')), format='csr')
    variables = gp.MVar.fromlist(bits.tolist() + parity.tolist())
    model.addMConstr(matrix, variables, GRB.EQUAL, target.astype(np.float64))
    return (bits, parity)

def _configure_model(model, *, threads: int, time_limit_s: float, seed: int) -> None:
    model.Params.OutputFlag = 0
    model.Params.Threads = int(threads)
    model.Params.TimeLimit = float(time_limit_s)
    model.Params.MIPFocus = 1
    model.Params.Heuristics = 1.0
    model.Params.Presolve = 2
    model.Params.Cuts = 3
    model.Params.Symmetry = 2
    model.Params.StartNodeLimit = 5000
    model.Params.PumpPasses = 100
    model.Params.RINS = 1
    model.Params.NoRelHeurTime = min(45.0, float(time_limit_s) / 4.0)
    model.Params.Seed = int(seed % 2000000000)
    model.Params.FeasibilityTol = 1e-09
    model.Params.IntFeasTol = 1e-09


# Cpu word

# Entry

def predict(model_dir, records, first_shot=0):
    engine = Decoder(model_dir)
    with np.load(model_dir / 'coordinates.npz') as coordinates:
        rows = coordinates['selected']
    frame = np.zeros((len(records), engine.l.shape[0]), np.uint8)
    good = np.zeros(len(records), bool)
    cpu = None
    for start in range(0, len(records), 32768):
        syn = np.ascontiguousarray(records[start:start + 32768, rows], dtype=np.uint8)
        gids = first_shot + start + np.arange(len(syn))
        state = engine.decode(syn, gids)
        pred = state['pred']
        resolved = state['stages'] != 0
        pairs = state['pairs']
        for row in state['pending_records']:
            i = row['gid'] - int(gids[0])
            pairs.append(exact_starts(row, np.packbits(syn[i], bitorder='little').tobytes(), model_dir))
        for gid in state['t3_gids']:
            i = gid - int(gids[0])
            if cpu is None:
                cpu = BPEnsemble.for_surgery(model_dir / 'graph.npz')
            for stage in ('T3A', 'T3C', 'T3D'):
                out = cpu.surgery_stage(stage, gid, syn[i])
                if not out['conv']:
                    continue
                support = out['correction_support']
                pair, = review_cpu_corrections([gid], [support], syn[i:i+1], out['prediction'][None, :], model_dir)
                if pair is None:
                    pred[i] = out['prediction']
                    resolved[i] = True
                else:
                    pairs.append(pair)
                break
        for pair in pairs:
            i = pair['gid'] - int(gids[0])
            _, _, pred[i] = min((solve_pair(pair, branch, model_dir) for branch in (0, 1)), key=lambda choice: choice[:2])
            resolved[i] = True
        frame[start:start + len(syn)], good[start:start + len(syn)] = (pred, resolved)
    return (frame, good)
