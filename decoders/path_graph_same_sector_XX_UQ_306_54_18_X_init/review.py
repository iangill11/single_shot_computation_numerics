"""Four-region exchange, normalized ambiguity review and full-graph GARI."""
from __future__ import annotations

from dataclasses import dataclass
import gc
from decoders.shared.gari import QuorumPhase, LayeredQuorumBP
import hashlib
import numpy as np
import cupy as cp
import scipy.sparse as sp

SCHEDULES = (('n2_tight_many', 32, 1.16, 0.055, 160, 40, 0.18, 90, 0.38, 0.5, 0.94, True, 8.0), ('n2_basin_noise_b', 32, 1.02, 0.125, 184, 38, 0.13, 88, 0.31, 0.82, 0.89, False, 24.0))

def _csr(saved, prefix: str):
    import numpy as np
    import scipy.sparse as sp
    return sp.csr_matrix((saved[f'{prefix}_data'], saved[f'{prefix}_indices'], saved[f'{prefix}_indptr']), shape=tuple(saved[f'{prefix}_shape']), dtype=np.uint8)

def _seed32(*parts: object) -> int:
    digest = hashlib.blake2s('|'.join(map(str, parts)).encode('utf-8'), digest_size=4).digest()
    return int.from_bytes(digest, 'little')

def _answer_permutation(gari_h, gari_l, relevant_rows, low, high, circuit_h, circuit_l):
    """Map GARI answer columns to compact-column order."""
    import numpy as np
    gh = gari_h[relevant_rows, low:high].tocsc()
    gl = gari_l[:, low:high].tocsc()
    ch = circuit_h.tocsc()
    cl = circuit_l.tocsc()
    for matrix in (gh, gl, ch, cl):
        matrix.sort_indices()
    if gh.shape != ch.shape or gl.shape != cl.shape:
        raise RuntimeError(f'GARI answer and compact graph disagree {gh.shape}/{gl.shape} versus {ch.shape}/{cl.shape}')

    def signature(h, l, column: int) -> tuple[bytes, bytes]:
        return (h.indices[h.indptr[column]:h.indptr[column + 1]].tobytes(), l.indices[l.indptr[column]:l.indptr[column + 1]].tobytes())
    positions = {}
    for column in range(ch.shape[1]):
        key = signature(ch, cl, column)
        if key in positions:
            raise RuntimeError('Compact signatures are not unique')
        positions[key] = column
    permutation = np.empty(gh.shape[1], dtype=np.int64)
    for column in range(gh.shape[1]):
        target = positions.get(signature(gh, gl, column))
        if target is None:
            raise RuntimeError(f'missing GARI answer signature {column}')
        permutation[column] = int(target)
    if np.unique(permutation).size != permutation.size:
        raise RuntimeError('GARI answer mapping is not bijective')
    return permutation


# Full relay

def full_relay(model, gids, packed, full):
    gari = model
    with np.load(gari / 'full_gari.npz', allow_pickle=False) as saved:
        h = _csr(saved, 'h')
        logicals = _csr(saved, 'l')
        probabilities = saved['probs']
        relevant = saved['gari_relevant_rows']
        priors = saved['gari_relevant_priors']
        bounds = saved['gari_col_block_bounds']
        n_detectors = int(saved['gari_n_detectors'])
        layers0 = saved['gari_layers']
        dc_pad = int(saved['dc_pad'])
        dv_pad = int(saved['dv_pad'])
    with np.load(gari / 'answer_permutation.npz', allow_pickle=False) as saved:
        permutation = saved['permutation']
    circuit_h, circuit_l, circuit_p = load_sparse(model / 'graph.npz')
    lo, hi = map(int, bounds[3:5])
    circuit_weights = np.log((1 - np.clip(circuit_p, 1e-300, 0.5 - 1e-12)) / np.clip(circuit_p, 1e-300, 0.5 - 1e-12))
    assert np.array_equal(_answer_permutation(h, logicals, relevant, lo, hi, circuit_h, circuit_l), permutation)
    assert np.allclose(priors, circuit_p[permutation], rtol=1e-11, atol=1e-15)
    selected_syndrome = np.unpackbits(packed, axis=1, count=circuit_h.shape[0], bitorder='little').astype(np.uint8)
    full_syndrome = np.unpackbits(full, axis=1, count=n_detectors, bitorder='little').astype(np.uint8)
    assert np.array_equal(full_syndrome[:, relevant], selected_syndrome)
    llr = np.log((1 - np.clip(probabilities, 1e-300, 0.5 - 1e-12)) / np.clip(probabilities, 1e-300, 0.5 - 1e-12)).astype(np.float32)
    weight_llr = np.zeros(h.shape[1], np.float32)
    weight_llr[lo:hi] = np.abs(np.log((1 - np.clip(priors, 1e-300, 0.5 - 1e-12)) / np.clip(priors, 1e-300, 0.5 - 1e-12))).astype(np.float32)
    divided = np.linspace(int(layers0[2, 0]), int(layers0[2, 1]), 65, dtype=np.int64)
    layers = [tuple(map(int, row)) for row in layers0[:2]] + [(int(a), int(b)) for a, b in zip(divided[:-1], divided[1:]) if b > a]
    accepted = np.zeros(len(gids), bool)
    prediction = np.zeros((len(gids), circuit_l.shape[0]), np.uint8)
    for row, gid in enumerate(gids):
        target = np.zeros(h.shape[0], np.uint8)
        target[:n_detectors] = full_syndrome[row]
        members = []
        for spec in SCHEDULES:
            name, repeats, scale, noise, sets, iterations, gamma0, gamma0_iters, gamma_center, gamma_width, alpha, alpha_const, tau = spec
            phase = QuorumPhase('GARI_' + name, [(scale, noise)], num_sets=sets, leg_max_iter=iterations, gamma0=gamma0, gamma0_iters=gamma0_iters, gamma_center=gamma_center, gamma_width=gamma_width, alpha=alpha, alpha_const=alpha_const, tau=tau, quorum=1)
            decoder = LayeredQuorumBP(h, llr, obs_matrix=logicals, K=64, phase=phase, batch_size=16, dc_pad=dc_pad, dv_pad=dv_pad, base_seed=_seed32('full-gari-relay', name), rebatch=True, num_slots=1, n_warps=32, conv_rows=relevant, weight_llr=weight_llr, layers=layers)
            result = decoder.run(np.repeat(target[None, :], repeats, axis=0), run_phase2=True)
            cp.cuda.Stream.null.synchronize()
            for member_index, correction in enumerate(np.asarray(result['correction'], np.uint8)):
                answer = np.zeros(hi - lo, np.uint8)
                answer[permutation] = correction[lo:hi]
                syndrome_residual = np.asarray(circuit_h @ answer.astype(np.int32)).ravel() % 2 ^ selected_syndrome[row]
                observables = np.asarray(circuit_l @ answer.astype(np.int32)).ravel() % 2
                members.append({'name': f'{name}_m{member_index:03d}', 'syndrome_residual': int(syndrome_residual.sum()), 'answer_weight': int(answer.sum()), 'answer_llr_cost': float(circuit_weights @ answer), 'correction_support': np.flatnonzero(answer).astype(int).tolist(), 'predicted_observables': observables.astype(int).tolist()})
            del decoder, result
            gc.collect()
            cp.get_default_memory_pool().free_all_blocks()
        chosen = min((member for member in members if member['syndrome_residual'] == 0), key=lambda member: (member['answer_llr_cost'], member['answer_weight'], member['name']), default=None)
        if chosen is not None:
            accepted[row] = True
            prediction[row] = np.asarray(chosen['predicted_observables'], np.uint8)
    return (accepted, prediction)


# Paired

@dataclass
class PairedReview:
    corrections: list
    changed: np.ndarray
    route_mask: np.ndarray
    opposite_cost: np.ndarray
    same_cost: np.ndarray


PAIRED_ALPHAS = (0.88, 0.99)

PAIRED_STRENGTHS = (20.0, 100.0)

ROUTE_COUNT = 4

PAIRED_BATCH = 512

ACTIVE_BASES = (2, 5, 6, 12, 13, 18, 28, 29)

def load_exchange_models(path, bases_path):
    result = {}
    with np.load(path, allow_pickle=False) as saved, np.load(bases_path, allow_pickle=False) as bases:
        for bit in range(9):
            prefix = f'b{bit}_'
            checks = sp.csr_matrix(
                (saved[prefix + 'h_data'], saved[prefix + 'h_indices'], saved[prefix + 'h_indptr']),
                shape=tuple(saved[prefix + 'h_shape']), dtype=np.uint8,
            )
            result[bit] = {
                'columns': saved[prefix + 'columns'].astype(np.int64),
                'weights': saved[prefix + 'weights'].astype(np.float64),
                'checks': checks,
                'target': saved[prefix + 'target'].astype(np.uint8),
                'rows': bases[prefix + 'rows'].astype(np.int64),
            }
    return result

def paired(model, corrections):
    """Search the four highest-scoring regions for lower-cost logical corrections."""
    h, logicals, probabilities = load_sparse(model / 'graph.npz')
    global_weights = np.log((1 - probabilities) / probabilities)
    gids = np.asarray([row['global_shot'] for row in corrections], np.int64)
    assert len(set(map(int, gids))) == len(gids)
    packed = np.zeros((len(gids), (h.shape[1] + 7) // 8), np.uint8)
    for row, record in enumerate(corrections):
        support = np.asarray(record['correction_support'], np.int64)
        anchor = np.zeros(h.shape[1], np.uint8)
        anchor[support] = 1
        packed[row] = np.packbits(anchor, bitorder='little')
    correction_matrix = sp.csr_matrix(np.unpackbits(packed, axis=1, count=h.shape[1], bitorder='little'), dtype=np.float64)
    with np.load(model / 'accept_routing.npz') as saved:
        acquisition_column_cost = saved['acquisition_column_cost']
        acquisition_mean = saved['acquisition_control_mean']
        acquisition_sd = saved['acquisition_control_sd']
    acquisition_cost = np.asarray(correction_matrix @ acquisition_column_cost)
    acquisition_z = (acquisition_cost - acquisition_mean[None, :]) / acquisition_sd[None, :]
    surgery_score = acquisition_z.reshape(len(gids), 9, 2).max(axis=2)
    top4 = np.argsort(-surgery_score, axis=1, kind='stable')[:, :ROUTE_COUNT]
    route_mask = np.zeros((len(gids), 9), bool)
    route_mask[np.arange(len(gids))[:, None], top4] = True
    models = load_exchange_models(model / 'exchange.npz', model / 'bases.npz')
    best_opposite = np.full((len(gids), 9), np.inf, np.float64)
    best_same = np.zeros((len(gids), 9), np.float64)
    best_opposite_loops = {}

    def search(bit, positions, family):
        if not len(positions):
            return
        model = models[bit]
        columns = model['columns']
        local_anchor = np.unpackbits(packed[positions], axis=1, count=h.shape[1], bitorder='little')[:, columns].astype(np.uint8)
        signed = model['weights'][None, :] * (1.0 - 2.0 * local_anchor.astype(np.float64))
        owners = []
        seeds = []
        strengths = []
        for local in range(len(positions)):
            negative = np.flatnonzero(local_anchor[local])
            owners.extend(np.repeat(local, len(negative) * len(PAIRED_STRENGTHS)))
            seeds.extend(np.repeat(negative, len(PAIRED_STRENGTHS)))
            strengths.extend(np.tile(np.asarray(PAIRED_STRENGTHS), len(negative)))
        owners = np.asarray(owners, np.int32)
        seeds = np.asarray(seeds, np.int32)
        strengths = np.asarray(strengths, np.float32)
        if not len(owners):
            return
        target_full = model['target'] if family == 'opposite' else np.zeros_like(model['target'])
        best = best_opposite if family == 'opposite' else best_same
        for basis_index in ACTIVE_BASES:
            rows = model['rows'][basis_index]
            decoder = GpuBatchedPriorWideCheckserial(model['checks'][rows], max_iterations=160, alpha_max=max(PAIRED_ALPHAS), check_seed=20260910 + 7919 * basis_index + 104729 * bit)
            target_rows = target_full[rows]
            for alpha in PAIRED_ALPHAS:
                decoder.alpha = cp.asarray(np.asarray([alpha * (1.0 - np.exp(-(iteration + 1) / 5.0)) for iteration in range(decoder.max_iterations)], np.float32))
                for start in range(0, len(owners), PAIRED_BATCH):
                    stop = min(start + PAIRED_BATCH, len(owners))
                    owner = owners[start:stop]
                    seed = seeds[start:stop]
                    strength = strengths[start:stop]
                    priors = np.ascontiguousarray(signed[owner], np.float32)
                    priors[np.arange(len(owner)), seed] = -strength
                    targets = np.ascontiguousarray(np.repeat(target_rows[None, :], len(owner), axis=0), np.uint8)
                    result = decoder.run(cp.asarray(targets), cp.asarray(priors), cap=160, workspace=decoder.allocate_workspace(len(owner)))
                    converged = cp.asnumpy(result['converged']).astype(bool)
                    if not converged.any():
                        continue
                    selected = np.flatnonzero(converged)
                    loops = cp.asnumpy(result['correction'][selected])
                    replay = np.asarray(model['checks'] @ loops.astype(np.int32).T).T % 2
                    exact = np.all(replay == target_full[None, :], axis=1)
                    if not exact.any():
                        continue
                    selected = selected[exact]
                    loops = loops[exact]
                    selected_owner = owner[selected]
                    delta = np.einsum('ij,ij->i', loops, signed[selected_owner], dtype=np.float64)
                    for local_result in range(len(delta)):
                        global_row = int(positions[selected_owner[local_result]])
                        value = float(delta[local_result])
                        if value < best[global_row, bit]:
                            best[global_row, bit] = value
                            if family == 'opposite':
                                best_opposite_loops[(global_row, bit)] = np.flatnonzero(loops[local_result]).astype(int).tolist()
    for bit in range(9):
        search(bit, np.flatnonzero(route_mask[:, bit]), 'opposite')
        cp.cuda.Stream.null.synchronize()
    for bit in range(9):
        positions = np.flatnonzero(route_mask[:, bit] & (best_opposite[:, bit] < -1e-09))
        search(bit, positions, 'same')
        cp.cuda.Stream.null.synchronize()
    margin = best_same - best_opposite
    opposite_wins_by_bit = route_mask & (margin > 1e-09)
    repaired_records = []
    changed = np.zeros(len(gids), bool)
    for row, record in enumerate(corrections):
        anchor = np.zeros(h.shape[1], np.uint8)
        anchor[np.asarray(record['correction_support'], np.int64)] = 1
        bits = np.flatnonzero(opposite_wins_by_bit[row])
        loops = []
        for bit in bits:
            local = np.zeros(h.shape[1], np.uint8)
            support = best_opposite_loops[(row, int(bit))]
            local[models[int(bit)]['columns'][support]] = 1
            assert not np.any(np.asarray(h @ local.astype(np.int32)).ravel() % 2)
            expected = np.zeros(logicals.shape[0], np.uint8)
            expected[bit] = 1
            assert np.array_equal(np.asarray(logicals @ local.astype(np.int32)).ravel() % 2, expected)
            loops.append(local)
        best_candidate = anchor.copy()
        best_cost = float(global_weights @ anchor)
        best_subset = 0
        for subset in range(1, 1 << len(loops)):
            candidate = anchor.copy()
            for local, loop in enumerate(loops):
                if subset >> local & 1:
                    candidate ^= loop
            candidate_cost = float(global_weights @ candidate)
            if candidate_cost < best_cost - 1e-09:
                best_candidate = candidate
                best_cost = candidate_cost
                best_subset = subset
        prediction = np.asarray(logicals @ best_candidate.astype(np.int32)).ravel() % 2
        assert np.array_equal(np.asarray(h @ best_candidate.astype(np.int32)).ravel() % 2, np.asarray(h @ anchor.astype(np.int32)).ravel() % 2)
        changed[row] = bool(best_subset)
        repaired = dict(record)
        repaired['correction_support'] = np.flatnonzero(best_candidate).astype(int).tolist()
        repaired['predicted_observables'] = prediction.astype(int).tolist()
        repaired_records.append(repaired)
    return PairedReview(repaired_records, changed, route_mask, best_opposite, best_same)


AMBIGUITY_LLR = 10.0

AMBIGUITY_ALPHAS = (0.7, 0.88, 0.99)

AMBIGUITY_STRENGTHS = (20.0, 50.0, 100.0)

AMBIGUITY_BATCH = 256

def ambiguity(model, review):
    """Recheck unchanged corrections where an improving opposite-coset loop trails the same-coset loop by at most ten LLR units."""
    h, logicals, probabilities = load_sparse(model / 'graph.npz')
    weights = np.log((1 - probabilities) / probabilities)
    base_corrections = review.corrections
    base_prediction = np.asarray([row['predicted_observables'] for row in base_corrections], np.uint8)
    changed, route_mask = review.changed, review.route_mask
    prior_opposite, prior_same = review.opposite_cost, review.same_cost
    paired = route_mask & np.isfinite(prior_opposite) & (prior_opposite < -1e-09)
    paired_margin = np.where(paired, prior_same - prior_opposite, -np.inf)
    maximum_margin = paired_margin.max(axis=1)
    selected = ~changed & (maximum_margin < -1e-09) & (maximum_margin >= -AMBIGUITY_LLR)
    selected_rows = np.flatnonzero(selected)
    if not len(selected_rows):
        return selected_rows, base_corrections
    anchors = np.zeros((len(selected_rows), h.shape[1]), np.uint8)
    for local, row in enumerate(selected_rows):
        support = np.asarray(base_corrections[row]['correction_support'], np.int64)
        anchors[local, support] = 1
    anchor_syndrome = np.asarray(h @ anchors.T.astype(np.int32)).T % 2
    anchor_logicals = np.asarray(logicals @ anchors.T.astype(np.int32)).T % 2
    assert np.array_equal(anchor_logicals, base_prediction[selected_rows])
    with np.load(model / 'triangles.npz', allow_pickle=False) as saved:
        triangles = saved['triangles'].copy()
        colors = saved['colors'].copy()
    ops = GpuReviewOps(h, logicals[:59], weights, triangles, colors, len(selected_rows))
    active = cp.ones(len(selected_rows), cp.bool_)
    queue = ops.queue(active)
    anchors_gpu = cp.asarray(np.ascontiguousarray(anchors.T))
    normalized_gpu, normalized_cost_gpu = ops.normalize(anchors_gpu, queue)
    cp.cuda.Stream.null.synchronize()
    normalized = cp.asnumpy(normalized_gpu).T
    normalized_cost = cp.asnumpy(normalized_cost_gpu)
    original_cost = anchors @ weights
    assert np.all(normalized_cost <= original_cost + 1e-08)
    assert np.array_equal(np.asarray(h @ normalized.T.astype(np.int32)).T % 2, anchor_syndrome)
    assert np.array_equal(np.asarray(logicals @ normalized.T.astype(np.int32)).T % 2, anchor_logicals)
    del normalized_gpu, anchors_gpu, ops
    cp.get_default_memory_pool().free_all_blocks()
    models = load_exchange_models(model / 'exchange.npz', model / 'bases.npz')
    best_opposite = np.full((len(selected_rows), 9), np.inf, np.float64)
    best_same = np.zeros((len(selected_rows), 9), np.float64)
    best_opposite_loop = {}

    def search(bit, locals_for_bit, family):
        if not len(locals_for_bit):
            return
        model = models[bit]
        columns = model['columns']
        local_anchor = normalized[locals_for_bit][:, columns]
        signed = model['weights'][None, :] * (1.0 - 2.0 * local_anchor.astype(np.float64))
        owners = []
        seeds = []
        strengths = []
        for owner in range(len(locals_for_bit)):
            occupied = np.flatnonzero(local_anchor[owner])
            owners.extend(np.repeat(owner, len(occupied) * len(AMBIGUITY_STRENGTHS)))
            seeds.extend(np.repeat(occupied, len(AMBIGUITY_STRENGTHS)))
            strengths.extend(np.tile(np.asarray(AMBIGUITY_STRENGTHS), len(occupied)))
        owners = np.asarray(owners, np.int32)
        seeds = np.asarray(seeds, np.int32)
        strengths = np.asarray(strengths, np.float32)
        if not len(owners):
            return
        target_full = model['target'] if family == 'opposite' else np.zeros_like(model['target'])
        best = best_opposite if family == 'opposite' else best_same
        for basis_index, rows in enumerate(model['rows']):
            decoder = GpuBatchedPriorWideCheckserial(model['checks'][rows], max_iterations=160, alpha_max=max(AMBIGUITY_ALPHAS), check_seed=20260911 + 7919 * basis_index + 104729 * bit)
            target_rows = target_full[rows]
            for alpha in AMBIGUITY_ALPHAS:
                decoder.alpha = cp.asarray(np.asarray([alpha * (1.0 - np.exp(-(iteration + 1) / 5.0)) for iteration in range(decoder.max_iterations)], np.float32))
                for start in range(0, len(owners), AMBIGUITY_BATCH):
                    stop = min(start + AMBIGUITY_BATCH, len(owners))
                    owner = owners[start:stop]
                    seed = seeds[start:stop]
                    strength = strengths[start:stop]
                    priors = np.ascontiguousarray(signed[owner], np.float32)
                    priors[np.arange(len(owner)), seed] = -strength
                    targets = np.ascontiguousarray(np.repeat(target_rows[None, :], len(owner), axis=0), np.uint8)
                    result = decoder.run(cp.asarray(targets), cp.asarray(priors), cap=160, workspace=decoder.allocate_workspace(len(owner)))
                    converged = cp.asnumpy(result['converged']).astype(bool)
                    if not converged.any():
                        continue
                    picked = np.flatnonzero(converged)
                    loops = cp.asnumpy(result['correction'][picked])
                    replay = np.asarray(model['checks'] @ loops.astype(np.int32).T).T % 2
                    exact = np.all(replay == target_full[None, :], axis=1)
                    if not exact.any():
                        continue
                    picked = picked[exact]
                    loops = loops[exact]
                    picked_owner = owner[picked]
                    delta = np.einsum('ij,ij->i', loops, signed[picked_owner], dtype=np.float64)
                    for result_index, value in enumerate(delta):
                        local_row = int(locals_for_bit[picked_owner[result_index]])
                        value = float(value)
                        if value < best[local_row, bit]:
                            best[local_row, bit] = value
                            if family == 'opposite':
                                best_opposite_loop[(local_row, bit)] = np.flatnonzero(loops[result_index]).astype(int).tolist()
    for bit in range(9):
        positions = np.flatnonzero(route_mask[selected_rows, bit])
        search(bit, positions, 'opposite')
        search(bit, positions, 'same')
        cp.cuda.Stream.null.synchronize()
    margin = best_same - best_opposite
    opposite_wins = route_mask[selected_rows] & (margin > 1e-09)
    final_corrections = list(base_corrections)
    for local_row, global_row in enumerate(selected_rows):
        anchor = normalized[local_row].copy()
        bits = np.flatnonzero(opposite_wins[local_row])
        loops = []
        for bit in bits:
            local = np.zeros(h.shape[1], np.uint8)
            support = best_opposite_loop[(local_row, int(bit))]
            local[models[int(bit)]['columns'][support]] = 1
            assert not np.any(np.asarray(h @ local.astype(np.int32)).ravel() % 2)
            expected = np.zeros(logicals.shape[0], np.uint8)
            expected[bit] = 1
            assert np.array_equal(np.asarray(logicals @ local.astype(np.int32)).ravel() % 2, expected)
            loops.append(local)
        best_candidate = anchor.copy()
        best_cost = float(weights @ anchor)
        for subset in range(1, 1 << len(loops)):
            candidate = anchor.copy()
            for loop_index, loop in enumerate(loops):
                if subset >> loop_index & 1:
                    candidate ^= loop
            candidate_cost = float(weights @ candidate)
            if candidate_cost < best_cost - 1e-09:
                best_candidate = candidate
                best_cost = candidate_cost
        prediction = np.asarray(logicals @ best_candidate.astype(np.int32)).ravel() % 2
        assert np.array_equal(np.asarray(h @ best_candidate.astype(np.int32)).ravel() % 2, anchor_syndrome[local_row])
        replacement = dict(base_corrections[global_row])
        replacement['correction_support'] = np.flatnonzero(best_candidate).astype(int).tolist()
        replacement['predicted_observables'] = prediction.astype(int).tolist()
        final_corrections[global_row] = replacement
    return selected_rows, final_corrections


def ambiguity_gari(model, selected_rows, prior_corrections, shot_ids, packed, full_packed):
    """Compare each selected correction with full-graph relay candidates for that shot."""
    packet_rows = {int(gid): i for i, gid in enumerate(shot_ids)}
    assert len(packet_rows) == len(shot_ids)
    with np.load(model / 'full_gari.npz', allow_pickle=False) as saved:
        h = _csr(saved, 'h')
        logicals = _csr(saved, 'l')
        probabilities = saved['probs']
        relevant = saved['gari_relevant_rows']
        priors = saved['gari_relevant_priors']
        bounds = saved['gari_col_block_bounds']
        n_detectors = int(saved['gari_n_detectors'])
        layers0 = saved['gari_layers']
        dc_pad = int(saved['dc_pad'])
        dv_pad = int(saved['dv_pad'])
    with np.load(model / 'answer_permutation.npz') as saved:
        permutation = saved['permutation']
    circuit_h, circuit_l, circuit_p = load_sparse(model / 'graph.npz')
    lo, hi = map(int, bounds[3:5])
    circuit_weights = np.log((1 - np.clip(circuit_p, 1e-300, 0.5 - 1e-12)) / np.clip(circuit_p, 1e-300, 0.5 - 1e-12))
    assert np.array_equal(_answer_permutation(h, logicals, relevant, lo, hi, circuit_h, circuit_l), permutation)
    assert np.allclose(priors, circuit_p[permutation], rtol=1e-11, atol=1e-15)
    llr = np.log((1 - np.clip(probabilities, 1e-300, 0.5 - 1e-12)) / np.clip(probabilities, 1e-300, 0.5 - 1e-12)).astype(np.float32)
    weight_llr = np.zeros(h.shape[1], np.float32)
    weight_llr[lo:hi] = np.abs(np.log((1 - np.clip(priors, 1e-300, 0.5 - 1e-12)) / np.clip(priors, 1e-300, 0.5 - 1e-12))).astype(np.float32)
    divided = np.linspace(int(layers0[2, 0]), int(layers0[2, 1]), 65, dtype=np.int64)
    layers = [tuple(map(int, row)) for row in layers0[:2]] + [(int(a), int(b)) for a, b in zip(divided[:-1], divided[1:]) if b > a]
    final_corrections = list(prior_corrections)
    for source_row in selected_rows:
        gid = prior_corrections[source_row]['global_shot']
        i = packet_rows[gid]
        packed_selected, stored_full = packed[i], full_packed[i]
        selected_syndrome = np.unpackbits(packed_selected, count=circuit_h.shape[0], bitorder='little')
        if stored_full.shape == (n_detectors,):
            full_syndrome = stored_full.astype(np.uint8, copy=False)
        else:
            assert stored_full.shape == ((n_detectors + 7) // 8,)
            full_syndrome = np.unpackbits(stored_full, count=n_detectors, bitorder='little').astype(np.uint8, copy=False)
        assert np.array_equal(full_syndrome[relevant], selected_syndrome)
        target = np.zeros(h.shape[0], np.uint8)
        target[:n_detectors] = full_syndrome
        incumbent = np.zeros(circuit_h.shape[1], np.uint8)
        incumbent[np.asarray(prior_corrections[source_row]['correction_support'], np.int64)] = 1
        assert np.array_equal(np.asarray(circuit_h @ incumbent.astype(np.int32)).ravel() % 2, selected_syndrome)
        incumbent_prediction = np.asarray(circuit_l @ incumbent.astype(np.int32)).ravel() % 2
        members = [{'name': 'normalized_incumbent', 'syndrome_residual': 0, 'answer_weight': int(incumbent.sum()), 'answer_llr_cost': float(circuit_weights @ incumbent), 'correction_support': np.flatnonzero(incumbent).astype(int).tolist(), 'predicted_observables': incumbent_prediction.astype(int).tolist()}]
        for spec in SCHEDULES:
            name, repeats, scale, noise, sets, iterations, gamma0, gamma0_iters, gamma_center, gamma_width, alpha, alpha_const, tau = spec
            phase = QuorumPhase('GARI_' + name, [(scale, noise)], num_sets=sets, leg_max_iter=iterations, gamma0=gamma0, gamma0_iters=gamma0_iters, gamma_center=gamma_center, gamma_width=gamma_width, alpha=alpha, alpha_const=alpha_const, tau=tau, quorum=1)
            decoder = LayeredQuorumBP(h, llr, obs_matrix=logicals, K=64, phase=phase, batch_size=16, dc_pad=dc_pad, dv_pad=dv_pad, base_seed=_seed32('full-gari-relay', name), rebatch=True, num_slots=1, n_warps=32, conv_rows=relevant, weight_llr=weight_llr, layers=layers)
            result = decoder.run(np.repeat(target[None, :], repeats, axis=0), run_phase2=True)
            cp.cuda.Stream.null.synchronize()
            for member_index, correction in enumerate(np.asarray(result['correction'], np.uint8)):
                answer = np.zeros(hi - lo, np.uint8)
                answer[permutation] = correction[lo:hi]
                syndrome_residual = np.asarray(circuit_h @ answer.astype(np.int32)).ravel() % 2 ^ selected_syndrome
                prediction = np.asarray(circuit_l @ answer.astype(np.int32)).ravel() % 2
                members.append({'name': f'{name}_m{member_index:03d}', 'syndrome_residual': int(syndrome_residual.sum()), 'answer_weight': int(answer.sum()), 'answer_llr_cost': float(circuit_weights @ answer), 'correction_support': np.flatnonzero(answer).astype(int).tolist(), 'predicted_observables': prediction.astype(int).tolist()})
            del decoder, result
            gc.collect()
            cp.get_default_memory_pool().free_all_blocks()
        chosen = min((row for row in members if row['syndrome_residual'] == 0), key=lambda row: (row['answer_llr_cost'], row['answer_weight'], row['name']))
        replacement = dict(prior_corrections[source_row])
        replacement['correction_support'] = chosen['correction_support']
        replacement['predicted_observables'] = chosen['predicted_observables']
        final_corrections[source_row] = replacement
    return final_corrections

SHARED_PRIOR_INIT = 'for(int j=lane;j<n;j+=32)llr[j]=prior[j];'

BATCHED_PRIOR_INIT = 'for(int j=lane;j<n;j+=32)llr[j]=prior[(long long)b*n+j];'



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



packet_checkserial_batched_prior_wide_rows_KERNEL = packet_checkserial_wide_rows_KERNEL.replace(SHARED_PRIOR_INIT, BATCHED_PRIOR_INIT).replace('(k&1)*4096+k', '(k&1)*8192+k').replace('key%4096', 'key%8192')

class GpuBatchedPriorWideCheckserial:
    """Run ordinary layered min-sum with a separate prior for every shot."""

    def __init__(self, checks, max_iterations=200, alpha_max=0.85, check_seed=9902):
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
        self.n, self.m, self.edges = (h.shape[1], h.shape[0], h.nnz)
        self.max_iterations = max_iterations
        self.ptr = cp.asarray(h.indptr, dtype=cp.int32)
        self.indices = cp.asarray(h.indices, dtype=cp.int32)
        self.orders = cp.asarray(row_orders(self.m, max_iterations, check_seed))
        self.alpha = cp.asarray(np.asarray([alpha_max * (1.0 - np.exp(-(iteration + 1) / 5.0)) for iteration in range(max_iterations)], np.float32))
        self.kernel = cp.RawKernel(packet_checkserial_batched_prior_wide_rows_KERNEL, 'checkserial_challenge', options=('--std=c++11', '--fmad=false'))
        self.kernel.compile()

    def allocate_workspace(self, batch):
        cp = self.cp
        assert isinstance(batch, int) and batch > 0
        return {'posterior': cp.empty((batch, self.n), cp.float32), 'messages': cp.empty((batch, self.edges), cp.float32), 'correction': cp.empty((batch, self.n), cp.uint8), 'iterations': cp.empty(batch, cp.int32), 'converged': cp.empty(batch, cp.int32), 'residual': cp.empty(batch, cp.int32)}

    def run(self, syndrome, prior, *, cap, workspace):
        """Launch without allocation or synchronization on resident inputs."""
        cp = self.cp
        assert syndrome.dtype == cp.uint8 and syndrome.ndim == 2
        batch = int(syndrome.shape[0])
        assert batch > 0 and syndrome.shape == (batch, self.m)
        assert syndrome.flags.c_contiguous
        assert prior.dtype == cp.float32 and prior.shape == (batch, self.n)
        assert prior.flags.c_contiguous
        assert isinstance(cap, int) and 1 <= cap <= self.max_iterations
        shapes = {'posterior': ((batch, self.n), cp.float32), 'messages': ((batch, self.edges), cp.float32), 'correction': ((batch, self.n), cp.uint8), 'iterations': ((batch,), cp.int32), 'converged': ((batch,), cp.int32), 'residual': ((batch,), cp.int32)}
        for name, (shape, dtype) in shapes.items():
            value = workspace[name]
            assert value.shape == shape and value.dtype == dtype
            assert value.flags.c_contiguous
        self.kernel((batch,), (32,), (self.ptr, self.indices, self.orders, self.alpha, syndrome, prior, workspace['posterior'], workspace['messages'], workspace['correction'], workspace['iterations'], workspace['converged'], workspace['residual'], np.int32(self.n), np.int32(self.m), np.int32(self.edges), np.int32(batch), np.int32(cap)))
        return {name: workspace[name] for name in ('correction', 'posterior', 'iterations', 'converged', 'residual')}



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



CUDA = """
extern "C" __global__ void active_queue(const unsigned char* active,int* ids,int* count,int B) {
  int b=blockIdx.x*blockDim.x+threadIdx.x;
  if(b<B && active[b])ids[atomicAdd(count,1)]=b;
}
extern "C" __global__ void parity(const int* ptr,const int* col,const unsigned char* bits,
 unsigned char* out,const int* ids,const int* count,int rows,int n,int B,int rowmajor,int fliplast) {
  int C=count[0]; if(!C)return;
  for(long long k=(long long)blockIdx.x*blockDim.x+threadIdx.x;k<(long long)rows*C;k+=(long long)gridDim.x*blockDim.x) {
    int r=k/C,b=ids[k%C];unsigned char s=0;
    for(int e=ptr[r];e<ptr[r+1];e++)s^=bits[rowmajor?(long long)b*n+col[e]:(long long)col[e]*B+b];
    out[(long long)r*B+b]=s^(fliplast && r==rows-1);
  }
}
extern "C" __global__ void select_rows(const unsigned char* target,const int* rows,unsigned char* out,
 const int* ids,const int* count,int m,int B) {
  int C=count[0];if(!C)return;
  for(long long k=(long long)blockIdx.x*blockDim.x+threadIdx.x;k<(long long)m*C;k+=(long long)gridDim.x*blockDim.x) {
    int r=k/C,b=ids[k%C];out[(long long)b*m+r]=target[(long long)rows[r]*B+b];
  }
}
extern "C" __global__ void splice(const unsigned char* anchor,const unsigned char* local,const int* inverse,
 unsigned char* out,const int* ids,const int* count,int n,int nl,int B) {
  int C=count[0];if(!C)return;
  for(long long k=(long long)blockIdx.x*blockDim.x+threadIdx.x;k<(long long)n*C;k+=(long long)gridDim.x*blockDim.x) {
    int j=k/C,b=ids[k%C],c=inverse[j];out[(long long)j*B+b]=c<0?anchor[(long long)j*B+b]:local[(long long)b*nl+c];
  }
}
extern "C" __global__ void compare_columns(const unsigned char* a,const unsigned char* b,unsigned char* same,
 const int* ids,const int* count,int n,int B) {
  int q=blockIdx.x*blockDim.x+threadIdx.x;if(q>=count[0])return;int shot=ids[q];
  unsigned char equal=1;for(int j=0;j<n;j++)if(a[(long long)j*B+shot]!=b[(long long)j*B+shot]){equal=0;break;}
  same[shot]=equal;
}
extern "C" __global__ void copy_columns(const unsigned char* src,unsigned char* dst,
 const int* ids,const int* count,int n,int B) {
  int C=count[0];if(!C)return;
  for(long long k=(long long)blockIdx.x*blockDim.x+threadIdx.x;k<(long long)n*C;k+=(long long)gridDim.x*blockDim.x) {
    int j=k/C,b=ids[k%C];dst[(long long)j*B+b]=src[(long long)j*B+b];
  }
}
// kernel. The queue changes which shot is assigned, not its arithmetic.
extern "C" __global__ void channel_cost(const unsigned char* bits,const double* weight,double* out,
 const int* ids,const int* count,int n,int B) {
  const int x=threadIdx.x,lane=threadIdx.y,q=blockIdx.x*32+x;
  __shared__ double sums[4][32]; double value=0.;
  int b=q<count[0]?ids[q]:0;
  if(q<count[0])for(int j=lane;j<n;j+=4)if(bits[(long long)j*B+b])value+=weight[j];
  sums[lane][x]=value;__syncthreads();
  if(lane==0 && q<count[0])out[b]=((sums[0][x]+sums[1][x])+sums[2][x])+sums[3][x];
}
// colors contain disjoint columns, so updates within a color commute exactly.
// All four orders, four passes each, use the original word as their start.
extern "C" __global__ void quad_normalize(const unsigned char* original,unsigned char* scratch,
 unsigned char* best,double* out,const int* tri,const int* ptr,const int* orders,const double* weight,
 const int* ids,const int* count,int n,int B) {
  int q=blockIdx.x;if(q>=count[0])return;int b=ids[q],t=threadIdx.x;
  __shared__ double sums[4],bestcost;__shared__ int take;
  for(int order=0;order<4;order++) {
    for(int j=t;j<n;j+=blockDim.x)scratch[(long long)j*B+b]=original[(long long)j*B+b];
    __syncthreads();
    for(int pass=0;pass<4;pass++)for(int ci=0;ci<18;ci++) {
      int color=orders[order*18+ci];
      for(int i=ptr[color]+t;i<ptr[color+1];i+=blockDim.x) {
        long long k0=(long long)tri[3*i]*B+b,k1=(long long)tri[3*i+1]*B+b,k2=(long long)tri[3*i+2]*B+b;
        if((int)scratch[k0]+scratch[k1]+scratch[k2]>=2){scratch[k0]^=1;scratch[k1]^=1;scratch[k2]^=1;}
      }
      __syncthreads();
    }
    if(t<4){double v=0.;for(int j=t;j<n;j+=4)if(scratch[(long long)j*B+b])v+=weight[j];sums[t]=v;}
    __syncthreads();
    if(t==0){double cost=((sums[0]+sums[1])+sums[2])+sums[3];take=order==0 || cost<bestcost;if(take)bestcost=cost;}
    __syncthreads();
    if(take)for(int j=t;j<n;j+=blockDim.x)best[(long long)j*B+b]=scratch[(long long)j*B+b];
    __syncthreads();
  }
  if(t==0)out[b]=bestcost;
}
"""

def canonical_binary(matrix):
    h = matrix.tocsr(copy=True)
    assert np.all(h.data == 1) and h.nnz < 2 ** 31 and (h.shape[1] < 2 ** 31)
    h.sort_indices()
    for r in range(h.shape[0]):
        row = h.indices[h.indptr[r]:h.indptr[r + 1]]
        assert np.unique(row).size == row.size
    return h.astype(np.uint8)

class GpuReviewOps:
    """All runtime heavy kernels use a resident active-shot queue."""

    def __init__(self, h, l, weights, triangles, colors, batch):
        import cupy as cp
        self.xp = cp
        self.batch, self.n = (batch, h.shape[1])
        assert batch > 0 and l.shape == (59, self.n)
        self.h, self.l = (self.matrix(h), self.matrix(l))
        w = np.asarray(weights, np.float64)
        assert w.shape == (self.n,) and np.all(np.isfinite(w)) and np.all(w > 0)
        triangles = np.asarray(triangles, np.int32)
        colors = np.asarray(colors)
        assert triangles.ndim == 2 and triangles.shape[1] == 3 and (colors.shape == (len(triangles),))
        assert np.all((triangles >= 0) & (triangles < self.n))
        assert np.array_equal(np.unique(colors), np.arange(18))
        margin = w[triangles].sum(axis=1) - 2 * w[triangles].max(axis=1)
        assert np.all(margin > 1e-08)
        self.minimum_triangle_margin = float(margin.min())
        hc, lc = (h.tocsc(), l.tocsc())
        for start in range(0, len(triangles), 4096):
            t = triangles[start:start + 4096]
            for m in (hc, lc):
                z = (m[:, t[:, 0]] + m[:, t[:, 1]] + m[:, t[:, 2]]).tocoo()
                assert not np.any(z.data % 2)
        grouped = [triangles[colors == c] for c in range(18)]
        for g in grouped:
            assert np.unique(g).size == g.size
        self.tri = cp.asarray(np.concatenate(grouped).ravel())
        self.tri_ptr = cp.asarray(np.cumsum([0] + [len(g) for g in grouped]), dtype=cp.int32)
        orders = [np.arange(18), np.arange(18)[::-1], np.random.default_rng(9973).permutation(18), np.random.default_rng(404).permutation(18)]
        self.orders = cp.asarray(np.asarray(orders, np.int32))
        self.weights = cp.asarray(w)
        names = ('active_queue', 'parity', 'select_rows', 'splice', 'compare_columns', 'copy_columns', 'channel_cost', 'quad_normalize')
        self.kernels = {name: cp.RawKernel(CUDA, name, options=('--std=c++11', '--fmad=false')) for name in names}
        for kernel in self.kernels.values():
            kernel.compile()

    def matrix(self, h):
        cp = self.xp
        h = canonical_binary(h)
        return (cp.asarray(h.indptr, dtype=cp.int32), cp.asarray(h.indices, dtype=cp.int32), h.shape)

    def queue(self, active):
        cp = self.xp
        assert active.shape == (self.batch,) and active.dtype == cp.bool_ and active.flags.c_contiguous
        ids = cp.empty(self.batch, cp.int32)
        count = cp.zeros(1, cp.int32)
        self.kernels['active_queue'](((self.batch + 255) // 256,), (256,), (active, ids, count, np.int32(self.batch)))
        return (ids, count)

    def _launch(self, name, args):
        self.kernels[name]((256,), (256,), args)

    def parity(self, matrix, bits, queue, *, rowmajor=False, fliplast=False):
        cp = self.xp
        ptr, col, (rows, n) = matrix
        assert bits.dtype == cp.uint8 and bits.flags.c_contiguous
        assert bits.shape == ((self.batch, n) if rowmajor else (n, self.batch))
        out = cp.empty((rows, self.batch), cp.uint8)
        self._launch('parity', (ptr, col, bits, out, *queue, np.int32(rows), np.int32(n), np.int32(self.batch), np.int32(rowmajor), np.int32(fliplast)))
        return out

    def same(self, a, b, queue):
        cp = self.xp
        assert a.shape == b.shape and a.shape[1] == self.batch
        assert a.dtype == b.dtype == cp.uint8 and a.flags.c_contiguous and b.flags.c_contiguous
        out = cp.zeros(self.batch, cp.bool_)
        self.kernels['compare_columns'](((self.batch + 255) // 256,), (256,), (a, b, out, *queue, np.int32(a.shape[0]), np.int32(self.batch)))
        return out

    def syndrome(self, target, rows, queue):
        cp = self.xp
        out = cp.empty((self.batch, len(rows)), cp.uint8)
        self._launch('select_rows', (target, rows, out, *queue, np.int32(len(rows)), np.int32(self.batch)))
        return out

    def splice(self, anchor, local, inverse, queue):
        cp = self.xp
        out = cp.empty_like(anchor)
        self._launch('splice', (anchor, local, inverse, out, *queue, np.int32(self.n), np.int32(local.shape[1]), np.int32(self.batch)))
        return out

    def copy(self, source, destination, queue):
        self._launch('copy_columns', (source, destination, *queue, np.int32(self.n), np.int32(self.batch)))

    def cost(self, bits, queue):
        cp = self.xp
        out = cp.full(self.batch, cp.inf, cp.float64)
        self.kernels['channel_cost'](((self.batch + 31) // 32,), (32, 4), (bits, self.weights, out, *queue, np.int32(self.n), np.int32(self.batch)))
        return out

    def normalize(self, bits, queue):
        cp = self.xp
        scratch = cp.empty_like(bits)
        best = cp.empty_like(bits)
        cost = cp.full(self.batch, cp.inf, cp.float64)
        self.kernels['quad_normalize']((self.batch,), (256,), (bits, scratch, best, cost, self.tri, self.tri_ptr, self.orders, self.weights, *queue, np.int32(self.n), np.int32(self.batch)))
        return (best, cost)

def load_sparse(path):
    with np.load(path, allow_pickle=False) as z:
        matrices = [sp.csc_matrix((z[p + '_data'], z[p + '_indices'], z[p + '_indptr']), shape=tuple(z[p + '_shape'])).tocsr() for p in ('h', 'l')]
        return (*matrices, np.asarray(z['probabilities']))
