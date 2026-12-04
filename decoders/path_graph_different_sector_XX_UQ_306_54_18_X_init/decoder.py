"""Different-sector XX surgery, X basis."""
from __future__ import annotations

from collections import Counter
from collections import defaultdict
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from decimal import Decimal, localcontext
from functools import cached_property
from functools import lru_cache
from functools import reduce
from hashlib import sha256
from itertools import combinations
from itertools import product
from math import comb
from operator import or_
from operator import xor
from pathlib import Path
from scipy import sparse
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.optimize import linprog
from scipy.sparse import csc_matrix
from scipy.sparse.csgraph import connected_components
from scipy.special import expit
from scipy.special import logsumexp
from scipy.stats import binom
from time import perf_counter
from types import SimpleNamespace
import base64
import ctypes
import hashlib, subprocess, tempfile
import operator
import cupy as cp
import json, time
import heapq
import math
from circuit_io import pack_detector_columns
import numpy as np
import scipy.sparse as sp
import traceback
import zlib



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
        self.lib = native_library('affine.cpp', 'listfit.cpp')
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

class cascade_Cascade:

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
        self.column = None
        self.tertiary = None

    def decode(self, syndrome, collect=False):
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
        proposed = [None] * n
        rivals = {}
        held_for_screen = {}
        conditional_windows = {}
        self.review_requests = {}
        if self.basis == 'X' and getattr(self.primary, 'defer_competition', False):
            count_guard = guard()
            self.review_requests = ReviewRequests(tier, collect)
            region_screen = physical_rivals()
        else:
            region_screen = None

        def screen_accepted(ids, raw, length, eligible, check_mixed=True):
            if region_screen is None:
                return
            high, deepen = count_guard.check(raw, length, eligible)
            raised = high[high != 0]
            if len(raised):
                self.review_requests.elevated += np.bincount(raised, minlength=512)
            for i in np.flatnonzero(deepen | np.where(tier[np.asarray(ids)] == 6, high, 0)):
                index = int(ids[i])
                mask = int(deepen[i] | (high[i] if tier[index] == 6 else 0))
                old_mask = conditional_windows.get(index, (0, None))[0]
                conditional_windows[index] = (mask | old_mask, raw[i, :length[i]].copy())
            if check_mixed:
                nearby = region_screen.screen(raw, length, eligible)
                for i in np.flatnonzero(nearby >= 0):
                    index = int(ids[i])
                    region = int(nearby[i])
                    prior = self.review_requests.get(index)
                    other = int(prior[0]) if prior is not None and int(prior[0]) != region else -1
                    self.review_requests[index] = (region, raw[i, :length[i]].copy(), 'competitor', other)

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

        def review_accepted(index, word, excess, position):
            if self.basis != 'X' or excess < 3.0 or self.middle.margin[position] >= 80.0:
                return
            if not getattr(self.primary, 'defer_competition', False):
                return
            regional = geometry()
            region = int(np.argmin(regional.gaps(word)))
            if float(regional.region_costs[word, region].sum()) > regional.review_cost[region]:
                self.review_requests[int(index)] = (region, word, 'screened')
        for j in range(0, n, self.primary.batch):
            end = min(n, j + self.primary.batch)
            t, p, c, _, _ = self.primary.decode(s[j:end], collect=False)
            self.raw_tiers[j:end] = t
            self.raw_predictions[j:end] = p
            raw, lens = self.primary.last_words
            _, _, _, z, m, d, r = self.primary.last
            safe = (t > 0) & ((m < 14) & (z < 2.5) if self.basis == 'X' else d <= 7)
            original_clean[j:end] = safe
            if self.basis == 'X':
                root_margin[j:end] = self.primary.finish.margins(raw, lens)
                safe = (t > 0) & (m <= 8) & (z < 2.5) & (root_margin[j:end] >= 96.0)
            screen_accepted(np.arange(j, end), raw, lens, safe, check_mixed=False)
            accepted = np.flatnonzero(safe)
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
                    accepted = (tt > 0) & (agrees | ~has_prior & (d <= 3))
                screen_accepted(ids, raw, lens, accepted)
                keys = ids[accepted]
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
                                if region_screen is not None:
                                    held_for_screen[int(k)] = w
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
        if self.middle is not None:
            for off in range(0, len(middle_ids), self.middle.cap):
                ids = middle_ids[off:off + self.middle.cap]
                ww, p, c, z, met, votes, nav, conflict = self.middle.review(np.ascontiguousarray(s[ids]), [proposed[i] for i in ids])
                new_conflicts(self.middle, ids)
                safe = (votes == 2) & ~conflict & np.array([int(k) not in rivals for k in ids])
                if self.basis == 'X':
                    safe &= (met < 14) & ((z < 3.5) | (met < 10)) & (self.middle.margin >= 60.0)
                self.review_stats[0] += int(np.sum(votes != 2))
                self.review_stats[1] += int(np.sum(conflict))
                self.review_stats[2] += int(np.sum((votes == 2) & ~conflict & ~safe))
                mid_votes[ids] = votes
                midpred[ids] = p
                for i, k in enumerate(ids):
                    proposed[k] = ww[i]
                    if safe[i]:
                        tier[k] = 3
                        if region_screen is not None:
                            held_for_screen[int(k)] = ww[i]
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
                thirdvotes[ids] = votes
                thirdpred[ids] = p
                self.review_stats[3] += int(np.sum(votes != 2))
                self.review_stats[4] += int(np.sum(conflict))
                self.review_stats[5] += int(np.sum(safe))
                for i, k in enumerate(ids):
                    proposed[k] = ww[i]
                    if safe[i]:
                        tier[k] = 4
                        if region_screen is not None:
                            held_for_screen[int(k)] = ww[i]
                        review_accepted(k, ww[i], z[i], i)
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
                safe = (votes >= 1) & ~conflict & (row_votes >= 1) & (votes + row_votes >= 3) & ((met < 14) & (z < 3.8) if self.basis == 'X' else True) & np.array([int(k) not in rivals for k in ids])
                if self.basis == 'X':
                    safe &= self.middle.margin >= 55.0
                for i, k in enumerate(ids):
                    if ww[i] is not None:
                        proposed[k] = ww[i]
                    if safe[i]:
                        tier[k] = 5
                        if region_screen is not None:
                            held_for_screen[int(k)] = ww[i]
                        review_accepted(k, ww[i], z[i], i)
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
                t, p, c, _, w = self.fallback.decode(s[ids], collect or region_screen is not None, previous=[[proposed[i]] + [w for _, w in rivals.get(int(i), {}).values()] for i in ids])
                tier[ids] = np.where(t > 0, 6, 0).astype('u1')
                self.review_requests.update({int(ids[i]): value for i, value in self.fallback.requests.items()})
                words[ids] = p
                cost[ids] = c
                if region_screen is not None:
                    held_for_screen.update({int(ids[i]): value for i, value in w.items()})
                    regional = self.fallback.regional
                    for i, support in w.items():
                        costs = np.asarray(regional.region_costs[support].sum(axis=0)).ravel()
                        regions = np.flatnonzero(costs > regional.upper_cost)
                        if len(regions):
                            conditional_windows[int(ids[i])] = (sum((1 << int(k) for k in regions)), support)
                if collect:
                    witness.update({int(ids[i]): v for i, v in w.items()})
        if held_for_screen:
            keys = list(held_for_screen)
            for start in range(0, len(keys), 256):
                chunk = keys[start:start + 256]
                supports = [held_for_screen[k] for k in chunk]
                length = np.asarray([len(w) for w in supports], 'i')
                packed = np.zeros((len(chunk), int(length.max())), 'i')
                for i, w in enumerate(supports):
                    packed[i, :len(w)] = w
                screen_accepted(chunk, packed, length, np.ones(len(chunk), 'u1'))
        for index, (mask, support) in conditional_windows.items():
            request = self.review_requests.get(index)
            if request is None:
                region = (mask & -mask).bit_length() - 1
                request = (region, support, 'conditional-window')
            defaults = ('standard', -1)
            self.review_requests[index] = (*request, *defaults[len(request) - 2:], mask)
        self.rival_count = len(rivals)
        stamp()
        return (tier, words, cost, [len(second_ids), len(middle_ids), len(third_ids), len(column_ids), len(hard), self.review_stats, self.stage_times], witness)


# Economy

class Economy(cascade_Cascade):

    def __init__(self, basis, graph, meter):
        super().__init__(basis, graph, meter, primary=Incremental, middle=EconomicalReview)


# Physical search

class PhysicalSearch:

    def __init__(self, model, path):
        self.regions = []
        with np.load(path) as data:
            regions, ptr, columns = (data[k] for k in ('region', 'ptr', 'columns'))
        assert ptr[0] == 0 and ptr[-1] == len(columns) and (len(ptr) == len(regions) + 1)
        for region in range(len(model.windows)):
            directions = []
            for i in np.flatnonzero(regions == region):
                delta = columns[ptr[i]:ptr[i + 1]]
                assert len(delta) and np.all(np.diff(delta) > 0)
                syndrome = np.asarray(model.graph[:, delta].sum(axis=1)).ravel().astype('u1') & 1
                if syndrome.any():
                    raise ValueError('A physical search direction has nonzero detector syndrome')
                directions.append(delta)
            all_cols = np.concatenate(directions)
            directions_by_column = sparse.csc_matrix((model.weights[all_cols].astype(float), (np.repeat(np.arange(len(directions)), [len(w) for w in directions]), all_cols)), shape=(len(directions), len(model.weights)))
            cost = np.asarray(directions_by_column.sum(axis=1)).ravel()
            self.regions.append((directions, directions_by_column, cost))

    def descend(self, word, region):
        directions, weights, cost = self.regions[region]
        best = np.asarray(word, dtype='i')
        for _ in range(12):
            changes = cost - 2 * np.asarray(weights[:, best].sum(axis=1)).ravel()
            k = int(np.argmin(changes))
            if changes[k] >= -1e-05:
                break
            best = np.setxor1d(best, directions[k])
        return best

@lru_cache(maxsize=1)
def search():
    return PhysicalSearch(geometry(), Path(__file__).resolve().parent / 'models' / 'X_physical_moves.npz')


# Readout guard

class ReviewRequests(dict):

    def __init__(self, tiers, collect):
        super().__init__()
        self.tiers = tiers
        self.collect = collect
        self.elevated = np.zeros(512, dtype='i8')

class ReadoutGuard:

    def __init__(self, model):
        n = len(model.weights)
        self.regions = np.zeros(n, '<u2')
        for k, (columns, _, _) in enumerate(model.windows):
            self.regions[columns[model.meter[columns].astype(bool)]] |= np.uint16(1 << k)
        self.group = np.full(n, -1, 'i')
        self.sizes = np.diff(np.r_[model.starts, len(model.variables)]).astype('i')
        self.group[model.variables] = np.repeat(np.arange(len(self.sizes)), self.sizes)
        self.weights = model.weights.astype('d')
        self.base = np.add.reduceat(self.weights[model.variables], model.starts)
        self.transitions = np.ascontiguousarray(model.transitions, 'i')
        self.fn = native_library('sector_sum.cpp').check_readout_counts
        self.fn.argtypes = [ctypes.c_int] * 2 + [ctypes.c_void_p] * 12
        self.fn.restype = None

    def details(self, words, lengths, eligible):
        packed = np.ascontiguousarray(words, 'i')
        sizes = np.ascontiguousarray(lengths, 'i')
        on = np.ascontiguousarray(eligible, 'u1')
        high = np.zeros(len(sizes), 'i')
        deep = np.zeros_like(high)
        weak = np.zeros_like(high)
        assert packed.ndim == 2 and len(sizes) == len(packed) == len(on)
        assert np.all(sizes <= packed.shape[1])
        if len(sizes):
            arrays = (packed, sizes, on, self.regions, self.group, self.weights, self.base, self.sizes, self.transitions, high, deep, weak)
            self.fn(len(sizes), packed.shape[1], *(a.ctypes.data for a in arrays))
        return (high, deep, weak)

    def check(self, words, lengths, eligible):
        return self.details(words, lengths, eligible)[:2]

    def inspect_one(self, columns):
        w = np.asarray(columns, 'i')
        return tuple((int(a[0]) for a in self.details(w[None, :], [len(w)], [1])))

    def one(self, columns):
        return self.inspect_one(columns)[:2]

@lru_cache(maxsize=1)
def guard():
    return ReadoutGuard(geometry())


# Meter

class Meter:

    def __init__(self, geometry, w, logical):
        self.lib = native_library('meter.cpp')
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
        result = milp(costs, integrality=np.ones(len(costs), dtype='u1'), bounds=Bounds(0, np.r_[np.ones(len(candidates)), maximum[slack_rows]]), constraints=LinearConstraint(equations, rhs, rhs), options={'node_limit': 800 if opposite else 512, 'time_limit': 6.0 if opposite else 3.0 if width > 400 else 1.5, 'mip_rel_gap': 0.0})
        if result.x is None:
            return word
        new = candidates[result.x[:len(candidates)] > 0.5]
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
            self.routes = [np.zeros(self.n + 1, 'i'), np.empty(0, 'i'), np.empty(0, 'f'), np.zeros(self.n, 'u1'), np.zeros(9, 'f'), np.ones(9, 'f')]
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


# Conditional window

def word(model, columns):
    return int(np.bitwise_xor.reduce(model.logical[columns], initial=np.uint64(0)))

def readout_masses(model, columns):
    signed = model.weights.astype(float).copy()
    signed[columns] *= -1
    costs = np.add.reduceat(signed[model.variables], model.starts).reshape(9, 30)
    states = np.arange(8)
    values = np.full((9, 8), -np.inf)
    values[:, 0] = 0
    for j in range(28):
        other = np.take_along_axis(values, states ^ model.transitions[:, j, None], axis=1)
        values = np.logaddexp(values, other - costs[:, j, None])
    for j in range(2):
        values -= (states >> j & 1) * costs[:, 28 + j, None]
    return np.stack((logsumexp(values[:, :4], axis=1), logsumexp(values[:, 4:], axis=1)), axis=1)

def select(model, initial, proposals, votes):
    options = {}
    for cols in [initial, *proposals]:
        ordered = np.asarray(sorted(cols), dtype='i')
        options.setdefault(ordered.tobytes(), ordered)
    labels = {word(model, v) for v in options.values()}
    original = word(model, initial)
    if len(labels) == 1:
        return min(options.values(), key=lambda w: model.weights[w].sum(dtype=float))
    masses = {v: -np.inf for v in labels}
    unique_data = set()
    best = {}
    for v in options.values():
        label = word(model, v)
        weight = float(model.weights[v].sum(dtype=float))
        if label not in best or weight < best[label][0]:
            best[label] = (weight, v)
        key = v[~model.meter[v].astype(bool)].tobytes()
        if key in unique_data:
            continue
        unique_data.add(key)
        relative = readout_masses(model, v)
        for candidate in labels:
            delta = candidate ^ label
            if delta >> 9:
                continue
            bits = delta >> np.arange(9) & 1
            score = relative[np.arange(9), bits].sum() - weight
            masses[candidate] = float(np.logaddexp(masses[candidate], score))
    winner = max(sorted(labels), key=lambda v: (masses[v], v == original))
    threshold = 0.0 if (winner ^ original) >> 9 else np.log(1000.0)
    if (winner == original or (masses[winner] - masses[original] > threshold and (threshold == 0.0 or len(votes.get(winner, set())) >= 2))) and best[winner][0] <= best[original][0]:
        return best[winner][1]
    return best[original][1]

class WindowDecoder:

    def __init__(self, model, alternate, data=Path(__file__).resolve().parent / 'models'):
        self.model = model
        self.alternate = alternate.tocsc()
        self.cache = {}
        self.data = data
        self.posterior = None
        self.bp = native_library('window_bp.cpp').window_bp
        i, p, f = (ctypes.c_int, ctypes.c_void_p, ctypes.c_double)
        self.bp.argtypes = [i, i, p, p, p, p, i, f, f, i, ctypes.c_uint, f, p, p]
        self.bp.restype = i

    def matrices(self, region, overlap):
        key = (region, overlap)
        if key not in self.cache:
            m = self.model
            cols, h, _ = m.windows[region]
            if overlap:
                rows = np.diff(h.tocsr().indptr) > 0
                neighbors = np.asarray(m.graph.T @ rows.astype('i')).ravel() > 0
                cols = np.union1d(cols, np.flatnonzero(neighbors)).astype('i')
                h = m.graph[:, cols]
            masks = m.logical[cols]
            logical = csc_matrix((masks[None, :] >> np.arange(63, dtype=np.uint64)[:, None] & 1).astype('u1'))
            views = []
            for graph in (h, self.alternate[:, cols]):
                rows = graph.tocsr()
                view = rows[np.diff(rows.indptr) > 0].tocsr()
                views.append((view, np.ascontiguousarray(view.indptr, 'i'), np.ascontiguousarray(view.indices, 'i')))
            self.cache[key] = (cols, Completion(h, logical, m.weights[cols]), views)
        return self.cache[key]

    def review(self, syndrome, initial, region):
        m = self.model
        initial_cost = m.weights[initial].sum(dtype=float)
        proposals = []
        votes = {}
        rivals = {word(m, initial): initial}
        evidence = {}

        def solve(overlap, view, iterations, scale, damping, schedule, seed, jitter, factor, complete):
            if overlap not in evidence:
                cols, solver, views = self.matrices(region, overlap)
                inside = np.flatnonzero(np.isin(cols, initial))
                outside = np.setdiff1d(initial, cols[inside])
                local = syndrome ^ np.asarray(m.graph[:, outside].sum(axis=1)).ravel().astype('u1') & 1
                targets = [np.asarray(g[:, inside].sum(axis=1)).ravel().astype('u1') & 1 for g, _, _ in views]
                evidence[overlap] = (cols, solver, views, outside, local, targets)
            cols, solver, views, outside, local, targets = evidence[overlap]
            g, rp, rv = views[view]
            weights = np.ascontiguousarray(m.weights[cols] * np.where(m.meter[cols], factor, 1.0), 'd')
            best = np.empty(len(cols), 'd')
            end = np.empty_like(best)
            address = lambda a: a.ctypes.data
            residual = self.bp(*g.shape, address(rp), address(rv), address(targets[view]), address(weights), iterations, scale, damping, schedule, seed, jitter, address(best), address(end))
            supports = [np.flatnonzero(best < 0)] if not residual else []
            if residual and complete:
                for posterior in (best, end):
                    ranking = np.argsort(posterior, kind='stable').astype('i')
                    for width in (144, 256, 480, 800, 1400):
                        fit = solver.attempt(local, ranking[:width], limit=13)
                        if fit is not None:
                            supports.append(fit[0])
            for support in supports:
                physical = np.union1d(outside, cols[support])
                measured = np.asarray(m.graph[:, physical].sum(axis=1)).ravel().astype('u1') & 1
                if not np.array_equal(measured, syndrome):
                    raise ValueError('Regional correction failed the full detector check')
                label = word(m, physical)
                cost = m.weights[physical].sum(dtype=float)
                if cost <= initial_cost + 4 * np.log(1000.0):
                    votes.setdefault(label, set()).add(view)
                    if label not in rivals or cost < m.weights[rivals[label]].sum(dtype=float):
                        rivals[label] = physical
                if cost <= initial_cost:
                    proposals.append(physical)

        def enough(w):
            return len(votes.get(word(m, w), set())) == 2
        initial_hot = m.region_costs[initial, region].sum() > m.upper_cost[region]
        solve(False, 0, 30, 0.6, 0.2, 0, 0, 0.0, 1.35, False)
        solve(False, 1, 30, 0.8, 0.25, 1, 7, 0.0, 1.0, False)
        if not initial_hot and enough(initial) and (len(votes) == 1):
            return (select(m, initial, proposals, votes), True, list(rivals.values()))
        for overlap, view, it, a, damp, sched, seed, jitter, factor in ((True, 0, 36, 0.6, 0.2, 0, 0, 0.0, 1.35), (True, 1, 45, 0.75, 0.25, 1, 7, 0.0, 1.0), (False, 0, 45, 0.7, 0.35, 3, 11, 0.05, 1.35), (False, 1, 45, 0.75, 0.2, 2, 17, 0.1, 1.0), (True, 0, 80, 0.85, 0.3, 3, 23, 0.12, 1.15), (True, 1, 70, 0.55, 0.4, 3, 13, 0.15, 1.6)):
            solve(overlap, view, it, a, damp, sched, seed, jitter, factor, True)
        selected = select(m, initial, proposals, votes)
        return (selected, enough(selected), list(rivals.values()))

    def improve(self, syndrome, initial, region):
        return self.review(syndrome, initial, region)[0]

    def guard_regions(self, counts, syndrome, initial, mask, uncorroborated=False):
        m = self.model
        current = initial
        verified = {}
        reviews = []

        def signature(region):
            win = m.windows[region][0]
            return (word(m, current), np.intersect1d(current, win).tobytes())
        for _ in range(18):
            high, deep = counts.one(current)
            needed = mask | deep | (high if uncorroborated else 0)
            pending = [k for k in range(9) if needed & 1 << k and verified.get(k) != signature(k)]
            if not pending:
                return (current, True, reviews)
            costs = np.asarray(m.region_costs[current].sum(axis=0)).ravel() / m.upper_cost
            k = max(pending, key=lambda r: costs[r])
            old = word(m, current)
            current, agrees, alternatives = self.review(syndrome, current, k)
            new = word(m, current)
            after_high, after_deep, weak = counts.inspect_one(current)
            reviews.append((k, old, new, agrees))
            if weak & 1 << k or (not agrees and (new != old or (after_deep | (after_high if uncorroborated else 0)) & 1 << k)):
                if new != old or not np.array_equal(current, initial):
                    current, agrees, second = self.review(syndrome, current, k)
                    alternatives.extend(second)
                    reviews.append((k, new, word(m, current), agrees))
                if not agrees or counts.inspect_one(current)[2] & 1 << k:
                    if self.posterior is None:
                        self.posterior = WindowPosterior(m, self.data)
                    agrees = self.posterior.confirm(current, k, alternatives)
                    reviews.append((k, word(m, current), word(m, current), agrees, 'all-word posterior'))
                if not agrees:
                    return (current, False, reviews)
            verified[k] = signature(k)
            mask &= ~(1 << k)
        return (current, False, reviews)

@lru_cache(maxsize=1)
def decoder():
    path = ART / 'decoding/X/detector_xor_temporal_graph/sparse_matrices.npz'
    if sha(path.read_bytes()) != PINS['X']['alternate']:
        raise ValueError('X temporal graph differs from its circuit')
    with np.load(path) as z:
        alt = csc_matrix((z['h_data'], z['h_indices'], z['h_indptr']), shape=z['h_shape'])
    return WindowDecoder(geometry(), alt)


# Runtime

ROOT = Path(__file__).resolve().parent / 'models'

ART = ROOT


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
def native_library(*sources):
    temp = tempfile.TemporaryDirectory()
    binary = Path(temp.name) / 'search.so'
    subprocess.run(['c++', '-O3', '-std=c++17', '-shared', '-fPIC', '-pthread', *(kernel_path(n) for n in sources), '-o', binary], check=True)
    lib = ctypes.CDLL(str(binary))
    lib._build_directory = temp
    return lib


# Quotient rescue

def quotient_rescue_xor(values):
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
            q = quotient_rescue_xor((self.rowq[r] for r in rows))
            t = quotient_rescue_xor((self.rowm[r] for r in rows))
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
        target = quotient_rescue_xor((self.rowq[r] for r in rows))
        meter_target = quotient_rescue_xor((self.rowm[r] for r in rows))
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
            met = self.readout(qm ^ quotient_rescue_xor((self.cm[v] for v in delta)))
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
            rhs = target ^ quotient_rescue_xor((self.cq[v] for v in base))
            qm = meter_target ^ quotient_rescue_xor((self.cm[v] for v in base))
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


# Cpu referee

GROUP_SIZE = 3

def encode_packet(data):
    return base64.b64encode(zlib.compress(data)).decode('ascii')

def contracted_search(model, syndrome, word, region, width, *, constraint='opposite', meter_factor=1.0, time_limit=4.0):
    window, columns, checks = model.windows[region]
    inside = np.intersect1d(word, window)
    target = np.asarray(model.graph[:, inside].sum(axis=1)).ravel().astype('u1') & 1
    search_weights = model.weights[window] * np.where(model.meter[window], meter_factor, 1.0)
    score = search_weights + columns.T @ ((1.0 - 2.0 * target) * checks)
    order = window[np.argsort(score, kind='stable')[:width]]
    candidates = np.unique(np.r_[inside, order, window[model.meter[window]]])
    matrix = model.graph[:, candidates].tocsr()
    groups = np.arange(len(candidates))
    while True:
        degrees = np.diff(matrix.indptr)
        single, pair = (np.flatnonzero(degrees == 1), np.flatnonzero(degrees == 2))
        if not len(single) and (not len(pair)):
            break
        fixed = matrix.shape[1]
        a = np.r_[matrix.indices[matrix.indptr[single]], matrix.indices[matrix.indptr[pair]]]
        b = np.r_[np.full(len(single), fixed), matrix.indices[matrix.indptr[pair] + 1]]
        edges = sparse.csr_matrix((np.ones(len(a), 'u1'), (a, b)), shape=(fixed + 1, fixed + 1))
        count, labels = connected_components(edges, directed=False)
        fixed_group = labels[-1]
        ids = labels[:-1].copy()
        ids[labels[:-1] > fixed_group] -= 1
        ids[labels[:-1] == fixed_group] = -1
        groups = np.r_[ids, -1][groups]
        coo = matrix.tocoo()
        col = ids[coo.col]
        keep = col >= 0
        matrix = sparse.csr_matrix((coo.data[keep], (coo.row[keep], col[keep])), shape=(matrix.shape[0], count - 1))
        matrix.data &= 1
        matrix.eliminate_zeros()
        matrix = matrix[np.diff(matrix.indptr) > 0]
    valid = groups >= 0
    if not np.any(valid):
        return word
    current = np.isin(candidates, inside)
    weights = model.weights[candidates] * np.where(model.meter[candidates], meter_factor, 1.0)
    signed = np.where(current, -weights, weights)
    costs = np.bincount(groups[valid], weights=signed[valid], minlength=matrix.shape[1])
    bit = (model.logical[candidates] >> np.uint64(region) & 1).astype('u1')
    opposite = np.bincount(groups[valid], weights=bit[valid], minlength=matrix.shape[1]).astype('i') & 1
    assert constraint in ('any', 'same', 'opposite')
    if constraint == 'opposite' and (not np.any(opposite)):
        return word
    equations = matrix
    if constraint != 'any' and np.any(opposite):
        equations = sparse.vstack((matrix, sparse.csr_matrix(opposite[None, :])), format='csr')
    preferred = costs < 0
    rhs = np.asarray(equations @ preferred.astype('i')).ravel() & 1
    if constraint == 'opposite':
        rhs[-1] ^= 1
    degrees = np.diff(equations.indptr)
    max_slack = (degrees - rhs) // 2
    slack = np.flatnonzero(max_slack)
    parity = sparse.csc_matrix((-2 * np.ones(len(slack)), (slack, np.arange(len(slack)))), shape=(len(rhs), len(slack)))
    eq = sparse.hstack((equations, parity), format='csc')
    n = len(costs)
    result = milp(np.r_[np.abs(costs), np.zeros(len(slack))], integrality=np.ones(eq.shape[1], 'u1'), constraints=LinearConstraint(eq, rhs, rhs), bounds=Bounds(0, np.r_[np.ones(n), max_slack[slack]]), options={'time_limit': time_limit, 'node_limit': 800, 'mip_rel_gap': 0.0})
    if result.x is None:
        return word
    changes = np.zeros(len(candidates), bool)
    changes[valid] = (preferred ^ (result.x[:n] > 0.5))[groups[valid]]
    replacement = np.union1d(np.setdiff1d(word, inside), candidates[current ^ changes])
    if model.weights[replacement].sum(dtype=float) >= model.weights[word].sum(dtype=float) - 1e-05:
        return word
    response = np.asarray(model.graph[:, replacement].sum(axis=1)).ravel().astype('u1') & 1
    effect = np.bitwise_xor.reduce(model.logical[candidates[changes]], initial=np.uint64(0))
    changed = int(effect) >> region & 1
    if not np.array_equal(response, syndrome) or (constraint == 'opposite' and (not changed)) or (constraint == 'same' and changed):
        return word
    return replacement

def balanced_review(model, syndrome, word, region, contracted):
    best = word

    def expensive(v):
        return float(model.region_costs[v, region].sum()) > model.review_cost[region]

    def keep(v):
        nonlocal best
        if model.weights[v].sum(dtype=float) < model.weights[best].sum(dtype=float) - 1e-05:
            best = v
    if expensive(best):
        keep(model.search(syndrome, best, region, 4500, opposite=False))
    if expensive(best):
        keep(contracted(model, syndrome, best, region, 3000))
    if expensive(best):
        keep(contracted(model, syndrome, best, region, 4500, constraint='any'))
    if expensive(best):
        keep(contracted(model, syndrome, best, region, 4000, constraint='any', meter_factor=1.55))
    return best

@lru_cache(maxsize=1)
def geometry():
    path = ART / 'decoding/X/selected_graph/sparse_matrices.npz'
    if sha(path.read_bytes()) != PINS['X']['graph']:
        raise ValueError('CPU review graph differs from the original')
    with np.load(path) as data:
        h, l = [csc_matrix((data[k + '_data'], data[k + '_indices'], data[k + '_indptr']), shape=data[k + '_shape']) for k in 'hl']
        probabilities = data['probabilities']
    logical = np.zeros(h.shape[1], '<u8')
    for k, row in enumerate(l.tocsr()):
        logical[row.indices] |= np.uint64(1) << np.uint64(k)
    mask = np.load(ROOT / 'X_meter.npz')['measurement_columns']
    if sha(mask.astype('u1').tobytes()) != METER_HASH:
        raise ValueError('CPU review readout mask changed')
    return RegionalReview(h, np.log((1 - probabilities) / probabilities).astype('f'), logical, probabilities, mask)

def cpu_referee_compare(batch):
    started = time.monotonic()
    if not 1 <= len(batch) <= GROUP_SIZE:
        raise ValueError('Invalid review group size')
    model = geometry()
    updates = []
    decisions = []
    for packet in batch:
        i, region, packed, previous = packet[:4]
        close = len(packet) == 5
        syndrome = np.unpackbits(np.frombuffer(packed, 'u1'), count=model.graph.shape[0], bitorder='little')
        word = np.asarray(previous, 'i')
        engine = search()
        improved = engine.descend(word, region)

        def better(candidate):
            nonlocal improved
            candidate = engine.descend(candidate, region)
            if model.weights[candidate].sum(dtype=float) < model.weights[improved].sum(dtype=float) - 1e-05:
                improved = candidate
        if close and packet[4] >= 0:
            for width in (400, 1400):
                better(model.search(syndrome, word, packet[4], width, opposite=True))
        for width in (400, 1400):
            better(model.search(syndrome, word, region, width, opposite=True))
        regional_cost = float(model.region_costs[word, region].sum())
        hot = regional_cost > model.upper_cost[region]
        if close or hot or (np.array_equal(word, improved) and model.gaps(word)[region] <= 80.0):
            candidate = contracted_search(model, syndrome, word, region, 3000)
            better(candidate)
            if close or hot or (not np.array_equal(word, candidate)):
                better(balanced_review(model, syndrome, improved, region, contracted_search))
        prediction = int(np.bitwise_xor.reduce(model.logical[improved], initial=np.uint64(0)))
        before = int(np.bitwise_xor.reduce(model.logical[word], initial=np.uint64(0)))
        decisions.append((i, before, prediction))
        if not np.array_equal(improved, word):
            updates.append((i, prediction, improved.tolist()))
    return dict(updates=updates, decisions=decisions, seconds=time.monotonic() - started)

class Referee:

    def review(self, records, requests):
        if not isinstance(requests, ReviewRequests):
            return self._ordinary_review(records, requests)
        ordinary = {i: req for i, req in requests.items() if len(req) < 3 or req[2] != 'conditional-window'}
        preceding, stats = self._ordinary_review(records, ordinary)
        updates = {i: (prediction, columns) for i, prediction, columns in preceding}
        inputs = {row['i']: row for row in stats['inputs']}
        required = {i: req[4] for i, req in requests.items() if len(req) == 5 and req[4]}
        uncorroborated = set()
        counts = guard()
        after_cpu = 0
        for i, (prediction, columns) in updates.items():
            raised, deep = counts.one(columns)
            if raised:
                after_cpu += 1
            if inputs[i]['before'] != prediction:
                uncorroborated.add(i)
            if i in uncorroborated or requests.tiers[i] == 6:
                deep |= raised
            if deep:
                required[i] = required.get(i, 0) | deep
        checks = 0
        incomplete = 0
        wall = time.monotonic()
        if required:
            solver = decoder()
            model = solver.model
            for i, mask in sorted(required.items()):
                req = requests[i]
                orig = req[1]
                previous = word(model, orig)
                current = np.asarray(updates[i][1], 'i') if i in updates else orig
                final, complete, reviews = solver.guard_regions(counts, records[i], current, mask, requests.tiers[i] == 6 or i in uncorroborated)
                checks += len(reviews)
                chosen = word(model, final)
                if not complete:
                    requests.tiers[i] = 0
                    incomplete += 1
                if not np.array_equal(current, final) and (requests.collect or chosen != word(model, current)):
                    updates[i] = (chosen, final.tolist())
                if i not in inputs and complete and (chosen == previous):
                    continue
                if i not in inputs:
                    inputs[i] = dict(i=i, region=req[0], detectors=encode_packet(records.packed[i].tobytes()), columns=encode_packet(np.asarray(orig, '<i4').tobytes()), before=previous)
                inputs[i].update(after=chosen, conditional_windows=mask, regional_reviews=reviews, regional_evidence_complete=complete)
        stats['inputs'] = [inputs[i] for i in sorted(inputs)]
        stats['cases'] = len(inputs)
        stats['measurement_guard'] = dict(elevated_masks={str(i): int(requests.elevated[i]) for i in np.flatnonzero(requests.elevated)}, elevated_after_cpu=after_cpu, rechecked_shots=len(required), regional_solves=checks, unresolved=incomplete, inline_seconds=time.monotonic() - wall)
        return ([(i, *v) for i, v in updates.items()], stats)

    def _ordinary_review(self, records, requests):
        if not requests:
            return ([], dict(cases=0, calls=0, seconds=0.0, inputs=[]))
        model = geometry()
        engine = search()
        packets, delegated, local = ([], [], [])
        for index, request in sorted(requests.items()):
            region, cols = request[:2]
            i, region = (int(index), int(region))
            packet = (i, region, records.packed[i].tobytes(), cols.tolist())
            packets.append(packet)
            mode = request[2] if len(request) > 2 else 'standard'
            if mode == 'competitor':
                delegated.append((*packet, int(request[3])))
                continue
            if mode == 'standard' or (mode == 'screened' and float(model.region_costs[cols, region].sum()) > model.upper_cost[region]):
                delegated.append(packet)
                continue
            assert mode == 'screened'
            best = engine.descend(cols, region)
            before, after = [int(np.bitwise_xor.reduce(model.logical[v], initial=np.uint64(0))) for v in (cols, best)]
            local.append((i, before, after, None if np.array_equal(best, cols) else best.tolist()))
        standard = [packet for packet in delegated if len(packet) == 4]
        groups = [standard[j:j + GROUP_SIZE] for j in range(0, len(standard), GROUP_SIZE)]
        groups.extend(([packet] for packet in delegated if len(packet) == 5))
        results = [cpu_referee_compare(group) for group in groups] if groups else []
        decisions = {i: (before, after) for r in results for i, before, after in r['decisions']}
        decisions.update({i: (before, after) for i, before, after, _ in local})
        assert len(decisions) == len(packets)
        updated = {i: (after, support) for result in results for i, after, support in result['updates']}
        updated.update({i: (after, support) for i, _, after, support in local if support is not None})
        for i, _, _, original in packets:
            before, after = decisions[i]
            effect = before ^ after
            if not (0 < effect < 512 and effect.bit_count() == 1):
                continue
            best = reconcile(readout_transfer(), original, updated[i][1], effect.bit_length() - 1)
            chosen = int(np.bitwise_xor.reduce(model.logical[best], initial=np.uint64(0)))
            decisions[i] = (before, chosen)
            updated[i] = (chosen, best.tolist())
        for i, region, _, original in packets:
            before, after = decisions[i]
            if before != after:
                continue
            current = np.asarray(updated[i][1] if i in updated else original, dtype='i')
            readouts = np.count_nonzero(regional_readout_mask(model, region)[current])
            if readouts >= 12:
                best = review_equivalent_readouts(readout_transfer(), current, region)
                if not np.array_equal(best, current):
                    chosen = int(np.bitwise_xor.reduce(model.logical[best], initial=np.uint64(0)))
                    assert chosen == after ^ (1 << region)
                    updated[i] = (chosen, best.tolist())
                    decisions[i] = (before, chosen)
        inputs = []
        for i, region, packed, cols in packets:
            before, after = decisions[i]
            inputs.append(dict(i=i, region=region, detectors=encode_packet(packed), columns=encode_packet(np.asarray(cols, dtype='<i4').tobytes()), before=before, after=after))
        seconds = sum((r['seconds'] for r in results))
        updates = [(i, after, support) for i, (after, support) in updated.items()]
        return (updates, dict(delegated=len(delegated), cases=len(packets), calls=len(groups), seconds=seconds, inputs=inputs))

    @staticmethod
    def apply(result, predictions, witnesses=None):
        updates, stats = result
        for row in stats['inputs']:
            assert int(predictions[row['i']]) == row['before']
        for i, p, word in updates:
            predictions[i] = p
            if witnesses is not None:
                witnesses[i] = np.asarray(word, dtype='i')
        for row in stats['inputs']:
            assert int(predictions[row['i']]) == row['after']
        return stats


# Sector sum

MAX_FREE_DATA = 17

def kernel_masks(keys):
    pivots = {}
    result = []
    for j, value in enumerate(keys):
        key, mask = (int(value), 1 << j)
        while key:
            pivot = key.bit_length() - 1
            if pivot not in pivots:
                pivots[pivot] = (key, mask)
                break
            direction, assignment = pivots[pivot]
            key ^= direction
            mask ^= assignment
        if not key:
            result.append(mask)
    return result

def changed_rows(model, columns):
    parity = np.asarray(model.graph[:, columns].sum(axis=1)).ravel().astype('u1') & 1
    return np.flatnonzero(parity)

def logical(model, columns):
    return int(np.bitwise_xor.reduce(model.logical[columns], initial=np.uint64(0)))

@lru_cache(maxsize=1)
def native_sum():
    module = native_library('sector_sum.cpp')
    module.sum_sectors.argtypes = [ctypes.c_int] * 3 + [ctypes.c_double] + [ctypes.c_void_p] * 9
    module.sum_sectors.restype = None
    return module

def best_readouts(model, word, desired):
    bits = np.zeros(len(model.weights), bool)
    bits[word] = True
    needed = logical(model, word) ^ desired
    assert needed < 512
    signed = model.weights[model.variables].astype(float) * np.where(bits[model.variables], -1.0, 1.0)
    groups = np.add.reduceat(signed, model.starts).reshape(9, 30)
    ends = np.r_[model.starts[1:], len(model.variables)]
    states = np.arange(8)
    for region, weights in enumerate(groups):
        cost = np.full(8, np.inf)
        cost[0] = 0.0
        chosen = np.zeros(8, dtype='i8')
        for j in range(28):
            prev = states ^ model.transitions[region, j]
            alternate = cost[prev] + weights[j]
            better = alternate < cost
            chosen = np.where(better, chosen[prev] | 1 << j, chosen)
            cost = np.minimum(cost, alternate)
        cost += (states & 1) * weights[28] + (states >> 1 & 1) * weights[29]
        parity = needed >> region & 1
        state = int(np.argmin(cost[4 * parity:4 * parity + 4])) + 4 * parity
        flips = int(chosen[state]) | (state & 3) << 28
        while flips:
            bit = flips & -flips
            j = 30 * region + bit.bit_length() - 1
            bits[model.variables[model.starts[j]:ends[j]]] ^= True
            flips ^= bit
    result = np.flatnonzero(bits).astype('i')
    assert logical(model, result) == desired
    return result

def evaluate(transfer, word, columns, region):
    model = transfer.model
    columns = np.asarray(sorted(set(map(int, columns))), 'i')
    masks = kernel_masks(transfer.keys[columns])
    if not 0 < len(masks) <= MAX_FREE_DATA:
        return None
    directions = []
    for mask in masks:
        data = columns[[j for j in range(len(columns)) if mask >> j & 1]]
        meter = 0
        for row in changed_rows(model, data):
            meter ^= transfer.coefficients[row]
        buf = meter.to_bytes((len(transfer.selected) + 7) // 8, 'little')
        bits = np.unpackbits(np.frombuffer(buf, 'u1'), count=len(transfer.selected), bitorder='little')
        physical = np.union1d(data, transfer.selected[bits.astype(bool)])
        if len(changed_rows(model, physical)):
            return None
        directions.append(physical)
    varying = np.unique(np.concatenate(directions))
    members = np.full(len(model.weights), -1, 'i')
    ends = np.r_[model.starts[1:], len(model.variables)]
    members[model.variables] = np.repeat(np.arange(len(model.starts)), ends - model.starts)
    sign = model.weights.astype(float)
    sign[word] *= -1.0
    baseline = np.add.reduceat(sign[model.variables], model.starts)
    cost = float(model.weights[word].sum(dtype=float))
    ptr = np.r_[0, np.cumsum([len(v) for v in directions])].astype('i')
    coordinates = np.searchsorted(varying, np.concatenate(directions)).astype('i')
    effects = np.asarray([logical(model, v) for v in directions], '<u8')
    result = np.zeros(4, 'd')
    choices = np.zeros(2, 'u4')
    arrays = (ptr, coordinates, effects, sign[varying], members[varying], baseline, np.ascontiguousarray(model.transitions, 'i'), result, choices)
    native_sum().sum_sectors(len(varying), len(directions), region, cost, *(a.ctypes.data for a in arrays))
    prefer = int(result[1] > result[0])
    seed = word
    for j, physical in enumerate(directions):
        if int(choices[prefer]) >> j & 1:
            seed = np.setxor1d(seed, physical)
    witness = best_readouts(model, seed, logical(model, word) ^ prefer << region)
    assert not len(changed_rows(model, np.setxor1d(word, witness)))
    assert abs(float(model.weights[witness].sum(dtype=float)) - result[2 + prefer]) < 0.0001
    return (witness, result)

def reconcile(transfer, incoming, proposed, region):
    model = transfer.model
    incoming = np.asarray(incoming, 'i')
    proposed = np.asarray(proposed, 'i')
    delta = np.setxor1d(incoming, proposed)
    assert not len(changed_rows(model, delta)) and logical(model, delta) == 1 << region
    data = delta[~model.meter[delta].astype(bool)]
    decision = evaluate(transfer, proposed, data, region)
    if decision is None:
        return proposed
    witness, values = decision
    if abs(values[1] - values[0]) > np.log(1000.0):
        return witness
    paths = [refine_equivalent(transfer, seed, region) for seed in (incoming, proposed)]
    baseline = proposed[~model.meter[proposed].astype(bool)]
    choices = []
    for seed, path in zip((incoming, proposed), paths):
        start_cost = float(model.weights[seed].sum(dtype=float))
        for w in path:
            reduction = start_cost - float(model.weights[w].sum(dtype=float))
            choices.append((reduction, np.setxor1d(baseline, w[~model.meter[w].astype(bool)])))
    expanded = data
    for _, change in sorted(choices, key=lambda pair: -pair[0]):
        candidate = np.union1d(expanded, change)
        if len(candidate) > len(expanded) and len(kernel_masks(transfer.keys[candidate])) <= MAX_FREE_DATA:
            expanded = candidate
    if len(expanded) > len(data):
        enlarged = evaluate(transfer, proposed, expanded, region)
        if enlarged is not None:
            witness = enlarged[0]
    return witness

@lru_cache(maxsize=9)
def equivalent_columns(transfer, region):
    groups = {}
    changes = {}
    h = transfer.model.graph
    cols = np.flatnonzero(transfer.membership & 1 << region)
    for col in map(int, cols):
        signature = int(transfer.keys[col])
        groups.setdefault(signature, []).append(col)
        bits = 0
        for row in h.indices[h.indptr[col]:h.indptr[col + 1]]:
            bits ^= transfer.coefficients[row]
        changes[col] = bits
    return (groups, changes)

def regional_data_swaps(transfer, region, data):
    groups, _ = equivalent_columns(transfer, region)
    for col in groups.get(0, ()):
        yield (col,)
    for col in data[transfer.membership[data] & 1 << region != 0]:
        key = int(transfer.keys[col])
        if key:
            for other in groups[key]:
                if other != col:
                    yield (int(col), other)

def refine_equivalent(transfer, initial, region):
    model = transfer.model
    _, changes = equivalent_columns(transfer, region)
    word = initial
    target = logical(model, initial)
    path = []
    nbytes = (len(transfer.selected) + 7) // 8
    output = np.empty(len(transfer.selected), 'i')
    for _ in range(3):
        data = word[~model.meter[word].astype(bool)]
        meter = word[model.meter[word].astype(bool)]
        active = set(map(int, data))
        base_bits = sum((1 << int(i) for i in transfer.inverse[meter]))
        data_cost = float(model.weights[data].sum(dtype=float))
        data_obs = logical(model, data)
        score = float(model.weights[word].sum(dtype=float))
        winner = None
        for swap in regional_data_swaps(transfer, region, data):
            bits, cost, obs = (base_bits, data_cost, data_obs)
            for col in swap:
                bits ^= changes[col]
                cost += (-1 if col in active else 1) * float(model.weights[col])
                obs ^= int(model.logical[col])
            encoded = np.frombuffer(bits.to_bytes(nbytes, 'little'), 'u1')
            count = transfer.meter.lib.readout_word(transfer.meter.model, encoded.ctypes.data, output.ctypes.data)
            readouts = output[:count]
            cost += float(model.weights[readouts].sum(dtype=float))
            if cost >= score - 1e-07 or obs ^ logical(model, readouts) != target:
                continue
            candidate = np.union1d(np.setxor1d(data, np.asarray(swap, 'i')), readouts)
            if len(changed_rows(model, np.setxor1d(word, candidate))):
                continue
            score, winner = (cost, candidate)
        if winner is None:
            break
        word = winner
        path.append(word)
    return path

def rank_sector_neighbors(transfer, word, region):
    """Rank regional data moves by minimum cost at the same 63-bit word."""
    model = transfer.model
    _, changes = equivalent_columns(transfer, region)
    desired = logical(model, word)
    data = word[~model.meter[word].astype(bool)]
    active = set(map(int, data))
    base = sum((1 << int(i) for i in transfer.inverse[word[model.meter[word].astype(bool)]]))
    data_cost = float(model.weights[data].sum(dtype=float))
    initial = float(model.weights[word].sum(dtype=float))
    nbytes = (len(transfer.selected) + 7) // 8
    out = np.empty(len(transfer.selected), 'i')
    ranked = []
    for swap in regional_data_swaps(transfer, region, data):
        bits = base
        cost = data_cost
        for col in swap:
            bits ^= changes[col]
            cost += float(model.weights[col]) * (-1 if col in active else 1)
        encoded = np.frombuffer(bits.to_bytes(nbytes, 'little'), 'u1')
        count = transfer.meter.lib.readout_word(transfer.meter.model, encoded.ctypes.data, out.ctypes.data)
        cost += float(model.weights[out[:count]].sum(dtype=float))
        if cost > initial + 14:
            continue
        proposal = np.union1d(np.setxor1d(data, np.asarray(swap, 'i')), out[:count])
        effect = logical(model, proposal) ^ desired
        if effect >= 512 or len(changed_rows(model, np.setxor1d(word, proposal))):
            continue
        if effect:
            minimum = best_readouts(model, proposal, desired)
            cost = float(model.weights[minimum].sum(dtype=float))
        ranked.append((cost - initial, tuple(sorted(swap))))
    return sorted(ranked)

@lru_cache(maxsize=9)
def regional_readout_mask(model, region):
    indices = model.windows[region][0]
    mask = np.zeros(len(model.weights), dtype=bool)
    mask[indices] = model.meter[indices].astype(bool)
    return mask

def review_equivalent_readouts(transfer, original, region):
    """Try both measured values for a regional proposal with many readouts."""
    model = transfer.model
    original = np.asarray(original, dtype='i')
    current_word = logical(model, original)
    base_data = original[~model.meter[original].astype(bool)]
    branches = []
    for desired in (current_word, current_word ^ 1 << region):
        start = best_readouts(model, original, desired)
        start_cost = float(model.weights[start].sum(dtype=float))
        for witness in refine_equivalent(transfer, start, region):
            data = witness[~model.meter[witness].astype(bool)]
            reduction = start_cost - float(model.weights[witness].sum(dtype=float))
            branches.append((reduction, np.setxor1d(base_data, data)))
    columns = np.empty(0, dtype='i')
    for _, change in sorted(branches, key=lambda branch: -branch[0]):
        expanded = np.union1d(columns, change)
        if len(expanded) > len(columns) and len(kernel_masks(transfer.keys[expanded])) <= MAX_FREE_DATA:
            columns = expanded
    result = evaluate(transfer, original, columns, region)
    if result is None:
        return original
    witness, values = result
    threshold = np.log(1000.0)
    if values[1] - values[0] > threshold and values[2] - values[3] > threshold:
        return witness
    return original

# Engine

HERE = Path(__file__).resolve().parent

def engine_sparse(z, key):
    return csc_matrix((z[key + '_data'], z[key + '_indices'], z[key + '_indptr']), shape=tuple(z[key + '_shape']))


# Window posterior

class WindowPosterior:

    def __init__(self, model, data):
        self.m = model
        self.transfer = ReadoutTransfer(model, data / 'X_transfer.npz')
        self.physical = PhysicalSearch(model, data / 'X_physical_moves.npz')
        self.membership = np.full(len(model.weights), -1, 'i')
        sizes = np.diff(np.r_[model.starts, len(model.variables)])
        self.membership[model.variables] = np.repeat(np.arange(len(sizes)), sizes)
        self.moves = np.ascontiguousarray(model.transitions, 'i')
        self.sum = native_library('sector_sum.cpp').word_against_rest
        self.sum.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_double] + [ctypes.c_void_p] * 8
        self.sum.restype = None

    def physical_direction(self, data):
        m, transfer = (self.m, self.transfer)
        data = np.asarray(data, 'i')
        bits = 0
        for row in changed_rows(m, data):
            bits ^= transfer.coefficients[row]
        by = bits.to_bytes((len(transfer.selected) + 7) // 8, 'little')
        mask = np.unpackbits(np.frombuffer(by, 'u1'), bitorder='little', count=len(transfer.selected))
        direction = np.union1d(data, transfer.selected[mask.astype(bool)])
        return direction if not len(changed_rows(m, direction)) else None

    def masses(self, base, directions):
        m = self.m
        cols = np.unique(np.concatenate(directions))
        ptr = np.r_[0, np.cumsum([len(v) for v in directions])].astype('i')
        ids = np.searchsorted(cols, np.concatenate(directions)).astype('i')
        effects = np.asarray([logical(m, v) for v in directions], '<u8')
        signs = m.weights.astype('d')
        signs[base] *= -1
        group_weight = np.add.reduceat(signs[m.variables], m.starts)
        result = np.empty(2, 'd')
        args = (ptr, ids, effects, signs[cols], self.membership[cols], group_weight, self.moves, result)
        self.sum(len(cols), len(directions), float(m.weights[base].sum(dtype=float)), *(x.ctypes.data for x in args))
        return result

    def confirm(self, base, region, alternative_supports):
        m = self.m
        base = np.asarray(base, 'i')
        opposite = best_readouts(m, base, logical(m, base) ^ 1 << region)
        directions, costs, weights = self.physical.regions[region]
        channel_delta = np.minimum(weights - 2 * np.asarray(costs[:, base].sum(axis=1)).ravel(), weights - 2 * np.asarray(costs[:, opposite].sum(axis=1)).ravel())
        ordered_moves = [directions[i] for i in np.argsort(channel_delta, kind='stable')]
        by_word = {}
        for w in alternative_supports:
            label = logical(m, w)
            if label not in by_word or m.weights[w].sum(dtype=float) < m.weights[by_word[label]].sum(dtype=float):
                by_word[label] = w
        other_words = sorted((w for label, w in by_word.items() if label != logical(m, base)), key=lambda w: m.weights[w].sum(dtype=float))
        basis, selected = ({}, [])

        def add(direction):
            if direction is None:
                return False
            data = direction[~m.meter[direction].astype(bool)]
            if not len(data):
                return False
            bits = sum((1 << int(c) for c in data))
            while bits and bits.bit_length() - 1 in basis:
                bits ^= basis[bits.bit_length() - 1]
            if not bits:
                return False
            if len(changed_rows(m, direction)):
                raise ValueError('Invalid physical posterior direction')
            basis[bits.bit_length() - 1] = bits
            selected.append(direction)
            return True
        for w in other_words:
            delta = np.setxor1d(base, w)
            if len(selected) >= 12:
                return False
            add(delta)
        mandatory = len(selected)
        neighbors = [rank_sector_neighbors(self.transfer, s, region) for s in (base, opposite)]
        for rank in range(max(len(ordered_moves), *(len(v) for v in neighbors))):
            for stream in neighbors:
                if rank < len(stream) and len(selected) < 12:
                    add(self.physical_direction(stream[rank][1]))
            if rank < len(ordered_moves) and len(selected) < 12:
                add(ordered_moves[rank])
            if len(selected) == 12:
                break
        sizes = sorted({max(1, mandatory, len(selected) // 3), max(1, mandatory, 2 * len(selected) // 3), len(selected)})
        if len(sizes) < 2 or sizes[0] < 1:
            return False
        for size in sizes:
            same, other = self.masses(base, selected[:size])
            if not same > other:
                return False
        return True


# Readout rivals

class RivalRegions:

    def __init__(self, model, path):
        with np.load(path) as d:
            source, ptr, columns = [d[k] for k in ('region', 'ptr', 'columns')]
        moves = []
        regions = []
        for i, k in enumerate(source):
            delta = columns[ptr[i]:ptr[i + 1]]
            effect = int(np.bitwise_xor.reduce(model.logical[delta], initial=np.uint64(0)))
            if effect != 1 << int(k) or np.all(model.meter[delta]):
                continue
            assert not np.any(np.asarray(model.graph[:, delta].sum(axis=1)).ravel().astype('u1') & 1)
            moves.append(delta)
            regions.append(k)
        full = np.concatenate(moves)
        ids = np.repeat(np.arange(len(moves)), [len(v) for v in moves])
        incidence = sparse.csr_matrix((np.ones(len(full), 'u1'), (full, ids)), shape=(model.graph.shape[1], len(moves)))
        masks = np.zeros(model.graph.shape[1], 'u2')
        for k, (window, _, _) in enumerate(model.windows):
            masks[window[model.meter[window].astype(bool)]] |= np.uint16(1 << k)
        self.masks = masks
        self.ptr = incidence.indptr.astype('i')
        self.ids = incidence.indices.astype('i')
        self.weights = model.weights.astype(float)
        self.costs = np.array([self.weights[delta].sum() for delta in moves])
        self.regions = np.array(regions, 'i')
        self.lib = native_library('readout_rivals.cpp')
        P = ctypes.c_void_p
        I = ctypes.c_int
        self.lib.competing_regions.argtypes = [I, I] + [P] * 7 + [I] + [P] * 3

    def screen(self, words, lens, eligible):
        n = len(lens)
        if n == 0:
            return np.empty(0, 'i')
        packed = np.ascontiguousarray(words, 'i')
        length = np.ascontiguousarray(lens, 'i')
        enabled = np.ascontiguousarray(eligible, 'u1')
        assert len(packed) == len(enabled) == n and (length <= packed.shape[1]).all()
        out = np.empty(n, 'i')
        inputs = (packed, length, enabled, self.masks, self.ptr, self.ids, self.weights)
        self.lib.competing_regions(n, packed.shape[1], *(v.ctypes.data for v in inputs), len(self.costs), self.costs.ctypes.data, self.regions.ctypes.data, out.ctypes.data)
        return out

    def screen_list(self, rows):
        if not rows:
            return []
        lens = np.asarray([len(w) for w in rows], 'i')
        packed = np.zeros((len(rows), int(lens.max())), 'i')
        for i, w in enumerate(rows):
            packed[i, :len(w)] = w
        return self.screen(packed, lens, np.ones(len(rows), 'u1'))

@lru_cache(maxsize=1)
def physical_rivals():
    return RivalRegions(geometry(), Path(__file__).resolve().parent / 'models' / 'X_physical_moves.npz')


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


# Complete

class Completion:

    def __init__(self, h, l, weights):
        self.h = h
        self.l = l
        self.w = np.asarray(weights, 'f')
        lib = native_library('affine.cpp')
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


# Readout transfer

class ReadoutTransfer:
    """Map regional data faults to detector signatures and readout corrections."""

    def __init__(self, model, transfer):
        self.model = model
        with np.load(transfer) as z:
            keys, rp, rv = (z['row_key'], z['row_ptr'], z['row_meter'])
            self.selected = z['selected']
            self.meter = Meter(z, model.weights, model.logical)
        self.coefficients = [sum((1 << int(c) for c in rv[a:b])) for a, b in zip(rp, rp[1:])]
        self.inverse = np.full(len(model.weights), -1, 'i')
        self.inverse[self.selected] = np.arange(len(self.selected))
        self.meter.lib.readout_word.argtypes = [ctypes.c_void_p] * 3
        self.meter.lib.readout_word.restype = ctypes.c_int
        h = model.graph
        present = np.flatnonzero(np.diff(h.indptr))
        self.keys = np.zeros(len(model.weights), '<u8')
        self.keys[present] = np.bitwise_xor.reduceat(keys[h.indices], h.indptr[present])
        assert not self.keys[self.selected].any()
        self.membership = np.zeros(len(model.weights), '<u2')
        for k, (win, _, _) in enumerate(model.windows):
            self.membership[win[~model.meter[win].astype(bool)]] |= np.uint16(1 << k)

@lru_cache(maxsize=1)
def readout_transfer():
    return ReadoutTransfer(geometry(), ART / 'X_transfer.npz')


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
        if basis == 'X':
            with np.load(graph) as z:
                self.regional = RegionalReview(self.solver.h, self.solver.w, self.solver.masks, z['probabilities'], meter)
            self.regional.deferred = getattr(root, 'defer_competition', False)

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


# Qualify

def sha(data):
    return sha256(data).hexdigest()

PINS = {'X': {'circuit': 'ce538f4f2aeb7471e9e1fafc82355729d636db64c3bcb10f8c8a943545063dc2', 'graph': 'b9adaec6bdc89ae973309d157da0015536c7bdee6353f8691e493c19019c1365', 'meta': 'c44dfccbb4887c056a558cbb903fc965bd3fce98623ee016e7e0e03f59966860', 'alternate': '460be7348750d501331babff151a33c98a54ca64392b4536f5d7091884e04e8b'}, 'Z': {'circuit': '987478248859f2aa373d3cb005d9863bc24de575e12d565e01e3356532591d2d', 'graph': '24135da32c1c1cf561e2b8ca93ea5003054d1be67685ef98f1adbc7962ada6bb', 'meta': 'eb41fee19c35dd183333fad9067ac72c9103979364dcb144947fd0c48ef70d96', 'alternate': '9e12dfd48904f81760a6e0b4f52758cb6aaed58cf56c9c29d009286233215d76'}}

METER_HASH = '6fafb8b99700442fe77fd179511e19f8e2280824486bb81d4ce007a7be83d5e2'


# Native partition core

def integer_rows(bits):
    return [int.from_bytes(row.tobytes(), 'little') for row in np.packbits(bits, axis=1, bitorder='little')]

def align(value, indices, union):
    return np.asarray(value).reshape(tuple((2 if v in indices else 1 for v in union)))

def native_partition_core_join(factors):
    axes = tuple(sorted(set().union(*(x[0] for x in factors))))
    logmass = 0.0
    sites = 0
    cardinality = 0
    for ii, lp, wt, ct in factors:
        logmass = logmass + align(lp, ii, axes)
        sites = sites + align(wt, ii, axes)
        cardinality = cardinality + align(ct, ii, axes)
    return (axes, np.asarray(logmass), np.asarray(sites), np.asarray(cardinality))

class Partition:

    def __init__(self, locs, widths, gens, ranges, detectors, words):
        self.locs = list(map(int, locs))
        bits = detectors.shape[1]
        raw = integer_rows(detectors)
        pivots, nulls, global_cols = ({}, [], [])
        self.sites = []
        for loc, width, (a, b) in zip(locs, widths, ranges):
            values = {0: 0}
            enc = {0: 0}
            start = len(global_cols)
            for j in range(a, b):
                u = raw[j] | int(words[j]) << bits
                mark = gens[j][1]
                for br, y in list(values.items()):
                    values[br ^ mark] = y ^ u
                if u in enc:
                    continue
                bit = 1 << len(global_cols) - start
                for e, n in list(enc.items()):
                    enc[e ^ u] = n | bit
                global_cols.append(j)
            nb = len(global_cols) - start
            code = {br: enc[y] for br, y in values.items()}
            smallest = {}
            for br, c in sorted(code.items()):
                smallest.setdefault(c, br)
            n = 4 ** int(width)
            deg = n // (1 << nb)
            assert len(code) == n and all((list(code.values()).count(q) == deg for q in smallest))
            self.sites.append(dict(loc=int(loc), arity=int(width), code=code, representative=smallest, start=start, mask=(1 << nb) - 1, identity_probability=0.999 + (deg - 1) * 0.001 / (n - 1), active_probability=deg * 0.001 / (n - 1)))
        for i, j in enumerate(global_cols):
            d, state, w = (raw[j], 1 << i, int(words[j]))
            while d:
                p = d.bit_length() - 1
                if p not in pivots:
                    pivots[p] = (d, state, w)
                    break
                x, y, z = pivots[p]
                d, state, w = (d ^ x, state ^ y, w ^ z)
            if not d:
                nulls.append((state, w))
        words_basis = {}
        silent = []
        for st, w in sorted(nulls, key=lambda x: x[0].bit_count()):
            while w:
                bit = w.bit_length() - 1
                if bit not in words_basis:
                    words_basis[bit] = (st, w)
                    break
                s, v = words_basis[bit]
                st, w = (st ^ s, w ^ v)
            if not w:
                silent.append(st)
        states = silent + [st for st, _ in words_basis.values()]
        self.logical = [w for _, w in words_basis.values()]
        self.nsilent = len(silent)
        self.free = len(states)
        self.rank = len(pivots)
        self.effective_columns = len(global_cols)
        self.raw_columns = len(gens)
        for site in self.sites:
            parts = [st >> site['start'] & site['mask'] for st in states]
            ids = tuple((i for i, c in enumerate(parts) if c))
            assert len(ids) <= 16
            table = np.zeros((2,) * len(ids), 'B')
            for axis, i in enumerate(ids):
                v = align(np.asarray([0, parts[i]], 'B'), (i,), ids)
                table ^= v
            site.update(ids=ids, variation=table, parts=parts)
        scopes = [q['ids'] for q in self.sites]
        self.order = []
        self.width = max(map(len, scopes))
        todo = set(range(self.nsilent))
        while todo:
            neighbours = {i: set().union(*(s for s in scopes if i in s)) for i in todo}
            i = min(todo, key=lambda j: (len(neighbours[j]), j))
            self.order.append(i)
            self.width = max(self.width, len(neighbours[i]))
            assert self.width <= 16
            scopes = [s for s in scopes if i not in s] + [tuple(sorted(neighbours[i] - {i}))]
            todo.remove(i)

    def run(self, history, baseword):
        factors = []
        prices = (0, *clause_prices(len(self.sites)))
        for site in self.sites:
            actual = site['code'][history.get(site['loc'], 0)]
            active = site['variation'] != actual
            factors.append((site['ids'], np.log(np.where(active, site['active_probability'], site['identity_probability'])), active.astype('i8') * prices[site['arity']], active.astype('i4')))
        back = []
        for i in self.order:
            touching = [f for f in factors if i in f[0]]
            factors = [f for f in factors if i not in f[0]]
            inds, logs, costs, cardinality = native_partition_core_join(touching)
            ax = inds.index(i)
            rem = tuple((v for v in inds if v != i))
            back.append((i, rem, np.argmin(costs, axis=ax)))
            factors.append((rem, np.logaddexp.reduce(logs, axis=ax), np.min(costs, axis=ax), np.min(cardinality, axis=ax)))
        idx, logs, costs, cardinality = native_partition_core_join(factors)
        assert idx == tuple(range(self.nsilent, self.free))
        norm = float(logsumexp(logs))
        output = {}
        for t in product((0, 1), repeat=len(self.logical)):
            word = int(baseword)
            for b, w in zip(t, self.logical):
                if b:
                    word ^= w
            v = dict(zip(idx, t))
            for i, rem, choices in reversed(back):
                v[i] = int(choices[tuple((v[j] for j in rem))])
            witness = {}
            for site in self.sites:
                c = site['code'][history.get(site['loc'], 0)]
                for j in site['ids']:
                    if v[j]:
                        c ^= site['parts'][j]
                mark = site['representative'][c]
                if mark:
                    witness[site['loc']] = mark
            one = sum((s['arity'] == 1 for s in self.sites if s['loc'] in witness))
            two = len(witness) - one
            assert one * prices[1] + two * prices[2] == int(costs[t]) and word not in output
            lp = float(logs[t])
            output[word] = dict(log_joint_probability=lp, log_conditional_probability=lp - norm, conditional_probability=float(np.exp(lp - norm)), minimum_sites=int(cardinality[t]), history_sites=len(witness), history_denominator=denominator(one, two), minimum_history=witness)
        assert np.isclose(sum((x['conditional_probability'] for x in output.values())), 1.0, rtol=1e-11)
        return output

    def stats(self):
        return dict(scoped_sites=len(self.locs), raw_generators=self.raw_columns, effective_generators=self.effective_columns, syndrome_rank=self.rank, effective_detector_nullity=self.free, logical_rank=len(self.logical), widest_binary_elimination_table=self.width)

class GroupedNative:

    def __init__(self, locs, widths, gens, ranges, det, words):
        bits = det.shape[1]
        keys = [d | int(w) << bits for d, w in zip(integer_rows(det), words)]
        groups = defaultdict(list)
        self.native = {}
        self.width = {}
        self.image = {}
        for i, (l, w, (a, b)) in enumerate(zip(locs, widths, ranges)):
            v = {0: 0}
            for j in range(a, b):
                for root, im in list(v.items()):
                    v[root ^ gens[j][1]] = im ^ keys[j]
            signature = tuple(sorted(set(v.values())))
            self.native[l] = v
            self.width[l] = int(w)
            if len(signature) > 1:
                groups[signature].append(i)
        self.representatives = {}
        self.concrete = {}
        self.multis = {}
        for sig, ids in groups.items():
            ids.sort(key=lambda i: (int(widths[i]), int(locs[i])))
            rep = locs[ids[0]]
            self.representatives[rep] = [locs[i] for i in ids]
            self.image[rep] = sig
            first = {}
            for b, val in sorted(self.native[rep].items()):
                first.setdefault(val, b)
            self.concrete[rep] = first
            if len(ids) > 1:
                logquiet = 0.0
                for i in ids:
                    n = 4 ** int(widths[i])
                    logquiet += np.log1p(-0.001 * n / (n - 1))
                active = -np.expm1(logquiet) / len(sig)
                self.multis[rep] = (1 - (len(sig) - 1) * active, active)
        reps = [group[0] for group in groups.values()]
        self.solver = None
        orders = [('native-order', reps), ('reverse', reps[::-1]), ('narrow-channel-first', sorted(reps, key=lambda i: (len(self.image[locs[i]]), i))), ('wide-channel-first', sorted(reps, key=lambda i: (-len(self.image[locs[i]]), i)))]
        rng = np.random.default_rng(7359031)
        for j in range(12):
            orders.append(('fixed-basis-permutation-' + str(j), list(rng.permutation(reps))))
        for label, order in orders:
            ix = []
            rg = []
            for i in order:
                a, b = ranges[i]
                o = len(ix)
                ix.extend(range(a, b))
                rg.append((o, len(ix)))
            ll = [locs[i] for i in order]
            try:
                solver = Partition(ll, [widths[i] for i in order], [gens[j] for j in ix], rg, det[ix], words[ix])
            except AssertionError as e:
                if traceback.extract_tb(e.__traceback__)[-1].line.strip() not in ('assert len(ids)<=16', 'assert self.width<=16'):
                    raise
                continue
            for s in solver.sites:
                if s['loc'] in self.multis:
                    s['identity_probability'], s['active_probability'] = self.multis[s['loc']]
            self.solver = solver
            self.order_name = label
            break
        self.number = len(locs)

    def run(self, history, word):
        grouped = {}
        for rep, members in self.representatives.items():
            im = 0
            for l in members:
                im ^= self.native[l][history.get(l, 0)]
            if im:
                grouped[rep] = self.concrete[rep][im]
        scores = self.solver.run(grouped, word)
        pool = current_histories()
        if pool is not None:
            exterior = {s: b for s, b in history.items() if s not in self.width}
            for logical, fit in scores.items():
                pool.add_history(exterior | fit['minimum_history'], logical)
        return scores

    def stats(self):
        return dict(original_sites=self.number, distinct_visible_native_images=len(self.representatives), multi_site_classes=len(self.multis), order=self.order_name if self.solver is not None else None, model=self.solver.stats() if self.solver is not None else None)


# Packed native aliases

@lru_cache(maxsize=1)
def packed_native_aliases_library():
    tmp = tempfile.TemporaryDirectory()
    dylib = Path(tmp.name) / 'alias_screen.so'
    subprocess.run(['c++', '-O3', '-std=c++17', '-fPIC', '-shared', str(kernel_path('native_alias_screen.cpp')), '-o', str(dylib)], check=True)
    dll = ctypes.CDLL(str(dylib))
    dll.tmp = tmp
    dll.native_alias_screen.argtypes = [ctypes.c_int] * 3 + [ctypes.c_void_p] * 13
    dll.native_alias_screen.restype = None
    return dll

class PackedAliasScreen:

    def __init__(self, data):
        names = ('event_ptr', 'group', 'mask', 'event_word', 'group_path', 'zero', 'null_ptr', 'null_mask', 'null_word')
        self.arrays = [np.ascontiguousarray(data[k]) for k in names]
        self.counts = (len(data['null_ptr']) - 1, len(data['group_path']))

    def screen(self, ptr, cols):
        ptr = np.ascontiguousarray(ptr, 'i')
        cols = np.ascontiguousarray(cols, 'i')
        if ptr.ndim != 1 or ptr[0] or ptr[-1] != len(cols) or np.any(np.diff(ptr) < 0):
            raise ValueError('Invalid packed support')
        n = len(ptr) - 1
        margins = np.empty(n, 'i')
        paths = np.empty(n, 'i')
        args = [ptr, cols, *self.arrays, margins, paths]
        packed_native_aliases_library().native_alias_screen(n, *self.counts, *(a.ctypes.data for a in args))
        return (margins, paths)


# Guarded stream

class FullRecords(Records):

    def __init__(self, selected, detector_count, full, full_detector_count):
        super().__init__(selected, detector_count)
        self.full = np.ascontiguousarray(full, 'u1')
        self.full_detector_count = full_detector_count
        if self.full.shape != (len(self), (full_detector_count + 7) // 8):
            raise ValueError('Full records do not match the selected block')

    def observed(self, index):
        return np.unpackbits(self.full[index], axis=-1, bitorder='little', count=self.full_detector_count)


# Raw region screen

class RawRegionScreen:

    def __init__(self, circuit, gate, probability):
        graph = circuit.h
        quiet = np.exp(graph @ np.log1p(-2 * probability))
        self.nrows = graph.shape[0]
        self.regions = np.asarray(gate.physical.region, 'i')
        self.moves = gate.physical.moves
        entries = []
        intercepts = []
        for direction in self.moves:
            h = graph[:, direction].tocsr()
            touched = np.flatnonzero(np.diff(h.indptr))
            group = {}
            for r in touched:
                a, b = h.indptr[r:r + 2]
                key = h.indices[a:b].tobytes()
                group.setdefault(key, []).append(r)
            ids = []
            weights = []
            constant = 0.0
            for checks in group.values():
                checks = np.asarray(checks, 'i')
                deg = int(h.indptr[checks[0] + 1] - h.indptr[checks[0]])
                p0 = np.clip((1 - quiet[checks]) / 2, 1e-12, 0.5)
                p1 = (1 - quiet[checks] * (1.0 - 2 * 0.25) ** deg) / 2
                zero = np.log1p(-p1) - np.log1p(-p0)
                ids.extend(checks.tolist())
                weights.extend(((np.log(p1 / p0) - zero) / len(checks)).tolist())
                constant += zero.mean()
            entries.append((weights, ids))
            intercepts.append(constant)
        offsets = np.r_[0, np.cumsum([len(item[0]) for item in entries])]
        self.matrix = sparse.csr_matrix((np.concatenate([item[0] for item in entries]).astype('f'), np.concatenate([item[1] for item in entries]), offsets), shape=(len(entries), self.nrows))
        self.intercept = np.array(intercepts, 'f')

    def scores(self, selected):
        records = np.atleast_2d(selected)
        if records.shape[1] != self.nrows:
            raise ValueError('Expected unpacked selected detector records')
        return (self.matrix @ np.ascontiguousarray(records.T, 'f')).T + self.intercept


# Measurement review

class MeasuredSurgeryReview:

    def __init__(self, model, data):
        self.model = model
        self.activity = MeasuredPathActivity(data, model.c)
        self.mixed = RegionalReadoutGuard(model, self.activity)
        self.native = MeasurementHistoryUnion(model)

    def review(self, raw, original, complete, tier):
        c = self.model.c
        if tier < 4:
            return (original, complete, [])
        nominations = self.activity.nominations(raw, c.counts(original), tier, self.model.quick.pure, original)
        proposals = []
        details = []
        for k, j in nominations:
            if j is None:
                result, evidence = self.native.score(raw, original, k, [], broader=True, guard_readouts=True)
                method = 'pure-readouts'
            else:
                result, evidence = self.mixed.compare_path(raw, original, k, self.activity.directions[j])
                method = evidence['method']
            detail = dict(region=k, path=j, method=method, evidence=evidence)
            if result is not None:
                word = c.effect(result)[1]
                detail['word'] = word
                proposals.append(result)
            details.append(detail)
        if proposals:
            chosen, decision = self.model.global_readout.compare_supports(raw, original, proposals)
            details[-1]['particular_comparison'] = decision
            return (chosen, 'unresolved' not in decision, details)
        return (original, complete, details)


# Physical runtime geometry

def compact_signatures(circuit):
    rng = np.random.default_rng(19553649)
    salts = rng.bit_generator.random_raw(circuit.h.shape[0] + 63)
    out = np.zeros(circuit.h.shape[1], 'u8')
    for matrix, values in ((circuit.h, salts), (circuit.l, salts[circuit.h.shape[0]:])):
        filled = np.flatnonzero(np.diff(matrix.indptr))
        out[filled] ^= np.bitwise_xor.reduceat(values[matrix.indices], matrix.indptr[filled])
    return out

def data_gate_rows(circuit, cut):
    """Physical Z on each of the 306 data qubits before its first CNOT at a surgery cut."""
    sites = np.flatnonzero((circuit.tick >= cut) & (circuit.tick < cut + 10) & (circuit.width == 2))
    first = {}
    for loc in sites:
        control, target = circuit.targets[circuit.ptr[loc]:circuit.ptr[loc + 1]]
        if control < 306 and target < 306:
            raise ValueError('Unexpected CNOT connecting two data qubits')
        if control < 306:
            first.setdefault(int(control), (int(loc), 3))
        if target < 306:
            first.setdefault(int(target), (int(loc), 15))
    if set(first) != set(range(306)):
        raise ValueError('The circuit cut does not cover the data block')
    rows = []
    for q in range(306):
        loc, mark = first[q]
        pos = int(circuit.offset[loc])
        if circuit.circuit[pos - 1].name != 'CX' or circuit.circuit[pos].name != 'DEPOLARIZE2':
            raise ValueError('Unexpected native gate at the data cut')
        col = int(circuit.table[loc, mark - 1])
        if col < 0:
            raise ValueError('Invisible gate response on the data cut')
        rows.append((loc, mark, col))
    return np.array(rows, 'i')

class RuntimePhysicalCircuit:

    def __init__(self, h, l, metadata, geometry):
        self.h, self.l = (h, l)
        with np.load(metadata) as z:
            self.table, self.width, self.selected = (z[k] for k in ('branch_to_column', 'location_width', 'selected_detector_indices'))
        self.meter, self.round, self.home = (geometry[k] for k in ('meter', 'round', 'home'))
        self.native_location = geometry['physical_location']
        self.native_branch = geometry['physical_branch']
        self.data_gate_cuts = geometry['data_gate_cuts']
        self.readouts = [np.flatnonzero(self.home == k).astype('i') for k in range(9)]
        if self.h.shape[1] != len(self.home) or self.data_gate_cuts.shape != (9, 306, 3):
            raise ValueError('Regional physical circuit has invalid geometry')
        ids = np.arange(h.shape[1])
        if not np.array_equal(self.table[self.native_location, self.native_branch.astype(int) - 1], ids):
            raise ValueError('A canonical native event does not match its compact column')
        gates = self.data_gate_cuts
        if not np.array_equal(self.table[gates[:, :, 0], gates[:, :, 1] - 1], gates[:, :, 2]):
            raise ValueError('Invalid physical cut response')

    def physical(self, column):
        return [int(self.native_location[column]), int(self.native_branch[column]), int(column)]

    def counts(self, columns):
        ids = self.home[columns]
        return np.bincount(ids[ids >= 0], minlength=9)

    def effect(self, columns):

        def packed(matrix):
            parity = np.asarray(matrix[:, columns].sum(axis=1)).ravel().astype('u1') & 1
            return np.packbits(parity, bitorder='little').tobytes()
        return (packed(self.h), int.from_bytes(packed(self.l), 'little'))


# Fast meter refit

class FastMeterRefit:

    def __init__(self, paths, other, channel, gate):
        self.other = other
        self.gate = gate
        self.solver = RegionalMeterErasure(paths, other, channel, gate.physical)

    def review(self, raw, w, previous, region, directions):
        xs = {tuple(w)}
        if previous is not None:
            xs.add(tuple(previous))
        states = self.other.priors(raw)
        seeds = [(np.asarray(x, 'i'), np.asarray(z, 'i')) for x in xs for z in self.other.witnesses(raw)]
        classes, info = self.solver.score(raw, region, directions, seeds, [states[0][1]], supplied_exteriors_only=True)
        ranking = sorted(classes, key=lambda word: (-classes[word][0], word))
        margin = classes[ranking[0]][0] - classes[ranking[1]][0] if len(ranking) > 1 else None
        info['combined_margin'] = float(margin) if margin is not None else None
        if len(ranking) < 2 or margin < np.log(10.0):
            return (None, info)
        for mode in ('ordinary', 'burst'):
            values = info[mode]
            if not values or max(values, key=values.get) != ranking[0]:
                return (None, info)
        return (classes[ranking[0]][1], info)


# Packed regional guard

@lru_cache(maxsize=1)
def packed_regional_guard_library():
    tmp = tempfile.TemporaryDirectory()
    target = Path(tmp.name) / 'screen.so'
    subprocess.run(['c++', '-O3', '-std=c++17', '-shared', '-fPIC', str(kernel_path('regional_risk.cpp')), '-o', str(target)], check=True)
    lib = ctypes.CDLL(str(target))
    lib.tmp = tmp
    lib.regional_risk.argtypes = [ctypes.c_int] * 3 + [ctypes.c_double] + [ctypes.c_void_p] * 26
    lib.regional_risk.restype = None
    return lib

class PackedRegionalGuard:

    def __init__(self, gate):
        p = gate.physical
        m = gate.model
        inverse = p.incidence.tocsc()
        group = np.full(len(m.weights), -1, 'i')
        group[m.variables] = np.repeat(np.arange(len(m.starts)), np.diff(np.r_[m.starts, len(m.variables)]))
        self.gate = gate
        self.cost_cutoff = graph_cost_cutoff(p.weights)
        self.readout_minimum, self.cut_minimum = regional_thresholds(p.weights, gate.model_home, gate.cut_home)
        self.late_minimum = readout_thresholds(p.weights, gate.model_home, 0.1)
        self.physical_minimum = readout_thresholds(p.weights, gate.model_home, 0.001)
        self.orbits = CountOrbits(gate, self.readout_minimum)
        self.regional = CompiledCountRegion(gate.model)
        self.window_membership = np.zeros(len(m.weights), 'i')
        self.retention_limits = np.empty(9, 'd')
        for k, (columns, _, _) in enumerate(m.windows):
            self.window_membership[columns] |= 1 << k
            w = m.weights[columns].astype('d')
            probability = 1.0 / (1.0 + np.exp(w))
            self.retention_limits[k] = probability @ w + 3.5 * np.sqrt(probability * (1.0 - probability) @ (w * w))
        self.arrays = [np.ascontiguousarray(x, t) for x, t in [(inverse.indptr, 'i'), (inverse.indices, 'i'), (p.weights, 'd'), (m.meter, 'u1'), (gate.model_home, 'i'), (gate.cut_home, 'i'), (group, 'i'), (p.region, 'i'), (p.total, 'd'), (p.radii, 'd'), (gate.sum, 'd'), (gate.data_radius, 'd'), (np.add.reduceat(p.weights[m.variables], m.starts), 'd'), (m.transitions, 'i'), (gate.readout, 'd'), (gate.paired, 'd')]]

    def screen(self, ptr, columns, tiers):
        ptr = np.ascontiguousarray(ptr, 'i')
        cols = np.ascontiguousarray(columns, 'i')
        tier = np.ascontiguousarray(tiers, 'u1')
        if len(ptr) != len(tier) + 1 or ptr[0] != 0 or ptr[-1] != len(cols):
            raise ValueError('Invalid packed correction frame')
        masks = np.zeros(len(tier), 'i')
        args = (ptr, cols, tier, *self.arrays, self.readout_minimum, self.cut_minimum, self.late_minimum, self.physical_minimum, self.window_membership, self.retention_limits, masks)
        packed_regional_guard_library().regional_risk(len(tier), len(self.gate.moves), self.readout_minimum.shape[1], self.cost_cutoff, *(a.ctypes.data for a in args))
        high = masks >> 10 & 511
        late = masks >> 19 & 511
        masks &= 1023 | self.retain_for_raw
        ids = np.flatnonzero(high)
        if len(ids):
            found, mixed, *_ = self.orbits.search(ptr, cols, ids)
            if not np.array_equal(found, high[ids]):
                raise ValueError('Regional count screens disagree')
            masks[ids[mixed != 0]] |= 512
        for region in range(9):
            selected = np.flatnonzero((high | late) & 1 << region)
            if not len(selected):
                continue
            gaps = self.ranked_batch(region, selected, ptr, cols, self.regional_settings)
            deeper = late[selected] & 1 << region != 0
            hit = (gaps <= 1e-07) | deeper & (gaps <= self.late_margin)
            repeat = selected[deeper & ~hit]
            masks[selected[hit]] |= 512
            if len(repeat):
                broad = self.ranked_batch(region, repeat, ptr, cols, self.late_settings)
                masks[repeat[broad <= self.late_margin]] |= 512
        return masks
    retain_for_raw = 1 << 28
    regional_settings = dict(width=192, extra_meters=16, factor=1.5, schedule=(0, 1, 0, 1), extras=240)
    late_margin = 4.0 * np.log(14985.0)
    late_settings = dict(width=192, extra_meters=-1, factor=1.5, schedule=(521, 24, 12, 2), extras=240)

    def ranked_batch(self, region, selected, ptr, cols, settings):
        lengths = ptr[selected + 1] - ptr[selected]
        local_ptr = np.r_[0, np.cumsum(lengths)]
        supports = np.concatenate([cols[ptr[i]:ptr[i + 1]] for i in selected])
        return self.regional.batch(region, local_ptr, supports, **settings)[0]

    def high_regions(self, counts, tier):
        total = int(counts.sum())
        base = (counts >= 10) & ((counts >= 16) | (counts >= self.readout_minimum[:, total]))
        late = (tier == 0 or tier >= 3) & (counts >= 10) & ((counts >= 16) | (counts >= self.late_minimum[:, total]))
        return (base, late)

    def physical_regions(self, counts, tier):
        return (tier == 0 or tier >= 4) & (counts >= 10) & ((counts >= 16) | (counts >= self.physical_minimum[:, int(counts.sum())]))


# Quotient path review

def indices(mask):
    while mask:
        lowest = mask & -mask
        yield (lowest.bit_length() - 1)
        mask ^= lowest

class PathProjection:

    def __init__(self, path, reliability):
        h = path.tocsr()
        touched = np.flatnonzero(np.diff(h.indptr))
        pivots = {}
        independent = []
        combos = {}
        for row in touched[np.argsort(-reliability[touched], kind='stable')]:
            a, b = h.indptr[row:row + 2]
            key = sum((1 << int(j) for j in h.indices[a:b]))
            combination = 0
            while key:
                lead = key.bit_length() - 1
                if lead not in pivots:
                    pivots[lead] = (key, combination ^ 1 << len(independent))
                    independent.append(int(row))
                    break
                original, which = pivots[lead]
                key ^= original
                combination ^= which
            else:
                combos[int(row)] = combination
        self.pivots = pivots
        self.independent = np.asarray(independent, 'i')
        self.free = [j for j in range(h.shape[1]) if j not in pivots]
        discarded = np.zeros(h.shape[0], bool)
        discarded[self.independent] = True
        self.keep = np.flatnonzero(~discarded)
        cols = []
        ptr = [0]
        for row in self.keep:
            cols.append(int(row))
            cols.extend((independent[j] for j in indices(combos.get(int(row), 0))))
            ptr.append(len(cols))
        self.transform = sparse.csr_matrix((np.ones(len(cols), 'u1'), cols, ptr), shape=(len(self.keep), h.shape[0]))
        assert not np.any((self.transform @ h).data % 2)

    def solve(self, raw_mask, free_mask=0):
        result = free_mask
        for j, (key, which) in sorted(self.pivots.items()):
            if ((raw_mask & which).bit_count() ^ (result & key).bit_count()) & 1:
                result ^= 1 << j
        return result

class QuotientPathReview:

    def __init__(self, decoder, opposite):
        self.decoder = decoder
        self.opposite = opposite
        self.num_x = decoder.model.graph.shape[1]
        self.order = np.r_[decoder.circuit.selected, opposite.rows]
        self.original = sparse.block_diag((decoder.model.graph, opposite.column_graph), format='csc', dtype='u1')
        self.p = np.r_[opposite.base, opposite.prob]
        self.prior = np.log1p(-self.p) - np.log(self.p)
        self.logical = np.r_[decoder.model.logical, np.zeros(len(opposite.prob), 'u8')]

    @lru_cache(maxsize=5)
    def prepare(self, native):
        columns = tuple((s[2] for s in native))
        part = self.decoder.path(columns, native)
        if part is None:
            raise ValueError('Overlapping native path sites')
        physical = self.decoder.graph[:, part[1]][self.order]
        return self.prepare_graph(physical)

    def prepare_graph(self, physical):
        proj = PathProjection(physical, self.decoder.reliability[self.order])
        raw = (proj.transform @ self.original).tocsc()
        raw.data &= 1
        raw.eliminate_zeros()
        raw.sort_indices()
        group = {}
        inverse = np.empty(raw.shape[1], 'i')
        representative = []
        for j, (lo, hi) in enumerate(zip(raw.indptr[:-1], raw.indptr[1:])):
            if lo == hi:
                inverse[j] = -1
                continue
            key = raw.indices[lo:hi].tobytes()
            g = group.get(key)
            if g is None:
                g = len(representative)
                group[key] = g
                representative.append(j)
            inverse[j] = g
        matrix = raw[:, representative]
        allowed = inverse >= 0
        prob = -np.expm1(np.bincount(inverse[allowed], weights=np.log1p(-2 * self.p[allowed]))) / 2
        weight = np.ascontiguousarray(np.log1p(-prob) - np.log(prob), 'f')
        order = np.argsort(inverse, kind='stable')
        ptr = np.searchsorted(inverse[order], np.arange(len(prob) + 1))
        residues = {}
        pivots = self.original[proj.independent].tocoo()
        for r, c in zip(pivots.row, pivots.col):
            j = int(c)
            residues[j] = residues.get(j, 0) | 1 << int(r)
        return (proj, matrix, weight, order, ptr, residues, inverse)

    def decode(self, raw, native, q=0.28, beam=256, exterior_seeds=(), conditional_priors=()):
        d = np.asarray([s[2] for s in native], 'i')
        prepared = self.prepare(native)
        proj = prepared[0]
        if len(proj.free) > 12:
            return ([], dict(rank=len(proj.independent), free=len(proj.free), bounded=True))
        slices = [sum((1 << f for j, f in enumerate(proj.free) if i & 1 << j)) for i in range(1 << len(proj.free))]
        exteriors, details = self.exteriors(raw, prepared, beam, exterior_seeds, conditional_priors)
        candidates = []
        for x, z, missing, outside_word, logp in exteriors:
            for free_mask in slices:
                mask = proj.solve(missing, free_mask)
                cluster = d[list(indices(mask))]
                w = np.setxor1d(x, cluster)
                word = outside_word ^ logical(self.decoder.model, cluster)
                assert logical(self.decoder.model, w) == word
                log_weight = logp + mask.bit_count() * np.log(q) + (len(d) - mask.bit_count()) * np.log1p(-q)
                candidates.append((word, float(log_weight), w, x, z, mask))
        return (candidates, details)

    def exteriors(self, raw, prepared, beam, exterior_seeds=(), conditional_priors=()):
        proj, matrix, weight, order, ptr, residues, inverse = prepared
        y = raw[self.order]
        residual = np.ascontiguousarray(proj.transform @ y & 1, 'u1')
        ymask = sum((1 << int(j) for j in np.flatnonzero(y[proj.independent])))
        solver = Serial(matrix)
        qsolutions = set()
        for x, z in exterior_seeds:
            groups = inverse[np.r_[x, np.asarray(z, 'i') + self.num_x - 1]]
            kept, count = np.unique(groups[groups >= 0], return_counts=True)
            active = kept[count & 1 != 0]
            check = np.asarray(matrix[:, active].sum(axis=1)).ravel().astype('u1') & 1
            if np.array_equal(check, residual):
                qsolutions.add(tuple(active.tolist()))
        schedules = [(0, 36, 1, weight), (521, 48, 2, weight), (1902, 48, 1, weight)]
        valid = inverse >= 0
        for j, prior in enumerate(conditional_priors):
            conditional = np.clip(expit(-np.r_[prior, self.opposite.prior]), 1e-10, 0.45)
            p = -np.expm1(np.bincount(inverse[valid], weights=np.log1p(-2 * conditional[valid]))) / 2
            reweight = np.ascontiguousarray(np.log1p(-p) - np.log(p), 'f')
            schedules.append(((0, 521)[j % 2], 40, 2, reweight))
        for seed, it, damp, weights in schedules:
            remaining, soft, hard = solver.run(residual, weights, seed, it=it, sp=22, damp=damp)
            if remaining:
                ranks = np.argsort(np.abs(soft), kind='stable').astype('i')
                out = np.empty_like(hard)
                args = (matrix.indptr, matrix.indices, residual, ranks, hard, weights)
                if not solver.dll.osd(*matrix.shape, *(a.ctypes.data for a in args), 250, out.ctypes.data):
                    continue
                hard = out
            if np.array_equal(matrix @ hard & 1, residual):
                qsolutions.add(tuple(np.flatnonzero(hard).tolist()))
        candidates = []
        max_states = 0
        truncated = False
        for compressed in sorted(qsolutions):
            states = {(0, 0): (0.0, ())}
            fixed = []
            fixed_mask = fixed_word = 0
            fixed_cost = 0.0
            for g in compressed:
                members = order[ptr[g]:ptr[g + 1]]
                classes = {}
                for c in members:
                    c = int(c)
                    key = (residues.get(c, 0), int(self.logical[c]))
                    v = classes.setdefault(key, [])
                    v.append(c)
                alts = []
                for (bits, word), ids in classes.items():
                    cols = np.asarray(ids, 'i')
                    col = int(cols[np.argmin(self.prior[cols])])
                    alts.append((bits, word, float(logsumexp(-self.prior[cols])), col))
                if len(alts) == 1:
                    bits, word, cost, col = alts[0]
                    fixed.append(col)
                    fixed_mask ^= bits
                    fixed_word ^= word
                    fixed_cost += cost
                    continue
                combined = {}
                for (mask, word), (val, chosen) in states.items():
                    for bits, change, score, col in alts:
                        key = (mask ^ bits, word ^ change)
                        current = val + score
                        if key in combined:
                            old, w = combined[key]
                            combined[key] = (float(np.logaddexp(old, current)), w if old >= current else chosen + (col,))
                        else:
                            combined[key] = (current, chosen + (col,))
                max_states = max(max_states, len(combined))
                if len(combined) > beam:
                    truncated = True
                    combined = dict(sorted(combined.items(), key=lambda s: (-s[1][0], s[0]))[:beam])
                states = combined
            for (bias, local_word), (score, choice) in states.items():
                outside = np.asarray(fixed + list(choice), 'i')
                x = outside[outside < self.num_x]
                z = outside[outside >= self.num_x] - self.num_x + 1
                candidates.append((np.sort(x), np.sort(z), ymask ^ fixed_mask ^ bias, fixed_word ^ local_word, fixed_cost + score))
        return (candidates, dict(rank=len(proj.independent), free=len(proj.free), quotient_solutions=len(qsolutions), maximum_alias_states=max_states, truncated=truncated))


# Physical path families

class PhysicalPathFamilies:

    def __init__(self, decoder, bank):
        self.decoder = decoder
        self.model = decoder.model
        self.bank = bank
        m = self.model
        end = np.r_[m.starts[1:], len(m.variables)]
        self.readout_groups = [[np.asarray(m.variables[m.starts[30 * k + j]:end[30 * k + j]], 'i') for j in range(30)] for k in range(9)]
        self.pure = []
        for k, groups in enumerate(self.readout_groups):
            choices = []
            for n in range(1, 5):
                for indices in combinations(range(28), n):
                    state = 0
                    size = 0
                    for j in indices:
                        state ^= int(m.transitions[k, j])
                        size += len(groups[j])
                    if not state & 4:
                        continue
                    result = list(indices)
                    for j in range(2):
                        if state & 1 << j:
                            result.append(28 + j)
                            size += len(groups[28 + j])
                    if size == 24:
                        choices.append(result)
            assert len(choices) == 1000
            masks = np.zeros((len(choices), 30), 'i1')
            for j, c in enumerate(choices):
                masks[j, c] = 1
            self.pure.append((choices, masks))

    @lru_cache(maxsize=4096)
    def representation(self, columns, branches):
        parts = self.decoder.path(columns, branches)
        if parts is None:
            return None
        native, full, touched, ids, h = parts
        keys = []
        for a, b in zip(h.indptr[:-1], h.indptr[1:]):
            keys.append(sum((1 << int(i) for i in h.indices[a:b])))
        return (touched, ids, keys)

    def _fast_variant(self, full, columns, branches):
        spec = self.representation(columns, branches)
        if spec is None:
            return []
        touched, ids, keys = spec
        n = len(columns)
        signed = self.decoder.reliability[touched] * (1.0 - 2.0 * full[touched])
        scores = np.bincount(ids, weights=signed, minlength=len(keys))
        piv = {}
        for j in np.argsort(-np.abs(scores), kind='stable'):
            key = keys[j]
            value = int(scores[j] < 0)
            while key:
                lead = key.bit_length() - 1
                if lead not in piv:
                    piv[lead] = (key, value)
                    break
                old, sign = piv[lead]
                key ^= old
                value ^= sign
        free = [j for j in range(n) if j not in piv]
        if len(free) > 5:
            return []
        out = []
        for state in range(1 << len(free)):
            assignment = sum((1 << j for i, j in enumerate(free) if state & 1 << i))
            for j, (key, value) in sorted(piv.items()):
                if (key & assignment).bit_count() & 1 ^ value:
                    assignment |= 1 << j
            fit = np.asarray([(key & assignment).bit_count() & 1 for key in keys], bool)
            gain = float(-scores[fit].sum() + n * np.log(0.72) + assignment.bit_count() * np.log(0.28 / 0.72))
            out.append((gain, assignment))
        return sorted(out, reverse=True)

    def physical_scores(self, full, columns):
        cols = tuple(map(int, columns))
        scored = []
        for native in self.decoder.physical_variants(cols):
            approx = self._fast_variant(full, cols, native)
            if approx:
                scored.append((approx[0][0], native, approx))
        return sorted(scored, reverse=True)

    def fast_estimates(self, full, columns):
        ranked = self.physical_scores(full, columns)
        return ranked[0][2] if ranked else []

    def nominate(self, full, w, regions, per_family=3):
        selected = np.zeros(len(self.model.weights), bool)
        selected[w] = True
        candidates = {}
        for k in sorted(set(regions)):
            groups = self.readout_groups[k]
            choices, masks = self.pure[k]
            hits = np.asarray([selected[v].sum() for v in groups])
            rank = masks @ hits
            eligible = np.flatnonzero(rank >= max(4, int(rank.max()) - 2))
            if len(eligible) > 36:
                eligible = eligible[np.argsort(-rank[eligible], kind='stable')[:36]]
            pure = [np.sort(np.concatenate([groups[t] for t in choices[pos]])) for pos in eligible]
            banks = [(d, 'mixed') for j, d in enumerate(self.bank.moves) if self.bank.region[j] == k]
            for cols, kind in [*banks, *[(p, 'pure') for p in pure]]:
                key = tuple(sorted(map(int, cols)))
                if key in candidates:
                    continue
                scores = self.fast_estimates(full, key)
                if scores:
                    candidates[key] = (scores[0][0], k, kind)
        nominated = []
        for k in sorted(set(regions)):
            for kind in ('mixed', 'pure'):
                v = sorted(((a, key) for key, (a, b, c) in candidates.items() if b == k and c == kind), reverse=True)
                nominated.extend(((k, kind, score, np.asarray(key, 'i')) for score, key in v[:per_family]))
        return (nominated, candidates)


# Count orbit screen

@lru_cache(maxsize=1)
def count_orbit_screen_library():
    build = tempfile.TemporaryDirectory()
    target = Path(build.name) / 'count-orbits.so'
    subprocess.run(['c++', '-O3', '-std=c++17', '-shared', '-fPIC', str(kernel_path('count_orbit_screen.cpp')), '-o', str(target)], check=True)
    lib = ctypes.CDLL(str(target))
    lib.build = build
    lib.count_orbits.argtypes = [ctypes.c_int] * 3 + [ctypes.c_void_p] * 18
    lib.count_orbits.restype = None
    return lib

class CountOrbits:

    def __init__(self, gate, minimum):
        m = gate.model
        self.minimum = minimum
        permutation = np.argsort(gate.region, kind='stable')
        self.directions = [gate.moves[i] for i in permutation]
        self.groups = np.split(m.variables, m.starts[1:])
        group = np.full(len(m.weights), -1, 'i')
        group[m.variables] = np.repeat(np.arange(len(m.starts)), list(map(len, self.groups)))
        weights = gate.physical.weights
        self.ncols = len(weights)
        self.arrays = [np.ascontiguousarray(v, t) for v, t in ((gate.model_home, 'i'), (group, 'i'), (weights, 'd'), (np.add.reduceat(weights[m.variables], m.starts), 'd'), (m.transitions, 'i'), (np.r_[0, np.bincount(gate.region, minlength=9).cumsum()], 'i'), (np.r_[0, np.cumsum(list(map(len, self.directions)))], 'i'), (np.concatenate(self.directions), 'i'), ([np.bitwise_xor.reduce(m.logical[x], initial=np.uint64(0)) for x in self.directions], '<u8'), (minimum, 'i'))]

    def search(self, ptr, cols, select=None):
        ptr = np.ascontiguousarray(ptr, 'i')
        cols = np.ascontiguousarray(cols, 'i')
        select = np.arange(len(ptr) - 1, dtype='i') if select is None else np.ascontiguousarray(select, 'i')
        n = len(select)
        high = np.zeros(n, 'i')
        refer = np.zeros(n, 'i')
        shape = (n, 9, 2)
        moves = np.full(shape, -1, 'i')
        gauges = np.zeros(shape, 'u4')
        cost = np.full(shape, np.inf)
        arrays = (select, ptr, cols, *self.arrays, high, refer, moves, gauges, cost)
        count_orbit_screen_library().count_orbits(n, self.minimum.shape[1], self.ncols, *(a.ctypes.data for a in arrays))
        return (high, refer, moves, gauges, cost)

    def competitors(self, witness):
        _, mask, moves, gauges, _ = self.search([0, len(witness)], witness)
        answers = []
        for k in range(9):
            if not int(mask[0]) >> k & 1:
                continue
            for j, bits in zip(moves[0, k], gauges[0, k]):
                x = np.asarray(witness, 'i')
                if j >= 0:
                    x = np.setxor1d(x, self.directions[j])
                for t in range(30):
                    if int(bits) >> t & 1:
                        x = np.setxor1d(x, self.groups[30 * k + t])
                answers.append(x)
        return answers


# Native path peeling

class PhysicalPathDecoder:

    def __init__(self, circuit, geometry, directory):
        self.circuit = circuit
        self.model = geometry
        with np.load(directory / 'sparse_matrices.npz') as z:
            self.graph = sparse.csc_matrix((z['h_data'], z['h_indices'], z['h_indptr']), shape=z['h_shape'])
            p = z['probabilities']
        with np.load(directory / 'compact_metadata.npz') as z:
            self.full = z['branch_to_column']
        self.sign = np.exp(self.graph @ np.log1p(-2 * p))
        self.reliability = np.log((1 + self.sign) / np.maximum(1 - self.sign, 1e-12))
        self.background = Serial(circuit.h)
        cuts = circuit.data_gate_cuts if hasattr(circuit, 'data_gate_cuts') else [data_gate_rows(circuit, 21 + 60 * k) for k in range(9)]
        self.data_cuts = [{int(c): (int(l), int(b), int(c)) for l, b, c in rows} for rows in cuts]

    def physical_variants(self, cols):
        base = tuple((tuple(self.circuit.physical(int(c))) for c in cols))
        variants = [base]
        for table in self.data_cuts:
            if sum((int(c) in table for c in cols)) < 5:
                continue
            moved = tuple((table.get(int(c), row) for c, row in zip(cols, base)))
            if moved != base and len({r[0] for r in moved}) == len(moved):
                variants.append(moved)
        return variants

    @lru_cache(maxsize=4096)
    def path(self, columns, branches=None):
        native = np.asarray(self.physical_variants(columns)[0] if branches is None else branches, 'i')
        assert np.array_equal(native[:, 2], columns)
        assert np.array_equal(self.circuit.table[native[:, 0], native[:, 1] - 1], columns)
        if len(np.unique(native[:, 0])) != len(native):
            return None
        full = self.full[native[:, 0], native[:, 1] - 1]
        if np.any(full < 0):
            raise ValueError('Selected native event is missing from the full detector graph')
        change = self.graph[:, full].tocsr()
        touched = np.flatnonzero(np.diff(change.indptr))
        restricted = change[touched].toarray()
        unique, ids = np.unique(np.packbits(restricted, axis=1, bitorder='little'), return_inverse=True, axis=0)
        h = sparse.csr_matrix(np.unpackbits(unique, axis=1, bitorder='little', count=len(columns)))
        return (native, full, touched, ids, h)

    def estimate(self, full_record, columns, q=0.28, seconds=4.0, branches=None):
        d = np.asarray(columns, 'i')
        path = self.path(tuple(d), branches)
        if path is None:
            return []
        native, full, touched, ids, h = path
        odds = self.reliability[touched] * (1.0 - 2.0 * full_record[touched])
        scores = np.bincount(ids, weights=odds, minlength=h.shape[0])
        prefer = (scores < 0).astype('i')
        n, m = (len(d), len(scores))
        degrees = np.diff(h.indptr)
        slack = (degrees + 1) // 2
        eq = sparse.hstack((h, sparse.eye(m, format='csr'), -2 * sparse.eye(m, format='csr')), format='csc')
        constraints = LinearConstraint(eq, prefer, prefer)
        flat = np.ones(n) * np.log((1 - q) / q)
        result = milp(np.r_[flat, np.abs(scores), np.zeros(m)], integrality=np.ones(n + 2 * m, 'u1'), bounds=Bounds(np.zeros(n + 2 * m), np.r_[np.ones(n + m), slack]), constraints=constraints, options={'time_limit': seconds, 'mip_rel_gap': 0.0, 'presolve': True})
        if result.x is None:
            return []
        active = np.rint(result.x[:n]).astype(bool)
        answers = []
        for state in (active, ~active):
            cols = d[state]
            flips = np.asarray(self.graph[:, full[state]].sum(axis=1)).ravel().astype('u1') & 1
            parity = np.asarray(h @ state.astype('u1')).ravel() & 1
            residual = np.abs(scores) @ (parity != prefer)
            gain = float(np.abs(scores) @ prefer - residual - flat @ state + n * np.log1p(-q))
            answers.append((cols, flips, gain, dict(physical_faults=len(cols), optimal=result.status == 0, informative_parities=m, touched=len(touched), score=gain)))
        return answers

    @lru_cache(maxsize=128)
    def decode_background(self, packed):
        m = self.model
        bits = np.unpackbits(np.frombuffer(packed, 'u1'), count=m.graph.shape[0], bitorder='little')
        outputs = []
        for seed, iterations in ((0, 38), (521, 48)):
            res, soft, hard = self.background.run(bits, m.weights, seed, it=iterations, sp=22, damp=2)
            if res:
                order = np.argsort(np.abs(soft), kind='stable').astype('i')
                out = np.empty_like(hard)
                buffers = (m.graph.indptr, m.graph.indices, bits, order, hard, np.ascontiguousarray(m.weights, 'f'))
                ok = self.background.dll.osd(*m.graph.shape, *(a.ctypes.data for a in buffers), 240, out.ctypes.data)
                if not ok:
                    continue
                hard = out
            if np.array_equal(m.graph @ hard & 1, bits):
                v = np.flatnonzero(hard).astype('i')
                if not any((np.array_equal(v, w) for w in outputs)):
                    outputs.append(v)
        return outputs

    def proposals(self, full_record, columns, branches=None):
        candidates = []
        for cluster, changes, gain, desc in self.estimate(full_record, columns, branches=branches):
            residual = full_record ^ changes
            packed = np.packbits(residual[self.circuit.selected], bitorder='little').tobytes()
            for background in self.decode_background(packed):
                support = np.setxor1d(cluster, background)
                if self.circuit.effect(support)[0] != np.packbits(full_record[self.circuit.selected], bitorder='little').tobytes():
                    raise ValueError('Physical path subtraction failed the selected detector equations')
                score = float(self.model.weights[background].sum()) + len(cluster) * np.log(0.72 / 0.28)
                candidates.append(dict(word=logical(self.model, support), columns=support.tolist(), gain=gain, residual_cost=float(self.model.weights[background].sum()), conditional_cost=score, **{k: v for k, v in desc.items() if k != 'score'}))
        return candidates


# Stream selected witnesses

class WitnessSelector:

    def __init__(self, records, ordinary, concentration):
        self.records = records
        self.ordinary = ordinary
        self.concentration = concentration
        self.supports = {}
        self.seen = np.zeros(len(records), bool)

    def observe(self, ids, padded, lengths, accepted, tiers, requests, conditional):
        accepted = np.asarray(accepted, bool)
        if not np.any(accepted):
            return
        keys = np.asarray(ids, int)[accepted]
        if np.any(self.seen[keys]):
            raise ValueError('A correction was accepted twice in the cascade')
        self.seen[keys] = True
        sizes = np.asarray(lengths)[accepted]
        if np.min(sizes) < 0 or np.max(sizes) > padded.shape[1]:
            raise ValueError('Invalid accepted physical correction length')
        tier = np.full(len(keys), tiers, 'u1') if np.isscalar(tiers) else np.asarray(tiers)[keys]
        rows = padded[accepted, :int(np.max(sizes))]
        columns = rows[np.arange(rows.shape[1]) < sizes[:, None]]
        ptr = np.r_[0, np.cumsum(sizes)]
        prior = self.ordinary.screen(ptr, columns, tier)
        raw = self.concentration.screen(self.records.packed[keys], ptr, columns)
        mandatory = np.isin(keys, list(requests)) | np.isin(keys, list(conditional)) | (tier == 0)
        for j in np.flatnonzero((prior != 0) | (raw != 0) | mandatory):
            self.supports[int(keys[j])] = rows[j, :sizes[j]].copy()

    def decode(self, front, referee):
        import base64
        import zlib
        if front.basis != 'X' or not getattr(front.primary, 'defer_competition', False):
            raise ValueError('Sparse witness collection needs the X cascade with deferred CPU review')
        tiers, words, _, trace, _ = streaming_cascade_Cascade.decode(front, self.records, collect=False, observe_witnesses=self.observe)
        if np.any((tiers != 0) & ~self.seen):
            raise ValueError('Some accepted shots never reached the witness screen')
        if any((tiers[i] and i not in self.supports for i in front.review_requests)):
            raise ValueError('Missing upstream physical witness')
        baseline = referee.apply(referee.review(self.records, front.review_requests), words, self.supports)
        previous = {row['i']: np.frombuffer(zlib.decompress(base64.b64decode(row['columns'], validate=True)), '<i4') for row in baseline['inputs']}
        return (tiers, words, trace, self.supports, previous)


# Economic witness screen

class EconomicWitnessScreen(WitnessSelector):

    def __init__(self, records, ordinary, concentration, native, trigger, measured_activity=None):
        self.native = native
        self.original_guard = ordinary
        self.measured_activity = measured_activity
        parent = self

        class Combined:

            def screen(self, ptr, cols, tiers):
                old = ordinary.screen(ptr, cols, tiers)
                margins, _ = parent.native.screen(ptr, cols)
                return old | (margins <= 7)
        super().__init__(records, Combined(), concentration)
        self.offsets = np.asarray(trigger['byte_offsets'], 'i')
        self.masks = np.asarray(trigger['byte_masks'], 'u1')
        self.threshold = trigger['threshold']
        self.weight = np.asarray([i.bit_count() for i in range(256)], 'u1')

    def threshold_referral(self, keys, tiers):
        eligible = np.flatnonzero(np.asarray(tiers) >= 4)
        if not len(eligible):
            return np.empty(0, 'i')
        wire = self.records.full[np.asarray(keys)[eligible, None], self.offsets]
        occupied = self.weight[wire & self.masks].sum(axis=1)
        return eligible[occupied >= self.threshold]

    def observe(self, ids, padded, lengths, accepted, tiers, requests, conditional):
        super().observe(ids, padded, lengths, accepted, tiers, requests, conditional)
        ix = np.flatnonzero(accepted)
        if not len(ix) or (np.isscalar(tiers) and tiers < 4):
            return
        keys = np.asarray(ids, int)[ix]
        tt = np.full(len(keys), tiers, 'u1') if np.isscalar(tiers) else np.asarray(tiers)[keys]
        held = self.threshold_referral(keys, tt) if self.measured_activity is None else np.flatnonzero(tt >= 4)
        for j in held:
            pos = ix[j]
            self.supports[int(keys[j])] = padded[pos, :lengths[pos]].copy()

    def nominations(self, tiers, supports):
        keys = np.array(sorted(supports), 'i')
        if not len(keys):
            return []
        sizes = [len(supports[i]) for i in keys]
        ptr = np.r_[0, np.cumsum(sizes)]
        cols = np.concatenate([supports[i] for i in keys])
        base = self.original_guard.screen(ptr, cols, tiers[keys])
        extra = self.concentration.screen(self.records.packed[keys], ptr, cols)
        margin, path = self.native.screen(ptr, cols)
        high = np.zeros(len(keys), bool)
        high[self.threshold_referral(keys, tiers[keys])] = True
        measured = {}
        concentrated = set()
        if self.measured_activity is not None:
            circuit = self.measured_activity.circuit
            pure = self.original_guard.gate.model
            for j in np.flatnonzero((tiers[keys] >= 4) | (base & self.original_guard.retain_for_raw != 0)):
                i = int(keys[j])
                w = supports[i]
                counts = circuit.counts(w)
                if counts.max() < (5 if tiers[i] >= 4 else 8):
                    continue
                raw = np.unpackbits(self.records.full[i], count=self.measured_activity.matrix.shape[1], bitorder='little')
                nomination = self.measured_activity.nominations(raw, counts, int(tiers[i]), pure, w)
                if nomination:
                    measured[j] = nomination
                if self.measured_activity.costly_regions(raw, counts, int(tiers[i]), pure, w):
                    concentrated.add(j)
        include = (base != 0) | (extra != 0) | (margin <= 7) | high
        if measured:
            include[list(measured)] = True
        if concentrated:
            include[list(concentrated)] = True
        out = []
        for j in np.flatnonzero(include):
            i = int(keys[j])
            regions = {k for k in range(9) if extra[j] & 1 << k}
            if base[j] & 511:
                regions.update((v[0] for v in self.original_guard.gate.inspect(supports[i], int(tiers[i]))))
            if regions or base[j] & 512 or margin[j] <= 7 or high[j] or (j in measured) or (j in concentrated):
                signal = dict(index=i, regions=sorted(regions), alias_margin=int(margin[j]), alias_path=int(path[j]), threshold_referral=bool(high[j]))
                if self.measured_activity is not None:
                    signal['measured_paths'] = measured.get(j, [])
                out.append(signal)
        return out


# Streaming cascade

class streaming_cascade_Cascade:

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
        self.column = None
        self.tertiary = None

    def decode(self, syndrome, collect=False, observe_witnesses=None):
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
        proposed = [None] * n
        rivals = {}
        held_for_screen = {}
        conditional_windows = {}
        self.review_requests = {}
        if self.basis == 'X' and getattr(self.primary, 'defer_competition', False):
            count_guard = guard()
            self.review_requests = ReviewRequests(tier, collect or observe_witnesses is not None)
            region_screen = physical_rivals()
        else:
            region_screen = None

        def screen_accepted(ids, raw, length, eligible, check_mixed=True, accepted_tier=None):
            if region_screen is None:
                return
            high, deepen = count_guard.check(raw, length, eligible)
            raised = high[high != 0]
            if len(raised):
                self.review_requests.elevated += np.bincount(raised, minlength=512)
            for i in np.flatnonzero(deepen | np.where(tier[np.asarray(ids)] == 6, high, 0)):
                index = int(ids[i])
                mask = int(deepen[i] | (high[i] if tier[index] == 6 else 0))
                old_mask = conditional_windows.get(index, (0, None))[0]
                conditional_windows[index] = (mask | old_mask, raw[i, :length[i]].copy())
            if check_mixed:
                nearby = region_screen.screen(raw, length, eligible)
                for i in np.flatnonzero(nearby >= 0):
                    index = int(ids[i])
                    region = int(nearby[i])
                    prior = self.review_requests.get(index)
                    other = int(prior[0]) if prior is not None and int(prior[0]) != region else -1
                    self.review_requests[index] = (region, raw[i, :length[i]].copy(), 'competitor', other)
            if observe_witnesses is not None:
                observe_witnesses(ids, raw, length, eligible, tier if accepted_tier is None else accepted_tier, self.review_requests, conditional_windows)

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

        def review_accepted(index, word, excess, position):
            if self.basis != 'X' or excess < 3.0 or self.middle.margin[position] >= 80.0:
                return
            if not getattr(self.primary, 'defer_competition', False):
                return
            regional = geometry()
            region = int(np.argmin(regional.gaps(word)))
            if float(regional.region_costs[word, region].sum()) > regional.review_cost[region]:
                self.review_requests[int(index)] = (region, word, 'screened')
        for j in range(0, n, self.primary.batch):
            end = min(n, j + self.primary.batch)
            t, p, c, _, _ = self.primary.decode(s[j:end], collect=False)
            self.raw_tiers[j:end] = t
            self.raw_predictions[j:end] = p
            raw, lens = self.primary.last_words
            _, _, _, z, m, d, r = self.primary.last
            safe = (t > 0) & ((m < 14) & (z < 2.5) if self.basis == 'X' else d <= 7)
            original_clean[j:end] = safe
            if self.basis == 'X':
                root_margin[j:end] = self.primary.finish.margins(raw, lens)
                safe = (t > 0) & (m <= 8) & (z < 2.5) & (root_margin[j:end] >= 96.0)
            screen_accepted(np.arange(j, end), raw, lens, safe, check_mixed=False, accepted_tier=1)
            accepted = np.flatnonzero(safe)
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
                    accepted = (tt > 0) & (agrees | ~has_prior & (d <= 3))
                screen_accepted(ids, raw, lens, accepted, accepted_tier=2)
                keys = ids[accepted]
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
                                if region_screen is not None:
                                    held_for_screen[int(k)] = w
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
        if self.middle is not None:
            for off in range(0, len(middle_ids), self.middle.cap):
                ids = middle_ids[off:off + self.middle.cap]
                ww, p, c, z, met, votes, nav, conflict = self.middle.review(np.ascontiguousarray(s[ids]), [proposed[i] for i in ids])
                new_conflicts(self.middle, ids)
                safe = (votes == 2) & ~conflict & np.array([int(k) not in rivals for k in ids])
                if self.basis == 'X':
                    safe &= (met < 14) & ((z < 3.5) | (met < 10)) & (self.middle.margin >= 60.0)
                self.review_stats[0] += int(np.sum(votes != 2))
                self.review_stats[1] += int(np.sum(conflict))
                self.review_stats[2] += int(np.sum((votes == 2) & ~conflict & ~safe))
                mid_votes[ids] = votes
                midpred[ids] = p
                for i, k in enumerate(ids):
                    proposed[k] = ww[i]
                    if safe[i]:
                        tier[k] = 3
                        if region_screen is not None:
                            held_for_screen[int(k)] = ww[i]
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
                thirdvotes[ids] = votes
                thirdpred[ids] = p
                self.review_stats[3] += int(np.sum(votes != 2))
                self.review_stats[4] += int(np.sum(conflict))
                self.review_stats[5] += int(np.sum(safe))
                for i, k in enumerate(ids):
                    proposed[k] = ww[i]
                    if safe[i]:
                        tier[k] = 4
                        if region_screen is not None:
                            held_for_screen[int(k)] = ww[i]
                        review_accepted(k, ww[i], z[i], i)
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
                safe = (votes >= 1) & ~conflict & (row_votes >= 1) & (votes + row_votes >= 3) & ((met < 14) & (z < 3.8) if self.basis == 'X' else True) & np.array([int(k) not in rivals for k in ids])
                if self.basis == 'X':
                    safe &= self.middle.margin >= 55.0
                for i, k in enumerate(ids):
                    if ww[i] is not None:
                        proposed[k] = ww[i]
                    if safe[i]:
                        tier[k] = 5
                        if region_screen is not None:
                            held_for_screen[int(k)] = ww[i]
                        review_accepted(k, ww[i], z[i], i)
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
                t, p, c, _, w = self.fallback.decode(s[ids], collect or region_screen is not None, previous=[[proposed[i]] + [w for _, w in rivals.get(int(i), {}).values()] for i in ids])
                tier[ids] = np.where(t > 0, 6, 0).astype('u1')
                self.review_requests.update({int(ids[i]): value for i, value in self.fallback.requests.items()})
                words[ids] = p
                cost[ids] = c
                if region_screen is not None:
                    held_for_screen.update({int(ids[i]): value for i, value in w.items()})
                    regional = self.fallback.regional
                    for i, support in w.items():
                        costs = np.asarray(regional.region_costs[support].sum(axis=0)).ravel()
                        regions = np.flatnonzero(costs > regional.upper_cost)
                        if len(regions):
                            conditional_windows[int(ids[i])] = (sum((1 << int(k) for k in regions)), support)
                if collect:
                    witness.update({int(ids[i]): v for i, v in w.items()})
        if held_for_screen:
            keys = list(held_for_screen)
            for start in range(0, len(keys), 256):
                chunk = keys[start:start + 256]
                supports = [held_for_screen[k] for k in chunk]
                length = np.asarray([len(w) for w in supports], 'i')
                packed = np.zeros((len(chunk), int(length.max())), 'i')
                for i, w in enumerate(supports):
                    packed[i, :len(w)] = w
                screen_accepted(chunk, packed, length, np.ones(len(chunk), 'u1'))
        for index, (mask, support) in conditional_windows.items():
            request = self.review_requests.get(index)
            if request is None:
                region = (mask & -mask).bit_length() - 1
                request = (region, support, 'conditional-window')
            defaults = ('standard', -1)
            self.review_requests[index] = (*request, *defaults[len(request) - 2:], mask)
        self.rival_count = len(rivals)
        stamp()
        return (tier, words, cost, [len(second_ids), len(middle_ids), len(third_ids), len(column_ids), len(hard), self.review_stats, self.stage_times], witness)


# Packed raw readout gate

@lru_cache(maxsize=1)
def packed_raw_readout_gate_library():
    folder = tempfile.TemporaryDirectory()
    binary = Path(folder.name) / 'raw_gate.so'
    subprocess.run(['c++', '-O3', '-std=c++17', '-shared', '-fPIC', str(kernel_path('raw_readout_gate.cpp')), '-o', str(binary)], check=True)
    dll = ctypes.CDLL(str(binary))
    dll.folder = folder
    dll.raw_readout_gate.argtypes = [ctypes.c_int] * 3 + [ctypes.c_void_p] * 11 + [ctypes.c_float, ctypes.c_void_p]
    dll.raw_readout_gate.restype = None
    return dll

class PackedRawReadoutGate:

    def __init__(self, circuit, gate, raw):
        inc = gate.physical.incidence.multiply(circuit.meter).tocsc()
        inc.eliminate_zeros()
        matrix = raw.matrix.tocsr()
        self.expected = (raw.nrows + 7) // 8
        self.arrays = [np.ascontiguousarray(a, t) for a, t in [(circuit.home, 'i'), (inc.indptr, 'i'), (inc.indices, 'i'), (raw.regions, 'i'), (matrix.indptr, 'i'), (matrix.indices, 'i'), (matrix.data, 'f'), (raw.intercept, 'f')]]

    def screen(self, packed, ptr, columns):
        wire = np.ascontiguousarray(packed, 'u1')
        ptr = np.ascontiguousarray(ptr, 'i')
        columns = np.ascontiguousarray(columns, 'i')
        if wire.ndim != 2 or wire.shape[1] != self.expected or len(ptr) != len(wire) + 1 or ptr[0] or (ptr[-1] != len(columns)):
            raise ValueError('Inconsistent packed detector or correction frame')
        out = np.zeros(len(wire), 'i')
        args = [wire, ptr, columns, *self.arrays]
        packed_raw_readout_gate_library().raw_readout_gate(len(wire), len(self.arrays[3]), wire.shape[1], *(a.ctypes.data for a in args), np.log(1000.0), out.ctypes.data)
        return out


# Native erasure seeds

class NativeErasureSeeds:

    def __init__(self, paths, other):
        self.paths = paths
        self.other = other
        self.xkernel = Serial(paths.model.graph)

    def ratios(self, sites):
        records = []
        circuit = self.paths.circuit
        for loc in sites:
            n = 4 ** int(circuit.width[loc]) - 1
            x = circuit.table[loc, :n]
            full = self.paths.full[loc, :n]
            g = np.zeros(n, 'i')
            valid = full >= 0
            g[valid] = self.other.full_group[full[valid]]
            records.append((n, Counter(x[x >= 0].tolist()), Counter((g[g > 0] - 1).tolist())))
        return records

    @staticmethod
    def prior(probability, records, q, which, external=None):
        signed = 1.0 - 2 * probability
        for value in records:
            n = value[0]
            for k, count in value[which].items():
                fraction = count / n
                signed[k] *= (1.0 - 2 * q * fraction) / (1.0 - 0.002 * fraction)
        p = np.clip((1.0 - signed) / 2, 1e-09, 1.0 - 1e-09)
        weights = np.log1p(-p) - np.log(p)
        if external is not None:
            weights += external
        return np.ascontiguousarray(weights, 'f')

    @staticmethod
    def solve(matrix, kernel, raw, weights, seed):
        syndrome = np.ascontiguousarray(raw, 'u1')
        rem, soft, out = kernel.run(syndrome, weights, seed, it=45, sp=22, damp=2)
        if rem:
            ranking = np.argsort(np.abs(soft), kind='stable').astype('i')
            exact = np.empty_like(out)
            args = (matrix.indptr, matrix.indices, syndrome, ranking, out, weights)
            if not kernel.dll.osd(*matrix.shape, *(x.ctypes.data for x in args), 240, exact.ctypes.data):
                return None
            out = exact
        return tuple(np.flatnonzero(out).tolist()) if np.array_equal(matrix @ out & 1, syndrome) else None

    def propose(self, raw, sites, initial):
        records = self.ratios(sites)
        other = self.other
        model = self.paths.model
        selected = raw[self.paths.circuit.selected]
        companion = raw[other.rows]
        xs = {tuple(x.tolist()) for x, z in initial}
        zs = {tuple(z.tolist()) for x, z in initial}
        delta = other.priors(raw)[0][1] - model.weights
        for q, seed in ((0.04, 521), (0.16, 0), (0.32, 1902)):
            for ext in (None, delta):
                w = self.prior(other.base, records, q, 1, ext)
                x = self.solve(model.graph, self.xkernel, selected, w, seed)
                if x is not None:
                    xs.add(x)
            wz = self.prior(other.prob, records, q, 2)
            z = self.solve(other.column_graph, other.kernel, companion, wz, seed)
            if z is not None:
                zs.add(tuple((int(i) + 1 for i in z)))
        return [(np.asarray(x, 'i'), np.asarray(z, 'i')) for x in sorted(xs) for z in sorted(zs)]

    def residual_proposals(self, raw, local, anchors):
        graph = self.paths.graph
        records = {}
        for state in sorted(anchors):
            cols = np.array([f[v] for f, v in zip(local.full, state)], 'i')
            delta = np.asarray(graph[:, cols[cols >= 0]].sum(axis=1)).ravel().astype('u1') & 1
            remaining = raw ^ delta
            records[remaining.tobytes()] = remaining
            alternatives = []
            for j, labels in enumerate(local.full):
                for change, col in enumerate(labels[1:], 1):
                    rows = graph.indices[graph.indptr[col]:graph.indptr[col + 1]]
                    raw_gain = self.paths.reliability[rows] @ (2.0 * remaining[rows] - 1.0)
                    activated = int(state[j] ^ change != 0) - int(state[j] != 0)
                    alternatives.append((raw_gain + activated * local.odd[-1][j], j, change, rows))
            for _, j, change, rows in sorted(alternatives, key=lambda a: (-a[0], a[1], a[2]))[:3]:
                residual = remaining.copy()
                residual[rows] ^= 1
                records[residual.tobytes()] = residual
        seeds = {}
        for measured in records.values():
            selected = np.packbits(measured[self.paths.circuit.selected], bitorder='little').tobytes()
            xs = {tuple(w.tolist()) for w in self.paths.decode_background(selected)}
            estimates = self.other.priors(measured)
            for n in (0, 1):
                w = self.solve(self.paths.model.graph, self.xkernel, measured[self.paths.circuit.selected], np.ascontiguousarray(estimates[n][1], 'f'), (0, 521)[n])
                if w is not None:
                    xs.add(w)
            zs = self.other.witnesses(measured)
            for x in xs:
                for z in zs:
                    seeds[x, tuple(z)] = (np.asarray(x, 'i'), np.asarray(z, 'i'))
        return list(seeds.values())

def direct_exteriors(quotient, raw, prepared, seeds):
    proj, matrix, _, _, _, residues, inverse = prepared
    y = raw[quotient.order]
    measured = np.asarray(proj.transform @ y & 1, 'u1')
    target = reduce(xor, (1 << int(j) for j in np.flatnonzero(y[proj.independent])), 0)
    entries = {}
    for x, z in seeds:
        tokens = np.r_[x, z + quotient.num_x - 1]
        groups = inverse[tokens]
        ids, count = np.unique(groups[groups >= 0], return_counts=True)
        odd = ids[count & 1 != 0]
        check = np.asarray(matrix[:, odd].sum(axis=1)).ravel().astype('u1') & 1
        if not np.array_equal(check, measured):
            continue
        for kept in (tokens, tokens[groups >= 0], tokens[np.isin(groups, odd)]):
            cx = np.sort(kept[kept < quotient.num_x])
            cz = np.sort(kept[kept >= quotient.num_x] - quotient.num_x + 1)
            key = (tuple(cx.tolist()), tuple(cz.tolist()))
            missing = reduce(xor, (residues.get(int(j), 0) for j in kept), target)
            entries[key] = (cx, cz, missing, logical(quotient.decoder.model, cx), 0.0)
    return list(entries.values())


# Native site erasure

def parity(values):
    cols, counts = np.unique(np.asarray(values, 'i'), return_counts=True)
    return cols[(cols >= 0) & (counts & 1 != 0)]

class LocalPaulis:

    def __init__(self, paths, opposite, sites):
        self.paths = paths
        self.other = opposite
        self.sites = sites
        self.widths = paths.circuit.width[list(sites)].astype('i')
        self.generators = []
        self.offsets = [0]
        self.selected = []
        self.companion = []
        self.words = []
        self.full = []
        for loc, width in zip(sites, self.widths):
            full = np.r_[-1, paths.full[loc, :4 ** int(width) - 1]].astype('i')
            codes = [0]
            for branch in (1, 3, 4, 12)[:2 * int(width)]:
                if full[branch] in full[codes]:
                    continue
                self.generators.append(full[branch])
                codes += list(np.asarray(codes) ^ branch)
            assert set(full[codes]) == set(full) and len(np.unique(full[codes])) == len(codes)
            self.offsets.append(len(self.generators))
            self.full.append(full[codes])
            primary = np.r_[-1, paths.circuit.table[loc, :4 ** int(width) - 1]][codes]
            companion = np.zeros(len(codes), 'i')
            visible = full[codes] >= 0
            companion[visible] = opposite.full_group[full[np.asarray(codes)[visible]]]
            words = np.zeros(len(codes), 'u8')
            seen = primary >= 0
            words[seen] = paths.model.logical[primary[seen]]
            self.selected.append(primary)
            self.companion.append(companion)
            self.words.append(words)
        self.ranks = np.diff(self.offsets)
        self.degeneracy = 4 ** self.widths // (1 << self.ranks)
        self.rates = (0.001, 0.12, 0.28, 0.42)

    def bind(self, proj, factorize=False):
        self.proj = proj
        self.factorized = None
        if len(proj.free) > 14 and (not factorize):
            return
        self.zero = []
        self.odd = []
        for p in self.rates:
            n = 4 ** self.widths - 1
            inactive = 1 - p + (self.degeneracy - 1) * p / n
            self.zero.append(np.log(inactive).sum())
            self.odd.append(np.log(self.degeneracy * p / n / inactive))
        if len(proj.free) > 14:
            solver = LocalElimination(self)
            if solver.possible:
                self.factorized = solver
            return
        self.variation = np.zeros((1 << len(proj.free), len(self.sites)), 'u1')
        for j, col in enumerate(proj.free):
            state = proj.solve(0, 1 << col)
            n = 1 << j
            self.variation[n:2 * n] = self.variation[:n] ^ self.local(state)
        dx = np.zeros(len(self.variation), 'u8')
        for j, words in enumerate(self.words):
            dx ^= words[self.variation[:, j]]
        self.classes = {int(w): np.flatnonzero(dx == w) for w in np.unique(dx)}

    def local(self, state):
        return np.asarray([state >> a & (1 << b - a) - 1 for a, b in zip(self.offsets[:-1], self.offsets[1:])], 'u1')

    @lru_cache(maxsize=128)
    def evaluate(self, missing):
        if self.factorized is not None:
            return self.factorized.evaluate(missing)
        reference = self.local(self.proj.solve(missing))
        local_word = 0
        for j, words in enumerate(self.words):
            local_word ^= int(words[reference[j]])
        active = self.variation != reference
        terms = np.stack([base + active @ odds for base, odds in zip(self.zero, self.odd)])
        terms = np.stack((terms[0], logsumexp(terms[1:], axis=0) - np.log(len(self.rates) - 1)))
        result = {}
        for dx, ids in self.classes.items():
            logp = logsumexp(terms[:, ids], axis=1)
            best = ids[np.argmax(terms[:, ids], axis=1)]
            result[local_word ^ dx] = (logp, [reference ^ self.variation[i] for i in best])
        return result

    def correction(self, assignment, x, z):
        selected = parity([col[ii] for col, ii in zip(self.selected, assignment)])
        other = parity([col[ii] for col, ii in zip(self.companion, assignment)])
        return (np.setxor1d(x, selected), np.setxor1d(z, other[other > 0]))

class NativeSiteErasure:

    def __init__(self, paths, other, channel, expand_exterior=False, turbo_seeds=False, residual_seeds=False, factorize=False):
        self.paths = paths
        self.other = other
        self.channel = channel
        self.quotient = QuotientPathReview(paths, other)
        self.expand_exterior = expand_exterior
        self.residual_seeds = residual_seeds
        self.factorize = factorize
        self.seed_generator = None
        if turbo_seeds:
            self.seed_generator = NativeErasureSeeds(paths, other)

    @lru_cache(maxsize=3)
    def prepare(self, sites):
        local = LocalPaulis(self.paths, self.other, sites)
        graph = self.paths.graph[:, local.generators][self.quotient.order]
        prepared = self.quotient.prepare_graph(graph)
        local.bind(prepared[0], self.factorize)
        return (local, prepared)

    @lru_cache(maxsize=6)
    def hidden_events(self, sites):
        _, prepared = self.prepare(sites)
        _, _, _, _, _, residues, inverse = prepared
        channel = self.channel
        nx = self.quotient.num_x
        a = np.full(len(channel.loc), -1, 'i')
        b = a.copy()
        main = channel.main >= 0
        other = channel.opposite > 0
        a[main] = inverse[channel.main[main]]
        b[other] = inverse[nx + channel.opposite[other] - 1]
        use = (a == b) & ~np.isin(channel.loc, sites)
        pairs = np.unique(np.column_stack((channel.main[use], channel.opposite[use])), axis=0)
        result = []
        for x, z in pairs:
            x, z = (int(x), int(z))
            bias = residues.get(x, 0) ^ (residues.get(nx + z - 1, 0) if z else 0)
            word = int(self.paths.model.logical[x]) if x >= 0 else 0
            if bias or word:
                result.append((x, z, bias, word))
        return result

    def score(self, raw, sites, seeds, priors):
        self.last_joint_witnesses = []
        sites = tuple(sorted(set(map(int, sites))))
        local, prepared = self.prepare(sites)
        if len(local.proj.free) > 14 and local.factorized is None:
            return ({}, dict(bounded=True, free=len(local.proj.free)))
        if self.seed_generator is not None:
            seeds = self.seed_generator.propose(raw, sites, seeds)
        exteriors, info = self.quotient.exteriors(raw, prepared, 192, seeds, priors)
        if self.seed_generator is not None:
            direct = direct_exteriors(self.quotient, raw, prepared, seeds)
            exteriors += direct
            info.update(erasure_seeds=len(seeds), retained_direct_seeds=len(direct))
        norm = -self.channel.log_quiet[list(sites)].sum()
        grouped = defaultdict(list)
        best = {}
        seen = set()
        anchors = defaultdict(list)

        def enroll(x, z, missing, outside_word):
            key = (tuple(x.tolist()), tuple(z.tolist()))
            if key in seen:
                return
            seen.add(key)
            mass = self.channel.log_mass(x, z, sites)[0]
            if not np.isfinite(mass):
                return
            for local_word, (logp, assignments) in local.evaluate(missing).items():
                word = local_word ^ outside_word
                values = mass + norm + logp
                grouped[word].append(values)
                for j, v in enumerate(values):
                    if (word, j) not in best or v > best[word, j][0]:
                        best[word, j] = (v, x, z, assignments[j])
                    if self.expand_exterior:
                        anchors[word, j].append((float(v), key, missing, outside_word))
        for x, z, missing, outside_word, _ in exteriors:
            enroll(x, z, missing, outside_word)
        before = len(seen)
        if self.expand_exterior:
            events = self.hidden_events(sites)
            for step in range(2):
                seedset = {item[1:] for options in anchors.values() for item in sorted(options, reverse=True)[:2]}
                for (x, z), mask, word in sorted(seedset):
                    for c, g, bias, delta in events:
                        xx = np.setxor1d(np.asarray(x, 'i'), [c]) if c >= 0 else np.asarray(x, 'i')
                        zz = np.setxor1d(np.asarray(z, 'i'), [g]) if g else np.asarray(z, 'i')
                        enroll(xx, zz, mask ^ bias, word ^ delta)
            info.update(free_exterior_event_signatures=len(events), added_exterior_states=len(seen) - before)
        if self.residual_seeds and len(grouped) > 1:
            scores = {word: logsumexp(np.stack(values), axis=0) for word, values in grouped.items()}
            burst = sorted(scores, key=lambda w: -scores[w][1])
            normal = max(scores, key=lambda w: scores[w][0])
            if scores[burst[0]][1] - scores[burst[1]][1] < np.log(50.0) or normal != burst[0]:
                start = len(seen)
                states = {tuple(best[w, j][3].tolist()) for w in burst[:2] for j in range(2)}
                repairs = self.seed_generator.residual_proposals(raw, local, states)
                for x, z, missing, word, _ in direct_exteriors(self.quotient, raw, prepared, repairs):
                    enroll(x, z, missing, word)
                info.update(residual_seeded_pairs=len(repairs), new_residual_exteriors=len(seen) - start)
        result = {}
        for word, terms in grouped.items():
            witnesses = []
            for j in range(2):
                _, x, z, state = best[word, j]
                w, comp = local.correction(state, x, z)
                assert logical(self.paths.model, w) == word
                check = np.asarray(self.paths.model.graph[:, w].sum(axis=1)).ravel().astype('u1') & 1
                cross = np.asarray(self.other.column_graph[:, comp - 1].sum(axis=1)).ravel().astype('u1') & 1
                assert np.array_equal(check, raw[self.paths.circuit.selected]) and np.array_equal(cross, raw[self.other.rows])
                witnesses.append(w)
                self.last_joint_witnesses.append((w, comp))
                propose_pair(raw, w, comp)
            result[word] = (logsumexp(np.stack(terms), axis=0), witnesses)
        return (result, dict(**info, locations=len(sites), unique_exterior_proposals=len(seen), scores={str(k): v[0].tolist() for k, v in result.items()}))


# Measurement history union

class ShotPhysicalFits:

    def __init__(self, base):
        self.base = base
        self.observed = None
        self.histories = {}

    def realize(self, raw, x, z, prefer=None):
        observed = raw.tobytes()
        if self.observed != observed:
            self.observed = observed
            self.histories.clear()
        preferred = None if prefer is None else tuple(sorted(prefer.items()))
        key = (np.asarray(x, '<i4').tobytes(), np.asarray(z, '<i4').tobytes(), preferred)
        history = self.histories.get(key)
        if history is None:
            history = self.base.realize(raw, x, z, prefer=prefer)
            if history is not None:
                self.histories[key] = history
        else:
            pool = current_histories(raw)
            if pool is not None:
                pool.verified(history, x, pool.model.c.effect(x)[1])
        return history

class MeasurementHistoryUnion:

    def __init__(self, model):
        self.model = model
        self.active = copy(model.active)
        self.active.realizer = ShotPhysicalFits(model.active.realizer)
        self.paths = model.paths
        self.c = model.c
        self.erasure = NativeSiteErasure(model.paths, self.active.other, self.active.channel, factorize=True)

    def rebalanced(self, original, sites, limit=18):
        start, end = ([], [])
        generators = []
        for site in sites:
            start.append(len(generators))
            generators.extend(((site, b) for b in (1, 3, 4, 12)[:2 * int(self.c.width[site])]))
            end.append(len(generators))
        loc, branch = np.asarray(generators, 'i').T
        responses = self.paths.full[loc, branch - 1]
        visible = responses >= 0
        checks = self.paths.graph[:, responses[visible]].tocsc()
        touched = np.unique(checks.indices)
        syndrome = np.zeros((len(generators), len(touched)), 'u1')
        syndrome[visible] = checks[touched].T.toarray()
        cols = self.c.table[loc, branch - 1]
        active = cols >= 0
        words = np.zeros(len(cols), 'u8')
        words[active] = self.paths.model.logical[cols[active]]
        group = copy(original)
        attempts = rebalance_grouped(group, sites, self.c.width[sites], generators, list(zip(start, end)), syndrome, words, limit=limit)
        return (group, attempts)

    def score(self, raw, w, k, directions, *, broader=False, scope_recorder=None, enhanced_search=True, guard_readouts=False):
        active = self.active
        incoming = self.c.effect(w)[1]
        alternate = incoming ^ 1 << k
        words = (incoming, alternate)
        signals = [(k, -1.0, 0.0, -1)]
        beginning = best_readouts(active.base.geometry, w, alternate)
        proposals = {tuple(beginning), *(tuple(np.setxor1d(w, d)) for d in directions)}
        zseeds = active.other.conditioned_witnesses(raw, [w, beginning])
        weights = [v[1] for v in active.other.priors(raw)]
        seeds = [(np.asarray(x, 'i'), np.asarray(z, 'i')) for x in [tuple(w), *sorted(proposals)] for z in zseeds]
        histories = {}

        def enroll(word, h):
            if h is not None and word in words:
                histories[tuple(sorted(h.items()))] = word
        if broader and (not directions) and enhanced_search:
            if not hasattr(self, 'seed_generator'):
                self.seed_generator = NativeErasureSeeds(self.paths, active.other)
            sites = [self.c.physical(int(x))[0] for x in self.c.readouts[k]]
            exploratory = self.seed_generator.propose(raw, sites, seeds)
            for x, z in exploratory:
                wd = self.c.effect(x)[1]
                if wd in words:
                    enroll(wd, active.realizer.realize(raw, x, z))
                    proposals.add(tuple(x))
            seeds = exploratory
        meter, md = self.model.fast_meter.solver.score(raw, k, [], seeds, weights, supplied_exteriors_only=False)
        for word, (_, x) in meter.items():
            if word in words:
                proposals.add(tuple(x))
        erasures = []
        for d in directions[:1]:
            sites = [self.c.physical(int(v))[0] for v in d]
            classes, detail = self.erasure.score(raw, sites, seeds, weights)
            erasures.append({int(word): list(map(float, mass)) for word, (mass, _) in classes.items()})
            for x, z in self.erasure.last_joint_witnesses:
                word = self.c.effect(x)[1]
                if word in words:
                    enroll(word, active.realizer.realize(raw, x, z))
                    proposals.add(tuple(x))
        for x in sorted(proposals):
            x = np.asarray(x, 'i')
            if self.c.effect(x)[1] not in words:
                continue
            for word, h1, h2 in active.histories(raw, w, x, signals, words):
                enroll(word, h1)
                enroll(word ^ incoming ^ alternate, h2)
        info = dict(region=k, candidates=words, histories=len(histories), meter_ordinary=md['ordinary'] if 'ordinary' in md else {}, path_erasures=erasures, scopes=[])
        if set(histories.values()) != set(words):
            return (None, dict(info, reason='missing complete physical history'))
        base, baseword = min(histories.items(), key=lambda v: (len(v[0]), v[0]))
        retained = set((l for h in histories for l, b in h))
        retained.update((self.c.physical(int(x))[0] for x in self.c.readouts[k]))
        for d in directions:
            retained.update((self.c.physical(int(v))[0] for v in d))
        occupied = set()
        full_gates = set()
        for h in histories:
            for loc, b in h:
                col = int(self.c.table[loc, b - 1])
                if col >= 0 and (not self.c.meter[col]):
                    occupied.add(col)
                full = int(self.paths.full[loc, b - 1])
                if self.c.width[loc] == 2 and full >= 0 and (col < 0 or not self.c.meter[col]):
                    full_gates.add(full)
        pathcols = {int(v) for d in directions for v in d if not self.c.meter[v]}

        def aliases(cols):
            return set(map(int, np.flatnonzero(np.isin(self.c.table, list(cols)).any(axis=1)))) if cols else set()
        scopes = [('all-active-readouts-and-paths', retained), ('native-locations-of-path-gates', retained | aliases(pathcols)), ('native-locations-of-occupied-gates', retained | aliases(occupied | pathcols))]
        if broader:
            full_aliases = set(map(int, np.flatnonzero(np.isin(self.paths.full, list(full_gates)).any(axis=1))))
            broad = scopes[-1][1] | full_aliases
            contested = set((int(v) for v in np.setxor1d(w, beginning) if self.c.meter[v]))
            for d in directions:
                contested.update((int(v) for v in d if self.c.meter[v]))
            locations = np.asarray([self.c.physical(v)[:2] for v in sorted(contested)], 'i').reshape(-1, 2)
            signature = self.paths.full[locations[:, 0], locations[:, 1] - 1]
            literal_aliases = set(map(int, np.flatnonzero(np.isin(self.paths.full, signature[signature >= 0]).any(axis=1))))
            scopes.append(('also-complete-gate-aliases', broad))
            if guard_readouts:
                from scipy.special import logsumexp
                extra = np.asarray(sorted(literal_aliases - broad), 'i')
                if len(extra):
                    table = self.paths.full[extra]
                    cols = np.unique(table[table >= 0])
                    gains = self.paths.graph[:, cols].T @ ((2.0 * raw - 1.0) * self.paths.reliability)
                    priorities = []
                    for loc, marks in zip(extra, table):
                        ids = marks[:4 ** int(self.c.width[loc]) - 1]
                        valid = ids >= 0
                        values = np.zeros(len(ids))
                        values[valid] = gains[np.searchsorted(cols, ids[valid])]
                        priorities.append(logsumexp(values) - np.log(len(ids)))
                    ranked = extra[np.argsort(-np.asarray(priorities), kind='stable')]
                    for name, addition in [('detector-priority', ranked[:16]), ('circuit-order', extra[:16]), ('extended-circuit-order', extra[:40])]:
                        scopes.append(('graduated-' + name, broad | set(map(int, addition))))
            scopes.extend([('also-complete-aliases-of-disputed-readouts', broad | literal_aliases), ('also-selected-aliases-of-disputed-readouts', broad | aliases(contested))])
        if scope_recorder:
            scope_recorder(words, dict(base), baseword, scopes)
        last = None
        fits = [(w, dict(h)) for h, w in histories.items()]
        for label, sites in scopes:
            if sites == last:
                continue
            last = sites
            ordered = sorted(sites)
            partition = active.partition(tuple(ordered))
            document = dict(name=label, sites=len(sites))
            if broader and partition.solver is None:
                partition, attempts = self.rebalanced(partition, ordered, 20)
                document['basis_trials'] = [dict(width=t['widest_binary_elimination_table'], feasible=t['feasible']) for t in attempts]
            document['available'] = partition.solver is not None
            info['scopes'].append(document)
            if partition.solver is None or len(partition.solver.logical) > 6:
                continue
            posterior = partition.run(dict(base), baseword)
            if any((word not in posterior for word in words)):
                raise ValueError('A native partition lost a verified full-word history')
            order = ordered_partition(posterior)
            best = order[0]
            document.update(winner=best, probability=float(posterior[best]['conditional_probability']), alternative_log_odds=float(posterior[alternate]['log_joint_probability'] - posterior[incoming]['log_joint_probability']))
            fits.extend(((word, f['minimum_history']) for word, f in posterior.items()))
        proposal, decision = cheapest_literal(self.paths, raw, fits)
        return (proposal, dict(info, particular_comparison=decision))



class ArchivedDirectionRefit:

    def __init__(self, paths, other, channel):
        self.paths = paths
        self.other = other
        self.channel = channel
        self.quotient = QuotientPathReview(paths, other)

    def score(self, raw, branches, witness):
        branches = tuple((tuple(map(int, row)) for row in branches))
        sites = tuple((row[0] for row in branches))
        if len(set(sites)) != len(sites):
            raise ValueError('The nominated direction repeats a native site')
        zseeds = self.other.witnesses(raw)
        prior = self.other.priors(raw)[0][1]
        candidates, details = self.quotient.decode(raw, branches, beam=256, exterior_seeds=[(witness, np.asarray(z, 'i')) for z in zseeds], conditional_priors=(prior,))
        sites = tuple(sorted(sites))
        rates = np.asarray([0.12, 0.28, 0.42])
        measured = self.paths.circuit
        native = np.asarray(branches, 'i')
        locations = native[:, 0]
        marks = native[:, 1]
        full_columns = self.paths.full[locations, marks - 1]
        dimension = np.power(4, self.paths.circuit.width[locations].astype('i')) - 1
        multiplicities = np.sum(self.paths.full[locations] == full_columns[:, None], axis=1)
        local_weights = np.log(0.001 * multiplicities / dimension) - self.channel.log_quiet[locations]
        opposite_groups = self.other.full_group[full_columns]

        def xor_groups(values):
            ids, n = np.unique(values, return_counts=True)
            return ids[(ids > 0) & (n & 1 != 0)]

        @lru_cache(maxsize=None)
        def log_background(x, z):
            return self.channel.log_mass(np.asarray(x, 'i'), np.asarray(z, 'i'), sites)[0]
        scores = {}
        ordinary = {}
        supports = {}
        strongest = {}
        seen = set()
        for word, _, support, x, z, mask in candidates:
            xk, zk = (tuple(x.tolist()), tuple(z.tolist()))
            key = (xk, zk, mask)
            if key in seen:
                continue
            seen.add(key)
            count = mask.bit_count()
            outer = log_background(xk, zk)
            if not np.isfinite(outer):
                continue
            local = logsumexp(count * np.log(rates) + (len(sites) - count) * np.log1p(-rates)) - np.log(len(rates))
            score = outer + local
            scores[word] = float(np.logaddexp(scores.get(word, -np.inf), score))
            active = list(indices(mask))
            nominal = outer + float(local_weights[active].sum())
            ordinary[word] = float(np.logaddexp(ordinary.get(word, -np.inf), nominal))
            if score <= strongest.get(word, -np.inf):
                continue
            zz = np.setxor1d(z, xor_groups(opposite_groups[active]))
            complement = np.asarray(self.other.column_graph[:, zz - 1].sum(axis=1)).ravel().astype('u1') & 1
            protected, w = measured.effect(support)
            if w != word or protected != np.packbits(raw[measured.selected], bitorder='little').tobytes() or (not np.array_equal(complement, raw[self.other.rows])):
                raise ValueError('The physical direction refit disagrees with a measured detector or the proposed word')
            strongest[word] = score
            propose_pair(raw, support, zz)
            supports[word] = support
        ranking = sorted(scores, key=lambda w: (-scores[w], w))
        incoming = measured.effect(witness)[1]
        incoming_exteriors = {tuple(z) for z in zseeds}
        original = logsumexp([self.channel.log_mass(witness, np.asarray(z, 'i'))[0] for z in incoming_exteriors]) if incoming_exteriors else -np.inf
        if np.isfinite(original):
            ordinary[incoming] = max(ordinary.get(incoming, -np.inf), float(original))
        native_rank = sorted(ordinary, key=lambda w: (-ordinary[w], w))
        native_gap = ordinary[native_rank[0]] - ordinary[native_rank[1]] if len(native_rank) > 1 else None
        confirmed = bool(ranking and native_rank and (ranking[0] == native_rank[0]) and (ranking[0] == incoming or (native_gap is not None and native_gap >= np.log(10.0))))
        details.update(classes=scores, distinct_histories=len(seen), highest=ranking[:2], ordinary=ordinary, ordinary_margin=native_gap, ordinary_corroborated=confirmed)
        if ranking:
            details['margin'] = scores[ranking[0]] - scores[ranking[1]] if len(ranking) > 1 else None
        return (None if not ranking else supports[ranking[0]], details)


# Alias path refit

class AliasPathRefit:

    def __init__(self, paths, other, channel, bank):
        self.paths = paths
        self.other = other
        self.solver = NativeSiteErasure(paths, other, channel, expand_exterior=True, turbo_seeds=True, residual_seeds=True, factorize=True)
        with np.load(bank) as z:
            p = z['offsets']
            native = z['physical'][:, 0]
            self.sites = [tuple(sorted(set(map(int, native[a:b])))) for a, b in zip(p[:-1], p[1:])]

    def score(self, raw, witness, prior_witness, ids):
        inputs = {tuple(witness)}
        if prior_witness is not None:
            inputs.add(tuple(prior_witness))
        priors = self.other.priors(raw)
        seeds = [(np.asarray(x, 'i'), np.asarray(z, 'i')) for x in inputs for z in self.other.witnesses(raw)]
        ordinary = {}
        burst = {}
        mode = {}
        info = []
        tax = np.log(1e-06 / len(self.sites))
        scopes = [self.sites[i] for i in ids]
        for sites in dict.fromkeys(scopes):
            scores, detail = self.solver.score(raw, sites, seeds, [priors[0][1]])
            info.append(dict(sites=len(sites), **detail))
            for word, (probs, wins) in scores.items():
                normal, cluster = (probs[0], probs[1] + tax)
                ordinary[word] = max(ordinary.get(word, -np.inf), normal)
                burst[word] = np.logaddexp(burst.get(word, -np.inf), cluster)
                for value, support in zip((normal, cluster), wins):
                    if word not in mode or value > mode[word][0]:
                        mode[word] = (value, support)
        combined = {w: float(np.logaddexp(p, burst[w])) for w, p in ordinary.items()}
        rank = sorted(combined, key=lambda w: (-combined[w], w))
        margin = combined[rank[0]] - combined[rank[1]] if len(rank) > 1 else None
        return (mode[rank[0]][1] if rank else None, dict(ordinary=ordinary, burst=burst, combined=combined, margin=margin, paths=info))


# Impl joint

@lru_cache(None)
def native():
    directory = tempfile.TemporaryDirectory()
    target = Path(directory.name) / 'serial.so'
    subprocess.run(['c++', '-O3', '-std=c++17', '-fPIC', '-shared', str(kernel_path('impl_serial.cpp')), '-o', str(target)], check=True)
    dll = ctypes.CDLL(str(target))
    dll.workspace = directory
    I, P = (ctypes.c_int, ctypes.c_void_p)
    dll.serial_bp.argtypes = [I, I] + [P] * 7 + [I, I, I, P, P]
    dll.osd.argtypes = [I, I] + [P] * 6 + [I, P]
    return dll

class Serial:

    def __init__(self, h):
        self.h = h.tocsr()
        self.shape = h.shape
        self.table = np.rint(65536 * -np.log(np.tanh(np.maximum(np.arange(4097) / 128, 1e-06) / 2))).astype('i')
        raw = np.arange(4096, dtype=np.uint32) + (127 << 7) << 16
        x = (raw + 32768).view('f').astype(float) / 65536
        self.inv = np.rint(np.minimum(32, -np.log(np.tanh(x / 2))) * 128).astype('i2')
        self.dll = native()

    def run(self, s, weight, seed, it=25, sp=12, damp=1):
        h = self.h
        n = h.shape[1]
        order = (np.random.default_rng(seed).permutation(len(s)) if seed else np.arange(len(s))).astype('i')
        soft = np.empty(n, 'f')
        hard = np.empty(n, 'u1')
        args = (h.indptr, h.indices, s, np.ascontiguousarray(weight, 'f'), order, self.table, self.inv)
        result = self.dll.serial_bp(*self.shape, *(a.ctypes.data for a in args), it, sp, damp, soft.ctypes.data, hard.ctypes.data)
        return (result, soft, hard)


# Gate direction refit

class GateDirectionRefit:

    def __init__(self, active, directions):
        self.active = active
        self.c = active.c
        self.directions = tuple((np.asarray(v, 'i') for v in directions))

    def nominate(self, witness):
        near = []
        for i, cols in enumerate(self.directions):
            overlap = np.count_nonzero(np.isin(cols, witness))
            if abs(len(cols) - 2 * overlap) <= 1:
                near.append((i, int(overlap)))
        return near

    def compare(self, raw, witness, signals, direction):
        active = self.active
        c = self.c
        cols = self.directions[direction]
        alternate = np.setxor1d(witness, cols)
        words = tuple((c.effect(v)[1] for v in (witness, alternate)))
        if words[0] == words[1]:
            raise ValueError('A gate competitor does not change any observable')
        pairs = active.histories(raw, witness, alternate, signals, words)
        if not pairs:
            return (None, dict(reason='no realized competitors'))
        hs = {}
        for w, a, b in pairs:
            for h, k in ((a, w), (b, w ^ words[0] ^ words[1])):
                hs[tuple(sorted(h.items()))] = (k, h)
        word, base = min(hs.values(), key=lambda a: (len(a[1]), tuple(sorted(a[1].items()))))
        active_sites = set().union(*(h.keys() for _, h in hs.values()))
        equivalent = set(map(int, np.flatnonzero(np.isin(c.table, cols).any(axis=1))))
        meters = {c.physical(int(x))[0] for k in {v[0] for v in signals} for x in c.readouts[k]}
        core = active_sites | equivalent
        fits = list(hs.values())
        entries = []
        for scope in (core, core | meters):
            if entries and len(scope) == entries[0]['sites']:
                continue
            p = active.partition(tuple(sorted(scope)))
            entry = dict(sites=len(scope), available=p.solver is not None)
            entries.append(entry)
            if p.solver is None or len(p.solver.logical) > 6:
                continue
            probs = p.run(base, word)
            if any((w not in probs for w in words)):
                return (None, dict(fits=entries))
            order = ordered_partition(probs)
            best = order[0]
            entry.update(winner=best, probability=probs[best]['conditional_probability'])
            fits.extend(((w, f['minimum_history']) for w, f in probs.items()))
        chosen, decision = cheapest_literal(active.paths, raw, fits)
        return (chosen, dict(direction=direction, words=words, fits=entries, histories=len(hs), **decision))


# Short logical review

class ShortLogicalReview:

    def __init__(self, base, paths, bank, readout_substitutions=False, physical_sites=False):
        self.base = base
        self.paths = paths
        self.quotient = QuotientPathReview(paths, base.measurements)
        self.scores = PhysicalPathFamilies(paths, base.checker.physical)
        with np.load(bank) as z:
            offsets = z['offsets']
            native = z['physical']
            self.region = z['region']
        self.rows = [tuple((tuple(map(int, row)) for row in native[a:b])) for a, b in zip(offsets[:-1], offsets[1:])]
        self.columns = [np.asarray([r[2] for r in path], 'i') for path in self.rows]
        self.substitutions = None
        self.native_sites = None
        if physical_sites:
            self.native_sites = NativeSiteErasure(paths, base.measurements, base.channel, expand_exterior=True, turbo_seeds=True)
        if readout_substitutions:
            self.substitutions = NativeReadoutSubstitutions(paths, self.scores)

    def nominate(self, raw, witness, regions):
        weights = self.base.geometry.weights
        used = np.zeros(len(weights), '?')
        used[witness] = True
        ranked = []
        for j, k in enumerate(self.region):
            if int(k) not in regions:
                continue
            cols = self.columns[j]
            native = self.rows[j]
            overlap = used[cols]
            cost = float(weights[cols] @ (1.0 - 2.0 * overlap))
            approx = self.scores._fast_variant(raw, tuple(cols.tolist()), native)
            if not approx:
                continue
            gain = approx[0][0]
            ranked.append((gain, cost, int(overlap.sum()), j))
        top = sorted(ranked, key=lambda r: (-r[0], r[1], r[3]))[:5]
        near = sorted((r for r in ranked if r[1] < 20.0), key=lambda r: (r[1], -r[0], r[3]))[:3]
        return list(dict.fromkeys(top + near))

    @lru_cache(maxsize=16384)
    def native_mass(self, x, z):
        return self.base.channel.log_mass(x, z)[0]

    def review(self, raw, witness, previous=None, signals=None):
        upstream = self.base.review(raw, witness, previous, signals)
        return self.review_after(raw, witness, previous, signals, upstream)

    def review_after(self, raw, witness, previous, signals, upstream, *, substitute_readouts=True, fit_sites=True):
        current, ok, report = upstream
        if not signals:
            return (current, ok, report)
        regions = {s[0] for s in signals}
        nominees = self.nominate(raw, witness, regions)
        if not any((g >= 20.0 or cost <= 12.0 or (overlap >= 5 and g >= np.log(1000.0)) for g, cost, overlap, j in nominees)):
            return (current, ok, report)
        opposite = self.base.measurements
        prior = opposite.priors(raw)[0][1]
        companion = opposite.witnesses(raw)
        seeds = [(np.asarray(x, 'i'), np.asarray(z, 'i')) for x in sorted({tuple(sorted(map(int, v))) for v in (current, witness, previous) if v is not None}) for z in companion]
        pool = {}
        witnesses = {}

        def add(x, z):
            key = (tuple(sorted(map(int, x))), tuple(sorted(map(int, z))))
            if key in pool:
                return
            mass = self.native_mass(*key)
            if not np.isfinite(mass):
                return
            x = np.asarray(key[0], 'i')
            word = logical(self.base.geometry, x)
            pool[key] = (word, mass)
            if word not in witnesses or mass > witnesses[word][0]:
                witnesses[word] = (mass, x)
        for x, z in seeds:
            add(x, z)
        reports = []
        jobs = []
        for gain, cost, hits, j in nominees:
            if gain < 12.0 and cost > 20.0:
                continue
            native = self.rows[j]
            jobs.append((gain, cost, hits, j, native))
            if self.substitutions is not None and substitute_readouts and (hits >= 4):
                for v, variant in self.substitutions.variants(raw, native):
                    if v >= gain - 3.0:
                        jobs.append((v, cost, hits, j, variant))
        if self.native_sites is not None and fit_sites:
            site_witnesses = {}
            best_score = {}
            ordinary = {}
            clusters = {}
            proof = []
            penalty = np.log(1e-06 / len(self.rows))
            for gain, cost, hits, j, native in jobs:
                values, info = self.native_sites.score(raw, [l for l, b, c in native], seeds, [prior])
                proof.append(dict(direction=j, gain=gain, sites=len(native), **info))
                for word, (mass, inputs) in values.items():
                    ordinary[word] = max(ordinary.get(word, -np.inf), mass[0])
                    clusters[word] = np.logaddexp(clusters.get(word, -np.inf), mass[1] + penalty)
                    for weight, proposal in zip([mass[0], mass[1] + penalty], inputs):
                        if weight > best_score.get(word, -np.inf):
                            best_score[word] = weight
                            site_witnesses[word] = proposal
            scores = {k: float(np.logaddexp(v, clusters[k])) for k, v in ordinary.items()}
            if len(scores) > 1:
                rank = sorted(scores, key=lambda k: (-scores[k], k))
                gap = scores[rank[0]] - scores[rank[1]]
                report['short_site_models'] = dict(ordinary=ordinary, cluster=clusters, paths=proof, combined=scores, margin=gap)
                return (site_witnesses[rank[0]], bool(gap >= np.log(3.0)), report)
        for gain, cost, hits, j, native in jobs:
            cols = np.asarray([s[2] for s in native], 'i')
            g = opposite.full_group[[self.paths.full[l, b - 1] for l, b, c in native]]
            choices, details = self.quotient.decode(raw, native, beam=192, exterior_seeds=seeds, conditional_priors=(prior,))
            for word, _, w, x, z, mask in choices:
                active = list(indices(mask))
                groups, n = np.unique(g[active], return_counts=True)
                add(w, np.setxor1d(z, groups[(groups > 0) & (n & 1 != 0)]))
            reports.append(dict(direction=j, sites=len(native), raw_gain=gain, compact_cost=cost, overlap=hits, **details))
        sums = defaultdict(list)
        for word, mass in pool.values():
            sums[word].append(mass)
        scores = {word: float(logsumexp(parts)) for word, parts in sums.items()}
        report['short_native'] = dict(directions=reports, words=scores, distinct_joint_decompositions=len(pool))
        if len(scores) < 2:
            return (current, ok, report)
        order = sorted(scores, key=lambda k: (-scores[k], k))
        margin = scores[order[0]] - scores[order[1]]
        report['short_native']['margin'] = margin
        return (witnesses[order[0]][1], bool(margin >= np.log(3.0)), report)


# Balanced native partition

def balance(states, sites, silent):
    support = [{} for _ in states]
    inverted = defaultdict(set)
    degree = [0] * len(sites)
    for l, s in enumerate(sites):
        shift, mask = (s['start'], s['mask'])
        for j, state in enumerate(states):
            v = state >> shift & mask
            if v:
                support[j][l] = v
                degree[l] += 1
                inverted[l, v].add(j)
    initial = max(degree, default=0)
    edits = 0
    for _ in range(24):
        progress = 0
        order = sorted(range(len(states)), key=lambda i: (-sum((degree[l] for l in support[i])), i))
        for target in order:
            old = support[target]
            sources = set().union(*(inverted[l, c] for l, c in old.items())) if old else set()
            best = (0, 0, -1)
            for j in sources:
                if j >= silent or j == target:
                    continue
                rem = [l for l, c in support[j].items() if old.get(l) == c]
                add = [l for l in support[j] if l not in old]
                change = sum((degree[l] + 1 for l in add)) - sum((degree[l] for l in rem))
                move = (change, len(add) - len(rem), j)
                if move[:2] < (0, 0) and (best[2] < 0 or move < best):
                    best = move
            j = best[2]
            if j < 0:
                continue
            for l, c in support[j].items():
                before = old.get(l, 0)
                after = before ^ c
                if before:
                    inverted[l, before].remove(target)
                if after:
                    old[l] = after
                    inverted[l, after].add(target)
                    if not before:
                        degree[l] += 1
                else:
                    old.pop(l)
                    degree[l] -= 1
            states[target] ^= states[j]
            edits += 1
            progress += 1
        if not progress:
            break
    return (states, dict(initial_maximum_site_variables=initial, balanced_maximum_site_variables=max(degree, default=0), row_operations=edits))

def elimination(scopes, variables, silent, limit):
    adj = [set() for _ in range(variables)]
    for sc in scopes:
        for x in sc:
            adj[x].update(sc)
    for i in range(variables):
        adj[i].discard(i)
    heap = [(len(adj[i]), i) for i in range(silent)]
    heapq.heapify(heap)
    seen = set()
    order = []
    width = max(map(len, scopes), default=0)
    while heap:
        n, i = heapq.heappop(heap)
        if i in seen or n != len(adj[i]):
            continue
        width = max(width, n + 1)
        if width > limit:
            break
        seen.add(i)
        order.append(i)
        nb = adj[i]
        for j in nb:
            adj[j].update(nb)
            adj[j].discard(j)
            adj[j].remove(i)
            if j < silent:
                heapq.heappush(heap, (len(adj[j]), j))
    return (width, order)

class SparsePartition(Partition):

    def __init__(self, locs, widths, gens, ranges, dd, ww, limit=18):
        self.locs = list(locs)
        bits = dd.shape[1]
        raw = integer_rows(dd)
        source = []
        self.sites = []
        for l, n, (a, b) in zip(locs, widths, ranges):
            start = len(source)
            effects = {0: 0}
            codes = {0: 0}
            for j in range(a, b):
                val = raw[j] | int(ww[j]) << bits
                mark = gens[j][1]
                effects.update({k ^ mark: v ^ val for k, v in list(effects.items())})
                if val not in codes:
                    bit = 1 << len(source) - start
                    source.append(j)
                    codes.update({v ^ val: c | bit for v, c in list(codes.items())})
            code = {k: codes[v] for k, v in effects.items()}
            reps = {}
            for b, c in sorted(code.items()):
                reps.setdefault(c, b)
            count = 4 ** int(n)
            d = count // len(codes)
            assert set(code) == set(range(count))
            self.sites.append(dict(loc=l, arity=int(n), start=start, mask=len(codes) - 1, code=code, representative=reps, identity_probability=0.999 + (d - 1) * 0.001 / (count - 1), active_probability=d * 0.001 / (count - 1)))
        pivots = {}
        null = []
        for i, j in enumerate(source):
            d, st, w = (raw[j], 1 << i, int(ww[j]))
            while d:
                k = d.bit_length() - 1
                if k not in pivots:
                    pivots[k] = (d, st, w)
                    break
                x, y, z = pivots[k]
                d ^= x
                st ^= y
                w ^= z
            if not d:
                null.append((st, w))
        logic = {}
        silent = []
        for st, w in sorted(null, key=lambda v: v[0].bit_count()):
            while w:
                k = w.bit_length() - 1
                if k not in logic:
                    logic[k] = (st, w)
                    break
                u, v = logic[k]
                st ^= u
                w ^= v
            if not w:
                silent.append(st)
        self.nsilent = len(silent)
        self.logical = [w for s, w in logic.values()]
        states, self.balance = balance([*silent, *[s for s, w in logic.values()]], self.sites, self.nsilent)
        self.free = len(states)
        self.rank = len(pivots)
        self.effective_columns = len(source)
        self.raw_columns = len(gens)
        for s in self.sites:
            parts = [st >> s['start'] & s['mask'] for st in states]
            s.update(parts=parts, ids=tuple((i for i, v in enumerate(parts) if v)))
        self.width, self.order = elimination([s['ids'] for s in self.sites], self.free, self.nsilent, limit)
        self.ready = self.width <= limit and len(self.order) == self.nsilent and (len(self.logical) <= 6)
        if not self.ready:
            return
        for s in self.sites:
            ids = s['ids']
            table = np.zeros((2,) * len(ids), 'u1')
            for i in ids:
                table ^= align(np.array([0, s['parts'][i]], 'u1'), (i,), ids)
            s['variation'] = table

def rebalance_grouped(group, sites, widths, gens, ranges, dd, ww, limit=18, max_orders=3):
    byloc = dict(zip(sites, range(len(sites))))
    ids = [byloc[l] for l in group.representatives]
    rng = np.random.default_rng(812056)
    trial_orders = [ids, ids[::-1], list(rng.permutation(ids))]
    history = []
    for t, order in enumerate(trial_orders[:max_orders]):
        xx = []
        slices = []
        for u in order:
            a, b = ranges[u]
            start = len(xx)
            xx.extend(range(a, b))
            slices.append((start, len(xx)))
        s = SparsePartition([sites[u] for u in order], [widths[u] for u in order], [gens[j] for j in xx], slices, dd[xx], ww[xx], limit)
        history.append(dict(order=t, **s.stats(), **s.balance, feasible=s.ready))
        if s.ready:
            for r in s.sites:
                if r['loc'] in group.multis:
                    r['identity_probability'], r['active_probability'] = group.multis[r['loc']]
            group.solver = s
            group.order_name = f'exact-balanced-nullspace-{t}'
            return history
    group.solver = None
    return history


# Complementary bp

class ComplementaryBP:

    def __init__(self, circuit, full_dir, base_probabilities=None):
        with np.load(full_dir / 'sparse_matrices.npz') as z:
            h = sparse.csc_matrix((z['h_data'], z['h_indices'], z['h_indptr']), shape=z['h_shape'])
            probability = z['probabilities']
        with np.load(full_dir / 'compact_metadata.npz') as z:
            raw = z['branch_to_column']
            loc = z['representative_location']
            branch = z['representative_branch'].astype('i')
            main = circuit.table[loc, branch - 1]
            assert np.array_equal(circuit.table[raw >= 0], main[raw[raw >= 0]])
            assert np.all(circuit.width == z['location_width'])
        self.rows = np.setdiff1d(np.arange(h.shape[0]), circuit.selected)
        other = h[self.rows].tocsc()
        del h
        key_to_group = {b'': 0}
        group = np.empty(other.shape[1], 'i')
        ptr = [0, 0]
        indices = bytearray()
        for i, (lo, hi) in enumerate(zip(other.indptr[:-1], other.indptr[1:])):
            key = other.indices[lo:hi].tobytes()
            g = key_to_group.get(key)
            if g is None:
                g = len(ptr) - 1
                key_to_group[key] = g
                indices.extend(key)
                ptr.append(len(indices) // 4)
            group[i] = g
        opp = -np.expm1(np.bincount(group, weights=np.log1p(-2 * probability))) / 2
        self.prob = opp[1:]
        self.prior = np.log((1 - self.prob) / self.prob)
        ids = np.frombuffer(indices, 'i')
        matrix = sparse.csc_matrix((np.ones(len(ids), 'u1'), ids, np.array(ptr, 'i')), shape=(len(self.rows), len(opp)))[:, 1:]
        self.kernel = Serial(matrix)
        self._witnesses = {}
        self.column_graph = matrix.tocsc()
        self.full_group = group
        self.selected_count = circuit.h.shape[1]
        visible = main >= 0
        self.main = main[visible]
        self.group = group[visible]
        self.fp = probability[visible]
        self.physical_order = np.argsort(self.main, kind='stable')
        self.physical_ptr = np.searchsorted(self.main[self.physical_order], np.arange(self.selected_count + 1))
        quiet_factor = np.bincount(group[~visible], weights=np.log1p(-2 * probability[~visible]), minlength=len(opp))
        self.quiet_parity = np.exp(quiet_factor)[1:]
        self.base_projection = np.bincount(self.main, weights=self.fp, minlength=self.selected_count)
        if base_probabilities is None:
            with np.load(ROOT / 'decoding/X/selected_graph/sparse_matrices.npz') as z:
                base_probabilities = z['probabilities']
        self.base = np.asarray(base_probabilities)

    def priors(self, full_bits):
        return self._priors(np.ascontiguousarray(full_bits[self.rows], dtype='u1').tobytes())

    @lru_cache(maxsize=4)
    def first_posterior(self, observed):
        bits = np.frombuffer(observed, dtype='u1')
        return self.kernel.run(bits, self.prior, 0, it=25, sp=18, damp=1)

    def projected_weights(self, posterior, scale):
        probability = expit(-self.prior + np.clip(scale * (self.prior - posterior), -18, 18))
        factors = np.r_[1.0, probability / self.prob]
        update = np.bincount(self.main, weights=self.fp * factors[self.group], minlength=self.selected_count)
        odds = self.base / (1 - self.base) * update / self.base_projection
        return -np.log(np.clip(odds, 1e-15, 100000.0))

    def screening_prior(self, full_bits):
        observed = np.ascontiguousarray(full_bits[self.rows], dtype='u1').tobytes()
        return self.projected_weights(self.first_posterior(observed)[1], 0.85)

    @lru_cache(maxsize=8)
    def _priors(self, observed):
        obs = np.frombuffer(observed, dtype='u1')
        models = []
        assigned = []
        for seed, it, sp, damping, scale in ((0, 25, 18, 1, 0.85), (521, 38, 24, 2, 0.6), (1902, 40, 16, 1, 0.95)):
            if seed == 0:
                residual, posterior, hard = self.first_posterior(observed)
            else:
                residual, posterior, hard = self.kernel.run(obs, self.prior, seed, it=it, sp=sp, damp=damping)
            if residual:
                h = self.column_graph
                order = np.argsort(np.abs(posterior), kind='stable').astype('i')
                corrected = np.empty_like(hard)
                args = (h.indptr, h.indices, obs, order, hard, np.ascontiguousarray(self.prior, 'f'))
                ok = self.kernel.dll.osd(*h.shape, *(v.ctypes.data for v in args), 240, corrected.ctypes.data)
                if ok:
                    hard = corrected
            if np.array_equal(self.column_graph @ hard & 1, obs):
                assigned.append(tuple(np.flatnonzero(hard) + 1))
            models.append((residual, self.projected_weights(posterior, scale)))
        self._witnesses[observed] = tuple(dict.fromkeys(assigned))
        if len(self._witnesses) > 16:
            self._witnesses.pop(next(iter(self._witnesses)))
        return models

    def witnesses(self, full_bits):
        key = np.ascontiguousarray(full_bits[self.rows], 'u1').tobytes()
        if key not in self._witnesses:
            self._priors.cache_clear()
            self._priors(key)
        return self._witnesses[key]

    def conditioned_witnesses(self, full_bits, supports):
        obs = np.ascontiguousarray(full_bits[self.rows], dtype='u1')
        result = set(self.witnesses(full_bits))
        for word in sorted({tuple(sorted(map(int, w))) for w in supports}):
            phi = self.quiet_parity.copy()
            for column in word:
                a, b = self.physical_ptr[column:column + 2]
                ix = self.physical_order[a:b]
                groups, inv = np.unique(self.group[ix], return_inverse=True)
                weights = np.bincount(inv, weights=self.fp[ix]) / self.fp[ix].sum()
                seen = groups > 0
                phi[groups[seen] - 1] *= 1 - 2 * weights[seen]
            p = np.clip((1 - phi) / 2, 1e-10, 1 - 1e-10)
            inferred = np.log((1 - p) / p)
            for strength, seed in ((1.0, 0), (0.7, 521)):
                weights = strength * inferred + (1 - strength) * self.prior
                residual, post, hard = self.kernel.run(obs, weights, seed, it=30, sp=19, damp=2)
                if residual:
                    h = self.column_graph
                    order = np.argsort(np.abs(post), kind='stable').astype('i')
                    correction = np.empty_like(hard)
                    bufs = (h.indptr, h.indices, obs, order, hard, np.ascontiguousarray(weights, 'f'))
                    valid = self.kernel.dll.osd(*h.shape, *(a.ctypes.data for a in bufs), 192, correction.ctypes.data)
                    if valid:
                        hard = correction
                if np.array_equal(self.column_graph @ hard & 1, obs):
                    result.add(tuple(np.flatnonzero(hard) + 1))
        return sorted(result)


# Regional readout guard

class MeasuredPathActivity:

    def __init__(self, data, circuit=None):
        self.region = data['region']
        self.by_region = [np.flatnonzero(self.region == k) for k in range(9)]
        ptr, columns = (data['path_ptr'], data['path_columns'])
        self.directions = [columns[a:b] for a, b in zip(ptr[:-1], ptr[1:])]
        self.matrix = sparse.csr_matrix((data['weights'], data['indices'], data['indptr']), shape=(len(self.region), int(data['detectors'])))
        self.offset = data['offset']
        self.circuit = circuit
        if circuit is not None:
            self.meters = [d[circuit.home[d] == k] for k, d in zip(self.region, self.directions, strict=True)]

    def scores(self, raw):
        return self.matrix @ raw.astype('f', copy=False) - self.offset

    def costly_regions(self, raw, counts, tier, geometry, witness):
        """Nominate locally expensive supports with corroborating full-detector activity."""
        minimum = 5 if tier >= 4 else 8
        if not tier or not np.any(counts >= minimum):
            return []
        if not hasattr(self, 'window_cost'):
            weights = geometry.weights.astype('d')
            p = 1.0 / (1.0 + np.exp(weights))
            self.window_cost = np.zeros((len(weights), len(geometry.windows)), 'd')
            self.window_limit = np.empty(len(geometry.windows))
            self.retain_limit = np.empty(len(geometry.windows))
            for k, (columns, _, _) in enumerate(geometry.windows):
                w = weights[columns]
                local = p[columns]
                self.window_cost[columns, k] = w
                mean = local @ w
                sd = np.sqrt(local * (1.0 - local) @ (w * w))
                self.window_limit[k] = mean + 4.0 * sd
                self.retain_limit[k] = mean + 3.5 * sd
        costs = np.sum(self.window_cost[witness], axis=0)
        possible = np.flatnonzero((counts >= minimum) & (costs >= self.retain_limit))
        if not len(possible):
            return []
        scores = self.scores(raw)
        regions = []
        complement = None
        for k in possible:
            ids = self.by_region[k]
            if tier >= 4 and counts[k] >= 7 and (costs[k] >= self.window_limit[k]) and (np.count_nonzero(scores[ids] >= 3.0) >= 3):
                regions.append(int(k))
                continue
            active = ids[scores[ids] >= 4.0]
            if not len(active):
                continue
            if complement is None:
                complement = self.complementary_scores(raw, geometry)
            if np.any(complement[active] >= 4.0):
                regions.append(int(k))
        return regions

    def complementary_scores(self, raw, geometry):
        if not hasattr(self, 'complementary_matrix'):
            with np.load(geometry.full_graph_directory / 'sparse_matrices.npz') as z:
                h = sparse.csc_matrix((z['h_data'], z['h_indices'], z['h_indptr']), shape=z['h_shape'])
                probability = -0.5 * np.expm1(h @ np.log1p(-2.0 * z['probabilities']))
            self.complementary_rows = np.setdiff1d(np.arange(len(probability)), self.circuit.selected)
            self.complementary_matrix = self.matrix[:, self.complementary_rows].tocsr()
            self.complementary_mean = self.complementary_matrix @ probability[self.complementary_rows]
        return np.sqrt(2.0) * (self.complementary_matrix @ raw[self.complementary_rows] - self.complementary_mean)

    @staticmethod
    @lru_cache(maxsize=2048)
    def required_hits(population, draws, path_readouts, paths_in_region):
        denominator = comb(population, draws)
        total = 0
        for h in range(min(draws, path_readouts), -1, -1):
            outside = draws - h
            if outside <= population - path_readouts:
                total += comb(path_readouts, h) * comb(population - path_readouts, outside)
            if 100 * paths_in_region * total > denominator:
                return h + 1
        return 0

    def nominations(self, raw, counts, tier, pure, w):
        if self.circuit is None:
            raise ValueError('Readout concentration requires the native circuit geometry')
        if tier < 4 or max(counts) < 7:
            return []
        scores = self.scores(raw)
        gaps = pure.gaps(w) if max(counts) >= 12 else None
        regions = []
        for k in np.flatnonzero(counts >= 7):
            ids = self.by_region[k]
            ordered = ids[scores[ids] >= 5.0]
            best = None
            for j in ordered[np.argsort(-scores[ordered], kind='stable')]:
                minimum = self.required_hits(len(self.circuit.readouts[k]), int(counts[k]), len(self.meters[j]), len(ids))
                if len(np.intersect1d(w, self.meters[j], assume_unique=True)) >= minimum:
                    best = int(j)
                    break
            meter = gaps is not None and counts[k] >= 12 and (gaps[k] <= 3 * np.log(0.999 * 15 / 0.001))
            if best is not None or meter:
                regions.append((int(k), best))
        return regions

class RegionalReadoutGuard:

    def __init__(self, model, activity):
        self.model = model
        self.activity = activity
        self.active = model.active
        self.c = model.c
        self.erasure = NativeSiteErasure(model.paths, self.active.other, self.active.channel, factorize=True)

    def compare_path(self, raw, w, k, direction):
        original = self.c.effect(w)[1]
        alternative = original ^ 1 << k
        alternate = best_readouts(self.active.base.geometry, w, alternative)
        signals = [(k, -1.0, 0.0, -1)]
        decision, detail = self.active.active_word(raw, w, alternate, signals, k)
        if decision is not None:
            return (decision, dict(method='active-native-sites', margin=detail['margin']))
        probabilities = detail.get('probabilities', {})
        if not probabilities:
            return (None, dict(method='bounded-active-fit'))
        winner = max(probabilities, key=probabilities.get)
        if probabilities[winner] < 0.95 or winner not in (original, alternative):
            return (None, dict(method='uncertain-active-fit', probability=probabilities[winner]))
        if winner == original:
            return (w, dict(method='active-retention', probability=probabilities[winner]))
        sites = [self.c.physical(int(i))[0] for i in direction]
        comp = self.active.other.witnesses(raw)
        starts = (w, alternate, np.setxor1d(w, direction))
        seeds = [(x, np.asarray(z, 'i')) for x in starts for z in comp]
        classes, _ = self.erasure.score(raw, sites, seeds, [self.active.other.priors(raw)[0][1]])
        if winner not in classes or original not in classes or len(classes) < 2:
            return (None, dict(method='incomplete-path-fit'))
        rivals = np.max([v[0] for word, v in classes.items() if word != winner], axis=0)
        margins = np.asarray(classes[winner][0]) - rivals
        if np.min(margins) < np.log(3.0):
            return (None, dict(method='conflicting-path-fit', margins=margins.tolist()))
        for x, z in self.erasure.last_joint_witnesses:
            if self.c.effect(x)[1] == winner and self.active.realizer.realize(raw, x, z) is not None:
                return (x, dict(method='corroborated-native-path', probability=probabilities[winner], margins=margins.tolist()))
        return (None, dict(method='no-complete-native-witness'))


# Fast count region batch

@lru_cache(maxsize=1)
def kernel():
    temp = tempfile.TemporaryDirectory()
    src = kernel_path('fast_count_region_kernel.cpp')
    serial = kernel_path('impl_serial.cpp')
    lib = Path(temp.name) / 'count_region.so'
    subprocess.run(['c++', '-std=c++17', '-O3', '-shared', '-fPIC', str(src), str(serial), '-o', str(lib)], check=True)
    mod = ctypes.CDLL(str(lib))
    mod.temp = temp
    ptr = ctypes.c_void_p
    integer = ctypes.c_int
    mod.count_create.argtypes = [integer, integer] + [ptr] * 18
    mod.count_create.restype = ptr
    mod.count_free.argtypes = [ptr]
    mod.count_free.restype = None
    mod.count_batch.argtypes = [ptr, integer, ptr, ptr, integer, integer, ctypes.c_float, integer, integer, integer, integer, integer, ptr, integer, ptr, ptr, ptr, integer]
    mod.count_batch.restype = integer
    return mod

@lru_cache(maxsize=4)
def permutation_table(seed, limit):
    if not seed:
        return np.empty(0, 'i')
    return np.concatenate([np.random.default_rng(seed).permutation(m) for m in range(1, limit + 1)]).astype('i')

class CompiledCountRegion:

    def __init__(self, geometry):
        self.geometry = geometry
        self.handles = {}
        self.buffers = {}

    @cached_property
    def tables(self):
        coords = np.arange(4097) / 128
        lut = np.rint(65536 * -np.log(np.tanh(np.maximum(coords, 1e-06) / 2))).astype('i')
        raw = np.arange(4096, dtype=np.uint32) + (127 << 7) << 16
        value = (raw + 32768).view('f').astype(float) / 65536
        inverse = np.rint(np.minimum(32, -np.log(np.tanh(value / 2))) * 128).astype('i2')
        return (lut, inverse)

    def prepare(self, k):
        if k in self.handles:
            return self.handles[k]
        g = self.geometry
        cols, h, checks = g.windows[k]
        old = h.tocsr()
        used = np.flatnonzero(np.diff(old.indptr))
        csr = old[used]
        csc = csr.tocsc()
        lookup = np.full(len(g.weights), -1, 'i')
        lookup[cols] = np.arange(len(cols), dtype='i')
        members = np.full(len(cols), -1, 'i')
        p = [0]
        localcols = []
        base = []
        ends = np.r_[g.starts[1:], len(g.variables)]
        for j in range(30):
            i = 30 * k + j
            global_ids = g.variables[g.starts[i]:ends[i]]
            indices = lookup[global_ids]
            if np.any(indices < 0):
                raise ValueError('Readout group crosses a circuit region')
            members[indices] = j
            localcols.extend(indices)
            p.append(len(localcols))
            base.append(g.weights[global_ids].sum(dtype=float))
        logical = (g.logical[cols] >> np.uint64(k) & 1).astype('u1')
        signed = g.weights[cols] + csc.T @ checks[used]
        arrays = [(cols, 'i'), (lookup, 'i'), (csc.indptr, 'i'), (csc.indices, 'i'), (csr.indptr, 'i'), (csr.indices, 'i'), (members, 'i'), (p, 'i'), (localcols, 'i'), (g.transitions[k], 'i'), (self.tables[0], 'i'), (self.tables[1], 'i2'), (g.weights[cols], 'f'), (signed, 'f'), (2.0 * checks[used], 'd'), (base, 'd'), (g.meter[cols], 'u1'), (logical, 'u1')]
        buf = [np.ascontiguousarray(v, t) for v, t in arrays]
        self.buffers[k] = buf
        self.handles[k] = kernel().count_create(len(cols), len(used), *(v.ctypes.data for v in buf))
        return self.handles[k]

    def batch(self, k, ptr, columns, width=192, extra_meters=-1, factor=1.5, schedule=(521, 24, 12, 2), extras=240):
        ptr = np.ascontiguousarray(ptr, 'i')
        columns = np.ascontiguousarray(columns, 'i')
        if not 0 <= k < len(self.geometry.windows) or ptr.ndim != 1 or (not len(ptr)) or (ptr[0] != 0) or (ptr[-1] != len(columns)) or np.any(np.diff(ptr) < 0) or np.any((columns < 0) | (columns >= len(self.geometry.weights))) or (not 1 <= width <= len(self.geometry.windows[k][0])) or (extra_meters < -1):
            raise ValueError('Invalid compact regional support batch')
        seed, steps, split, damp = schedule
        if not 1 <= steps <= 256 or not 0 <= split <= steps or (not 1 <= damp <= 7) or (extras < 0):
            raise ValueError('Invalid regional BP schedule')
        n = len(ptr) - 1
        table = permutation_table(seed, 1536)
        handle = self.prepare(k)
        gaps = np.empty(n, 'd')
        optr = np.empty(n + 1, 'i')
        cap = len(columns) + n * (width + int(self.buffers[k][16].sum()))
        output = np.empty(cap, 'i')
        code = kernel().count_batch(handle, n, ptr.ctypes.data, columns.ctypes.data, width, extra_meters, factor, steps, split, damp, extras, seed, table.ctypes.data, 1536, gaps.ctypes.data, optr.ctypes.data, output.ctypes.data, cap)
        if code:
            raise ValueError(f'Invalid regional correction from the native solver ({code})')
        return (gaps, optr, output[:int(optr[-1])])

    def one(self, witness, k, **opts):
        x = np.asarray(witness, 'i')
        gaps, ptr, local = self.batch(int(k), [0, len(x)], x, **opts)
        if not np.isfinite(gaps[0]):
            return (np.inf, None)
        member = self.buffers[int(k)][1]
        return (float(gaps[0]), np.union1d(x[member[x] < 0], local))

    def close(self):
        for h in self.handles.values():
            kernel().count_free(h)
        self.handles.clear()
        self.buffers.clear()


# Physical witness assignment

class PhysicalWitnessAssignment:

    def __init__(self, paths, other, channel):
        self.paths = paths
        self.other = other
        self.channel = channel
        locations, branches = np.where(paths.full >= 0)
        if not np.array_equal(locations, channel.loc):
            raise ValueError('Inconsistent physical-event ordering')
        self.marks = branches.astype('u1') + 1

    def realize(self, raw, x, z, prefer=None):
        x = np.asarray(x, 'i')
        z = np.asarray(z, 'i')
        channel = self.channel
        primary = channel.take(channel.by_main, channel.main_ptr, x)
        grp = channel.opposite[primary]
        primary = primary[(grp == 0) | np.isin(grp, z)]
        ids = np.r_[primary, channel.take(channel.by_other, channel.other_ptr, z)]
        if not len(ids):
            if len(x) or len(z) or np.any(raw):
                return None
            pool = current_histories(raw)
            if pool is not None:
                pool.verified({}, x, 0)
            return {}
        chosen = {}
        for i in ids:
            k = (int(channel.loc[i]), int(channel.main[i]), int(channel.opposite[i]))
            b = int(self.marks[i])
            if k not in chosen or (prefer is not None and prefer.get(k[0]) == b):
                chosen[k] = b
        items = sorted(chosen)
        loc, main, opposite = np.asarray(items, 'i').T
        marks = np.array([chosen[k] for k in items], 'i')
        n = len(items)
        at = np.arange(n)
        has_x = main >= 0
        has_z = opposite > 0
        sites, site, repeats = np.unique(loc, return_inverse=True, return_counts=True)
        row_x = np.searchsorted(x, main[has_x])
        row_z = len(x) + np.searchsorted(z, opposite[has_z])
        multiple = repeats[site] > 1
        unique, group = np.unique(site[multiple], return_inverse=True)
        rows = np.r_[row_x, row_z, len(x) + len(z) + group]
        cols = np.r_[at[has_x], at[has_z], at[multiple]]
        matrix = sparse.coo_matrix((np.ones(len(rows)), (rows, cols)), shape=(len(x) + len(z) + len(unique), n)).tocsc()
        lower = np.r_[np.ones(len(x) + len(z)), np.zeros(len(unique))]
        width = self.paths.circuit.width[loc].astype(int)
        one, two = clause_prices(len(sites))
        costs = np.where(width == 1, one, two).astype('d')
        if prefer is not None:
            costs -= np.array([prefer.get(int(l)) == int(b) for l, b in zip(loc, marks)]) / (2.0 * (len(sites) + 1))
        fit = milp(costs, integrality=np.ones(n, 'u1'), bounds=Bounds(0, 1), constraints=LinearConstraint(matrix, lower, np.ones(len(lower))), options={'time_limit': 2.0, 'mip_rel_gap': 0.0})
        if fit.x is None:
            return None
        used = fit.x > 0.5
        if np.any(np.abs(fit.x - used) > 1e-05) or np.any(matrix @ used < lower) or np.any(matrix @ used > 1):
            return None
        ll, bb = (loc[used], marks[used])
        if len(np.unique(ll)) != len(ll):
            raise ValueError('Two incompatible faults at one native site')
        full = self.paths.full[ll, bb - 1]
        detector = np.asarray(self.paths.graph[:, full].sum(axis=1)).ravel().astype('u1') & 1
        physical_word = self.paths.circuit.effect(self.paths.circuit.table[ll, bb - 1][self.paths.circuit.table[ll, bb - 1] >= 0])[1]
        if not np.array_equal(detector, raw) or physical_word != self.paths.circuit.effect(x)[1]:
            raise ValueError('A fitted literal history fails the measured record or complete observable word')
        history = dict(zip(map(int, ll), map(int, bb)))
        pool = current_histories(raw)
        if pool is not None:
            pool.verified(history, x, physical_word)
        return history


# Paired sector review

def paired_sector_review_compare(ref, model, channel, full, witness, previous, signals, conditioned=False, protected=None):
    regional = ref.geometry
    pool, targets = ref.candidates(witness, previous, signals)
    weights = [regional.weights, *[a[1] for a in ref.measurements.priors(full)]]
    if protected is not None:
        raw = protected.proposals(witness, previous, sorted({s[0] for s in signals}), targets, [weights[0], weights[1]])
        pool = list({tuple(w[~regional.meter[w].astype(bool)]): w for w in [*pool, *raw]}.values())
        targets = sorted(set(targets) | {logical(regional, w) for w in raw})
    complementary = ref.measurements.witnesses(full)
    supports = {tuple(witness)} | ({tuple(previous)} if previous is not None else set())
    for weight in weights:
        view = copy(regional)
        view.weights = weight
        for p in pool:
            for label in targets:
                if logical(view, p) ^ label < 512:
                    supports.add(tuple(best_readouts(view, p, label)))
    if conditioned:
        groups = defaultdict(list)
        for cols in supports:
            w = np.asarray(cols, 'i')
            groups[logical(regional, w)].append(w)
        anchors = [min(options, key=lambda v: (weight[v].sum(), tuple(v))) for options in groups.values() for weight in weights]
        complementary = ref.measurements.conditioned_witnesses(full, anchors)
    result = defaultdict(list)
    for c in sorted(supports):
        x = np.asarray(c, 'i')
        mask = logical(regional, x)
        for z in complementary:
            score, size = channel.log_mass(x, z)
            if np.isfinite(score):
                result[mask].append((score, x, size))
    if len(result) < 2:
        return (None, dict(scored_words=len(result)))
    mass = {k: float(logsumexp([v[0] for v in rows])) for k, rows in result.items()}
    ranked = sorted(mass, key=lambda k: -mass[k])
    best = max(result[ranked[0]], key=lambda v: v[0])
    return (best[1], dict(mass={str(k): v for k, v in mass.items()}, margin=mass[ranked[0]] - mass[ranked[1]], maximum_component=max((item[2] for rows in result.values() for item in rows)), input_data_states=len(pool), candidate_supports=len(supports), companion_states=len(complementary), compatible_histories_decompositions=sum(map(len, result.values()))))


# Paired native faults

class PairedNativeFaults:

    def __init__(self, selected, full_meta, opposite_groups, p=0.001):
        with np.load(full_meta) as z:
            all_columns = z['branch_to_column']
            assert np.array_equal(z['location_width'], selected.width)
        number = 4 ** selected.width.astype('i') - 1
        valid = np.arange(15) < number[:, None]
        quiet = 1.0 - p + ((all_columns < 0) & valid).sum(axis=1) * p / number
        self.log_quiet = np.log(quiet)
        self.weight = p / number / quiet
        loc, branch = np.where(all_columns >= 0)
        self.loc = loc.astype('i')
        self.main = selected.table[loc, branch]
        self.opposite = opposite_groups[all_columns[loc, branch]]
        if np.any((self.main < 0) & (self.opposite == 0)):
            raise ValueError('A visible full column disappeared from both sector decompositions')
        self.by_main, self.main_ptr = self.index(self.main, self.main >= 0, selected.h.shape[1])
        self.by_other, self.other_ptr = self.index(self.opposite, self.main < 0, max(opposite_groups) + 1)

    @staticmethod
    def index(keys, allowed, n):
        indices = np.flatnonzero(allowed).astype('i')
        indices = indices[np.argsort(keys[indices], kind='stable')]
        ptr = np.searchsorted(keys[indices], np.arange(n + 1)).astype('i')
        return (indices, ptr)

    @staticmethod
    def take(indices, ptr, keys):
        return np.concatenate([indices[ptr[c]:ptr[c + 1]] for c in keys]) if len(keys) else np.empty(0, 'i')

    def log_mass(self, protected, opposite, excluded_sites=()):
        x = np.ascontiguousarray(np.sort(protected), 'i')
        z = np.ascontiguousarray(np.sort(opposite), 'i')
        skip = np.ascontiguousarray(np.sort(excluded_sites), 'i')
        if len(x) and (x[0] < 0 or x[-1] + 1 >= len(self.main_ptr) or np.any(x[1:] == x[:-1])) or (len(z) and (z[0] <= 0 or z[-1] + 1 >= len(self.other_ptr) or np.any(z[1:] == z[:-1]))):
            raise ValueError('Invalid physical decomposition')
        maximum = ctypes.c_int()
        arrays = (self.main_ptr, self.by_main, self.other_ptr, self.by_other, self.opposite, self.loc, self.weight)
        result = location_solver().location_log_mass(len(x), x.ctypes.data, len(z), z.ctypes.data, len(skip), skip.ctypes.data, *(a.ctypes.data for a in arrays), ctypes.byref(maximum))
        if np.isnan(result):
            return self.python_mass(x, z, skip)
        return (result, maximum.value)

    def python_mass(self, protected, opposite, excluded_sites=()):
        x = np.sort(np.asarray(protected, 'i'))
        z = np.sort(np.asarray(opposite, 'i'))
        assert len(x) == len(np.unique(x)) and len(z) == len(np.unique(z)) and np.all(z > 0)
        primary = self.take(self.by_main, self.main_ptr, x)
        group = self.opposite[primary]
        secondary = self.take(self.by_other, self.other_ptr, z)
        eligible = primary[(group == 0) | np.isin(group, z)]
        idx = np.r_[eligible, secondary]
        if len(excluded_sites):
            idx = idx[~np.isin(self.loc[idx], excluded_sites)]
        nx = len(x)
        n = nx + len(z)
        locations = defaultdict(lambda: defaultdict(int))
        for loc, c, g in zip(self.loc[idx], self.main[idx], self.opposite[idx]):
            if c < 0:
                key = (nx + int(np.searchsorted(z, g)),)
            elif not g:
                key = (int(np.searchsorted(x, c)),)
            else:
                key = (int(np.searchsorted(x, c)), nx + int(np.searchsorted(z, g)))
            locations[int(loc)][key] += 1
        parent = list(range(n))

        def rep(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        sites = []
        for loc, events in locations.items():
            seen = {t for event in events for t in event}
            a = next(iter(seen))
            for b in seen:
                parent[rep(b)] = rep(a)
            sites.append((a, loc, events))
        components = defaultdict(list)
        for j in range(n):
            components[rep(j)].append(j)
        per = defaultdict(list)
        for root, loc, events in sites:
            per[rep(root)].append((loc, events))
        answer = 0.0
        maxsize = 0
        for k, tokens in components.items():
            if k not in per:
                return (-np.inf, 0)
            ids = {v: i for i, v in enumerate(tokens)}
            maxsize = max(maxsize, len(ids))
            single = defaultdict(float)
            shared = []
            for loc, events in per[k]:
                choices = [(sum((1 << ids[t] for t in term)), self.weight[loc] * mult) for term, mult in events.items()]
                if len(choices) == 1:
                    mask, odds = choices[0]
                    single[mask] += odds
                else:
                    shared.append(choices)
            factors = shared + [[item] for item in single.items()]
            factors = tuple(sorted((tuple(sorted(f)) for f in factors)))
            probability = component_sum(len(tokens), factors)
            if probability <= 0:
                return (-np.inf, maxsize)
            answer += np.log(probability)
        return (float(answer), maxsize)

@lru_cache(maxsize=1)
def location_solver():
    directory = tempfile.TemporaryDirectory()
    dst = Path(directory.name) / 'native_location.so'
    subprocess.run(['c++', '-O3', '-std=c++17', '-shared', '-fPIC', str(kernel_path('native_location_mass.cpp')), '-o', str(dst)], check=True)
    lib = ctypes.CDLL(str(dst))
    lib.directory = directory
    I, P = (ctypes.c_int, ctypes.c_void_p)
    lib.location_log_mass.argtypes = [I, P, I, P, I, P] + [P] * 8
    lib.location_log_mass.restype = ctypes.c_double
    return lib

@lru_cache(maxsize=1)
def native_pair_solver():
    here = Path(__file__).resolve().parent
    temp = tempfile.TemporaryDirectory()
    target = Path(temp.name) / 'solver.so'
    subprocess.run(['c++', '-std=c++17', '-O3', '-fPIC', '-shared', str(kernel_path('native_paired.cpp')), '-o', str(target)], check=True)
    lib = ctypes.CDLL(str(target))
    lib.workspace = temp
    lib.native_pair_sum.argtypes = [ctypes.c_int, ctypes.c_int] + [ctypes.c_void_p] * 3
    lib.native_pair_sum.restype = ctypes.c_double
    return lib

@lru_cache(maxsize=32768)
def component_sum(n, factors):
    if n == 1:
        return sum((v for options in factors for _, v in options))
    if n > 15:
        return eliminate_sites(n, factors)
    offsets = np.r_[0, np.cumsum(list(map(len, factors)))].astype('i')
    terms = [t for group in factors for t in group]
    masks = np.asarray([m for m, _ in terms], 'u4')
    weight = np.asarray([w for _, w in terms], 'd')
    return native_pair_solver().native_pair_sum(n, len(factors), offsets.ctypes.data, masks.ctypes.data, weight.ctypes.data)

def eliminate_sites(n, factors):
    parts = []
    for options in factors:
        poly = {0: 1.0}
        for mask, weight in options:
            poly[mask] = poly.get(mask, 0.0) + weight
        parts.append((reduce(or_, poly, 0), poly))
    remaining = (1 << n) - 1
    scalar = 1.0
    while remaining:
        bits = remaining
        best = None
        while bits:
            token = bits & -bits
            bits ^= token
            involved = [j for j, (scope, _) in enumerate(parts) if scope & token]
            if not involved:
                return 0.0
            combined = 0
            for j in involved:
                combined |= parts[j][0]
            choice = (combined.bit_count(), len(involved), token)
            if best is None or choice < best[0]:
                best = (choice, involved, combined)
        (_, _, token), involved, scope = best
        bucket = sorted([parts[j][1] for j in involved], key=len)
        used = set(involved)
        parts = [item for j, item in enumerate(parts) if j not in used]
        work = {0: 1.0}
        for j, poly in enumerate(bucket):
            result = defaultdict(float)
            last = j == len(bucket) - 1
            for a, u in work.items():
                for b, v in poly.items():
                    if a & b:
                        continue
                    combined = a | b
                    if last and (not combined & token):
                        continue
                    result[combined ^ token if last else combined] += u * v
            if len(result) > 250000:
                raise ValueError('Native-site elimination exceeds the bounded exact workspace')
            work = result
        if not work:
            return 0.0
        remaining ^= token
        if len(work) == 1 and 0 in work:
            scalar *= work[0]
        else:
            parts.append((scope ^ token, work))
    assert not parts
    return scalar


# Global readout recovery

def graph_cost_cutoff(weights):
    """Four marginal standard deviations above the circuit's expected graph cost."""
    weights = np.asarray(weights, dtype='d')
    p = 1.0 / (1.0 + np.exp(weights))
    return float(p @ weights + 4.0 * np.sqrt(p * (1.0 - p) @ (weights * weights)))

def readout_thresholds(weights, readout_home, tail):
    """Calibrate conditional regional counts from the graph, accounting for all nine regions."""
    p = 1.0 / (1.0 + np.exp(weights))
    totals = np.bincount(readout_home[readout_home >= 0], weights=p[readout_home >= 0], minlength=9)
    counts = np.arange(np.count_nonzero(readout_home >= 0) + 1)
    return np.ascontiguousarray([binom.isf(tail / 9, counts, pk / totals.sum()).astype(int) + 1 for pk in totals], dtype='i')

def regional_thresholds(weights, readout_home, cut_home):
    threshold = readout_thresholds(weights, readout_home, 0.01)
    p = 1.0 / (1.0 + np.exp(weights))
    cuts = []
    for k in range(9):
        distribution = np.ones(1)
        for q in p[cut_home == k]:
            distribution = np.convolve(distribution, [1.0 - q, q])
        tail = np.cumsum(distribution[::-1])[::-1]
        cuts.append(int(np.flatnonzero(9 * tail <= 1e-05)[0]))
    return (np.ascontiguousarray(threshold), np.asarray(cuts, 'i'))

class GlobalReadoutRecovery:

    def __init__(self, model):
        self.model = model
        self.weights = model.gate.physical.weights
        self.cutoff = graph_cost_cutoff(self.weights)

    def high_readout(self, columns):
        counts = self.model.c.counts(columns)
        thresholds = self.model.engine.packed.readout_minimum[:, int(counts.sum())]
        return bool(np.any((counts >= 10) & ((counts >= thresholds) | (counts >= 16))))

    def nominated(self, columns):
        packed = self.model.engine.packed
        active = self.model.gate.cut_home[columns]
        cuts = np.bincount(active[active >= 0], minlength=9)
        if np.any(cuts >= packed.cut_minimum):
            return True
        return self.weights[columns].sum() >= self.cutoff and self.high_readout(columns)

    @cached_property
    def gate_prices(self):
        with localcontext() as dc:
            dc.prec = 60
            lower = np.array([0, *[int(Decimal(q).ln() * 1000000) for q in (2997, 14985)]], 'i8')
        return (lower, lower + 1)

    @cached_property
    def bound_geometry(self):
        paths = self.model.paths
        circuit = self.model.c
        other = self.model.physical.other
        width = circuit.width
        floor, _ = self.gate_prices
        unknown = floor[2] + 1
        main = np.full(paths.graph.shape[1], -2, 'i')
        full_price = np.full(len(main), unknown, 'i8')
        x_price = np.full(circuit.h.shape[1] + 1, unknown, 'i8')
        for n in (2, 1):
            sites = width == n
            for mark in range(4 ** n - 1):
                full = paths.full[sites, mark]
                x = circuit.table[sites, mark]
                visible = full >= 0
                if np.any(x[~visible] >= 0):
                    raise ValueError('An unobserved gate changes a selected fault')
                main[full[visible]] = x[visible]
                full_price[full[visible]] = floor[n]
                x_price[x[x >= 0]] = floor[n]
        if np.any(main == -2) or np.any(full_price == unknown) or np.any(x_price[:-1] == unknown):
            raise ValueError('Incomplete physical fault projection')
        seen = paths.full >= 0
        if not np.array_equal(circuit.table[seen], main[paths.full[seen]]):
            raise ValueError('Inconsistent physical channel projection')
        x_price[-1] = 0
        return (main, full_price, x_price, other.column_graph.tocsr())

    def lower_bound(self, raw, incumbent):
        main, full_price, x_price, comp = self.bound_geometry
        other = self.model.physical.other
        base = np.zeros_like(x_price)
        base[incumbent] = x_price[incumbent]
        allowance = np.full(comp.shape[1] + 1, self.gate_prices[0][2], 'i8')
        np.minimum.at(allowance, other.full_group, full_price - base[main])
        if np.any(allowance < 0):
            raise ValueError('Invalid residual physical gate cost')
        free = np.flatnonzero(allowance[1:] == 0)
        cover = np.asarray(comp[:, free].getnnz(axis=1)).ravel()
        fired = np.flatnonzero((raw[other.rows] != 0) & (cover == 0))
        constraints = comp[fired, :].tocsr()
        dual = np.zeros(len(fired), 'i8')
        for order in (np.argsort(np.diff(constraints.indptr), kind='stable'), np.arange(len(fired))):
            left = allowance[1:].copy()
            trial = np.zeros_like(dual)
            for i in order:
                hits = constraints.indices[constraints.indptr[i]:constraints.indptr[i + 1]]
                if len(hits):
                    trial[i] = int(left[hits].min())
                    left[hits] -= trial[i]
            if trial.sum() > dual.sum():
                dual = trial
        if len(fired):
            trans = constraints.T.tocsr()
            used = np.diff(trans.indptr) > 0
            solution = linprog(-np.ones(len(fired)), A_ub=trans[used], b_ub=allowance[1:][used] / 1000000, bounds=(0, None), method='highs-ds', options={'maxiter': 20000})
            if solution.success and np.isfinite(solution.x).all():
                trial = np.maximum(0, np.floor(solution.x * 1000000 - 1e-05)).astype('i8')
                excess = int(np.max(trans @ trial - allowance[1:], initial=0))
                if excess:
                    trial = np.maximum(0, trial - excess)
                if trial.sum() > dual.sum():
                    dual = trial
        spent = np.r_[0, np.asarray(constraints.T @ dual).ravel()]
        if np.any(base[main] + spent[other.full_group] > full_price):
            raise ValueError('Detector charges exceed a physical gate fault price')
        charged = dual > 0
        return dict(bound_micro_nats=int(base.sum() + dual.sum()), selected_base_micro_nats=int(base.sum()), detector_rows=other.rows[fired[charged]].astype(int).tolist(), detector_micro_nats=dual[charged].tolist())

    @cached_property
    def solver(self):
        return Serial(self.model.c.h)

    def projection(self, observed, weights, seed, steps, split, damping):
        h = self.model.c.h
        residual, soft, hard = self.solver.run(observed, weights, seed, it=steps, sp=split, damp=damping)
        if residual or not np.array_equal(h @ hard & 1, observed):
            order = np.argsort(np.abs(soft), kind='stable').astype('i')
            fixed = np.empty(h.shape[1], 'u1')
            args = (h.indptr, h.indices, observed, order, hard, np.ascontiguousarray(weights, 'f'))
            if not self.solver.dll.osd(*h.shape, *(a.ctypes.data for a in args), 240, fixed.ctypes.data):
                return None
            hard = fixed
        if not np.array_equal(h @ hard & 1, observed):
            raise ValueError('Invalid global X correction')
        return np.flatnonzero(hard).astype('i')

    def compare_supports(self, raw, incumbent, proposals):
        pool = current_histories(raw) or ShotHistories(self.model, raw)
        pool.propose(incumbent)
        for columns in proposals:
            pool.propose(columns)
        pool.fit(self.model.physical)
        return pool.choose(incumbent, self)

    def compare_histories(self, raw, incumbent, candidates, votes, audit):
        pool = current_histories(raw) or ShotHistories(self.model, raw)
        for x, word in candidates.values():
            pool.propose(x, word)
        pool.fit(self.model.physical, extra=True)
        x, decision = pool.choose(incumbent, self)
        audit.update(decision)
        if 'word' in decision:
            audit['confirming_schedules'] = len(votes.get(decision['word'], ()))
        return (x, audit)

    def review(self, raw, incumbent):
        c = self.model.c
        other = self.model.physical.other
        observed = np.ascontiguousarray(raw[c.selected], 'u1')
        incumbent = np.sort(np.asarray(incumbent, 'i'))
        retained = int(c.effect(incumbent)[1])
        candidates = {incumbent.tobytes(): (incumbent, retained)}
        votes = {}
        pool = current_histories(raw)
        if pool is not None and (not pool.search_global):
            result, details = self.compare_supports(raw, incumbent, ())
            return (result, dict(method='regional-history-comparison', projection_counts={}, **details))
        schedules = ((0, 32, 16, 1), (521, 40, 22, 2))
        for j, weight in enumerate([self.weights, *[v[1] for v in other.priors(raw)]]):
            for k, schedule in enumerate(schedules):
                x = self.projection(observed, weight, *schedule)
                if x is None:
                    continue
                word = int(c.effect(x)[1])
                candidates[x.tobytes()] = (x, word)
                votes.setdefault(word, set()).add((j, k))
        audit = dict(method='global-readout-recovery', corroborated_alternative_outputs=sum((w != retained and len(s) >= 2 for w, s in votes.items())), projection_counts={str(w): len(s) for w, s in sorted(votes.items())})
        if pool is not None:
            for x, word in candidates.values():
                pool.propose(x, word)
        if not votes and (pool is None or not pool.requires_comparison(incumbent)):
            audit['unresolved'] = 'no independent valid projection found'
            return (incumbent, audit)
        if len(candidates) == 1 and all((word == retained for word in votes)) and (pool is None or not pool.requires_comparison(incumbent)):
            return (incumbent, audit)
        return self.compare_histories(raw, incumbent, candidates, votes, audit)


# Site evidence review

class SiteEvidenceReview:

    def __init__(self, base, paths, expand_exterior=False, turbo_seeds=False, residual_seeds=False):
        self.base = base
        self.paths = paths
        self.solver = NativeSiteErasure(paths, base.measurements, base.channel, expand_exterior, turbo_seeds, residual_seeds)
        self.bank = base.checker.physical
        self.raw = RawRegionScreen(base.circuit, base.checker, base.measurements.base)
        self.incidence = self.bank.incidence.tocsr().multiply(base.circuit.meter).tocsr()
        self.incidence.eliminate_zeros()
        self.incidence.data.fill(1)

    def features(self, raw, w):
        v = np.zeros(len(self.base.geometry.weights), 'u1')
        v[w] = 1
        return (self.raw.scores(raw[self.base.circuit.selected])[0], self.incidence @ v, self.base.circuit.counts(w))

    def signals(self, raw, w, signals):
        gains, hits, counts = self.features(raw, w)
        regions = {v[0] for v in signals}
        for k in range(9):
            if k in regions or counts[k] < 10:
                continue
            loc = np.flatnonzero(self.raw.regions == k)
            if ((gains[loc] >= np.log(1000.0)) & (hits[loc] >= 4)).any():
                signals = [*signals, (k, -1.0, 0.0, -1)]
        return signals

    def review(self, raw, witness, previous=None, signals=None):
        upstream = self.base.review(raw, witness, previous, signals)
        return self.review_after(raw, witness, previous, signals, upstream)

    def review_after(self, raw, witness, previous, signals, upstream):
        best, ok, report = upstream
        if not signals:
            return (best, ok, report)
        self.joint_evidence_seeds = []
        gain, hits, counts = self.features(raw, witness)
        shortlist = []
        for region in sorted({r[0] for r in signals}):
            ids = np.flatnonzero(self.raw.regions == region)
            ranked = sorted(ids, key=lambda j: (-gain[j], -hits[j], j))[:3]
            ranked += sorted(ids, key=lambda j: (-hits[j], -gain[j], j))[:3]
            ranked.extend((s[3] for s in signals if s[0] == region and s[3] >= 0))
            shortlist += list(dict.fromkeys(ranked))
        opposite = self.base.measurements
        companion = opposite.witnesses(raw)
        chosen = sorted({tuple(sorted(map(int, x))) for x in (best, witness, previous) if x is not None})
        seeds = [(np.asarray(x, 'i'), np.asarray(z, 'i')) for x in chosen for z in companion]
        primary = [opposite.priors(raw)[0][1]]
        ordinary = {}
        burst = {}
        answers = {}
        weights = {}
        proof = []
        tax = np.log(1e-06 / len(self.bank.moves))
        for j in shortlist:
            cols = self.bank.moves[j]
            sites = [self.base.circuit.physical(int(c))[0] for c in cols]
            result, details = self.solver.score(raw, sites, seeds, primary)
            self.joint_evidence_seeds.extend(self.solver.last_joint_witnesses)
            proof.append(dict(direction=int(j), gain=float(gain[j]), overlap=int(hits[j]), **details))
            for word, (mass, supports) in result.items():
                ordinary[word] = max(ordinary.get(word, -np.inf), mass[0])
                burst[word] = np.logaddexp(burst.get(word, -np.inf), mass[1] + tax)
                for s, val in zip(supports, [mass[0], mass[1] + tax]):
                    if val > weights.get(word, -np.inf):
                        answers[word] = s
                        weights[word] = val
        mixed = {w: float(np.logaddexp(v, burst[w])) for w, v in ordinary.items()}
        report['site_models'] = dict(paths=proof, ordinary=ordinary, burst=burst, combined=mixed)
        if len(mixed) < 2:
            return (best, ok, report)
        order = sorted(mixed, key=lambda w: (-mixed[w], w))
        margin = mixed[order[0]] - mixed[order[1]]
        report['site_models']['margin'] = margin
        return (answers[order[0]], bool(margin >= np.log(3.0)), report)


# Joint regional review

class JointRegionalReview:

    def __init__(self, geometry, checker, measurements):
        self.geometry = geometry
        self.checker = checker
        self.measurements = measurements

    def candidates(self, witness, previous, signals):
        seeds = {tuple(sorted(map(int, witness))): np.sort(witness)}
        if previous is not None:
            if len(changed_rows(self.geometry, np.setxor1d(previous, witness))):
                raise ValueError('The incoming and outgoing corrections give different detector readings')
            seeds[tuple(sorted(map(int, previous)))] = np.sort(previous)
        bits = {k for k, *_ in signals}
        for seed in list(seeds.values()):
            moves = self.checker.competing_moves(seed, signals) if hasattr(self.checker, 'competing_moves') else {s[3] for s in signals if s[3] >= 0}
            for move in moves:
                opposite = np.setxor1d(self.checker.moves[move], seed)
                seeds.setdefault(tuple(opposite), opposite)
        data = {}
        targets = set()
        flips = [sum((1 << k for k, bit in zip(sorted(bits), flip) if bit)) for flip in product((0, 1), repeat=len(bits))]
        for support in seeds.values():
            sign = logical(self.geometry, support)
            targets.update((sign ^ f for f in flips))
            cols = support[~self.geometry.meter[support].astype(bool)]
            data.setdefault(tuple(cols), support)
        return (list(data.values()), sorted(targets))

    def evaluate(self, pool, targets, weights):
        m = copy(self.geometry)
        m.weights = weights
        masses = {label: [] for label in targets}
        for physical in pool:
            label = logical(m, physical)
            scores = readout_masses(m, physical)
            offset = float(m.weights[physical].sum())
            for dest in targets:
                delta = label ^ dest
                if delta >= 512:
                    continue
                parity = delta >> np.arange(9) & 1
                mass = float(scores[np.arange(9), parity].sum()) - offset
                masses[dest].append(mass)
        values = {dest: float(logsumexp(terms)) for dest, terms in masses.items() if terms}
        ranking = sorted(values, key=lambda v: (-values[v], v))
        winner = ranking[0]
        supports = [best_readouts(m, p, winner) for p in pool if logical(m, p) ^ winner < 512]
        selected = min(supports, key=lambda w: (m.weights[w].sum(), tuple(w)))
        return (selected, values, values[winner] - values[ranking[1]] if len(ranking) > 1 else np.inf)

    def review(self, full, witness, previous=None, signals=None):
        signals = self.checker.inspect(witness) if signals is None else signals
        if not signals:
            return (witness, True, {})
        pool, targets = self.candidates(witness, previous, signals)
        model = self.geometry
        runs = []
        states = self.measurements.priors(full)
        results = []
        for residual, weights in states:
            selected, scores, margin = self.evaluate(pool, targets, weights)
            results.append(selected)
            runs.append(dict(residual=int(residual), word=logical(model, selected), margin=float(margin), scores={str(k): v for k, v in scores.items()}))
        words = {r['word'] for r in runs}
        passed = bool(len(words) == 1 and min((r['margin'] for r in runs)) > np.log(10.0))
        return (results[0], passed, dict(signals=signals, choices=len(pool), labels=len(targets), schedules=runs))


# Physical site elimination

def physical_site_elimination_join(factors):
    axes = tuple(sorted({v for ids, _, _ in factors for v in ids}))
    mass = best = 0.0
    for ids, m, b in factors:
        shape = (m.shape[0], *(2 if v in ids else 1 for v in axes))
        mass = mass + m.reshape(shape)
        best = best + b.reshape(shape)
    return (axes, mass, best)

class LocalElimination:

    def __init__(self, local, maximum_width=16):
        self.local = local
        self.possible = False
        nulls = [local.proj.solve(0, 1 << k) for k in local.proj.free]
        logical = {}
        silent = []
        for state in sorted(nulls, key=lambda a: (a.bit_count(), a)):
            w = self.word(local.local(state))
            while w:
                i = w.bit_length() - 1
                if i not in logical:
                    logical[i] = (state, w)
                    break
                a, b = logical[i]
                state ^= a
                w ^= b
            if not w:
                silent.append(state)
        self.words = [w for _, w in logical.values()]
        self.nsilent = len(silent)
        states = silent + [a for a, _ in logical.values()]
        if len(self.words) > maximum_width:
            return
        pieces = np.stack([local.local(s) for s in states], axis=1) if states else np.empty((len(local.sites), 0), 'u1')
        self.sites = []
        for row in pieces:
            ids = tuple(np.flatnonzero(row).tolist())
            if len(ids) > maximum_width:
                return
            delta = np.zeros((2,) * len(ids), 'u1')
            for axis, i in enumerate(ids):
                dims = [1] * len(ids)
                dims[axis] = 2
                delta ^= np.asarray([0, row[i]], 'u1').reshape(dims)
            self.sites.append((ids, delta, row))
        scopes = [set(a) for a, _, _ in self.sites]
        pending = set(range(self.nsilent))
        self.order = []
        self.width = max((len(s) for s in scopes), default=0)
        while pending:
            neighbors = {j: set().union(*(s for s in scopes if j in s)) for j in pending}
            v = min(pending, key=lambda j: (len(neighbors[j]), j))
            self.width = max(self.width, len(neighbors[v]))
            if self.width > maximum_width:
                return
            self.order.append(v)
            scopes = [s for s in scopes if v not in s] + [neighbors[v] - {v}]
            pending.remove(v)
        self.possible = True

    def word(self, values):
        w = 0
        for j, v in enumerate(values):
            w ^= int(self.local.words[j][v])
        return w

    def evaluate(self, missing):
        ref = self.local.local(self.local.proj.solve(missing))
        base_word = self.word(ref)
        odds = np.stack(self.local.odd)
        factors = []
        for j, (ids, delta, _) in enumerate(self.sites):
            values = (delta != ref[j]) * odds[:, j].reshape((-1,) + (1,) * len(ids))
            factors.append((ids, values, values))
        back = []
        for v in self.order:
            touched = [f for f in factors if v in f[0]]
            factors = [f for f in factors if v not in f[0]]
            ids, m, b = physical_site_elimination_join(touched)
            axis = 1 + ids.index(v)
            remain = tuple((j for j in ids if j != v))
            back.append((v, remain, np.argmax(b, axis=axis)))
            factors.append((remain, np.logaddexp.reduce(m, axis=axis), np.max(b, axis=axis)))
        ids, mass, best = physical_site_elimination_join(factors)
        expected = tuple(range(self.nsilent, self.nsilent + len(self.words)))
        if ids != expected:
            raise ValueError('Uneliminated physical variables do not span the logical sectors')
        result = {}
        for bits in product((0, 1), repeat=len(ids)):
            word = base_word
            for flag, w in zip(bits, self.words):
                if flag:
                    word ^= w
            terms = mass[slice(None), *bits] + self.local.zero
            modes = best[slice(None), *bits] + self.local.zero
            assignments = []
            for rate in (0, 1 + int(np.argmax(modes[1:]))):
                values = dict(zip(ids, bits))
                for v, neighbors, choices in reversed(back):
                    values[v] = int(choices[rate, *(values[j] for j in neighbors)])
                active = ref.copy()
                for j, (indices, _, row) in enumerate(self.sites):
                    for v in indices:
                        if values[v]:
                            active[j] ^= row[v]
                if self.word(active) != word:
                    raise ValueError('Backtracking changed the decoded word')
                assignments.append(active)
            result[word] = (np.array([terms[0], logsumexp(terms[1:]) - np.log(len(terms) - 1)]), assignments)
        return result


# Quick complementary review

class ComplementaryReview:

    def __init__(self, other, geometry, gate, short_bank):
        self.other = other
        self.geometry = geometry
        with np.load(short_bank) as z:
            p = z['offsets']
            v = z['physical'][:, 2]
            short = [v[a:b] for a, b in zip(p[:-1], p[1:])]
            short_regions = z['region'].tolist()
        self.paths = [*gate.moves, *short]
        self.regions = np.r_[gate.region, short_regions]

    def margins(self, raw, witness, regions):
        m = copy(self.geometry)
        selected = np.zeros(len(m.weights), bool)
        selected[witness] = True
        choices = np.flatnonzero(np.isin(self.regions, regions))
        columns = [self.paths[j] for j in choices]
        ptr = np.r_[0, np.cumsum(list(map(len, columns)))]
        cols = np.concatenate(columns)
        signs = 1.0 - 2 * selected[cols]
        readings = []
        paths = []
        remainders = []
        for residual, weights in self.other.priors(raw):
            m.weights = weights
            scores = readout_masses(m, witness)
            readings.append(float(np.min((scores[:, 0] - scores[:, 1])[regions])))
            paths.append(float(np.min(np.add.reduceat(weights[cols] * signs, ptr[:-1]))))
            remainders.append(int(residual))
        return dict(conditional_readout=readings, conditional_direction=paths, residual=remainders)


# Native readout substitutions

class NativeReadoutSubstitutions:

    def __init__(self, paths, scorer):
        self.paths = paths
        self.scorer = scorer
        c = paths.circuit
        self.signatures = compact_signatures(c)
        loc = np.flatnonzero(c.width == 2)
        loc = np.tile(loc, 3)
        branch = np.repeat([3, 12, 15], len(loc) // 3)
        col = c.table[loc, branch - 1]
        visible = col >= 0
        col, ix = np.unique(col[visible], return_index=True)
        self.gate = {int(self.signatures[v]): (int(l), int(b), int(v)) for v, l, b in zip(col, loc[visible][ix], branch[visible][ix])}
        self.readouts = [tuple(map(int, c.physical(int(col)))) for region in c.readouts for col in region]
        self.meter_keys = np.array([self.signatures[t[2]] for t in self.readouts], 'u8')
        self.known_keys = np.array(sorted(self.gate), 'u8')

    @lru_cache(maxsize=2048)
    def alternatives(self, term):
        l, b, col = term
        if self.paths.circuit.meter[col]:
            return ()
        wanted = self.signatures[col] ^ self.meter_keys
        j = np.searchsorted(self.known_keys, wanted)
        take = (j < len(self.known_keys)) & (self.known_keys[np.minimum(j, len(self.known_keys) - 1)] == wanted)

        def det(r):
            p = self.paths.full[r[0], r[1] - 1]
            h = self.paths.graph
            return h.indices[h.indptr[p]:h.indptr[p + 1]]
        result = []
        for i in np.flatnonzero(take):
            g = self.gate[int(wanted[i])]
            m = self.readouts[i]
            if g[0] == m[0] or g[2] == m[2]:
                continue
            if self.paths.model.logical[col] != self.paths.model.logical[g[2]] ^ self.paths.model.logical[m[2]]:
                continue
            if np.array_equal(det(term), np.setxor1d(det(g), det(m))):
                result.append((g, m))
        return tuple(result)

    def variants(self, raw, path):

        def apply(swaps):
            changed = {i for i, g, m in swaps}
            out = tuple([v for i, v in enumerate(path) if i not in changed] + [g for i, g, m in swaps] + [m for i, g, m in swaps])
            if len({v[0] for v in out}) != len(out) or len({v[2] for v in out}) != len(out):
                return None
            fit = self.scorer._fast_variant(raw, tuple((v[2] for v in out)), out)
            return (fit[0][0], out) if fit else None
        singles = []
        found = {}
        for i, row in enumerate(path):
            for g, m in self.alternatives(row):
                change = (i, g, m)
                fit = apply([change])
                if fit:
                    val, branch = fit
                    singles.append((val, change))
                    found[branch] = val
        best = sorted(singles, reverse=True)[:12]
        for (_, a), (_, b) in combinations(best, 2):
            if a[0] == b[0]:
                continue
            fit = apply((a, b))
            if fit:
                val, branch = fit
                found[branch] = val
        return sorted(((float(v), path) for path, v in found.items()), key=lambda a: (-a[0], a[1]))[:2]


# Regional fault guard

class RegionalFaultGuard:

    def __init__(self, physical, model):
        self.physical = physical
        self.model = model
        self.moves = physical.moves
        self.region = np.asarray(physical.region, 'i')
        self.weights = physical.weights
        meter = model.meter.astype(bool)
        data = [d[~meter[d]] for d in self.moves]
        ptr = np.r_[0, np.cumsum([len(d) for d in data])]
        ids = np.concatenate(data)
        self.data = sparse.csr_matrix((self.weights[ids], ids, ptr), shape=physical.incidence.shape)
        self.hit = self.data.copy()
        self.hit.data = np.ones_like(self.hit.data)
        self.sum = np.asarray(self.data.sum(axis=1)).ravel()
        self.data_radius = np.array([2 * sum(np.sort(self.weights[d])[-3:]) for d in data])
        self.readout = []
        self.paired = []
        for region, (cols, _, _) in enumerate(model.windows):
            weights = self.weights[cols[meter[cols]]]
            single = np.sort(weights)[-4:].sum()
            self.readout.append(2.0 * single)
            self.paired.append(2.0 * (single + self.weights[cols[~meter[cols]]].max()))
        self.readout = np.asarray(self.readout)
        self.paired = np.asarray(self.paired)

    def inspect(self, columns, tier=None):
        original = self.physical.inspect(columns)
        w = np.asarray(columns, 'i')
        active = np.asarray(self.hit[:, w].sum(axis=1)).ravel()
        remaining = self.sum - 2 * np.asarray(self.data[:, w].sum(axis=1)).ravel()
        possible = np.flatnonzero((active >= 2) & (remaining <= self.data_radius + 1e-07))
        counts = np.bincount(self.model_home[w] + 1, minlength=10)[1:] if hasattr(self, 'model_home') else np.asarray([np.intersect1d(cols[self.model.meter[cols].astype(bool)], w).size for cols, _, _ in self.model.windows])
        extra = []
        if tier is not None:
            for k in np.flatnonzero((counts >= 16) | (counts >= 12) & (tier in (0, 6))):
                extra.append((int(k), float(12 - counts[k]), 0.0, -1))
        if hasattr(self, 'cut_home'):
            cut_ids = self.cut_home[w]
            hits = np.bincount(cut_ids[cut_ids >= 0], minlength=9)
            for k in np.flatnonzero(hits >= 5):
                extra.append((int(k), float(5 - hits[k]), 0.0, -1))
        if not len(possible) and np.all(counts < 8):
            return original + extra
        gaps = self.model.gaps(w)
        ids = {i for *_, i in original}
        for i in possible:
            k = int(self.region[i])
            if i not in ids and gaps[k] <= self.paired[k]:
                extra.append((k, float(gaps[k]), float(self.paired[k]), int(i)))
        already = {k for k, *_ in original + extra}
        for k in np.flatnonzero((counts >= 8) & (gaps <= self.readout)):
            if k not in already:
                extra.append((int(k), float(gaps[k]), float(self.readout[k]), -1))
        return original + extra

    def competing_moves(self, columns, signals):
        w = np.asarray(columns, 'i')
        region = {s[0] for s in signals}
        chosen = {s[3] for s in signals if s[3] >= 0}
        gap = self.physical.total - 2 * np.asarray(self.physical.incidence[:, w].sum(axis=1)).ravel()
        data = self.sum - 2 * np.asarray(self.data[:, w].sum(axis=1)).ravel()
        for k in region:
            eligible = np.flatnonzero(self.region == k)
            for rank in (gap, data):
                chosen.update(map(int, eligible[np.argsort(rank[eligible], kind='stable')[:8]]))
        return sorted(chosen)


# Particular history

_current = ContextVar('particular_pauli_histories', default=None)

def current_histories(raw=None):
    pool = _current.get()
    if pool is not None and raw is not None and (raw is not pool.raw):
        raise ValueError('A fault history belongs to a different detector record')
    return pool

def propose(columns):
    pool = current_histories()
    if pool is not None and columns is not None:
        pool.propose(columns)

def propose_pair(raw, columns, complement):
    pool = current_histories(raw)
    if pool is not None:
        pool.offer_pair(columns, complement)

def denominator(one, two):
    return 2997 ** int(one) * 14985 ** int(two)

@lru_cache(maxsize=None)
def integer_prices(capacity):
    """An integer objective with exactly the native likelihood ordering for this site bound."""
    left_n, left_d, right_n, right_d = (1, 1, 2, 1)
    ratio = math.log(14985) / math.log(2997)
    while left_d + right_d <= capacity:
        n, d = (left_n + right_n, left_d + right_d)
        if n / d < ratio:
            left_n, left_d = (n, d)
        else:
            right_n, right_d = (n, d)
    if not (2997 ** left_n < 14985 ** left_d and 2997 ** right_n > 14985 ** right_d):
        raise ArithmeticError('Could not certify the integer Pauli cost scale')
    return (left_d + right_d, left_n + right_n)

def clause_prices(n):
    return integer_prices(1 << max(1, int(n)).bit_length())

def ordered_partition(scores):
    return sorted(scores, key=lambda word: (scores[word]['history_denominator'], word))

def cheapest_literal(paths, raw, histories):
    """Compare complete verified candidates across conditional scopes, including tied cosets."""
    local = ShotHistories(SimpleNamespace(c=paths.circuit, paths=paths), raw)
    active = current_histories(raw)
    for word, marks in histories:
        x = local.add_history(marks, word)
        if active is not None:
            active.verified(marks, x, word)
    ranked = sorted(local.best, key=lambda w: (local.best[w][0], w))
    if not ranked:
        return (None, dict(reason='no compatible full history'))
    first = ranked[0]
    minimum = local.best[first][0]
    ties = [w for w in ranked if local.best[w][0] == minimum]
    if len(ties) > 1:
        return (None, dict(tied_outputs=ties, margin=0.0))
    gap = math.log(local.best[ranked[1]][0]) - math.log(minimum) if len(ranked) > 1 else None
    return (local.supports[local.best[first][2]][0], dict(winner=first, margin=gap))

class ShotHistories:

    def __init__(self, model, raw):
        self.model = model
        self.raw = raw
        self.supports = {}
        self.best = {}
        self.fitted = set()
        self.attempts = set()
        self.seeds = {}
        self.conditioned_supports = set()
        self.complementary_witnesses = {}
        self.search_global = True

    @contextmanager
    def collecting(self):
        token = _current.set(self)
        try:
            yield self
        finally:
            _current.reset(token)

    def propose(self, columns, word=None):
        if columns is None:
            return None
        x = np.asarray(columns, '<i4')
        if len(x) > 1 and np.any(x[1:] <= x[:-1]):
            cols, counts = np.unique(x, return_counts=True)
            x = cols[counts & 1 != 0]
        key = x.tobytes()
        if key not in self.supports:
            if word is None:
                word = self.model.c.effect(x)[1]
            self.supports[key] = (x.copy(), int(word))
        elif word is not None and self.supports[key][1] != word:
            raise ValueError('A projected support acquired two logical outcomes')
        return key

    def verified(self, marks, columns, word):
        key = self.propose(columns, word)
        self.fitted.add(key)
        sites = np.fromiter(marks, dtype='i')
        arity = self.model.c.width[sites]
        one, two = (int(np.count_nonzero(arity == 1)), int(np.count_nonzero(arity == 2)))
        if one + two != len(marks):
            raise ValueError('Unexpected arity in a Pauli history')
        price = denominator(one, two)
        previous = self.best.get(word)
        if previous is None or price <= previous[0]:
            ordered = tuple(sorted(((int(s), int(m)) for s, m in marks.items())))
            if previous is None or (price, ordered) < previous[:2]:
                self.best[int(word)] = (price, ordered, key, one, two)

    def add_history(self, marks, expected_word=None):
        paths, c = (self.model.paths, self.model.c)
        sites = np.fromiter(marks, dtype='i')
        branches = np.fromiter(marks.values(), dtype='i')
        if np.any(sites < 0) or np.any(sites >= len(c.width)) or np.any(branches < 1) or np.any(branches >= 1 << 2 * c.width[sites].astype(int)):
            raise ValueError('Out-of-range native Pauli mark')
        full = paths.full[sites, branches - 1]
        synd = np.asarray(paths.graph[:, full[full >= 0]].sum(axis=1)).ravel().astype('u1') & 1
        if not np.array_equal(synd, self.raw):
            raise ValueError('A proposed full history fails the measured detector record')
        ids, counts = np.unique(c.table[sites, branches - 1], return_counts=True)
        x = ids[(ids >= 0) & (counts & 1 != 0)].astype('<i4')
        word = c.effect(x)[1]
        if expected_word is not None and word != expected_word:
            raise ValueError('A proposed full history fails the logical equations')
        self.verified(marks, x, word)
        return x

    def offer_pair(self, x, z):
        key = self.propose(x)
        z = np.asarray(z, '<i4')
        self.seeds.setdefault(key, {})[z.tobytes()] = z

    def requires_comparison(self, incumbent):
        self.propose(incumbent)
        return len(self.supports) > 1 or bool(self.best)

    def fit(self, physical, extra=False):
        pending = list(self.supports.items()) if extra else [(k, v) for k, v in self.supports.items() if k not in self.fitted]
        named = [(key, self.supports[key]) for key in self.seeds if key in self.fitted and (not extra)]
        if not pending and (not named):
            return
        common = {}
        if pending:
            unseen = [k for k in self.supports if k not in self.conditioned_supports]
            if unseen:
                for z in physical.other.conditioned_witnesses(self.raw, [self.supports[k][0] for k in unseen]):
                    self.complementary_witnesses[tuple(z)] = np.asarray(z, '<i4')
                self.conditioned_supports.update(unseen)
            common = {z.tobytes(): z for _, z in sorted(self.complementary_witnesses.items())}
        for key, (x, word) in pending + named:
            options = common | self.seeds.get(key, {}) if extra or key not in self.fitted else self.seeds[key]
            for zkey, z in options.items():
                identity = (key, zkey)
                if identity in self.attempts:
                    continue
                self.attempts.add(identity)
                marks = physical.realizer.realize(self.raw, x, z)
                if marks is not None:
                    self.verified(marks, x, word)

    def choose(self, incumbent, recovery=None):
        self.propose(incumbent)
        recovery = self.model.global_readout if recovery is None else recovery
        upper = recovery.gate_prices[1]
        histories = {}
        for w, (_, marks, key, one, two) in sorted(self.best.items()):
            histories[str(w)] = dict(one_qubit_faults=one, two_qubit_faults=two, native_cost_nats=one * math.log(2997) + two * math.log(14985), proposed_native_upper_micro_nats=int(one * upper[1] + two * upper[2]), native_marks=[list(p) for p in marks], support_sha256=hashlib.sha256(key).hexdigest())
        audit = dict(comparison='particular-full-record-pauli-histories', competing_histories=histories, proposed_supports=len(self.supports), realized_supports=len(self.fitted))
        if not self.best:
            return (incumbent, dict(audit, unresolved='no compatible full physical history found'))
        minimum = min((item[0] for item in self.best.values()))
        winners = sorted((w for w, v in self.best.items() if v[0] == minimum))
        if len(winners) != 1:
            tied = self.supports[self.best[winners[0]][2]][0]
            return (tied, dict(audit, unresolved='equal physical likelihood for different logical outcomes', tied_outputs=winners))
        winner = winners[0]
        best = histories[str(winner)]
        for key, (x, word) in self.supports.items():
            if key in self.fitted:
                continue
            bound = recovery.lower_bound(self.raw, x)
            audit.setdefault('unrealized_support_bounds', []).append(dict(word=word, support_sha256=hashlib.sha256(key).hexdigest(), **bound))
            if best['proposed_native_upper_micro_nats'] >= bound['bound_micro_nats']:
                return (self.supports[self.best[winner][2]][0], dict(audit, unresolved='a competing projection lacks a comparable physical history'))
        return (self.supports[self.best[winner][2]][0], dict(audit, **best, word=winner))


# Shared physical exterior

class SharedPhysicalExterior:

    def __init__(self, physical):
        self.physical = physical
        self.signals = physical.signals
        self.site = physical.site
        self.paths = physical.site.paths
        self.c = self.paths.circuit
        self.other = physical.base.measurements
        self.channel = physical.base.channel
        self.realizer = PhysicalWitnessAssignment(self.paths, self.other, self.channel)

    def alternatives(self, raw, words):
        inputs = {w: {} for w in words}
        for x, z in self.site.joint_evidence_seeds:
            word = logical(self.paths.model, x)
            if word in inputs:
                key = (tuple(x.tolist()), tuple(z.tolist()))
                if key not in inputs[word]:
                    inputs[word][key] = self.channel.log_mass(x, z)[0]
        by_word = {}
        for w, group in inputs.items():
            trials = []
            for (x, z), mass in sorted(group.items(), key=lambda p: (-p[1], p[0]))[:3]:
                if not np.isfinite(mass):
                    continue
                x = np.array(x, 'i')
                z = np.array(z, 'i')
                h = self.realizer.realize(raw, x, z)
                if h is not None:
                    trials.append((x, z, h))
            if not trials:
                return []
            by_word[w] = trials
        pairs = []
        for i in (0, 1):
            for x, z, base in by_word[words[i]]:
                for xx, zz, h in by_word[words[1 - i]]:
                    aligned = self.realizer.realize(raw, xx, zz, prefer=base)
                    if aligned is not None:
                        pairs.append((base, aligned))
        return pairs

    def review(self, raw, witness, previous=None, signals=None):
        best, ok, report = self.physical.review(raw, witness, previous, signals)
        propose(best)
        if ok or 'site_models' not in report:
            return (best, ok, report)
        scores = report.get('whole_meter', {}).get('combined_with_site_models', report['site_models']['combined'])
        words = sorted(scores, key=lambda w: (-scores[w], w))[:2]
        if len(words) != 2:
            return (best, ok, report)
        delta = words[0] ^ words[1]
        if delta >= 512 or delta.bit_count() != 1:
            return (best, ok, report)
        region = delta.bit_length() - 1
        pairs = self.alternatives(raw, words)
        if not pairs:
            return (best, ok, report)
        meters = {self.c.physical(int(col))[0] for col in self.c.readouts[region]}

        def changed(h, q):
            return {l for l in h.keys() | q.keys() if h.get(l) != q.get(l)}
        pairs.sort(key=lambda pair: (len(changed(*pair) - meters), sum(map(len, pair)), tuple(sorted(pair[0].items()))))
        base, rival = pairs[0]
        sites = set(meters) | changed(base, rival)
        clouds = {}
        for path in report['site_models']['paths']:
            j = path['direction']
            if self.site.bank.region[j] == region:
                physical = frozenset((self.c.physical(int(col))[0] for col in self.site.bank.moves[j]))
                sites.update(physical)
                for cloud in (physical, physical & meters):
                    if cloud:
                        clouds[cloud] = clouds.get(cloud, 0.0) + 0.5
        sites = tuple(sorted(sites))
        local = LocalPaulis(self.paths, self.other, sites)
        proj = PathProjection(self.paths.graph[:, local.generators], self.paths.reliability)
        local.bind(proj, factorize=True)
        info = dict(sites=len(sites), regional_readouts=len(meters), free=len(proj.free), inferred_history_pairs=len(pairs))
        report['shared_physical_exterior'] = info
        if len(proj.free) > 14 and local.factorized is None:
            info['bounded'] = True
            return (best, ok, report)
        if local.factorized is not None:
            info['elimination_width'] = local.factorized.width
        scope = set(sites)
        options = {}
        for a, b in pairs:
            for h in (a, b):
                outside = tuple(sorted(((l, v) for l, v in h.items() if l not in scope)))
                options.setdefault(outside, h)
        totals = defaultdict(list)
        representatives = {}
        seen = {}
        entries = []
        for outside, h in sorted(options.items()):
            known = tuple(sorted(((l, v) for l, v in h.items() if l in scope)))
            loc = np.asarray([l for l, v in known], 'i')
            marks = np.asarray([v for l, v in known], 'i')
            full = self.paths.full[loc, marks - 1]
            visible = full[full >= 0]
            y = np.asarray(self.paths.graph[:, visible].sum(axis=1)).ravel().astype('u1') & 1
            missing = sum((1 << int(i) for i in np.flatnonzero(y[proj.independent])))
            loc = np.asarray([l for l, v in outside], 'i')
            marks = np.asarray([v for l, v in outside], 'i')
            out_x = parity(self.c.table[loc, marks - 1])
            outer = self.paths.full[loc, marks - 1]
            outer = outer[outer >= 0]
            out_z = parity(self.other.full_group[outer])
            out_z = out_z[out_z > 0]
            outward = logical(self.paths.model, out_x)
            decomposition = (tuple(out_x.tolist()), tuple(out_z.tolist()))
            if decomposition in seen:
                if seen[decomposition] != missing:
                    raise ValueError('One exterior produces two local residuals')
                continue
            seen[decomposition] = missing
            log_outer = self.channel.log_mass(out_x, out_z, sites)[0]
            if not np.isfinite(log_outer):
                continue
            entries.append((missing, out_x, out_z, outward, log_outer))
        levels = [(frozenset(), np.log1p(-1e-06))]
        levels.extend(((cloud, np.log(1e-06 * n / len(self.site.bank.moves))) for cloud, n in clouds.items()))
        components = []
        for cloud, tax in levels:
            covered = np.isin(sites, list(cloud))
            zero = []
            odd = []
            for rate in local.rates:
                probability = np.where(covered, rate, 0.001)
                n = 4 ** local.widths - 1
                inactive = 1 - probability + (local.degeneracy - 1) * probability / n
                zero.append(np.log(inactive).sum())
                odd.append(np.log(local.degeneracy * probability / n / inactive))
            local.zero, local.odd = (zero, odd)
            local.evaluate.cache_clear()
            masses = defaultdict(list)
            mode = int(bool(cloud))
            for missing, out_x, out_z, outward, log_outer in entries:
                for w, (mass, assignments) in local.evaluate(missing).items():
                    word = w ^ outward
                    value = log_outer + float(mass[mode]) + tax
                    masses[word].append(value)
                    totals[word].append(value)
                    if word in representatives and value <= representatives[word][0]:
                        continue
                    xx, zz = local.correction(assignments[mode], out_x, out_z)
                    if logical(self.paths.model, xx) != word:
                        raise ValueError('Invalid word from inferred physical exterior')
                    det = np.asarray(self.paths.model.graph[:, xx].sum(axis=1)).ravel().astype('u1') & 1
                    cross = np.asarray(self.other.column_graph[:, zz - 1].sum(axis=1)).ravel().astype('u1') & 1
                    if not np.array_equal(det, raw[self.c.selected]) or not np.array_equal(cross, raw[self.other.rows]):
                        raise ValueError('Inferred physical exterior fails the full measurement')
                    representatives[word] = (value, xx)
                    propose_pair(raw, xx, zz)
            components.append(dict(burst_sites=len(cloud), scores={w: float(logsumexp(v)) for w, v in masses.items()}))
        masses = {w: float(logsumexp(v)) for w, v in totals.items()}
        order = sorted(masses, key=lambda w: (-masses[w], w))
        if not all((w in masses for w in words)):
            return (best, ok, report)
        gap = masses[order[0]] - masses[order[1]]
        support = []
        for model in (report['site_models']['combined'], report.get('whole_meter', {}).get('scores', {}), masses):
            ranked = sorted(model, key=lambda w: (-model[w], w))
            if len(ranked) < 2 or ranked[0] != order[0]:
                break
            support.append(float(model[ranked[0]] - model[ranked[1]]))
        corroborated = len(support) == 3 and min(support) > np.log(1.1) and (max(support) >= np.log(10.0))
        info.update(exteriors=len(options), distinct_exterior_decompositions=len(seen), components=components, combined_scores=masses, margin=float(gap), cross_model_log_odds=support, corroborated=bool(corroborated))
        return (representatives[order[0]][1], bool(gap >= np.log(3.0) or corroborated), report)


# Native alias ranking

class AliasRanking:

    def __init__(self, arrays):
        self.ptr, self.group, self.mask, self.word, self.which, self.zero, self.nptr, self.null, self.label = arrays

    def nearest(self, correction, count=2):
        by_path = defaultdict(lambda: defaultdict(list))
        for c in correction:
            for pos in range(self.ptr[c], self.ptr[c + 1]):
                group = self.group[pos]
                by_path[self.which[group]][group].append((int(c), int(self.mask[pos]), int(self.word[pos])))
        best = []
        for j, groups in by_path.items():
            base = mask = n = 0
            for group, members in groups.items():
                if not self.zero[group] and len(members) % 2:
                    members = sorted(members, key=lambda m: (m[1].bit_count(), m[0]))[1:]
                for _, move, word in members:
                    mask ^= move
                    base ^= word
                    n += 1
            if not n:
                continue
            same = other = 1000
            for pos in range(self.nptr[j], self.nptr[j + 1]):
                weight = (mask ^ int(self.null[pos])).bit_count()
                if base == int(self.label[pos]):
                    same = min(same, weight)
                else:
                    other = min(other, weight)
            if same == 1000:
                same = n
            best.append((other - same, other, same, n, int(j)))
        return sorted(best)[:count]


# Regional physical word review

class RegionalPhysicalWordReview:

    def __init__(self, base, paths, short_bank):
        self.base = base
        self.short = ShortLogicalReview(base, paths, short_bank, readout_substitutions=True, physical_sites=True)
        self.site = SiteEvidenceReview(base, paths, expand_exterior=True, turbo_seeds=True, residual_seeds=True)
        self.meters = WholeMeterReview(self.site)
        self.signals = self.site.signals

    def review(self, raw, witness, previous=None, signals=None):
        upstream = self.base.review(raw, witness, previous, signals)
        compact = self.short.review_after(raw, witness, previous, signals, upstream, substitute_readouts=False, fit_sites=False)
        scores = compact[2].get('short_native', {}).get('words', {})
        ranking = sorted(scores, key=lambda w: (-scores[w], w))
        if len(ranking) >= 2 and (ranking[0] ^ ranking[1]) >> 9:
            if compact[1]:
                return compact
            return self.short.review_after(raw, witness, previous, signals, upstream)
        return self.meters.review_after(raw, witness, previous, signals, upstream)


# Resolved physical region

class ResolvedPhysicalRegion:

    def __init__(self, physical):
        self.base = physical.base
        self.c = self.base.circuit
        self.other = self.base.measurements
        self.channel = self.base.channel
        self.paths = physical.site.paths
        self.realizer = PhysicalWitnessAssignment(self.paths, self.other, self.channel)

    def histories(self, raw, initial, final, signals, words):
        pools, targets = self.base.candidates(initial, final, signals)
        supports = {tuple(initial), tuple(final)}
        geometry = self.base.geometry
        weights = [geometry.weights, *[v[1] for v in self.other.priors(raw)]]
        for weight in weights:
            view = copy(geometry)
            view.weights = weight
            for word in words:
                for part in pools:
                    if logical(view, part) ^ word < 512:
                        supports.add(tuple(best_readouts(view, part, word)))
        buckets = {w: [] for w in words}
        for cols in sorted(supports):
            x = np.asarray(cols, 'i')
            w = logical(geometry, x)
            if w in buckets:
                buckets[w].append(x)
        if any((not v for v in buckets.values())):
            return []
        chosen = []
        for w, group in buckets.items():
            chosen.extend((min(group, key=lambda x: (wt[x].sum(), tuple(x))) for wt in weights))
        others = self.other.conditioned_witnesses(raw, chosen)
        histories = []
        for w, group in buckets.items():
            possible = []
            for x in group:
                for z in others:
                    score = self.channel.log_mass(x, np.asarray(z, 'i'))[0]
                    if np.isfinite(score):
                        possible.append((score, tuple(x), tuple(z)))
            current = []
            for score, x, z in sorted(possible, key=lambda a: (-a[0], a[1], a[2]))[:3]:
                h = self.realizer.realize(raw, np.asarray(x, 'i'), np.asarray(z, 'i'))
                if h is not None:
                    current.append((x, z, h))
            if not current:
                return []
            histories.append(current)
        pairs = []
        for a in range(2):
            for x, z, h in histories[a]:
                for xx, zz, _ in histories[1 - a]:
                    k = self.realizer.realize(raw, np.asarray(xx, 'i'), np.asarray(zz, 'i'), prefer=h)
                    if k is not None:
                        pairs.append((words[a], h, k))
        return pairs

    @lru_cache(maxsize=2)
    def partition(self, sites):
        gens = []
        ranges = []
        for loc in sites:
            begin = len(gens)
            gens.extend(((loc, v) for v in (1, 3, 4, 12)[:2 * int(self.c.width[loc])]))
            ranges.append((begin, len(gens)))
        loc, branch = np.asarray(gens, 'i').T
        cols = self.paths.full[loc, branch - 1]
        visible = cols >= 0
        responses = self.paths.graph[:, cols[visible]].tocsc()
        touched = np.unique(responses.indices)
        det = np.zeros((len(cols), len(touched)), 'u1')
        det[visible] = responses[touched].T.toarray()
        selected = self.c.table[loc, branch - 1]
        valid = selected >= 0
        words = np.zeros(len(gens), 'u8')
        words[valid] = self.paths.model.logical[selected[valid]]
        return GroupedNative(sites, self.c.width[list(sites)], gens, ranges, det, words)

    def active_word(self, raw, initial, final, signals, region):
        incoming = self.c.effect(initial)[1]
        words = (incoming, incoming ^ 1 << region)
        if self.c.effect(final)[1] not in words:
            return (None, dict(reason='multiple word sectors'))
        pairs = self.histories(raw, initial, final, signals, words)
        if not pairs:
            return (None, dict(reason='no complete native history pair'))
        hypotheses = {}
        for word, a, b in pairs:
            for label, h in ((word, a), (word ^ 1 << region, b)):
                hypotheses[tuple(sorted(h.items()))] = (label, h)
        baseword, base = min(hypotheses.values(), key=lambda q: (len(q[1]), tuple(sorted(q[1].items()))))
        regions = sorted({s[0] for s in signals} | {region})
        sites = {self.c.physical(int(col))[0] for k in regions for col in self.c.readouts[k]}
        for _, h in hypotheses.values():
            sites.update(h)
        sites = tuple(sorted(sites))
        model = self.partition(sites)
        info = dict(**model.stats(), regions=regions, disputed_region=region, histories=len(hypotheses), geometry_sha256=hashlib.sha256(np.asarray(sites, '<i4').tobytes()).hexdigest())
        if model.solver is None or len(model.solver.logical) > 6:
            return (None, info)
        scores = model.run(base, baseword)
        if any((w not in scores for w in words)):
            return (None, info)
        ordered = ordered_partition(scores)
        info['probabilities'] = {w: float(scores[w]['conditional_probability']) for w in ordered}
        fits = [*hypotheses.values(), *((w, f['minimum_history']) for w, f in scores.items())]
        candidate, decision = cheapest_literal(self.paths, raw, fits)
        return (candidate, dict(info, **decision))

    def compare(self, raw, initial, final, signals, region, extra_sites=()):
        initial_word = self.c.effect(initial)[1]
        words = (initial_word, initial_word ^ 1 << region)
        if self.c.effect(final)[1] not in words:
            return (None, dict(reason='other word sectors'))
        pairs = self.histories(raw, initial, final, signals, words)
        if not pairs:
            return (None, dict(reason='no full-record-compatible pair'))
        regions = sorted({s[0] for s in signals} | {region})
        meter = {self.c.physical(int(col))[0] for k in regions for col in self.c.readouts[k]}

        def different(a, b):
            return {l for l in a.keys() | b.keys() if a.get(l) != b.get(l)}
        pairs.sort(key=lambda row: (len(different(row[1], row[2]) - meter), sum(map(len, row[1:])), tuple(sorted(row[1].items()))))
        baseword, base, rival = pairs[0]
        minimal = different(base, rival) | meter | set(extra_sites)
        all_sites = minimal | set().union(*(different(base, h) for _, a, b in pairs for h in (a, b)))
        scopes = [('all', all_sites), ('nearest', minimal)]
        results = []
        fits = [(label, h) for w, a, b in pairs for label, h in ((w, a), (w ^ 1 << region, b))]
        for name, scope in scopes:
            if name == 'nearest' and minimal == all_sites:
                continue
            scope = tuple(sorted(scope))
            p = self.partition(scope)
            info = dict(name=name, **p.stats())
            if p.solver is None:
                results.append(info)
                continue
            scores = p.run(base, baseword)
            outside = {k: v for k, v in base.items() if k not in scope}
            ranked = ordered_partition(scores)
            info.update(winner=ranked[0], words={w: scores[w]['log_joint_probability'] for w in ranked})
            fits.extend(((w, outside | f['minimum_history']) for w, f in scores.items()))
            results.append(info)
        answer, decision = cheapest_literal(self.paths, raw, fits)
        return (answer, dict(regions=regions, physical_pairs=len(pairs), fits=results, **decision))


# Fast regional evidence

class RegionalEvidence:

    @staticmethod
    def can_clear(evidence, tier):
        slack = 4 * np.log(0.999 * 15 / 0.001)
        return tier in (1, 2, 3) and evidence['readouts'] < 16 and (tier < 3 or evidence['readouts'] < 10) and (min(evidence['short_gap'], evidence['measured_gap'], evidence['readout_gap']) > slack) and (max(evidence['raw_measured'], evidence['raw_data']) < np.log(1000.0))

    def __init__(self, gate, circuit, short_bank, probability_tables):
        with np.load(short_bank) as z:
            p = z['offsets']
            native = z['physical']
            short = [native[a:b, 2] for a, b in zip(p[:-1], p[1:])]
            short_regions = z['region'].tolist()
        self.measured_count = len(gate.moves)
        directions = [*gate.moves, *short]
        self.regions = np.asarray(gate.region.tolist() + short_regions)
        self.by_region = [np.flatnonzero(self.regions == k) for k in range(9)]
        weights = np.asarray(gate.weights)
        columns = []
        masked = []
        totals = []
        ptr = [0]
        for direction in directions:
            ids, cnt = np.unique(direction, return_counts=True)
            ids = ids[cnt % 2 == 1]
            columns.extend(ids)
            ptr.append(len(columns))
            totals.append(weights[ids].sum())
            masked.extend(circuit.meter[ids])
        shape = (len(directions), len(weights))
        self.occupancy = sparse.csr_matrix((np.ones(len(columns), dtype='i'), columns, ptr), shape).tocsc()
        self.occupancy_with_weights = sparse.csr_matrix((weights[columns], columns, ptr), shape).tocsc()
        self.meter_hits = sparse.csr_matrix((np.asarray(masked, 'i'), columns, ptr), shape).tocsc()
        self.meter_hits.eliminate_zeros()
        self.totals = np.asarray(totals)
        self.counts = circuit.counts
        self.cut = gate.cut_home
        self.pure = gate.model
        with np.load(probability_tables) as z:
            self.rows = z['rows']
            self.relative = z['likelihood']
            if not np.array_equal(z['region'], self.regions):
                raise ValueError('Syndrome projection and native path ordering differ')
        self.powers = 1 << np.arange(self.rows.shape[1])

    def measure(self, raw, witness, regions):
        choices = np.concatenate([self.by_region[k] for k in sorted(set(regions))])
        meas = choices < self.measured_count
        counts = self.counts(witness)
        cut = self.cut[witness]
        cuts = np.bincount(cut[cut >= 0], minlength=9)
        raw_bins = raw[self.rows[choices]] @ self.powers
        raw_lr = self.relative[choices, raw_bins]
        hits = np.asarray(self.occupancy[:, witness].sum(axis=1)).ravel()[choices]
        meter_hits = np.asarray(self.meter_hits[:, witness].sum(axis=1)).ravel()[choices]
        left = self.totals[choices] - 2 * np.asarray(self.occupancy_with_weights[:, witness].sum(axis=1)).ravel()[choices]
        gaps = self.pure.gaps(witness)
        restricted = list(regions)
        return dict(readouts=int(counts[restricted].max()), cut=int(cuts[restricted].max()), readout_gap=float(np.min(gaps[restricted])), measured_hits=int(meter_hits[meas].max(initial=0)), data_hits=int(hits[~meas].max(initial=0)), short_gap=float(left[~meas].min(initial=np.inf)), measured_gap=float(left[meas].min(initial=np.inf)), raw_measured=float(raw_lr[meas].max(initial=-np.inf)), raw_data=float(raw_lr[~meas].max(initial=-np.inf)))


# Fast count region

class LocalParityProjection:

    def __init__(self, geometry, region, constrain):
        self.cols, h, _ = geometry.windows[region]
        block = h.tocsr()
        self.rows = np.flatnonzero(np.diff(block.indptr))
        self.logical = np.ascontiguousarray(geometry.logical[self.cols] >> np.uint64(region) & 1, 'u1')
        checks = block[self.rows]
        if constrain:
            checks = sparse.vstack([checks, sparse.csr_matrix(self.logical.reshape(1, -1))])
        self.h = checks.tocsc()
        self.solver = Serial(self.h)
        self.meter = geometry.meter[self.cols].astype(bool)

    def solve(self, syndrome, weight, schedule):
        seed, steps, split, damp = schedule
        raw = np.ascontiguousarray(syndrome, 'u1')
        weight = np.ascontiguousarray(weight, 'f')
        rem, soft, hard = self.solver.run(raw, weight, seed, it=steps, sp=split, damp=damp)
        if rem:
            h = self.h
            order = np.argsort(np.abs(soft), kind='stable').astype('i')
            update = np.empty(h.shape[1], 'u1')
            args = (h.indptr, h.indices, raw, order, hard, weight)
            ok = self.solver.dll.osd(*h.shape, *(a.ctypes.data for a in args), 240, update.ctypes.data)
            if not ok:
                return None
            hard = update
        if not np.array_equal(self.h @ hard & 1, raw):
            raise ValueError('Invalid regional projection')
        return self.cols[np.flatnonzero(hard)]

class FastCountRegion:

    def __init__(self, model):
        self.model = model
        self.geometry = model.engine.model

    @lru_cache(maxsize=18)
    def window(self, region, constrain):
        return LocalParityProjection(self.geometry, region, constrain)

    def nominated(self, witness):
        counts = self.model.c.counts(witness)
        minima = self.model.engine.packed.readout_minimum[:, int(counts.sum())]
        return np.flatnonzero((counts >= 10) & ((counts >= minima) | (counts >= 16)))

    def propose(self, raw, witness, region, prior, schedule, factor=1.0, forced=True):
        window = self.window(int(region), forced)
        inside = np.intersect1d(witness, window.cols, assume_unique=True)
        outside = np.setdiff1d(witness, inside, assume_unique=True)
        residual = raw[self.model.c.selected].copy()
        residual ^= np.asarray(self.model.c.h[:, outside].sum(axis=1)).ravel().astype('u1') & 1
        expected = residual[window.rows]
        if forced:
            bit = np.bitwise_xor.reduce(self.geometry.logical[inside], initial=np.uint64(0)) >> np.uint64(region) & np.uint64(1)
            expected = np.r_[expected, np.uint8(1 - int(bit))]
        weight = prior[window.cols]
        if factor != 1.0:
            weight = weight.copy()
            weight[window.meter] *= factor
        local = window.solve(expected, weight, schedule)
        if local is None:
            return None
        answer = np.union1d(outside, local)
        observed = np.packbits(raw[self.model.c.selected], bitorder='little').tobytes()
        if self.model.c.effect(answer)[0] != observed:
            raise ValueError('Unverified regional correction')
        return answer

    def ranked(self, witness, region, width, factor, schedule, weight=None, forced=True, meter_candidates=None):
        """Search a syndrome-ranked subset of regional gates and all immediate readouts."""
        geometry = self.geometry
        cols, local, checks = geometry.windows[region]
        inside = np.intersect1d(witness, cols, assume_unique=True)
        outside = np.setdiff1d(witness, inside, assume_unique=True)
        local_syndrome = np.asarray(geometry.graph[:, inside].sum(axis=1)).ravel().astype('u1') & 1
        base = geometry.weights if weight is None else weight
        score = base[cols] + local.T @ ((1.0 - 2.0 * local_syndrome) * checks)
        k = min(width, len(cols))
        ranked = np.argpartition(score, k - 1)[:k]
        meter_set = cols[geometry.meter[cols]] if meter_candidates is None else np.intersect1d(cols, meter_candidates, assume_unique=True)
        candidates = np.unique(np.r_[inside, cols[ranked], meter_set])
        matrix = geometry.graph[:, candidates].tocsr()
        if forced:
            logical = geometry.logical[candidates] >> np.uint64(region) & np.uint64(1)
            bit = np.bitwise_xor.reduce(geometry.logical[inside], initial=np.uint64(0)) >> np.uint64(region) & np.uint64(1)
            matrix = sparse.vstack([matrix, sparse.csr_matrix(logical.astype('u1')[None, :])], format='csr')
            local_syndrome = np.r_[local_syndrome, np.uint8(1 - int(bit))]
        live = np.flatnonzero(np.diff(matrix.indptr))
        if np.count_nonzero(local_syndrome[live]) != np.count_nonzero(local_syndrome):
            raise ValueError('Regional column reduction discarded an active check')
        view = LocalParityProjection.__new__(LocalParityProjection)
        view.cols = candidates
        view.h = matrix[live].tocsc()
        view.solver = Serial(view.h)
        weights = base[candidates].copy()
        weights[geometry.meter[candidates]] *= factor
        candidate = view.solve(local_syndrome[live], weights, schedule)
        if candidate is None:
            return None
        return np.union1d(outside, candidate)


# Disputed readout refit

class DisputedReadoutRefit:

    def __init__(self, regional):
        self.regional = regional

    def score(self, raw, initial, alternate, signals):
        left, right = (self.regional.circuit.effect(x)[1] for x in (initial, alternate))
        if (left ^ right) >> 9:
            return (None, dict(intermediate_word=right, conditional=False))
        conditioned, accepted, evidence = JointRegionalReview.review(self.regional, raw, initial, alternate, signals)
        propose(conditioned)
        schedules = evidence.get('schedules', [])
        if not schedules:
            return (None, dict(intermediate_word=right, conditional=False))
        word = self.regional.circuit.effect(conditioned)[1]
        physical, detail = paired_sector_review_compare(self.regional, self.regional.circuit, self.regional.channel, raw, initial, alternate, signals, conditioned=True)
        native = None if physical is None else self.regional.circuit.effect(physical)[1]
        propose(physical)
        result = dict(incoming=left, intermediate_word=right, schedule_word=word, conditional=bool(accepted), schedules=schedules, physical_word=native, native=detail)
        ranked = sorted((int(k) for k in detail.get('mass', {})), key=lambda w: (-detail['mass'][str(w)], w))
        if not accepted or physical is None or native != word or (detail.get('margin', 0.0) < np.log(10.0)) or (len(ranked) < 2) or ((ranked[0] ^ ranked[1]).bit_count() != 1) or (ranked[0] ^ ranked[1]) >> 9 or ((word ^ left) >> 9):
            return (None, result)
        return (physical, result)


# Evidence referee

class EvidenceReferee(JointRegionalReview):

    def __init__(self, geometry, checker, measurements, circuit, channel):
        super().__init__(geometry, checker, measurements)
        self.circuit = circuit
        self.channel = channel

    def review(self, full, witness, previous=None, signals=None):
        chosen, ok, evidence = super().review(full, witness, previous, signals)
        if ok:
            return (chosen, True, evidence)
        improved, proof = paired_sector_review_compare(self, self.circuit, self.channel, full, witness, previous, signals, conditioned=True)
        evidence['paired'] = proof
        if improved is None or proof.get('margin', 0.0) <= np.log(10.0):
            return (chosen, False, evidence)
        return (improved, True, evidence)


# Guarded x runtime

class GuardedXRuntime:

    def __init__(self, data, graph, metadata, full_graph, mode='paired', sparse_collection=False):
        data = Path(data)
        if mode not in ('paired', 'physical-word') or (sparse_collection and mode != 'physical-word'):
            raise ValueError('Unsupported regional decoder configuration')
        self.mode = mode
        self.sparse_collection = sparse_collection
        with np.load(graph) as z:
            h, l = [sparse.csc_matrix((z[k + '_data'], z[k + '_indices'], z[k + '_indptr']), shape=z[k + '_shape']) for k in 'hl']
            p = z['probabilities']
        with np.load(metadata) as z:
            circuit = SimpleNamespace(h=h, table=z['branch_to_column'], width=z['location_width'], selected=z['selected_detector_indices'])
        self.circuit = circuit
        self.full_graph = Path(full_graph)
        self.data = data
        self.probabilities = p
        y = np.zeros(h.shape[1], '<u8')
        for k, row in enumerate(l.tocsr()):
            y[row.indices] |= np.uint64(1) << np.uint64(k)
        with np.load(data / 'X_regional_guard.npz') as z:
            meter = z['meter']
            rounds = z['round']
            home = z['home']
            gates = z['two_qubit']
            cuts = z['cut_home']
            columns = z['columns']
            ptr = z['ptr']
            bank = [(int(k), columns[a:b]) for k, a, b in zip(z['region'], ptr[:-1], ptr[1:])]
            if mode == 'physical-word':
                self.circuit = RuntimePhysicalCircuit(h, l, metadata, z)
        with np.load(data / 'X_meter.npz') as z:
            protected_meter = z['measurement_columns']
        weights = np.log((1.0 - p) / p)
        self.model = RegionalReview(h, weights.astype('f'), y, p, protected_meter, data)
        self.model.full_graph_directory = self.full_graph
        physical = PhysicalFaultSensitivity(h, weights, meter, rounds, home, gates, bank)
        self.guard = RegionalFaultGuard(physical, self.model)
        self.guard.model_home = home
        self.guard.cut_home = cuts
        self.packed = PackedRegionalGuard(self.guard)
        self.raw_packed = None
        if mode == 'physical-word':
            self.raw_packed = PackedRawReadoutGate(self.circuit, self.guard, RawRegionScreen(self.circuit, self.guard, p))
        self.referee = None

    def get_referee(self):
        if self.referee is None:
            other = ComplementaryBP(self.circuit, self.full_graph, self.probabilities)
            paired = PairedNativeFaults(self.circuit, self.full_graph / 'compact_metadata.npz', other.full_group)
            self.referee = EvidenceReferee(self.model, self.guard, other, self.circuit, paired)
            if self.mode == 'physical-word':
                paths = PhysicalPathDecoder(self.circuit, self.model, self.full_graph)
                self.referee = RegionalPhysicalWordReview(self.referee, paths, self.data / 'X_short_native_paths.npz')
        return self.referee

    def adjudicate(self, records, tiers, words, supports, previous=None, require_all=True):
        previous = {} if previous is None else previous
        tiers = np.array(tiers, 'u1', copy=True)
        words = np.array(words, '<u8', copy=True)
        if len(tiers) != len(records) or len(words) != len(records):
            raise ValueError('Incomplete upstream decoder block')
        available = sorted(supports)
        if require_all and (not set(np.flatnonzero(tiers)).issubset(available)):
            raise ValueError('Accepted word is missing its physical witness')
        reviews = []
        updates = {}
        if not available:
            return (tiers, words, updates, reviews)
        frames = [np.asarray(supports[i], 'i') for i in available]
        ptr = np.r_[0, np.cumsum(list(map(len, frames)))]
        columns = np.concatenate(frames)
        masks = self.packed.screen(ptr, columns, tiers[available])
        extra = np.zeros_like(masks) if self.raw_packed is None else self.raw_packed.screen(records.packed[available], ptr, columns)
        masks |= extra
        for j in np.flatnonzero(masks):
            i = available[j]
            w = frames[j]
            signals = self.guard.inspect(w, int(tiers[i]))
            if not signals and (not extra[j]):
                continue
            if not hasattr(records, 'observed'):
                raise ValueError('A regional referral requires the original full detector record')
            raw = records.observed(i)
            if not np.array_equal(raw[self.circuit.selected], records[i]):
                raise ValueError('The protected and full detector records disagree')
            if extra[j]:
                regions = {s[0] for s in signals}
                signals = [*signals, *[(k, -1.0, 0.0, -1) for k in range(9) if k not in regions and extra[j] & 1 << k]]
            if logical(self.model, w) != int(words[i]):
                raise ValueError('The incoming physical witness gives a different word')
            result, ok, evidence = self.get_referee().review(raw, w, previous.get(i), signals)
            parity = np.asarray(self.circuit.h[:, result].sum(axis=1)).ravel().astype('u1') & 1
            if not np.array_equal(parity, records[i]):
                raise ValueError('Regional correction failed the original circuit equations')
            word = logical(self.model, result)
            reviews.append(dict(index=int(i), incoming=int(words[i]), word=word, incoming_tier=int(tiers[i]), resolved=bool(ok), regions=sorted({r[0] for r in signals}), evidence=evidence))
            updates[i] = result
            words[i] = word
            tiers[i] = int(tiers[i]) or 6 if ok else 0
        return (tiers, words, updates, reviews)

    def decode(self, records, front, upstream_referee):
        import base64, zlib
        if self.sparse_collection:
            selector = WitnessSelector(records, self.packed, self.raw_packed)
            tiers, words, trace, supports, previous = selector.decode(front, upstream_referee)
        else:
            tiers, words, _, trace, supports = front.decode(records, collect=True)
            baseline = upstream_referee.apply(upstream_referee.review(records, front.review_requests), words, supports)
            previous = {r['i']: np.frombuffer(zlib.decompress(base64.b64decode(r['columns'], validate=True)), '<i4') for r in baseline['inputs']}
        tiers, words, updates, reviews = self.adjudicate(records, tiers, words, supports, previous, require_all=not self.sparse_collection)
        supports.update(updates)
        return (tiers, words, supports, dict(upstream_trace=trace, upstream_reviews=len(previous), regional=reviews))


# Physical fault sensitivity

class PhysicalFaultSensitivity:

    def __init__(self, graph, weights, meter, rounds, regions, two_qubit, bank):
        self.weights = np.asarray(weights, 'd')
        self.moves = []
        self.radii = []
        self.region = []
        self.groups = []
        for k, columns in bank:
            d = np.array(columns, 'i')
            assert len(d) == len(np.unique(d)) and np.all(d >= 0)
            rd = d[meter[d] & (regions[d] == k)]
            by_time = [rd[rounds[rd] == j] for j in (0, 1)]
            readout_graph = graph[:, rd].tocsr()
            linked = []
            for c in d[two_qubit[d] & ~meter[d]]:
                rows = graph.indices[graph.indptr[c]:graph.indptr[c + 1]]
                hits = rd[readout_graph[rows].getnnz(axis=0) > 0]
                if len(hits):
                    linked.append((int(c), hits))
            self.region.append(k)
            self.groups.append((by_time, linked))
            self.moves.append(d)
            self.radii.append(self.swing(by_time, linked, None))
        ids = np.concatenate(self.moves)
        ptr = np.r_[0, np.cumsum([len(d) for d in self.moves])]
        self.incidence = sparse.csr_matrix((self.weights[ids], ids, ptr), shape=(len(bank), len(weights)))
        self.total = np.asarray(self.incidence.sum(axis=1)).ravel()
        self.radii = np.asarray(self.radii)

    def swing(self, by_time, linked, present):

        def remaining(cols):
            return cols if present is None else cols[~present[cols]]

        def largest(cols, n):
            return np.sort(self.weights[cols])[-n:].sum()
        best = max((largest(remaining(pool), 4) for pool in by_time), default=0.0)
        for c, linked_readouts in linked:
            if present is not None and present[c]:
                continue
            rd = remaining(linked_readouts)
            if len(rd):
                best = max(best, self.weights[c] + largest(rd, 2))
        return 2.0 * best

    def inspect(self, columns):
        w = np.asarray(columns, 'i')
        present = np.zeros(self.incidence.shape[1], bool)
        present[w] = True
        margins = self.total - 2 * np.asarray(self.incidence[:, w].sum(axis=1)).ravel()
        out = []
        for i in np.flatnonzero(margins <= self.radii + 1e-07):
            allowance = self.swing(*self.groups[i], present)
            if margins[i] <= allowance + 1e-07:
                out.append((int(self.region[i]), float(margins[i]), float(allowance), int(i)))
        return sorted(out, key=lambda r: r[1] - r[2])


# Regional meter erasure

class RegionalMeterErasure:

    def __init__(self, paths, other, channel, bank):
        self.paths = paths
        self.other = other
        self.channel = channel
        self.bank = bank
        self.quotient = QuotientPathReview(paths, other)
        model = paths.model
        self.groups = np.full(len(model.weights), -1, dtype=int)
        self.groups[model.variables] = np.repeat(np.arange(len(model.starts)), np.diff(np.r_[model.starts, len(model.variables)]))

    @lru_cache(maxsize=3)
    def prepare(self, region):
        circuit = self.paths.circuit
        columns = np.asarray(circuit.readouts[region], 'i')
        sites = np.array([circuit.physical(int(c))[0] for c in columns], 'i')
        if not np.all(circuit.width[sites] == 1) or len(np.unique(sites)) != len(columns):
            raise ValueError('Expected distinct single-qubit sites before each measurement')
        full = self.paths.full[sites, :3]
        visible = full.max(axis=1)
        if not np.all((full == visible[:, None]).sum(axis=1) == 2) or not np.all((full < 0).sum(axis=1) == 1):
            raise ValueError('Immediate measurement channel is not a binary flip')
        graph = self.paths.graph[:, visible][self.quotient.order]
        prepared = self.quotient.prepare_graph(graph)
        if len(prepared[0].free) != 28:
            raise ValueError('Full detector record has an unexpected measurement nullspace')
        groups = self.groups[columns]
        groups = np.where(groups < 0, -1, groups - 30 * region)
        if np.any((groups < -1) | (groups >= 30)):
            raise ValueError('Measurement aliases cross regional boundaries')
        return (columns, sites, visible, groups, prepared)

    def partitions(self, region, active, groups, probabilities):
        log_odds = np.log1p(-probabilities) - np.log(probabilities)
        known = np.log1p(-probabilities).sum() - active @ log_odds
        signed = (1 - 2 * active.astype(float)) * log_odds
        change = np.stack([signed[:, groups == g].sum(axis=1) for g in range(30)], axis=1)
        states = np.arange(8)
        scores = np.full((len(active), 8), -np.inf)
        scores[:, 0] = 0.0
        for g, delta in enumerate(self.paths.model.transitions[region]):
            scores = np.logaddexp(scores, scores[:, states ^ delta] - change[:, g, None])
        scores -= (states & 1) * change[:, 28, None] + (states >> 1 & 1) * change[:, 29, None]
        return known[:, None] + np.column_stack((logsumexp(scores[:, :4], axis=1), logsumexp(scores[:, 4:], axis=1)))

    def score(self, raw, region, directions, seeds, priors, *, supplied_exteriors_only=False):
        columns, sites, visible, groups, prepared = self.prepare(region)
        proj = prepared[0]
        opposite_group = np.zeros(self.paths.circuit.h.shape[1], 'i')
        opposite_group[columns] = self.other.full_group[visible]
        expanded = {}
        for x, z in seeds:
            meters = x[self.paths.circuit.home[x] == region]
            removed = [np.array([], 'i'), meters]
            for d in directions:
                overlap = np.intersect1d(meters, self.bank.moves[d])
                removed.extend((overlap, np.setdiff1d(meters, overlap)))
            removed.extend((meters[meters != k] for k in meters))
            for drop in removed:
                out = np.setdiff1d(x, drop)
                g, n = np.unique(opposite_group[drop], return_counts=True)
                other = np.setxor1d(z, g[(g > 0) & (n & 1 != 0)])
                expanded[tuple(out), tuple(other)] = (out, other)
        if supplied_exteriors_only:
            exteriors, details = ([], dict(exterior_source='supplied detector-verified witnesses'))
        else:
            exteriors, details = self.quotient.exteriors(raw, prepared, 192, seeds, priors)
        exteriors.extend(direct_exteriors(self.quotient, raw, prepared, expanded.values()))
        seen = set()
        entries = []
        normalization = -self.channel.log_quiet[sites].sum()
        for x, z, missing, outside_word, _ in exteriors:
            key = (tuple(x.tolist()), tuple(z.tolist()))
            if key in seen:
                continue
            seen.add(key)
            mass = self.channel.log_mass(x, z, sites)[0]
            if not np.isfinite(mass):
                continue
            chosen = np.zeros(len(columns), bool)
            chosen[list(indices(proj.solve(missing)))] = True
            word = outside_word ^ logical(self.paths.model, columns[chosen])
            entries.append((x, z, chosen, word, mass + normalization))
        if not entries:
            return ({}, dict(**details, external_histories=0))
        active = np.stack([e[2] for e in entries])
        words = np.asarray([e[3] for e in entries], 'u8')
        labels = np.column_stack((words, words ^ np.uint64(1 << region)))
        ext = np.asarray([e[4] for e in entries])[:, None]
        native_flip = 0.001 * (2 / 3)
        priors = [(np.full(len(columns), native_flip), np.log1p(-1e-06))]
        distinct_clouds = {tuple(np.flatnonzero(np.isin(columns, self.bank.moves[j])).tolist()) for j in directions}
        for cloud in sorted(distinct_clouds):
            if not cloud:
                continue
            for q in (0.12, 0.28, 0.42):
                prob = np.full(len(columns), native_flip)
                prob[list(cloud)] = q * (2 / 3)
                priors.append((prob, np.log(1e-06 / (3 * len(self.bank.moves)))))
        ordinary = {}
        burst = {}
        best = {}
        for pi, (probabilities, transfer) in enumerate(priors):
            mass = ext + self.partitions(region, active, groups, probabilities) + transfer
            sums = ordinary if pi == 0 else burst
            for word in np.unique(labels):
                rows, bits = np.nonzero(labels == word)
                values = mass[rows, bits]
                k = int(word)
                sums[k] = float(np.logaddexp(sums.get(k, -np.inf), logsumexp(values)))
                pos = np.argmax(values)
                if k not in best or values[pos] > best[k][0]:
                    best[k] = (values[pos], rows[pos], bits[pos], probabilities)
        result = {}
        for word, (_, i, bit, prob) in best.items():
            x, z, used, _, _ = entries[i]
            model = copy(self.paths.model)
            model.weights = np.full(len(model.weights), np.log1p(-native_flip) - np.log(native_flip))
            model.weights[columns] = np.log1p(-prob) - np.log(prob)
            start = columns[used]
            local = best_readouts(model, start, logical(model, start) ^ int(bit) << region)
            w = np.setxor1d(x, local)
            comp, multiplicity = np.unique(self.other.full_group[visible[np.isin(columns, local)]], return_counts=True)
            zfinal = np.setxor1d(z, comp[(comp > 0) & (multiplicity & 1 != 0)])
            propose_pair(raw, w, zfinal)
            hx = np.asarray(model.graph[:, w].sum(axis=1)).ravel().astype('u1') & 1
            hz = np.asarray(self.other.column_graph[:, zfinal - 1].sum(axis=1)).ravel().astype('u1') & 1
            if logical(model, w) != word or not np.array_equal(hx, raw[self.paths.circuit.selected]) or (not np.array_equal(hz, raw[self.other.rows])):
                raise ValueError('Regional measurement witness fails the full circuit record')
            result[word] = (float(np.logaddexp(ordinary[word], burst.get(word, -np.inf))), w)
        return (result, dict(**details, external_histories=len(entries), distinct_prior_clouds=len(distinct_clouds), ordinary=ordinary, burst=burst, scores={k: v[0] for k, v in result.items()}))

class WholeMeterReview:

    def __init__(self, site):
        self.site = site
        self.signals = site.signals
        self.solver = RegionalMeterErasure(site.paths, site.base.measurements, site.base.channel, site.bank)

    def review(self, raw, witness, previous=None, signals=None):
        upstream = self.site.base.review(raw, witness, previous, signals)
        return self.review_after(raw, witness, previous, signals, upstream)

    def review_after(self, raw, witness, previous, signals, upstream):
        best, ok, report = self.site.review_after(raw, witness, previous, signals, upstream)
        if ok or 'site_models' not in report:
            return (best, ok, report)
        candidates = report['site_models']['combined']
        order = sorted(candidates, key=lambda k: (-candidates[k], k))
        if len(order) < 2:
            return (best, ok, report)
        delta = order[0] ^ order[1]
        if delta >= 512 or delta.bit_count() != 1:
            return (best, ok, report)
        region = delta.bit_length() - 1
        if region not in {s[0] for s in signals}:
            return (best, ok, report)
        directions = [d['direction'] for d in report['site_models']['paths'] if self.site.bank.region[d['direction']] == region]
        opposite = self.site.base.measurements
        starts = sorted({tuple(sorted(map(int, w))) for w in (best, witness, previous) if w is not None})
        seeds = [(np.asarray(x, 'i'), np.asarray(z, 'i')) for x in starts for z in opposite.witnesses(raw)]
        seeds.extend(self.site.joint_evidence_seeds)
        values, details = self.solver.score(raw, region, directions, seeds, [opposite.priors(raw)[0][1]])
        report['whole_meter'] = details
        if not all((w in values for w in order[:2])):
            return (best, ok, report)
        site = report['site_models']
        combined = {}
        for word in set(candidates) | set(values):
            ordinary = max(site['ordinary'].get(word, -np.inf), details['ordinary'].get(word, -np.inf))
            burst = np.logaddexp(site['burst'].get(word, -np.inf), details['burst'].get(word, -np.inf)) - np.log(2.0)
            combined[word] = float(np.logaddexp(ordinary, burst))
        ranking = sorted(combined, key=lambda k: (-combined[k], k))
        gap = combined[ranking[0]] - combined[ranking[1]]
        details['combined_with_site_models'] = combined
        details['margin'] = gap
        if ranking[0] not in values:
            return (best, False, report)
        return (values[ranking[0]][1], bool(gap >= np.log(3.0)), report)


# Economic regional review

class EconomicRegionalReview:

    def __init__(self, engine, directory, threshold_referral_branches, trigger):
        self.engine = engine
        self.c = engine.circuit
        self.gate = engine.guard
        physical = engine.get_referee()
        self.physical = SharedPhysicalExterior(physical)
        self.disputed = DisputedReadoutRefit(physical.base)
        self.active = ResolvedPhysicalRegion(physical)
        site = physical.site
        self.site = site
        self.paths = site.paths
        other = site.base.measurements
        channel = site.base.channel
        short = engine.data / 'X_short_native_paths.npz'
        directory = Path(directory)
        with np.load(directory / 'X_public_gate_directions.npz') as z:
            ptr = z['ptr']
            cols = z['columns']
            self.gates = GateDirectionRefit(self.active, [cols[a:b] for a, b in zip(ptr[:-1], ptr[1:])])
        self.quick = RegionalEvidence(self.gate, self.c, short, directory / 'native-projected-checks.npz')
        self.middle = ComplementaryReview(other, engine.model, self.gate, short)
        self.fast_meter = FastMeterRefit(self.paths, other, channel, self.gate)
        self.alias_refit = AliasPathRefit(self.paths, other, channel, short)
        self.history = ArchivedDirectionRefit(self.paths, other, channel)
        self.history_branches = threshold_referral_branches
        with np.load(directory / 'packed-short-aliases-compiled-words.npz') as z:
            self.alias = PackedAliasScreen(z)
        with np.load(directory / 'packed-measured-aliases.npz') as z:
            self.meter_alias = PackedAliasScreen(z)
        self.ranking = AliasRanking(self.alias.arrays)
        self.trigger = trigger
        self.sensitivity = physical.short.scores
        self.path_threshold = np.log(len(self.gate.moves) / 1e-06)
        self.measured = None
        measurements = directory / 'X_measurement_activity.npz'
        if measurements.exists():
            with np.load(measurements) as data:
                self.measured = MeasuredSurgeryReview(self, data)
        self.global_readout = GlobalReadoutRecovery(self)
        self.count_region = FastCountRegion(self)

    def nomination(self, raw, ww, tier):
        selected = np.packbits(raw[self.c.selected], bitorder='little')[None, :]
        sig = self.gate.inspect(ww, tier)
        mask = int(self.engine.raw_packed.screen(selected, [0, len(ww)], ww)[0])
        regions = {s[0] for s in sig}
        sig.extend(((k, -1.0, 0.0, -1) for k in range(9) if mask & 1 << k and k not in regions))
        margin, path = self.alias.screen([0, len(ww)], ww)
        occupied = 0
        if tier >= 4:
            wire = np.packbits(raw, bitorder='little')
            occupied = sum(((int(wire[b]) & m).bit_count() for b, m in zip(self.trigger['byte_offsets'], self.trigger['byte_masks'])))
        return (sig, int(margin[0]), int(path[0]), occupied >= self.trigger['threshold'])

    def shape(self, raw, ww, regions):
        which = np.flatnonzero(np.isin(self.gate.region, regions))
        gain, hits, _ = self.site.features(raw, ww)
        ordered = list(which[np.argsort(-gain[which], kind='stable')[:3]])
        ordered.extend(which[np.lexsort((which, -gain[which], -hits[which]))[:3]])
        best = -np.inf
        for j in dict.fromkeys(ordered):
            cols = tuple(map(int, self.gate.moves[j]))
            for candidate in self.paths.physical_variants(cols):
                fit = self.sensitivity._fast_variant(raw, cols, candidate)
                if fit:
                    best = max(best, fit[0][0])
        return (float(best), gain)

    def review(self, raw, ww, previous, tier, nomination=None):
        pool = ShotHistories(self, raw)
        with pool.collecting():
            pool.propose(ww)
            pool.propose(previous)
            answer, complete, audit = self.review_with_measurements(raw, ww, previous, tier, nomination)
            pool.search_global = self.global_readout.nominated(answer)
            seeds = [answer]
            if not np.array_equal(np.sort(ww), np.sort(answer)):
                seeds.append(ww)
                pool.search_global |= self.global_readout.nominated(ww)
            for seed in seeds:
                info = self.count_candidates(raw, seed, tier, pool)
                if info:
                    audit.setdefault('count_search', []).append(info)
                    pool.search_global = True
            if pool.search_global or pool.requires_comparison(answer):
                result, details = self.global_readout.review(raw, answer)
                audit['global_readout'] = details
                if details.get('unresolved') or 'native_marks' in details:
                    audit['previous_route'] = audit['route']
                    complete = 'unresolved' not in details
                    audit['route'] = 'global-readout-recovery' if complete else 'unresolved-global-readout'
                    return (result, complete, audit)
            return (answer, complete, audit)

    def count_candidates(self, raw, witness, tier, pool):
        packed = self.engine.packed
        counts = self.c.counts(witness)
        base, late = packed.high_regions(counts, tier)
        challenge = packed.physical_regions(counts, tier)
        if self.measured is not None:
            for region in self.measured.activity.costly_regions(raw, counts, tier, self.engine.model, witness):
                challenge[region] = True
        regions = np.flatnonzero(base | late)
        if not len(regions) and (not np.any(challenge)):
            return None
        alternatives = packed.orbits.competitors(witness) if np.any(base) else []
        for x in alternatives:
            pool.propose(x)
        entries = []
        for region in map(int, regions):
            gap, other = packed.regional.one(witness, region, **packed.regional_settings)
            candidates = [other]
            best = gap
            if late[region]:
                broad, alternate = packed.regional.one(witness, region, **packed.late_settings)
                candidates.append(alternate)
                best = min(gap, broad)
            threshold = packed.late_margin if late[region] else 1e-07
            if best > threshold:
                continue
            for x in candidates:
                pool.propose(x)
            for width, factor, schedule in ((192, 1.5, (521, 24, 12, 2)), (6144, 2.0, (521, 18, 9, 2))):
                pool.propose(self.count_region.ranked(witness, region, width, factor, schedule))
            pool.propose(self.count_region.propose(raw, witness, region, self.engine.model.weights, (521, 24, 12, 2), 2.0, True))
            entries.append(dict(region=region, projected_cost_difference_nats=best))
        if np.any(challenge):
            weights = self.physical.other.screening_prior(raw)
            incoming = self.c.effect(witness)[1]
            for region in map(int, np.flatnonzero(challenge)):
                candidate = self.count_region.propose(raw, witness, region, weights, (0, 12, 6, 1), 1.0, False)
                word = self.c.effect(candidate)[1] if candidate is not None else incoming
                if 0 < tier < 4 and word == incoming:
                    alternate = self.count_region.ranked(witness, region, 192, 1.0, (0, 6, 4, 1), weights, forced=False)
                    if alternate is not None:
                        word = self.c.effect(alternate)[1]
                        if word != incoming:
                            pool.propose(alternate)
                if word != incoming:
                    pool.propose(candidate)
                    entries.append(dict(region=region, complementary_projection=word))
        if entries or alternatives:
            return dict(high_regions=list(map(int, regions)), regional_windows=entries, orbit_candidates=len(alternatives))
        return None

    def review_with_measurements(self, raw, ww, previous, tier, nomination=None):
        answer, complete, audit = self.review_existing(raw, ww, previous, tier, nomination)
        propose(answer)
        if self.measured is None or tier < 4:
            return (answer, complete, audit)
        result, settled, details = self.measured.review(raw, answer, complete, tier)
        if details:
            audit['concentrated_measurements'] = details
            if self.c.effect(result)[1] != self.c.effect(answer)[1]:
                audit['previous_route'] = audit['route']
                audit['route'] = 'concentrated-measurements'
        return (result, settled, audit)

    def review_existing(self, raw, ww, previous, tier, nomination=None):
        sig, alias_margin, alias_path, history = nomination or self.nomination(raw, ww, tier)
        audit = dict(alias_margin=alias_margin, alias_path=alias_path, threshold_referral=bool(history))
        if history:
            answer, info = self.history.score(raw, self.history_branches, ww)
            audit['threshold_referral_fit'] = info
            propose(answer)
            if answer is not None and info['ordinary_corroborated'] and (info['margin'] is None or info['margin'] >= np.log(10.0)):
                return (answer, True, dict(route='threshold_referral', **audit))
        if alias_margin <= 7:
            ranked = self.ranking.nearest(ww)
            if not ranked or (ranked[0][0], ranked[0][-1]) != (alias_margin, alias_path):
                raise ValueError('The packed and detailed native nominations diverge')
            ids = [r[-1] for r in ranked]
            answer, info = self.alias_refit.score(raw, ww, previous, ids)
            audit['alias_fit'] = info
            propose(answer)
            if answer is not None and info['margin'] is not None and (info['margin'] >= np.log(3.0)):
                near = self.gates.nominate(ww)
                if near:
                    alternatives = [self.gates.compare(raw, ww, sig, j) for j, _ in near]
                    for candidate, _ in alternatives:
                        propose(candidate)
                    audit['gate_site_evidence'] = [v for _, v in alternatives]
                    if all((x is not None for x, _ in alternatives)) and len({self.c.effect(x)[1] for x, _ in alternatives}) == 1:
                        return (alternatives[0][0], True, dict(route='equivalent-gate-sites', **audit))
                classes = info['combined']
                leaders = sorted(classes, key=lambda w: (-classes[w], w))
                delta = leaders[0] ^ leaders[1] if len(leaders) > 1 else 0
                if tier >= 4 and 0 < delta < 512 and (delta.bit_count() == 1) and (len({w >> 9 for w in classes}) > 1) and (self.c.effect(ww)[1] == leaders[0]):
                    region = delta.bit_length() - 1
                    if self.c.counts(ww)[region] >= 10:
                        signals = list(sig)
                        if not any((s[0] == region for s in signals)):
                            signals.append((region, -1.0, 0.0, -1))
                        alternate, detail = self.active.active_word(raw, ww, answer, signals, region)
                        audit['active_site_evidence'] = detail
                        if alternate is not None:
                            return (alternate, True, dict(route='active-short-readout', **audit))
                return (answer, True, dict(route='short-native', **audit))
        if not sig:
            complete = bool(tier and (not history) and (alias_margin > 7))
            return (ww, complete, dict(route='upstream' if complete else 'unresolved', **audit))
        regions = sorted({s[0] for s in sig})
        basic = self.quick.measure(raw, ww, regions)
        audit['quick'] = basic
        meter, _ = self.meter_alias.screen([0, len(ww)], ww)
        quick = self.quick.can_clear(basic, tier)
        if alias_margin > 7 and (not history) and quick and (meter[0] > 7):
            return (ww, True, dict(route='quick', **audit))
        shape, gain = self.shape(raw, ww, regions)
        audit['full_path_gain'] = shape
        if alias_margin > 7 and (not history) and quick and (shape < self.path_threshold):
            return (ww, True, dict(route='quick-physical', **audit))
        can_reweight = alias_margin > 7 and (not history) and (0 < tier <= 4) and (min(basic['short_gap'], basic['measured_gap']) > 4 * np.log(0.999 * 15 / 0.001))
        if can_reweight and shape < self.path_threshold + np.log(100.0) and (not (quick and meter[0] <= 7)):
            conditional = self.middle.margins(raw, ww, regions)
            audit['conditional'] = conditional
            if min(conditional['conditional_readout'] + conditional['conditional_direction']) > np.log(100000000.0):
                if basic['readouts'] < 16 and shape < self.path_threshold:
                    return (ww, True, dict(route='complementary', **audit))
                highest = max(regions, key=lambda k: self.c.counts(ww)[k])
                ids = np.flatnonzero(self.gate.region == highest)
                candidates = ids[np.argsort(-gain[ids], kind='stable')[:3]]
                answer, info = self.fast_meter.review(raw, ww, previous, highest, candidates)
                propose(answer)
                audit['all_meter'] = info
                if answer is not None and self.c.effect(answer)[1] == self.c.effect(ww)[1]:
                    return (answer, True, dict(route='all-readouts', **audit))
        answer, ok, info = self.physical.review(raw, ww, previous, sig)
        propose(answer)
        if ok and tier >= 4 and (basic['readouts'] >= 10) and (basic['measured_hits'] >= 6) and (shape >= self.path_threshold):
            models = info.get('site_models', {})
            scores = models.get('combined', {})
            order = sorted(scores, key=lambda w: (-scores[w], w))
            if len(order) >= 2 and self.c.effect(ww)[1] == self.c.effect(answer)[1] == order[0]:
                delta = order[0] ^ order[1]
                if 0 < delta < 512 and delta.bit_count() == 1 and (scores[order[0]] - scores[order[1]] <= np.log(1000000.0)) and (max(models['burst'].values()) - max(models['ordinary'].values()) >= np.log(1000.0)):
                    alternative, evidence = self.active.active_word(raw, ww, answer, sig, delta.bit_length() - 1)
                    info['active_site_evidence'] = evidence
                    if alternative is not None:
                        return (alternative, True, dict(route='active-native-sites', refit=info, **audit))
        return self.finalize_physical(raw, ww, sig, answer, ok, info, audit)

    def finalize_physical(self, raw, ww, sig, answer, ok, info, audit):
        delta = self.c.effect(ww)[1] ^ self.c.effect(answer)[1]
        dense = []
        if delta and delta < 512:
            before = self.c.counts(ww)
            after = self.c.counts(answer)
            dense = [k for k in range(9) if delta & 1 << k and after[k] >= 13 and (after[k] > before[k])]
            if dense:
                info['increased_readouts'] = {k: [int(before[k]), int(after[k])] for k in dense}
        if (not ok or dense) and sig:
            confirmed, evidence = self.disputed.score(raw, ww, answer, sig)
            info['disputed_readout'] = evidence
            if dense or (confirmed is not None and self.c.effect(confirmed)[1] != self.c.effect(answer)[1]):
                candidates = [ww, answer]
                if confirmed is not None:
                    candidates.append(confirmed)
                chosen, decision = self.global_readout.compare_supports(raw, answer, candidates)
                info['particular_readout'] = decision
                return (chosen, 'unresolved' not in decision, dict(route='disputed-readout', refit=info, **audit))
            if confirmed is not None:
                return (confirmed, True, dict(route='disputed-readout', refit=info, **audit))
        return (answer, ok, dict(route='physical', refit=info, **audit))


# Economic pipeline

class RetainedRawRows:

    def __init__(self, full, indices):
        self.positions = np.full(len(full), -1, 'i')
        self.positions[indices] = np.arange(len(indices), dtype='i')
        self.raw = full[indices]

    def __getitem__(self, at):
        key, columns = at if isinstance(at, tuple) else (at, slice(None))
        positions = self.positions[key]
        if np.any(positions < 0):
            raise ValueError('An unretained raw packet was requested after front screening')
        return self.raw[positions, columns]

def collect_front(front, records, guard, alias, trigger, measured_activity=None):
    if front.basis != 'X' or not front.primary.defer_competition:
        raise ValueError('The pipelined X block requires deferred upstream competition')
    args = (records, guard.packed, guard.raw_packed, alias, trigger)
    selector = OverlappedWitnessScreen(*args) if measured_activity is None else OverlappedWitnessScreen(*args, measured_activity)
    try:
        tiers, words, _, trace, _ = streaming_cascade_Cascade.decode(front, records, collect=False, observe_witnesses=selector.observe)
    finally:
        selector.finish()
    requests = front.review_requests
    if np.any((tiers != 0) & ~selector.seen) or any((tiers[i] and i not in selector.supports for i in requests)):
        raise ValueError('An accepted or reviewed upstream witness was lost')
    keys = np.asarray(sorted(set(selector.supports) | set(requests) | set(np.flatnonzero(tiers == 0))), 'i')
    records.full = RetainedRawRows(records.full, keys)
    return (selector, requests, tiers, words, trace)


# Overlap economic screens

class OverlappedWitnessScreen(EconomicWitnessScreen):

    def __init__(self, *args):
        super().__init__(*args)
        self.measured_activity = getattr(self, 'measured_activity', None)
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.pending = deque()
        self.foreground_seconds = 0.0
        self.background_seconds = 0.0

    def calculate(self, keys, rows, sizes, tt, mandatory):
        start = perf_counter()
        ptr = np.r_[0, np.cumsum(sizes)]
        cols = rows[np.arange(rows.shape[1]) < sizes[:, None]]
        before = self.ordinary.screen(ptr, cols, tt)
        concentration = self.concentration.screen(self.records.packed[keys], ptr, cols)
        keep = (before != 0) | (concentration != 0) | mandatory
        if self.measured_activity is None:
            keep[self.threshold_referral(keys, tt)] = True
        else:
            keep |= tt >= 4
        values = [(int(keys[j]), rows[j, :sizes[j]].copy()) for j in np.flatnonzero(keep)]
        return (values, perf_counter() - start)

    def collect_one(self):
        values, wall = self.pending.popleft().result()
        self.supports.update(values)
        self.background_seconds += wall

    def observe(self, ids, padded, lengths, accepted, tiers, requests, conditional):
        start = perf_counter()
        ix = np.flatnonzero(accepted)
        if len(ix):
            keys = np.asarray(ids, 'i')[ix]
            if np.any(self.seen[keys]):
                raise ValueError('An accepted witness was queued twice')
            self.seen[keys] = True
            sizes = np.asarray(lengths, 'i')[ix]
            if sizes.min() < 0 or sizes.max() > padded.shape[1]:
                raise ValueError('Invalid native support length')
            tt = np.full(len(keys), tiers, 'u1') if np.isscalar(tiers) else np.asarray(tiers)[keys]
            mandatory = np.isin(keys, list(requests)) | np.isin(keys, list(conditional)) | (tt == 0)
            rows = padded[ix, :int(sizes.max())]
            if len(self.pending) >= 3:
                self.collect_one()
            self.pending.append(self.pool.submit(self.calculate, keys, rows, sizes, tt, mandatory))
        self.foreground_seconds += perf_counter() - start

    def finish(self):
        start = perf_counter()
        try:
            while self.pending:
                self.collect_one()
        finally:
            self.pool.shutdown(wait=True, cancel_futures=True)
            self.ordinary = None
        self.foreground_seconds += perf_counter() - start

    def decode(self, front, referee):
        import base64, zlib
        if front.basis != 'X' or not getattr(front.primary, 'defer_competition', False):
            raise ValueError('Overlapped screening requires the deferred X cascade')
        try:
            tiers, words, _, trace, _ = streaming_cascade_Cascade.decode(front, self.records, collect=False, observe_witnesses=self.observe)
        finally:
            self.finish()
        if np.any((tiers != 0) & ~self.seen) or any((tiers[i] and i not in self.supports for i in front.review_requests)):
            raise ValueError('An accepted or upstream-reviewed physical witness was lost')
        baseline = referee.apply(referee.review(self.records, front.review_requests), words, self.supports)
        prior = {r['i']: np.frombuffer(zlib.decompress(base64.b64decode(r['columns'], validate=True)), '<i4') for r in baseline['inputs']}
        return (tiers, words, trace, self.supports, prior)


# CPU candidate search

def pack_gpu_front(prepared):
    selector, requests, tiers, words, _ = prepared
    records = selector.records
    supports = selector.supports
    pre = {r['index']: r for r in selector.nominations(tiers, supports)}
    packets = []
    for i in sorted(set(requests) | set(pre)):
        req = requests.get(i)
        x = supports.get(i)
        if x is None and req is None:
            raise ValueError('A regional front witness was lost')
        start = np.asarray(req[1] if x is None else x, '<i4')
        packet = dict(index=int(i), tier=int(tiers[i]), incoming=int(words[i]), raw=records.full[i].tobytes(), correction=start.tobytes(), previous=None, had_support=x is not None)
        if req is None:
            packet.update(pre[i])
        else:
            packet['upstream'] = dict(region=int(req[0]), witness=np.asarray(req[1], '<i4').tobytes(), options=tuple((v.item() if isinstance(v, np.generic) else v for v in req[2:])), guarded=hasattr(requests, 'tiers'), collect=getattr(requests, 'collect', False))
        packets.append(packet)
    return packets

def apply_upstream(model, p):
    import base64
    import zlib
    request = p['upstream']
    tier = np.array([p['tier']], 'u1')
    original = np.array([p['incoming']], '<u8')
    raw = np.unpackbits(np.frombuffer(p['raw'], 'u1'), count=model.paths.graph.shape[0], bitorder='little')
    selected = np.packbits(raw[model.c.selected], bitorder='little')
    records = Records(selected[None, :], len(model.c.selected))
    rr = ReviewRequests(tier, request['collect']) if request['guarded'] else {}
    rr[0] = (request['region'], np.frombuffer(request['witness'], '<i4'), *request['options'])
    supports = {0: np.frombuffer(p['correction'], '<i4')} if p['had_support'] else {}
    referee = Referee()
    prior = referee.apply(referee.review(records, rr), original, supports)
    if 0 not in supports:
        if tier[0]:
            raise ValueError('An accepted upstream result has no physical witness')
        raise ValueError('An unresolved upstream request lacks a returnable correction')
    x = np.asarray(supports[0], '<i4')
    if model.c.effect(x) != (selected.tobytes(), int(original[0])):
        raise ValueError('CPU correction fails the detector or logical parity check')
    inputs = prior['inputs']
    prev = zlib.decompress(base64.b64decode(inputs[0]['columns'], validate=True)) if inputs else None
    return dict(index=p['index'], tier=int(tier[0]), incoming=int(original[0]), raw=p['raw'], correction=x.tobytes(), previous=prev)


# Local review

@lru_cache(maxsize=1)
def regional_model(serialized):
    manifest = json.loads(serialized)
    spec = manifest['spec']
    pins = manifest['graphs']
    root = Path(__file__).resolve().parent / 'models'
    if hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest() != manifest['key']:
        raise ValueError('Decoder specification checksum mismatch')
    sha = lambda f: hashlib.sha256(f.read_bytes()).hexdigest()
    directory = ART / 'decoding/X'
    graph = directory / 'selected_graph/sparse_matrices.npz'
    meta = graph.with_name('compact_metadata.npz')
    if sha(graph) != pins['selected_graph'] or sha(meta) != pins['selected_metadata']:
        raise ValueError('Incorrect X decoding graph')
    full = directory / 'full_graph'
    for filename, expected in pins['full_graph'].items():
        if sha(full / filename) != expected:
            raise ValueError('Incorrect full-record measurement graph')
    base = GuardedXRuntime(root, graph, meta, full, mode='physical-word')
    model = EconomicRegionalReview(base, root, spec['directions'], spec['trigger'])
    return model

def review_referrals(records, manifest):
    model = regional_model(json.dumps(manifest, sort_keys=True))
    selected = model.c.selected
    nrows = model.paths.graph.shape[0]
    out = []
    for r in records:
        if 'upstream' in r:
            r = apply_upstream(model, r)
        raw = np.unpackbits(np.frombuffer(r['raw'], 'u1'), bitorder='little', count=nrows)
        w = np.frombuffer(r['correction'], '<i4')
        prior = None if r['previous'] is None else np.frombuffer(r['previous'], '<i4')
        target = np.packbits(raw[selected], bitorder='little').tobytes()
        if model.c.effect(w) != (target, r['incoming']):
            raise ValueError('Incoming witness fails the circuit equations')
        nominated = model.nomination(raw, w, r['tier'])
        if 'regions' in r and (sorted({s[0] for s in nominated[0]}) != r['regions'] or list(nominated[1:]) != [r['alias_margin'], r['alias_path'], r['threshold_referral']]):
            raise ValueError('Numerical screens differ from GPU witness collection')
        if 'measured_paths' in r:
            expected = model.measured.activity.nominations(raw, model.c.counts(w), r['tier'], model.quick.pure, w)
            if [tuple(v) for v in r['measured_paths']] != expected:
                raise ValueError('Streamed readout concentrations disagree with the CPU geometry')
        proposal, ok, _ = model.review(raw, w, prior, r['tier'], nominated)
        syndrome, word = model.c.effect(proposal)
        if syndrome != target:
            raise ValueError('Invalid resulting selected witness')
        out.append(dict(index=r['index'], complete=bool(ok), word=word, input_tier=r['tier'],
                        columns=np.asarray(proposal, '<i4').tobytes()))
    return out


# Interface

def predict(records, directory, basis):
    graph = directory / 'selected_graph/sparse_matrices.npz'
    meta = graph.with_name('compact_metadata.npz')
    with np.load(meta) as data:
        selected = data['selected_detector_indices']
    root = Path(__file__).resolve().parent / 'models'
    with np.load(root / 'X_meter.npz') as data:
        meter = data['measurement_columns']
    guard = GuardedXRuntime(root, graph, meta, directory / 'full_graph', mode='physical-word')
    with np.load(root / 'packed-short-aliases-compiled-words.npz') as data:
        aliases = PackedAliasScreen(data)
    with np.load(root / 'X_measurement_activity.npz') as data:
        activity = MeasuredPathActivity(data, guard.circuit)
    manifest = json.loads((root / 'manifest.json').read_text())
    front = Economy(basis, graph, meter)
    front.primary.defer_competition = basis == 'X'
    for start in range(0, len(records), 262144):
        bits = records[start:start + 262144]
        packed = pack_detector_columns(bits, selected)
        packet = FullRecords(packed, len(selected), np.packbits(bits, axis=1, bitorder='little'), bits.shape[1])
        prepared = collect_front(front, packet, guard, aliases, manifest['spec']['trigger'], activity)
        _, _, tiers, words, _ = prepared
        referrals = pack_gpu_front(prepared)
        if referrals:
            rows = review_referrals(referrals, manifest)
            if [row['index'] for row in rows] != [p['index'] for p in referrals]:
                raise ValueError('Missing or reordered regional decision')
            for row in rows:
                i = row['index']
                columns = np.frombuffer(row['columns'], '<i4')
                if guard.circuit.effect(columns) != (packed[i].tobytes(), row['word']):
                    raise ValueError('Invalid returned physical correction')
                tiers[i] = row['input_tier'] or 6 if row['complete'] else 0
                words[i] = row['word']
        yield (tiers, words)
