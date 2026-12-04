"""Conditional matching completion and three sparse BP proposals for single-X surgery."""
from __future__ import annotations

from pathlib import Path
from scipy import sparse
from scipy.sparse import csc_matrix
from scipy.sparse import csr_matrix, vstack
from scipy.sparse.csgraph import connected_components, dijkstra
from time import perf_counter
import ctypes as C
import numpy as np
import pymatching
import scipy.sparse as sp
import subprocess



# Fast decoder

SPECS = ((1.0, 132222, ((7.5, (1.0, 0.65, 0.42, 0.23)), (7.4, (0.12, 0.07, 0.04)), (7.75, (0.025, 0.018, 0.018)))), (1.12, 2026, ((8.7, (0.9, 0.7, 0.5, 0.3)), (8.2, (0.16, 0.1, 0.06, 0.035)), (8.5, (0.021,) * 5))), (0.9, 6014, ((9.5, (1.0, 0.8, 0.65, 0.4)), (8.9, (0.2, 0.12, 0.08, 0.04, 0.03)), (9.0, (0.018,) * 7))))

class GuardedFront:

    def __init__(self, h, l, w, routing, calibration, scratch, policy, batch=256):
        self.batch = batch
        self.best_weights = w
        self.policy = policy
        self.complete = ForestCompletion(h, l, w, compile_forest(scratch))
        self.gap = ReadoutGap(self.complete)
        self.arms = []
        with np.load(routing, allow_pickle=False) as z:
            self.bins = sparse.csr_matrix(z['bin_weights'])
        with np.load(calibration, allow_pickle=False) as z:
            self.bin_mean, self.bin_sd = (z['mean'], z['sd'])
        if self.bins.shape != (h.shape[1], 18) or np.any(self.bin_sd <= 0):
            raise ValueError('Regional calibration does not match the X graph')
        for factor, order, plan in SPECS:
            weight = w.copy()
            weight[self.complete.is_graphlike] *= factor
            self.arms.append(SparseFront(h, l, weight, batch=batch, cap=20480, order_seed=order, plan=plan))
        self.arm_seconds = np.zeros((3, 2))
        self.completion_cache_hits = np.zeros(len(self.arms), dtype='i8')
        self.gap_seconds = 0.0
        self.gap_exact_regions = 0
        self.alternate_guard_deferred = 0
        self.alternate_guard_seconds = 0.0
        self.route_counts = np.zeros(5, dtype='i8')

    def alternate_readout_margins(self, words, chosen, best, fits, eligible, below, regions=None):
        """Find the weakest separation among distinct valid completed proposals."""
        minimum = np.full((len(best), self.bins.shape[1]), np.inf)
        for arm, proposal in enumerate(words):
            rows = np.flatnonzero(eligible & fits[:, arm] & (best != arm))
            if len(rows):
                distinct = (proposal[rows] != chosen[rows]).getnnz(axis=1) != 0
                rows = rows[distinct]
            if len(rows):
                active_regions = None if regions is None else regions[rows]
                _, gaps, _ = self.gap.margins(proposal[rows], below=below, eligible_regions=active_regions)
                if active_regions is not None:
                    gaps = np.where(active_regions, gaps, np.inf)
                minimum[rows] = np.minimum(minimum[rows], gaps)
        return minimum

    def decode(self, s, *, gap_limit=None, alternate_gap_limit=None):
        width = len(s)
        costs = []
        words = []
        prediction = []
        fits = []
        raw_fits = []
        completions = []
        for j, arm in enumerate(self.arms):
            tick = perf_counter()
            raw, raw_prediction, _, support = arm.decode(s, witnesses=True)
            self.arm_seconds[j, 0] += perf_counter() - tick
            tick = perf_counter()
            (fit, pred, word), hits = self.complete.complete_cached(support, s, completions)
            self.completion_cache_hits[j] += hits
            cost = word @ self.best_weights
            cost[~fit] = np.inf
            self.arm_seconds[j, 1] += perf_counter() - tick
            raw_agrees = raw & np.all(raw_prediction == pred, axis=1)
            costs.append(cost)
            words.append(word)
            fits.append(fit)
            prediction.append(pred)
            raw_fits.append(raw_agrees)
        ix = np.arange(width)
        costs = np.stack(costs, axis=1)
        fits = np.stack(fits, axis=1)
        predictions = np.stack(prediction, axis=1)
        raw = np.stack(raw_fits, axis=1)
        best = np.argmin(costs, axis=1)
        output = predictions[ix, best]
        agreement = fits & np.all(predictions == output[:, None, :], axis=2)
        consensus = (agreement.sum(axis=1) >= self.policy['votes']) & np.all(agreement == fits, axis=1)
        chosen = sparse.vstack(words, format='csr')[ix + best * width]
        score = ((chosen @ self.bins).toarray() - self.bin_mean) / self.bin_sd
        peak = score.max(axis=1)
        raw_votes = (raw & agreement).sum(axis=1)
        supported = raw_votes >= self.policy['exact_bp_votes']
        base = consensus & supported & (peak <= self.policy['peak_z'])
        tick = perf_counter()
        pass_gap = np.zeros(width, bool)
        scopes = 0
        minimum_gap = np.full(width, np.inf) if gap_limit is not None else None
        readout_gaps = np.full(score.shape, np.inf) if alternate_gap_limit is not None else None
        if np.any(base):
            cutoff = self.policy['readout_gap']
            below = max(cutoff, gap_limit) if gap_limit is not None else cutoff
            _, gaps, scopes = self.gap.margins(chosen[base], below=below)
            nearest = gaps.min(axis=1)
            pass_gap[base] = nearest >= cutoff
            if minimum_gap is not None:
                minimum_gap[base] = nearest
            if readout_gaps is not None:
                readout_gaps[base] = gaps
        self.gap_seconds += perf_counter() - tick
        self.gap_exact_regions += scopes
        guard_deferred = np.zeros(width, bool)
        alternate_cutoff = self.policy.get('alternate_readout_gap')
        if alternate_cutoff is not None:
            tick = perf_counter()
            dense_regions = score >= self.policy['alternate_region_z']
            weak = pass_gap & (raw_votes == 0) & np.any(dense_regions, axis=1)
            alternate = self.alternate_readout_margins(words, chosen, best, fits, weak, alternate_cutoff, dense_regions)
            close = alternate < alternate_cutoff
            review_rows = np.flatnonzero(close.any(axis=1))
            if len(review_rows):
                required_drop = self.policy['alternate_margin_drop']
                _, chosen_gaps, _ = self.gap.margins(chosen[review_rows], below=alternate_cutoff + required_drop, eligible_regions=close[review_rows])
                changed = chosen_gaps >= alternate[review_rows] + required_drop
                guard_deferred[review_rows] = np.any(close[review_rows] & changed, axis=1)
                pass_gap &= ~guard_deferred
            self.alternate_guard_deferred += int(guard_deferred.sum())
            self.alternate_guard_seconds += perf_counter() - tick
        self.route_counts += np.array([width, int(consensus.sum()), int((consensus & supported).sum()), int(base.sum()), int(pass_gap.sum())])
        if minimum_gap is not None:
            profile = dict(raw_votes=raw_votes, peak_z=peak, readout_gap=minimum_gap, guard_deferred=guard_deferred)
            if alternate_gap_limit is not None:
                take = pass_gap & (raw_votes == 0)
                alternates = self.alternate_readout_margins(words, chosen, best, fits, take, alternate_gap_limit)
                profile['alternate_gap'] = alternates.min(axis=1)
                in_region = np.where(score >= 2.0, alternates, np.inf)
                profile['regional_alternate_gap'] = in_region.min(axis=1)
                profile['regional_drop_alternate_gap'] = np.where(readout_gaps >= in_region + 5.0, in_region, np.inf).min(axis=1)
            return (pass_gap, output, profile)
        return (pass_gap, output)

    def stats(self):
        return dict(arm_seconds=self.arm_seconds.tolist(), gap_seconds=self.gap_seconds, completion_cache_hits=self.completion_cache_hits.tolist(), gap_exact_regions=self.gap_exact_regions, alternate_guard_deferred=self.alternate_guard_deferred, alternate_guard_seconds=self.alternate_guard_seconds, route_counts=dict(zip(('shots', 'consensus', 'exact_bp', 'regional', 'accepted'), self.route_counts.tolist())))


# Forest completion

def compile_forest(path):
    import sys
    target = Path(path) / 'libsingle18_forest.so'
    options = ['-dynamiclib'] if sys.platform == 'darwin' else ['-shared', '-fPIC']
    source = Path(__file__).with_name('forest.cpp')
    subprocess.run(['c++', '-O3', '-std=c++17', *options, str(source), '-o', str(target)], check=True)
    return target


# Matching completion

class MatchingCompletion:

    def __init__(self, h, logical, weights):
        import pymatching
        self.h = h
        self.logical = logical
        self.ht = h.T.tocsr()
        self.lt = logical.T.tocsr()
        csc = h.tocsc()
        deg = np.diff(csc.indptr)
        self.is_graphlike = deg <= 2
        assert np.all(deg > 0)
        self.edges = np.flatnonzero(self.is_graphlike)
        graph = csc[:, self.edges]
        c2 = np.flatnonzero(deg == 2)
        a = csc.indices[csc.indptr[c2]]
        b = csc.indices[csc.indptr[c2] + 1]
        n = h.shape[0]
        adjacency = sp.coo_matrix((np.ones(len(a), 'u1'), (a, b)), shape=(n, n))
        ncomponent, component = connected_components(adjacency, directed=False)
        c1 = np.flatnonzero(deg == 1)
        boundary = np.unique(component[csc.indices[csc.indptr[c1]]])
        active = ~np.isin(component, boundary)
        live = np.flatnonzero(active)
        parity = sp.csr_matrix((np.ones(len(live), 'u1'), (component[live], live)), shape=(ncomponent, n))
        self.quotient = parity[~np.isin(np.arange(ncomponent), boundary)]
        self.components = component
        self.boundaries = boundary
        self.matcher = pymatching.Matching.from_check_matrix(graph, weights=weights[self.edges])
        self.weights = weights

    def complete(self, raw, syndrome):
        matrix = raw.copy()
        matrix.data[self.is_graphlike[matrix.indices]] = 0
        matrix.eliminate_zeros()
        residual = syndrome ^ (matrix @ self.ht).toarray() & 1
        feasible = ~np.any((self.quotient @ residual.T).T & 1, axis=1)
        selected = np.flatnonzero(feasible)
        count, n = raw.shape
        if not len(selected):
            return (feasible, np.zeros((count, (self.logical.shape[0] + 7) // 8), 'u1'), matrix)
        integer_bits = np.packbits(residual[feasible], axis=1, bitorder='little')
        matches = self.matcher.decode_batch(integer_bits, bit_packed_shots=True, bit_packed_predictions=True)
        matches = np.unpackbits(matches, axis=1, count=len(self.edges), bitorder='little')
        if matches.shape[1] != len(self.edges):
            raise ValueError('Matching did not return physical columns')
        i, j = np.nonzero(matches)
        words = matrix + sp.csr_matrix((np.ones(len(i), 'u1'), (selected[i], self.edges[j])), shape=(count, n))
        words.sort_indices()
        result = words[feasible]
        if not np.array_equal((result @ self.ht).toarray() & 1, syndrome[feasible]):
            raise ValueError('Matching completion does not match original H')
        word = np.packbits((words @ self.lt).toarray() & 1, axis=1, bitorder='little')
        return (feasible, word, words)


# Forest completion

class ForestCompletion(MatchingCompletion):

    def __init__(self, h, l, weights, library):
        super().__init__(h, l, weights)
        csc = h.tocsc()
        pointer = csc.indptr
        check_0 = csc.indices[pointer[self.edges]]
        anchored = np.isin(self.components, self.boundaries)
        self.readout_rows = np.flatnonzero(anchored)
        self.readout_edges = self.edges[anchored[check_0]]
        self.matcher = pymatching.Matching.from_check_matrix(csc[self.readout_rows][:, self.readout_edges], weights=weights[self.readout_edges])
        adj = [[] for _ in range(h.shape[0])]
        graph_edges = self.edges[~anchored[check_0]]
        for e in graph_edges:
            a, b = csc.indices[pointer[e]:pointer[e + 1]]
            adj[a].append((b, int(e)))
            adj[b].append((a, int(e)))
        visited = set()
        roots = []
        directed = []
        for first in np.flatnonzero(~anchored):
            if first in visited:
                continue
            roots.append(first)
            queue = [(first, -1, -1)]
            for node, parent, edge in queue:
                if node in visited:
                    raise ValueError('Expected acyclic graphlike components')
                visited.add(node)
                queue.extend(((n, node, e) for n, e in adj[node] if n != parent))
            directed.extend(reversed(queue[1:]))
        if len(roots) != self.quotient.shape[0] or len(directed) != len(graph_edges):
            raise ValueError('Forest topology does not match quotient')
        self.child, self.parent, self.tree_edges = np.ascontiguousarray(np.asarray(directed, 'i4').T)
        self.roots = np.asarray(roots, 'i4')
        self.lib = C.CDLL(str(Path(library).resolve()))
        self.solve = self.lib.complete_forest
        self.solve.argtypes = [C.c_int] * 5 + [C.c_void_p] * 7
        self.solve.restype = None
        self.subtract = self.lib.partial_residual
        self.subtract.argtypes = [C.c_int] * 2 + [C.c_void_p] * 7
        self.subtract.restype = None
        self.assemble = self.lib.assemble_matching
        self.assemble.argtypes = [C.c_int] * 5 + [C.c_void_p] * 16
        self.assemble.restype = None
        self.h_ptr, self.h_rows = map(lambda a: np.ascontiguousarray(a, 'i4'), (csc.indptr, csc.indices))
        self.mask = self.is_graphlike.astype('u1')
        logical = l.tocsc()
        if l.shape[0] != 72:
            raise ValueError('Expected all 72 logical observables')
        self.logical_packed = np.zeros((l.shape[1], 9), 'u1')
        cols = np.repeat(np.arange(l.shape[1], dtype='i4'), np.diff(logical.indptr))
        np.bitwise_or.at(self.logical_packed, (cols, logical.indices // 8), (1 << logical.indices % 8).astype('u1'))
        self.tree_edges = np.ascontiguousarray(self.tree_edges, 'i4')
        self.readout_edges = np.ascontiguousarray(self.readout_edges, 'i4')

    def complete_cached(self, raw, syndrome, earlier):
        """Reuse exact completion for identical higher-degree support on the same shot."""
        high = raw.copy()
        high.data[self.is_graphlike[high.indices]] = 0
        high.eliminate_zeros()
        if not earlier:
            result = self.complete(high, syndrome)
            earlier.append((high, result))
            return (result, 0)
        remaining = np.ones(raw.shape[0], bool)
        blocks = []
        positions = []
        fit = np.empty(raw.shape[0], bool)
        prediction = np.empty((raw.shape[0], 9), np.uint8)
        for support, previous in earlier:
            rows = np.flatnonzero(remaining & ((high - support).getnnz(axis=1) == 0))
            if len(rows) == raw.shape[0]:
                return (previous, len(rows))
            if len(rows):
                previous_fit, previous_prediction, previous_word = previous
                fit[rows] = previous_fit[rows]
                prediction[rows] = previous_prediction[rows]
                blocks.append(previous_word[rows])
                positions.append(rows)
                remaining[rows] = False
        misses = np.flatnonzero(remaining)
        if len(misses):
            current_fit, current_prediction, word = self.complete(high[misses], syndrome[misses])
            fit[misses] = current_fit
            prediction[misses] = current_prediction
            blocks.append(word)
            positions.append(misses)
        word = vstack(blocks, format='csr')[np.argsort(np.concatenate(positions))]
        result = (fit, prediction, word)
        earlier.append((high, result))
        return (result, int(raw.shape[0] - len(misses)))

    def complete(self, raw, syndrome):
        syndrome = np.ascontiguousarray(syndrome, 'u1')
        residual = np.empty_like(syndrome)
        if raw.dtype != np.uint8 or raw.indptr.dtype != np.int32 or raw.indices.dtype != np.int32:
            raise ValueError('Expected binary supports with 32-bit sparse indices')
        if np.any(raw.data != 1):
            raise ValueError('Sparse word contains a nonbinary entry')
        batch = len(syndrome)
        m = self.h.shape[0]
        args = (raw.indptr, raw.indices, self.mask, self.h_ptr, self.h_rows, syndrome, residual)
        self.subtract(batch, m, *(a.ctypes.data for a in args))
        fit = np.zeros(batch, 'u1')
        work = np.empty(m, 'u1')
        pack = np.empty((batch, (len(self.tree_edges) + 7) // 8), 'u1')
        args = (self.child, self.parent, self.roots, residual, work, fit, pack)
        self.solve(batch, syndrome.shape[1], pack.shape[1], len(self.child), len(self.roots), *(a.ctypes.data for a in args))
        rows = np.flatnonzero(fit).astype('i4')
        pred = np.zeros((batch, 9), 'u1')
        matrix = csr_matrix(raw.shape, dtype='u1')
        if len(rows):
            s = np.packbits(residual[rows][:, self.readout_rows], axis=1, bitorder='little')
            compact = self.matcher.decode_batch(s, bit_packed_shots=True, bit_packed_predictions=True)
            cap = 1024
            support = np.empty((len(rows), cap), 'i4')
            lengths = np.empty(len(rows), 'i4')
            args = (rows, raw.indptr, raw.indices, self.mask, self.h_ptr, self.h_rows, self.logical_packed, self.tree_edges, self.readout_edges, pack, compact, syndrome, support, lengths, pred, work)
            self.assemble(len(rows), m, len(self.tree_edges), len(self.readout_edges), cap, *(a.ctypes.data for a in args))
            if np.any(lengths < -1):
                raise ValueError('Forest completion did not match original H')
            fit[rows[lengths < 0]] = 0
            ind = support[np.arange(cap) < lengths[:, None]]
            size = np.zeros(batch, 'i4')
            size[rows] = np.maximum(lengths, 0)
            ptr = np.r_[0, np.cumsum(size, dtype='i4')]
            matrix = csr_matrix((np.ones(len(ind), 'u1'), ind, ptr), shape=raw.shape)
        return (fit.astype(bool), pred, matrix)


# Sparse front

HERE = Path(__file__).resolve().parent

PLAN = ((6.25, (1.0, 0.6, 0.6)), (6.8, (0.16, 0.16, 0.16)), (7.5, (0.035, 0.035, 0.035)))

class SparseFront:

    def __init__(self, h, logical, weights, batch=256, cap=16384, order_seed=567, plan=PLAN):
        import cupy as cp
        self.cp = cp
        self.h = h.tocsc()
        self.logical = logical
        self.m, self.n = h.shape
        self.batch, self.cap, self.plan = (batch, cap, plan)
        if self.m >= 65536 or cap >= 65536:
            raise ValueError('Check and active-slot indices must fit in 16 bits')
        degrees = np.diff(self.h.indptr)
        if not np.all(degrees > 0):
            raise ValueError('Active column admission requires nonempty detector support')
        order = np.argsort(degrees, kind='stable').astype('i4')
        blocks = [order[i:i + 32] for i in range(0, self.n, 32)]
        strides = np.asarray([32 * degrees[vs].max() for vs in blocks], 'i4')
        offsets = np.r_[0, np.cumsum(strides, dtype='i4')].astype('i4')
        layout = np.zeros(offsets[-1], 'u2')
        for i, vs in enumerate(blocks):
            tile = layout[offsets[i]:offsets[i + 1]].reshape(-1, 32)
            for j, v in enumerate(vs):
                tile[:degrees[v], j] = self.h.indices[self.h.indptr[v]:self.h.indptr[v + 1]]

        def kernels(file, names):
            module = cp.RawModule(code=(HERE / file).read_text(), options=('--std=c++11',))
            return [module.get_function(name) for name in names]
        self.select, self.witness, self.integrate = kernels('sparse.cu', ('select_columns', 'witness', 'integrate'))
        self.expand, self.degree, self.insert, self.move, self.check = kernels('incremental.cu', ('expand', 'new_degree', 'insert', 'move_rows', 'increment_checks'))
        self.layout, self.offsets, self.order, self.deg = map(cp.asarray, (layout, offsets, order, degrees.astype('u1')))
        self.ptr, self.idx, self.rptr, self.ridx = map(cp.asarray, (self.h.indptr, self.h.indices.astype('u2'), h.indptr, h.indices))
        self.weights = cp.asarray(weights.astype('f'))
        self.minimum_check = (max((x[0] for x in plan)) - weights) / degrees
        field = -np.log(np.tanh(weights * 0.5))
        self.initial_field = cp.asarray((h @ field).astype('f'))
        self.init_strength = cp.asarray((2 * np.arctanh(np.exp(-self.initial_field.get()))).astype('f'))
        self.iphi = cp.asarray(np.rint(field * 1048576).astype('i4'))
        self.sequence = cp.asarray(np.random.default_rng(order_seed).permutation(self.m).astype('i4'))
        self.groups = tuple(((j * self.m // 6, (j + 1) * self.m // 6 - j * self.m // 6) for j in range(6)))

        def phi(value):
            return -np.log(np.tanh(np.maximum(value, 1e-05) * 0.5))
        self.qtable = cp.asarray(phi(np.arange(4097, dtype=float) / 256).astype('f'))
        raw = (np.arange(19 * 128 + 1, dtype='u4') + (127 - 14 << 7) << 16) + 32768
        self.table = cp.asarray(phi(raw.view('f').astype(float)).astype('f'))
        self.zero_logical_lanes = cp.zeros(self.n, '<u8')
        self.pool = cp.empty((batch, cap), 'i4')

    def decode(self, syndrome, witnesses=False):
        cp = self.cp
        u = np.int32
        n, m, cap = (self.n, self.m, self.cap)
        B = len(syndrome)
        if B > self.batch:
            raise ValueError('Batch exceeds Decoder capacity')
        syn = cp.asarray(syndrome, dtype='u1', order='C')
        present = cp.zeros((B, n), 'u1')
        count = cp.zeros(B, 'i4')
        done = cp.zeros(B, 'u1')
        signed = (1.0 - 2.0 * syn.astype('f')) * self.init_strength
        pool = self.pool[:B]
        post = cp.zeros((B, cap), 'i4')
        delta = cp.zeros_like(post)
        used = cp.zeros((B, m), 'i4')
        covered = cp.zeros_like(used)
        pitch = 0
        room = ptr = slots = msg = None
        trace = []
        for step, (cut, dust) in enumerate(self.plan):
            old = count.copy()
            if step == 0:
                self.select(((n + 255) // 256, B), (256,), (self.layout, self.offsets, self.order, self.deg, self.weights, signed, done, u(m), u(n), np.float32(cut), present, count, pool, u(cap)))
            else:
                floor = float(self.minimum_check.max()) + 0.003
                self.expand(((m * 32 + 255) // 256, B), (256,), (self.rptr, self.ridx, self.ptr, self.idx, self.weights, signed, u(m), u(n), np.float32(floor), np.float32(cut), present, count, pool, u(cap)))
            width, added = cp.asnumpy(cp.stack((cp.minimum(count, cap).max(), (cp.minimum(count, cap) - cp.minimum(old, cap)).max()))).astype(int)
            trace.append((int(width), int(added)))
            grid = ((max(1, added) * 8 + 255) // 256, B)
            need = cp.zeros_like(used)
            self.degree(grid, (256,), (self.ptr, self.idx, pool, count, old, u(cap), u(m), need))
            if room is None or bool(cp.any(used + need > room).get()):
                grown = ((used + need + 15) // 8 + 1) * 8
                newptr = cp.empty((B, m + 1), 'i4')
                newptr[:, 0] = 0
                cp.cumsum(grown, axis=1, dtype='i4', out=newptr[:, 1:])
                pitch_next = int(newptr[:, -1].max().get())
                newslots = cp.empty((B, pitch_next), 'u2')
                newmsg = cp.empty((B, pitch_next), 'i2')
                if room is not None:
                    self.move(((m * 8 + 255) // 256, B), (256,), (ptr, u(pitch), used, slots, msg, newptr, u(pitch_next), u(m), newslots, newmsg))
                room, ptr, pitch, slots, msg = (grown, newptr, pitch_next, newslots, newmsg)
            self.insert(grid, (256,), (self.ptr, self.idx, pool, count, old, self.weights, self.iphi, u(m), u(cap), ptr, used, u(pitch), slots, msg, post, covered))
            for it, noise in enumerate(dust):
                alpha = (0.69, 0.84, 0.96)[min(2, it)] if step == 0 else 0.97
                for begin, size in self.groups:
                    self.check(((size * 8 + 255) // 256, B), (256,), (self.sequence, u(begin), u(size), syn, ptr, used, slots, u(pitch), covered, self.initial_field, u(m), u(cap), msg, post, delta, np.float32(alpha), np.float32(noise), np.float32(0.15), signed, self.qtable, self.table))
                    self.integrate(((post.size + 255) // 256,), (256,), (post, delta, u(post.size)))
        bits = cp.ascontiguousarray((post < 0).astype('u1'))
        residual = syn.astype('i4')
        dummy = cp.zeros(B, '<u8')
        cost = cp.zeros(B, 'u4')
        self.witness(((max(1, width) + 255) // 256, B), (256,), (self.ptr, self.idx, self.zero_logical_lanes, self.weights, pool, count, done, bits, u(cap), u(m), residual, dummy, cost))
        good = (count <= cap) & ~cp.any(residual != 0, axis=1)
        admitted = count <= cap if witnesses else good
        rr, ss = cp.nonzero((bits[:, :width] != 0) & admitted[:, None])
        columns = pool[rr, ss].get().astype('i4')
        rows = rr.get().astype('i4')
        accepted = good.get()
        word = csr_matrix((np.ones(len(columns), 'u1'), (rows, columns)), shape=(B, n))
        word.sort_indices()
        syndrome_check = (word[accepted] @ self.h.T).toarray() & 1
        if not np.array_equal(syndrome_check, syndrome[accepted]):
            raise ValueError('Original-H witness verification failed')
        observables = np.packbits((word @ self.logical.T).toarray() & 1, axis=1, bitorder='little')
        return (accepted, observables, trace, word if witnesses else None)


# Readout gap

class ReadoutGap:

    def __init__(self, completion):
        self.completion = completion
        h = completion.h.tocsc()
        l = completion.logical.tocsc()
        w = completion.weights
        n = h.shape[1]
        m = h.shape[0]
        self.models = {}
        pieces = []
        region_ids = []
        counts = np.diff(h.indptr)
        for component in completion.boundaries:
            nodes = np.flatnonzero(completion.components == component)
            edges = completion.edges[completion.components[h.indices[h.indptr[completion.edges]]] == component]
            nonzero = edges[np.diff(l.indptr)[edges] != 0]
            if len(nonzero) != 4 or np.any(np.diff(l.indptr)[nonzero] != 1):
                raise ValueError('Expected four graphlike edges carrying one logical bit')
            bits = np.unique(l.indices[l.indptr[nonzero]])
            if len(bits) != 1:
                raise ValueError('Readout graphlike component couples two logical bits')
            region = int(bits[0])
            lookup = np.full(m, -1, dtype='i4')
            lookup[nodes] = np.arange(len(nodes))
            a = lookup[h.indices[h.indptr[edges]]]
            b = np.full(len(edges), len(nodes), dtype='i4')
            pairs = counts[edges] == 2
            b[pairs] = lookup[h.indices[h.indptr[edges[pairs]] + 1]]
            flags = np.isin(edges, nonzero).astype('i4')
            size = len(nodes) + 1
            src = np.r_[2 * a, 2 * a + 1]
            dst = np.r_[2 * b + flags, 2 * b + (1 ^ flags)]
            lift = sparse.coo_matrix((np.tile(w[edges], 2), (src, dst)), shape=(2 * size, 2 * size))
            distance = dijkstra(lift, directed=False, indices=np.arange(0, 2 * size, 2))
            shortest = float(distance[np.arange(size), np.arange(1, 2 * size, 2)].min())
            local = h[nodes][:, edges[flags == 0]].tocsc()
            adjacency = sparse.coo_matrix((np.ones(np.count_nonzero(flags == 0)), (a[flags == 0], b[flags == 0])), shape=(size, size))
            if connected_components(adjacency, directed=False, return_labels=False) != 1:
                raise ValueError('Conditional graph does not span detector residuals')
            patterns = (np.arange(16)[:, None] >> np.arange(4) & 1).astype('u1')
            parity = patterns.sum(axis=1) & 1
            packed = np.packbits(patterns @ h[nodes][:, nonzero].T & 1, axis=1, bitorder='little')
            model = pymatching.Matching.from_check_matrix(local, weights=w[edges[flags == 0]])
            ht = h[nodes][:, edges].T.tocsr()
            lt = l[region, edges].T.tocsr()
            self.models[region] = (edges, ht, lt, shortest, model, packed, patterns @ w[nonzero], parity)
            pieces.extend(edges.tolist())
            region_ids.extend([region] * len(edges))
        self.edges_by_region = sparse.csr_matrix((w[pieces], (pieces, region_ids)), shape=(n, len(self.models)))
        self.distances = np.asarray([self.models[j][3] for j in range(len(self.models))])
        if not np.array_equal(np.flatnonzero(np.diff(l[:, completion.edges].tocsr().indptr)), np.arange(18)):
            raise ValueError('Expected graphlike logical effects only on requested surgery bits')

    def bounds(self, words):
        cost = (words @ self.edges_by_region).toarray()
        return (self.distances - 2 * cost, cost)

    def competing_support(self, anchor, region):
        """Keep the nonregional support and match the opposite graphlike class."""
        edges, ht, lt, _, matcher, patterns, charges, parity = self.models[region]
        selected = np.isin(edges, anchor, assume_unique=True).astype('u1')
        syndrome = np.asarray(selected @ ht).ravel() & 1
        incumbent = int(np.asarray(selected @ lt).ravel()[0]) & 1
        choices = np.flatnonzero(parity != incumbent)
        targets = np.packbits(syndrome, bitorder='little')[None, :] ^ patterns[choices]
        words, costs = matcher.decode_batch(targets, return_weights=True, bit_packed_shots=True, bit_packed_predictions=True)
        winner = int(np.argmin(costs + charges[choices]))
        readout = lt.getnnz(axis=1) != 0
        ordinary = edges[~readout]
        matched = np.unpackbits(words[winner], count=len(ordinary), bitorder='little').astype(bool)
        toggled = int(choices[winner]) >> np.arange(np.count_nonzero(readout)) & 1
        outside = np.setdiff1d(anchor, edges, assume_unique=True)
        return np.sort(np.r_[outside, ordinary[matched], edges[readout][toggled != 0]])

    def margins(self, words, below=40.0, *, eligible_regions=None):
        lower, cost = self.bounds(words)
        out = lower.copy()
        exact_count = 0
        for region, (edges, ht, lt, _, matcher, patterns, charges, parity) in self.models.items():
            check = lower[:, region] < below
            if eligible_regions is not None:
                check &= eligible_regions[:, region]
            ids = np.flatnonzero(check)
            if not len(ids):
                continue
            sub = words[ids][:, edges]
            local = (sub @ ht).toarray() & 1
            bits = (sub @ lt).toarray().ravel() & 1
            choices = np.stack([np.flatnonzero(parity != a) for a in (0, 1)])[bits]
            options = np.packbits(local, axis=1, bitorder='little')[:, None, :] ^ patterns[choices]
            _, sums = matcher.decode_batch(options.reshape(-1, options.shape[-1]), return_weights=True, bit_packed_shots=True, bit_packed_predictions=True)
            rival = np.min(sums.reshape(-1, 8) + charges[choices], axis=1)
            out[ids, region] = rival - cost[ids, region]
            if np.any(out[ids, region] < lower[ids, region] - 0.002):
                raise ValueError('Conditional-cost bound violated')
            exact_count += len(ids)
        return (lower, out, exact_count)


# Front probe

def graph(path):
    with np.load(path, allow_pickle=False) as z:
        matrices = [csc_matrix((z[k + '_data'], z[k + '_indices'], z[k + '_indptr']), shape=z[k + '_shape']).tocsr() for k in ('h', 'l')]
        p = z['probabilities']
    return (*matrices, np.log((1 - p) / p))


def column_words(matrix):
    matrix=matrix.tocsc()
    return [sum(1<<int(r) for r in matrix.indices[matrix.indptr[j]:matrix.indptr[j+1]])
            for j in range(matrix.shape[1])]

def vector_word(vector):
    return int.from_bytes(np.packbits(np.asarray(vector,dtype=np.uint8),bitorder='little').tobytes(),'little')

def repair(words, residual, reliability, *, early_stop=True, record_order=False):
    """Return repair-column IDs and elimination statistics; no truth inputs."""
    reliability=np.asarray(reliability)
    if not np.isfinite(reliability).all():raise ValueError('Nonfinite BP reliability')
    if np.any(reliability<0):raise ValueError('Reliability must be abs(posterior)')
    target=vector_word(residual);original_target=target
    coefficients=0;basis={};basis_columns=[];examined=0;ordered_columns=[]
    if not target and early_stop:return np.empty(0,np.int64),dict(columns_examined=0,basis_size=0)
    for raw in np.argsort(reliability,kind='stable'):
        col=int(raw);examined+=1;value=words[col];expression=0
        if record_order:ordered_columns.append(col)
        while value:
            pivot=value.bit_length()-1
            old=basis.get(pivot)
            if old is None:
                expression ^= 1<<len(basis_columns)
                basis[pivot]=(value,expression);basis_columns.append(col)
                break
            value ^= old[0];expression ^= old[1]
        while target:
            item=basis.get(target.bit_length()-1)
            if item is None:break
            target ^= item[0];coefficients ^= item[1]
        if not target and early_stop:break
    if target:raise ValueError('Residual syndrome outside matrix image')
    selected=[];replayed=0
    while coefficients:
        k=(coefficients&-coefficients).bit_length()-1;coefficients &= coefficients-1
        col=basis_columns[k];selected.append(col);replayed ^= words[col]
    assert replayed==original_target
    diagnostic=dict(columns_examined=examined,basis_size=len(basis_columns))
    if record_order:diagnostic['ordered_columns']=ordered_columns
    return np.asarray(sorted(selected),np.int64),diagnostic


def bp_repair(model,syndromes):
    """Return the BP decisions and OSD witnesses for the shots needing further review."""
    import cupy as cp
    import cupyx.scipy.sparse as cusp
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init.flooding_bp import FloodingBP
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_X_init.decoder import load_sparse
    h,l,p=load_sparse(model/'graph.npz')
    hg=cusp.csr_matrix(h.astype(np.float32))
    lg=cusp.csr_matrix(l.astype(np.float32))
    llr=np.log((1-p)/p)
    resolved=np.zeros(len(syndromes),bool)
    frames=np.zeros((len(syndromes),l.shape[0]),np.uint8)
    engines=[]
    def view(iters,layers,tau,capacity):
        engine=FloodingBP(h,llr.astype(np.float32),schedule='layered',n_iters=iters,
            alpha_schedule='ramp',alpha_max=.99,alpha_tau=tau,K=layers,algorithm='hybrid',hybrid_sp_iters=10,
            fast_var_resync=True,wide_resync_indices=True,var_nwy=4,n_legs=1,dc_pad=int(np.diff(h.indptr).max()),dv_pad=int(np.diff(h.tocsc().indptr).max()),verbose=False)
        engines.append(engine)
        return engine._get_or_build_graph(capacity)
    def solve(bundle,syndrome):
        n=len(syndrome)
        bundle.synd.fill(0)
        bundle.synd[:,:n]=cp.asarray(syndrome.T)
        bundle.graph.launch()
        hard=bundle.correction[:,:n].astype(cp.float32)
        residual=((hg@hard).astype(cp.uint8)&1).T ^ cp.asarray(syndrome)
        accept=(cp.all(residual==0,axis=1)&(bundle.residual[:n]==0)).get()
        return accept,((lg@hard).astype(cp.uint8)&1).T.get(),residual
    head=view(10,256,4.,2048)
    deep=None
    words=None
    witness={}
    for start in range(0,len(syndromes),2048):
        s=syndromes[start:start+2048]
        ok,pred,_=solve(head,s)
        resolved[start:start+len(s)]=ok
        frames[start:start+len(s)]=pred
        deferred=np.flatnonzero(~ok)
        for lo in range(0,len(deferred),128):
            ids=deferred[lo:lo+128]+start
            if deep is None:deep=view(40,128,8.,128)
            ok,pred,residual=solve(deep,syndromes[ids])
            frames[ids],resolved[ids]=pred,ok
            for j in np.flatnonzero(~ok):
                if words is None:words=column_words(h)
                post=deep.posterior[:h.shape[1],j].get()
                flips,stat=repair(words,residual[j].get(),np.abs(post),record_order=True)
                physical=np.setxor1d(np.flatnonzero(post<0),flips,assume_unique=True).astype(np.int32)
                witness[int(ids[j])]=(physical,len(flips),post,residual[j].get())
    if not witness:return frames,resolved,None
    ids=np.array(sorted(witness))
    ptr=np.cumsum([0]+[len(witness[i][0]) for i in ids],dtype=np.int64)
    col=np.concatenate([witness[i][0] for i in ids])
    corrections=sp.csr_matrix((np.ones(len(col),np.uint8),col,ptr),shape=(len(ids),h.shape[1]))
    if not np.array_equal((corrections@h.T).toarray()&1,syndromes[ids]):
        raise ValueError('OSD correction failed the physical parity checks')
    osd=dict(syndrome=syndromes[ids],osd_prediction=(corrections@l.T).toarray()&1,
             posterior=np.stack([witness[i][2] for i in ids]),residual=np.stack([witness[i][3] for i in ids]),
             global_R=np.array([witness[i][1] for i in ids],np.int16),original_cost=corrections@llr,
             correction_indices=corrections.indices,correction_indptr=corrections.indptr,correction_shape=corrections.shape)
    return frames,resolved,(ids,osd)


def predict(model, records, first_shot=0):
    from tempfile import TemporaryDirectory
    h,l,weights=graph(model/'graph.npz')
    rows=np.load(model/'projection.npy',allow_pickle=False)
    frame=np.zeros((len(records),l.shape[0]),np.uint8)
    good=np.zeros(len(records),bool)
    with TemporaryDirectory() as work:
        front=GuardedFront(h,l,weights,model/'routing.npz',model/'calibration.npz',work,dict(votes=2,exact_bp_votes=0,peak_z=4.,readout_gap=52.,alternate_readout_gap=54.,alternate_region_z=2.,alternate_margin_drop=5.))
        for lo in range(0,len(records),256):
            bits=np.ascontiguousarray(records[lo:lo+256,rows],dtype=np.uint8)
            ok,packed=front.decode(bits)
            good[lo:lo+len(bits)]=ok
            frame[lo:lo+len(bits)]=np.unpackbits(packed,axis=1,count=l.shape[0],bitorder='little')
    deferred=np.flatnonzero(~good)
    if len(deferred):
        import gc
        import cupy as cp
        del front
        gc.collect()
        cp.get_default_memory_pool().free_all_blocks()
        selected=np.ascontiguousarray(records[np.ix_(deferred,rows)],dtype=np.uint8)
        proposals,ok,osd=bp_repair(model,selected)
        frame[deferred],good[deferred]=proposals,ok
        if osd is not None:
            import sys
            from decoders.path_graph_single_X_UQ_306_54_18_X_init.regional import review
            positions,packet=osd
            ids=deferred[positions]
            frame[ids]=review(first_shot+ids,packet)
            good[ids]=True
    return frame,good
