"""80-qubit lifted-cube factory recovery."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from decoders.ccz_common.factory_tools import libraries, reference
from decoders.ccz_common.factory_tools import library
from functools import lru_cache
from pathlib import Path
from scipy import sparse
from decoders.shared.parity_ip import solve_parity_ip
from types import SimpleNamespace
import ctypes, itertools, math, time, hashlib, dataclasses
import json
import numpy as np
import pickle, sys, stim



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
        self.public = columns([v & MASK(H) for v in cat.values], H)
        self.latent = columns([v >> H & MASK(LATENT) for v in cat.values], LATENT)
        self.beta = columns([v >> BETA & MASK(STABS) for v in cat.values], STABS)
        self.supports = {}

    def support(self, h):
        if h in self.supports:
            return self.supports[h]
        sim = self.c.physics.graph(h)
        stabs = sim.canonical_stabilizers()
        xs = []
        zs = []
        for p in stabs:
            x, z = p.to_numpy()
            xs.append(x.astype(np.uint8))
            zs.append(z.astype(np.uint8))
        xs = np.array(xs)
        zs = np.array(zs)
        null = kernel(np.vstack([zs.T, xs[:, STABS:].T]))
        rows = []
        signs = []
        for coeff in null:
            p = stim.PauliString(17)
            for j in np.flatnonzero(coeff):
                p *= stabs[int(j)]
            x, z = p.to_numpy()
            assert not z.any() and (not x[STABS:].any()) and (abs(p.sign.imag) < 1e-09)
            rows.append(x[:STABS].astype(np.uint8))
            signs.append(int(p.sign.real < 0))
        rows = np.array(rows, np.uint8).reshape(-1, STABS)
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
            corrected = self.c.corrected(value)
            h, b = self.c.parts(value)
            g = self.c.physics.grade(h | b << LATENT)
            if value & MASK(SOURCE_ND) or not g['accepted']:
                return (None, value)
            chars = np.array(g['graph_state_characters'])
            physical = corrected >> LX & 7 | (corrected >> LZ & 7) << 3
            fidelities = [float(chars @ self.c.targets[physical ^ d]) / 8 for d in range(64)]
            decision = int(np.argmax(fidelities))
            a = dict(decision=decision, born=g['probability'], best_conditional_fidelity=fidelities[decision])
        return (dict(a, score=score - math.log(a['born']), physical_faults=nf, events=events), value)

    def conditional(self, q, h, seconds):
        rows, signs, rank = self.support(h)
        phase = (sparse.csr_matrix(rows) @ self.beta).tocsr()
        phase.data %= 2
        phase.eliminate_zeros()
        mat = sparse.vstack([self.public, self.latent, phase], format='csr')
        phase_rhs = signs ^ rows @ vec(CORRECTIONS.get(q.meta, 0) & MASK(STABS), STABS) & 1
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
            assert value & MASK(H) == q.target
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


# Channel

channel_HERE = Path(__file__).resolve().parent

DEFAULT = channel_HERE / 'packet.pkl'

MASK = lambda n: (1 << n) - 1

_PACKET = pickle.loads(DEFAULT.read_bytes())

class Corrections:

    def __init__(self, policy):
        pass

    def select(self, word):
        return 0

    def get(self, word, default=0):
        return 0

CORRECTIONS = Corrections(_PACKET['policy'])

@dataclass(frozen=True)
class Public:
    sx: int
    sz: int
    meta: int = 0

    @property
    def target(self):
        return self.sx << SX | self.sz << SZ | self.meta << META

    @property
    def flags(self):
        return self.meta

class Channel:

    def __init__(self, packet=DEFAULT):
        self.data = _PACKET if Path(packet) == DEFAULT else pickle.loads(Path(packet).read_bytes())
        d = self.data
        self.locations = d['locations']
        self.banks = {k: [self.locations[j] for j in v] for k, v in d['banks'].items()}
        self.cells = [[self.locations[j] for j in v] for v in d['cells']]
        self.outer = [self.locations[j] for j in d['outer']]
        self.cell_masks = d['cell_masks']
        self.extra_acceptance_mask = d['extra_acceptance_mask']
        self.corrections = Corrections(d['policy'])
        self.source = stim.Circuit()
        self.receiver = stim.Circuit()
        self.tail = stim.Circuit()
        self.sim = SimpleNamespace(source=self.source, receiver=self.receiver)
        self.targets = d['targets']
        self.physics = Physics()
        self.physics.grade = lru_cache(maxsize=65536)(self.physics.grade)
        self.A = dict(np.load(channel_HERE / 'receiver.npz'))

    def receiver_accept(self, word):
        return self.corrections.select(word) is not None

    def corrected(self, v):
        return v ^ self.corrections.get(v >> META & MASK(80), 0) << BETA

    def parts(self, v):
        v = self.corrected(v)
        return (v >> H & MASK(LATENT), v >> BETA & MASK(17))

    def candidate(self, v):
        if v & MASK(ND) or v & self.extra_acceptance_mask or (not self.receiver_accept(v >> META & MASK(80))):
            return None
        h, b = self.parts(v)
        g = self.physics.grade(h | b << LATENT)
        if not g['accepted'] or g['orbit'] is None:
            return None
        return dict(decision=g['orbit'] ^ v >> LX & 7 ^ (v >> LZ & 7) << 3, born=g['probability'])

    def grade(self, v, decision):
        h, b = self.parts(v)
        g = self.physics.grade(h | b << LATENT)
        assert g['accepted']
        physical = v >> LX & 7 | (v >> LZ & 7) << 3
        chars = self.targets[g['orbit']] if g['orbit'] is not None else np.array(g['graph_state_characters'])
        f = float(chars @ self.targets[physical ^ decision]) / 8
        return 1.0 if abs(1 - f) < 1e-12 else f

    def recovery(self, sx, sz, d):
        assert 0 <= d < 64
        x = lin(self.data['recovery_X'], sx | (d & 7) << 42)
        z = lin(self.data['recovery_Z'], sz | d >> 3 << 42)
        assert lin(self.data['recovery_px'], x) == sx | (d & 7) << 42
        assert lin(self.data['recovery_pz'], z) == sz | d >> 3 << 42
        return (x, z)

SOURCE_ND = 101

ND = 142

META = 142

LATENT = 63

STABS = 14

SX = 155

SZ = 197

H = 239

BETA = 302

LX = 319

LZ = 322


# Decoder

UNRESOLVED = 64

class Decoder:

    def __init__(self, c):
        self.c = c
        self.mpe = MPE(c)
        self.four = FourSearch(SimpleNamespace(c=c, mpe=self.mpe, strengthen=lambda q, a: a))
        self.native = Fallback(c)
        self.review = LocalReview(c, self.mpe)
        self.cache = {}
        self.routes = Counter()
        self.fallback_queries = {}
        self.last = None

    def infer(self, q):
        self.native.index = int.from_bytes(hashlib.sha256(q.target.to_bytes(64, 'little')).digest()[:4], 'little') & (1 << 28) - 1
        public_seed = self.native.index
        a = self.native.solve(q)
        if a is not None and 'query_index' in a:
            assert a['query_index'] == public_seed
        if a is None or a.get('decision', -1) < 0:
            return dict(decision=UNRESOLVED, route='unresolved_native', public_seed=public_seed, resolved=False)
        self.review.pool_gari = self.native.gari
        a = self.review.improve(q, a)
        events = a.get('events', [])
        events = list(events.items()) if isinstance(events, dict) else events
        a = dict(a, events=[(int(j), int(m)) for j, m in events if m])
        return dict(a, public_seed=public_seed, resolved=True)

    def answer(self, q):
        a = self.mpe.solve(q)
        if a is not None:
            return a
        keep = 8192
        while True:
            triples, lower, stats = self.mpe.index.triples(q.target, math.inf, keep)
            for ids in triples:
                a = self.mpe.cat.candidate(list(map(int, ids)))
                if a is not None:
                    return dict(a, route='complete_three_fallback')
            if math.isinf(stats[2]):
                break
            keep *= 2
        a = self.four.solve(q)
        if a is not None:
            return self.review.improve(q, a)
        a = self.infer(q)
        self.fallback_queries[q] = a
        return a

    def validate(self, q, a):
        d = a['decision']
        assert 0 <= d <= UNRESOLVED
        if d == UNRESOLVED:
            assert a.get('resolved') is False
            return
        events = a.get('events', [])
        events = list(events.items()) if isinstance(events, dict) else events
        assert len(set((int(loc) for loc, mask in events))) == len(events)
        v = 0
        for loc, mask in events:
            r = self.c.locations[int(loc)]
            mask = int(mask)
            assert 0 < mask < 1 << len(r['atoms'])
            v ^= lin(r['atoms'], mask)
        assert v & MASK(H) == q.target
        aa = self.c.candidate(v)
        if 'best_conditional_fidelity' in a:
            assert abs(self.c.grade(v, d) - a['best_conditional_fidelity']) < 1e-10
        else:
            assert aa is not None and aa['decision'] == d
        self.c.recovery(q.sx, q.sz, d)

    def solve(self, q):
        if q in self.cache:
            self.routes['cache'] += 1
            self.last = self.cache[q]
            return self.last['decision']
        a = self.answer(q)
        self.validate(q, a)
        self.cache[q] = a
        self.last = a
        self.routes[a['route']] += 1
        return a['decision']



CACHE_PATH = Path(__file__).with_name('gari_model.pkl')

class Presentation:

    def __init__(self, c, m, raw=False):
        self.c = c
        self.m = m
        self.H = m['rawH'] if raw else m['H']
        self.transform = m['raw_transform'] if raw else m['transform']
        self.raw = raw
        libraries()
        g, self.ensemble_sha256 = reference()
        self.g = g
        cfg = g['GariPipelineConfig'](stem='factory_80_3_4', base_seed=42, phase0_require_quorum=True, phase0_quorum=3, phase0_seeds_per_variant=2, phase2_quorum=3)
        g['_install_cfg'](cfg)
        self.cfg = cfg
        rates = m['rates']
        self.channel = np.ascontiguousarray(np.log1p(-rates) - np.log(rates), np.float32)
        g['_G'].update(lib=g['_load_lib'](), relay_lib=g['_load_relay_lib'](), H_csr=self.H, H_csc=self.H.tocsc(), L_csr=m['L'], H_csr_T=self.H.T.tocsr(), h_indptr=np.ascontiguousarray(self.H.indptr, np.int32), h_indices=np.ascontiguousarray(self.H.indices, np.int32), probs=rates, channel_llr=self.channel, n_checks=self.H.shape[0], n_vars=self.H.shape[1], nnz=self.H.nnz, n_det_rows=self.H.shape[0], synd_pad=0, rel_rows=np.arange(self.H.shape[0]), H_rel=self.H, weight_llr=np.abs(self.channel), alpha_phase0=g['_schedule_alpha'](cfg.phase0_iters, cfg.phase0_alpha_max, cfg.phase0_tau), alpha_phase2=g['_schedule_alpha'](cfg.phase2_iters, cfg.phase2_alpha_max, cfg.phase2_tau), _ready=True)
        g['_pool_init']()

    def rhs(self, q):
        target = q.target | (CORRECTIONS.get(q.meta, 0) & MASK(STABS)) << BETA
        raw = vec(target, self.m['public_rows'])
        public = np.asarray(self.transform @ raw).ravel() & 1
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
        if value & MASK(H) != q.target:
            return None
        a = self.c.candidate(value)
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
        return dict(a, score=score - math.log(a['born']), physical_faults=count, events=events)

    def solve(self, q, index, iterations=12, scale=1.0, noise=0.0):
        g = self.g
        rhs = self.rhs(q)
        alpha = g['_schedule_alpha'](iterations, 0.95, 4.0)
        seed = 2410180000 + index + (1000000000 if self.raw else 0)
        prior = self.channel
        if scale != 1.0 or noise:
            prior = np.ascontiguousarray(self.channel * scale, np.float32)
            if noise:
                prior += np.random.default_rng(seed).normal(0, noise, len(prior)).astype(np.float32)
        conv, res, llr = g['_call_bp'](rhs, prior, iterations, alpha, seed)
        return self.candidate(q, (llr < 0).astype(np.uint8)) if conv else None

    def hierarchy(self, q, index, tiers=None):
        g = self.g
        rhs = self.rhs(q)
        best = {}
        chosen = {}
        old = {k: g[k] for k in ['_predict_obs', '_classify_obs', '_correction_cost', '_call_bp', '_call_relay_bp']}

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
            for tier, name in tiers or [('A', '_tier0_step'), ('C', '_tier2_step'), ('D', '_tier3_step')]:
                status = g[name](rhs, np.zeros(6, np.uint8), index, self.H.shape[1], self.channel, self.cfg)
                if status[0] == 'solved':
                    return dict(best[chosen['decision']], route='native_GARI_' + tier)
        finally:
            g.update(old)
        return None

class GariTail:

    def __init__(self, c, model_path=None):
        global CORRECTIONS
        CORRECTIONS = c.corrections
        self.c = c
        path = Path(model_path) if model_path else CACHE_PATH
        m = pickle.loads(path.read_bytes())
        self.first = Presentation(c, m)
        self.second = Presentation(c, m, True)
        aliases = {}
        costs = {}
        for i, row in enumerate(c.locations):
            p = row['probability']
            k = len(row['atoms'])
            cost = math.log((1 - p) * ((1 << k) - 1) / p)
            for mask in range(1, 1 << len(row['atoms'])):
                v = lin(row['atoms'], mask)
                if v and cost < costs.get(v, math.inf):
                    aliases[v] = (i, mask)
                    costs[v] = cost
        self.first.aliases = self.second.aliases = aliases

    def solve(self, q, index):
        a = self.first.solve(q, index)
        b = self.second.solve(q, index)
        if a and b and (a['decision'] == b['decision']):
            return dict(min([a, b], key=lambda v: v['score']), route='paired_native_GARI_BP', approximate=True)
        for model in [self.first, self.second]:
            c = model.hierarchy(q, index)
            if c:
                return dict(c, approximate=True)
        return dict(decision=-1, route='GARI_deferred_to_IP', approximate=True)


# Local review

class LocalReview:

    def __init__(self, c, mpe):
        self.c = c
        self.cat = mpe.cat
        self.index = mpe.index
        lib = self.index.lib
        P = ctypes.c_void_p
        lib.ml_local_pairs.argtypes = [P, P, ctypes.c_double, ctypes.c_uint32, P, P]
        lib.ml_local_pairs.restype = ctypes.c_uint64
        self.calls = 0
        self.queries = 0
        self.evaluations = 0
        self.improvements = 0
        self.seconds = 0.0
        self.pool_gari = None

    def pooled_proposals(self, q, max_passes):
        if self.pool_gari is None:
            self.pool_gari = GariTail(self.c)
        seed = int.from_bytes(hashlib.sha256(q.target.to_bytes(64, 'little')).digest()[:4], 'little') & (1 << 28) - 1
        result = []
        for trial in range(max_passes):
            for model in (self.pool_gari.first, self.pool_gari.second):
                old = model.cfg
                model.cfg = dataclasses.replace(old, phase2_quorum=1, phase2_stop_nconv=8, phase2_runs=12)
                try:
                    a = model.hierarchy(q, seed + 1000033 * trial, tiers=[('C', '_tier2_step')])
                    if a is not None:
                        result.append(a)
                finally:
                    model.cfg = old
            if result and min((a['score'] for a in result)) <= 5 * self.cat.minimum_fault_cost + 2 * math.log(15) + 1e-09:
                break
        return result

    def candidate(self, q, events):
        value = 0
        cost = 0.0
        events = {j: m for j, m in events.items() if m}
        for j, m in events.items():
            loc, weight = self.cat.locations[j]
            value ^= lin(loc['atoms'], m)
            cost += weight
        if value & MASK(H) != q.target:
            return None
        h, b = self.c.parts(value)
        g = self.c.physics.grade(h | b << LATENT)
        if not g['accepted']:
            return None
        a = self.c.candidate(value)
        if a is None:
            physical = self.c.corrected(value) >> LX & 7 | (self.c.corrected(value) >> LZ & 7) << 3
            f = np.asarray(g['graph_state_characters']) @ self.c.targets.T / 8
            d = int(np.argmax(f)) ^ physical
            a = dict(decision=d, born=g['probability'], best_conditional_fidelity=float(np.max(f)), non_Pauli=True)
        return dict(a, events=sorted(events.items()), score=cost - math.log(g['probability']), physical_faults=len(events))

    def improve(self, q, initial):
        if initial.get('certified_MPE') or initial.get('physical_faults', 0) < 4 or initial['score'] < 5 * self.cat.minimum_fault_cost + 2 * math.log(15) - 1e-09:
            return initial
        began = time.monotonic()
        self.calls += 1
        best = initial
        queries = 0
        evaluations = 0
        seen = set()
        if initial['physical_faults'] >= 5:
            for a in self.pooled_proposals(q, 2 if initial['physical_faults'] == 5 else 8):
                if a['score'] < best['score'] - 1e-09:
                    best = a
        for sweep in range(2):
            before = best['score']
            ev = dict(best['events'])
            ids = sorted(ev, key=lambda j: (-self.cat.locations[j][1], j))[:8]
            work = []
            for size in (2, 3, 4):
                for removed in itertools.combinations(ids, size):
                    base = {j: m for j, m in ev.items() if j not in removed}
                    v = 0
                    cost = 0.0
                    for j, m in base.items():
                        v ^= lin(self.c.locations[j]['atoms'], m)
                        cost += self.cat.locations[j][1]
                    target = q.target ^ v & MASK(H)
                    cap = best['score'] - cost - 1e-09
                    if cap < 0:
                        continue
                    work.append((target, cap, base))
            for target, cap, base in work:
                if queries >= 128 or evaluations >= 256:
                    break
                queries += 1
                groups = [[]] if target == 0 else []
                groups.extend(([j] for j in self.cat.by_h.get(target, ()) if self.cat.costs[j] < cap))
                query = self.index.target(target)
                out = np.empty((8, 2), np.uint32)
                lower = np.empty(8)
                n = self.index.lib.ml_local_pairs(self.index.ptr, query.ctypes.data, cap, 8, out.ctypes.data, lower.ctypes.data)
                groups.extend((list(map(int, x)) for x in out[:n]))
                for group in groups:
                    if evaluations >= 256:
                        break
                    cost, replacement = self.cat.assignment(group)
                    if replacement is None:
                        continue
                    merged = dict(base)
                    for j, m in replacement:
                        merged[j] = merged.get(j, 0) ^ m
                    key = tuple(sorted(((j, m) for j, m in merged.items() if m)))
                    if key in seen:
                        continue
                    seen.add(key)
                    evaluations += 1
                    a = self.candidate(q, dict(key))
                    if a and a['score'] < best['score'] - 1e-09:
                        best = a
            if best['score'] >= before - 1e-09 or queries >= 128 or evaluations >= 256:
                break
        self.queries += queries
        self.evaluations += evaluations
        self.seconds += time.monotonic() - began
        if best is initial:
            return initial
        self.improvements += 1
        return dict(best, route='local_likelihood_review', review_initial_score=initial['score'], review_queries=queries, review_evaluations=evaluations, certified_MPE=False)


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
        self.h = [v & MASK(H) for v in self.values]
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

class Index:

    def __init__(self, cat):
        l = ctypes.CDLL(library(__file__, 'search'))
        P = ctypes.c_void_p
        U = ctypes.c_uint32
        l.ml_index_create.argtypes = [U, U, U, P, P, P]
        l.ml_index_create.restype = P
        l.ml_index_stats.argtypes = [P, P]
        l.ml_fast_size.argtypes = [P, P]
        l.ml_prepare_fast.argtypes = [P, ctypes.c_uint64]
        l.ml_prepare_fast.restype = ctypes.c_bool
        l.ml_search_two.argtypes = [P, P, P, ctypes.c_uint64]
        l.ml_search_two.restype = ctypes.c_uint64
        l.ml_search_three_structured.argtypes = [P, P, ctypes.c_double, U, P, P, P]
        l.ml_search_three_structured.restype = ctypes.c_uint64
        self.w = (H + 63) // 64
        h = np.frombuffer(b''.join((v.to_bytes(8 * self.w, 'little') for v in cat.h)), np.uint64)
        t = np.frombuffer(b''.join((v.to_bytes(40, 'little') for v in cat.tags)), np.uint64)
        self.ptr = l.ml_index_create(len(cat.h), self.w, ND, h.ctypes.data, t.ctypes.data, cat.costs.ctypes.data)
        self.lib = l
        stats = np.zeros(4, np.uint64)
        l.ml_index_stats(self.ptr, stats.ctypes.data)
        sizes = np.zeros(2, np.uint64)
        l.ml_fast_size(self.ptr, sizes.ctypes.data)
        self.fast = l.ml_prepare_fast(self.ptr, 60000000)
        self.stats = dict(groups=len(cat.h), preparation_signatures=int(stats[0]), zero_preparation_groups=int(stats[1]), cancelling_pairs=int(stats[2]), preparation_triangles=int(stats[3]), zero_pairs=int(sizes[0]), triangle_products=int(sizes[1]), fast_ready=self.fast)

    def target(self, t):
        return np.frombuffer(t.to_bytes(8 * self.w, 'little'), np.uint64)

    def pairs(self, target):
        q = self.target(target)
        result = np.empty((4096, 2), np.uint32)
        n = self.lib.ml_search_two(self.ptr, q.ctypes.data, result.ctypes.data, len(result))
        if n > len(result):
            result = np.empty((n, 2), np.uint32)
            assert self.lib.ml_search_two(self.ptr, q.ctypes.data, result.ctypes.data, n) == n
        return result[:n]

    def triples(self, target, cap, keep):
        q = self.target(target)
        result = np.empty((keep, 3), np.uint32)
        lower = np.empty(keep, np.float64)
        stats = np.zeros(3, np.float64)
        n = self.lib.ml_search_three_structured(self.ptr, q.ctypes.data, cap, keep, result.ctypes.data, lower.ctypes.data, stats.ctypes.data)
        return (result[:n], lower[:n], stats)

class MPE:

    def __init__(self, c):
        self.cat = Catalog(c)
        self.index = Index(self.cat)
        self.cache = {}

    def solve(self, q):
        target = q.target
        if target in self.cache:
            return self.cache[target]
        cat = self.cat
        best = None
        searched = 0

        def consider(ids):
            nonlocal best
            candidate = cat.candidate(list(map(int, ids)))
            if candidate and (best is None or candidate['score'] < best['score'] - 1e-10):
                best = candidate

        def bound(n):
            return best is not None and best['score'] < n * cat.minimum_fault_cost - 1e-10
        if target == 0:
            consider([])
        for j in cat.by_h.get(target, ()):
            consider([j])
        searched = 1
        if not bound(2):
            for ids in self.index.pairs(target):
                if sum(cat.costs[ids]) <= (best['score'] + 1e-10 if best else math.inf):
                    consider(ids)
            searched = 2
        if not bound(3):
            keep = 8192
            while True:
                triples, lower, stats = self.index.triples(target, best['score'] + 1e-10 if best else math.inf, keep)
                for ids, cost in zip(triples, lower):
                    if best and cost > best['score'] + 1e-10:
                        break
                    consider(ids)
                if math.isinf(stats[2]) or (best and stats[2] > best['score'] + 1e-10):
                    searched = 3
                    break
                keep *= 2
                if keep > 1048576:
                    break
        answer = None if best is None else dict(best, route='categorical_MPE3', certified_MPE=bound(searched + 1), searched_radius=searched)
        self.cache[target] = answer
        return answer


# Mpe4

class FourSearch:

    def __init__(self, decoder):
        self.decoder = decoder
        self.c = decoder.c
        self.cat = decoder.mpe.cat
        self.index = decoder.mpe.index
        l = self.index.lib
        P = ctypes.c_void_p
        U = ctypes.c_uint32
        l.ml_search_four.argtypes = [P, P, ctypes.c_double, U, P, P, P]
        l.ml_search_four.restype = ctypes.c_uint64

    def candidate(self, ids):
        cost, events = self.cat.assignment(list(map(int, ids)))
        if events is None:
            return None
        value = 0
        for j in ids:
            value ^= self.cat.values[int(j)]
        a = self.c.candidate(value)
        if a is None:
            if value & MASK(ND):
                return None
            h, b = self.c.parts(value)
            g = self.c.physics.grade(h | b << LATENT)
            if not g['accepted']:
                return None
            chars = np.array(g['graph_state_characters'])
            physical = value >> LX & 7 | (value >> LZ & 7) << 3
            f = [float(chars @ self.c.targets[physical ^ d]) / 8 for d in range(64)]
            d = int(np.argmax(f))
            a = dict(decision=d, born=g['probability'], best_conditional_fidelity=f[d], non_Pauli=True)
        return dict(a, score=cost - math.log(a['born']), physical_faults=4, events=events)

    def solve(self, q, initial=None, keep=8192, preserve_radius3_decision=True):
        began = time.monotonic()
        best = initial
        if best is None:
            best = self.decoder.strengthen(q, self.decoder.mpe.solve(q))
        if best is not None and best.get('certified_MPE'):
            return best
        radius3 = best
        cap = best['score'] + 1e-09 if best else 4 * max((c for _, c in self.cat.locations)) + STABS * math.log(2) + 1e-09
        query = self.index.target(q.target)
        complete = False
        last = None
        while keep <= 1048576:
            out = np.empty((keep, 4), np.uint32)
            lower = np.empty(keep)
            stats = np.zeros(3)
            n = self.index.lib.ml_search_four(self.index.ptr, query.ctypes.data, cap, keep, out.ctypes.data, lower.ctypes.data, stats.ctypes.data)
            for ids, cost in zip(out[:n], lower[:n]):
                if best and cost > best['score'] + 1e-09:
                    break
                a = self.candidate(ids)
                if a and (best is None or a['score'] < best['score'] - 1e-10):
                    best = a
            last = stats.tolist()
            if math.isinf(stats[2]) or (best and stats[2] > best['score'] + 1e-09):
                complete = True
                break
            keep *= 2
        if best is None:
            return None
        if preserve_radius3_decision and radius3 is not None and (best['decision'] != radius3['decision']):
            return dict(radius3, route='categorical_MPE3', certified_MPE=False, searched_radius=4, distance_four_priority=True, competing_four_score=best['score'], competing_four_decision=best['decision'], four_search_complete=complete, four_search_seconds=time.monotonic() - began)
        proven = complete and best['score'] < 5 * self.cat.minimum_fault_cost - 1e-09
        return dict(best, route='categorical_MPE4', searched_radius=4 if complete else 3, certified_MPE=proven, four_search_complete=complete, four_search_stats=last, four_search_seconds=time.monotonic() - began)


# Native fallback

class Fallback:

    def __init__(self, c):
        CORRECTIONS = c.corrections
        self.c = c
        self.gari = None
        self.ip = None
        self.index = 0

    def solve(self, q):
        if self.gari is None:
            self.gari = GariTail(self.c)
        proposals = []
        votes = {}
        a0 = self.gari.first.solve(q, self.index)
        b0 = self.gari.second.solve(q, self.index)
        for p in (a0, b0):
            if p is not None:
                proposals.append(p)
                votes[p['decision']] = votes.get(p['decision'], 0) + 1
        a = None
        if a0 and b0 and (a0['decision'] == b0['decision']):
            a = dict(min((a0, b0), key=lambda p: p['score']), route='paired_native_GARI_BP')
        else:
            for trial in range(1, 9):
                model = self.gari.first if trial % 2 else self.gari.second
                p = model.solve(q, self.index + 1000003 * trial, iterations=24 if trial <= 4 else 48)
                if p is not None:
                    proposals.append(p)
                    votes[p['decision']] = votes.get(p['decision'], 0) + 1
                if proposals:
                    best = min(proposals, key=lambda p: p['score'])
                    if votes[best['decision']] >= 3:
                        a = dict(best, route='GARI_BP_restarts')
                        break
        if a is None:
            a = self.gari.solve(q, self.index)
        initial = a.get('score')
        attempts = 0
        cutoff = 5 * math.log((1 - 0.001) * 15 / 0.001)
        if a['decision'] < 0 or a.get('score', math.inf) > cutoff + 1e-09:
            for trial in range(1, 33):
                b = self.gari.solve(q, self.index + 1000003 * trial)
                attempts += 1
                if b['decision'] >= 0 and (a['decision'] < 0 or b['score'] < a['score'] - 1e-09):
                    a = b
                if a['decision'] >= 0 and a['score'] <= cutoff + 1e-09:
                    break
        if a['decision'] < 0:
            if self.ip is None:
                self.ip = CategoricalIP(self.c, MPE(self.c).cat)
            a = self.ip.solve(q, seconds=3.0, max_contexts=4)
        a = dict(a, extra_search_attempts=attempts, initial_score=initial, query_index=self.index)
        self.index += 1
        return a


# Compact

def lin(cols, value):
    out = 0
    while value:
        bit = value & -value
        out ^= cols[bit.bit_length() - 1]
        value ^= bit
    return out


# Gf2

gf2_HERE = Path(__file__).resolve().parent

A = dict(np.load(gf2_HERE / 'receiver.npz'))

def bits(row):
    return int.from_bytes(np.packbits(np.asarray(row, np.uint8), bitorder='little').tobytes(), 'little')

def vec(v, n):
    return np.array([int(v) >> j & 1 for j in range(n)], np.uint8)

def solve(a, b):
    """Solve a x=b over GF(2), choosing free coordinates zero."""
    n = a.shape[1]
    B = {}
    for row, rhs in zip(a, b):
        v = bits(row)
        rhs = int(rhs)
        while v:
            p = v.bit_length() - 1
            if p in B:
                v ^= B[p][0]
                rhs ^= B[p][1]
            else:
                B[p] = (v, rhs)
                break
        if not v and rhs:
            raise ValueError('Inconsistent binary system')
    x = 0
    for p, (v, rhs) in sorted(B.items()):
        if (v & x).bit_count() & 1 ^ rhs:
            x ^= 1 << p
    out = vec(x, n)
    assert np.array_equal(a @ out % 2, np.asarray(b, np.uint8))
    return out

def kernel(a):
    n = a.shape[1]
    B = {}
    for row in a:
        v = bits(row)
        while v:
            p = v.bit_length() - 1
            if p in B:
                v ^= B[p]
            else:
                B[p] = v
                break
    out = []
    for free in range(n):
        if free in B:
            continue
        v = 1 << free
        for p in sorted(B):
            if (v & B[p]).bit_count() & 1:
                v ^= 1 << p
        out.append(vec(v, n))
    return np.array(out, np.uint8).reshape(-1, n)

def phase_manifest():
    return json.loads((gf2_HERE / 'phase.json').read_text())


# Physics

G = np.vstack([A['source_HX'], A['source_LX']])

kc = list(map(bits, A['K']))

def pvec(v, x, z):
    out = np.zeros(8, complex)
    for j in range(8):
        out[j ^ x] = 1j ** (x & z).bit_count() * (-1 if (z & j).bit_count() & 1 else 1) * v[j]
    return out

class Physics:

    def __init__(self):
        phase = phase_manifest()
        self.t = np.array(phase['T_exponents']) + 2 * np.array(phase['S_exponents'])
        self.graphs = {}
        self.reps = {}
        self.observables = []
        self.orbit = {}
        magic = np.ones(8, complex) / np.sqrt(8)
        magic[7] *= -1
        for code in range(64):
            v = pvec(magic, code & 7, code >> 3)
            v[7] *= -1
            chars = np.array([round(np.vdot(v, pvec(v, j & 7, j >> 3)).real) for j in range(64)], np.int8)
            self.orbit[chars.tobytes()] = code
            p = stim.PauliString(17)
            for j in range(3):
                x = code >> j & 1
                z = code >> j + 3 & 1
                p[14 + j] = 'Y' if x and z else 'X' if x else 'Z' if z else 'I'
            self.observables.append(p)
        assert len(self.orbit) == 64

    def representative(self, h):
        if h not in self.reps:
            self.reps[h] = bits(solve(A['source_HZ'], vec(h, 63)))
        return self.reps[h]

    def graph(self, h):
        if h not in self.graphs:
            x = self.representative(h)
            phase = np.zeros(17, int)
            edges = set()
            for q in range(80):
                if not x >> q & 1:
                    continue
                nodes = list(map(int, np.flatnonzero(G[:, q])))
                phase[nodes] -= self.t[q]
                for e in itertools.combinations(nodes, 2):
                    if e in edges:
                        edges.remove(e)
                    else:
                        edges.add(e)
            sim = stim.TableauSimulator()
            sim.h(*range(17))
            for j, d in enumerate(phase % 4):
                if d == 1:
                    sim.s(j)
                elif d == 2:
                    sim.z(j)
                elif d == 3:
                    sim.s_dag(j)
            for u, v in edges:
                sim.cz(u, v)
            self.graphs[h] = sim
        return self.graphs[h].copy()

    def grade(self, state):
        h = state & (1 << 63) - 1
        beta = state >> 63
        sim = self.graph(h)
        rank = 0
        for j in range(17):
            if beta >> j & 1:
                sim.z(j)
        for j in range(14):
            ex = sim.peek_x(j)
            if ex == -1:
                return dict(accepted=False)
            if ex == 0:
                rank += 1
                sim.postselect_x(j, desired_value=False)
        chars = np.array([sim.peek_observable_expectation(p) for p in self.observables], np.int8)
        code = self.orbit.get(chars.tobytes())
        x = self.representative(h)
        rx = lin(kc, x)
        syndrome = bits(A['HZ'] @ vec(rx, 90) % 2)
        lx = bits(A['carried_Z'] @ vec(rx, 90) % 2)
        return dict(accepted=True, probability=2.0 ** (-rank), orbit=code, decision=None if code is None else code ^ lx, FEC_X_syndrome=str(syndrome), source_x=str(x), graph_state_characters=chars.tolist() if code is None else None)


# Api

def recover(rows, spec):
    folder = Path(__file__).resolve().parent
    channel = Channel()
    decoder = Decoder(channel)
    decisions = []
    for values in rows:
        q = Public(*values)
        decision = int(decoder.solve(q))
        decisions.append(decision)
    return np.asarray(decisions, dtype=np.uint8)
