"""120-qubit lifted-cube factory recovery."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from decoders.ccz_common.factory_tools import PhysicsCache, libraries, reference
from decoders.ccz_common.factory_tools import library
from decoders.ccz_common.factory_tools import phase_file
from functools import lru_cache
from pathlib import Path
from scipy import sparse
from decoders.shared.parity_ip import solve_parity_ip
import ctypes
import gzip, pickle
import math
import hashlib
import numpy as np
import stim
import sys, time



# Categorical ip

def columns(values, height):
    rr = []
    cc = []
    for j, v in enumerate(values):
        while v:
            bit = v & -v
            rr.append(bit.bit_length() - 1)
            cc.append(j)
            v ^= bit
    return sparse.csr_matrix((np.ones(len(rr)), (rr, cc)), shape=(height, len(values)))

class CategoricalIP:

    def __init__(self, c, cat):
        self.c = c
        self.cat = cat
        self.n = len(cat.values)
        self.public = columns([v & channel_MASK(H) for v in cat.values], H)
        self.latent = columns([v >> H & channel_MASK(LATENT) for v in cat.values], LATENT)
        self.beta = columns([v >> BETA & channel_MASK(STABS) for v in cat.values], STABS)
        self.supports = {}

    def support(self, h):
        if h in self.supports:
            return self.supports[h]
        p = self.c.physics.compile(h)
        rows = np.array([[a >> j & 1 for j in range(STABS)] for a, b in p['conditions']], np.uint8).reshape(-1, STABS)
        signs = np.array([b for a, b in p['conditions']], np.uint8)
        rank = STABS - len(rows)
        self.supports[h] = (rows, np.array(signs, np.uint8), rank)
        return self.supports[h]

    def candidate(self, bits):
        events = {}
        for j in np.flatnonzero(bits):
            _, loc, mask = self.cat.aliases[int(j)][0]
            events[loc] = events.get(loc, 0) ^ mask
        value = 0
        score = 0.0
        nf = 0
        for loc, mask in events.items():
            if not mask:
                continue
            row = self.c.locations[loc]
            p = row['probability']
            k = len(row['atoms'])
            value ^= lin(row['atoms'], mask)
            score += math.log((1 - p) * ((1 << k) - 1) / p)
            nf += 1
        a = self.c.candidate(value)
        if a is None:
            return (None, value)
        return (dict(a, score=score - math.log(a['born']), physical_faults=nf, events=sorted(((i, m) for i, m in events.items() if m))), value)

    def conditional(self, q, h, seconds):
        rows, signs, rank = self.support(h)
        phase = (sparse.csr_matrix(rows) @ self.beta).tocsr()
        phase.data %= 2
        phase.eliminate_zeros()
        mat = sparse.vstack([self.public, self.latent, phase], format='csr')
        phase_rhs = signs
        rhs = np.r_[vec(q.target, H), vec(h, LATENT), phase_rhs]
        nr = len(rhs)
        a = sparse.hstack([mat, -2 * sparse.eye(nr)], format='csc')
        objective = np.r_[self.cat.costs, np.zeros(nr)]
        upper = np.r_[np.ones(self.n), np.ceil(np.diff(mat.indptr) / 2)]
        res = solve_parity_ip(objective, upper, a, rhs, nr, max(0.05, seconds))
        best = None
        if res.values is not None:
            bits = np.rint(res.values[:self.n]).astype(np.uint8)
            assert np.array_equal(np.asarray(mat @ bits).ravel() % 2, rhs)
            best, _ = self.candidate(bits)
            assert best is not None
        return (best, res.lower_bound + rank * math.log(2), res.proven)

    def solve(self, q, seconds=20.0, max_contexts=8):
        began = time.monotonic()
        deadline = began + seconds
        seen = []
        best = None
        bounds = []
        proven = False
        nr = H + LATENT
        mat = sparse.vstack([self.public, self.latent], format='csr')
        base = sparse.hstack([mat, -2 * sparse.eye(nr), sparse.vstack([sparse.csr_matrix((H, LATENT)), -sparse.eye(LATENT)])], format='csc')
        objective = np.r_[self.cat.costs, np.zeros(nr + LATENT)]
        upper = np.r_[np.ones(self.n), np.ceil(np.diff(mat.indptr) / 2), np.ones(LATENT)]
        rhs = np.r_[vec(q.target, H), np.zeros(LATENT)]
        traces = []
        while len(seen) < max_contexts and time.monotonic() < deadline - 0.1:
            mats = [base]
            lower = [rhs]
            for h in seen:
                v = vec(h, LATENT).astype(float)
                row = np.r_[np.zeros(self.n + nr), 1 - 2 * v]
                mats.append(sparse.csr_matrix(row.reshape(1, -1)))
                lower.append(np.array([1 - v.sum()]))
            aa = sparse.vstack(mats, format='csc')
            lo = np.concatenate(lower)
            result = solve_parity_ip(objective, upper, aa, lo, nr,
                                     max(0.05, min(5.0, deadline - time.monotonic())))
            lb = result.lower_bound
            if best is not None and min([lb] + bounds) >= best['score'] - 1e-07:
                proven = True
                break
            if result.values is None:
                break
            bits = np.rint(result.values[:self.n]).astype(np.uint8)
            a, value = self.candidate(bits)
            h, _ = self.c.parts(value)
            assert value & channel_MASK(H) == q.target
            if a and (best is None or a['score'] < best['score']):
                best = a
            remaining = deadline - time.monotonic()
            if remaining < 0.1:
                break
            conditional, ctxbound, optimal = self.conditional(q, h, min(8.0, remaining))
            if conditional and (best is None or conditional['score'] < best['score']):
                best = conditional
            traces.append(dict(source_h=str(h), conditional_optimal=optimal, conditional_bound=ctxbound))
            if not optimal:
                bounds.append(ctxbound)
            seen.append(h)
        return dict(best or dict(decision=-1), route='categorical_IP_Gurobi', certified_MPE=proven, approximate=not proven, contexts=traces, seconds=time.monotonic() - began)


# Certified decoder

class Index:

    def __init__(self, items, syndrome_bits=0):
        self.lib = ctypes.CDLL(library(__file__, 'recovery'))
        P = ctypes.c_void_p
        self.lib.create_index.argtypes = [ctypes.c_uint64, P, P, ctypes.c_int]
        self.lib.create_index.restype = P
        self.lib.lookup.argtypes = [P, P, ctypes.c_bool]
        self.lib.lookup.restype = ctypes.c_int
        self.lib.destroy_index.argtypes = [P]
        keys = np.frombuffer(b''.join((h.to_bytes(32, 'little') for h, g in items)), np.uint64)
        grades = np.array([g for h, g in items], np.uint8)
        self.ptr = self.lib.create_index(len(items), keys.ctypes.data, grades.ctypes.data, syndrome_bits)

    def enable_balancing(self):
        self.lib.enable_balanced.argtypes = [ctypes.c_void_p]
        self.lib.enable_balanced.restype = ctypes.c_int
        assert self.lib.enable_balanced(self.ptr) == 0

    def query(self, h, direct):
        q = np.frombuffer(h.to_bytes(32, 'little'), np.uint64)
        return self.lib.lookup(self.ptr, q.ctypes.data, direct)

    def __del__(self):
        if getattr(self, 'ptr', None):
            self.lib.destroy_index(self.ptr)

_immutable_indices = {}

class certified_decoder_Decoder:

    def __init__(self, c, practical=True):
        self.ns = c.NX
        self.nz = c.NZ
        self.nflags = c.NFLAGS
        self.R = c.data['recovery']
        self.cache = {}
        self.routes = Counter()
        self.practical = practical
        self.fallbacks = {}
        self.fallback_queries = {}
        key = id(self.R)
        if key not in _immutable_indices:
            xi = Index(list(self.R['pairs'].items()), self.ns)
            xi.enable_balancing()
            zi = Index(list(self.R['zpackets'].items()), self.nz)
            _immutable_indices[key] = (self.R, xi, zi)
        assert _immutable_indices[key][0] is self.R
        self.xi, self.zi = _immutable_indices[key][1:]

    def solve(self, q):
        if q in self.cache:
            self.routes['cache'] += 1
            return self.cache[q]
        x = self.R['macros'].get((q.flags, q.sx))
        xr = 'X_macro'
        if x is None:
            signature = q.sx | q.flags << self.ns
            x = self.R['pairs'].get(signature)
            xr = 'X_pair'
            if x is None:
                x = self.xi.query(signature, False)
                xr = 'X_four'
        if x < 0:
            x = self.fallback('X', q.sx | q.flags << self.ns) if self.practical else 0
            xr = 'X_BP_OSD' if self.practical else 'X_fixed_fallback'
        z = self.R['zfinite'].get(q.sz)
        zr = 'Z_finite'
        if z is None:
            z = self.zi.query(q.sz, False)
            zr = 'Z_four'
        if z < 0:
            z = self.fallback('Z', q.sz) if self.practical else 0
            zr = 'Z_BP_OSD' if self.practical else 'Z_fixed_fallback'
        self.routes[xr] += 1
        self.routes[zr] += 1
        d = x | z << 3
        if len(self.cache) > 200000:
            self.cache.clear()
        if xr == 'X_BP_OSD' or zr == 'Z_BP_OSD':
            self.fallback_queries[q] = dict(decision=d, X_fallback=xr == 'X_BP_OSD', Z_fallback=zr == 'Z_BP_OSD')
        self.cache[q] = d
        return d

    def recovery(self, q, d):
        return (lin(self.R['xsection'], q.sx | (d & 7) << self.ns), lin(self.R['zsection'], q.sz | d >> 3 << self.nz))

    def fallback(self, axis, target):
        if axis not in self.fallbacks:
            from scipy.sparse import csc_matrix
            from ldpc import BpOsdDecoder
            words = {}
            bits = self.ns + self.nflags if axis == 'X' else self.nz
            if axis == 'X':
                for f, gg in self.R['groups'].items():
                    for w in gg:
                        key = w & (1 << self.ns) - 1 | f << self.ns
                        if key:
                            grade = w >> self.ns
                            if key in words:
                                assert words[key] == grade
                            words[key] = grade
            else:
                n = max((w.bit_length() for w in self.R['Zrows']))
                for q in range(n):
                    w = sum(((r >> q & 1) << j for j, r in enumerate(self.R['Zrows'])))
                    key = w & (1 << self.nz) - 1
                    if key:
                        grade = w >> self.nz
                        if key in words:
                            assert words[key] == grade
                        words[key] = grade
            keys = list(words)
            rr = []
            cc = []
            for j, w in enumerate(keys):
                while w:
                    b = w & -w
                    rr.append(b.bit_length() - 1)
                    cc.append(j)
                    w ^= b
            H = csc_matrix((np.ones(len(rr), np.uint8), (rr, cc)), shape=(bits, len(keys)))
            decoder = BpOsdDecoder(H, error_rate=0.001, max_iter=50, bp_method='minimum_sum', ms_scaling_factor=0.8, osd_method='OSD_CS', osd_order=4, omp_thread_count=1)
            self.fallbacks[axis] = (H, decoder, [words[k] for k in keys])
        H, decoder, grades = self.fallbacks[axis]
        rhs = np.array([target >> i & 1 for i in range(H.shape[0])], np.uint8)
        response = decoder.decode(rhs)
        assert not np.any(H @ response % 2 ^ rhs), 'BP-OSD failed to produce a valid public recovery'
        grade = 0
        for j in np.flatnonzero(response):
            grade ^= grades[j]
        return grade


# Channel

HERE = Path(__file__).resolve().parent

channel_DEFAULT = HERE / 'packet.pkl.gz'

channel_MASK = lambda n: (1 << n) - 1

@dataclass(frozen=True)
class channel_Public:
    sx: int
    sz: int
    flags: int = 0

    @property
    def meta(self):
        return self.flags

    @property
    def target(self):
        return self.sx << SX | self.sz << SZ | self.flags << META

class channel_Channel:

    def __init__(self, path=channel_DEFAULT):
        self.model_dir = Path(path).resolve().parent
        self.native = native_channel_Channel(path)
        self.physics = self.native.physics
        self.scale = 1.0
        self.data = self.native.data
        self.__dict__.update(self.native.L)
        self.locations = [row for stage in self.native.cells + [self.native.outer, self.native.receiver, self.native.tail] for row in stage]
        self.locations.sort(key=lambda r: r['location_id'])
        assert [r['location_id'] for r in self.locations] == list(range(len(self.locations)))
        self.targets = TARGETS

    def parts(self, v):
        return self.native.parts(v)

    def public(self, v):
        q = self.native.public(v)
        return channel_Public(q.sx, q.sz, q.flags)

    def candidate(self, v):
        if v & channel_MASK(ND):
            return None
        h, b = self.parts(v)
        g = self.physics.grade(h | b << LATENT)
        if not g['accepted']:
            return None
        physical = v >> LX & 7 | (v >> LZ & 7) << 3
        if g['orbit'] is not None:
            return dict(decision=g['orbit'] ^ physical, born=g['probability'], source_h=h)
        import numpy as np
        fidelity = np.abs(TARGETS.conj() @ g['vector']) ** 2
        d = int(np.argmax(fidelity))
        return dict(decision=d ^ physical, born=g['probability'], source_h=h, non_Pauli=True, best_conditional_fidelity=float(fidelity[d]))

    def grade(self, v, d):
        assert 0 <= d < 64
        return self.native.grade(v, d)

ND = 242

SZ = 242

NZ = 102

META = 344

SX = 462

NX = 105

H = 567

LATENT = 88

BETA = 655

LX = 687

LZ = 690

STABS = 29


# Compact table

class GradeMap:

    def __init__(self, path):
        self.lib = ctypes.CDLL(library(__file__, 'compact_table'))
        P = ctypes.c_void_p
        l = self.lib
        l.finite_open.argtypes = [ctypes.c_char_p]
        l.finite_open.restype = P
        l.finite_error.restype = ctypes.c_char_p
        l.finite_close.argtypes = [P]
        l.finite_get.argtypes = [P, P]
        l.finite_get.restype = ctypes.c_int
        l.finite_export.argtypes = [P, ctypes.c_uint64, ctypes.c_uint64, P]
        l.finite_export.restype = ctypes.c_int
        l.finite_sorted.argtypes = [P]
        l.finite_sorted.restype = ctypes.c_int
        self.ptr = l.finite_open(str(path).encode())
        assert self.ptr, l.finite_error()

    def get(self, key, default=None):
        if key < 0 or key.bit_length() > 256:
            return default
        q = (ctypes.c_uint64 * 4).from_buffer_copy(key.to_bytes(32, 'little'))
        v = self.lib.finite_get(self.ptr, q)
        return default if v < 0 else v

    def export(self, start, count):
        buf = (ctypes.c_ubyte * (33 * count))()
        assert self.lib.finite_export(self.ptr, start, count, buf) == 0
        return bytes(buf)

    def __del__(self):
        if getattr(self, 'ptr', None):
            self.lib.finite_close(self.ptr)
            self.ptr = None


# Decoder

UNRESOLVED = 64

DECODER_SEED = 20261102098765

SEED_DOMAIN = b'ccz-120-categorical-recovery\x00'

def query_seed(q):
    data = SEED_DOMAIN + DECODER_SEED.to_bytes(16, 'little') + q.sx.to_bytes(16, 'little') + q.sz.to_bytes(16, 'little') + q.flags.to_bytes(16, 'little')
    return int.from_bytes(hashlib.blake2b(data, digest_size=8).digest(), 'little')

class decoder_Decoder:

    def __init__(self, c):
        self.c = c
        self.fixed = certified_decoder_Decoder(c.native, practical=False)
        self.R = self.fixed.R
        self.cache = {}
        self.routes = Counter()
        self.fallback_queries = {}
        self.gari = None
        self.ip = None
        self.calls = 0
        self.fallback_calls = 0
        for rows, section in ((self.R['Xrows'], self.R['xsection']), (self.R['Zrows'], self.R['zsection'])):
            assert len(rows) == len(section)
            for j, v in enumerate(section):
                assert sum((((r & v).bit_count() & 1) << i for i, r in enumerate(rows))) == 1 << j

    def represented(self, q):
        d = self.fixed
        x = d.R['macros'].get((q.flags, q.sx))
        if x is None:
            signature = q.sx | q.flags << d.ns
            x = d.R['pairs'].get(signature)
            if x is None:
                x = d.xi.query(signature, False)
        zsig = q.sz | q.flags << self.c.NZ
        z = d.R['zfinite'].get(zsig)
        if z is None:
            z = d.zi.query(zsig, False)
        return (x, z)

    def recovery(self, q, d):
        assert 0 <= d < 64
        return self.fixed.recovery(q, d)

    def verify_witness(self, q, a):
        v = 0
        used = set()
        score = 0.0
        for i, m in a['events']:
            assert isinstance(i, int) and isinstance(m, int) and (0 <= i < len(self.c.locations))
            assert i not in used
            used.add(i)
            r = self.c.locations[i]
            assert 0 < m < 1 << len(r['atoms'])
            v ^= lin(r['atoms'], m)
            score += math.log((1 - r['probability']) * ((1 << len(r['atoms'])) - 1) / r['probability'])
        hypothesis = self.c.candidate(v)
        assert self.c.public(v) == q and hypothesis is not None
        score -= math.log(hypothesis['born'])
        assert hypothesis['decision'] == a['decision'] and abs(score - a['score']) < 1e-08
        assert len(used) == a['physical_faults'] and abs(hypothesis['born'] - a['born']) < 1e-12
        return dict(physical_candidate_verified=True, physical_faults=len(used), score=score, born=hypothesis['born'])

    def infer(self, q, x, z, seed):
        if self.gari is None:
            self.gari = GariTail(self.c)
        quick = self.gari.solve(q, seed, exhaustive=False)
        assert quick is None or quick['physical_faults'] >= 5
        a = quick if quick and quick.get('route') == 'paired_native_GARI_BP' else self.gari.solve(q, seed, exhaustive=True)
        if a is None:
            if self.ip is None:
                self.ip = CategoricalIP(self.c, Catalog(self.c))
            a = self.ip.solve(q, seconds=3.0, max_contexts=4)
        base = dict(public_seed=seed, protected_X=x, protected_Z=z, through_four_searches_excluded_by_certificate=True)
        if a is None or a.get('decision', -1) < 0 or 'events' not in a:
            return dict(base, decision=UNRESOLVED, route='inference_unresolved', inference_trace=a, resolved=False)
        self.verify_witness(q, a)
        assert a['physical_faults'] >= 5
        physical = a['decision']
        decision = (x if x >= 0 else physical & 7) | (z if z >= 0 else physical >> 3) << 3
        return dict(a, **base, decision=decision, unrestricted_physical_decision=physical, physical_candidate_verified=True, certified_individual_history_MPE=a.get('certified_MPE', False), resolved=True)

    def solve(self, q):
        assert isinstance(q, channel_Public)
        self.calls += 1
        if q in self.cache:
            self.routes['cache'] += 1
            if q in self.fallback_queries:
                self.fallback_calls += 1
            return self.cache[q]
        x, z = self.represented(q)
        if x >= 0 and z >= 0:
            d = x | z << 3
            self.routes['certified_catalogue'] += 1
        else:
            a = self.infer(q, x, z, query_seed(q))
            d = a['decision']
            self.fallback_queries[q] = a
            self.fallback_calls += 1
            self.routes[a['route']] += 1
        if len(self.cache) >= 200000:
            self.cache.clear()
        self.cache[q] = d
        return d




# Gari tail

class Presentation:

    def __init__(self, c, m, raw=False, context=0, unconstrained=False):
        self.c = c
        self.m = m
        self.H = m['rawH'] if raw else m['H']
        self.transform = m['raw_transform'] if raw else m['transform']
        self.raw = raw
        self.context = context
        self.unconstrained = unconstrained
        self.origin = 0
        self.public_rows = m['public_rows']
        tags = m['L']
        rates = m['rates']
        if unconstrained:
            self.H = sparse.vstack([m['rawH'][:H], m['rawH'][m['public_rows']:]], format='csr')
            self.transform = sparse.eye(H, dtype=np.uint8, format='csr')
            self.public_rows = H
        elif context:
            p = c.physics.compile(context)
            rows = np.array([vec(a, STABS) for a, b in p['conditions']], np.uint8).reshape(-1, STABS)
            rhs = np.array([b for a, b in p['conditions']], np.uint8)
            self.origin = bits(solve(rows, rhs))
            vectors = kernel(rows)
            r = len(vectors)
            fair = sparse.vstack([sparse.csr_matrix((BETA, r), dtype=np.uint8), sparse.csr_matrix(vectors.T)], format='csr')
            top = (self.transform @ fair).tocsr()
            top.data %= 2
            top.eliminate_zeros()
            fair = sparse.vstack([top, sparse.csr_matrix((self.H.shape[0] - self.public_rows, r), dtype=np.uint8)], format='csr')
            self.H = sparse.hstack([self.H, fair], format='csr')
            tags = sparse.hstack([tags, sparse.csr_matrix((tags.shape[0], r), dtype=np.uint8)], format='csr')
            rates = np.r_[rates, np.full(r, 0.5)]
        libraries()
        g, self.ensemble_sha256 = reference()
        self.g = g
        cfg = g['GariPipelineConfig'](stem='factory120_reference', base_seed=42, phase0_require_quorum=True, phase0_quorum=3, phase0_seeds_per_variant=2, phase2_quorum=3)
        g['_install_cfg'](cfg)
        self.cfg = cfg
        self.channel = np.ascontiguousarray(np.log1p(-rates) - np.log(rates), np.float32)
        g['_G'].update(lib=g['_load_lib'](), relay_lib=g['_load_relay_lib'](), H_csr=self.H, H_csc=self.H.tocsc(), L_csr=tags, H_csr_T=self.H.T.tocsr(), h_indptr=np.ascontiguousarray(self.H.indptr, np.int32), h_indices=np.ascontiguousarray(self.H.indices, np.int32), probs=rates, channel_llr=self.channel, n_checks=self.H.shape[0], n_vars=self.H.shape[1], nnz=self.H.nnz, n_det_rows=self.H.shape[0], synd_pad=0, rel_rows=np.arange(self.H.shape[0]), H_rel=self.H, weight_llr=np.abs(self.channel), alpha_phase0=g['_schedule_alpha'](cfg.phase0_iters, cfg.phase0_alpha_max, cfg.phase0_tau), alpha_phase2=g['_schedule_alpha'](cfg.phase2_iters, cfg.phase2_alpha_max, cfg.phase2_tau), _ready=True)
        g['_pool_init']()

    def rhs(self, q):
        target = q.target if self.unconstrained else q.target | self.context << H | self.origin << BETA
        public = np.asarray(self.transform @ vec(target, self.public_rows)).ravel() & 1
        return np.r_[public, np.zeros(self.H.shape[0] - len(public), np.uint8)]

    def candidate(self, q, bits):
        if np.any(self.H @ bits % 2 != self.rhs(q)):
            return None
        value = 0
        events = {}
        for j in np.flatnonzero(bits[:self.m['bare']]):
            v = self.m['keys'][int(j)]
            value ^= v
            loc, mask = self.aliases[v]
            events[loc] = events.get(loc, 0) ^ mask
        if value & channel_MASK(H) != q.target:
            return None
        a = dict(decision=0, born=1.0, source_h=self.c.parts(value)[0], hypothesis_only=True) if self.unconstrained else self.c.candidate(value)
        if a is None:
            return None
        score = 0.0
        count = 0
        physical = 0
        for loc, mask in events.items():
            if not mask:
                continue
            row = self.c.locations[loc]
            p = row['probability']
            k = len(row['atoms'])
            score += math.log((1 - p) * ((1 << k) - 1) / p)
            count += 1
            physical ^= lin(row['atoms'], mask)
        assert physical == value
        return dict(a, score=score - math.log(a['born']), physical_faults=count, events=sorted(((i, m) for i, m in events.items() if m)))

    def solve(self, q, index, iterations=12, scale=1.0, noise=0.0):
        g = self.g
        rhs = self.rhs(q)
        alpha = g['_schedule_alpha'](iterations, 0.95, 4.0)
        seed = 261021120000 + index + (1000000000 if self.raw else 0)
        prior = self.channel
        if scale != 1.0 or noise:
            prior = np.ascontiguousarray(self.channel * scale, np.float32)
            if noise:
                prior += np.random.default_rng(seed).normal(0, noise, len(prior)).astype(np.float32)
        conv, res, llr = g['_call_bp'](rhs, prior, iterations, alpha, seed)
        return self.candidate(q, (llr < 0).astype(np.uint8)) if conv else None

    def hierarchy(self, q, index):
        g = self.g
        rhs = self.rhs(q)
        best = {}
        chosen = {}
        names = ['_predict_obs', '_classify_obs', '_correction_cost', '_call_bp', '_call_relay_bp']
        old = {k: g[k] for k in names}

        def candidate(bits):
            return self.candidate(q, np.asarray(bits, np.uint8))

        def call(name, *args):
            conv, res, llr = old[name](*args)
            if conv and candidate((llr < 0).astype(np.uint8)) is None:
                return (0, max(1, res), llr)
            return (conv, res, llr)

        def predict(bits):
            a = candidate(bits)
            assert a is not None
            d = a['decision']
            if d not in best or a['score'] < best[d]['score']:
                best[d] = a
            return vec(d, 6)

        def classify(pred, unused):
            chosen['decision'] = bits(pred)
            return (False, 0)
        g['_call_bp'] = lambda *args: call('_call_bp', *args)
        g['_call_relay_bp'] = lambda *args: call('_call_relay_bp', *args)
        g['_predict_obs'] = predict
        g['_classify_obs'] = classify
        g['_correction_cost'] = lambda bits: (candidate(bits) or {}).get('score', math.inf)
        try:
            for tier, name in [('A', '_tier0_step'), ('C', '_tier2_step'), ('D', '_tier3_step')]:
                status = g[name](rhs, np.zeros(6, np.uint8), index, self.H.shape[1], self.channel, self.cfg)
                if status[0] == 'solved':
                    return dict(best[chosen['decision']], route='native_GARI_' + tier)
        finally:
            g.update(old)
        return None

class GariTail:

    def __init__(self, c):
        self.c = c
        path = self.c.model_dir / 'gari_model.pkl'
        m = pickle.loads(path.read_bytes())
        assert m['scale'] == c.scale
        self.m = m
        self.contexts = {}
        self.unconstrained = None
        self.first = Presentation(c, m)
        self.second = Presentation(c, m, True)
        aliases = {}
        costs = {}
        for i, row in enumerate(c.locations):
            p = row['probability']
            k = len(row['atoms'])
            cost = math.log((1 - p) * ((1 << k) - 1) / p)
            for mask in range(1, 1 << k):
                v = lin(row['atoms'], mask)
                if v and cost < costs.get(v, math.inf):
                    aliases[v] = (i, mask)
                    costs[v] = cost
        self.first.aliases = self.second.aliases = aliases
        self.aliases = aliases

    def solve(self, q, index, exhaustive=False):
        proposals = []
        for model in (self.first, self.second):
            a = model.solve(q, index)
            if a:
                proposals.append(a)
        if len(proposals) == 2 and proposals[0]['decision'] == proposals[1]['decision']:
            return dict(min(proposals, key=lambda a: a['score']), route='paired_native_GARI_BP')
        if exhaustive or not proposals:
            for model in (self.first, self.second):
                a = model.hierarchy(q, index)
                if a:
                    proposals.append(a)
        if not proposals:
            if self.unconstrained is None:
                self.unconstrained = Presentation(self.c, self.m, True, unconstrained=True)
                self.unconstrained.aliases = self.aliases
            seen = set()
            for trial in range(4):
                hypothesis = self.unconstrained.solve(q, index + 1000003 * trial, iterations=24, scale=1.0, noise=0.0 if trial == 0 else 1.0)
                if hypothesis is None:
                    continue
                h = hypothesis['source_h']
                if not h or h in seen:
                    continue
                seen.add(h)
                if h not in self.contexts:
                    if len(self.contexts) >= 8:
                        self.contexts.pop(next(iter(self.contexts)))
                    pair = [Presentation(self.c, self.m, raw, context=h) for raw in (False, True)]
                    for model in pair:
                        model.aliases = self.aliases
                    self.contexts[h] = pair
                for model in self.contexts[h]:
                    a = model.solve(q, index + 1000003 * trial, iterations=24)
                    if a is None and exhaustive:
                        a = model.hierarchy(q, index + 1000003 * trial)
                    if a:
                        proposals.append(dict(a, route='nonzero_source_context_GARI', source_context=hex(h)))
                if proposals:
                    break
        if not proposals:
            return None
        best = min(proposals, key=lambda a: a['score'])
        return dict(best, route=best.get('route', 'native_GARI_cascade'))


# Gf2

def bits(row):
    return int.from_bytes(np.packbits(np.asarray(row, np.uint8), bitorder='little').tobytes(), 'little')

def vec(v, n):
    return np.array([int(v) >> j & 1 for j in range(n)], np.uint8)

def solve(a, b):
    basis = {}
    for row, r in zip(a, b):
        v = bits(row)
        r = int(r)
        while v:
            j = v.bit_length() - 1
            if j in basis:
                v ^= basis[j][0]
                r ^= basis[j][1]
            else:
                basis[j] = (v, r)
                break
        if not v and r:
            raise ValueError('inconsistent GF2 system')
    x = 0
    for j, (v, r) in sorted(basis.items()):
        if (v & x).bit_count() & 1 ^ r:
            x ^= 1 << j
    result = vec(x, a.shape[1])
    assert np.array_equal(a @ result % 2, b)
    return result

def lin(cols, word):
    result = 0
    while word:
        b = word & -word
        result ^= cols[b.bit_length() - 1]
        word ^= b
    return result

def kernel(a):
    n = a.shape[1]
    basis = {}
    for row in a:
        v = bits(row)
        while v:
            j = v.bit_length() - 1
            if j in basis:
                v ^= basis[j]
            else:
                basis[j] = v
                break
    result = []
    for free in range(n):
        if free in basis:
            continue
        v = 1 << free
        for j in sorted(basis):
            if (v & basis[j]).bit_count() & 1:
                v ^= 1 << j
        result.append(vec(v, n))
    return np.array(result, np.uint8).reshape(-1, n)


# Mpe

class Catalog:

    def __init__(self, c):
        self.c = c
        groups = {}
        self.minimum_fault_cost = math.inf
        self.locations = []
        self.state_cache = {}
        for i, loc in enumerate(c.locations):
            p = loc['probability']
            k = len(loc['atoms'])
            cost = math.log((1 - p) * ((1 << k) - 1) / p)
            self.minimum_fault_cost = min(self.minimum_fault_cost, cost)
            self.locations.append((loc, cost))
            for mask in range(1, 1 << k):
                value = lin(loc['atoms'], mask)
                if not value:
                    continue
                by = groups.setdefault(value, {})
                by[i] = min(by.get(i, (math.inf, i, mask)), (cost, i, mask))
        self.values = list(groups)
        self.h = [v & channel_MASK(H) for v in self.values]
        self.tags = [v >> H for v in self.values]
        self.aliases = [sorted(by.values())[:4] for by in groups.values()]
        self.costs = np.array([a[0][0] for a in self.aliases])
        self.by_h = {}
        for j, h in enumerate(self.h):
            self.by_h.setdefault(h, []).append(j)

    def assignment(self, groups):
        groups = sorted(groups, key=lambda j: len(self.aliases[j]))
        best = [math.inf, None]

        def visit(index, used, cost, events):
            if cost >= best[0]:
                return
            if index == len(groups):
                best[:] = (cost, list(events))
                return
            for value, location, mask in self.aliases[groups[index]]:
                if location not in used:
                    visit(index + 1, used | {location}, cost + value, events + [(location, mask)])
        visit(0, set(), 0.0, [])
        return best

    def candidate(self, groups):
        cost, events = self.assignment(groups)
        if events is None:
            return None
        value = 0
        for j in groups:
            value ^= self.values[j]
        answer = self.c.candidate(value)
        if answer is None:
            return None
        return dict(answer, score=cost - math.log(answer['born']), physical_faults=len(groups), events=events)


# Native channel

native_channel_MASK = lambda n: (1 << n) - 1

native_channel_DEFAULT = Path(__file__).with_name('packet.pkl.gz')

@dataclass(frozen=True)
class native_channel_Public:
    sx: int
    sz: int
    flags: int

@lru_cache(maxsize=1)
def immutable_packet(path):
    with gzip.open(path, 'rb') as f:
        data = pickle.load(f)
    if isinstance(data['recovery']['zfinite'], dict) and data['recovery']['zfinite'].get('format') == 'SPZMAP01':
        data['recovery']['zfinite'] = GradeMap(phase_file())
    return data

class native_channel_Channel:

    def __init__(self, path=native_channel_DEFAULT):
        self.data = immutable_packet(Path(path).resolve())
        self.L = self.data['layout']
        self.__dict__.update(self.L)
        self.cells = self.data['cells']
        self.outer = self.data['outer']
        self.receiver = self.data['receiver']
        self.tail = self.data['tail']
        self.cell_masks = self.data['cell_masks']
        n = self.data['n']
        arr = lambda rows: np.array([[w >> j & 1 for j in range(n)] for w in rows], np.uint8)
        self.physics = Physics(arr(self.data['G']), arr(self.data['H']), self.data['t'], self.data['source_lc'])

    def parts(self, v):
        return (v >> self.H & native_channel_MASK(self.LATENT), v >> self.BETA & native_channel_MASK(32))

    def public(self, v):
        return native_channel_Public(v >> self.SX & native_channel_MASK(self.NX), v >> self.SZ & native_channel_MASK(self.NZ), v >> self.META & native_channel_MASK(self.NFLAGS))

    def candidate(self, v):
        if v & native_channel_MASK(self.ND):
            return None
        h, b = self.parts(v)
        g = self.physics.grade(h | b << self.LATENT)
        if not g['accepted']:
            return None
        return dict(born=g['probability'], orbit=g.get('orbit'))

    def grade(self, v, decision):
        h, b = self.parts(v)
        g = self.physics.grade(h | b << self.LATENT)
        assert g['accepted']
        physical = v >> self.LX & 7 | (v >> self.LZ & 7) << 3
        d = decision ^ physical
        f = float(OVERLAP[g['orbit'], d]) if g['orbit'] is not None else float(abs(np.vdot(TARGETS[d], g['vector'])) ** 2)
        return 1.0 if abs(1 - f) < 1e-12 else f


# Physics

MAGIC = np.array([1, 1, 1, 1, 1, 1, 1, -1], np.complex128) / np.sqrt(8)

TARGETS = np.array([MAGIC[np.arange(8) ^ d & 7] * np.array([(-1) ** ((v & d >> 3).bit_count() & 1) for v in range(8)]) for d in range(64)])

OVERLAP = np.abs(TARGETS.conj() @ TARGETS.T) ** 2

class Physics(PhysicsCache):

    def __init__(self, G, H, t, source_logical_X):
        super().__init__()
        self.G = G
        self.H = H
        self.n = G.shape[1]
        self.nh = len(H)
        self.t = np.array(t, np.int64)
        self.ng = len(G) - 3
        self.gc = list(map(bits, G.T))
        self.hc = list(map(bits, H.T))
        self.lc = source_logical_X
        self.basis = {}
        for q, h in enumerate(self.hc):
            x = 1 << q
            while h:
                j = h.bit_length() - 1
                if j not in self.basis:
                    self.basis[j] = (h, x)
                    break
                b, w = self.basis[j]
                h ^= b
                x ^= w
        assert len(self.basis) == self.nh and self.ng == 29

    def compile(self, h):
        x = 0
        while h:
            b, w = self.basis[h.bit_length() - 1]
            h ^= b
            x ^= w
        active = [q for q in range(self.n) if x >> q & 1]
        B = [0] * 32
        for q in active:
            v = self.gc[q]
            for j in range(32):
                if v >> j & 1:
                    B[j] ^= v

        def Q(v):
            return -sum((int(self.t[q]) for q in active if (self.gc[q] & v).bit_count() & 1)) % 4
        basis = {}
        conditions = []
        for j in range(29):
            v, a = (B[j], 1 << j)
            while v:
                k = v.bit_length() - 1
                if k not in basis:
                    basis[k] = (v, a)
                    break
                b, c = basis[k]
                v ^= b
                a ^= c
            if not v:
                r = Q(a)
                assert r % 2 == 0
                conditions.append((a, r // 2))
        orbit = None
        queries = signs = None
        for candidate in range(8):
            qq = []
            ss = []
            for i in range(3):
                target = 0
                for j in range(3):
                    if i != j and candidate >> 3 - i - j & 1:
                        target ^= 1 << 29 + j
                v, a = (target ^ B[29 + i], 1 << 29 + i)
                while v and v.bit_length() - 1 in basis:
                    b, c = basis[v.bit_length() - 1]
                    v ^= b
                    a ^= c
                if v or Q(a) % 2:
                    break
                qq.append(a)
                ss.append(Q(a) // 2 ^ ((candidate & ~(1 << i)).bit_count() == 2))
            if len(qq) == 3:
                orbit = candidate ^ lin(self.lc, x)
                queries = qq
                signs = ss
                break
        return dict(x=x, B=B, conditions=conditions, probability=2.0 ** (len(conditions) - 29), orbit=orbit, queries=queries, signs=signs)

    def grade(self, state):
        h = state & (1 << self.nh) - 1
        beta = state >> self.nh
        p = self.compile(h)
        if any(((a & beta).bit_count() & 1 != v for a, v in p['conditions'])):
            return dict(accepted=False, probability=0.0)
        if p['orbit'] is not None:
            z = sum((((a & beta).bit_count() & 1 ^ s) << i for i, (a, s) in enumerate(zip(p['queries'], p['signs']))))
            return dict(accepted=True, probability=p['probability'], orbit=p['orbit'] | z << 3)
        wave = self.vector(h, beta)
        return dict(accepted=True, probability=p['probability'], orbit=None, vector=wave)

    def vector(self, h, beta):
        p = self.compile(h)
        x = p['x']
        active = [q for q in range(self.n) if x >> q & 1]
        wire = lambda j: 3 + j if j < 29 else j - 29
        g = self.G[:, active].T.astype(np.int64)
        tt = self.t[active]
        linear = -(tt @ g) % 4
        B = g.T @ (tt[:, None] * g) % 2
        np.fill_diagonal(B, 0)
        sim = stim.TableauSimulator()
        sim.h(*range(32))
        for j, v in enumerate(linear):
            if v:
                sim.do(stim.Circuit(f"{ {1: 'S', 2: 'Z', 3: 'S_DAG'}[int(v)]} {wire(j)}"))
        for j in range(32):
            for k in range(j):
                if B[j, k]:
                    sim.cz(wire(j), wire(k))
        for j in range(32):
            if beta >> j & 1:
                sim.z(wire(j))
        for j in range(29):
            sim.postselect_x(3 + j, desired_value=False)
        sim.set_num_qubits(3)
        v = np.array(sim.state_vector(endian='little'), np.complex128)
        v /= np.linalg.norm(v)
        v[7] *= -1
        return v[np.arange(8) ^ lin(self.lc, x)]


# Api

def recover(rows, spec):
    folder = Path(__file__).resolve().parent
    channel = channel_Channel(folder / spec['native_gate'] / 'packet.pkl.gz')
    decoder = decoder_Decoder(channel)
    decisions = []
    for values in rows:
        q = channel_Public(*values)
        decision = int(decoder.solve(q))
        decisions.append(decision)
    return np.asarray(decisions, dtype=np.uint8)
