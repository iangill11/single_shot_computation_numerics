"""Cohort-ranked minimum-likelihood-cost decoding at p = 0.003."""
from __future__ import annotations

from pathlib import Path
from decoders.memory_UQ_306_54_18_18_rounds_p003 import ensemble as pipe
import json, tempfile
import time
import gc, hashlib
import numpy as np
import scipy.sparse as sp



# Front

def seed32(*parts):
    return int.from_bytes(hashlib.blake2b('|'.join(map(str, parts)).encode(), digest_size=4).digest(), 'big')

def csr(d, p):
    import scipy.sparse as sp
    return sp.csr_matrix((d[p + '_data'], d[p + '_indices'], d[p + '_indptr']), shape=tuple(d[p + '_shape']))

def front_run(payload, root, records):
    import numpy as np
    import cupy as cp
    import cupyx.scipy.sparse as cusp
    from decoders.memory_UQ_306_54_18_18_rounds_p003.belief_propagation import FloodingBP
    from decoders.memory_UQ_306_54_18_18_rounds_p003.belief_propagation import LayeredQuorumBP, QuorumPhase
    code, basis = (payload['code'], payload['basis'])
    inp = Path(root) / 'inputs' / f'{code}_{basis}'
    out = Path(root) / payload['tag']
    out.mkdir(parents=True, exist_ok=True)
    with np.load(inp / 'compact.npz') as d:
        h, l = (csr(d, 'h'), csr(d, 'l'))
        p = d['probs']
        idx = d['init_idx']
        dc, dv = int(d['dc_pad']), int(d['dv_pad'])
    hg = cusp.csr_matrix(h.astype(np.float32))
    llr = np.log((1 - p) / p).astype(np.float32)
    n = len(records)
    packed = np.packbits(records, axis=1, bitorder='little')
    np.save(out / 'syndromes_packed.npy', packed)
    tau = 4.0 if basis == 'X' else 8.0
    cfg = dict(name='compact_bp', k=192, iters=80, sp=27, tau=tau, alpha=0.99, var_nwy=8, batch=2048, relay_k=160, relay_iters=80, relay_sp=60, relay_legs=3, relay_attempts=4, relay_batch=512, relay_alpha=0.99, relay_tau=tau, t2_k=96 if basis == 'X' else 128, t2_batch=128 if basis == 'X' else 64, t2_sets=32, t2_iters=160, t2_gamma0=0.05 if basis == 'X' else 0.1, t2_gamma0_iters=120 if basis == 'X' else 40, t2_quorum=1, t2_alpha=0.85, t2_gamma_width=0.3, t2_tau=5.0, t2_priors=[[1.0, 0.0], [0.85, 0.0], [1.15, 0.0]])
    accepted = np.zeros(n, bool)
    supports = [None] * n

    def store_verified_supports(ids, target, decoded, device):
        active = len(ids)
        corr = decoded['correction_device'][:active] if device else cp.asarray(decoded['correction'][:active])
        float_corr = corr.astype(cp.float32)
        replay = cp.asnumpy(((hg @ float_corr.T).astype(cp.uint8) & 1).T)
        exact = np.all(replay == target, axis=1)
        reported = np.asarray(decoded['converged'], bool)[:active]
        good = exact & reported
        accepted[ids[good]] = True
        valid_rows = np.flatnonzero(good)
        if len(valid_rows):
            corrections = cp.asnumpy(corr[valid_rows])
            for row, correction in zip(valid_rows, corrections):
                supports[ids[row]] = np.flatnonzero(correction).astype(np.int32)

    def flooding(relay=False):
        prefix = 'relay_' if relay else ''
        kwargs = dict(schedule='layered', K=cfg[prefix + 'k'], n_iters=cfg[prefix + 'iters'], algorithm='hybrid', hybrid_sp_iters=cfg[prefix + 'sp'], fast_var_resync=True, var_nwy=cfg['var_nwy'], dc_pad=dc, dv_pad=dv, verbose=False, n_legs=cfg['relay_legs'] if relay else 1, base_seed=12345, alpha_schedule='ramp', alpha_max=cfg[prefix + 'alpha'], alpha_tau=cfg[prefix + 'tau'])
        return FloodingBP(h, llr, **kwargs)
    for relay in [False, True]:
        if relay and cfg['relay_attempts'] == 0:
            continue
        if relay and (not (~accepted).any()):
            continue
        decoder = flooding(relay)
        batch_size = cfg['relay_batch'] if relay else cfg['batch']
        warm_result = decoder.run(np.zeros((batch_size, h.shape[0]), np.uint8), return_device_correction=True)
        cp.cuda.Stream.null.synchronize()
        del warm_result
        for attempt in range(cfg['relay_attempts'] if relay else 1):
            pending = np.flatnonzero(~accepted)
            if len(pending) == 0:
                break
            for bi, lo in enumerate(range(0, len(pending), batch_size)):
                ids = pending[lo:lo + batch_size]
                target = (packed[ids][:, idx >> 3] >> (idx & 7) & 1).astype(np.uint8)
                buf = np.zeros((batch_size, h.shape[0]), np.uint8)
                buf[:len(ids)] = target
                cp.cuda.Stream.null.synchronize()
                kw = {'seed': seed32(payload['decoder_seed'], attempt, bi, 'relay')} if relay else {}
                decoded = decoder.run(buf, return_device_correction=True, **kw)
                cp.cuda.Stream.null.synchronize()
                store_verified_supports(ids, target, decoded, True)
                del decoded
        del decoder
        gc.collect()
        cp.get_default_memory_pool().free_all_blocks()
    pending = np.flatnonzero(~accepted)
    if len(pending):
        phase = QuorumPhase('compact_quorum', cfg['t2_priors'], num_sets=cfg['t2_sets'], leg_max_iter=cfg['t2_iters'], gamma0=cfg['t2_gamma0'], gamma0_iters=cfg['t2_gamma0_iters'], gamma_center=0.21, gamma_width=cfg['t2_gamma_width'], alpha=cfg['t2_alpha'], alpha_const=True, tau=cfg['t2_tau'], quorum=cfg['t2_quorum'])
        kw = dict(obs_matrix=l, K=cfg['t2_k'], phase=phase, batch_size=cfg['t2_batch'], num_slots=1, prebuild_bundles=False, dc_pad=dc, dv_pad=dv, n_warps=8, base_seed=12345)
        decoder = LayeredQuorumBP(h, llr, **kw)
        warm_result = decoder.run(np.zeros((256, h.shape[0]), np.uint8), run_phase2=True)
        cp.cuda.Stream.null.synchronize()
        del warm_result
        for lo in range(0, len(pending), 256):
            ids = pending[lo:lo + 256]
            target = (packed[ids][:, idx >> 3] >> (idx & 7) & 1).astype(np.uint8)
            buf = np.zeros((256, h.shape[0]), np.uint8)
            buf[:len(ids)] = target
            cp.cuda.Stream.null.synchronize()
            decoded = decoder.run(buf, run_phase2=True)
            cp.cuda.Stream.null.synchronize()
            store_verified_supports(ids, target, decoded, False)
            del decoded
        del decoder
        gc.collect()
        cp.get_default_memory_pool().free_all_blocks()
    dest = out / cfg['name']
    dest.mkdir(exist_ok=True)
    indptr = np.cumsum([0] + [len(s) if s is not None else 0 for s in supports], dtype=np.int64)
    indices = np.concatenate([s for s in supports if s is not None]) if accepted.any() else np.empty(0, np.int32)
    np.savez_compressed(dest / 'corrections_csr.npz', indptr=indptr, indices=indices, accepted=accepted)
    (out / 'cohort.json').write_text(json.dumps(payload))


# Search

G = {}

def search_shot(task):
    gid, syndrome = task
    if not pipe._B:
        pipe._init_buffers()
    cfg = pipe._cfg()
    nv = pipe._G['n_vars']
    llr = pipe._G['channel_llr']
    started = time.perf_counter()
    candidates = {}
    near = []
    original = pipe._predict_obs
    original_bp, original_relay = (pipe._call_bp, pipe._call_relay_bp)

    class SearchLimit(Exception):
        pass

    def bounded(fn):

        def wrapped(*args, **kwargs):
            if time.perf_counter() - started > G.get('seconds_per_shot', 120) or time.time() > G.get('deadline_epoch', float('inf')):
                raise SearchLimit()
            result = fn(*args, **kwargs)
            if G.get('capture_soft'):
                raw = result[2][G['low']:G['high']]
                posterior = np.empty_like(raw)
                posterior[G['permutation']] = raw
                support = np.flatnonzero(posterior < 0)
                residual = np.asarray(G['h'][:, support].sum(axis=1)).ravel().astype(np.uint8) & 1 ^ syndrome[G['idx']]
                record = dict(posterior=posterior, support=support, residual=int(residual.sum()), cost=float(G['weights'][support].sum()))
                key = tuple(support.tolist())
                if not any((x['key'] == key for x in near)):
                    record['key'] = key
                    near.append(record)
                    low_res = sorted(near, key=lambda x: (x['residual'], x['cost']))[:4]
                    low_score = sorted(near, key=lambda x: (x['cost'] + 4 * x['residual'], x['residual']))[:4]
                    keep = {id(x) for x in low_res + low_score}
                    near[:] = [x for x in near if id(x) in keep]
            return result
        return wrapped

    def capture(correction):
        pred = original(correction)
        support = np.sort(G['permutation'][np.flatnonzero(correction[G['low']:G['high']])])
        target = syndrome[G['idx']]
        assert np.array_equal(np.asarray(G['h'][:, support].sum(axis=1)).ravel() % 2, target)
        observed = np.asarray(G['l'][:, support].sum(axis=1)).ravel().astype(np.uint8) % 2
        assert np.array_equal(pred, observed)
        cost = float(G['weights'][support].sum())
        key = tuple(np.flatnonzero(pred).tolist())
        if key not in candidates or cost < candidates[key]['answer_llr_cost']:
            candidates[key] = dict(name='cpu_AC_' + str(len(candidates)), syndrome_residual_weight=0, answer_llr_cost=cost, answer_weight=len(support), observable_support=list(key), compact_support=support.tolist())
        return pred
    pipe._predict_obs = capture
    pipe._call_bp = bounded(original_bp)
    pipe._call_relay_bp = bounded(original_relay)
    al = cl = None
    limited = False
    try:
        if G.get('search_mode') == 'D':
            for si in range(G.get('d_seeds', 3)):
                for vi, variant in enumerate(cfg.phase3_single_variants):
                    label, scale, iters, noise, alpha_max, _ = variant
                    seed = pipe._seed32(cfg.base_seed, 'phase3_interleaved', vi, si, gid)
                    prior = llr * scale
                    if noise:
                        prior = prior * (1 + np.random.default_rng(seed).normal(0, noise, nv).astype(np.float32))
                    alpha = pipe._schedule_alpha(iters, alpha_max, cfg.phase3_tau)
                    conv, _, posterior = pipe._call_bp(syndrome, np.ascontiguousarray(prior), iters, alpha, seed)
                    if conv:
                        capture((posterior < 0).astype(np.uint8))
        elif G.get('search_mode') == 'CA':
            c, cl = pipe._tier2_quorum_candidate(syndrome, gid, nv, llr, cfg)
            a, al = pipe._tier0_quorum_candidate(syndrome, gid, nv, llr, cfg)
        else:
            a, al = pipe._tier0_quorum_candidate(syndrome, gid, nv, llr, cfg)
            c, cl = pipe._tier2_quorum_candidate(syndrome, gid, nv, llr, cfg)
    except SearchLimit:
        limited = True
    finally:
        pipe._predict_obs = original
        pipe._call_bp = original_bp
        pipe._call_relay_bp = original_relay
    soft_audit = []
    if G.get('capture_soft') and near:
        picked = []
        for order in [sorted(near, key=lambda x: (x['residual'], x['cost'])), sorted(near, key=lambda x: (x['cost'] + 4 * x['residual'], x['residual']))]:
            for r in order[:2]:
                if not any((id(r) == id(x) for x in picked)):
                    picked.append(r)
        for number, r in enumerate(picked):
            base = np.zeros(G['h'].shape[1], np.uint8)
            base[r['support']] = 1
            try:
                result = solve(G['h'].tocsr(), syndrome[G['idx']], base, r['posterior'], G['weights'], k=G.get('osd_k', 128), max_seconds=120, descent_steps=32)
                support = np.asarray(result['compact_support'], np.int32)
                pred = np.asarray(G['l'][:, support].sum(axis=1)).ravel().astype(np.uint8) % 2
                key = tuple(np.flatnonzero(pred).tolist())
                cost = result['cost']
                row = dict(result, name=f'cpu_soft_OSD_{number}', syndrome_residual_weight=0, answer_llr_cost=cost, answer_weight=len(support), observable_support=list(key))
                if key not in candidates or cost < candidates[key]['answer_llr_cost']:
                    candidates[key] = row
                soft_audit.append(dict(source_residual=r['residual'], source_cost=r['cost'], output_cost=cost, seconds=result['seconds']))
            except TimeoutError:
                soft_audit.append(dict(source_residual=r['residual'], status='osd_time_limit'))
    members = list(candidates.values())
    best = min(members, key=lambda r: r['answer_llr_cost'], default=None)
    return dict(gid=int(gid), members=members, selection=best, seconds=time.perf_counter() - started, phase_a_quorum=al, phase_c_quorum=cl, search_time_limited=limited, soft_audit=soft_audit)

def search_libraries(clip, mode, directory):
    """Select the native kernels for this CPU search stage."""
    import subprocess
    from decoders.ccz_common.factory_tools import compiled_bp
    stems = ('checkserial_bp', 'relay_mem_bp')
    if clip is None:
        return tuple(compiled_bp(stem) for stem in stems)
    clip = float(clip)
    if not 4 <= clip <= 64:
        raise ValueError('Native BP message clip must lie between 4 and 64')
    libraries = []
    for name in stems:
        original = Path(__file__).resolve().parents[1] / 'shared' / (name + '.c')
        text = original.read_text()
        marker = 'uint32_t m1b, m2b;'
        assert text.count(marker) == 1
        text = text.replace(marker, f'if (m1 > {clip}f) m1 = {clip}f;\n            if (m2 > {clip}f) m2 = {clip}f;\n            ' + marker)
        if name == 'relay_mem_bp':
            assert text.count('#define LAMBDA_CLIP 1e4f') == 1
            text = text.replace('#define LAMBDA_CLIP 1e4f', f'#define LAMBDA_CLIP {clip}f')
            marker = 'float Mp = (m_init != NULL) ? m_init[j] : channel_llr[j];'
            assert text.count(marker) == 1
            text = text.replace(marker, marker + f'\n            Mp = fmaxf(-{clip}f, fminf({clip}f, Mp));')
            marker = 'memcpy(m_prev, llr, (size_t)n_vars * sizeof(float));'
            assert text.count(marker) == 1
            text = text.replace(marker, f'for (int j=0; j<n_vars; j++) m_prev[j]=fmaxf(-{clip}f, fminf({clip}f, llr[j]));')
        if mode == 'sum_product':
            text = patch(text, clip)
        digest = hashlib.sha256(text.encode()).hexdigest()
        source = directory / f'{name}-{digest}.c'
        library = source.with_suffix('.so')
        if not library.exists():
            source.write_text(text)
            subprocess.run(['gcc', '-O3', '-shared', '-fPIC', '-o', str(library), str(source), '-lm'], check=True)
        libraries.append(str(library))
    return tuple(libraries)


def search_run(payload, root):
    from multiprocessing import get_context
    root = Path(root)
    source = root / payload['sample_tag']
    p = json.loads((source / 'cohort.json').read_text())
    existing = root / payload['tag'] / 'result.json'
    if existing.exists():
        result = json.loads(existing.read_text())
        assert result['payload'] == payload
        return result
    review = json.loads((root / payload['review_tag'] / 'review_ids.json').read_text())
    assert set(payload['ids']).issubset(set(review))
    inp = root / 'inputs' / f"{p['code']}_{p['basis']}"
    with np.load(inp / 'compact.npz') as d:
        h, l = (_csr(d, 'h'), _csr(d, 'l'))
        idx = d['init_idx']
        probs = d['probs']
    with np.load(inp / 'memory_gari_matrices.npz') as d:
        gh, gl = (_csr(d, 'h'), _csr(d, 'l'))
        rows = d['gari_relevant_rows']
        bounds = d['gari_col_block_bounds']
        relevant_priors = d['gari_relevant_priors']
        ai = {'eZ': 0, 'eX': 1, 'eY': 2, 'ebarZ': 3, 'ebarX': 4}[str(d['gari_answer_block'])]
        low, high = (int(bounds[ai]), int(bounds[ai + 1]))
    permutation = _answer_permutation(gh, gl, rows, low, high, h, l)
    assert np.array_equal(rows, idx)
    assert np.allclose(relevant_priors, probs[permutation], rtol=1e-11, atol=1e-15)
    G.update(h=h.tocsc(), l=l.tocsc(), idx=idx, low=low, high=high, permutation=permutation, weights=np.log((1 - probs) / probs), seconds_per_shot=payload.get('seconds_per_shot', 120), search_mode=payload.get('search_mode', 'AC'), d_seeds=payload.get('d_seeds', 3), deadline_epoch=payload.get('deadline_epoch', float('inf')), capture_soft=payload.get('capture_soft', False), osd_k=payload.get('osd_k', 128))
    cfg = pipe.GariPipelineConfig(stem='p003_cpu_search', base_seed=payload.get('decoder_seed', 20261103), phase0_require_quorum=True, phase0_quorum=3, phase0_seeds_per_variant=2, phase2_use_memory=True, phase2_quorum=3, phase2_stop_nconv=5, **payload.get('config_overrides', {}))
    pipe._install_cfg(cfg)
    libraries = search_libraries(payload.get('native_message_clip'), payload.get('native_message_mode'), root)
    pipe._ensure_init(str(inp / 'memory_gari_matrices.npz'), libraries)
    packed = np.load(source / 'syndromes_packed.npy', mmap_mode='r')[payload['ids']]
    syndromes = np.unpackbits(packed, axis=1, count=7344, bitorder='little')
    dest = root / payload['tag']
    dest.mkdir(exist_ok=True)
    checkpoint = dest / 'partial.json'
    results = json.loads(checkpoint.read_text()) if checkpoint.exists() else []
    done = {r['gid'] for r in results}
    started = time.perf_counter()
    with get_context('fork').Pool(payload.get('workers', 8)) as pool:
        for row in pool.imap_unordered(search_shot, [(g, s) for g, s in zip(payload['ids'], syndromes) if g not in done]):
            results.append(row)
            checkpoint.write_text(json.dumps(results))
            print('CPU_SEARCH', row['gid'], len(row['members']), round(row['seconds'], 2), flush=True)
    result = dict(payload=payload, shots=sorted(results, key=lambda r: r['gid']), seconds=time.perf_counter() - started)
    (dest / 'result.json').write_text(json.dumps(result, indent=2))
    return result


# Compact

def compact_run(payload, root):
    import cupy as cp
    from decoders.memory_UQ_306_54_18_18_rounds_p003.belief_propagation import LayeredQuorumBP, QuorumPhase
    root = Path(root)
    source = root / payload['tag']
    prior = root / payload['review_tag']
    existing = source / payload['candidate'] / (payload['suffix'] + '.json')
    if existing.exists():
        result = json.loads(existing.read_text())
        assert result['payload'] == payload
        return result
    original = json.loads((source / 'cohort.json').read_text())
    assert set(payload['ids']).issubset(set(json.loads((prior / 'review_ids.json').read_text())))
    with np.load(root / 'inputs' / f"{original['code']}_{original['basis']}" / 'compact.npz') as d:
        h = sp.csr_matrix((d['h_data'], d['h_indices'], d['h_indptr']), shape=d['h_shape'])
        l = sp.csr_matrix((d['l_data'], d['l_indices'], d['l_indptr']), shape=d['l_shape'])
        idx = d['init_idx']
        weights = np.log((1 - d['probs']) / d['probs'])
        dc = int(d['dc_pad'])
        dv = int(d['dv_pad'])
    gids = np.asarray(payload['ids'], dtype=np.int64)
    packed = np.load(source / 'syndromes_packed.npy', mmap_mode='r')[gids]
    target = (packed[:, idx >> 3] >> (idx & 7) & 1).astype(np.uint8)
    anchor_sets = None
    anchor_metadata = None
    if payload.get('residual_anchors'):
        rows = {int(g): [] for g in gids}
        for suffix in payload['residual_anchors']['tails']:
            record = json.loads((source / payload['candidate'] / (suffix + '.json')).read_text())
            for row in record['shots']:
                if row['gid'] in rows:
                    rows[row['gid']].extend(row['members'])
        anchor_sets = []
        anchor_metadata = []
        for gid in gids:
            members0 = rows[int(gid)]
            assert members0
            votes = np.zeros(h.shape[1], np.int32)
            for m in members0:
                votes[m['compact_support']] += 1
            for threshold in [0.5, 0.65, 0.8, 0.9]:
                support = np.flatnonzero(votes >= threshold * len(members0))
                for fraction in [1.0, 0.75]:
                    rng = np.random.default_rng(2026110901 + int(gid) + int(threshold * 1000))
                    subset = support if fraction == 1 else support[rng.random(len(support)) < fraction]
                    anchor = np.zeros(h.shape[1], np.uint8)
                    anchor[subset] = 1
                    anchor_sets.append(anchor)
                    anchor_metadata.append(dict(gid=int(gid), vote_threshold=threshold, fraction=fraction, weight=len(subset)))
        anchor_sets = np.asarray(anchor_sets, np.uint8)
    dest = source / payload['candidate']
    dest.mkdir(exist_ok=True)
    members = [[] for _ in gids]
    started = time.perf_counter()
    for number, cfg in enumerate(payload['schedules']):
        begin = time.perf_counter()
        seed = cfg['seed']
        repeats = cfg.get('repeats', 4)
        grid = np.arange(h.shape[0]).reshape(19, -1)
        spatial = np.random.default_rng(seed).permutation(grid.shape[1])
        perm = grid[:, spatial].ravel() if cfg.get('permute', True) else np.arange(h.shape[0])
        phase = QuorumPhase(cfg['name'], cfg.get('priors', [[1.0, 0.05]]), num_sets=cfg.get('sets', 128), leg_max_iter=cfg.get('iterations', 120), gamma0=cfg.get('gamma0', 0.05), gamma0_iters=cfg.get('gamma0_iters', 120), gamma_center=cfg.get('gamma_center', 0.21), gamma_width=cfg.get('gamma_width', 0.4), alpha=cfg.get('alpha', 0.9), alpha_const=cfg.get('alpha_const', True), tau=cfg.get('tau', 8.0), quorum=1)
        decoder = LayeredQuorumBP(h[perm], weights.astype(np.float32), obs_matrix=l, K=cfg.get('k', 192), phase=phase, batch_size=32, dc_pad=dc, dv_pad=dv, base_seed=seed, n_warps=8, rebatch=True, num_slots=1, llr_clip=cfg.get('llr_clip'))
        batch = np.repeat(target[:, perm], repeats, axis=0)
        if anchor_sets is not None:
            assert repeats == 8 and len(batch) == len(anchor_sets)
            batch ^= np.asarray(h[perm] @ anchor_sets.T).T.astype(np.uint8) & 1
        result = decoder.run(batch, run_phase2=True)
        cp.cuda.Stream.null.synchronize()
        corrections = np.asarray(result['correction'], dtype=np.uint8) & 1
        posterior = np.asarray(result['posterior_llr'], dtype=np.float32)
        if anchor_sets is not None:
            corrections ^= anchor_sets
            posterior *= 1 - 2 * anchor_sets.astype(np.int8)
        assert np.all(np.isfinite(posterior))
        if cfg.get('llr_clip'):
            assert np.max(np.abs(posterior)) <= cfg['llr_clip'] * (int(np.max(np.diff(h.tocsc().indptr))) + 1) + 0.01
        residual = np.asarray(h @ corrections.astype(np.int32).T).T.astype(np.uint8) & 1 ^ np.repeat(target, repeats, axis=0)
        pred = np.asarray(l @ corrections.astype(np.int32).T).T.astype(np.uint8) & 1
        costs = corrections.astype(np.float64) @ weights
        for i, gid in enumerate(gids):
            for m in range(repeats):
                j = i * repeats + m
                members[i].append(dict(name=f"{cfg['name']}_m{m:03d}", syndrome_residual_weight=int(residual[j].sum()), answer_llr_cost=float(costs[j]), answer_weight=int(corrections[j].sum()), compact_support=np.flatnonzero(corrections[j]).tolist(), compact_residual_support=np.flatnonzero(residual[j]).tolist(), observable_support=np.flatnonzero(pred[j]).tolist(), residual_anchor=None if anchor_metadata is None else anchor_metadata[j]))
        print('COMPACT', cfg['name'], 'exact', int((residual.sum(axis=1) == 0).sum()), 'best_residual', residual.sum(axis=1).reshape(len(gids), repeats).min(axis=1).tolist(), 'seconds', time.perf_counter() - begin, flush=True)
        rows = [dict(gid=int(g), members=mm, selection=min((m for m in mm if m['syndrome_residual_weight'] == 0), key=lambda m: m['answer_llr_cost'], default=None)) for g, mm in zip(gids, members)]
        del decoder, result, corrections, posterior
        gc.collect()
        cp.get_default_memory_pool().free_all_blocks()
    result = dict(payload=payload, shots=rows, seconds=time.perf_counter() - started)
    target_file = dest / (payload['suffix'] + '.json')
    assert not target_file.exists()
    target_file.write_text(json.dumps(result, indent=2))
    return result


# Review

def review_run(payload, root):
    """Select the first minimum-cost exact correction and identify shots for further search."""
    source = root / payload['sample_tag']
    cohort = json.loads((source / 'cohort.json').read_text())
    n = cohort['shots']
    inp = root / 'inputs' / f"{cohort['code']}_{cohort['basis']}"
    with np.load(inp / 'compact.npz') as data:
        h, l = (csr(data, key).tocsc() for key in ('h', 'l'))
        idx = data['init_idx']
        probs = data['probs']
    costs = np.log((1 - probs) / probs)
    packed = np.load(source / 'syndromes_packed.npy', mmap_mode='r')
    targets = (packed[:, idx >> 3] >> (idx & 7) & 1).astype(np.uint8)
    predictions = np.zeros((n, l.shape[0]), np.uint8)
    resolved = np.zeros(n, bool)
    disagreement = np.zeros(n, bool)
    best_cost = np.full(n, np.inf)

    def add(gid, support):
        support = np.asarray(support, dtype=np.int32)
        assert len(support) == len(np.unique(support))
        assert np.array_equal(np.asarray(h[:, support].sum(axis=1)).ravel() % 2, targets[gid])
        prediction = np.asarray(l[:, support].sum(axis=1)).ravel().astype(np.uint8) % 2
        if resolved[gid] and not np.array_equal(prediction, predictions[gid]):
            disagreement[gid] = True
        cost = float(costs[support].sum())
        if cost < best_cost[gid]:
            predictions[gid] = prediction
            best_cost[gid] = cost
            resolved[gid] = True

    for item in payload['candidates']:
        run = root / item['tag']
        other = json.loads((run / 'cohort.json').read_text())
        assert other['basis'] == cohort['basis'] and other['shots'] == n
        assert np.array_equal(packed, np.load(run / 'syndromes_packed.npy', mmap_mode='r'))
        with np.load(run / item['candidate'] / 'corrections_csr.npz') as data:
            accepted, indices, indptr = data['accepted'], data['indices'], data['indptr']
        for gid in np.flatnonzero(accepted):
            add(gid, indices[indptr[gid]:indptr[gid + 1]])
    for item in payload.get('tails', []):
        path = root / item['tag'] / item['candidate'] / (item['suffix'] + '.json')
        for row in json.loads(path.read_text())['shots']:
            for member in row['members']:
                if member['syndrome_residual_weight'] == 0:
                    add(row['gid'], member['compact_support'])
    for tag in payload.get('cpu_searches', []):
        result = json.loads((root / tag / 'result.json').read_text())
        assert result['payload']['sample_tag'] == payload['sample_tag']
        for row in result['shots']:
            for member in row['members']:
                add(row['gid'], member['compact_support'])

    weights = targets.sum(axis=1)
    high_cost = best_cost > payload['review_cost_ratio'] * weights
    missing = np.flatnonzero(~resolved).tolist()
    review = np.flatnonzero(~resolved | disagreement | high_cost).tolist()
    dest = root / payload['tag']
    dest.mkdir(exist_ok=True)
    (dest / 'review_ids.json').write_text(json.dumps(review))
    rank = missing + sorted((i for i in review if resolved[i]), key=lambda i: (-float(best_cost[i] / max(1, weights[i])), i))
    return predictions, resolved, rank



# Tail worker

def _csr(saved, prefix: str):
    import numpy as np
    import scipy.sparse as sp
    return sp.csr_matrix((saved[f'{prefix}_data'], saved[f'{prefix}_indices'], saved[f'{prefix}_indptr']), shape=tuple(saved[f'{prefix}_shape']), dtype=np.uint8)

def _answer_permutation(gari_h, gari_l, relevant_rows, low, high, compact_h, compact_l):
    """Map GARI answer columns to compact-column order."""
    import numpy as np
    answer_h = gari_h[relevant_rows, low:high].tocsc()
    answer_l = gari_l[:, low:high].tocsc()
    target_h = compact_h.tocsc()
    target_l = compact_l.tocsc()
    for matrix in (answer_h, answer_l, target_h, target_l):
        matrix.sort_indices()
    if answer_h.shape != target_h.shape or answer_l.shape != target_l.shape:
        raise RuntimeError('GARI answer block and compact system shapes differ')

    def signature(h_matrix, l_matrix, column: int) -> tuple[bytes, bytes]:
        return (h_matrix.indices[h_matrix.indptr[column]:h_matrix.indptr[column + 1]].tobytes(), l_matrix.indices[l_matrix.indptr[column]:l_matrix.indptr[column + 1]].tobytes())
    positions = {}
    for column in range(target_h.shape[1]):
        key = signature(target_h, target_l, column)
        if key in positions:
            raise RuntimeError('Compact signatures are not unique')
        positions[key] = column
    permutation = np.empty(answer_h.shape[1], dtype=np.int64)
    for column in range(answer_h.shape[1]):
        target = positions.get(signature(answer_h, answer_l, column))
        if target is None:
            raise RuntimeError(f'missing GARI answer signature {column}')
        permutation[column] = int(target)
    if np.unique(permutation).size != permutation.size:
        raise RuntimeError('GARI answer mapping is not bijective')
    return permutation


# Osd bitset

def solve(h, target, base, posterior, weights, k=64, max_seconds=120, descent_steps=1, free_offset=0):
    started = time.perf_counter()
    n = h.shape[1]
    nbytes = (n + 7) // 8
    perm = np.lexsort((np.arange(n), weights, np.abs(posterior)))
    hp = h[:, perm].tocsr()
    rhs = (target ^ np.asarray(h @ base).ravel().astype(np.uint8) & 1).astype(np.uint8)
    basis = {}
    basis_rhs = {}
    buffer = np.zeros(n, np.uint8)
    for row in range(hp.shape[0]):
        if time.perf_counter() - started > max_seconds:
            raise TimeoutError('GF(2) elimination time bound')
        buffer.fill(0)
        buffer[hp.indices[hp.indptr[row]:hp.indptr[row + 1]]] = 1
        mask = int.from_bytes(np.packbits(buffer, bitorder='little').tobytes(), 'little')
        v = int(rhs[row])
        while mask:
            p = (mask & -mask).bit_length() - 1
            if p not in basis:
                basis[p] = mask
                basis_rhs[p] = v
                break
            mask ^= basis[p]
            v ^= basis_rhs[p]
        else:
            if v:
                raise ValueError('Inconsistent syndrome in complete compact graph')
    reverse = sorted(basis, reverse=True)

    def backsolve(free=0, inhomogeneous=False):
        value = free
        for p in reverse:
            bit = (basis[p] & value).bit_count() & 1
            if inhomogeneous:
                bit ^= basis_rhs[p]
            if bit:
                value ^= 1 << p
        return value
    repair = backsolve(inhomogeneous=True)

    def unpack(x):
        return np.unpackbits(np.frombuffer(x.to_bytes(nbytes, 'little'), dtype=np.uint8), count=n, bitorder='little')
    e0 = base[perm] ^ unpack(repair)
    w = weights[perm]
    cost0 = float(w @ e0)
    free = [i for i in range(n) if i not in basis][free_offset:free_offset + k]
    vectors = []
    bits = []
    for f in free:
        if time.perf_counter() - started > max_seconds:
            raise TimeoutError('OSD basis time bound')
        v = backsolve(1 << f)
        bits.append(v)
        vectors.append(unpack(v))
    bestcost = cost0
    order = 0
    chosen = []
    answer_rank = e0.copy()
    trajectory = [cost0]
    if vectors:
        active = np.asarray(sorted(set(basis) | set(free)), dtype=np.int32)
        V = np.asarray([v[active] for v in vectors], dtype=np.float64)
        for step in range(descent_steps):
            if time.perf_counter() - started > max_seconds:
                break
            delta = w[active] * (1 - 2 * answer_rank[active].astype(np.int8))
            d = V @ delta
            change = 0.0
            flip = 0
            picked = []
            for i, value in enumerate(d):
                if value < change - 1e-08:
                    change = float(value)
                    flip = bits[i]
                    picked = [free[i]]
            gram = V * delta @ V.T
            for i in range(len(free)):
                for j in range(i + 1, len(free)):
                    value = d[i] + d[j] - 2 * gram[i, j]
                    if value < change - 1e-08:
                        change = float(value)
                        flip = bits[i] ^ bits[j]
                        picked = [free[i], free[j]]
            if not picked:
                break
            answer_rank ^= unpack(flip)
            cost = float(w @ answer_rank)
            assert cost < bestcost - 1e-08 and abs(cost - (bestcost + change)) < 1e-07
            bestcost = cost
            order = max(order, len(picked))
            chosen.append(picked)
            trajectory.append(cost)
    answer = np.empty_like(answer_rank)
    answer[perm] = answer_rank
    assert np.array_equal(np.asarray(h @ answer).ravel() % 2, target)
    cost = float(weights @ answer)
    assert abs(cost - bestcost) < 1e-07
    return dict(compact_support=np.flatnonzero(answer).tolist(), cost=cost, order0_cost=cost0, order=order, free_positions=chosen, rank=len(basis), free_search_count=len(free), free_offset=free_offset, seconds=time.perf_counter() - started, descent_steps=len(trajectory) - 1, descent_costs=trajectory)


# Native sumproduct

def patch(text, clip):
    start = text.index('            uint32_t m1b, m2b;')
    end = text.index("""        }

        /*""", start)
    old = text[start:end]
    assert 'Patch argmin' in old and 'new_c2v' in old and (len(old) < 5000)
    replacement = """            double phi_values[MAX_DEG];
            double phi_sum = 0.0;
            for (int kk=0; kk<deg; kk++) {
                double v=fmax(1e-12, fabs((double)v2c_val[kk]));
                double z=exp(-v);
                double p=log1p(z)-log1p(-z);
                phi_values[kk]=p; phi_sum+=p;
            }
            for (int kk=0; kk<deg; kk++) {
                double rest=fmax(1e-12,phi_sum-phi_values[kk]);
                double z=exp(-rest);
                double magnitude=(log1p(z)-log1p(-z))*(double)alpha;
                if (magnitude > CLIP_VALUE) magnitude=CLIP_VALUE;
                float vv=v2c_val[kk]; uint32_t vvb;
                memcpy(&vvb,&vv,sizeof(vvb));
                float message=(float)magnitude;
                if ((sign_acc ^ vvb) & SIGN_MASK) message=-message;
                int j=indices[start+kk];
                llr[j]=vv+message;
                c2v[start+kk]=message;
            }
""".replace('CLIP_VALUE', str(float(clip)))
    return text[:start] + replacement + text[end:]



def predict(model_dir, detectors, first_shot=0):
    """Decode in 10,000-shot cohorts with cost-ranked review."""
    if first_shot % 10000:
        raise ValueError('Cost-ranked review requires records starting at a cohort boundary')
    cfg = json.loads((model_dir / 'settings.json').read_text())
    predictions = np.zeros((len(detectors), 54), np.uint8)
    resolved = np.zeros(len(detectors), bool)
    for start in range(0, len(detectors), 10000):
        batch = detectors[start:start + 10000]
        with tempfile.TemporaryDirectory() as directory:
            p, r = decode_cohort(Path(directory), model_dir, cfg, batch)
        predictions[start:start + len(batch)], resolved[start:start + len(batch)] = (p, r)
    return (predictions, resolved)

def decode_cohort(root, model_dir, cfg, records):
    basis = cfg['basis']
    inputs = root / 'inputs'
    inputs.mkdir()
    (inputs / f'306_{basis}').symlink_to(model_dir, target_is_directory=True)
    tag = 'sample'
    front_run(dict(code=306, basis=basis, tag=tag, shots=len(records), decoder_seed=20261103), root, records)
    params = dict(sample_tag=tag, review_cost_ratio=1.08, candidates=[dict(tag=tag, candidate='compact_bp')], cpu_searches=[], tails=[])

    def choices(label):
        return review_run(dict(params, tag=label), root)

    def search(ids, width, setup, reference, label):
        for j in range(0, len(ids), width):
            name = f'{label}_{j}'
            search_run(dict(setup, tag=name, sample_tag=tag, review_tag=reference, ids=ids[j:j + width]), root)
            params['cpu_searches'].append(name)

    def relay(ids, reference, label):
        if ids:
            item = dict(tag=tag, candidate='_review', suffix=label)
            compact_run(dict(item, review_tag=reference, ids=ids, schedules=cfg['schedules']), root)
            params['tails'].append(item)
    prediction, resolved, initial = choices('screen')
    if initial:
        search(initial[:128], 32, cfg['initial'], 'screen', 'cpu')
        prediction, resolved, rank = choices('paired')
        selected = rank[:16]
        search(selected, 8, cfg['refinement'], 'paired', 'refine')
        relay(selected, 'paired', 'region')
        prediction, resolved, _ = choices('ranked')
        extra = sorted(set(np.flatnonzero(~resolved).tolist()) - set(selected))
        if extra:
            search(extra, 8, cfg['refinement'], 'paired', 'extra')
            for j in range(0, len(extra), 16):
                relay(extra[j:j + 16], 'paired', f'remaining_{j}')
            prediction, resolved, _ = choices('final')
    return prediction, resolved
