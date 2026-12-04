"""Different-sector XX surgery, Z basis."""
from __future__ import annotations

from collections import deque
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import multiprocessing
import sys
from functools import lru_cache
from functools import reduce
from pathlib import Path
from scipy import sparse
from decoders.shared.parity_ip import solve_parity_ip
from scipy.sparse import csc_matrix
import ctypes
import hashlib, subprocess, tempfile
import operator
import cupy as cp
import json
from circuit_io import pack_detector_columns
import numpy as np
import scipy.sparse as sp
import time



# Column review

class ColumnReview:

    def __init__(self, basis, graph, meter, middle):
        self.model = Deep(basis, graph, meter, batch=32)
        self.middle = middle
        self.batch = self.model.batch

    def review(self, s, initial):
        d = self.model
        B, m = s.shape
        n = d.n
        u = np.int32
        syn = cp.asarray(s, dtype='u1', order='C')
        cnt = cp.full(B, n, 'i')
        zero = cp.zeros(B, 'i')
        done = cp.zeros(B, 'u1')
        a = cp.empty((B, m), 'i')
        delta = cp.empty_like(a)
        tiles = (n * 8 + 255) // 256
        sets = []
        members = []
        self.alternatives = {}
        for j, (factor, damp, noise, jitter) in enumerate(((1.0, 0.22, 0.00012, 0.0), (2.4, 0.38, 0.00015, 0.08))):
            weight = d.base_weights.copy()
            if d.meter is not None:
                weight[d.meter] *= factor
            weight *= np.random.default_rng(41 + j).uniform(1 - jitter, 1 + jitter, n).astype('f')
            prior = cp.asarray(weight)
            a.fill(0)
            delta.fill(0)
            d.init((tiles, B), (256,), (d.ptr, d.idx, prior, d.pool, cnt, done, u(n), u(m), a, d.cavity, zero))
            src = []
            for it in range(1, 19):
                for i in range(4):
                    d.step((tiles, B), (256,), (d.ptr, d.idx, prior, d.pool, cnt, done, syn, u(n), u(m), a, delta, d.cavity, np.float32(0.98 * (1.0 - np.exp(-it / 2))), np.float32(noise), d.word, d.belief, u((i + j) % 4), u(4), np.float32(damp)))
                    d.integrate(((B * m + 255) // 256,), (256,), (a, delta, u(B * m)))
                if it in (7, 18):
                    width = 1050
                    post = d.belief[:B]
                    sub = cp.argpartition(post, width - 1, axis=1)[:, :width]
                    value = cp.take_along_axis(post, sub, axis=1)
                    src.append(cp.take_along_axis(sub, cp.argsort(value, axis=1), axis=1).astype('i').get())
            members.append(self.middle.word(s, np.stack(src, axis=1)))
            sets.extend(src)
        init = np.full((B, width), -1, 'i')
        for i, w in enumerate(initial):
            if w is not None:
                init[i, :len(w)] = w
        union = self.middle.word(s, np.stack(sets + [init], axis=1))
        opts = [initial] + members + [union]
        best = []
        votes = []
        con = []
        for i in range(B):
            words = [k[i] for k in opts if k[i] is not None]
            if not words:
                best.append(None)
                votes.append(0)
                con.append(True)
                continue
            w = min(words, key=lambda c: d.base_weights[c].sum())
            best.append(w)

            def obs(c):
                return int(np.bitwise_xor.reduce(d.completion.masks[c], initial=np.uint64(0)))
            v = obs(w)
            votes.append(sum((x[i] is not None and obs(x[i]) == v for x in members)))
            con.append(any((obs(c) != v for c in words)))
            if con[-1]:
                self.alternatives[i] = words
        p, c, z, met = self.middle.assess(s, best)
        return (best, p, c, z, met, np.array(votes), np.array(con))


# Recovery

def extend(solver, s, order, rank, existing):
    h = solver.h
    weights = solver.w
    offers = list(existing)
    for candidate in offers:
        if not np.array_equal(np.asarray(h[:, candidate].sum(axis=1)).ravel().astype('u1') & 1, s):
            raise ValueError('Invalid earlier physical witness')
    if offers:
        best = min(offers, key=lambda w: weights[w].sum())
        cols = np.unique(np.concatenate(offers))
        if len(offers) > 1:
            fit = solver.attempt(s, cols[np.argsort(rank[cols], kind='stable')], limit=18)
            if fit is not None and weights[fit[0]].sum() < weights[best].sum():
                best = fit[0]
        return best
    for k in (3072, 4608, 7000, 10000):
        subset = order[:min(k, len(order))]
        ans = solver.attempt(s, subset, limit=14)
        if ans is not None:
            best = ans[0]
            if len(best) < 230:
                return best
            offers.append(best)
        if k >= len(order):
            break
    rows = h.tocsr()
    base = order[:min(5200, len(order))]
    occupied = np.bincount(h[:, base].indices, minlength=h.shape[0])
    missing = np.flatnonzero((s != 0) & (occupied == 0))
    if len(missing):
        added = np.unique(np.concatenate([rows.indices[rows.indptr[r]:rows.indptr[r + 1]] for r in missing]))
        likelihood = weights[added] + np.asarray(h[:, added].T @ (1.0 - 2.0 * s)).ravel()
        subset = np.r_[base, np.setdiff1d(added[np.argsort(likelihood)], base, assume_unique=False)].astype('i')
        ans = solver.attempt(s, subset, limit=14)
        if ans is not None:
            offers.append(ans[0])
    return min(offers, key=lambda w: weights[w].sum()) if offers else None


# Cascade

class Middle:

    def __init__(self, root, graph, meter, cap=96):
        self.root = root
        self.meter = meter
        self.cap = cap
        self.basis = root.basis
        self.views = [root.h.tocsr()]
        if self.basis == 'X':
            with np.load(graph.parent.parent / 'detector_xor_temporal_graph/sparse_matrices.npz') as z:
                self.views.append(engine_sparse(z, 'h').tocsr())
                self.transform = engine_sparse(z, 'row_transform').tocsr()
        else:
            with np.load(graph.with_name('independent_rows.npz')) as z:
                self.transform = z['degree_rows']
            self.views.append(root.h[self.transform].tocsr())
        self.bundles = {}
        self.lib = library('affine.cpp', 'listfit.cpp')
        I = ctypes.c_int
        P = ctypes.c_void_p
        self.lib.fit_batch.argtypes = [I, I, P, P, P, I, P, I, I, P, P, P, P, I]

    def word(self, s, ids):
        root = self.root
        B = len(s)
        ranked = np.ascontiguousarray(ids, 'i')
        out = np.zeros((B, 512), 'i')
        length = np.full(B, -1, 'i')
        mode = np.zeros(B, 'i')
        p = lambda a: a.ctypes.data
        self.lib.fit_batch(root.m, root.n, p(root.h.indptr), p(root.h.indices), p(root.base_weights), B, p(s), ranked.shape[1], ranked.shape[2], p(ranked), p(out), p(length), p(mode), 10)
        return [out[i, :k].copy() if k >= 0 else None for i, k in enumerate(length)]

    def assess(self, s, ws):
        root = self.root
        B = len(s)
        packed = np.zeros((B, 512), 'i')
        length = np.full(B, -1, 'i')
        for i, w in enumerate(ws):
            if w is not None:
                length[i] = len(w)
                packed[i, :len(w)] = w
        pred = np.zeros(B, '<u8')
        weight = np.zeros(B, 'f')
        z = np.zeros(B, 'f')
        met = np.zeros(B, 'i')
        valid = np.zeros(B, 'i')
        arrays = [s, length, packed, root.h.indptr, root.h.indices, root.base_weights, root.logical_host, *root.routes, pred, weight, z, met, valid]
        root.finish.lib.check_words(B, root.m, *(x.ctypes.data for x in arrays))
        if np.any((length >= 0) & (valid != 1)):
            raise ValueError('Independent original H rejected a review witness')
        if self.basis == 'X':
            self.margin = root.finish.margins(packed, length)
        return (pred, weight, z, met)


# Economy

class EconomicalReview(Middle):

    def __init__(self, root, graph, meter, cap=192):
        super().__init__(root, graph, meter, cap)
        mod = cp.RawModule(code=kernel_text('rank.cu'), options=('--std=c++11',))
        self.gather = mod.get_function('gather')
        self.ep = {}

    def proposals(self, s, spec, key):
        B = len(s)
        view, f, it, sp, tau, order = spec
        if key not in self.ep:
            w = self.root.base_weights.copy()
            if self.meter is not None:
                w[self.meter] *= f
            self.ep[key] = Bundle(self.views[view], w, ('review', it, sp, tau, order, self.cap), True)
        model = self.ep[key]
        if not view:
            sy = s
        else:
            sy = (self.transform @ s.T).T.astype('u1') & 1 if self.basis == 'X' else s[:, self.transform]
        model.synd[:, :B] = cp.asarray(sy.T)
        model.graph.launch()
        n = self.root.n
        limit = 5000
        width = 1050
        u = np.int32
        ids = cp.empty((B, limit), 'i')
        scores = cp.full((B, limit), cp.inf, 'f')
        counts = cp.zeros(B, 'i')
        negative = cp.zeros(B, 'i')
        self.gather(((n * self.cap + 255) // 256,), (256,), (model.state[-1], u(n), u(B), u(self.cap), u(limit), np.float32(18.0), counts, negative, ids, scores))
        score_order = cp.argpartition(scores, width - 1, axis=1)[:, :width]
        val = cp.take_along_axis(scores, score_order, axis=1)
        chosen = cp.take_along_axis(score_order, cp.argsort(val, axis=1), axis=1)
        ids = cp.take_along_axis(ids, chosen, axis=1).get()
        cnt = counts.get()
        neg = negative.get()
        unusual = np.flatnonzero((cnt < width) | (cnt > limit))
        if len(unusual):
            q = model.state[-1].transpose(0, 2, 1).reshape(self.cap, -1)[unusual]
            u0 = cp.argpartition(q, width - 1, axis=1)[:, :width]
            v0 = cp.take_along_axis(q, u0, axis=1)
            ids[unusual] = cp.take_along_axis(u0, cp.argsort(v0, axis=1), axis=1).get()
        raw = [ids[i, :neg[i]].copy() if neg[i] < 500 else None for i in range(B)]
        packed = np.zeros((B, 512), 'i')
        length = np.full(B, -1, 'i')
        for i, w in enumerate(raw):
            if w is not None:
                packed[i, :len(w)] = w
                length[i] = len(w)
        root = self.root
        pred = np.zeros(B, '<u8')
        weight = np.zeros(B, 'f')
        z = np.zeros(B, 'f')
        met = np.zeros(B, 'i')
        ok = np.zeros(B, 'i')
        arg = [s, length, packed, root.h.indptr, root.h.indices, root.base_weights, root.logical_host, *root.routes, pred, weight, z, met, ok]
        root.finish.lib.check_words(B, root.m, *(v.ctypes.data for v in arg))
        need = np.flatnonzero(ok == 0)
        if len(need):
            repair = self.word(np.ascontiguousarray(s[need]), ids[need, None, :])
            for i, w in zip(need, repair):
                raw[i] = w
        return (ids, raw)

    def review(self, s, initial, third=False):
        s = np.ascontiguousarray(s, 'u1')
        B = len(s)
        if self.basis == 'X':
            specs = ((0, 1.0, 7, 6, 2.1, 0), (1, 1.35, 10, 8, 2.5, 17)) if not third else ((0, 1.8, 16, 9, 2.7, 313), (1, 2.6, 22, 12, 3.3, 723))
        else:
            specs = ((0, 1.0, 7, 6, 2.1, 0), (1, 1.0, 10, 8, 2.5, 17)) if not third else ((1, 1.0, 15, 10, 3.0, 313), (0, 1.0, 20, 12, 3.0, 723))
        ids1, one = self.proposals(s, specs[0], (third, 0))
        ids2, two = self.proposals(s, specs[1], (third, 1))
        self.alternatives = {}
        opts = [initial, one, two]
        best = []
        votes = []
        available = []
        conf = []
        tofit = []

        def obs(w):
            return int(np.bitwise_xor.reduce(self.root.logical_host[w], initial=np.uint64(0)))
        for i in range(B):
            ws = [o[i] for o in opts if o[i] is not None]
            if not ws or one[i] is None or two[i] is None or (len({obs(w) for w in ws}) > 1):
                tofit.append(i)
        joint = [None] * B
        if tofit:
            ix = np.asarray(tofit)
            base = np.full((len(ix), 1050), -1, 'i')
            for j, i in enumerate(ix):
                w = initial[i]
                if w is not None:
                    base[j, :len(w)] = w
            vv = self.word(np.ascontiguousarray(s[ix]), np.stack([ids1[ix], ids2[ix], base], axis=1))
            for j, i in enumerate(ix):
                joint[i] = vv[j]
        for i in range(B):
            ws = [o[i] for o in opts + [joint] if o[i] is not None]
            if not ws:
                best.append(None)
                votes.append(0)
                available.append(0)
                conf.append(True)
                continue
            w = min(ws, key=lambda c: self.root.base_weights[c].sum())
            v = obs(w)
            best.append(w)
            predictions = [obs(o[i]) for o in (one, two) if o[i] is not None]
            votes.append(predictions.count(v))
            available.append(len(predictions))
            conf.append(any((obs(c) != v for c in ws)))
            if conf[-1]:
                self.alternatives[i] = ws
        p, c, z, m = self.assess(s, best)
        return (best, p, c, z, m, np.asarray(votes), np.asarray(available), np.asarray(conf))


# Cascade

class Cascade:

    def __init__(self, basis, graph, meter, primary, middle, batch=8192):
        self.basis = basis
        self.graph = graph
        self.meter = meter
        self.batch = batch
        self.review_class = middle
        self.primary = primary(basis, graph, meter)
        self.second = None
        self.middle = None
        self.fallback = None
        self.z_audit = None
        self.column = None
        self.tertiary = None

    def decode(self, syndrome, collect=False, *, regional_reviews=None):
        tick = time.perf_counter()
        self.stage_times = []

        def stamp():
            nonlocal tick
            now = time.perf_counter()
            self.stage_times.append(now - tick)
            tick = now
        n = len(syndrome)
        s = syndrome if hasattr(syndrome, 'detector_count') else np.ascontiguousarray(syndrome, 'u1')
        original_clean = np.zeros(n, '?')
        root_margin = np.zeros(n, 'f')
        self.raw_tiers = np.zeros(n, 'u1')
        self.raw_predictions = np.zeros(n, '<u8')
        tier = np.zeros(n, 'u1')
        words = np.zeros(n, '<u8')
        cost = np.zeros(n, 'u4')
        witness = {}
        flagged = {}
        proposed = [None] * n
        rivals = {}

        def retain(k, items):
            k = int(k)
            choices = rivals.setdefault(k, {})
            for w in items:
                if w is None:
                    continue
                label = int(np.bitwise_xor.reduce(self.primary.logical_host[w], initial=np.uint64(0)))
                weight = float(self.primary.base_weights[w].sum())
                if label not in choices or weight < choices[label][0]:
                    choices[label] = (weight, w.copy())

        def new_conflicts(engine, ids):
            for i, options in getattr(engine, 'alternatives', {}).items():
                retain(ids[i], options)
        for j in range(0, n, self.primary.batch):
            end = min(n, j + self.primary.batch)
            t, p, c, _, _ = self.primary.decode(s[j:end], collect=False)
            self.raw_tiers[j:end] = t
            self.raw_predictions[j:end] = p
            raw, lens = self.primary.last_words
            _, _, _, z, m, d, r = self.primary.last
            safe = (t > 0) & ((m < 14) & (z < 2.5) if self.basis == 'X' else (d <= 7) & (z < 8.0))
            original_clean[j:end] = safe
            if self.basis == 'X':
                root_margin[j:end] = self.primary.finish.margins(raw, lens)
                safe = np.zeros(len(t), dtype=bool)
            accepted = np.flatnonzero(safe)
            if self.basis == 'Z':
                for i in np.flatnonzero(safe & needs_audit(z, m)):
                    flagged[j + i] = raw[i, :lens[i]].copy()
            tier[j + accepted] = 1
            words[j + accepted] = p[accepted]
            cost[j + accepted] = c[accepted]
            for i in np.flatnonzero((t > 0) & (~safe | collect)):
                proposed[j + i] = raw[i, :lens[i]].copy()
                if collect and safe[i]:
                    witness[j + i] = proposed[j + i]
        stamp()
        second_ids = np.flatnonzero(tier == 0)
        if len(second_ids) and self.second is None:
            self.second = Corroborate(self.primary, self.graph, self.meter) if self.basis == 'X' else Second(self.primary, self.graph, self.meter)
        if self.second is not None:
            for off in range(0, len(second_ids), self.second.batch):
                ids = second_ids[off:off + self.second.batch]
                tt, pp, cc, _, _ = self.second.decode(s[ids], collect=False)
                raw, lens = self.second.last_words
                _, _, _, z, mt, d, r = self.second.last
                has_prior = self.raw_tiers[ids] > 0
                agrees = has_prior & (pp == self.raw_predictions[ids])
                if self.basis == 'X':
                    clean = original_clean[ids] | (mt < 13) & ((z < 3.5) | (mt < 10))
                    root_ok = root_margin[ids] >= 64.0
                    accepted = (tt > 0) & agrees & clean
                    need_margin = accepted & ~root_ok
                    if np.any(need_margin):
                        masked = np.where(need_margin, lens, -1).astype('i')
                        alternate_margin = self.primary.finish.margins(raw, masked)
                        accepted &= root_ok | (alternate_margin >= 64.0)
                else:
                    accepted = (tt > 0) & (z < 8.0) & (agrees | ~has_prior & (d <= 3) & (z < 3.0))
                keys = ids[accepted]
                if self.basis == 'Z':
                    for i in np.flatnonzero(accepted & needs_audit(z, mt)):
                        flagged[ids[i]] = raw[i, :lens[i]].copy()
                tier[keys] = 2
                words[keys] = pp[accepted]
                cost[keys] = cc[accepted]
                if collect:
                    for i in np.flatnonzero(accepted):
                        witness[int(ids[i])] = raw[i, :lens[i]].copy()
                for i in np.flatnonzero((tt > 0) & ~accepted):
                    k = ids[i]
                    new = raw[i, :lens[i]].copy()
                    prev = proposed[k]
                    if has_prior[i] and (not agrees[i]):
                        retain(k, [prev, new])
                    if prev is None or self.primary.base_weights[new].sum() < self.primary.base_weights[prev].sum():
                        proposed[k] = new
        if self.basis == 'X':
            additional = np.asarray([int(k) for k in np.flatnonzero(tier == 0) if int(k) not in rivals], dtype='i')
            if len(additional) and self.tertiary is None:
                self.tertiary = Corroborate(self.primary, self.graph, self.meter, third=True)
            if self.tertiary is not None:
                for off in range(0, len(additional), self.tertiary.batch):
                    ids = additional[off:off + self.tertiary.batch]
                    t, p, c, _, _ = self.tertiary.decode(s[ids], False)
                    raw, lens = self.tertiary.last_words
                    _, _, _, z, met, d, r = self.tertiary.last
                    margins = self.primary.finish.margins(raw, lens)
                    for i, k in enumerate(ids):
                        if not t[i]:
                            continue
                        w = raw[i, :lens[i]].copy()
                        previous = proposed[k]
                        if previous is not None:
                            earlier = int(np.bitwise_xor.reduce(self.primary.logical_host[previous], initial=np.uint64(0)))
                            if earlier != int(p[i]):
                                retain(k, [w, previous])
                            elif (original_clean[k] or (met[i] < 13 and (z[i] < 3.5 or met[i] < 10))) and margins[i] >= 64.0:
                                tier[k] = 2
                                words[k] = p[i]
                                cost[k] = c[i]
                                if collect:
                                    witness[k] = w
                        if previous is None or self.primary.base_weights[w].sum() < self.primary.base_weights[previous].sum():
                            proposed[k] = w
        stamp()
        middle_ids = np.flatnonzero(tier == 0)
        if len(middle_ids) and self.middle is None:
            self.middle = self.review_class(self.primary, self.graph, self.meter)
        mid_votes = np.zeros(n, 'u1')
        midpred = np.zeros(n, '<u8')
        self.review_stats = [0] * 6
        self.review_requests = {}
        if self.middle is not None:
            for off in range(0, len(middle_ids), self.middle.cap):
                ids = middle_ids[off:off + self.middle.cap]
                ww, p, c, z, met, votes, nav, conflict = self.middle.review(np.ascontiguousarray(s[ids]), [proposed[i] for i in ids])
                new_conflicts(self.middle, ids)
                safe = (votes == 2) & ~conflict & np.array([int(k) not in rivals for k in ids])
                if self.basis == 'X':
                    safe &= (met < 14) & ((z < 3.5) | (met < 10)) & (self.middle.margin >= 60.0)
                else:
                    safe &= z < 8.0
                self.review_stats[0] += int(np.sum(votes != 2))
                self.review_stats[1] += int(np.sum(conflict))
                self.review_stats[2] += int(np.sum((votes == 2) & ~conflict & ~safe))
                mid_votes[ids] = votes
                if self.basis == 'Z':
                    flagged.update(((ids[i], ww[i]) for i in np.flatnonzero(safe & needs_audit(z, met))))
                midpred[ids] = p
                for i, k in enumerate(ids):
                    proposed[k] = ww[i]
                    if safe[i]:
                        tier[k] = 3
                        words[k] = p[i]
                        cost[k] = round(c[i] * 256)
                        if collect:
                            witness[k] = ww[i]
        stamp()
        third_ids = np.flatnonzero(tier == 0)
        thirdvotes = np.zeros(n, 'u1')
        thirdpred = np.zeros(n, '<u8')
        if self.middle is not None:
            for off in range(0, len(third_ids), self.middle.cap):
                ids = third_ids[off:off + self.middle.cap]
                ww, p, c, z, met, votes, nav, conflict = self.middle.review(np.ascontiguousarray(s[ids]), [proposed[i] for i in ids], third=True)
                new_conflicts(self.middle, ids)
                corroborated = (mid_votes[ids] + votes >= 3) | (mid_votes[ids] >= 1) & (votes >= 1) & (met < 12) & (z < 3.0)
                safe = (votes >= 1) & ~conflict & corroborated & (p == midpred[ids]) & np.array([int(k) not in rivals for k in ids])
                if self.basis == 'X':
                    safe &= self.middle.margin >= 60.0
                else:
                    safe &= z < 8.0
                thirdvotes[ids] = votes
                if self.basis == 'Z':
                    flagged.update(((ids[i], ww[i]) for i in np.flatnonzero(safe & needs_audit(z, met))))
                thirdpred[ids] = p
                self.review_stats[3] += int(np.sum(votes != 2))
                self.review_stats[4] += int(np.sum(conflict))
                self.review_stats[5] += int(np.sum(safe))
                for i, k in enumerate(ids):
                    proposed[k] = ww[i]
                    if safe[i]:
                        tier[k] = 4
                        words[k] = p[i]
                        cost[k] = round(c[i] * 256)
                        if collect:
                            witness[k] = ww[i]
        stamp()
        column_ids = np.flatnonzero(tier == 0)
        if len(column_ids) and self.column is None:
            self.column = ColumnReview(self.basis, self.graph, self.meter, self.middle)
        if self.column is not None:
            for off in range(0, len(column_ids), self.column.batch):
                ids = column_ids[off:off + self.column.batch]
                ww, p, c, z, met, votes, conflict = self.column.review(np.ascontiguousarray(s[ids]), [proposed[i] for i in ids])
                new_conflicts(self.column, ids)
                row_votes = (p == midpred[ids]) * mid_votes[ids] + (p == thirdpred[ids]) * thirdvotes[ids]
                safe = (votes >= 1) & ~conflict & (row_votes >= 1) & (votes + row_votes >= 3) & ((met < 14) & (z < 3.8) if self.basis == 'X' else z < 8.0) & np.array([int(k) not in rivals for k in ids])
                if self.basis == 'X':
                    safe &= self.middle.margin >= 55.0
                else:
                    flagged.update(((ids[i], ww[i]) for i in np.flatnonzero(safe & needs_audit(z, met))))
                for i, k in enumerate(ids):
                    if ww[i] is not None:
                        proposed[k] = ww[i]
                    if safe[i]:
                        tier[k] = 5
                        words[k] = p[i]
                        cost[k] = round(c[i] * 256)
                        if collect:
                            witness[k] = ww[i]
        stamp()
        hard = np.flatnonzero(tier == 0)
        if len(hard) and self.fallback is None:
            self.fallback = Fallback(self.basis, self.graph, self.meter, column=self.column.model, root=self.primary)
        if self.fallback is not None:
            for off in range(0, len(hard), self.fallback.batch):
                ids = hard[off:off + self.fallback.batch]
                t, p, c, _, w = self.fallback.decode(s[ids], collect, previous=[[proposed[i]] + [w for _, w in rivals.get(int(i), {}).values()] for i in ids])
                tier[ids] = np.where(t > 0, 6, 0).astype('u1')
                self.review_requests.update({int(ids[i]): value for i, value in self.fallback.requests.items()})
                words[ids] = p
                cost[ids] = c
                if collect:
                    witness.update({int(ids[i]): v for i, v in w.items()})
        if regional_reviews is not None:
            regional_reviews.update(flagged)
        elif flagged:
            if self.z_audit is None:
                with np.load(self.graph) as data:
                    self.z_audit = ZRegionalReview(self.primary.completion, data['probabilities'])
            for i, original, improved in self.z_audit.screen(s, flagged):
                if improved is not original:
                    words[i] = np.bitwise_xor.reduce(self.primary.logical_host[improved], initial=np.uint64(0))
                    cost[i] = round(self.primary.base_weights[improved].sum() * 256)
                    if collect:
                        witness[i] = improved
        self.rival_count = len(rivals)
        stamp()
        return (tier, words, cost, [len(second_ids), len(middle_ids), len(third_ids), len(column_ids), len(hard), self.review_stats, self.stage_times], witness)


# Economy

class Economy(Cascade):

    def __init__(self, basis, graph, meter):
        super().__init__(basis, graph, meter, primary=Incremental, middle=EconomicalReview)


# Meter

class Meter:

    def __init__(self, geometry, w, logical):
        self.lib = library('meter.cpp')
        I = ctypes.c_int
        P = ctypes.c_void_p
        self.lib.make_geometry.argtypes = [I] * 6 + [P] * 13
        self.lib.make_geometry.restype = P
        self.lib.complete_geometry.argtypes = [P, I] + [P] * 7 + [I]
        self.lib.destroy_geometry.argtypes = [P]
        fields = ('selected', 'row_ptr', 'row_meter', 'row_key', 'col_ptr', 'col_meter', 'col_key', 'components', 'groups_ptr', 'groups_vars', 'coupling')
        arrays = [np.ascontiguousarray(geometry[k]) for k in fields] + [w, logical]
        dims = [len(w), len(arrays[1]) - 1, len(arrays[0]), len(arrays[7]), len(arrays[8]) - 1, len(arrays[10])]
        self.model = self.lib.make_geometry(*dims, *(x.ctypes.data for x in arrays))

    def margins(self, words, lens):
        n = len(lens)
        out = np.empty(n, 'f')
        P = ctypes.c_void_p
        I = ctypes.c_int
        self.lib.logical_margins.argtypes = [P, I, P, P, P, I]
        self.lib.logical_margins(self.model, n, lens.ctypes.data, words.ctypes.data, out.ctypes.data, 6)
        return out

    def finish(self, rp, rv, wp, wv, maxdelta):
        n = len(rp) - 1
        out = np.empty((n, 512), 'i')
        length = np.empty(n, 'i')
        changes = np.zeros(n, 'i')
        self.lib.complete_geometry(self.model, n, *(a.ctypes.data for a in (rp, rv, wp, wv, out, length, changes)), maxdelta)
        return (out, length, changes)

    def close(self):
        if self.model is not None:
            self.lib.destroy_geometry(self.model)
            self.model = None

    def __del__(self):
        if getattr(self, 'model', None) is not None:
            self.close()


# Regional

class RegionalReview:

    def __init__(self, graph, weights, logical, probabilities, meter, data=Path(__file__).resolve().parent / 'models'):
        self.graph = graph
        self.weights = weights
        self.meter = meter
        self.deferred = False
        self.pending_region = None
        regions = sparse.load_npz(data / 'X_regions.npz').tocsc()
        self.region_costs = regions.tocsr()
        policy = json.loads((data / 'X_policy.json').read_text())
        self.upper_cost = np.asarray(policy['cost_cutoffs']['99.9'])
        self.review_cost = np.asarray(policy['cost_cutoffs'][str(float(policy['review_percentile']))])
        self.logical = logical
        self.windows = []
        for j in range(regions.shape[1]):
            window = regions.indices[regions.indptr[j]:regions.indptr[j + 1]].copy()
            columns = graph[:, window]
            reliability = np.exp(columns @ np.log1p(-2.0 * probabilities[window]))
            checks = 2 * np.arctanh(np.clip(reliability, 0, 0.998))
            self.windows.append((window, columns, checks))
        with np.load(data / 'X_transfer.npz') as transfer:
            components = transfer['components']
            if components.shape != (9, 2) or not np.all(components == [28, 2]):
                raise ValueError('Unexpected X readout components')
            self.starts = transfer['groups_ptr'][:-1]
            self.variables = transfer['selected'][transfer['groups_vars']]
            masks = np.bitwise_xor.reduceat(logical[self.variables], self.starts).reshape(9, 30)
            coupling = transfer['coupling'].reshape(9, 28)
        effect = masks[:, :28].copy()
        for k in range(2):
            effect ^= np.where(coupling & 1 << k, masks[:, 28 + k, None], np.uint64(0))
        region_bits = np.left_shift(np.uint64(1), np.arange(9, dtype=np.uint64))
        if np.any((effect != 0) & (effect != region_bits[:, None])):
            raise ValueError('Readout component does not match the physical surgery region')
        self.transitions = coupling + 4 * (effect != 0)

    def gaps(self, word):
        signed = self.weights.copy()
        signed[word] *= -1
        costs = np.add.reduceat(signed[self.variables].astype(float), self.starts).reshape(9, 30)
        values = np.full((9, 8), np.inf)
        values[:, 0] = 0
        state = np.arange(8)
        for j in range(28):
            other = np.take_along_axis(values, state ^ self.transitions[:, j, None], axis=1)
            values = np.minimum(values, other + costs[:, j, None])
        for k in range(2):
            values += (state >> k & 1) * costs[:, 28 + k, None]
        return values[:, 4:].min(axis=1) - values[:, :4].min(axis=1)

    def refine(self, syndrome, word):
        self.pending_region = None
        gaps = self.gaps(word)
        region = int(np.argmin(gaps))
        costs = np.asarray(self.region_costs[word].sum(axis=0)).ravel()
        if gaps[region] <= 80.0:
            word = self.search(syndrome, word, region, 400)
        for hot in np.flatnonzero(costs > self.upper_cost):
            word = self.search(syndrome, word, int(hot), 1400)
        if costs[region] > self.review_cost[region]:
            if self.deferred:
                self.pending_region = region
            else:
                word = self.search(syndrome, word, region, 400, opposite=True)
        return word

    def search(self, syndrome, word, region, width, opposite=False):
        window, columns, checks = self.windows[region]
        inside = np.intersect1d(word, window)
        target = np.asarray(self.graph[:, inside].sum(axis=1)).ravel().astype('u1') & 1
        score = self.weights[window] + columns.T @ ((1.0 - 2.0 * target) * checks)
        ranked = window[np.argsort(score, kind='stable')[:width]]
        candidates = np.unique(np.r_[inside, ranked, window[self.meter[window]]])
        matrix = self.graph[:, candidates].tocsr()
        if opposite:
            mask = np.uint64(1) << np.uint64(region)
            bit = int(np.count_nonzero(self.logical[inside] & mask) % 2)
            row = sparse.csr_matrix((self.logical[candidates] & mask != 0).astype('u1')[None, :])
            matrix = sparse.vstack((matrix, row), format='csr')
            target = np.r_[target, np.uint8(1 - bit)]
        degrees = np.diff(matrix.indptr)
        used = degrees > 0
        rhs = target[used].astype(float)
        maximum = np.floor((degrees[used] - rhs) / 2)
        slack_rows = np.flatnonzero(maximum > 0)
        parity = sparse.csc_matrix((-2.0 * np.ones(len(slack_rows)), (slack_rows, np.arange(len(slack_rows)))), shape=(len(rhs), len(slack_rows)))
        equations = sparse.hstack((matrix[used], parity), format='csc')
        costs = np.r_[self.weights[candidates], np.zeros(len(slack_rows))]
        upper = np.r_[np.ones(len(candidates)), maximum[slack_rows]]
        seconds = 6.0 if opposite else 3.0 if width > 400 else 1.5
        result = solve_parity_ip(costs, upper, equations, rhs, len(rhs), seconds,
                                 node_limit=800 if opposite else 512)
        if result.values is None:
            return word
        new = candidates[result.values[:len(candidates)] > 0.5]
        if self.weights[new].sum(dtype=float) >= self.weights[inside].sum(dtype=float) - 1e-05:
            return word
        physical = np.union1d(np.setdiff1d(word, inside), new)
        response = np.asarray(self.graph[:, physical].sum(axis=1)).ravel().astype('u1') & 1
        if not np.array_equal(response, syndrome):
            return word
        return physical


# Engine

class Decoder:

    def __init__(self, basis, cap=18000, batch=128, graph=None, meter=None):
        self.basis = basis
        self.cap = cap
        self.batch = batch
        with np.load(graph or HERE / 'data' / f'{basis}_graph.npz') as z:
            h, l = (engine_sparse(z, 'h'), engine_sparse(z, 'l'))
            probs = z['probabilities']
        self.m, self.n = h.shape
        self.k = l.shape[0]
        degrees = np.diff(h.indptr)
        if self.m >= 65536 or degrees.max() > 56 or self.k > 64:
            raise ValueError('Unsupported graph dimensions')
        order = np.argsort(degrees, kind='stable').astype('i')
        degree_groups = [order[lo:lo + 32] for lo in range(0, self.n, 32)]
        strides = np.array([degrees[g].max() * 32 for g in degree_groups], 'i')
        offsets = np.r_[0, np.cumsum(strides, dtype='i')]
        layout = np.zeros(offsets[-1], np.uint16)
        for i, group in enumerate(degree_groups):
            block = layout[offsets[i]:offsets[i + 1]].reshape(-1, 32)
            for j, v in enumerate(group):
                block[:degrees[v], j] = h.indices[h.indptr[v]:h.indptr[v + 1]]
        chan = np.log((1 - probs) / probs).astype('f')
        signs = np.log1p(-2 * probs)
        weights = (2 * np.arctanh(np.exp(h @ signs))).astype('f')
        logical = np.zeros(self.n, '<u8')
        for r, row in enumerate(l.tocsr()):
            logical[row.indices] |= np.uint64(1) << np.uint64(r)
        self.layout, self.offsets, self.order, self.deg = map(cp.asarray, (layout, offsets.astype('i'), order, degrees.astype('u1')))
        self.ptr, self.idx, self.prior, self.chk, self.logical = map(cp.asarray, (h.indptr.astype('i'), h.indices.astype('u2'), chan, weights, logical))
        self.completion = Completion(h, l, chan)
        self.orig = self.prior
        self.meter = meter
        self.prior = cp.asarray(chan * (np.where(meter, 2.0, 1.0) if meter is not None else 1.0).astype('f')) if meter is not None else self.orig
        self.base = self.prior
        k = cp.RawModule(code=kernel_text('sparse.cu'), options=('--std=c++11',))
        self.select, self.init, self.step, self.check = [k.get_function(s) for s in ('select_columns', 'init_edges', 'sweep', 'witness')]
        self.integrate = k.get_function('integrate')
        self.belief = cp.empty((batch, cap), 'f')
        self.pool = cp.empty((batch, cap), 'i')
        self.cavity = cp.empty((batch, cap, 56), 'i')
        self.word = cp.empty((batch, cap), 'u1')


# Front

class Front(Decoder):

    def __init__(self, basis, graph, meter, secondary=False, batch=512):
        super().__init__(basis, cap=16000, batch=batch, graph=graph, meter=meter)
        self.secondary = secondary
        self.base = self.orig
        if not secondary:
            self.prior = self.orig
        self.base_weights = self.orig.get()
        self.h = self.completion.h
        self.logical_arg = self.logical
        self.logical_host = self.completion.masks
        root = Path(__file__).resolve().parent / 'models'
        with np.load(root / (basis + '_transfer.npz')) as z:
            self.finish = Meter(z, self.base_weights, self.logical_host)
        self.finish.lib.check_words.argtypes = [ctypes.c_int, ctypes.c_int] + [ctypes.c_void_p] * 18
        if basis == 'X':
            reg = sp.load_npz(root / 'X_regions.npz').tocsr()
            cal = json.loads((root / 'X_policy.json').read_text())
            self.routes = [reg.indptr.astype('i'), reg.indices.astype('i'), reg.data.astype('f'), meter.astype('u1'), np.asarray(cal['mean'], 'f'), np.asarray(cal['sd'], 'f')]
        else:
            self.routes = routes(self.base_weights, np.diff(self.h.indptr) == 2)
        self.stats = {}
        self.last = None
        self.stage_set = ((6.5, 3), (4.5, 4), (7.0, 3)) if not secondary else ((9.0, 5), (6.0, 7), (8.0, 6))


# Active

class Active(Front):

    def __init__(self, basis, graph, meter, batch=384):
        super().__init__(basis, graph, meter, batch=batch)
        km = cp.RawModule(code=kernel_text('active.cu'), options=('--std=c++11',))
        self.count, self.fill, self.update, self.freeze = [km.get_function(n) for n in ('count_edges', 'fill_edges', 'update_checks', 'freeze')]
        self.plan = ((7.0, 3, 0.6), (6.8, 3, 0.16), (7.5, 4, 0.035))
        self.groups = 8
        rng = np.random.default_rng(567)
        order = rng.permutation(self.m).astype('i')
        self.sequence = cp.asarray(order)
        self.groupspec = [(i * self.m // self.groups, (i + 1) * self.m // self.groups - i * self.m // self.groups) for i in range(self.groups)]
        self.field = cp.asarray(self.h @ -np.log(np.tanh(self.base_weights.astype(float) / 2)), dtype='f')
        self.extra = None

    def decode(self, syndrome, collect=False):
        u = np.int32
        B = len(syndrome)
        n = self.n
        m = self.m
        cap = self.cap
        syn = cp.asarray(syndrome, dtype='u1', order='C')
        present = cp.zeros((B, n), 'u1')
        cnt = cp.zeros(B, 'i')
        done = cp.zeros(B, 'u1')
        signed = (1.0 - 2.0 * syn.astype('f')) * self.chk
        post = cp.zeros((B, cap), 'i')
        diff = cp.zeros_like(post)
        msg = self.cavity
        trace = []
        for stage, (cut, iters, dust) in enumerate(self.plan):
            old = cnt.copy()
            self.select(((n + 255) // 256, B), (256,), (self.layout, self.offsets, self.order, self.deg, self.orig, signed, done, u(m), u(n), np.float32(cut), present, cnt, self.pool, u(cap)))
            width = int(cp.minimum(cp.max(cnt), cap).get())
            tiles = (max(1, width) * 8 + 255) // 256
            deg = cp.zeros((B, m), 'i')
            activephi = cp.zeros_like(deg)
            self.count((tiles, B), (256,), (self.ptr, self.idx, self.pool, cnt, u(cap), u(m), deg, activephi, self.prior, post, msg, old))
            ptr = cp.empty((B, m + 1), 'i')
            ptr[:, 0] = 0
            cp.cumsum(deg, axis=1, dtype='i', out=ptr[:, 1:])
            pitch = int(cp.max(ptr[:, -1]).get())
            edges = cp.empty((B, max(pitch, 1)), 'i')
            deg.fill(0)
            self.fill((tiles, B), (256,), (self.ptr, self.idx, self.pool, cnt, u(cap), u(m), ptr, deg, edges, u(pitch)))
            ordered = hasattr(self, 'gather_messages')
            if ordered:
                short = cp.empty((B, max(pitch, 1)), 'i2')
                self.gather_messages(((max(pitch, 1) + 255) // 256, B), (256,), (edges, u(pitch), ptr, u(m), u(cap), msg, short))
            for it in range(iters):
                alpha = (0.69, 0.84, 0.96)[min(2, it)] if stage == 0 else 0.97
                for off, count in self.groupspec:
                    params = (self.sequence, u(off), u(count), syn, ptr, edges, u(pitch), activephi, self.field, u(m), u(cap))
                    coeff = (np.float32(alpha), np.float32(dust[it] if isinstance(dust, tuple) else dust if it or stage else 1.0), np.float32(0.15), signed)
                    if ordered:
                        self.ordered_checks(((count * 8 + 255) // 256, B), (256,), params + (short, post, diff) + coeff + (self.qtable, self.table))
                        self.add_phase(((width + 255) // 256, B), (256,), (post, diff, u(cap), u(width)))
                    else:
                        self.update(((count * 8 + 255) // 256, B), (256,), params + (msg, post, diff) + coeff)
                        self.integrate(((B * cap + 255) // 256,), (256,), (post, diff, u(B * cap)))
            if ordered and stage + 1 < len(self.plan):
                self.save_messages(((max(pitch, 1) + 255) // 256, B), (256,), (edges, u(pitch), ptr, u(m), u(cap), msg, short))
            trace.append([width, pitch])
        self.freeze(((width + 255) // 256, B), (256,), (post, cnt, u(cap), self.word, self.belief))
        res = syn.astype('i')
        pw = cp.zeros(B, '<u8')
        cw = cp.zeros(B, 'u4')
        self.check(((width + 255) // 256, B), (256,), (self.ptr, self.idx, self.logical_arg, self.orig, self.pool, cnt, done, self.word, u(cap), u(m), res, pw, cw))
        return self.finalize(syn, res, cnt, width, collect, trace)


# Fast

class Fast(Active):

    def __init__(self, basis, graph, meter, batch=512):
        super().__init__(basis, graph, meter, batch=batch)
        km = cp.RawModule(code=kernel_text('active.cu'), options=('--std=c++11',))
        self.pack_word = km.get_function('compact_candidate')
        self.pack_res = km.get_function('compact_residual')
        self.plan = ((7.6, 8, (1.0, 0.65, 0.35, 0.18, 0.09, 0.055, 0.035, 0.025)),)
        self.groups = 6
        self.groupspec = [(i * self.m // self.groups, (i + 1) * self.m // self.groups - i * self.m // self.groups) for i in range(self.groups)]
        I = ctypes.c_int
        P = ctypes.c_void_p
        self.finish.lib.fixed_geometry.argtypes = [P, I] + [P] * 7 + [I, I]

    def finalize(self, syn, res, counts, maxcols, collect, trace):
        u = np.int32
        B = len(syn)
        m = self.m
        cap = self.cap
        b = cp.empty((B, 512), 'i')
        r = cp.empty((B, 161), 'i')
        nb = cp.zeros(B, 'i')
        nr = cp.zeros(B, 'i')
        self.pack_word(((maxcols + 255) // 256, B), (256,), (self.pool, counts, self.word, u(cap), u(maxcols), b, nb))
        self.pack_res(((m + 255) // 256, B), (256,), (res, u(m), r, nr))
        nw = nb.get()
        ns = nr.get()
        base = b.get()
        rem = r.get()
        lens = np.empty(B, 'i')
        change = np.zeros(B, 'i')
        out = np.empty((B, 512), 'i')
        args = (base, nw, rem, ns, out, lens, change)
        self.finish.lib.fixed_geometry(self.finish.model, B, *(a.ctypes.data for a in args), 12, 10)
        lens[counts.get() > cap] = -1
        host = cp.asnumpy(syn)
        pred = np.zeros(B, '<u8')
        weight = np.zeros(B, 'f')
        z = np.zeros(B, 'f')
        met = np.zeros(B, 'i')
        valid = np.zeros(B, 'i')
        arrays = [host, lens, out, self.h.indptr, self.h.indices, self.base_weights, self.logical_host, *self.routes, pred, weight, z, met, valid]
        self.finish.lib.check_words(B, m, *(v.ctypes.data for v in arrays))
        if np.any((lens >= 0) & (valid != 1)):
            raise ValueError('Fast completion failed original detector parity')
        tier = valid.astype('u1')
        self.last = (tier, pred, weight, z, met, change, ns)
        self.last_words = (out, lens)
        wit = {i: out[i, :lens[i]].copy() for i in np.flatnonzero(valid)} if collect else {}
        return (tier, pred, np.rint(weight * 256).astype('u4'), trace, wit)

class Primary(Fast):

    def __init__(self, basis, graph, meter, batch=512):
        super().__init__(basis, graph, meter, batch)
        self.groups = 8
        self.groupspec = [(i * self.m // self.groups, (i + 1) * self.m // self.groups - i * self.m // self.groups) for i in range(self.groups)]
        self.plan = ((7.0, 3, (1.0, 0.6, 0.6)), (6.8, 3, (0.16, 0.16, 0.16)), (7.5, 4, (0.035,) * 4))

class Ordered(Primary):

    def __init__(self, basis, graph, meter, batch=512):
        super().__init__(basis, graph, meter, batch)
        km = cp.RawModule(code=kernel_text('ordered.cu'), options=('--std=c++11',))
        self.gather_messages, self.save_messages, self.add_phase, self.ordered_checks = [km.get_function(name) for name in ('gather_messages', 'save_messages', 'add_phase', 'ordered_checks')]

        def phi(x):
            return -np.log(np.tanh(np.maximum(x, 1e-05) * 0.5))
        self.qtable = cp.asarray(phi(np.arange(4097, dtype=float) / 256).astype('f'))
        raw = (np.arange(19 * 128 + 1, dtype=np.uint32) + (127 - 14 << 7) << 16) + 32768
        self.table = cp.asarray(phi(raw.view('f').astype(float)).astype('f'))
        self.plan = ((6.25, 3, (1.0, 0.6, 0.6)), (6.8, 3, (0.16,) * 3), (7.5, 3, (0.035,) * 3))


# Incremental

class Incremental(Ordered):

    def __init__(self, basis, graph, meter, batch=512):
        super().__init__(basis, graph, meter, batch)
        k = cp.RawModule(code=kernel_text('incremental.cu'), options=('--std=c++11',))
        self.expand, self.new_degree, self.insert, self.move, self.increment_checks = [k.get_function(n) for n in ('expand', 'new_degree', 'insert', 'move_rows', 'increment_checks')]
        r = self.h.tocsr()
        self.rptr = cp.asarray(r.indptr)
        self.rids = cp.asarray(r.indices)
        w = self.prior.get()
        self.iphi = cp.asarray(np.rint(-1048576 * np.log(np.tanh(w.astype(float) / 2))).astype('i'))
        self.d = np.diff(self.h.indptr)
        self.amin = self.orig.get()
        self.groups = 6
        self.groupspec = [(i * self.m // 6, (i + 1) * self.m // 6 - i * self.m // 6) for i in range(6)]
        self.plan = ((6.1, 3, (1.0, 0.6, 0.45)), (6.8, 3, (0.16, 0.12, 0.1)), (7.5, 3, (0.04, 0.035, 0.025)))

    def decode(self, syndrome, collect=False):
        u = np.int32
        B = len(syndrome)
        n = self.n
        m = self.m
        cap = self.cap
        syn = cp.asarray(syndrome, dtype='u1', order='C')
        seen = cp.zeros((B, n), 'u1')
        cnt = cp.zeros(B, 'i')
        done = cp.zeros(B, 'u1')
        signed = (1.0 - 2.0 * syn.astype('f')) * self.chk
        post = cp.empty((B, cap), 'i')
        delta = cp.zeros_like(post)
        used = cp.zeros((B, m), 'i')
        covered = cp.zeros_like(used)
        room = ptr = slots = msg = None
        pitch = 0
        trace = []
        for stage, (cut, iters, dust) in enumerate(self.plan):
            old = cnt.copy()
            if stage == 0:
                self.select(((n + 255) // 256, B), (256,), (self.layout, self.offsets, self.order, self.deg, self.orig, signed, done, u(m), u(n), np.float32(cut), seen, cnt, self.pool, u(cap)))
            else:
                floor = float(np.max((cut - self.amin) / self.d)) + 0.003
                self.expand(((m * 32 + 255) // 256, B), (256,), (self.rptr, self.rids, self.ptr, self.idx, self.orig, signed, u(m), u(n), np.float32(floor), np.float32(cut), seen, cnt, self.pool, u(cap)))
            width, added = cp.stack((cp.max(cp.minimum(cnt, cap)), cp.max(cp.minimum(cnt, cap) - cp.minimum(old, cap)))).get().tolist()
            tile = (max(1, added) * 8 + 255) // 256
            needed = cp.zeros_like(used)
            self.new_degree((tile, B), (256,), (self.ptr, self.idx, self.pool, cnt, old, u(cap), u(m), needed))
            if room is None or bool(cp.any(used + needed > room).get()):
                newroom = ((used + needed + 15) // 8 + 1) * 8
                newptr = cp.empty((B, m + 1), 'i')
                newptr[:, 0] = 0
                cp.cumsum(newroom, axis=1, dtype='i', out=newptr[:, 1:])
                newpitch = int(cp.max(newptr[:, -1]).get())
                newslots = cp.empty((B, newpitch), 'u2')
                newmsg = cp.empty((B, newpitch), 'i2')
                if room is not None:
                    self.move(((m * 8 + 255) // 256, B), (256,), (ptr, u(pitch), used, slots, msg, newptr, u(newpitch), u(m), newslots, newmsg))
                room, ptr, pitch, slots, msg = (newroom, newptr, newpitch, newslots, newmsg)
            self.insert((tile, B), (256,), (self.ptr, self.idx, self.pool, cnt, old, self.prior, self.iphi, u(m), u(cap), ptr, used, u(pitch), slots, msg, post, covered))
            for it in range(iters):
                alpha = (0.69, 0.84, 0.96)[min(2, it)] if not stage else 0.97
                for off, count in self.groupspec:
                    self.increment_checks(((count * 8 + 255) // 256, B), (256,), (self.sequence, u(off), u(count), syn, ptr, used, slots, u(pitch), covered, self.field, u(m), u(cap), msg, post, delta, np.float32(alpha), np.float32(dust[it]), np.float32(0.15), signed, self.qtable, self.table))
                    self.add_phase(((width + 255) // 256, B), (256,), (post, delta, u(cap), u(width)))
            trace.append([width, added])
        self.freeze(((width + 255) // 256, B), (256,), (post, cnt, u(cap), self.word, self.belief))
        res = syn.astype('i')
        pw = cp.zeros(B, '<u8')
        cw = cp.zeros(B, 'u4')
        self.check(((width + 255) // 256, B), (256,), (self.ptr, self.idx, self.logical, self.orig, self.pool, cnt, done, self.word, u(cap), u(m), res, pw, cw))
        return self.finalize(syn, res, cnt, width, collect, trace)


# Corroborate

class Corroborate(Incremental):

    def __init__(self, root, graph, meter, third=False):
        self.original = root
        self.third = third
        alternate = graph.parent.parent / 'detector_xor_temporal_graph/sparse_matrices.npz' if not third else graph
        super().__init__('X', alternate, meter)
        self.row_picks = []
        if not third:
            with np.load(alternate) as z:
                trans = engine_sparse(z, 'row_transform').tocsr()
            deg = np.diff(trans.indptr)
            for j in range(deg.max()):
                take = np.flatnonzero(deg > j)
                self.row_picks.append((cp.asarray(take), cp.asarray(trans.indices[trans.indptr[take] + j])))
        rng = np.random.default_rng(524783 if third else 85421)
        self.sequence = cp.asarray(rng.permutation(self.m).astype('i'))
        factor = 1.48 if third else 1.09
        jitter = 0.07 if third else 0.025
        w = self.base_weights * np.where(meter, factor, 1.0).astype('f') * rng.uniform(1 - jitter, 1 + jitter, self.n).astype('f')
        field = -np.log(np.tanh(w.astype(float) / 2))
        self.field = cp.asarray(self.h @ field, dtype='f')
        self.prior = cp.asarray(w)
        self.iphi = cp.asarray(np.rint(1048576 * field).astype('i'))
        self.plan = ((6.6, 3, (1.0, 0.6, 0.45)), (7.0, 3, (0.17, 0.13, 0.09)), (7.6, 4, (0.04, 0.035, 0.03, 0.025)))

    def decode(self, s, collect=False):
        self.original_s = cp.asarray(s, dtype='u1', order='C')
        if not self.row_picks:
            return super().decode(self.original_s, collect)
        view = cp.zeros_like(self.original_s)
        for a, b in self.row_picks:
            view[:, a] ^= self.original_s[:, b]
        return super().decode(view, collect)

    def finalize(self, syndrome, res, counts, maxcols, collect, trace):
        if not self.row_picks:
            return super().finalize(syndrome, res, counts, maxcols, collect, trace)
        r = self.original
        B = len(syndrome)
        u = np.int32
        res = self.original_s.astype('i')
        pw = cp.zeros(B, '<u8')
        cw = cp.zeros(B, 'u4')
        done = cp.zeros(B, 'u1')
        self.check(((maxcols + 255) // 256, B), (256,), (r.ptr, r.idx, r.logical, r.orig, self.pool, counts, done, self.word, u(self.cap), u(r.m), res, pw, cw))
        alternate = self.h
        self.h = r.h
        try:
            return super().finalize(self.original_s, res, counts, maxcols, collect, trace)
        finally:
            self.h = alternate


# Native

@lru_cache(None)
def kernel_text(name):
    """Select one CUDA translation unit for CuPy's run-time compiler."""
    return '#define UNIT_' + Path(name).stem + """
""" + (Path(__file__).resolve().parents[1] / 'shared/messages.cu').read_text()

@lru_cache(None)
def kernel_path(name):
    """Select one C++ translation unit from the checked-in numerical searches."""
    source = Path(__file__).with_name('search.cpp')
    unit = ("#define UNIT_" + Path(name).stem + "\n").encode() + source.read_bytes()
    key = hashlib.sha256(unit).hexdigest()[:20]
    directory = Path(tempfile.gettempdir()) / ('qec-search-' + key)
    directory.mkdir(exist_ok=True)
    import os
    target = directory / name
    if not target.is_file():
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
            tmp.write(unit)
        os.replace(tmp.name, target)
    return target

@lru_cache(None)
def library(*sources):
    temp = tempfile.TemporaryDirectory()
    binary = Path(temp.name) / 'search.so'
    subprocess.run(['c++', '-O3', '-std=c++17', '-shared', '-fPIC', '-pthread', *(kernel_path(n) for n in sources), '-o', binary], check=True)
    lib = ctypes.CDLL(str(binary))
    lib._build_directory = temp
    return lib


# Quotient rescue

def xor(values):
    return reduce(operator.xor, values, 0)

def bits(mask):
    while mask:
        column = mask & -mask
        yield (column.bit_length() - 1)
        mask ^= column

class QuotientRescue:

    def __init__(self, root):
        self.root = root
        self.h = root.h
        self.weights = root.base_weights
        g = self.h
        marker = root.meter if root.basis == 'X' else np.diff(g.indptr) == 2
        self.meter = np.flatnonzero(marker)
        self.allowed = np.ones(g.shape[1], '?')
        self.allowed[self.meter] = False
        piv = {}
        for j, v in enumerate(self.meter):
            c = sum((1 << int(r) for r in g.indices[g.indptr[v]:g.indptr[v + 1]]))
            w = 1 << j
            while c and (a := (c.bit_length() - 1)) in piv:
                old, delta = piv[a]
                c ^= old
                w ^= delta
            if c:
                piv[c.bit_length() - 1] = (c, w)
        self.rowq = []
        self.rowm = []
        for j in range(g.shape[0]):
            c = 1 << j
            remaining = 0
            encoded = 0
            while c:
                k = c.bit_length() - 1
                if k in piv:
                    d, w = piv[k]
                    c ^= d
                    encoded ^= w
                else:
                    c ^= 1 << k
                    remaining |= 1 << k
            self.rowq.append(remaining)
            self.rowm.append(encoded)
        self.cq = []
        self.cm = []
        self.bucket = {}
        for v in range(g.shape[1]):
            rows = g.indices[g.indptr[v]:g.indptr[v + 1]]
            q = xor((self.rowq[r] for r in rows))
            t = xor((self.rowm[r] for r in rows))
            self.cq.append(q)
            self.cm.append(t)
            if self.allowed[v]:
                self.bucket.setdefault(q, []).append(v)
        self.proj = root.finish.lib.readout_word
        self.proj.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        self.proj.restype = ctypes.c_int

    def readout(self, key):
        raw = np.frombuffer(int(key).to_bytes((len(self.meter) + 7) // 8, 'little'), 'u1')
        out = np.empty(len(self.meter), 'i')
        length = self.proj(self.root.finish.model, raw.ctypes.data, out.ctypes.data)
        return out[:length]

    def solve(self, s, posteriors):
        rows = np.flatnonzero(s)
        target = xor((self.rowq[r] for r in rows))
        meter_target = xor((self.rowm[r] for r in rows))
        costs = self.weights
        best = None
        bestcost = float('inf')
        offers = []
        tested = set()

        def promote(base, qm, delta):
            nonlocal best, bestcost
            physical = base.symmetric_difference(delta)
            key = tuple(sorted(physical))
            if key in tested:
                return
            tested.add(key)
            non = np.asarray(key, 'i')
            partial = float(costs[non].sum())
            if partial >= bestcost:
                return
            met = self.readout(qm ^ xor((self.cm[v] for v in delta)))
            cost = partial + float(costs[met].sum())
            if cost < bestcost:
                word = np.r_[non, met].astype('i')
                if not np.array_equal(np.asarray(self.h[:, word].sum(axis=1)).ravel().astype('u1') & 1, s):
                    raise ValueError('Exact quotient or readout witness mismatch')
                best = word
                bestcost = cost
                offers.append(word)
        for j, post in enumerate(posteriors):
            base = set(np.flatnonzero((post < 0) & self.allowed).tolist())
            rhs = target ^ xor((self.cq[v] for v in base))
            qm = meter_target ^ xor((self.cm[v] for v in base))
            if not rhs:
                promote(base, qm, ())
            reliability = np.abs(post)
            rank = np.argsort(reliability, kind='stable')
            rank = rank[self.allowed[rank]]
            for v in self.bucket.get(rhs, [])[:2500]:
                promote(base, qm, (v,))
            for v in rank[:45]:
                for u in self.bucket.get(rhs ^ self.cq[v], [])[:260]:
                    if u != v:
                        promote(base, qm, (int(v), u))
            raw = np.asarray(sorted(base), 'i')
            check = np.asarray(self.h[:, raw].sum(axis=1)).ravel().astype('u1') & 1 ^ s
            local = costs + np.asarray(self.h.T @ (1.0 - 2.0 * check)).ravel() * 2
            local[raw] -= 2 * costs[raw]
            for order in (rank, rank[np.argsort(reliability[rank] + 0.25 * local[rank], kind='stable')]):
                piv = {}
                original = []
                target_left = rhs
                selected = 0
                tried = 0
                for v0 in order:
                    v = int(v0)
                    q = self.cq[v]
                    if not q:
                        continue
                    track = 1 << len(original)
                    while q and (hi := (q.bit_length() - 1)) in piv:
                        d, w = piv[hi]
                        q ^= d
                        track ^= w
                    if q:
                        piv[q.bit_length() - 1] = (q, track)
                        original.append(v)
                    elif not target_left and tried < 80:
                        delta = selected ^ track ^ 1 << len(original)
                        changes = [original[k] for k in bits(delta)] + [v]
                        promote(base, qm, changes)
                        tried += 1
                    while target_left and (hi := (target_left.bit_length() - 1)) in piv:
                        d, w = piv[hi]
                        target_left ^= d
                        selected ^= w
                    if not target_left and (not tried):
                        promote(base, qm, tuple((original[k] for k in bits(selected))))
                        tried = 1
                    if not target_left and tried >= 80:
                        break
        if len(offers) > 1:
            union = np.unique(np.concatenate(offers))
            ans = self.root.completion.attempt(s, union, limit=17)
            if ans is not None and costs[ans[0]].sum() < bestcost:
                best = ans[0]
        return best


# Fast

class Second(Primary):

    def __init__(self, root, graph, meter):
        b = root.basis
        alternate = graph.parent.parent / 'detector_xor_temporal_graph/sparse_matrices.npz' if b == 'X' else graph
        super().__init__(b, alternate, meter, batch=256)
        if b == 'X':
            with np.load(alternate) as z:
                transform = engine_sparse(z, 'row_transform').tocsr()
            deg = np.diff(transform.indptr)
            self.row_picks = []
            for j in range(int(deg.max())):
                keep = np.flatnonzero(deg > j)
                self.row_picks.append((cp.asarray(keep), cp.asarray(transform.indices[transform.indptr[keep] + j])))
            w = self.base_weights * np.where(meter, 1.12, 1.0).astype('f')
        else:
            self.row_picks = None
            w = self.base_weights * np.random.default_rng(730196).uniform(0.91, 1.09, self.n).astype('f')
        self.field = cp.asarray(self.h @ -np.log(np.tanh(w.astype(float) / 2)), dtype='f')
        self.prior = cp.asarray(w)
        self.verifier = root
        self.plan = ((8.0, 4, (1.0, 0.65, 0.42, 0.23)), (7.0, 4, (0.12, 0.07, 0.04, 0.03)), (7.5, 4, (0.018,) * 4))
        self.sequence = cp.asarray(np.random.default_rng(132222).permutation(self.m).astype('i'))

    def decode(self, syndrome, collect=False):
        self.original_s = cp.asarray(syndrome, dtype='u1', order='C')
        if self.row_picks is None:
            syn = self.original_s
        else:
            syn = cp.zeros_like(self.original_s)
            for target, source in self.row_picks:
                syn[:, target] ^= self.original_s[:, source]
        return super().decode(syn, collect)

    def finalize(self, syn, res, counts, maxcols, collect, trace):
        root = self.verifier
        B = len(syn)
        u = np.int32
        res = self.original_s.astype('i')
        pd = cp.zeros(B, '<u8')
        cw = cp.zeros(B, 'u4')
        done = cp.zeros(B, 'u1')
        self.check(((maxcols + 255) // 256, B), (256,), (root.ptr, root.idx, root.logical, root.orig, self.pool, counts, done, self.word, u(self.cap), u(root.m), res, pd, cw))
        alternate_h = self.h
        self.h = root.h
        try:
            return super().finalize(self.original_s, res, counts, maxcols, collect, trace)
        finally:
            self.h = alternate_h


# Stream

class Records:

    def __init__(self, packed, detector_count):
        self.packed = np.ascontiguousarray(packed, 'u1')
        self.detector_count = detector_count
        if self.packed.shape[1] != (detector_count + 7) // 8:
            raise ValueError('Unexpected detector record width')

    def __len__(self):
        return len(self.packed)

    def __getitem__(self, index):
        return np.unpackbits(self.packed[index], axis=-1, count=self.detector_count, bitorder='little')


# Engine

HERE = Path(__file__).resolve().parent

def engine_sparse(z, key):
    return csc_matrix((z[key + '_data'], z[key + '_indices'], z[key + '_indptr']), shape=tuple(z[key + '_shape']))


# Color bp

def coloring(h, permutation):
    masks = [0] * h.shape[1]
    colors = np.empty(h.shape[0], np.int32)
    for r in permutation:
        columns = h.indices[h.indptr[r]:h.indptr[r + 1]]
        used = 0
        for v in columns:
            used |= masks[v]
        bit = used + 1 & ~used
        colors[r] = bit.bit_length() - 1
        for v in columns:
            masks[v] |= bit
    order = np.argsort(colors, kind='stable').astype(np.int32)
    counts = np.bincount(colors)
    for rows in np.split(order, np.cumsum(counts)[:-1]):
        cols = h[rows].indices
        if np.unique(cols).size != len(cols):
            raise ValueError('Checks in a color touch the same variable')
    return (order, counts)

@lru_cache(None)
def kernels(bounded):
    import cupy as cp
    source = kernel_text('colored.cu')
    module = cp.RawModule(code=source, options=('--std=c++11', f'-DLIMIT_MESSAGES={int(bounded)}'))
    return {name: module.get_function(name) for name in ('sum_product', 'min_sum', 'reset', 'decision')}

class Bundle:

    def __init__(self, h, weights, spec, bounded):
        import cupy as cp
        _, iterations, sp, tau, order_seed, cap = spec
        permutation = np.arange(h.shape[0]) if not order_seed else np.random.default_rng(order_seed).permutation(h.shape[0])
        order, counts = coloring(h, permutation)
        self.schedule = counts
        n, E = (h.shape[1], h.nnz)
        self.state = (cp.asarray(h.indptr), cp.asarray(h.indices), cp.asarray(order), cp.asarray(weights), cp.empty((cap // 32, E, 32), cp.float16), cp.empty((cap // 32, n, 32), cp.float32))
        ptr, col, order, wt, message, post = self.state
        self.correction = cp.empty((n, cap), cp.uint8)
        self.synd = cp.zeros((h.shape[0], cap), cp.uint8)
        self.lanes = cp.arange(cap, dtype=cp.int64)
        if not np.isfinite(weights).all():
            raise ValueError('Nonfinite channel LLR')
        k = kernels(bounded)
        stream = cp.cuda.Stream(non_blocking=True)
        cp.cuda.Stream.null.synchronize()
        scalar = [np.int32(n), np.int32(E), np.int32(cap)]
        starts = np.r_[0, np.cumsum(counts)[:-1]].astype(np.int32)
        with stream:
            stream.begin_capture()
            message.fill(0)
            k['reset'](((n * cap + 255) // 256,), (256,), (wt, post, np.int32(n), np.int32(n * cap)))
            for it in range(iterations):
                kernel = k['sum_product' if it < sp else 'min_sum']
                alpha = np.float32(0.99 * (1 - np.exp(-(it + 1) / tau)))
                for off, count in zip(starts, counts):
                    kernel((int(count), cap // 32), (32, 16), (ptr, col, order, self.synd, off, *scalar, alpha, message, post))
            k['decision'](((n * cap + 255) // 256,), (256,), (post, self.correction, np.int32(n), np.int32(cap)))
            self.graph = stream.end_capture()


# Z regional

@lru_cache(maxsize=1)
def geometry():
    path = Path(__file__).resolve().parent / 'models' / 'Z_surgery_regions.npz'
    if not path.is_file():
        path = Path(__file__).resolve().parent / 'data' / path.name
    with np.load(path) as data:
        return (data['region'].astype('i'), data['mean'].astype('f'), data['sd'].astype('f'))

def routes(weights, readout):
    region, mean, sd = geometry()
    if len(region) != len(weights):
        raise ValueError('Z surgery partition does not fit the graph')
    return [np.arange(len(region) + 1, dtype='i'), region, weights, np.asarray(readout, 'u1'), mean, sd]

def needs_audit(excess, readouts):
    """An unusually costly window can be ambiguous even with few readout faults."""
    return (excess >= 3.5) | (excess >= 3.0) & (readouts >= 7)

class ZRegionalReview:

    def __init__(self, solver, probabilities):
        self.graph = solver.h
        self.logical = solver.l
        self.weights = solver.w
        self.probabilities = probabilities
        self.region, self.mean, self.sd = geometry()
        self.readout = np.diff(self.graph.indptr) == 2
        self.windows = {}

    def window(self, k):
        if k not in self.windows:
            columns = np.flatnonzero(np.isin(self.region, k)).astype('i')
            subgraph = self.graph[:, columns]
            rows = np.unique(subgraph.indices)
            checks = subgraph[rows].tocsc()
            p = self.probabilities[columns]
            reliability = np.exp(checks @ np.log1p(-2 * p))
            reliability = 2 * np.arctanh(np.clip(reliability, 0, 0.998))
            local = Completion(checks, self.logical[:, columns], self.weights[columns])
            self.windows[k] = (columns, local, reliability, p)
        return self.windows[k]

    def screen(self, syndromes, proposed):

        def review(entry):
            index, word = entry
            return (index, word, self.refine(syndromes[index], word, quick=True))
        if len(proposed) < 8:
            return [review(entry) for entry in proposed.items()]
        for k in range(9):
            self.window((k,))
        with ThreadPoolExecutor(max_workers=4) as pool:
            return list(pool.map(review, proposed.items()))

    def refine(self, syndrome, word, quick=False):
        costs = np.bincount(self.region[word], weights=self.weights[word], minlength=9)
        scores = (costs - self.mean) / self.sd
        readouts = np.bincount(self.region[word[self.readout[word]]], minlength=9)
        selected = needs_audit(scores, readouts)
        for k in np.flatnonzero(selected):
            k = int(k)
            word = self.search(syndrome, word, (k,), k, quick)
            if not quick:
                for neighbor in (k - 1, k + 1):
                    weight = self.weights[word[self.region[word] == k]].sum(dtype=float)
                    if (weight - self.mean[k]) / self.sd[k] < 8.0:
                        break
                    if 0 <= neighbor < 9:
                        span = tuple(sorted((k, neighbor)))
                        word = self.search(syndrome, word, span, k, quick=False)
        return word

    def search(self, syndrome, word, span, hot, quick):
        columns, local, reliability, probabilities = self.window(span)
        selected = np.isin(self.region[word], span)
        inside = np.searchsorted(columns, np.sort(word[selected])).astype('i')
        target = np.asarray(local.h[:, inside].sum(axis=1)).ravel().astype('u1') & 1
        best = inside
        best_cost = local.w[inside].sum(dtype=float)

        def consider(candidate):
            nonlocal best, best_cost
            cost = local.w[candidate].sum(dtype=float)
            if cost < best_cost - 1e-05:
                response = np.asarray(local.h[:, candidate].sum(axis=1)).ravel().astype('u1') & 1
                if np.array_equal(response, target):
                    best, best_cost = (candidate, cost)

        def fit(order, widths):
            for width in widths:
                shortlist = order[:width]
                candidates = np.r_[shortlist, np.setdiff1d(inside, shortlist)].astype('i')
                answer = local.attempt(target, candidates, limit=12)
                if answer is not None:
                    consider(answer[0])
        score = local.w + local.h.T @ ((1.0 - 2.0 * target) * reliability)
        widths = (96, 192, 384, 768)
        rank = np.argsort(score, kind='stable')
        fit(rank, (768,) if quick else widths)
        hot_columns = self.region[columns] == hot

        def excess():
            spent = local.w[best[hot_columns[best]]].sum(dtype=float)
            return (spent - self.mean[hot]) / self.sd[hot]
        if quick and excess() >= 2.75:
            fit(rank, (1536,))
        if quick and excess() >= 3.0 and (excess() >= 5.0 or len(np.setxor1d(inside, best, assume_unique=True)) >= 10):
            from ldpc import BpDecoder
            subset = np.union1d(rank[:3072], inside)
            matrix = local.h[:, subset]
            rows = np.unique(matrix.indices)
            decoder = BpDecoder(matrix[rows].tocsc(), error_channel=probabilities[subset].tolist(), max_iter=8, bp_method='minimum_sum', ms_scaling_factor=0.75, schedule='serial', omp_thread_count=1, input_vector_type='syndrome')
            tentative = decoder.decode(target[rows])
            if decoder.converge:
                consider(subset[np.flatnonzero(tentative)])
            order = subset[np.argsort(decoder.log_prob_ratios, kind='stable')]
            fit(order, widths)
        if not quick:
            from ldpc import BpDecoder
            schedules = (('minimum_sum', 0.75, 40), ('minimum_sum', 0.7, 30), ('product_sum', 1.0, 25), ('minimum_sum', 0.55, 60), ('minimum_sum', 0.85, 45), ('product_sum', 1.0, 16))
            for attempt, (method, scale, iterations) in enumerate(schedules):
                if attempt and excess() < 7.0:
                    break
                decoder = BpDecoder(local.h, error_channel=probabilities.tolist(), max_iter=iterations, bp_method=method, ms_scaling_factor=scale, schedule='serial', omp_thread_count=1, input_vector_type='syndrome')
                consider(np.flatnonzero(decoder.decode(target)).astype('i'))
                fit(np.argsort(decoder.log_prob_ratios, kind='stable'), widths)
        if best is inside:
            return word
        replacement = np.union1d(word[~selected], columns[best])
        full = np.asarray(self.graph[:, replacement].sum(axis=1)).ravel().astype('u1') & 1
        if not np.array_equal(full, syndrome):
            raise ValueError('Z regional correction fails the original detector equations')
        return replacement


# Complete

class Completion:

    def __init__(self, h, l, weights):
        self.h = h
        self.l = l
        self.w = np.asarray(weights, 'f')
        lib = library('affine.cpp')
        self.lib = lib
        self.solve = lib.affine
        P = ctypes.c_void_p
        I = ctypes.c_int
        self.solve.argtypes = [I, I, P, P, P, P, P, I, P, P, I]
        self.masks = np.zeros(h.shape[1], '<u8')
        for r, row in enumerate(l.tocsr()):
            self.masks[row.indices] |= np.uint64(1) << np.uint64(r)

    def attempt(self, s, cand, limit=13):
        cand = np.ascontiguousarray(cand, dtype='i')
        flags = np.zeros(len(cand), 'u1')
        stats = np.zeros(4, 'i')
        p = lambda x: x.ctypes.data
        ok = self.solve(*self.h.shape, *map(p, (self.h.indptr, self.h.indices, self.w, s, cand)), len(cand), p(flags), p(stats), limit)
        if not ok:
            return None
        word = cand[flags != 0]
        if not np.array_equal(np.asarray(self.h[:, word].sum(axis=1)).ravel().astype('u1') & 1, s):
            raise ValueError('Affine syndrome mismatch')
        return (word, stats)


# Rowdeep

class RowDeep:

    def __init__(self, basis, graph, meter, batch=64):
        self.basis = basis
        self.batch = batch
        self.meter = meter
        with np.load(graph) as z:
            h, l = (engine_sparse(z, 'h'), engine_sparse(z, 'l'))
            p = z['probabilities']
            self.weights = np.log((1 - p) / p).astype('f')
        self.completion = Completion(h, l, self.weights)
        self.graphs = [h.tocsr()]
        if basis == 'X':
            with np.load(graph.parent.parent / 'detector_xor_temporal_graph/sparse_matrices.npz') as z:
                self.graphs.append(engine_sparse(z, 'h').tocsr())
                self.transform = engine_sparse(z, 'row_transform').tocsr()
        else:
            with np.load(graph.with_name('independent_rows.npz')) as z:
                self.transform = z['degree_rows']
            self.graphs.append(h[self.transform].tocsr())
        self.bundles = {}

    def decode(self, syndrome, collect=True):
        s = np.asarray(syndrome, dtype='u1')
        n = len(s)
        lists = [[] for _ in s]
        offered = [[] for _ in s]
        alt = (self.transform @ s.T).T.astype('u1') & 1 if self.basis == 'X' else s[:, self.transform]
        variants = ((0, 1.0, 12, 8, 1.8, 0), (1, 1.0, 22, 12, 2.5, 17), (0, 2.5, 25, 10, 3.3, 9973), (1, 4.0, 40, 10, 3.0, 723), (0, 1.0, 48, 14, 3.8, 313))
        for k, (view, factor, niter, sp, tau, order) in enumerate(variants):
            if k not in self.bundles:
                weight = self.weights.copy()
                if self.meter is not None:
                    weight[self.meter] *= factor
                self.bundles[k] = Bundle(self.graphs[view], weight, ('row', niter, sp, tau, order, self.batch), True)
            model = self.bundles[k]
            model.synd.fill(0)
            model.synd[:, :n] = cp.asarray(s.T if not view else alt.T)
            model.graph.launch()
            post = model.state[-1].transpose(0, 2, 1).reshape(self.batch, -1)[:n]
            width = 1200
            c = cp.argpartition(post, width, axis=1)[:, :width]
            val = cp.take_along_axis(post, c, axis=1)
            ranked = cp.take_along_axis(c, cp.argsort(val, axis=1), axis=1).get()
            degrees = cp.sum(post < 0, axis=1).get()
            for j, ids in enumerate(ranked):
                lists[j].append(ids.astype('i'))
                if degrees[j] < width:
                    w = ids[:degrees[j]].astype('i')
                    res = np.asarray(self.completion.h[:, w].sum(axis=1)).ravel().astype('u1') & 1
                    if np.array_equal(res, s[j]):
                        offered[j].append(w)
        words = np.zeros(n, '<u8')
        costs = np.zeros(n, 'u4')
        tier = np.zeros(n, 'u1')
        witness = {}
        self.shortlists = []
        for j in range(n):
            score = np.full(len(self.weights), 5000, 'i')
            for ids in lists[j]:
                score[ids] = np.minimum(score[ids], np.arange(len(ids), dtype='i'))
            order = np.argsort(score, kind='stable').astype('i')
            self.shortlists.append(order[score[order] < 5000].tolist())
            for width in (256, 512, 1024, 2048):
                cb = self.completion.attempt(s[j], order[:width], limit=14)
                if cb is not None:
                    offered[j].append(cb[0])
            if not offered[j]:
                continue
            best = min(offered[j], key=lambda w: self.weights[w].sum())
            c = np.unique(np.concatenate(offered[j]))
            opt = self.completion.attempt(s[j], c[np.argsort(score[c])], limit=18)
            if opt is not None and self.weights[opt[0]].sum() < self.weights[best].sum():
                best = opt[0]
            witness[j] = best
            tier[j] = 6
            words[j] = np.bitwise_xor.reduce(self.completion.masks[best], initial=np.uint64(0))
            costs[j] = round(self.weights[best].sum() * 256)
        return (tier, words, costs, [], witness)


# Fallback

class Fallback:

    def __init__(self, basis, graph, meter, batch=32, column=None, root=None):
        self.batch = batch
        self.root = root
        self.rescue = None
        self.column = column if column is not None else Deep(basis, graph, meter, batch)
        self.row = RowDeep(basis, graph, meter, batch)
        self.solver = self.column.completion
        self.regional = None
        self.z_regional = None
        if basis == 'X':
            with np.load(graph) as z:
                self.regional = RegionalReview(self.solver.h, self.solver.w, self.solver.masks, z['probabilities'], meter)
            self.regional.deferred = getattr(root, 'defer_competition', False)
        else:
            with np.load(graph) as data:
                self.z_regional = ZRegionalReview(self.solver, data['probabilities'])

    def decode(self, syndromes, collect=True, previous=None):
        self.requests = {}
        a = self.column.decode(syndromes, True)
        b = self.row.decode(syndromes, True)
        channels = self.solver.w.copy()
        n = len(channels)
        B = len(syndromes)
        pred = np.zeros(B, '<u8')
        cost = np.zeros(B, 'u4')
        tier = np.zeros(B, 'u1')
        witness = {}
        for i, s in enumerate(syndromes):
            proposals = [out[4][i] for out in (a, b) if i in out[4]]
            first = np.full(n, 10000000, 'i')
            aggregate = first.copy()
            for model in (self.column, self.row):
                ids = np.asarray(model.shortlists[i], 'i')
                idx = np.arange(len(ids), dtype='i')
                first[ids] = np.minimum(first[ids], idx)
                aggregate[ids] -= len(ids) - idx
            order = np.lexsort((aggregate, first)).astype('i')
            for k in (256, 512, 1024, 2048):
                sol = self.solver.attempt(s, order[:k], limit=15)
                if sol is not None:
                    proposals.append(sol[0])
            ranked = order[first[order] < 10000000]
            best = extend(self.solver, s, ranked, first, proposals)
            if best is None and self.root is not None:
                if self.rescue is None:
                    self.rescue = QuotientRescue(self.root)
                fields = [g.state[-1].transpose(0, 2, 1).reshape(self.batch, -1)[i].get() for g in self.row.bundles.values()]
                fields.append(self.column.belief[i].get())
                best = self.rescue.solve(np.ascontiguousarray(s), fields)
            if previous is not None:
                earlier = [w for w in previous[i] if w is not None]
                if earlier:
                    if best is not None:
                        earlier.insert(0, best)
                    best = extend(self.solver, s, ranked, first, earlier)
            if best is None:
                continue
            if self.regional is not None:
                best = self.regional.refine(s, best)
                if self.regional.pending_region is not None:
                    self.requests[i] = (self.regional.pending_region, best)
            if self.z_regional is not None:
                best = self.z_regional.refine(s, best)
            tier[i] = 7
            pred[i] = np.bitwise_xor.reduce(self.solver.masks[best], initial=np.uint64(0))
            cost[i] = round(channels[best].sum() * 256)
            if collect:
                witness[i] = best
        return (tier, pred, cost, [], witness)


# Deep

class Deep(Decoder):

    def __init__(self, basis, graph, meter, batch=32):
        with np.load(graph) as z:
            n = int(z['h_shape'][1])
        super().__init__(basis, cap=n, batch=batch, graph=graph, meter=meter)
        self.base_weights = self.orig.get()
        self.pool[:] = cp.arange(n, dtype='i')[None, :]
        self.last_info = {}

    def decode(self, syndrome, collect=True):
        syn = cp.asarray(syndrome, dtype='u1', order='C')
        B, m = syn.shape
        n = self.n
        u = np.int32
        counts = cp.full(B, n, 'i')
        zeros = cp.zeros(B, 'i')
        done = cp.zeros(B, 'u1')
        s = syn.get()
        lists = [[] for _ in range(B)]
        choices = [[] for _ in range(B)]
        a = cp.empty((B, m), 'i')
        b = cp.empty_like(a)
        tiles = (n * 8 + 255) // 256
        for member, (factor, damp, noise, jitter) in enumerate(((1.0, 0.22, 0.00012, 0.0), (2.8, 0.38, 0.00015, 0.08), (1.35, 0.52, 0.0005, 0.22), (4.0, 0.45, 0.0003, 0.16))):
            w = self.base_weights.copy()
            if self.meter is not None:
                w[self.meter] *= factor
            w *= np.random.default_rng(41 + member).uniform(1 - jitter, 1 + jitter, n).astype('f')
            prior = cp.asarray(w)
            a.fill(0)
            b.fill(0)
            self.init((tiles, B), (256,), (self.ptr, self.idx, prior, self.pool, counts, done, u(n), u(m), a, self.cavity, zeros))
            for it in range(1, 43):
                for group in range(4):
                    g = (group + member) % 4
                    self.step((tiles, B), (256,), (self.ptr, self.idx, prior, self.pool, counts, done, syn, u(n), u(m), a, b, self.cavity, np.float32(0.98 * (1 - np.exp(-it / 2.0))), np.float32(noise), self.word, self.belief, u(g), u(4), np.float32(damp)))
                    self.integrate(((B * m + 255) // 256,), (256,), (a, b, u(B * m)))
                if it in (5, 12, 24, 42):
                    k = 1024
                    sub = self.belief[:B]
                    cand = cp.argpartition(sub, k, axis=1)[:, :k]
                    score = cp.take_along_axis(sub, cand, axis=1)
                    order = cp.argsort(score, axis=1)
                    ids = cp.take_along_axis(cand, order, axis=1).get()
                    deg = cp.sum(sub < 0, axis=1).get()
                    for j in range(B):
                        lists[j].append(ids[j].astype('i'))
                        if deg[j] < k:
                            wd = ids[j, :deg[j]].astype('i')
                            response = np.asarray(self.completion.h[:, wd].sum(axis=1)).ravel().astype('u1') & 1
                            if np.array_equal(response, s[j]):
                                choices[j].append(wd)
        words = np.zeros(B, '<u8')
        cost = np.zeros(B, 'u4')
        tier = np.zeros(B, 'u1')
        witness = {}
        stats = []
        self.shortlists = []
        for j in range(B):
            rankings = np.full(n, 2000, 'i')
            for ids in lists[j]:
                rankings[ids] = np.minimum(rankings[ids], np.arange(len(ids), dtype='i'))
            joint = np.argsort(rankings, kind='stable').astype('i')
            self.shortlists.append(joint[rankings[joint] < 2000][:6000].tolist())
            for k in (256, 512, 1024, 2048):
                r = self.completion.attempt(s[j], joint[:k], limit=15)
                if r is not None:
                    choices[j].append(r[0])
            if choices[j]:
                best = min(choices[j], key=lambda c: float(np.sum(self.base_weights[c])))
                cols = np.unique(np.concatenate(choices[j]))
                order = np.argsort(rankings[cols], kind='stable')
                blend = self.completion.attempt(s[j], cols[order], limit=18)
                if blend is not None and self.base_weights[blend[0]].sum() < self.base_weights[best].sum():
                    best = blend[0]
                tier[j] = 5
                words[j] = np.bitwise_xor.reduce(self.completion.masks[best], initial=np.uint64(0))
                cost[j] = round(np.sum(self.base_weights[best]) * 256)
                witness[j] = best
            stats.append(len(choices[j]))
        return (tier, words, cost, [min(stats), max(stats)], witness)


# Interface

@lru_cache(maxsize=1)
def _regional_model(graph):
    with np.load(graph) as data:
        checks, logicals = engine_sparse(data, 'h'), engine_sparse(data, 'l')
        probabilities = data['probabilities']
    weights = np.log((1 - probabilities) / probabilities).astype('f')
    completion = Completion(checks, logicals, weights)
    return ZRegionalReview(completion, probabilities), completion.masks


def _regional_chunk(graph, packed, detector_count, entries):
    review, masks = _regional_model(graph)
    syndromes = Records(packed, detector_count)
    changes = []
    for row, (shot, support) in enumerate(entries):
        improved = review.refine(syndromes[row], support, quick=True)
        if improved is not support:
            changes.append((shot, np.bitwise_xor.reduce(masks[improved], initial=np.uint64(0))))
    return changes


def _finish_regional(block):
    tiers, words, jobs = block
    for job in jobs:
        for shot, logical in job.result():
            words[shot] = logical
    return tiers, words


def predict(records, directory, basis, *, parallel_regions=None):
    """Set parallel_regions=True in a spawn-safe script to use CPU workers."""
    graph = directory / 'selected_graph/sparse_matrices.npz'
    meta = graph.with_name('compact_metadata.npz')
    with np.load(meta) as data:
        selected = data['selected_detector_indices']
    meter = None
    front = Economy(basis, graph, meter)
    front.primary.defer_competition = basis == 'X'
    # The package CLI has a guarded main. Imported callers can opt in after bootstrap.
    if parallel_regions is None:
        main_file = getattr(sys.modules['__main__'], '__file__', '')
        parallel_regions = bool(main_file) and Path(main_file).resolve() == HERE.parents[1] / 'decode.py'
    parallel = len(records) >= 65536 and parallel_regions and not multiprocessing.current_process().daemon
    pool = None
    pending = deque()
    try:
        for start in range(0, len(records), 262144):
            packed = pack_detector_columns(records[start:start + 262144], selected)
            block = Records(packed, len(selected))
            regional = {} if parallel else None
            tiers, words, _, _, _ = front.decode(block, regional_reviews=regional)
            if front.review_requests:
                raise ValueError('Unexpected Z upstream review')
            jobs = []
            if regional:
                if pool is None:
                    pool = ProcessPoolExecutor(max_workers=8, mp_context=multiprocessing.get_context('spawn'))
                entries = list(regional.items())
                for offset in range(0, len(entries), 256):
                    chunk = entries[offset:offset + 256]
                    rows = [shot for shot, _ in chunk]
                    jobs.append(pool.submit(_regional_chunk, graph, packed[rows], len(selected), chunk))
            pending.append((tiers, words, jobs))
            if not jobs or len(pending) >= 2:
                yield _finish_regional(pending.popleft())
        while pending:
            yield _finish_regional(pending.popleft())
    finally:
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
