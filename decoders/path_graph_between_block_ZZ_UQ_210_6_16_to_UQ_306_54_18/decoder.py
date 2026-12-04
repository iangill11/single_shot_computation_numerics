"""Joint ZZ surgery between the receiver and processor."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from scipy.sparse import csc_matrix
from scipy.sparse import csr_matrix
from scipy.special import expit
import ctypes
import hashlib, subprocess, tempfile
import cupy as cp
import cupyx.scipy.sparse as csp
import json
import numpy as np
import scipy.sparse as sp
import time



# Impl fast

class Candidate:

    def __init__(self, basis, space, options):
        self.batch = options.get('batch', 4096)
        self.opts = options
        with np.load(space / f'{basis}_graph.npz') as g:
            self.h = sparse(g, 'h')
            self.l = sparse(g, 'l')
            prob = g['probabilities']
        self.m, self.n = self.h.shape
        self.weights = np.log((1 - prob) / prob).astype('f')
        masks = np.zeros(self.n, '<u8')
        for i, row in enumerate(self.l.tocsr()):
            masks[row.indices] |= np.uint64(1 << i)
        self.masks = masks
        self.sel = np.load(space / f'{basis}_transfer.npz')['selected']
        self.meter = Meter(np.load(space / f'{basis}_transfer.npz'), self.weights, masks)
        lib = self.meter.lib
        P, I = (ctypes.c_void_p, ctypes.c_int)
        lib.fixed_geometry.argtypes = [P, I] + [P] * 7 + [I, I]
        lib.check_words.argtypes = [I, I] + [P] * 18
        self.routes = (np.zeros(self.n + 1, 'i'), np.empty(0, 'i'), np.empty(0, 'f'), np.zeros(self.n, 'u1'), np.zeros(9, 'f'), np.ones(9, 'f'))
        mod = cp.RawModule(code=kernel_text('impl_fast.cu'), options=('--std=c++11',))
        self.screen = mod.get_function('screen')
        self.rescreen = mod.get_function('rescreen')
        self.infer = mod.get_function('infer')
        self.cap = options.get('cap', 2048)
        self.edgecap = options.get('edges', 12500)
        self.memory = 4 * (3 * self.m + 1 + 2 * self.cap + self.edgecap)
        self.infer.max_dynamic_shared_size_bytes = self.memory
        prior = np.rint(self.weights * 128).astype('i2')
        phi = np.rint(65536 * -np.log(np.tanh(np.maximum(np.arange(4097) / 128, 1e-06) / 2))).astype('i')
        raw = np.arange(4096, dtype=np.uint32) + (127 << 7) << 16
        x = (raw + 32768).view('f').astype(float) / 65536
        inv = np.rint(np.minimum(32, -np.log(np.tanh(x / 2))) * 128).astype('i2')
        self.hp, self.hi, self.prior, self.field, self.phi, self.inv = map(cp.asarray, (self.h.indptr, self.h.indices, prior, (self.h @ phi[prior]).astype('i'), phi, inv))
        alternate = prior.copy()
        alternate[self.sel] = np.rint(alternate[self.sel] * options.get('alt_meter', 1.13)).astype('i2')
        self.altprior = cp.asarray(alternate)
        self.altfield = cp.asarray((self.h @ phi[alternate]).astype('i'))
        self.altorder = cp.asarray(np.random.default_rng(49146).permutation(self.m).astype('i'))
        self.altdust = cp.asarray([0.9, 0.62, 0.4, 0.23, 0.13, 0.08, 0.045, 0.025, 0.017, 0.011, 0.007, 0.004], dtype='f')
        self.chk = cp.asarray(np.rint(128 * 2 * np.arctanh(np.exp(self.h @ np.log1p(-2 * prob)))).astype('i2'))
        self.order = cp.asarray(np.random.default_rng(14262).permutation(self.m).astype('i'))
        self.dust = cp.asarray(options.get('dust', [1.0, 0.6, 0.32, 0.16, 0.08, 0.04, 0.025, 0.018]), dtype='f')
        self.threads = options.get('threads', 4)

    def decode(self, s):
        return self.propose(s)

    def propose(self, s, residual=None):
        B = len(s)
        u = np.int32
        m, n = (self.m, self.n)
        sy = cp.asarray(s, order='C', dtype='u1')
        signed = cp.ascontiguousarray((1 - 2 * sy.T.astype('i2')) * self.chk[:, None])
        counts = cp.zeros(B, 'i')
        pool = cp.empty((B, self.cap), 'i')
        if residual is None:
            self.screen(((B + 31) // 32, (n + 7) // 8), (256,), (self.hp, self.hi, self.prior, signed, u(B), u(n), u(round(128 * self.opts.get('cut', 6.4))), u(self.cap), counts, pool))
            prior, field, order, dust = (self.prior, self.field, self.order, self.dust)
        else:
            sr = cp.ascontiguousarray((1 - 2 * cp.asarray(residual.T, dtype='i2')) * self.chk[:, None])
            self.rescreen(((B + 31) // 32, (n + 7) // 8), (256,), (self.hp, self.hi, self.prior, signed, sr, u(B), u(n), u(round(128 * self.opts.get('retry_cut', 7.1))), u(round(128 * self.opts.get('res_cut', 6.8))), u(self.cap), counts, pool))
            prior, field, order, dust = (self.altprior, self.altfield, self.altorder, self.altdust)
        base = cp.empty((B, 512), 'i')
        lens = cp.empty(B, 'i')
        rem = cp.empty((B, 161), 'i')
        nr = cp.empty(B, 'i')
        edges = cp.empty(B, 'i')
        ranks = cp.full((B, self.cap), 32767, 'i2')
        self.infer((B,), (256,), (self.hp, self.hi, prior, field, self.phi, self.inv, order, sy, counts, pool, u(m), u(self.cap), u(self.edgecap), u(self.opts.get('layers', 5)), u(len(dust)), base, lens, rem, nr, dust, edges, ranks), shared_mem=self.memory)
        raw = base.get()
        nw = lens.get()
        rv = rem.get()
        ns = nr.get()
        nw[nw < 0] = 512
        out = np.empty((B, 512), 'i')
        length = np.full(B, -1, 'i')
        change = np.zeros(B, 'i')
        self.meter.lib.fixed_geometry(self.meter.model, B, *(x.ctypes.data for x in (raw, nw, rv, ns, out, length, change)), self.opts.get('maxdelta', 10), self.threads)
        valid = np.zeros(B, 'i')
        pred = np.zeros(B, '<u8')
        cost = np.zeros(B, 'f')
        peak = np.zeros(B, 'f')
        met = np.zeros(B, 'i')
        self.meter.lib.check_words(B, m, *(x.ctypes.data for x in (s, length, out, self.h.indptr, self.h.indices, self.weights, self.masks, *self.routes, pred, cost, peak, met, valid)))
        if np.any((length >= 0) != (valid == 1)):
            raise ValueError('Original H rejected a completed witness')
        self.last = (out, length, cost, change, ns)
        self.raw = (raw, nw, rv, ns)
        self.pool_scores = (pool, ranks)
        return (valid.astype('u1'), pred)


# Impl cascade

class Refined(Candidate):

    def __init__(self, basis, space, options):
        super().__init__(basis, space, options)
        self.basis = basis
        self.red = np.load(space / f'{basis}_rows.npz')['rows']
        self.graphs = [self.h.tocsr(), self.h[self.red].tocsr()]
        self.models = {}
        self.cpu = library('affine.cpp', 'listfit.cpp')
        I, P = (ctypes.c_int, ctypes.c_void_p)
        self.cpu.fit_batch.argtypes = [I, I, P, P, P, I, P, I, I, P, P, P, P, I]
        self.cap_review = 64
        self.shape = self.h.shape
        self.micro = self.batch
        self.batch = options.get('pool', 65536)

    def validate(self, s, ws, ns):
        n = len(s)
        p = np.zeros(n, '<u8')
        cost = np.zeros(n, 'f')
        ok = np.zeros(n, 'i')
        scratch = np.zeros(n, 'f')
        mt = np.zeros(n, 'i')
        self.meter.lib.check_words(n, self.m, *(a.ctypes.data for a in (s, ns, ws, self.h.indptr, self.h.indices, self.weights, self.masks, *self.routes, p, cost, scratch, mt, ok)))
        return (ok.astype(bool), p, cost)

    def fit(self, s, ranks):
        n = len(s)
        w = np.zeros((n, 512), 'i')
        lens = np.full(n, -1, 'i')
        mode = np.zeros(n, 'i')
        a = lambda x: x.ctypes.data
        self.cpu.fit_batch(*self.shape, a(self.h.indptr), a(self.h.indices), a(self.weights), n, a(s), ranks.shape[1], ranks.shape[2], a(ranks), a(w), a(lens), a(mode), self.threads)
        return (w, lens)

    def review(self, s, level):
        specs = [(0, 7, 6, 2.0, 0, 1.0), (1, 13, 9, 2.7, 243, 1.18), (0, 23, 14, 3.3, 819, 1.85), (1, 38, 17, 3.8, 3147, 1.35), (0, 68, 24, 4.0, 7493, 2.5)]
        view, it, sp, tau, order, f = specs[level]
        if level not in self.models:
            weights = self.weights.copy()
            weights[self.sel] *= f
            self.models[level] = Bundle(self.graphs[view], weights, ('review', it, sp, tau, order, self.cap_review), True)
        model = self.models[level]
        B = len(s)
        model.synd[:, :B] = cp.asarray((s[:, self.red] if view else s).T)
        model.graph.launch()
        post = model.state[-1].transpose(0, 2, 1).reshape(self.cap_review, -1)[:B]
        width = 1250
        r = cp.argpartition(post, width, axis=1)[:, :width]
        values = cp.take_along_axis(post, r, axis=1)
        ordered = cp.take_along_axis(r, cp.argsort(values, axis=1), axis=1).astype('i').get()
        neg = cp.sum(post < 0, axis=1).astype('i').get()
        lens = neg.copy()
        lens[neg >= 512] = -1
        words = np.ascontiguousarray(ordered[:, :512])
        exact, p, cost = self.validate(s, words, lens)
        need = np.flatnonzero(~exact)
        if len(need):
            w, nw = self.fit(s[need], np.ascontiguousarray(ordered[need, None, :]))
            valid, pred, weights = self.validate(s[need], w, nw)
            if np.any((nw >= 0) != valid):
                raise ValueError('Ordered-statistics witness failed full H')
            words[need], lens[need], p[need], cost[need], exact[need] = (w, nw, pred, weights, valid)
        return (words, lens, p, cost, exact, ordered)

    def early(self, s):
        tier, pred = self.propose(s)
        w, lens, cost, change, res = self.last
        best = cost.copy()
        best[lens < 0] = np.inf
        maxcost = self.opts.get('risk', 330)
        active = np.flatnonzero((tier == 0) | (cost > maxcost) | (change > self.opts.get('changes', 7)))
        tier[active] = 0
        ever_conflict = np.zeros(len(s), bool)
        last = np.full(len(s), np.uint64(18446744073709551615), '<u8')
        count = np.zeros(len(s), 'u1')
        count[lens >= 0] = 1
        last[lens >= 0] = pred[lens >= 0]
        if self.opts.get('adaptive', True) and len(active):
            _, _, rem, nrem = self.raw
            residual = np.zeros((len(active), self.m), 'u1')
            mask = (np.arange(160)[None, :] < nrem[active, None]) & (nrem[active, None] <= 160)
            hits, positions = np.nonzero(mask)
            residual[hits, rem[active[hits], positions]] = 1
            valid, pp = self.propose(s[active], residual)
            ww, nn, cc, dc, _ = self.last
            previous = lens[active] >= 0
            exact = valid > 0
            agree = previous & (pred[active] == pp)
            ever_conflict[active] |= exact & previous & ~agree
            take = exact & (cc < best[active])
            keys = active[take]
            w[keys] = ww[take]
            lens[keys] = nn[take]
            pred[keys] = pp[take]
            best[keys] = cc[take]
            last[active[exact]] = pp[exact]
            count[active[exact]] = 1 + agree[exact].astype('u1')
            accept = exact & ~ever_conflict[active] & (cc <= maxcost) & (dc <= 7)
            tier[active[accept]] = 7
            if self.opts.get('short_osd', True) and np.any(~accept):
                ix = np.flatnonzero(~accept)
                ids = active[ix]
                gpu_pool, score = self.pool_scores
                arr = score[ix]
                width = min(1250, self.cap)
                ranked = cp.argsort(arr, axis=1)[:, :width]
                values = cp.take_along_axis(arr, ranked, axis=1)
                columns = cp.where(values < 32767, cp.take_along_axis(gpu_pool[ix], ranked, axis=1), -1).astype('i').get()
                wo, no = self.fit(s[ids], np.ascontiguousarray(columns[:, None, :]))
                vo, po, co = self.validate(s[ids], wo, no)
                if np.any((no >= 0) != vo):
                    raise ValueError('Shortlist OSD failed original H')
                previous = lens[ids] >= 0
                agree = previous & (pred[ids] == po)
                ever_conflict[ids] |= vo & previous & ~agree
                take = vo & (co < best[ids])
                k = ids[take]
                w[k], lens[k], pred[k], best[k] = (wo[take], no[take], po[take], co[take])
                last[ids[vo]] = po[vo]
                count[ids[vo]] = 1 + agree[vo].astype('u1')
                settled = vo & ~ever_conflict[ids] & (co <= maxcost)
                tier[ids[settled]] = 8
                accept[ix[settled]] = True
            active = active[~accept]
        return (tier, pred, w, lens, best, ever_conflict, last, count)

    def decode(self, s):
        parts = [self.early(s[j:j + self.micro]) for j in range(0, len(s), self.micro)]
        tier, pred, w, lens, best, ever_conflict, last, count = (np.concatenate(a) for a in zip(*parts))
        del parts
        maxcost = self.opts.get('risk', 330)
        active = np.flatnonzero(tier == 0)
        for level in range(self.opts.get('levels', 5)):
            if not len(active):
                break
            for lo in range(0, len(active), self.cap_review):
                ids = active[lo:lo + self.cap_review]
                ww, nn, pp, cc, ok, _ = self.review(s[ids], level)
                old = count[ids] > 0
                agree = old & (pp == last[ids])
                ever_conflict[ids] |= ok & old & ~agree
                take = ok & (cc < best[ids])
                ii = ids[take]
                pred[ii] = pp[take]
                w[ii] = ww[take]
                lens[ii] = nn[take]
                best[ii] = cc[take]
                last[ids[ok]] = pp[ok]
                count[ids[ok]] = np.where(agree[ok], count[ids[ok]] + 1, 1)
                easy = (cc < maxcost) & ~ever_conflict[ids]
                settled = ok & (pp == pred[ids]) & (easy & (level == 0) | (count[ids] >= 2) & ~ever_conflict[ids] & (cc < maxcost + 35))
                if level == 4 and (not self.opts.get('joint_review', False)):
                    settled = np.isfinite(best[ids])
                tier[ids[settled]] = 2 + level
            active = active[tier[active] == 0]
        self.last = (w, lens, best, None, None)
        return (tier, pred)


# Impl stage

class Stages(Refined):

    def __init__(self, b, space, opts):
        super().__init__(b, space, opts)
        self.space = space
        self.correlated = None
        self.routed = 0
        self.disagreements = 0
        self.original = Incremental('physical_' + b, space / f'{b}_graph.npz', None)

    def decode(self, s):
        if self.opts.get('primary') == 'prefilter':
            return self.prefilter(s)
        if self.opts.get('primary') == 'incremental':
            return self.incremental_first(s)
        if self.opts.get('primary') == 'screen':
            return super().decode(s)
        parts = [self.early(s[j:j + self.micro]) for j in range(0, len(s), self.micro)]
        t, p, w, ln, cost, conflict, _, _ = (np.concatenate(a) for a in zip(*parts))
        del parts
        ids = np.flatnonzero(t == 0)
        cut = self.opts.get('risk', 330)
        for lo in range(0, len(ids), self.original.batch):
            k = ids[lo:lo + self.original.batch]
            ok, pp, *_ = self.original.decode(s[k])
            ww, nn = self.original.last_words
            _, _, cc, _, _, change, _ = self.original.last
            ok = ok > 0
            agree = (ln[k] >= 0) & (p[k] == pp)
            conflict[k] |= ok & (ln[k] >= 0) & ~agree
            take = ok & (cc < cost[k])
            dst = k[take]
            w[dst] = ww[take]
            ln[dst] = nn[take]
            p[dst] = pp[take]
            cost[dst] = cc[take]
            done = ok & ~conflict[k] & (cc <= cut) & ((change <= 8) | agree)
            t[k[done]] = 9
        for level in range(self.opts.get('reviews', 2)):
            ids = np.flatnonzero(t == 0)
            for lo in range(0, len(ids), self.cap_review):
                k = ids[lo:lo + self.cap_review]
                ww, nn, pp, cc, ok, _ = self.review(s[k], level)
                agree = (ln[k] >= 0) & (p[k] == pp)
                conflict[k] |= ok & (ln[k] >= 0) & ~agree
                take = ok & (cc < cost[k])
                dst = k[take]
                w[dst], ln[dst], p[dst], cost[dst] = (ww[take], nn[take], pp[take], cc[take])
                done = ok & ~conflict[k] & (cc <= cut + 10)
                t[k[done]] = 2 + level
        self.last = (w, ln, cost, None, None)
        return (t, p)

    def prefilter(self, s):
        """Accept low-cost exact words, then run the complete cascade on the other shots."""
        count = len(s)
        words = np.empty((count, 512), 'i')
        length = np.full(count, -1, 'i')
        cost = np.full(count, np.inf, 'f')
        pred = np.zeros(count, '<u8')
        tier = np.zeros(count, 'u1')
        for lo in range(0, count, self.micro):
            sl = slice(lo, min(lo + self.micro, count))
            ok, first = self.propose(s[sl])
            ww, nn, cc, change, _ = self.last
            accepted = (ok > 0) & (cc <= self.opts.get('quick_risk', 300)) & (change <= 4)
            words[sl], length[sl], cost[sl], pred[sl] = (ww, nn, cc, first)
            tier[sl] = accepted
        ids = np.flatnonzero(tier == 0)
        if len(ids):
            secondary, pr = self.incremental_first(s[ids])
            ww, nn, cc, _, _ = self.last
            different = (length[ids] >= 0) & (nn >= 0) & (pred[ids] != pr)
            secondary[different] = 0
            keep = (length[ids] >= 0) & ((nn < 0) | (cost[ids] < cc))
            take = ~keep
            dst = ids[take]
            words[dst], length[dst], cost[dst], pred[dst] = (ww[take], nn[take], cc[take], pr[take])
            tier[ids] = secondary
        self.last = (words, length, cost, None, None)
        return (tier, pred)

    def incremental_first(self, s):
        count = len(s)
        cut = self.opts.get('risk', 330)
        w = np.empty((count, 512), 'i')
        ln = np.full(count, -1, 'i')
        p = np.zeros(count, '<u8')
        cost = np.full(count, np.inf, 'f')
        t = np.zeros(count, 'u1')
        conflict = np.zeros(count, bool)
        for lo in range(0, count, self.original.batch):
            sl = slice(lo, min(lo + self.original.batch, count))
            ok, pr, *_ = self.original.decode(s[sl])
            ww, nn = self.original.last_words
            _, _, cc, _, _, change, _ = self.original.last
            w[sl], ln[sl], p[sl] = (ww, nn, pr)
            cost[sl] = np.where(ok > 0, cc, np.inf)
            t[sl] = np.where((ok > 0) & (cc <= cut) & (change <= 8), 9, 0)
        active = np.flatnonzero(t == 0)
        for lo in range(0, len(active), self.micro):
            k = active[lo:lo + self.micro]
            et, pp, ww, nn, cc, cl, _, _ = self.early(s[k])
            both = (ln[k] >= 0) & (nn >= 0)
            agree = both & (pp == p[k])
            conflict[k] |= cl | both & ~agree
            best = (nn >= 0) & (cc < cost[k])
            dst = k[best]
            w[dst], ln[dst], cost[dst], p[dst] = (ww[best], nn[best], cc[best], pp[best])
            done = ~conflict[k] & ((et > 0) & (cost[k] <= cut) | agree & (cost[k] <= cut + 50))
            t[k[done]] = 11
        for level in range(self.opts.get('reviews', 3)):
            active = np.flatnonzero(t == 0)
            for lo in range(0, len(active), self.cap_review):
                k = active[lo:lo + self.cap_review]
                ww, nn, pp, cc, valid, _ = self.review(s[k], level)
                both = (ln[k] >= 0) & valid
                agree = both & (p[k] == pp)
                conflict[k] |= both & ~agree
                best = valid & (cc < cost[k])
                dst = k[best]
                w[dst], ln[dst], cost[dst], p[dst] = (ww[best], nn[best], cc[best], pp[best])
                accept = valid & ~conflict[k] & ((cc <= cut + 10) | agree & (cost[k] <= cut + 70))
                t[k[accept]] = 2 + level
        self.last = (w, ln, cost, None, None)
        return (t, p)

    def decode_full(self, s, packed):
        t, p = self.decode(s)
        w, ln, cost, _, _ = self.last
        ids = np.flatnonzero(t == 0)
        if len(ids) and self.correlated is None:
            self.correlated = Correlated(self.basis, self.space, self)
        for lo in range(0, len(ids), 32):
            k = ids[lo:lo + 32]
            full = np.unpackbits(packed[k], axis=1, bitorder='little')
            words, pp, classes, gaps = self.correlated.decode(s[k], full, w[k], ln[k])
            self.routed += len(k)
            self.disagreements += int(np.sum(classes > 1))
            for i, v in enumerate(k):
                answer = words[i]
                pr = pp[i]
                if self.opts.get('cpu_margin', 0) > 0 and gaps[i] < self.opts['cpu_margin']:
                    answer, pr, _ = self.correlated.cpu.solve(s[v], full[i], answer)
                if len(answer) > 512:
                    continue
                w[v, :len(answer)] = answer
                ln[v] = len(answer)
                p[v] = pr
                t[v] = 10
            ok, replayed, _ = self.validate(s[k], w[k], ln[k])
            if not np.all(ok[t[k] > 0]) or np.any(replayed[t[k] > 0] != p[k][t[k] > 0]):
                raise ValueError('Correlated witness failed the protected H/L check')
        return (t, p)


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

class Joint:

    def __init__(self, folder, b):
        from scipy.sparse import csc_matrix
        with np.load(folder / f'{b}_graph.npz') as g:
            mat = lambda key: csc_matrix(tuple((g[key + '_' + x] for x in ('data', 'indices', 'indptr'))), shape=g[key + '_shape'])
            self.h, self.l = (mat('h'), mat('l'))
            p = g['probabilities']
        self.weights = np.log((1 - p) / p)
        z = dict(np.load(folder / f'{b}_opposite.npz'))
        used = z['selected'] >= 0
        self.group, self.sel, self.fp = (z['group'][used], z['selected'][used], z['full_probability'][used])
        self.comp = z['rows']
        h2 = csc_matrix((np.ones(len(z['indices']), 'u1'), z['indices'], z['ptr']), shape=(len(self.comp), len(z['priors'])))[:, 1:]
        self.prob = z['priors'][1:]
        self.weights2 = np.log((1 - self.prob) / self.prob)
        self.red = np.load(folder / f'{b}_rows.npz')['rows']
        self.op = Serial(h2)
        self.protected = [Serial(self.h), Serial(self.h[self.red])]
        self.dll = native()

    def osd(self, s, w, score):
        order = np.argsort(np.abs(score), kind='stable').astype('i')
        word = np.empty(self.h.shape[1], 'u1')
        args = (self.h.indptr, self.h.indices, s, order, (score < 0).astype('u1'), np.ascontiguousarray(w, 'f'))
        ok = self.dll.osd(*self.h.shape, *(v.ctypes.data for v in args), 240, word.ctypes.data)
        if not ok or not np.array_equal(self.h @ word & 1, s):
            raise ValueError('OSD failed the original detector equations')
        return np.flatnonzero(word).astype('i')

    def prior(self, other, scale):
        p = expit(-self.weights2 + np.clip(scale * (self.weights2 - other), -18, 18))
        cond = np.clip(np.bincount(self.sel, weights=self.fp * np.r_[1.0, p / self.prob][self.group], minlength=self.h.shape[1]), 1e-08, 0.995)
        return np.log((1 - cond) / cond)

    def proposals(self, s, full, rounds=4):
        so = full[self.comp]
        proposals = []
        scores = []
        for j in range(rounds):
            if j % 2 == 0:
                _, other, _ = self.op.run(so, self.weights2, (0, 521, 1902)[j // 2 % 3], it=18 + j * 2, sp=13, damp=1)
            w = self.prior(other, (0.85, 0.53, 0.93, 0.66, 0.98, 0.4)[j % 6])
            view = j % 2
            sign = s[self.red] if view else s
            ok, score, x = self.protected[view].run(sign, w, (0, 1235, 4156, 6561, 6291, 844)[j % 6], it=32 + j * 5, sp=18, damp=1 + j % 3)
            scores.append((w, score))
            if not ok and np.array_equal(self.h @ x & 1, s):
                proposals.append((np.flatnonzero(x).astype('i'), w))
        return (proposals, scores)

    def solve(self, s, full, incumbent=None):
        proposals, scores = self.proposals(s, full, rounds=4)
        bank = [w for w, _ in proposals]
        if incumbent is not None and len(incumbent):
            bank.append(incumbent)

        def word(x):
            u = np.asarray(self.l[:, x].sum(axis=1)).ravel().astype('u1') & 1
            return int.from_bytes(np.packbits(u, bitorder='little'), 'little')
        for w, score in scores:
            hard = (score < 0).astype('u1')
            if not np.array_equal(self.h @ hard & 1, s):
                bank.append(self.osd(s, w, score))
        reference = 0.18 * self.weights + 0.48 * scores[0][0] + 0.34 * scores[2][0]
        best = min(bank, key=lambda x: (float(reference[x].sum()), tuple(x)))
        if not np.array_equal(np.asarray(self.h[:, best].sum(axis=1)).ravel().astype('u1') & 1, s):
            raise ValueError('Joint correction failed the original H')
        return (best, word(best), len(set((word(v) for v in bank))))


# Color bp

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


# Impl correlated

class PerShotBP(Bundle):

    def __init__(self, h, weights, spec):
        super().__init__(h, weights, spec, True)
        _, iters, sp, tau, _, cap = spec
        ptr, col, order, _, msg, post = self.state
        self.input = cp.zeros_like(post)
        kernel = kernels(True)
        n = h.shape[1]
        E = h.nnz
        starts = np.r_[0, np.cumsum(self.schedule)[:-1]].astype('i')
        stream = cp.cuda.Stream(non_blocking=True)
        cp.cuda.Stream.null.synchronize()
        with stream:
            stream.begin_capture()
            cp.copyto(post, self.input)
            msg.fill(0)
            for j in range(iters):
                sweep = kernel['sum_product' if j < sp else 'min_sum']
                alpha = np.float32(0.99 * (1 - np.exp(-(j + 1) / tau)))
                for begin, count in zip(starts, self.schedule):
                    sweep((int(count), cap // 32), (32, 16), (ptr, col, order, self.synd, begin, np.int32(n), np.int32(E), np.int32(cap), alpha, msg, post))
            self.graph = stream.end_capture()

class Correlated:

    def __init__(self, b, folder, primary):
        self.cpu = Joint(folder, b)
        self.primary = primary
        self.cap = 32
        j = self.cpu
        self.w = cp.asarray(j.weights2, dtype='f')
        self.p = cp.asarray(j.prob, dtype='f')
        self.map = csp.csr_matrix(csr_matrix((j.fp.astype('f'), (j.sel, j.group)), shape=(j.h.shape[1], len(j.prob) + 1)))
        self.other = {}
        self.protected = {}
        self.original = cp.asarray(j.weights, dtype='f')

    def decode(self, s, full, incumbents, lengths):
        j = self.cpu
        B = len(s)
        so = full[:, j.comp]
        proposals = [[row[:n].copy()] if n >= 0 else [] for row, n in zip(incumbents, lengths)]
        references = []
        n = j.h.shape[1]
        specs = [(0, 0.85, 12, 10, 0), (1, 0.54, 17, 12, 149), (0, 0.96, 23, 15, 475), (1, 0.68, 28, 18, 715)]
        for k, (view, f, it, sp, order) in enumerate(specs):
            pair = k // 2
            if k % 2 == 0:
                if pair not in self.other:
                    self.other[pair] = Bundle(j.op.h, j.weights2.astype('f'), ('other', 12 + pair * 9, 10 + pair * 4, 2.4, pair * 873, self.cap), True)
                alt = self.other[pair]
                alt.synd[:, :B] = cp.asarray(so.T)
                alt.graph.launch()
                opp = alt.state[-1].transpose(0, 2, 1).reshape(self.cap, -1)
                delta = cp.clip(self.w[None, :] - opp, -30, 30)
            ratio = 1.0 / (1.0 + cp.exp(self.w[None, :] - cp.clip(delta * f, -18, 18))) / self.p
            values = cp.ascontiguousarray(cp.concatenate((cp.ones((self.cap, 1), dtype='f'), ratio), axis=1).T)
            cond = cp.clip(self.map @ values, 1e-08, 0.995)
            wt = cp.log((1 - cond) / cond).T
            if k in (0, 2):
                references.append(wt[:B].get())
            if k not in self.protected:
                self.protected[k] = PerShotBP(j.protected[view].h, j.weights.astype('f'), ('conditional', it, sp, 2.6, order, self.cap))
            main = self.protected[k]
            main.input[...] = wt.reshape(self.cap // 32, 32, n).transpose(0, 2, 1)
            main.synd[:, :B] = cp.asarray((s[:, j.red] if view else s).T)
            main.graph.launch()
            scores = main.state[-1].transpose(0, 2, 1).reshape(self.cap, -1)[:B].get()
            cond_host = wt[:B].get()
            for i, sc in enumerate(scores):
                w = np.flatnonzero(sc < 0).astype('i')
                if not np.array_equal(np.asarray(j.h[:, w].sum(axis=1)).ravel().astype('u1') & 1, s[i]):
                    w = j.osd(s[i], cond_host[i], sc)
                proposals[i].append(w)
        refs = 0.18 * j.weights[None, :] + 0.48 * references[0] + 0.34 * references[1]
        answer = []
        classes = []
        pred = []
        gaps = []
        for i, orders in enumerate(proposals):
            byword = {}
            for w in orders:
                bits = np.asarray(j.l[:, w].sum(axis=1)).ravel().astype('u1') & 1
                word = int.from_bytes(np.packbits(bits, bitorder='little'), 'little')
                score = float(refs[i, w].sum())
                if word not in byword or score < byword[word][0]:
                    byword[word] = (score, w)
            rank = sorted(byword, key=lambda v: (byword[v][0], v))
            best = byword[rank[0]][1]
            answer.append(best)
            pred.append(rank[0])
            classes.append(len(rank))
            gaps.append(byword[rank[1]][0] - byword[rank[0]][0] if len(rank) > 1 else float('inf'))
        return (answer, np.asarray(pred, '<u8'), np.asarray(classes), np.asarray(gaps))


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


# Native

@lru_cache(None)
def kernel_text(name):
    """Select one CUDA translation unit for CuPy's run-time compiler."""
    return '#define UNIT_' + Path(name).stem + """
""" + Path(__file__).with_name('messages.cu').read_text()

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


# Engine

class Decoder:

    def __init__(self, basis, cap=18000, batch=128, graph=None, meter=None):
        self.basis = basis
        self.cap = cap
        self.batch = batch
        with np.load(graph or engine_HERE / 'data' / f'{basis}_graph.npz') as z:
            h, l = (sparse(z, 'h'), sparse(z, 'l'))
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
        root = Path(graph).parent
        with np.load(root / (basis.removeprefix('physical_') + '_transfer.npz')) as z:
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


# Engine

engine_HERE = Path(__file__).resolve().parent

def sparse(z, key):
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


# Reviewed

reviewed_HERE = Path(__file__).resolve().parent / 'models'

@lru_cache(maxsize=1)
def regional_kernel():
    folder = tempfile.TemporaryDirectory()
    lib = Path(folder.name) / 'regional.so'
    subprocess.run(['c++', '-O3', '-shared', '-fPIC', str(kernel_path('regional.cpp')), '-o', str(lib)], check=True)
    handle = ctypes.CDLL(str(lib))
    handle.storage = folder
    ptr, size = (ctypes.c_void_p, ctypes.c_int)
    handle.regional_scores.argtypes = [ptr, ptr, ptr, size, size, size, ptr]
    handle.regional_scores.restype = None
    return handle

class Regional:

    def __init__(self, folder=reviewed_HERE):
        cfg = json.loads((folder / 'calibration.json').read_bytes())
        path = folder / 'X_score_groups.npz'
        if hashlib.sha256(path.read_bytes()).hexdigest() != cfg['score_groups_sha256']:
            raise ValueError('X regional calibration changed')
        with np.load(path) as z:
            self.weights = np.zeros(int(z['shape'][1]), np.float32)
            self.weights[z['indices']] = z['data']
            self.primary = float(z['primary_cutoff'][0])
            self.high = float(z['mean'][0] + 4 * z['sd'][0])
        if self.primary != cfg['primary'] or self.high != cfg['four_sd']:
            raise ValueError('Regional thresholds differ from the circuit calibration')
        self.lib = regional_kernel()

    def scores(self, words, lengths):
        words = np.ascontiguousarray(words, np.int32)
        lengths = np.ascontiguousarray(lengths, np.int32)
        if words.ndim != 2 or lengths.shape != (len(words),):
            raise ValueError('Invalid correction batch')
        scores = np.empty(len(words), np.float64)
        self.lib.regional_scores(words.ctypes.data, lengths.ctypes.data, self.weights.ctypes.data, len(words), words.shape[1], len(self.weights), scores.ctypes.data)
        if np.any((scores < 0) & (lengths >= 0)):
            raise ValueError('Correction column out of range')
        for cut in (self.primary, self.high):
            band = 2 * np.finfo(np.float32).eps * words.shape[1] * cut
            for i in np.flatnonzero(np.abs(scores - cut) <= band):
                v = self.weights[np.sort(words[i, :lengths[i]])]
                scores[i] = v[v != 0].sum(dtype=np.float32)
        return scores

class Corroboration:
    """An independently initialized, complementary-sector BP trajectory for the intermediate band."""

    def __init__(self, joint):
        import cupy as cp
        import cupyx.scipy.sparse as csp
        from scipy.sparse import csr_matrix
        self.joint = joint
        self.cap = 64
        self.other = Bundle(joint.op.h, joint.weights2.astype('f'), ('other', 12, 10, 2.4, 0, self.cap), True)
        self.main = PerShotBP(joint.protected[0].h, joint.weights.astype('f'), ('guard', 16, 12, 2.6, 0, self.cap))
        self.map = csp.csr_matrix(csr_matrix((joint.fp.astype('f'), (joint.sel, joint.group)), shape=(joint.h.shape[1], len(joint.prob) + 1)))
        self.h = csp.csr_matrix(joint.h.astype('f').tocsr())
        self.l = csp.csr_matrix(joint.l.astype('f').tocsr())
        self.weights = cp.asarray(joint.weights2, dtype='f')
        self.prob = cp.asarray(joint.prob, dtype='f')

    def agree(self, s, full, predictions):
        import cupy as cp
        n = len(s)
        self.other.synd[:, :n] = cp.asarray(full[:, self.joint.comp].T)
        self.other.graph.launch()
        posterior = self.other.state[-1].transpose(0, 2, 1).reshape(self.cap, -1)
        delta = cp.clip(0.85 * cp.clip(self.weights - posterior, -30, 30), -18, 18)
        ratios = 1 / (1 + cp.exp(self.weights - delta)) / self.prob
        extended = cp.concatenate((cp.ones((self.cap, 1), dtype='f'), ratios), axis=1)
        probability = cp.clip(self.map @ cp.ascontiguousarray(extended.T), 1e-08, 0.995)
        weight = cp.log((1 - probability) / probability).T
        self.main.input[...] = weight.reshape(self.cap // 32, 32, -1).transpose(0, 2, 1)
        self.main.synd[:, :n] = cp.asarray(s.T)
        self.main.graph.launch()
        scores = self.main.state[-1].transpose(0, 2, 1).reshape(self.cap, -1)
        hard = cp.ascontiguousarray((scores[:n].T < 0).astype('f'))
        checks = (self.h @ hard).astype('i') & 1
        exact = cp.all(checks == cp.asarray(s.T), axis=0).get()
        bits = ((self.l @ hard).astype('i') & 1).T.get().astype('u1')
        packed = np.zeros((n, 8), 'u1')
        encoded = np.packbits(bits, axis=1, bitorder='little')
        packed[:, :encoded.shape[1]] = encoded
        return exact & (packed.view('<u8').ravel() == predictions)

class ReviewedDecoder:

    def __init__(self, basis, folder, options):
        self.base = Stages(basis, folder, options)
        self.basis = basis
        self.folder = folder
        self.batch = self.base.batch
        self.region = Regional() if basis == 'X' else None
        self.joint = None
        self.check = None
        self.ordered = None
        self.cpu_pool = None
        self.stats = Counter()
        self.timings = Counter()
        if self.region is not None:
            cfg = json.loads((reviewed_HERE / 'calibration.json').read_bytes())
            self.regional_escalation = cfg['referral_cutoff']
            self.channel_escalation = cfg['post_solver_cost_cutoff']

    def expanded_choice(self, s, full, incumbent):
        """Compare independently reweighted exact corrections using the original channel cost."""
        j = self.joint
        proposals, scores = j.proposals(s, full, rounds=12)
        bank = [incumbent]
        bank.extend((w for w, _ in proposals))
        for weight, posterior in scores:
            hard = (posterior < 0).astype('u1')
            if np.array_equal(j.h @ hard & 1, s):
                bank.append(np.flatnonzero(hard).astype('i'))
            else:
                bank.append(j.osd(s, weight, posterior))

        def rank(w):
            return (float(j.weights[w].sum(dtype=np.float64)), len(w), tuple(w))
        best = min(bank, key=rank)
        parity = np.asarray(j.h[:, best].sum(axis=1)).ravel().astype('u1') & 1
        if not np.array_equal(parity, s):
            raise ValueError('Expanded review rejected by original H')
        obs = np.asarray(j.l[:, best].sum(axis=1)).ravel().astype('u1') & 1
        pred = int.from_bytes(np.packbits(obs, bitorder='little'), 'little')
        return (best, pred, rank(best)[0])

    def decode_full(self, syndrome, packed):
        begin = time.perf_counter()
        self.base.infer.max_dynamic_shared_size_bytes = self.base.memory
        tier, pred = self.base.decode_full(syndrome, packed)
        self.timings['base'] += time.perf_counter() - begin
        self.last = self.base.last
        if self.region is None:
            return (tier, pred)
        words, lengths, costs, _, _ = self.last
        begin = time.perf_counter()
        scores = self.region.scores(words, lengths)
        self.timings['regional_score'] += time.perf_counter() - begin
        ids = np.flatnonzero((scores >= self.region.primary) | (tier == 0))
        if not len(ids):
            return (tier, pred)
        self.stats['regional_reviews'] += len(ids)
        high = (scores[ids] >= self.region.high) | (tier[ids] == 0)
        self.stats['four_sd_or_unresolved'] += int(high.sum())
        begin = time.perf_counter()
        if self.ordered is None:
            from decoders.path_graph_between_block_ZZ_UQ_210_6_16_to_UQ_306_54_18.row_review import RowOrderedBP
            self.ordered = RowOrderedBP(self.base, self.region)
        remaining = self.ordered.screen(syndrome, ids, high, tier, pred, words, lengths, costs, self.stats)
        self.timings['original_primary'] += time.perf_counter() - begin
        ids, deep = (ids[remaining], high[remaining].copy())
        if not len(ids):
            return (tier, pred)
        begin = time.perf_counter()
        if self.joint is None:
            self.joint = Joint(self.folder, self.basis)
        full = np.unpackbits(packed[ids], axis=1, bitorder='little')
        moderate = np.flatnonzero(~deep)
        if len(moderate) and self.check is None:
            self.check = Corroboration(self.joint)
        for lo in range(0, len(moderate), 64):
            ix = moderate[lo:lo + 64]
            deep[ix] = ~self.check.agree(syndrome[ids[ix]], full[ix], pred[ids[ix]])
        self.timings['conditional_gpu'] += time.perf_counter() - begin
        begin = time.perf_counter()
        targets = np.flatnonzero(deep)
        self.stats['cpu_reviews'] += len(targets)

        def resolve(i):
            j = ids[i]
            old = words[j, :lengths[j]].copy() if lengths[j] >= 0 else None
            new, proposal, _ = self.joint.solve(syndrome[j], full[i], old)
            new_cost = float(self.joint.weights[new].sum(dtype=np.float64))
            old_cost = float(self.joint.weights[old].sum(dtype=np.float64)) if old is not None and tier[j] else np.inf
            first = new if new_cost < old_cost else old
            expand = min(new_cost, old_cost) > self.channel_escalation or self.region.weights[first].sum(dtype=np.float64) >= self.regional_escalation
            if expand:
                new, proposal, new_cost = self.expanded_choice(syndrome[j], full[i], first)
            return (j, new, proposal, new_cost, old_cost, expand)
        if len(targets) > 1 and self.cpu_pool is None:
            self.cpu_pool = ThreadPoolExecutor(max_workers=4)
        results = self.cpu_pool.map(resolve, targets) if len(targets) > 1 else map(resolve, targets)
        for j, new, proposal, new_cost, old_cost, expand in results:
            self.stats['expanded_reviews'] += int(expand)
            if new_cost < old_cost:
                if len(new) > words.shape[1]:
                    tier[j] = 0
                    continue
                self.stats['changed_words'] += int(pred[j] != proposal)
                words[j, :len(new)], lengths[j], costs[j] = (new, len(new), new_cost)
                pred[j], tier[j] = (proposal, 12)
        self.timings['deep_cpu'] += time.perf_counter() - begin
        return (tier, pred)


# Api

def predict(model_dir, detectors, first_shot=0):
    basis = model_dir.name
    decoder = ReviewedDecoder(basis, model_dir, {'primary': 'prefilter', 'physical': True, 'reviews': 3, 'short_osd': True})
    rows = np.load(model_dir / f'{basis}_selection.npz')['rows']
    predictions = []
    resolved = []
    width = decoder.base.l.shape[0]
    for lo in range(0, len(detectors), decoder.batch):
        full = detectors[lo:lo + decoder.batch]
        tier, word = decoder.decode_full(np.ascontiguousarray(full[:, rows], dtype=np.uint8), np.packbits(full, axis=1, bitorder='little'))
        predictions.append(np.unpackbits(np.asarray(word, dtype='<u8').view('u1').reshape(-1, 8), axis=1, bitorder='little')[:, :width])
        resolved.append(tier != 0)
    if not predictions:
        return (np.empty((0, width), np.uint8), np.empty(0, bool))
    return (np.concatenate(predictions), np.concatenate(resolved))
