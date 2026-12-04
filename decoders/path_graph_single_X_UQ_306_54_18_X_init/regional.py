"""Local coset review and seeded recovery of single-X shots deferred by BP and OSD."""
from __future__ import annotations

from contextvars import ContextVar
from decoders.shared.parity_ip import configure_license
from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init.decoder import packet_t2_relay_first_exact_hybrid_build_decoder_class as build_decoder_class
from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib
import json, math
import os
import inspect
import numpy as np
import gc, time
import pickle
import scipy.sparse as sp
import textwrap



# Model paths

model_root = Path(__file__).resolve().parent / 'parameters/X_init'

work_root = ContextVar('surgery_work')


# Local review

local_review_WORKERS = 4

METRIC_CUTOFF = -40.0

OSD_COST_CUTOFF = 1100.0

R_RELAY_CUTOFF = 11

TOP_Z1_RELAY_CUTOFF = 2.0

SECOND_Z_RELAY_CUTOFF = 2.0

THIRD_Z_RELAY_CUTOFF = 2.0

ADJACENT_Z1_CUTOFF = 3.0

ADJACENT_Z2_CUTOFF = 2.0

INDEPENDENT_CHALLENGE_MEMBERS = ((20260919, 0.0, 8), (30260938, 0.025, 20))

INDEPENDENT_CHALLENGE_TOP_Z = 5.0

def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(8 << 20), b''):
            digest.update(block)
    return digest.hexdigest()

REFERENCE_CUTOFF = 79.12277455481902

REFERENCE_CALIBRATION_SHA256 = 'e8d3aba24f849666e1a1edae1abd09d559df5e83dfc1ed30a5f63f0973cf065e'

def local_review():
    import gc, multiprocessing, pickle, time
    import numpy as np
    import scipy.sparse as sp
    import cupy as cp
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init.layered_bp import RelayPhase

    def atomic_npz(path, **values):
        temporary = path.with_name(path.name + '.tmp')
        with temporary.open('wb') as handle:
            np.savez_compressed(handle, **values)
        temporary.replace(path)
    started = time.monotonic()
    out = work_root.get() / 'front'
    out.mkdir()
    inputs = work_root.get() / 'retained'
    population = 'all'
    h, l, p = load_sparse(str(model_root / 'graph.npz'))
    w = np.log((1 - p) / p)
    ncol = h.shape[1]
    ncheck = h.shape[0]
    with np.load(inputs / 'review_input.npz', allow_pickle=False) as saved:
        gid = saved['global_shot'].copy()
        syndrome = saved['syndrome'].copy()
        osd_prediction = saved['osd_prediction'].copy()
        global_R = saved['global_R'].copy()
        original_cost = saved['original_cost'].copy()
        correction = sp.csr_matrix((np.ones(len(saved['correction_indices']), np.uint8), saved['correction_indices'], saved['correction_indptr']), shape=tuple(saved['correction_shape']))
    count = len(gid)
    assert count > 0 and np.all(np.diff(gid) > 0)
    assert np.array_equal(five_packet_decoder_common_parity(correction, h), syndrome)
    assert np.array_equal(five_packet_decoder_common_parity(correction, l), osd_prediction)
    deferred = np.arange(count, dtype=np.int64)
    global_lo = 0
    shard = 'merged'
    ctx = multiprocessing.get_context('spawn')
    matching_delta, matching_cost_change = matching_challenge(h, l, p, correction)
    matching_review = np.any(matching_delta, axis=1)
    matching_route_position, matching_route_bit = np.nonzero(matching_delta[:, :18])
    routing = dict(np.load(str(model_root / 'routing.npz')))
    final_surgery_cost = np.asarray(correction @ routing['bin_weights'])
    assert file_sha256(str(model_root / 'calibration.npz')) == REFERENCE_CALIBRATION_SHA256
    with np.load(str(model_root / 'calibration.npz'), allow_pickle=False) as calibration:
        routing_mean = calibration['mean'].copy()
        routing_sd = calibration['sd'].copy()
    z = (final_surgery_cost - routing_mean) / routing_sd
    top = np.argsort(-np.rint(z / 1e-08), axis=1, kind='stable')[:, :3]
    top_z = np.take_along_axis(z, top, axis=1)
    third = top_z[:, 2]
    selected = np.zeros((len(deferred), 18), bool)
    selected[np.arange(len(deferred)), top[:, 0]] = True
    adjacent_signal = (top_z[:, 0] >= ADJACENT_Z1_CUTOFF) & (top_z[:, 1] >= ADJACENT_Z2_CUTOFF) & (np.abs(top[:, 0].astype(np.int16) - top[:, 1].astype(np.int16)) == 1)
    ambiguous = np.flatnonzero(third >= 1.5)
    for k in (1, 2):
        selected[ambiguous, top[ambiguous, k]] = True
    pairs = int(selected.sum())
    ready = ctx.Queue()
    local_pool = ctx.Pool(local_review_WORKERS, initializer=initialize_paired_osd_workers, initargs=(str(model_root / 'regions.npz'), ready))
    local_pids = sorted((ready.get(timeout=180) for _ in range(local_review_WORKERS)))
    assert len(set(local_pids)) == local_review_WORKERS
    raw = dict(np.load(str(model_root / 'regions.npz')))
    models = {bit: model(raw, bit) for bit in range(18)}
    for bit, m in models.items():
        exact = sp.vstack([h[m['phase']][:, m['columns']], l[:, m['columns']]], format='csr')
        assert (exact != m['checks']).nnz == 0
    cfg = 15
    presentation, alpha, sigma, cap = all_configs()[cfg]
    assert sigma == 0

    def paired_bp(m, bit, local):
        decoder = GpuBatchedPriorWideCheckserial(m['checks'][m['rows'][presentation]], max_iterations=cap, alpha_max=alpha, check_seed=20260909 + 7919 * cfg + 104729 * bit)
        signed = m['weights'] * (1 - 2 * local.astype(float))
        prior = cp.asarray(np.ascontiguousarray(signed, np.float32))
        hard = []
        post = []
        conv = []
        workspace = decoder.allocate_workspace(len(local))
        for outcome in (0, 1):
            target = np.repeat((m['target'][m['rows'][presentation]] * outcome)[None, :], len(local), axis=0)
            rr = decoder.run(cp.asarray(np.ascontiguousarray(target)), prior, cap=cap, workspace=workspace)
            hard.append(cp.asnumpy(rr['correction']))
            post.append(cp.asnumpy(rr['posterior']))
            conv.append(cp.asnumpy(rr['converged']))
        return (np.asarray(hard), np.asarray(post), np.asarray(conv))
    gap = np.full(len(deferred), np.inf)
    best_bit = np.full(len(deferred), -1, np.int8)
    same_best = np.full(len(deferred), np.nan)
    opp_best = np.full(len(deferred), np.nan)
    local_repair = np.zeros((len(deferred), 2), np.int16)
    bp_converged = np.zeros((len(deferred), 2), bool)
    for bit, m in models.items():
        positions = np.flatnonzero(selected[:, bit])
        pending = None
        batch = 512

        def consume(job):
            nonlocal pending
            rows = [r for group in job.get() for r in group]
            assert len(rows) % 2 == 0
            for j in range(0, len(rows), 2):
                a, b = (rows[j], rows[j + 1])
                assert a[0] == b[0] and a[1] == 0 and (b[1] == 1)
                pos = a[0]
                candidate_gap = b[2] - min(a[2], 0.0)
                if candidate_gap < gap[pos]:
                    gap[pos] = candidate_gap
                    best_bit[pos] = bit
                    same_best[pos] = a[2]
                    opp_best[pos] = b[2]
                    local_repair[pos] = [a[3], b[3]]
            pending = None
        for off in range(0, len(positions), batch):
            pos = positions[off:off + batch]
            anchor = correction[pos][:, m['columns']].toarray()
            hard, post, conv = paired_bp(m, bit, anchor)
            if pending is not None:
                consume(pending)
            tasks2 = [(bit, pos[j:j + 8], anchor[j:j + 8].copy(), hard[:, j:j + 8].copy(), post[:, j:j + 8].copy()) for j in range(0, len(pos), 8)]
            pending = local_pool.map_async(complete_score, tasks2, chunksize=1)
            bp_converged[pos] = conv.T
        if pending is not None:
            consume(pending)
    local_pool.close()
    local_pool.join()
    assert np.isfinite(gap).all() and (best_bit >= 0).all()
    metric = gap - 3 * global_R
    metric_defer = metric <= METRIC_CUTOFF
    cost_defer = original_cost >= OSD_COST_CUTOFF
    relay_cutoff = REFERENCE_CUTOFF
    bottom_mask = np.rint(metric / 1e-10) <= np.rint(relay_cutoff / 1e-10)
    highR_mask = global_R >= R_RELAY_CUTOFF
    top_z1_mask = top_z[:, 0] >= TOP_Z1_RELAY_CUTOFF
    relay_position = np.flatnonzero((bottom_mask | highR_mask | top_z1_mask | adjacent_signal) & ~cost_defer)
    bottom_position = np.flatnonzero(bottom_mask & ~cost_defer)
    highR_position = np.flatnonzero(highR_mask & ~cost_defer)
    top_z1_position = np.flatnonzero(top_z1_mask & ~cost_defer)
    adjacent_position = np.flatnonzero(adjacent_signal & ~cost_defer)
    global_OSD_count = count
    global_bottom_count = int(bottom_mask.sum())
    global_relay_count = len(relay_position)
    relay_count = len(relay_position)
    relay_selected = np.zeros(len(deferred), bool)
    relay_selected[relay_position] = True
    bottom_selected = np.zeros(len(deferred), bool)
    bottom_selected[bottom_position] = True
    highR_selected = np.zeros(len(deferred), bool)
    highR_selected[highR_position] = True
    top_z1_selected = np.zeros(len(deferred), bool)
    top_z1_selected[top_z1_position] = True
    adjacent_selected = np.zeros(len(deferred), bool)
    adjacent_selected[adjacent_position] = True
    route_positions = []
    route_bits = []
    route_is_primary = []
    for pos in relay_position:
        bits = [int(best_bit[pos])]
        if int(top[pos, 0]) not in bits:
            bits.append(int(top[pos, 0]))
        if top_z[pos, 1] >= SECOND_Z_RELAY_CUTOFF or adjacent_signal[pos]:
            for bit in top[pos, :2]:
                if int(bit) not in bits:
                    bits.append(int(bit))
        if top_z[pos, 2] >= THIRD_Z_RELAY_CUTOFF:
            for bit in top[pos, :3]:
                if int(bit) not in bits:
                    bits.append(int(bit))
        for j, bit in enumerate(bits):
            route_positions.append(int(pos))
            route_bits.append(bit)
            route_is_primary.append(j == 0)
    relay_route_position = np.asarray(route_positions, np.int64)
    relay_bit = np.asarray(route_bits, np.int8)
    relay_is_primary = np.asarray(route_is_primary, bool)
    relay_route_count = len(relay_route_position)
    assert not np.any(cost_defer[relay_position])
    assert len(set(zip(relay_route_position.tolist(), relay_bit.tolist()))) == relay_route_count
    assert np.array_equal(np.unique(relay_route_position), relay_position)
    assert np.array_equal(relay_route_position[relay_is_primary], relay_position)
    for pos in relay_position[top_z[relay_position, 1] >= SECOND_Z_RELAY_CUTOFF]:
        routed = set(relay_bit[relay_route_position == pos].tolist())
        assert set(top[pos, :2].tolist()) <= routed
    for pos in relay_position[adjacent_signal[relay_position]]:
        routed = set(relay_bit[relay_route_position == pos].tolist())
        assert set(top[pos, :2].tolist()) <= routed
    for pos in relay_position[top_z[relay_position, 2] >= THIRD_Z_RELAY_CUTOFF]:
        routed = set(relay_bit[relay_route_position == pos].tolist())
        assert set(top[pos, :3].tolist()) <= routed
    route_multiplicity = np.bincount(relay_route_position, minlength=len(deferred))
    multi_route_selected = int(np.count_nonzero(route_multiplicity[relay_position] > 1))
    third_z_route_selected = int(np.count_nonzero(top_z[relay_position, 2] >= THIRD_Z_RELAY_CUTOFF))
    relay_models = np.load(str(model_root / 'relay.npz'), allow_pickle=False)
    Relay, _, relay_metadata, _ = build_decoder_class()
    relay_converged = np.zeros(relay_route_count, bool)
    relay_local_prediction = np.zeros((relay_route_count, l.shape[0]), np.uint8)
    anchor_local_prediction = np.zeros((relay_route_count, l.shape[0]), np.uint8)
    relay_delta = np.full(relay_route_count, np.nan, np.float64)
    relay_reports = []
    candidate_route_rows = []
    candidate_supports = []

    def load_csr(saved, prefix):
        return sp.csr_matrix((saved[prefix + 'data'], saved[prefix + 'indices'], saved[prefix + 'indptr']), shape=tuple(map(int, saved[prefix + 'shape'])))

    def dense_parity(dense, matrix):
        return (sp.csr_matrix(dense) @ matrix.T).toarray().astype(np.uint8) & 1
    for bit in range(18):
        output_rows = np.flatnonzero(relay_bit == bit)
        positions = relay_route_position[output_rows]
        prefix = f'b{bit}_'
        columns = relay_models[prefix + 'columns']
        weights = relay_models[prefix + 'weights'].astype(np.float32)
        local_h = load_csr(relay_models, prefix + 'h_').astype(np.uint8)
        local_l = load_csr(relay_models, prefix + 'l_').astype(np.uint8)
        requested = local_l[bit].tocsr()
        phase = RelayPhase(f'free_b{bit}', [(1.0, 0.0)], num_sets=40, leg_max_iter=60, gamma0=0.1, gamma0_iters=80, gamma_center=0.21, gamma_width=0.9, alpha=1.0, alpha_const=True, tau=5.0, quorum=3)
        build_tick = time.monotonic()
        decoder = Relay(local_h, weights, obs_matrix=requested, K=16, phase=phase, batch_size=256, num_slots=1, prebuild_bundles=False, dc_pad=int(np.diff(local_h.indptr).max()), dv_pad=int(np.diff(local_h.tocsc().indptr).max()), base_seed=12345 + 104729 * bit)
        relay_build = time.monotonic() - build_tick
        decode_time = 0.0
        calls = 0
        first_call = None
        for off in range(0, len(positions), 256):
            stop = min(off + 256, len(positions))
            ids = positions[off:stop]
            rows = output_rows[off:stop]
            anchor = correction[ids][:, columns].toarray().astype(np.uint8)
            local_syndrome = dense_parity(anchor, local_h)
            tick = time.monotonic()
            rr = decoder.run(local_syndrome, run_phase2=True)
            cp.cuda.Stream.null.synchronize()
            elapsed = time.monotonic() - tick
            if first_call is None:
                first_call = elapsed
            decode_time += elapsed
            calls += 1
            word = np.asarray(rr['correction'], np.uint8)
            conv = np.asarray(rr['converged'], bool)
            replay = dense_parity(word, local_h)
            assert not np.any(conv & np.any(replay != local_syndrome, axis=1))
            word_prediction = dense_parity(word, local_l)
            anchor_prediction = dense_parity(anchor, local_l)
            relay_converged[rows] = conv
            relay_local_prediction[rows] = word_prediction
            anchor_local_prediction[rows] = anchor_prediction
            relay_delta[rows] = word @ weights.astype(np.float64) - anchor @ weights.astype(np.float64)
            changed = np.flatnonzero(conv & np.any(word_prediction ^ anchor_prediction, axis=1))
            for j in changed:
                route_row = int(rows[j])
                incumbent = correction[int(ids[j])].indices
                outside = np.setdiff1d(incumbent, columns, assume_unique=False)
                replacement = columns[np.flatnonzero(word[j])]
                candidate_route_rows.append(route_row)
                candidate_supports.append(np.union1d(outside, replacement).astype(np.int32))
        relay_reports.append(dict(bit=bit, selected=len(positions), converged=int(relay_converged[output_rows].sum()), build_seconds=relay_build, decode_seconds=decode_time, calls=calls, first_call_seconds=first_call))
        del decoder
        gc.collect()
        cp.get_default_memory_pool().free_all_blocks()
    relay_logical_delta = anchor_local_prediction ^ relay_local_prediction
    relay_change_count = relay_logical_delta.sum(axis=1)
    relay_route_only = (relay_change_count == 0) | (relay_change_count == 1) & relay_logical_delta[np.arange(relay_route_count), relay_bit].astype(bool)
    relay_valid = relay_converged & relay_route_only
    route_failed = np.zeros(len(deferred), bool)
    np.logical_or.at(route_failed, relay_route_position, ~relay_valid)
    combined_toggle = np.zeros_like(osd_prediction)
    for row in np.flatnonzero(relay_valid):
        pos = relay_route_position[row]
        bit = relay_bit[row]
        combined_toggle[pos, bit] ^= relay_logical_delta[row, bit]
    final_prediction = osd_prediction ^ combined_toggle
    relay_logical_flip = np.any(combined_toggle, axis=1)
    final_defer = metric_defer | cost_defer
    final_defer[relay_position] = cost_defer[relay_position] | route_failed[relay_position] | relay_logical_flip[relay_position]
    gap_review = gap <= 0
    joint_triple_first = triple_first(top, top_z)
    joint_triple_mask = adjacent_triple_mask(z)
    final_defer = front_review_required(final_defer, gap, top, top_z) | matching_review | joint_triple_mask.any(axis=1)
    assert np.all(final_defer[cost_defer | gap_review | (joint_triple_first >= 0) | matching_review])
    assert not np.any(relay_valid & (relay_change_count > 1))
    baseline_final_defer = final_defer.copy()
    challenge_route_eligible = ~baseline_final_defer[relay_route_position] & relay_valid & ~np.any(relay_logical_delta, axis=1) & (relay_bit == top[relay_route_position, 0]) & (top_z[relay_route_position, 0] >= INDEPENDENT_CHALLENGE_TOP_Z)
    assert np.all(np.bincount(relay_route_position[challenge_route_eligible], minlength=count) <= 1)
    challenge_first_converged = np.zeros(relay_route_count, bool)
    challenge_first_delta = np.zeros_like(relay_logical_delta)
    challenge_second_tested = np.zeros(relay_route_count, bool)
    challenge_second_converged = np.zeros(relay_route_count, bool)
    challenge_second_delta = np.zeros_like(relay_logical_delta)
    challenge_confirmed = np.zeros(relay_route_count, bool)
    challenge_supports = []
    challenge_rows = []
    Challenge = build_regional_relay()

    def challenge_member(bit, rows, member):
        seed0, gamma0, leg_cap = member
        prefix = f'b{bit}_'
        columns = relay_models[prefix + 'columns']
        weights = relay_models[prefix + 'weights'].astype(np.float32)
        local_h = load_csr(relay_models, prefix + 'h_').astype(np.uint8)
        local_l = load_csr(relay_models, prefix + 'l_').astype(np.uint8)
        phase = RelayPhase(f'independent_b{bit}', [(1.0, 0.0)], num_sets=leg_cap, leg_max_iter=60, gamma0=gamma0, gamma0_iters=80, gamma_center=0.21, gamma_width=0.9, alpha=1.0, alpha_const=True, tau=5.0, quorum=1)
        member_seed = seed0 + 104729 * bit
        decoder = Challenge(local_h, weights, obs_matrix=local_l, K=16, phase=phase, batch_size=256, num_slots=1, prebuild_bundles=False, dc_pad=int(np.diff(local_h.indptr).max()), dv_pad=int(np.diff(local_h.tocsc().indptr).max()), base_seed=member_seed, rebatch=True)
        decoder.configure_ensemble(shots=256, gammas=[gamma0], seeds=[member_seed])
        converged = np.zeros(len(rows), bool)
        logical_delta = np.zeros((len(rows), l.shape[0]), np.uint8)
        words = []
        for off in range(0, len(rows), 256):
            batch_rows = rows[off:off + 256]
            positions = relay_route_position[batch_rows]
            anchor = correction[positions][:, columns].toarray().astype(np.uint8)
            target = dense_parity(anchor, local_h)
            B = len(batch_rows)
            bundle = decoder._get_bundle(0, B)
            bundle.current_post[...] = cp.asarray(np.ascontiguousarray(np.broadcast_to(weights, (B, len(weights))).T))
            result = decoder.run(target, run_phase2=True)
            cp.cuda.Stream.null.synchronize()
            word = np.asarray(result['correction'], np.uint8)
            conv = np.asarray(result['converged'], bool)
            assert not np.any(conv & np.any(dense_parity(word, local_h) != target, axis=1))
            sl = slice(off, off + B)
            converged[sl] = conv
            logical_delta[sl] = dense_parity(word, local_l) ^ dense_parity(anchor, local_l)
            words.extend(word)
        del decoder
        gc.collect()
        cp.get_default_memory_pool().free_all_blocks()
        return dict(converged=converged, delta=logical_delta, words=words, columns=columns)
    for bit in range(18):
        rows = np.flatnonzero(challenge_route_eligible & (relay_bit == bit))
        if not len(rows):
            continue
        first = challenge_member(bit, rows, INDEPENDENT_CHALLENGE_MEMBERS[0])
        challenge_first_converged[rows] = first['converged']
        challenge_first_delta[rows] = first['delta']
        disagreement = first['converged'] & np.any(first['delta'], axis=1)
        second_rows = rows[disagreement]
        challenge_second_tested[second_rows] = True
        if len(second_rows):
            second = challenge_member(bit, second_rows, INDEPENDENT_CHALLENGE_MEMBERS[1])
            challenge_second_converged[second_rows] = second['converged']
            challenge_second_delta[second_rows] = second['delta']
            agreed = second['converged'] & np.any(second['delta'], axis=1) & np.all(second['delta'] == challenge_first_delta[second_rows], axis=1)
            accepted_rows = second_rows[agreed]
            challenge_confirmed[accepted_rows] = True
            for local_index in np.flatnonzero(agreed):
                route_row = int(second_rows[local_index])
                position = int(relay_route_position[route_row])
                outside = np.setdiff1d(correction[position].indices, second['columns'], assume_unique=False)
                replacement = second['columns'][np.flatnonzero(second['words'][local_index])]
                support = np.union1d(outside, replacement).astype(np.int32)
                candidate = sp.csr_matrix((np.ones(len(support), np.uint8), support, [0, len(support)]), shape=(1, ncol))
                assert np.array_equal(five_packet_decoder_common_parity(candidate, h)[0], syndrome[position])
                assert np.array_equal(five_packet_decoder_common_parity(candidate, l)[0], osd_prediction[position] ^ second['delta'][local_index])
                challenge_rows.append(route_row)
                challenge_supports.append(support)
    challenge_shot_veto = np.zeros(count, bool)
    np.logical_or.at(challenge_shot_veto, relay_route_position, challenge_confirmed)
    final_defer = baseline_final_defer | challenge_shot_veto
    assert np.all(final_defer[baseline_final_defer])
    challenge_rows = np.asarray(challenge_rows, np.int64)
    challenge_correction = supports_csr(challenge_supports, ncol)
    assert len(challenge_rows) == int(challenge_confirmed.sum()) == int(challenge_shot_veto.sum())
    if len(challenge_rows):
        challenge_positions = relay_route_position[challenge_rows]
        assert not np.any(five_packet_decoder_common_parity(challenge_correction, h) ^ syndrome[challenge_positions])
        assert np.array_equal(five_packet_decoder_common_parity(challenge_correction, l), osd_prediction[challenge_positions] ^ challenge_second_delta[challenge_rows])
    else:
        challenge_positions = np.empty(0, np.int64)
    candidate_route_rows = np.asarray(candidate_route_rows, np.int64)
    candidate_correction = supports_csr(candidate_supports, ncol)
    assert np.array_equal(np.sort(candidate_route_rows), np.flatnonzero(relay_converged & (relay_change_count > 0)))
    assert not np.any(five_packet_decoder_common_parity(candidate_correction, h) ^ syndrome[deferred[relay_route_position[candidate_route_rows]]])
    candidate_path = out / 'relay_physical_flip_candidates.npz'
    candidate_positions = relay_route_position[candidate_route_rows]
    np.savez_compressed(candidate_path, route_row=candidate_route_rows, OSD_position=candidate_positions, global_shot=gid[candidate_positions], route_bit=relay_bit[candidate_route_rows], converged=relay_converged[candidate_route_rows], route_only=relay_route_only[candidate_route_rows], valid=relay_valid[candidate_route_rows], LLR_delta=relay_delta[candidate_route_rows], logical_delta=relay_logical_delta[candidate_route_rows], correction_indptr=candidate_correction.indptr, correction_indices=candidate_correction.indices, correction_shape=np.asarray(candidate_correction.shape, np.int64))
    challenge_path = out / 'independent_challenge_candidates.npz'
    np.savez_compressed(challenge_path, route_row=challenge_rows, OSD_position=challenge_positions, global_shot=gid[challenge_positions], route_bit=relay_bit[challenge_rows], logical_delta=challenge_second_delta[challenge_rows], correction_indptr=challenge_correction.indptr, correction_indices=challenge_correction.indices, correction_shape=np.asarray(challenge_correction.shape, np.int64))
    decision_path = out / 'decisions.npz'
    np.savez_compressed(decision_path, global_shot=gid, incumbent_prediction=osd_prediction, final_prediction=final_prediction, global_OSD_R=global_R, top_bits=top, top_z=top_z, third_z=third, best_bit=best_bit, retained_gap=gap, metric=metric, metric_defer=metric_defer, original_cost=original_cost, cost_defer=cost_defer, final_defer=final_defer, relay_position=relay_position, gap_review=gap_review, joint_triple_first=joint_triple_first, joint_triple_mask=joint_triple_mask, matching_delta=matching_delta, matching_cost_change=matching_cost_change, matching_review=matching_review, matching_route_position=matching_route_position, matching_route_bit=matching_route_bit, bottom_selected=bottom_selected, highR_selected=highR_selected, top_z1_selected=top_z1_selected, adjacent_signal=adjacent_signal, adjacent_selected=adjacent_selected, relay_route_position=relay_route_position, relay_bit=relay_bit, relay_is_primary=relay_is_primary, relay_converged=relay_converged, relay_route_only=relay_route_only, relay_valid=relay_valid, relay_delta=relay_delta, relay_logical_delta=relay_logical_delta, combined_toggle=combined_toggle, relay_logical_flip=relay_logical_flip, baseline_final_defer=baseline_final_defer, independent_challenge_route_eligible=challenge_route_eligible, independent_challenge_first_converged=challenge_first_converged, independent_challenge_first_delta=challenge_first_delta, independent_challenge_second_tested=challenge_second_tested, independent_challenge_second_converged=challenge_second_converged, independent_challenge_second_delta=challenge_second_delta, independent_challenge_confirmed=challenge_confirmed, independent_challenge_shot_veto=challenge_shot_veto, routing_mean=routing_mean, routing_sd=routing_sd)
    warm_positions = prepare(out, h, l, p, syndrome, correction, deferred, global_lo, gid)
    accept = np.ones(len(gid), bool)
    accept[warm_positions] = False
    return (gid[accept], final_prediction[accept], len(warm_positions))


# First regional relay

six_GAMMAS = (0.0, 0.025, 0.075, 0.1, 0.15)

SEED = 20260919

MEMBER_SEEDS = tuple((SEED + 10000019 * j for j in range(5)))

six_MIN_VALID_VOTES = 3


def six_load_csr(saved, prefix, sp):
    return sp.csr_matrix((saved[prefix + 'data'], saved[prefix + 'indices'], saved[prefix + 'indptr']), shape=tuple(map(int, saved[prefix + 'shape'])))

def six(input_root, output_root):
    front_root = input_root
    remote_root = output_root
    import gc
    import time
    import cupy as cp
    import numpy as np
    import scipy.sparse as sp
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init.layered_bp import RelayPhase
    started = time.monotonic()
    output = Path(work_root.get()) / remote_root
    output.mkdir(parents=True, exist_ok=True)
    review_path = Path(work_root.get())/front_root/'tail_review.npz'
    with np.load(review_path, allow_pickle=False) as saved:
        gid = saved['global_shot'].copy()
        posterior = saved['posterior'].copy()
        residual_global = saved['residual'].copy()
        syndrome_global = saved['syndrome'].copy()
        osd_prediction = saved['osd_prediction'].copy()
        current_prediction = saved['current_prediction'].copy()
        top_bits = saved['top_bits'].copy()
        top_z = saved['top_z'].copy()
        correction = sp.csr_matrix((np.ones(len(saved['correction_indices']), np.uint8), saved['correction_indices'], saved['correction_indptr']), shape=tuple(map(int, saved['correction_shape'])))
        route_indptr = saved['route_indptr'].copy()
        route_indices = saved['route_indices'].copy()
        handoff = {k: saved[k].copy() for k in saved.files if k.startswith(('review_', 'bank_')) or k in ('surgery_z', 'joint_triple_mask')}
    h, logical, probability = load_sparse(str(model_root / 'graph.npz'))
    weights_global = np.log((1.0 - probability) / probability)
    assert not np.any(five_packet_decoder_common_parity(correction, h) ^ syndrome_global)
    assert np.array_equal(five_packet_decoder_common_parity(correction, logical), osd_prediction)
    count = len(gid)
    route_bits = [route_indices[route_indptr[j]:route_indptr[j + 1]].astype(int).tolist() for j in range(count)]
    unit_shot, unit_kind, unit_first = units_from_pack(handoff, route_bits, top_bits, top_z)
    unit_baseline = np.asarray(handoff.get('review_unit_baseline', np.ones(len(unit_shot), bool)), bool)
    force_gurobi = np.asarray(handoff.get('review_force_gurobi', np.zeros(count, bool)), bool)
    bank = CandidateBank(h, logical, weights_global, syndrome_global, gid)
    bank.load(handoff)
    bank.add_many(np.arange(count), correction, 'osd0', osd_prediction)
    reviewed = np.zeros(count, bool)
    reviewed[unit_shot] = True
    assert reviewed.all()
    unit_count = len(unit_shot)
    block_rows = unpack_blocks(handoff, count)
    single = np.load(str(model_root / 'relay.npz'), allow_pickle=False)
    raw_detector = np.load(str(model_root / 'detectors.npz'), allow_pickle=False)
    measurement_surgery = np.full(408 + 18 * 546 + 714, -1, np.int16)
    for bit in range(18):
        measurement_surgery[408 + bit * 546:408 + (bit + 1) * 546] = bit
    row_surgeries = []
    for row in range(h.shape[0]):
        lo, hi = raw_detector['parity_indptr'][row:row + 2]
        touched = measurement_surgery[raw_detector['parity_measurement_ids'][lo:hi]]
        row_surgeries.append(set(map(int, touched[touched >= 0])))
    roles = raw_detector['role']
    hc = h.tocsc()
    geometry_cache = {}

    def geometry(kind, first):
        key = (int(kind), int(first))
        if key in geometry_cache:
            return geometry_cache[key]
        if kind == 0:
            prefix = f'b{first}_'
            columns = single[prefix + 'columns'].copy()
            local_h = six_load_csr(single, prefix + 'h_', sp).astype(np.uint8)
            local_l = six_load_csr(single, prefix + 'l_', sp).astype(np.uint8)
            window = single[prefix + 'window'].astype(int).tolist()
            local_weights = single[prefix + 'weights'].astype(np.float32)
            allowed = (int(first),)
        else:
            window_set = set(range(max(0, first - 1), min(18, first + 2 + kind)))
            phase_rows = np.asarray([row for row, touched in enumerate(row_surgeries) if touched & window_set or (0 in window_set and str(roles[row]) == 'native_initial') or (17 in window_set and str(roles[row]) == 'native_terminal')], np.int64)
            in_phase = np.zeros(h.shape[0], bool)
            in_phase[phase_rows] = True
            admitted = []
            for column in range(h.shape[1]):
                rows = hc.indices[hc.indptr[column]:hc.indptr[column + 1]]
                if len(rows) and np.all(in_phase[rows]):
                    admitted.append(column)
            columns = np.asarray(admitted, np.int64)
            local_h = h[phase_rows][:, columns].tocsr()
            local_l = logical[:, columns].tocsr()
            window = sorted(window_set)
            local_weights = weights_global[columns].astype(np.float32)
            allowed = tuple(range(int(first), int(first) + kind + 1))
        value = dict(columns=columns, h=local_h, l=local_l, weights=local_weights, window=window, allowed=allowed)
        geometry_cache[key] = value
        return value
    members = list(zip(MEMBER_SEEDS, six_GAMMAS))
    assert len(set(MEMBER_SEEDS)) == len(six_GAMMAS) == 5
    member_converged = np.zeros((len(members), unit_count), bool)
    member_valid = np.zeros((len(members), unit_count), bool)
    member_outcome = np.full((len(members), unit_count), -1, np.int8)
    member_cost = np.full((len(members), unit_count), np.nan, np.float64)
    member_delta = np.zeros((len(members), unit_count, logical.shape[0]), np.uint8)
    veto_tested = np.zeros(unit_count, bool)
    veto_pass = np.ones(unit_count, bool)
    veto_converged = np.zeros(unit_count, bool)
    veto_delta = np.zeros((unit_count, logical.shape[0]), np.uint8)
    veto_cost = np.full(unit_count, np.nan)
    veto_reports = []
    veto_candidate_units = []
    veto_candidate_supports = []
    candidate_support = {}
    geometry_reports = []
    Decoder = build_regional_relay()

    def parity_dense(dense, matrix):
        return (sp.csr_matrix(dense) @ matrix.T).toarray().astype(np.uint8) & 1
    relay_started = time.monotonic()
    for baseline_group in (True, False):
        for kind in (0, 1, 2):
            for first in range(18 - kind):
                units = np.flatnonzero((unit_kind == kind) & (unit_first == first) & (unit_baseline == baseline_group))
                if not len(units):
                    continue
                geom = geometry(kind, first)
                columns = geom['columns']
                local_h = geom['h']
                local_l = geom['l']
                local_weights = geom['weights']
                allowed = geom['allowed']
                shots = unit_shot[units]
                anchor = correction[shots][:, columns].toarray().astype(np.uint8)
                local_syndrome = parity_dense(anchor, local_h)
                anchor_prediction = parity_dense(anchor, local_l)
                signed_warm = np.broadcast_to(local_weights, anchor.shape).copy()
                assert np.all(signed_warm == local_weights[None, :])
                phase = RelayPhase(f'batched_warm_{kind}_{first}', [(1.0, 0.0)], num_sets=40, leg_max_iter=60, gamma0=0.1, gamma0_iters=80, gamma_center=0.21, gamma_width=0.9, alpha=1.0, alpha_const=True, tau=5.0, quorum=1)
                member_count = len(members)
                shot_count = len(units)
                batched_count = member_count * shot_count
                member_seeds = [seed + 104729 * first + 1000003 * (3 if kind == 2 else kind) for seed, _ in members]
                assert len(set(member_seeds)) == 5
                setup_tick = time.monotonic()
                decoder = Decoder(local_h, local_weights, obs_matrix=local_l, K=16, phase=phase, batch_size=batched_count, num_slots=1, prebuild_bundles=False, dc_pad=int(np.diff(local_h.indptr).max()), dv_pad=int(np.diff(local_h.tocsc().indptr).max()), base_seed=member_seeds[0], rebatch=True)
                decoder.configure_ensemble(shots=shot_count, gammas=[gamma for _, gamma in members], seeds=member_seeds, seed_extra=0)
                setup_seconds = time.monotonic() - setup_tick
                syndrome_batched = np.tile(local_syndrome, (member_count, 1))
                warm_batched = np.tile(signed_warm, (member_count, 1))
                bundle = decoder._get_bundle(0, batched_count)
                bundle.current_post[...] = cp.asarray(np.ascontiguousarray(warm_batched.T))
                decode_tick = time.monotonic()
                result = decoder.run(syndrome_batched, run_phase2=True)
                cp.cuda.Stream.null.synchronize()
                decode_seconds = time.monotonic() - decode_tick
                words = np.asarray(result['correction'], np.uint8).reshape(member_count, shot_count, -1)
                converged_all = np.asarray(result['converged'], bool).reshape(member_count, shot_count)
                outside = np.ones(logical.shape[0], bool)
                outside[list(allowed)] = False
                for member_index in range(member_count):
                    word = words[member_index]
                    converged = converged_all[member_index]
                    replay = parity_dense(word, local_h)
                    assert not np.any(converged & np.any(replay != local_syndrome, axis=1))
                    prediction = parity_dense(word, local_l)
                    delta = prediction ^ anchor_prediction
                    valid = converged & ~np.any(delta[:, outside], axis=1)
                    outcome = np.zeros(shot_count, np.int8)
                    for shift, bit in enumerate(allowed):
                        outcome |= delta[:, bit].astype(np.int8) << shift
                    member_converged[member_index, units] = converged
                    member_valid[member_index, units] = valid
                    member_outcome[member_index, units] = outcome
                    member_cost[member_index, units] = word @ local_weights.astype(np.float64)
                    member_delta[member_index, units] = delta
                    feasible_rows = np.flatnonzero(converged)
                    parts = [replace_local_word(correction[int(shots[j])].indices, columns, word[j]) for j in feasible_rows]
                    bank.add_many(shots[feasible_rows], supports_csr(parts, h.shape[1]), f'relay5/k{kind}/f{first}/m{member_index}', osd_prediction[shots[feasible_rows]] ^ delta[feasible_rows], core=baseline_group)
                    if kind == 2:
                        for j in feasible_rows:
                            support = replace_local_word(correction[int(shots[j])].indices, columns, word[j])
                            candidate = sp.csr_matrix((np.ones(len(support), np.uint8), support, [0, len(support)]), shape=(1, h.shape[1]))
                            assert np.array_equal(five_packet_decoder_common_parity(candidate, h)[0], syndrome_global[shots[j]])
                            assert np.array_equal(five_packet_decoder_common_parity(candidate, logical)[0], osd_prediction[shots[j]] ^ delta[j])
                            candidate_support[int(units[j]), member_index] = support
                geometry_reports.append(dict(kind=('single', 'adjacent_pair', 'contiguous_triple')[kind], first=first, units=len(units), rows=local_h.shape[0], columns=local_h.shape[1], setup_seconds=setup_seconds, decode_seconds=decode_seconds, valid_outputs=int(member_valid[:, units].sum()), member_seeds=member_seeds))
                del decoder, words, converged_all, syndrome_batched, warm_batched
                gc.collect()
                cp.get_default_memory_pool().free_all_blocks()
                candidate_units, expected = ([], [])
                for unit in units:
                    valid = np.flatnonzero(member_converged[:, unit] if kind == 2 else member_valid[:, unit])
                    if len(valid) < 3:
                        continue
                    target_delta = member_delta[valid[0], unit]
                    if not np.all(member_delta[valid, unit] == target_delta):
                        continue
                    if kind == 2:
                        if np.any(target_delta):
                            continue
                    elif np.any(member_converged[:, unit] & ~member_valid[:, unit]):
                        continue
                    candidate_units.append(unit)
                    expected.append(target_delta)
                if candidate_units:
                    candidate_units = np.asarray(candidate_units, np.int64)
                    extra = run_veto(geom, correction, posterior, unit_shot[candidate_units], np.asarray(expected), kind, first)
                    veto_tested[candidate_units] = True
                    veto_pass[candidate_units] = extra['passed']
                    veto_converged[candidate_units] = extra['converged']
                    veto_delta[candidate_units] = extra['logical_delta']
                    veto_cost[candidate_units] = extra['cost']
                    for j in np.flatnonzero(extra['converged']):
                        unit = int(candidate_units[j])
                        shot = int(unit_shot[unit])
                        support = replace_local_word(correction[shot].indices, columns, extra['local_word'][j])
                        candidate = sp.csr_matrix((np.ones(len(support), np.uint8), support, [0, len(support)]), shape=(1, h.shape[1]))
                        assert np.array_equal(five_packet_decoder_common_parity(candidate, h)[0], syndrome_global[shot])
                        assert np.array_equal(five_packet_decoder_common_parity(candidate, logical)[0], osd_prediction[shot] ^ extra['logical_delta'][j])
                        if not extra['passed'][j]:
                            veto_candidate_units.append(unit)
                            veto_candidate_supports.append(support)
                        bank.add_many([int(unit_shot[unit])], supports_csr([support], h.shape[1]), f'ramped/k{kind}/f{first}', (osd_prediction[unit_shot[unit]] ^ extra['logical_delta'][j])[None, :], core=baseline_group)
                    veto_reports.append(dict(kind=kind, first=first, units=len(candidate_units), passed=int(extra['passed'].sum()), setup_seconds=extra['setup_seconds'], decode_seconds=extra['decode_seconds']))
                    del extra
                    gc.collect()
                    cp.get_default_memory_pool().free_all_blocks()
    decision_path = output / 'decisions.npz'
    candidate_ptr = np.cumsum([0] + [len(s) for s in veto_candidate_supports], dtype=np.int64)
    candidate_indices = np.concatenate(veto_candidate_supports) if candidate_ptr[-1] else np.empty(0, np.int32)
    np.savez_compressed(output / 'ramped_veto_candidates.npz', unit=np.asarray(veto_candidate_units, np.int64), global_shot=gid[unit_shot[veto_candidate_units]], correction_indptr=candidate_ptr, correction_indices=candidate_indices, correction_shape=np.asarray([len(veto_candidate_units), h.shape[1]], np.int64))
    with decision_path.open('wb') as handle:
        np.savez_compressed(handle, global_shot=gid, osd_prediction=osd_prediction, current_prediction=current_prediction, reviewed=reviewed, unit_shot=unit_shot, unit_kind=unit_kind, unit_first=unit_first, member_gamma=np.asarray(six_GAMMAS), member_converged=member_converged, member_valid=member_valid, member_outcome=member_outcome, member_cost=member_cost, member_delta=member_delta, veto_tested=veto_tested, veto_pass=veto_pass, veto_converged=veto_converged, veto_delta=veto_delta, veto_cost=veto_cost, **bank.pack(), **pack_units(unit_shot, unit_kind, unit_first, np.arange(count), unit_baseline), **pack_blocks(block_rows, np.arange(count)))
    unit_accept = np.zeros(unit_count, bool)
    unit_choice = np.zeros(unit_count, np.int8)
    direct_gurobi = {}
    joint_actions = []
    for unit in range(unit_count):
        if unit_kind[unit] == 2:
            action, member = triple_vote(member_converged[:, unit], member_delta[:, unit], member_cost[:, unit])
            shot = int(unit_shot[unit])
            joint_actions.append(dict(global_shot=int(gid[shot]), first=int(unit_first[unit]), action=action, member=member))
            if action == 'gurobi':
                proposal = candidate_support[unit, member]
                previous = direct_gurobi.get(shot)
                if previous is None or weights_global[proposal].sum() < weights_global[previous].sum():
                    direct_gurobi[shot] = proposal
            elif action == 'accept':
                unit_accept[unit] = True
            continue
        mask = member_valid[:, unit]
        if int(mask.sum()) < six_MIN_VALID_VOTES:
            continue
        outcomes = member_outcome[mask, unit]
        if not np.all(outcomes == outcomes[0]):
            continue
        if np.any(member_converged[:, unit] & ~member_valid[:, unit]):
            continue
        unit_accept[unit] = True
        unit_choice[unit] = outcomes[0]
    shot_accept, stage_prediction = aggregate_units(osd_prediction, unit_shot, unit_kind, unit_first, unit_accept, unit_choice)
    shot_accept = validate_overlapping_votes(bank, correction, osd_prediction, stage_prediction, shot_accept, unit_shot, unit_kind, unit_first)
    baseline_accept, baseline_prediction = aggregate_units(osd_prediction, unit_shot[unit_baseline], unit_kind[unit_baseline], unit_first[unit_baseline], (unit_accept & veto_pass)[unit_baseline], unit_choice[unit_baseline])
    baseline_accept = validate_overlapping_votes(bank, correction, osd_prediction, baseline_prediction, baseline_accept, unit_shot[unit_baseline], unit_kind[unit_baseline], unit_first[unit_baseline])
    baseline_accept[np.asarray(sorted(direct_gurobi), int)] = False
    for shot in np.flatnonzero(baseline_accept):
        bank.protect(int(shot), correction[shot].indices, osd_prediction[shot], baseline_prediction[shot], 1)
    changed_baseline = baseline_accept & np.any(stage_prediction != baseline_prediction, axis=1)
    shot_accept[changed_baseline] = False
    pre_veto_accept = shot_accept.copy()
    shot_veto_pass = np.ones(count, bool)
    np.logical_and.at(shot_veto_pass, unit_shot, veto_pass)
    shot_accept &= shot_veto_pass
    assert not np.any(shot_accept & ~pre_veto_accept)
    for shot in range(count):
        if force_gurobi[shot]:
            direct_gurobi[shot] = min(bank.rows[shot].values(), key=lambda row: row['cost'])['support']
        elif shot_accept[shot] and bank.conflicts_with_front(shot, stage_prediction[shot]):
            assert bank.complete_prediction(shot, correction[shot].indices, osd_prediction[shot], stage_prediction[shot])
            direct_gurobi[shot] = bank.rows[shot][stage_prediction[shot].tobytes()]['support']
    local_for_block = shot_accept.copy()
    local_for_block[np.asarray(sorted(direct_gurobi), np.int64)] = False
    shot_accept = run_blocks(h, logical, probability, raw_detector, correction, posterior, osd_prediction, stage_prediction, local_for_block, bank, block_rows, 1, output / 'long_blocks', None)
    for shot in np.unique(block_rows[:, 0]):
        direct_gurobi.pop(int(shot), None)
    from decoders.path_graph_single_X_UQ_306_54_18_X_init.readout import isolate_regional_solves
    with isolate_regional_solves():
        shot_accept, gate = apply_guard(bank, current_prediction, stage_prediction, shot_accept, region_models=str(model_root / 'regions.npz'))
    for shot in np.flatnonzero(np.isin(gid, gate['regional_veto_ids'])):
        direct_gurobi[shot] = bank.rows[shot][stage_prediction[shot].tobytes()]['support']
    direct_positions = np.asarray(sorted(direct_gurobi), np.int64)
    shot_accept[direct_positions] = False
    gurobi_rows = []
    jobs_dir = output / 'joint_gurobi_inputs'
    jobs_dir.mkdir(exist_ok=True)
    for shot in direct_positions:
        gid_value = int(gid[shot])
        path = jobs_dir / f'gid_{gid_value}.npz'
        np.savez_compressed(path, global_shot=np.array([gid_value]), syndrome=syndrome_global[shot], original_support=correction[int(shot)].indices, relay_support=direct_gurobi[int(shot)], posterior=posterior[shot], **bank.pack([shot]))
        gurobi_rows.append(dict(global_shot=gid_value, input_path=str(path), input_sha256=file_sha256(path)))
    aggregate_path = output / 'aggregate_decision.npz'
    with aggregate_path.open('wb') as handle:
        np.savez_compressed(handle, global_shot=gid, shot_accept=shot_accept, prediction=stage_prediction, direct_gurobi=np.isin(np.arange(count), direct_positions))
    tail = np.flatnonzero(~shot_accept & ~np.isin(np.arange(count), direct_positions))
    tail_correction = correction[tail].tocsr()
    tail_routes = [route_bits[int(pos)] for pos in tail]
    tail_route_indptr = np.cumsum([0] + [len(bits) for bits in tail_routes], dtype=np.int64)
    tail_route_indices = np.concatenate(tail_routes).astype(np.int8) if tail_route_indptr[-1] else np.empty(0, np.int8)
    tail_path = output / 'tail_review.npz'
    with tail_path.open('wb') as handle:
        np.savez_compressed(handle, global_shot=gid[tail], posterior=posterior[tail], residual=residual_global[tail], syndrome=syndrome_global[tail], osd_prediction=osd_prediction[tail], current_prediction=stage_prediction[tail], top_bits=top_bits[tail], top_z=top_z[tail], correction_indptr=tail_correction.indptr, correction_indices=tail_correction.indices, correction_shape=np.asarray(tail_correction.shape, np.int64), route_indptr=tail_route_indptr, route_indices=tail_route_indices, **bank.pack(tail), **pack_units(unit_shot, unit_kind, unit_first, tail, unit_baseline), **pack_blocks(block_rows, tail))
    return (gid[shot_accept], stage_prediction[shot_accept], gurobi_rows, len(tail))


# Second regional relay

fifty_GAMMAS = (0.0, 0.025, 0.05, 0.075, 0.1, 0.15, 0.25, 0.4, 0.65, 0.9)

SEEDS = (20260919, 20268838, 20276757, 20284676, 20292595)

fifty_MIN_VALID_VOTES = 3


def fifty_load_csr(saved, prefix, sp):
    return sp.csr_matrix((saved[prefix + 'data'], saved[prefix + 'indices'], saved[prefix + 'indptr']), shape=tuple(map(int, saved[prefix + 'shape'])))

def fifty(input_root, osd1_root, output_root):
    stage1_root, remote_root = (input_root, output_root)
    from decoders.path_graph_single_X_UQ_306_54_18_X_init.readout import isolate_regional_solves
    import gc
    import time
    import cupy as cp
    import numpy as np
    import scipy.sparse as sp
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init.layered_bp import RelayPhase
    started = time.monotonic()
    output = Path(work_root.get()) / remote_root
    output.mkdir(parents=True, exist_ok=True)
    review_path = Path(work_root.get()) / stage1_root / 'tail_review.npz'
    with np.load(review_path, allow_pickle=False) as saved:
        gid = saved['global_shot'].copy()
        posterior = saved['posterior'].copy()
        residual_global = saved['residual'].copy()
        syndrome_global = saved['syndrome'].copy()
        prior_prediction = saved['current_prediction'].copy()
        top_bits = saved['top_bits'].copy()
        top_z = saved['top_z'].copy()
        route_indptr = saved['route_indptr'].copy()
        route_indices = saved['route_indices'].copy()
        handoff = {k: saved[k].copy() for k in saved.files if k.startswith(('review_', 'bank_'))}
    osd1_path = Path(work_root.get()) / osd1_root / 'decisions.npz'
    with np.load(osd1_path, allow_pickle=False) as decoded:
        assert np.array_equal(decoded['global_shot'], gid)
        osd_prediction = decoded['prediction'].copy()
        current_prediction = osd_prediction.copy()
        correction = sp.csr_matrix((np.ones(len(decoded['correction_indices']), np.uint8), decoded['correction_indices'], decoded['correction_indptr']), shape=tuple(map(int, decoded['correction_shape'])))
    h, logical, probability = load_sparse(str(model_root / 'graph.npz'))
    weights_global = np.log((1.0 - probability) / probability)
    assert not np.any(five_packet_decoder_common_parity(correction, h) ^ syndrome_global)
    assert np.array_equal(five_packet_decoder_common_parity(correction, logical), osd_prediction)
    count = len(gid)
    route_bits = [route_indices[route_indptr[j]:route_indptr[j + 1]].astype(int).tolist() for j in range(count)]
    unit_shot, unit_kind, unit_first = units_from_pack(handoff, route_bits, top_bits, top_z)
    unit_baseline = np.asarray(handoff.get('review_unit_baseline', np.ones(len(unit_shot), bool)), bool)
    bank = CandidateBank(h, logical, weights_global, syndrome_global, gid)
    bank.load(handoff)
    bank.add_many(np.arange(count), correction, 'osd1_best', osd_prediction)
    reviewed = np.zeros(count, bool)
    reviewed[unit_shot] = True
    assert reviewed.all()
    unit_count = len(unit_shot)
    block_rows = unpack_blocks(handoff, count)
    single = np.load(str(model_root / 'relay.npz'), allow_pickle=False)
    raw_detector = np.load(str(model_root / 'detectors.npz'), allow_pickle=False)
    measurement_surgery = np.full(408 + 18 * 546 + 714, -1, np.int16)
    for bit in range(18):
        measurement_surgery[408 + bit * 546:408 + (bit + 1) * 546] = bit
    row_surgeries = []
    for row in range(h.shape[0]):
        lo, hi = raw_detector['parity_indptr'][row:row + 2]
        touched = measurement_surgery[raw_detector['parity_measurement_ids'][lo:hi]]
        row_surgeries.append(set(map(int, touched[touched >= 0])))
    roles = raw_detector['role']
    hc = h.tocsc()
    geometry_cache = {}

    def geometry(kind, first):
        key = (int(kind), int(first))
        if key in geometry_cache:
            return geometry_cache[key]
        if kind == 0:
            prefix = f'b{first}_'
            columns = single[prefix + 'columns'].copy()
            local_h = fifty_load_csr(single, prefix + 'h_', sp).astype(np.uint8)
            local_l = fifty_load_csr(single, prefix + 'l_', sp).astype(np.uint8)
            window = single[prefix + 'window'].astype(int).tolist()
            local_weights = single[prefix + 'weights'].astype(np.float32)
            allowed = (int(first),)
        else:
            window_set = set(range(max(0, first - 1), min(18, first + 2 + kind)))
            phase_rows = np.asarray([row for row, touched in enumerate(row_surgeries) if touched & window_set or (0 in window_set and str(roles[row]) == 'native_initial') or (17 in window_set and str(roles[row]) == 'native_terminal')], np.int64)
            in_phase = np.zeros(h.shape[0], bool)
            in_phase[phase_rows] = True
            admitted = []
            for column in range(h.shape[1]):
                rows = hc.indices[hc.indptr[column]:hc.indptr[column + 1]]
                if len(rows) and np.all(in_phase[rows]):
                    admitted.append(column)
            columns = np.asarray(admitted, np.int64)
            local_h = h[phase_rows][:, columns].tocsr()
            local_l = logical[:, columns].tocsr()
            window = sorted(window_set)
            local_weights = weights_global[columns].astype(np.float32)
            allowed = tuple(range(int(first), int(first + kind + 1)))
        value = dict(columns=columns, h=local_h, l=local_l, weights=local_weights, window=window, allowed=allowed)
        geometry_cache[key] = value
        return value
    members = [(seed, gamma) for seed in SEEDS for gamma in fifty_GAMMAS]
    member_converged = np.zeros((len(members), unit_count), bool)
    member_valid = np.zeros((len(members), unit_count), bool)
    member_outcome = np.full((len(members), unit_count), -1, np.int8)
    member_cost = np.full((len(members), unit_count), np.nan, np.float64)
    member_delta = np.zeros((len(members), unit_count, logical.shape[0]), np.uint8)
    geometry_reports = []
    Decoder = build_regional_relay()

    def parity_dense(dense, matrix):
        return (sp.csr_matrix(dense) @ matrix.T).toarray().astype(np.uint8) & 1
    relay_started = time.monotonic()
    for baseline_group in (True, False):
        for kind in (0, 1, 2):
            for first in range(18 - kind):
                units = np.flatnonzero((unit_kind == kind) & (unit_first == first) & (unit_baseline == baseline_group))
                if not len(units):
                    continue
                geom = geometry(kind, first)
                columns = geom['columns']
                local_h = geom['h']
                local_l = geom['l']
                local_weights = geom['weights']
                allowed = geom['allowed']
                shots = unit_shot[units]
                anchor = correction[shots][:, columns].toarray().astype(np.uint8)
                local_syndrome = parity_dense(anchor, local_h)
                anchor_prediction = parity_dense(anchor, local_l)
                signed_warm = np.abs(posterior[shots][:, columns]).astype(np.float32)
                signed_warm *= 1.0 - 2.0 * anchor.astype(np.float32)
                phase = RelayPhase(f'batched_warm_{kind}_{first}', [(1.0, 0.0)], num_sets=40, leg_max_iter=60, gamma0=0.1, gamma0_iters=80, gamma_center=0.21, gamma_width=0.9, alpha=1.0, alpha_const=True, tau=5.0, quorum=1)
                member_count = len(members)
                shot_count = len(units)
                batched_count = member_count * shot_count
                member_seeds = [seed + 104729 * first + 1000003 * kind for seed, _ in members]
                setup_tick = time.monotonic()
                decoder = Decoder(local_h, local_weights, obs_matrix=local_l, K=16, phase=phase, batch_size=batched_count, num_slots=1, prebuild_bundles=False, dc_pad=int(np.diff(local_h.indptr).max()), dv_pad=int(np.diff(local_h.tocsc().indptr).max()), base_seed=member_seeds[0], rebatch=True)
                decoder.configure_ensemble(shots=shot_count, gammas=[gamma for _, gamma in members], seeds=member_seeds, seed_extra=0)
                setup_seconds = time.monotonic() - setup_tick
                syndrome_batched = np.tile(local_syndrome, (member_count, 1))
                warm_batched = np.tile(signed_warm, (member_count, 1))
                bundle = decoder._get_bundle(0, batched_count)
                bundle.current_post[...] = cp.asarray(np.ascontiguousarray(warm_batched.T))
                decode_tick = time.monotonic()
                result = decoder.run(syndrome_batched, run_phase2=True)
                cp.cuda.Stream.null.synchronize()
                decode_seconds = time.monotonic() - decode_tick
                words = np.asarray(result['correction'], np.uint8).reshape(member_count, shot_count, -1)
                converged_all = np.asarray(result['converged'], bool).reshape(member_count, shot_count)
                outside = np.ones(logical.shape[0], bool)
                outside[list(allowed)] = False
                for member_index in range(member_count):
                    word = words[member_index]
                    converged = converged_all[member_index]
                    replay = parity_dense(word, local_h)
                    assert not np.any(converged & np.any(replay != local_syndrome, axis=1))
                    prediction = parity_dense(word, local_l)
                    delta = prediction ^ anchor_prediction
                    valid = converged & ~np.any(delta[:, outside], axis=1)
                    outcome = np.zeros(shot_count, np.int8)
                    for shift, bit in enumerate(allowed):
                        outcome |= delta[:, bit].astype(np.int8) << shift
                    member_converged[member_index, units] = converged
                    member_valid[member_index, units] = valid
                    member_outcome[member_index, units] = outcome
                    member_cost[member_index, units] = word @ local_weights.astype(np.float64)
                    member_delta[member_index, units] = delta
                    feasible_rows = np.flatnonzero(converged)
                    parts = []
                    for j in feasible_rows:
                        incumbent = correction[int(shots[j])].indices
                        outside_columns = np.setdiff1d(incumbent, columns, assume_unique=True)
                        parts.append(np.sort(np.concatenate((outside_columns, columns[word[j].astype(bool)]))).astype(np.int32))
                    complete_words = supports_csr(parts, h.shape[1])
                    bank.polish_and_add(shots[feasible_rows], complete_words, f'relay50/k{kind}/f{first}/m{member_index}', prediction=osd_prediction[shots[feasible_rows]] ^ delta[feasible_rows], core=baseline_group)
                geometry_reports.append(dict(kind=('single', 'adjacent_pair', 'contiguous_triple')[kind], first=first, units=len(units), rows=local_h.shape[0], columns=local_h.shape[1], setup_seconds=setup_seconds, decode_seconds=decode_seconds, valid_outputs=int(member_valid[:, units].sum())))
                del decoder, words, converged_all, syndrome_batched, warm_batched
                gc.collect()
                cp.get_default_memory_pool().free_all_blocks()
    decision_path = output / 'decisions.npz'
    with decision_path.open('wb') as handle:
        np.savez_compressed(handle, global_shot=gid, osd_prediction=osd_prediction, current_prediction=current_prediction, reviewed=reviewed, unit_shot=unit_shot, unit_kind=unit_kind, unit_first=unit_first, member_gamma=np.asarray([g for _, g in members]), member_seed=np.asarray([seed for seed, _ in members]), member_converged=member_converged, member_valid=member_valid, member_outcome=member_outcome, member_cost=member_cost, member_delta=member_delta, **bank.pack(), **pack_units(unit_shot, unit_kind, unit_first, np.arange(count), unit_baseline), **pack_blocks(block_rows, np.arange(count)))
    unit_accept = np.zeros(unit_count, bool)
    unit_choice = np.zeros(unit_count, np.int8)
    for unit in range(unit_count):
        mask = member_valid[:, unit]
        if int(mask.sum()) < fifty_MIN_VALID_VOTES:
            continue
        outcomes = member_outcome[mask, unit]
        if not np.all(outcomes == outcomes[0]):
            continue
        if np.any(member_converged[:, unit] & ~member_valid[:, unit]):
            continue
        unit_accept[unit] = True
        unit_choice[unit] = outcomes[0]
    shot_accept, stage_prediction = aggregate_units(current_prediction, unit_shot, unit_kind, unit_first, unit_accept, unit_choice)
    shot_accept = validate_overlapping_votes(bank, correction, osd_prediction, stage_prediction, shot_accept, unit_shot, unit_kind, unit_first)
    baseline_accept, baseline_prediction = aggregate_units(current_prediction, unit_shot[unit_baseline], unit_kind[unit_baseline], unit_first[unit_baseline], unit_accept[unit_baseline], unit_choice[unit_baseline])
    baseline_accept = validate_overlapping_votes(bank, correction, osd_prediction, baseline_prediction, baseline_accept, unit_shot[unit_baseline], unit_kind[unit_baseline], unit_first[unit_baseline])
    changed_baseline = baseline_accept & np.any(stage_prediction != baseline_prediction, axis=1)
    for shot in np.flatnonzero(baseline_accept):
        bank.protect(int(shot), correction[shot].indices, osd_prediction[shot], baseline_prediction[shot], 2)
    shot_accept[changed_baseline] = False
    old_unanimous_accept = shot_accept.copy()
    member_seed = np.asarray([seed for seed, _ in members])
    seed_unit_pass, distinct_seed_count = seed_coverage(member_valid, member_seed)
    seed_pass = np.ones(count, bool)
    np.logical_and.at(seed_pass, unit_shot, seed_unit_pass)
    for shot in np.flatnonzero(old_unanimous_accept & ~seed_pass & ~baseline_accept):
        bank.protect(int(shot), correction[shot].indices, osd_prediction[shot], stage_prediction[shot], 2)
    shot_accept &= seed_pass
    for shot in np.flatnonzero(shot_accept):
        if bank.conflicts_with_front(int(shot), stage_prediction[shot]):
            if not baseline_accept[shot]:
                bank.protect(int(shot), correction[shot].indices, osd_prediction[shot], stage_prediction[shot], 2)
            shot_accept[shot] = False
    shot_accept = run_blocks(h, logical, probability, raw_detector, correction, posterior, osd_prediction, stage_prediction, shot_accept, bank, block_rows, 2, output / 'long_blocks', None)
    with isolate_regional_solves():
        shot_accept, _ = apply_guard(bank, osd_prediction, stage_prediction, shot_accept, region_models=str(model_root / 'regions.npz'))
    aggregate_path = output / 'aggregate_decision.npz'
    with aggregate_path.open('wb') as handle:
        np.savez_compressed(handle, global_shot=gid, shot_accept=shot_accept, prediction=stage_prediction)
    tail = np.flatnonzero(~shot_accept)
    tail_correction = correction[tail].tocsr()
    tail_routes = [route_bits[int(pos)] for pos in tail]
    tail_route_indptr = np.cumsum([0] + [len(bits) for bits in tail_routes], dtype=np.int64)
    tail_route_indices = np.concatenate(tail_routes).astype(np.int8) if tail_route_indptr[-1] else np.empty(0, np.int8)
    tail_path = output / 'tail_review.npz'
    with tail_path.open('wb') as handle:
        np.savez_compressed(handle, global_shot=gid[tail], posterior=posterior[tail], residual=residual_global[tail], syndrome=syndrome_global[tail], osd_prediction=osd_prediction[tail], current_prediction=stage_prediction[tail], top_bits=top_bits[tail], top_z=top_z[tail], correction_indptr=tail_correction.indptr, correction_indices=tail_correction.indices, correction_shape=np.asarray(tail_correction.shape, np.int64), route_indptr=tail_route_indptr, route_indices=tail_route_indices, **bank.pack(tail), **pack_units(unit_shot, unit_kind, unit_first, tail, unit_baseline), **pack_blocks(block_rows, tail))
    return (gid[shot_accept], stage_prediction[shot_accept], gid[tail])


# Order one

order_one_WORKERS = 32

def order_one(input_root, output_root):
    stage1_root, remote_root = (input_root, output_root)
    import multiprocessing
    import pickle
    import time
    import numpy as np
    import scipy.sparse as sp
    started = time.monotonic()
    output = Path(work_root.get()) / remote_root
    output.mkdir(parents=True, exist_ok=True)
    input_path = Path(work_root.get()) / stage1_root / 'tail_review.npz'
    with np.load(input_path, allow_pickle=False) as saved:
        gid = saved['global_shot'].copy()
        posterior = saved['posterior'].copy()
        residual = saved['residual'].copy()
        syndrome = saved['syndrome'].copy()
        prior_prediction = saved['current_prediction'].copy()
    h, logicals, probabilities = load_sparse(str(model_root / 'graph.npz'))
    ncheck, ncol = h.shape
    count = len(gid)
    assert count > 0
    context = multiprocessing.get_context('spawn')
    posterior_buffer = context.RawArray('f', count * ncol)
    residual_buffer = context.RawArray('B', count * ncheck)
    np.frombuffer(posterior_buffer, dtype=np.float32).reshape(count, ncol)[:] = posterior
    np.frombuffer(residual_buffer, dtype=np.uint8).reshape(count, ncheck)[:] = residual
    words_path = str(work_root.get() / 'osd1_words.pkl')
    with open(words_path, 'wb') as handle:
        pickle.dump(column_words(h), handle, protocol=5)
    ready = context.Queue()
    pool = context.Pool(order_one_WORKERS, initializer=osd1_workers_initialize, initargs=(words_path, posterior_buffer, residual_buffer, (count, ncol, ncheck), ready))
    pids = sorted((ready.get(timeout=300) for _ in range(order_one_WORKERS)))
    assert len(set(pids)) == order_one_WORKERS
    rows = [None] * count
    osd_started = time.monotonic()
    completed = 0
    for row in pool.imap_unordered(complete, range(count), chunksize=1):
        rows[int(row['index'])] = row
        completed += 1
    pool.close()
    pool.join()

    def sparse(parts):
        indptr = np.cumsum([0] + [len(part) for part in parts], dtype=np.int64)
        indices = np.concatenate(parts).astype(np.int32, copy=False) if indptr[-1] else np.empty(0, np.int32)
        return sp.csr_matrix((np.ones(len(indices), np.uint8), indices, indptr), shape=(len(parts), ncol))
    initial = sparse([row['initial'] for row in rows])
    repair = sparse([row['repair'] for row in rows])
    correction = sparse([row['correction'] for row in rows])
    combined = (initial + repair).tocsr()
    combined.data &= 1
    combined.eliminate_zeros()
    assert (combined != correction).nnz == 0
    assert not np.any(five_packet_decoder_common_parity(correction, h) ^ syndrome)
    prediction = five_packet_decoder_common_parity(correction, logicals)
    physical_cost = np.asarray(correction @ np.log((1 - probabilities) / probabilities)).ravel()
    stats = [row['stats'] for row in rows]
    decision_path=output/'decisions.npz'
    with decision_path.open('wb') as handle:
        np.savez_compressed(handle, global_shot=gid, prior_prediction=prior_prediction, prediction=prediction, physical_cost=physical_cost, correction_indptr=correction.indptr, correction_indices=correction.indices, correction_shape=np.asarray(correction.shape, np.int64), selected_order=np.asarray([stat['selected_order'] for stat in stats], np.int8), selected_nonbasis=np.asarray([stat['selected_nonbasis'] for stat in stats], np.int32), posterior_repair_cost=np.asarray([stat['posterior_repair_cost'] for stat in stats]))
    return None



RAW = None

MODELS = {}

def initialize_paired_osd_workers(path, ready):
    global RAW
    RAW = dict(np.load(path))
    ready.put(os.getpid())

def complete_score(task):
    """Lightweight paired completion for population scoring."""
    bit, positions, anchors, hard, posterior = task
    if bit not in MODELS:
        m = model(RAW, bit)
        MODELS[bit] = (m, column_words(m['checks']))
    m, words = MODELS[bit]
    matrix = m['checks']
    rows = []
    for j, pos in enumerate(positions):
        signed = m['weights'] * (1 - 2 * anchors[j].astype(float))
        for outcome in (0, 1):
            before = hard[outcome, j]
            post = posterior[outcome, j]
            assert np.array_equal(before, post < 0) and np.isfinite(post).all()
            target = m['target'] * outcome
            residual = target ^ np.asarray(matrix @ before.astype(np.int32)).ravel() & 1
            flips, stats = repair(words, residual, np.abs(post), record_order=False)
            fixed = before.copy()
            fixed[flips] ^= 1
            assert not np.any(target ^ np.asarray(matrix @ fixed.astype(np.int32)).ravel() & 1)
            rows.append((int(pos), outcome, float(fixed @ signed), int(len(flips)), np.flatnonzero(fixed).astype(np.int32), stats['columns_examined']))
    return rows



def model(saved, bit):
    p = f'b{bit}_'
    return dict(columns=saved[p + 'columns'], phase=saved[p + 'phase_rows'], weights=saved[p + 'weights'], checks=sp.csr_matrix((saved[p + 'h_data'], saved[p + 'h_indices'], saved[p + 'h_indptr']), shape=tuple(saved[p + 'h_shape'])), target=saved[p + 'target'], rows={n: saved[p + 'basis_' + n] for n in ('degree', 'random17', 'random9973')})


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


# Osd1 column basis

def osd1_column_basis_weighted_bits(word, weights):
    total = 0.0
    while word:
        bit = (word & -word).bit_length() - 1
        word &= word - 1
        total += float(weights[bit])
    return total

def repair_order1(words, residual, reliability):
    reliability = np.asarray(reliability, np.float64)
    if not np.isfinite(reliability).all():
        raise ValueError('Nonfinite BP reliability')
    if np.any(reliability < 0):
        raise ValueError('Reliability must be abs(posterior)')
    target = vector_word(residual)
    basis = {}
    basis_columns = []
    representations = [None] * len(words)
    is_basis = np.zeros(len(words), bool)
    order = np.argsort(reliability, kind='stable')
    for raw in order:
        column = int(raw)
        value = words[column]
        expression = 0
        while value:
            pivot = value.bit_length() - 1
            old = basis.get(pivot)
            if old is None:
                expression ^= 1 << len(basis_columns)
                basis[pivot] = (value, expression)
                basis_columns.append(column)
                is_basis[column] = True
                representations[column] = expression
                break
            value ^= old[0]
            expression ^= old[1]
        if not value:
            representations[column] = expression
    coefficients = 0
    remaining = target
    while remaining:
        item = basis.get(remaining.bit_length() - 1)
        if item is None:
            raise ValueError('Residual syndrome outside matrix image')
        remaining ^= item[0]
        coefficients ^= item[1]
    basis_reliability = reliability[np.asarray(basis_columns, np.int64)]
    best_coefficients = coefficients
    best_nonbasis = -1
    best_cost = osd1_column_basis_weighted_bits(coefficients, basis_reliability)
    candidates = 0
    for raw in order:
        column = int(raw)
        if is_basis[column]:
            continue
        candidates += 1
        candidate_coefficients = coefficients ^ int(representations[column])
        cost = float(reliability[column]) + osd1_column_basis_weighted_bits(candidate_coefficients, basis_reliability)
        if cost < best_cost:
            best_cost = cost
            best_coefficients = candidate_coefficients
            best_nonbasis = column
    selected = []
    word = best_coefficients
    while word:
        bit = (word & -word).bit_length() - 1
        word &= word - 1
        selected.append(basis_columns[bit])
    if best_nonbasis >= 0:
        selected.append(best_nonbasis)
    selected = np.asarray(sorted(selected), np.int64)
    replay = 0
    for column in selected:
        replay ^= words[int(column)]
    assert replay == target
    return (selected, dict(basis_size=len(basis_columns), order1_candidates=candidates, selected_order=0 if best_nonbasis < 0 else 1, posterior_repair_cost=best_cost, selected_nonbasis=best_nonbasis))


# Osd1 top2 logical

def osd1_top2_logical_weighted_bits(word, weights):
    total = 0.0
    while word:
        bit = (word & -word).bit_length() - 1
        word &= word - 1
        total += float(weights[bit])
    return total

def repair_order1_top2(words, logical_words, residual, reliability):
    reliability = np.asarray(reliability, np.float64)
    if not np.isfinite(reliability).all() or np.any(reliability < 0):
        raise ValueError('Reliability must be finite and nonnegative')
    basis = {}
    basis_columns = []
    representations = [None] * len(words)
    representation_logical = [None] * len(words)
    is_basis = np.zeros(len(words), bool)
    order = np.argsort(reliability, kind='stable')
    for raw in order:
        column = int(raw)
        value = words[column]
        expression = 0
        expression_logical = 0
        while value:
            pivot = value.bit_length() - 1
            old = basis.get(pivot)
            if old is None:
                expression ^= 1 << len(basis_columns)
                expression_logical ^= int(logical_words[column])
                basis[pivot] = (value, expression, expression_logical)
                basis_columns.append(column)
                is_basis[column] = True
                representations[column] = expression
                representation_logical[column] = expression_logical
                break
            value ^= old[0]
            expression ^= old[1]
            expression_logical ^= old[2]
        if not value:
            representations[column] = expression
            representation_logical[column] = expression_logical
    coefficients = 0
    coefficients_logical = 0
    remaining = vector_word(residual)
    while remaining:
        item = basis.get(remaining.bit_length() - 1)
        if item is None:
            raise ValueError('Residual syndrome outside matrix image')
        remaining ^= item[0]
        coefficients ^= item[1]
        coefficients_logical ^= item[2]
    basis_reliability = reliability[np.asarray(basis_columns, np.int64)]
    best = (osd1_top2_logical_weighted_bits(coefficients, basis_reliability), coefficients_logical, -1, coefficients)
    second = None

    def consider(choice):
        nonlocal best, second
        cost, label, _, _ = choice
        if label == best[1]:
            if cost < best[0]:
                best = choice
            return
        if second is not None and label == second[1]:
            if cost < second[0]:
                second = choice
                if second[0] < best[0]:
                    best, second = (second, best)
            return
        if cost < best[0]:
            second = best
            best = choice
        elif second is None or cost < second[0]:
            second = choice
    candidates = 1
    for raw in order:
        column = int(raw)
        if is_basis[column]:
            continue
        candidates += 1
        expression = coefficients ^ int(representations[column])
        label = coefficients_logical ^ int(representation_logical[column]) ^ int(logical_words[column])
        cost = float(reliability[column]) + osd1_top2_logical_weighted_bits(expression, basis_reliability)
        consider((cost, label, column, expression))
    if second is None:
        raise ValueError('OSD-1 list has only one logical class')

    def support(choice):
        _, _, nonbasis, expression = choice
        selected = []
        word = expression
        while word:
            bit = (word & -word).bit_length() - 1
            word &= word - 1
            selected.append(basis_columns[bit])
        if nonbasis >= 0:
            selected.append(nonbasis)
        return np.asarray(sorted(selected), np.int64)
    best_support = support(best)
    second_support = support(second)
    return (best_support, second_support, dict(basis_size=len(basis_columns), order1_candidates=candidates - 1, best_cost=float(best[0]), second_cost=float(second[0]), logical_gap=float(second[0] - best[0]), best_repair_logical_word=int(best[1]), second_repair_logical_word=int(second[1]), best_nonbasis=int(best[2]), second_nonbasis=int(second[2])))






MAX_MIP_STARTS = 4

REGION_REVIEW_SCHEMA = 1

def adjacent_triple_mask(surgery_z):
    z = np.asarray(surgery_z, np.float64)
    assert z.shape[-1] == 18 and np.isfinite(z).all()
    windows = np.lib.stride_tricks.sliding_window_view(z, 3, axis=-1)
    return (windows.min(axis=-1) >= 2) & (windows.max(axis=-1) >= 3)

def review_units(route_bits, top_bits, top_z, surgery_z=None, triple_mask=None):
    """Keep every triggered triple, including overlapping triples."""
    bits = list(dict.fromkeys(map(int, route_bits)))
    assert all((0 <= bit < 18 for bit in bits))
    mask = adjacent_triple_mask(surgery_z) if triple_mask is None else np.asarray(triple_mask, bool)
    assert mask.shape == (16,)
    starts = np.flatnonzero(mask)
    units = [(2, int(first)) for first in starts]
    covered = {bit for first in starts for bit in range(int(first), int(first) + 3)}
    top, z = (np.asarray(top_bits, int), np.asarray(top_z, float))
    if z[0] >= 3 and z[1] >= 2 and (abs(int(top[0]) - int(top[1])) == 1):
        pair = set(map(int, top[:2]))
        if pair.issubset(bits) and (not pair.issubset(covered)):
            units.append((1, min(pair)))
            covered.update(pair)
    units.extend(((0, bit) for bit in bits if bit not in covered))
    return units

def pack_units(unit_shot, unit_kind, unit_first, positions, baseline=None):
    """Serialize explicit geometry, rebasing shot indices for a tail subset."""
    positions = np.asarray(positions, np.int64)
    assert len(np.unique(positions)) == len(positions)
    mapping = {int(old): new for new, old in enumerate(positions)}
    rows = [(mapping[int(s)], int(k), int(f)) for s, k, f in zip(unit_shot, unit_kind, unit_first) if int(s) in mapping]
    values = np.asarray(rows, np.int64).reshape(-1, 3)
    first, kind = (values[:, 2], values[:, 1])
    data = dict(review_schema=np.asarray([REGION_REVIEW_SCHEMA], np.int16), review_unit_shot=values[:, 0], review_unit_kind=kind.astype(np.int8), review_unit_first=first.astype(np.int8), review_window_lo=np.maximum(0, first - 1).astype(np.int8), review_window_hi=np.minimum(18, first + kind + 2).astype(np.int8), review_native_initial=first <= 1, review_native_terminal=first + kind >= 16)
    if baseline is not None:
        data['review_unit_baseline'] = np.asarray(baseline, bool)[[j for j, s in enumerate(unit_shot) if int(s) in mapping]]
    return data

def units_from_pack(saved, routes, top_bits, top_z):
    if 'review_schema' in saved:
        assert int(saved['review_schema'][0]) == REGION_REVIEW_SCHEMA
        shot = np.asarray(saved['review_unit_shot'], np.int64)
        kind = np.asarray(saved['review_unit_kind'], np.int8)
        first = np.asarray(saved['review_unit_first'], np.int8)
        expected = pack_units(shot, kind, first, np.arange(len(routes)))
        for key, value in expected.items():
            assert np.array_equal(value, saved[key]), key
    else:
        if 'surgery_z' not in saved and 'joint_triple_mask' not in saved:
            raise ValueError('Review input requires explicit review units or all 18 surgery_z scores')
        rows = [(s, kind, first) for s, bits in enumerate(routes) for kind, first in review_units(bits, top_bits[s], top_z[s], saved['surgery_z'][s] if 'surgery_z' in saved else None, saved['joint_triple_mask'][s] if 'joint_triple_mask' in saved else None)]
        values = np.asarray(rows, np.int64).reshape(-1, 3)
        shot, kind, first = values.T
    assert len(shot) == len(kind) == len(first)
    assert np.all((shot >= 0) & (shot < len(routes)))
    assert np.all((kind >= 0) & (kind <= 2) & (first >= 0) & (first + kind < 18))
    assert len(set(zip(shot.tolist(), kind.tolist(), first.tolist()))) == len(shot)
    for s, bits in enumerate(routes):
        covered = {b for k, f in zip(kind[shot == s], first[shot == s]) for b in range(int(f), int(f + k + 1))}
        assert covered and set(map(int, bits)).issubset(covered), (s, bits, covered)
    return (shot, kind, first)

def aggregate_units(anchor_prediction, shot, kind, first, accepted, choice):
    """Apply each agreed shared-bit change once."""
    result = np.asarray(anchor_prediction, np.uint8).copy()
    ok = np.zeros(len(result), bool)
    ok[np.asarray(shot, int)] = True
    votes = np.full((len(result), 18), -1, np.int8)
    for s, k, f, accept, outcome in zip(shot, kind, first, accepted, choice):
        s, k, f = (int(s), int(k), int(f))
        if not accept:
            ok[s] = False
            continue
        for shift, bit in enumerate(range(f, f + k + 1)):
            value = int(outcome) >> shift & 1
            if votes[s, bit] >= 0 and votes[s, bit] != value:
                ok[s] = False
            else:
                votes[s, bit] = value
    result[:, :18] ^= np.maximum(votes, 0).astype(np.uint8)
    return (ok, result)

def supports_csr(parts, ncol):
    ptr = np.cumsum([0] + [len(x) for x in parts], dtype=np.int64)
    ix = np.concatenate(parts).astype(np.int32) if ptr[-1] else np.empty(0, np.int32)
    return sp.csr_matrix((np.ones(len(ix), np.uint8), ix, ptr), shape=(len(parts), ncol))

def matrix_parity(words, matrix):
    return np.asarray((words.astype(np.int64) @ matrix.T).toarray(), np.uint8) & 1

def seed_coverage(member_valid, member_seed, minimum=3):
    valid = np.asarray(member_valid, bool)
    seeds = np.asarray(member_seed)
    assert valid.shape[0] == len(seeds)
    counts = np.stack([np.any(valid[seeds == seed], axis=0) for seed in np.unique(seeds)]).sum(axis=0)
    return (counts >= minimum, counts)

class CandidateBank:
    """Retain one feasible minimum-physical-cost word per observed class."""

    def __init__(self, h, logical, weights, syndrome, global_shot):
        self.h, self.logical = (h, logical)
        self.weights = np.asarray(weights, np.float64)
        self.syndrome = np.asarray(syndrome, np.uint8)
        self.gid = np.asarray(global_shot, np.int64)
        assert len(self.syndrome) == len(self.gid) == len(np.unique(self.gid))
        self.rows = [dict() for _ in self.gid]
        self.pool = [dict() for _ in self.gid]
        self.protected = [dict() for _ in self.gid]
        self.core_classes = [set() for _ in self.gid]
        self.matcher = None
        self.polish_seconds = 0.0
        self.polished_candidates = 0

    def add_many(self, shots, words, source, prediction=None, core=True):
        shots = np.asarray(shots, np.int64)
        words = words.tocsr()
        assert words.shape == (len(shots), self.h.shape[1])
        assert np.all((shots >= 0) & (shots < len(self.gid)))
        assert np.all(words.data == 1) and words.has_canonical_format
        assert np.array_equal(matrix_parity(words, self.h), self.syndrome[shots])
        pred = matrix_parity(words, self.logical)
        if prediction is not None:
            assert np.array_equal(pred, prediction)
        costs = np.asarray(words @ self.weights).ravel()
        assert np.isfinite(costs).all()
        sources = [source] * len(shots) if isinstance(source, str) else source
        assert len(sources) == len(shots)
        for i, (shot, cost) in enumerate(zip(shots, costs)):
            key = pred[i].tobytes()
            support = words.indices[words.indptr[i]:words.indptr[i + 1]].copy()
            self.pool[int(shot)][support.tobytes()] = support
            if core:
                self.core_classes[int(shot)].add(key)
            old = self.rows[int(shot)].get(key)
            if old is None or cost < old['cost'] - 1e-10:
                self.rows[int(shot)][key] = dict(cost=float(cost), prediction=pred[i].copy(), support=support, source=str(sources[i]))

    def load(self, saved):
        if 'bank_schema' not in saved:
            return
        assert int(saved['bank_schema'][0]) == REGION_REVIEW_SCHEMA
        lookup = {int(g): i for i, g in enumerate(self.gid)}
        gids = saved['bank_global_shot']
        selected = np.asarray([j for j, g in enumerate(gids) if int(g) in lookup], np.int64)
        parts = [saved['bank_indices'][saved['bank_indptr'][j]:saved['bank_indptr'][j + 1]] for j in selected]
        words = supports_csr(parts, self.h.shape[1])
        assert np.allclose(np.asarray(words @ self.weights).ravel(), saved['bank_cost'][selected], rtol=0, atol=1e-07)
        self.add_many([lookup[int(gids[j])] for j in selected], words, saved['bank_source'][selected], saved['bank_prediction'][selected])
        if 'bank_core' in saved:
            for j in selected:
                shot = lookup[int(gids[j])]
                key = saved['bank_prediction'][j].tobytes()
                if not saved['bank_core'][j]:
                    self.core_classes[shot].discard(key)
                if saved['bank_protected_level'][j] >= 0:
                    self.protected[shot][key] = int(saved['bank_protected_level'][j])
        if 'bank_pool_global_shot' in saved:
            pg = saved['bank_pool_global_shot']
            pi = saved['bank_pool_indices']
            pp = saved['bank_pool_indptr']
            chosen = [j for j, g in enumerate(pg) if int(g) in lookup]
            parts = [pi[pp[j]:pp[j + 1]] for j in chosen]
            ps = np.asarray([lookup[int(pg[j])] for j in chosen], int)
            assert np.array_equal(matrix_parity(supports_csr(parts, self.h.shape[1]), self.h), self.syndrome[ps])
            for shot, support in zip(ps, parts):
                self.pool[int(shot)][support.tobytes()] = support.copy()

    def pack(self, positions=None):
        positions = list(range(len(self.gid)) if positions is None else positions)
        records = [(int(s), row) for s in positions for key, row in sorted(self.rows[int(s)].items())]
        parts = [r['support'] for _, r in records]
        words = supports_csr(parts, self.h.shape[1])
        pool_rows = [(int(s), support) for s in positions for support in self.pool[int(s)].values()]
        pool_words = supports_csr([support for _, support in pool_rows], self.h.shape[1])
        return dict(bank_schema=np.asarray([REGION_REVIEW_SCHEMA], np.int16), bank_global_shot=np.asarray([self.gid[s] for s, _ in records], np.int64), bank_indptr=words.indptr, bank_indices=words.indices, bank_prediction=np.asarray([r['prediction'] for _, r in records], np.uint8).reshape(-1, self.logical.shape[0]), bank_cost=np.asarray([r['cost'] for _, r in records], np.float64), bank_source=np.asarray([r['source'] for _, r in records], dtype='U160'), bank_core=np.asarray([r['prediction'].tobytes() in self.core_classes[s] for s, r in records], bool), bank_protected_level=np.asarray([self.protected[s].get(r['prediction'].tobytes(), -1) for s, r in records], np.int8), bank_pool_global_shot=np.asarray([self.gid[s] for s, _ in pool_rows], np.int64), bank_pool_indices=pool_words.indices, bank_pool_indptr=pool_words.indptr)

    def polish_and_add(self, shots, words, source, batch_size=1024, prediction=None, core=True):
        """Optimize graph columns; retain original classes even if polish flips."""
        import pymatching
        tick = time.monotonic()
        words = words.tocsr()
        shots = np.asarray(shots, np.int64)
        self.add_many(shots, words, source, prediction, core=core)
        if self.matcher is None:
            self.graph_columns = np.flatnonzero(np.diff(self.h.tocsc().indptr) <= 2)
            self.hg = self.h[:, self.graph_columns].tocsc()
            self.matcher = pymatching.Matching.from_check_matrix(self.hg, weights=self.weights[self.graph_columns])
            self.is_graph = np.zeros(self.h.shape[1], bool)
            self.is_graph[self.graph_columns] = True
        for lo in range(0, words.shape[0], batch_size):
            old = words[lo:lo + batch_size]
            target = matrix_parity(old[:, self.graph_columns], self.hg)
            matched = sp.csr_matrix(self.matcher.decode_batch(target))
            assert np.array_equal(matrix_parity(matched, self.hg), target)
            parts = []
            for i in range(old.shape[0]):
                support = old.indices[old.indptr[i]:old.indptr[i + 1]]
                graph = self.graph_columns[matched.indices[matched.indptr[i]:matched.indptr[i + 1]]]
                parts.append(np.sort(np.concatenate((support[~self.is_graph[support]], graph))))
            refined = supports_csr(parts, self.h.shape[1])
            assert np.max(np.asarray((refined.astype(np.int16) - old.astype(np.int16)) @ self.weights), initial=0) < 1e-06
            self.add_many(shots[lo:lo + len(parts)], refined, str(source) + '/matching', core=core)
        self.polished_candidates += words.shape[0]
        self.polish_seconds += time.monotonic() - tick

    def select(self, shot, priority_predictions=(), limit=MAX_MIP_STARTS, core_only=False):
        """Reserve OSD classes, then cheapest unrepresented classes; at most four."""
        assert 1 <= limit <= MAX_MIP_STARTS
        shot = int(shot)
        rows = self.rows[shot]
        keys = list(self.protected[shot])
        keys = list(dict.fromkeys(keys + [np.asarray(p, np.uint8).tobytes() for p in priority_predictions]))
        assert len(keys) <= limit and all((k in rows for k in keys))
        eligible = set(rows) if not core_only else self.core_classes[shot] | set(keys)
        ordered = sorted(eligible, key=lambda k: (rows[k]['cost'], k))
        keys.extend((k for k in ordered if k not in keys))
        return sorted([rows[k] for k in keys[:limit]], key=lambda r: (r['cost'], r['prediction'].tobytes()))

    def protect(self, shot, anchor_support, anchor_prediction, target_prediction, level):
        """Pin a complete already-accepted outcome, never an unassembled label."""
        shot = int(shot)
        if not self.complete_prediction(shot, anchor_support, anchor_prediction, target_prediction):
            raise ValueError('Cannot reconstruct protected accepted correction')
        key = np.asarray(target_prediction, np.uint8).tobytes()
        self.protected[shot][key] = min(int(level), self.protected[shot].get(key, int(level)))

    def conflicts_with_front(self, shot, prediction):
        return any((level == 0 and key != np.asarray(prediction, np.uint8).tobytes() for key, level in self.protected[int(shot)].items()))

    def recombine(self, shot, anchor_support):
        """Improve proposed starts using independent kernel components."""
        from scipy.sparse.csgraph import connected_components
        shot = int(shot)
        anchor = np.asarray(anchor_support, np.int32)
        hc = self.h.tocsc().astype(np.int16)
        parts = []
        before = min((r['cost'] for r in self.rows[shot].values()))
        tick = time.monotonic()
        for support in list(self.pool[shot].values()):
            delta = np.setxor1d(anchor, support)
            if not len(delta):
                continue
            local = hc[:, delta]
            count, labels = connected_components(local.T @ local, directed=False)
            change = np.bincount(labels, weights=self.weights[delta] * np.where(np.isin(delta, anchor), -1, 1), minlength=count)
            word = np.setxor1d(anchor, delta[change[labels] < -1e-08])
            if self.weights[word].sum() < min(self.weights[anchor].sum(), self.weights[support].sum()) - 1e-06:
                parts.append(word)
        if parts:
            self.polish_and_add(np.full(len(parts), shot), supports_csr(parts, hc.shape[1]), 'component_recombination', core=False)
        return dict(seconds=time.monotonic() - tick, generated=len(parts), best_cost_improvement=before - min((r['cost'] for r in self.rows[shot].values())))

    def complete_prediction(self, shot, anchor_support, anchor_prediction, target_prediction):
        """Build a feasible word for a composed vote using cached kernel moves."""

        def integer(bits):
            return int.from_bytes(np.packbits(bits, bitorder='little').tobytes(), 'little')
        rows = list(self.rows[int(shot)].values())
        basis = {}
        for j, row in enumerate(rows):
            value, combination = (integer(row['prediction'] ^ anchor_prediction), 1 << j)
            while value:
                pivot = value.bit_length() - 1
                if pivot not in basis:
                    basis[pivot] = (value, combination)
                    break
                other, mask = basis[pivot]
                value ^= other
                combination ^= mask
        value, combination = (integer(target_prediction ^ anchor_prediction), 0)
        while value:
            pivot = value.bit_length() - 1
            if pivot not in basis:
                return False
            other, mask = basis[pivot]
            value ^= other
            combination ^= mask
        support = np.asarray(anchor_support, np.int32).copy()
        for j, row in enumerate(rows):
            if combination >> j & 1:
                support = np.setxor1d(support, np.setxor1d(anchor_support, row['support']))
        self.add_many([shot], supports_csr([support], self.h.shape[1]), 'overlapping_consensus', np.asarray(target_prediction)[None, :])
        return True

def validate_overlapping_votes(bank, anchor, anchor_prediction, prediction, accepted, unit_shot, unit_kind, unit_first):
    coverage = np.zeros((len(accepted), 18), np.int16)
    for shot, kind, first in zip(unit_shot, unit_kind, unit_first):
        coverage[int(shot), int(first):int(first + kind + 1)] += 1
    for shot in np.flatnonzero(accepted & np.any(coverage > 1, axis=1)):
        accepted[shot] = bank.complete_prediction(int(shot), anchor[int(shot)].indices, anchor_prediction[shot], prediction[shot])
    return accepted

def attach_complete_starts(model, bits, parity_vars, h, syndrome, records):
    """Supply all integer variables; disable partial-start completion search."""
    assert 0 < len(records) <= MAX_MIP_STARTS
    model.NumStart = len(records)
    model.Params.StartNodeLimit = -2
    wide_h = h.astype(np.int64)
    for number, row in enumerate(records):
        word = np.zeros(h.shape[1], np.uint8)
        word[row['support']] = 1
        totals = np.asarray(wide_h @ word).ravel()
        assert np.array_equal(totals & 1, syndrome)
        model.Params.StartNumber = number
        bits.Start = word.astype(np.float64)
        parity_vars.Start = ((totals - syndrome) // 2).astype(np.float64)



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



def challenge(h, logical, probability, corrections, budget=32, batch_size=128):
    import pymatching
    assert budget == 32, 'Proposal budget'
    started = time.monotonic()
    h = h.tocsc()
    w = np.log((1 - probability) / probability)
    graph = np.flatnonzero(np.diff(h.indptr) <= 2)
    is_graph = np.zeros(h.shape[1], bool)
    is_graph[graph] = True
    hg, lg = (h[:, graph], logical[:, graph])
    matcher = pymatching.Matching.from_check_matrix(hg, weights=w[graph])
    columns = column_words(h)
    basis = {}
    for col in graph:
        value = columns[col]
        while value:
            pivot = value.bit_length() - 1
            if pivot not in basis:
                basis[pivot] = value
                break
            value ^= basis[pivot]
    signatures = [0] * h.shape[1]
    buckets = {}
    for col in np.flatnonzero(~is_graph):
        value = columns[col]
        remainder = 0
        while value:
            pivot = value.bit_length() - 1
            if pivot in basis:
                value ^= basis[pivot]
            else:
                remainder |= 1 << pivot
                value ^= 1 << pivot
        signatures[col] = remainder
        buckets.setdefault(remainder, []).append(int(col))
    for items in buckets.values():
        items.sort(key=lambda col: (w[col], col))
    setup_seconds = time.monotonic() - started
    old_prediction = matrix_parity(corrections, logical)
    original_cost = np.asarray(corrections @ w).ravel()
    route = np.zeros_like(old_prediction)
    saved = [{} for _ in range(corrections.shape[0])]
    attempted = 0
    for lo in range(0, corrections.shape[0], batch_size):
        stop = min(lo + batch_size, corrections.shape[0])
        old = corrections[lo:stop]
        old_graph = old[:, graph]
        target = matrix_parity(old_graph, hg)
        matched_base = sp.csr_matrix(matcher.decode_batch(target))
        assert np.array_equal(matrix_parity(matched_base, hg), target)
        base_cost = original_cost[lo:stop] + np.asarray((matched_base.astype(np.int16) - old_graph.astype(np.int16)) @ w[graph]).ravel()
        moves = []
        owners = []
        changes = []
        for j in range(stop - lo):
            support = old[j].indices
            active = set(map(int, support[~is_graph[support]]))
            active_buckets = {}
            proposals = {}
            for col in active:
                sig = signatures[col]
                active_buckets.setdefault(sig, []).append(col)
                if sig == 0:
                    proposals[col,] = -float(w[col])
                else:
                    alt = next((q for q in buckets[sig] if q not in active), None)
                    if alt is not None:
                        proposals[tuple(sorted((col, alt)))] = float(w[alt] - w[col])
            for items in active_buckets.values():
                if len(items) >= 2:
                    items.sort(key=lambda q: (-w[q], q))
                    a, b = items[:2]
                    proposals[tuple(sorted((a, b)))] = -float(w[a] + w[b])
            for move in sorted(proposals, key=lambda x: (proposals[x], x))[:budget]:
                signature = 0
                for col in move:
                    signature ^= signatures[col]
                assert signature == 0
                moves.append(np.asarray(move, np.int32))
                owners.append(j)
                changes.append(proposals[move])
        if not moves:
            continue
        owners = np.asarray(owners, int)
        toggles = supports_csr(moves, h.shape[1])
        targets = target[owners] ^ matrix_parity(toggles, h)
        matched = sp.csr_matrix(matcher.decode_batch(targets))
        assert np.array_equal(matrix_parity(matched, hg), targets)
        prediction = old_prediction[lo + owners] ^ matrix_parity(old_graph, lg)[owners] ^ matrix_parity(matched, lg) ^ matrix_parity(toggles, logical)
        costs = original_cost[lo + owners] - np.asarray(old_graph @ w[graph]).ravel()[owners] + np.asarray(matched @ w[graph]).ravel() + changes
        delta = prediction ^ old_prediction[lo + owners]
        improves = costs < base_cost[owners] - 1e-06
        np.bitwise_or.at(route, lo + owners[improves], delta[improves])
        for i in np.flatnonzero(improves):
            shot = lo + owners[i]
            key = prediction[i].tobytes()
            previous = saved[shot].get(key)
            if previous is not None and previous[0] <= costs[i]:
                continue
            support = corrections[shot].indices
            higher = np.setxor1d(support[~is_graph[support]], moves[i])
            support = np.sort(np.concatenate((higher, graph[matched[i].indices])))
            saved[shot][key] = (float(costs[i]), support)
        attempted += len(moves)
    shots = []
    parts = []
    predictions = []
    for shot, rows in enumerate(saved):
        for key, (_, support) in rows.items():
            shots.append(shot)
            parts.append(support)
            predictions.append(np.frombuffer(key, np.uint8))
    shots = np.asarray(shots, int)
    words = supports_csr(parts, h.shape[1])
    assert np.array_equal(matrix_parity(words, h), matrix_parity(corrections[shots], h))
    assert np.array_equal(matrix_parity(words, logical), np.asarray(predictions, np.uint8).reshape(-1, logical.shape[0]))
    return dict(route_delta=route, candidate_shot=shots, candidates=words, report=dict(budget=budget, attempted=attempted, setup_seconds=setup_seconds, elapsed_seconds=time.monotonic() - started, logical_route_shots=int(route.any(axis=1).sum()), spectator_route_shots=int(route[:, 18:].any(axis=1).sum())))



def triple_first(top_bits, top_z):
    bits = np.asarray(top_bits, dtype=np.int64)
    scores = np.asarray(top_z, dtype=np.float64)
    assert bits.shape == scores.shape and bits.shape[-1] >= 3
    b = bits[..., :3]
    ordered = np.sort(b, axis=-1)
    consecutive = np.all(np.diff(ordered, axis=-1) == 1, axis=-1)
    enabled = consecutive & (scores[..., 0] >= 3) & (scores[..., 2] >= 2)
    return np.where(enabled, ordered[..., 0], -1).astype(np.int8)

def front_review_required(previous_defer, retained_gap, top_bits, top_z):
    gap = np.asarray(retained_gap)
    assert np.isfinite(gap).all()
    return np.asarray(previous_defer, bool) | (gap <= 0) | (triple_first(top_bits, top_z) >= 0)

def triple_vote(converged, logical_delta, physical_cost):
    """Return action and representative member without consulting truth.

At least three converged members must agree on all logical observables.
The chosen member is the least physical-cost word in that consensus.
"""
    converged = np.asarray(converged, bool)
    delta = np.asarray(logical_delta, np.uint8)
    cost = np.asarray(physical_cost, float)
    ix = np.flatnonzero(converged)
    if len(ix) < 3 or not np.all(delta[ix] == delta[ix[0]]):
        return ('defer', -1)
    assert np.isfinite(cost[ix]).all()
    member = int(ix[np.argmin(cost[ix])])
    return ('gurobi' if np.any(delta[member]) else 'accept', member)

def replace_local_word(anchor_support, columns, word):
    """Create the full correction, retaining every column outside the window."""
    original = np.asarray(anchor_support, np.int64)
    columns = np.asarray(columns, np.int64)
    word = np.asarray(word, np.uint8)
    assert word.shape == columns.shape and np.all((word == 0) | (word == 1))
    outside = np.setdiff1d(original, columns, assume_unique=True)
    return np.sort(np.concatenate((outside, columns[word.astype(bool)]))).astype(np.int32)



def matching_challenge(h, logical, probability, correction, batch_size=4096):
    import scipy.sparse as sp
    import pymatching
    columns = np.flatnonzero(np.diff(h.tocsc().indptr) <= 2)
    hg, lg = (h[:, columns].tocsc(), logical[:, columns].tocsc())
    weights = np.log((1 - probability) / probability)[columns]
    matcher = pymatching.Matching.from_check_matrix(hg, weights=weights)
    delta = np.zeros((correction.shape[0], logical.shape[0]), np.uint8)
    cost_change = np.zeros(correction.shape[0], np.float64)
    for start in range(0, len(delta), batch_size):
        stop = min(start + batch_size, len(delta))
        anchor = correction[start:stop, columns].tocsr()
        target = five_packet_decoder_common_parity(anchor, hg)
        word = sp.csr_matrix(matcher.decode_batch(target))
        assert np.array_equal(five_packet_decoder_common_parity(word, hg), target)
        delta[start:stop] = five_packet_decoder_common_parity(word, lg) ^ five_packet_decoder_common_parity(anchor, lg)
        cost_change[start:stop] = np.asarray((word - anchor.astype(np.int16)) @ weights).ravel()
    assert cost_change.max(initial=0) < 0.0001
    assert not np.any(delta[:, 18:]), 'Matching proposed a spectator change; escalate full shot'
    return (delta, cost_change)

def augmented_review_routes(route_bits, matching_delta):
    """Union all flipped requested bits, retaining the original OSD anchor."""
    delta = np.asarray(matching_delta, np.uint8)
    assert delta.ndim == 1 and (not np.any(delta[18:]))
    return list(dict.fromkeys(list(map(int, route_bits)) + np.flatnonzero(delta[:18]).tolist()))

def routes_from_front(front, position):
    """Build the five-member route union from the front decision."""
    pos = int(position)
    bits = front['relay_bit'][front['relay_route_position'] == pos].astype(int).tolist()
    if not bits:
        bits = [int(front['best_bit'][pos]), int(front['top_bits'][pos, 0])]
        for rank in (1, 2):
            if front['top_z'][pos, rank] >= 2:
                bits.append(int(front['top_bits'][pos, rank]))
    bits = list(dict.fromkeys(bits))
    if 'matching_delta' in front:
        bits = augmented_review_routes(bits, front['matching_delta'][pos])
    return bits



CONFIG = dict(name='ramped_cold', seed=2026092613, gamma=0.0, alpha=1.0, alpha_const=False, tau=8.0, gamma_center=0.21, gamma_width=0.9)

def run_veto(geometry, correction, posterior, shots, expected_delta, kind, first):
    import cupy as cp
    import scipy.sparse as sp
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init.layered_bp import RelayPhase
    started = time.monotonic()
    cols, h, logical = (geometry['columns'], geometry['h'], geometry['l'])
    anchor = correction[shots][:, cols].tocsr()
    target, anchor_prediction = (five_packet_decoder_common_parity(anchor, h), five_packet_decoder_common_parity(anchor, logical))
    warm = np.broadcast_to(np.asarray(geometry['weights'], np.float32), anchor.shape).copy()
    assert np.all(warm == np.asarray(geometry['weights'], np.float32)[None, :])
    cfg = CONFIG
    phase = RelayPhase(cfg['name'], [(1.0, 0.0)], num_sets=40, leg_max_iter=60, gamma0=cfg['gamma'], gamma0_iters=80, gamma_center=cfg['gamma_center'], gamma_width=cfg['gamma_width'], alpha=cfg['alpha'], alpha_const=cfg['alpha_const'], tau=cfg['tau'], quorum=1)
    seed = cfg['seed'] + 104729 * first + 1000003 * (3 if kind == 2 else kind)
    Decoder = build_regional_relay()
    decoder = Decoder(h, geometry['weights'], obs_matrix=logical, K=16, phase=phase, batch_size=len(shots), num_slots=1, prebuild_bundles=False, dc_pad=int(np.diff(h.indptr).max()), dv_pad=int(np.diff(h.tocsc().indptr).max()), base_seed=seed, rebatch=True)
    decoder.configure_ensemble(shots=len(shots), gammas=[cfg['gamma']], seeds=[seed])
    bundle = decoder._get_bundle(0, len(shots))
    bundle.current_post[...] = cp.asarray(np.ascontiguousarray(warm.T))
    setup = time.monotonic() - started
    tick = time.monotonic()
    result = decoder.run(target, run_phase2=True)
    cp.cuda.Stream.null.synchronize()
    seconds = time.monotonic() - tick
    word, converged = (np.asarray(result['correction'], np.uint8), np.asarray(result['converged'], bool))
    assert not np.any(converged & np.any(five_packet_decoder_common_parity(sp.csr_matrix(word), h) != target, axis=1))
    delta = five_packet_decoder_common_parity(sp.csr_matrix(word), logical) ^ anchor_prediction
    return dict(converged=converged, logical_delta=delta, passed=converged & np.all(delta == expected_delta, axis=1), local_word=word, cost=word @ geometry['weights'].astype(float), setup_seconds=setup, decode_seconds=seconds)


# Sparse checks and candidate supports

def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(value, indent=2) + """
""")
    os.replace(tmp, path)

def load_sparse(path):
    with np.load(path, allow_pickle=False) as z:
        matrices = [sp.csc_matrix((z[p + '_data'], z[p + '_indices'], z[p + '_indptr']), shape=tuple(z[p + '_shape'])).tocsr() for p in ('h', 'l')]
        return (*matrices, np.asarray(z['probabilities']))

def five_packet_decoder_common_parity(errors, matrix):
    return np.asarray((errors @ matrix.T).toarray(), dtype=np.uint8) & 1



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



def all_configs():
    rows = []
    for presentation in ('degree', 'random17', 'random9973'):
        for alpha in (0.55, 0.7, 0.85, 0.97):
            for sigma in (0.0, 0.08, 0.16, 0.28, 0.42):
                rows.append((presentation, alpha, sigma, 60))
    for presentation in ('degree', 'random17', 'random9973'):
        for alpha in (0.65, 0.85, 0.99):
            for sigma in (0.0, 0.18, 0.35):
                rows.append((presentation, alpha, sigma, 160))
    return rows


# Relay acceptance

POLICY = 'exact_xor_reduction_and_lower_llr_than_best_incumbent_class'

REGIONAL_POLICY = POLICY + '_with_regional_class_comparison'

def apply_guard(bank, incumbent, proposed, accepted, *, region_models=None):
    result = accepted.copy()
    changes = np.flatnonzero(accepted & np.any(incumbent != proposed, axis=1))
    gate = FlipGate(bank.h, bank.logical, bank.weights) if len(changes) else None
    records = []
    regions = {}
    regional_veto_ids = []
    for pos in changes:
        row = bank.rows[pos]
        old_word = row.get(incumbent[pos].tobytes())
        new_word = row.get(proposed[pos].tobytes())
        if old_word is None or new_word is None:
            raise ValueError(f'No feasible representative for accepted shot {bank.gid[pos]}')
        decision = gate.compare(old_word['support'], new_word['support'], bank.syndrome[pos], incumbent[pos], proposed[pos])
        decision.update(gid=int(bank.gid[pos]), incumbent_source=old_word['source'], proposal_source=new_word['source'])
        if decision['accept']:
            reduced = np.asarray(decision['reduced_support'], np.int32)
            word = supports_csr([reduced], bank.h.shape[1])
            bank.add_many([pos], word, 'relay_xor_reduced', proposed[pos:pos + 1])
            if region_models is not None:
                for bit in decision['logical_flip_bits']:
                    if bit >= 18:
                        continue
                    if bit not in regions:
                        from decoders.path_graph_single_X_UQ_306_54_18_X_init.readout import ReadoutRegion
                        with np.load(region_models, allow_pickle=False) as saved:
                            columns = saved[f'b{bit}_columns']
                        regions[bit] = ReadoutRegion(bit, columns, bank.h, bank.logical, bank.weights)
                    improved = regions[bit].polish_incumbent(old_word['support'], reduced)
                    if improved is not None:
                        word = supports_csr([improved], bank.h.shape[1])
                        bank.add_many([pos], word, 'regional_incumbent_polish', incumbent[pos:pos + 1])
                        old_word = row[incumbent[pos].tobytes()]
                decision['regional_incumbent_cost'] = old_word['cost']
                if old_word['cost'] <= decision['reduced_cost'] + 1e-09:
                    challenger = row[proposed[pos].tobytes()]
                    for bit in decision['logical_flip_bits']:
                        if bit in regions:
                            improved = regions[bit].polish_incumbent(challenger['support'], old_word['support'])
                            if improved is not None:
                                word = supports_csr([improved], bank.h.shape[1])
                                bank.add_many([pos], word, 'regional_proposal_polish', proposed[pos:pos + 1])
                                challenger = row[proposed[pos].tobytes()]
                    decision['regional_proposal_cost'] = challenger['cost']
                    if old_word['cost'] <= challenger['cost'] + 1e-09:
                        decision['accept'] = False
                        decision['regional_veto'] = True
                        regional_veto_ids.append(int(bank.gid[pos]))
        result[pos] = decision['accept']
        records.append(decision)
    num_deferred = int(np.count_nonzero(accepted & ~result))
    policy = REGIONAL_POLICY if region_models is not None else POLICY
    return (result, dict(policy=policy, candidate_flips=len(changes), deferred_flips=num_deferred, accepted_flips=len(changes) - num_deferred, regional_veto_ids=regional_veto_ids, records=records))



def checked_json(path):
    return json.loads(path.read_text())

def signature(matrix, support):
    return np.asarray(matrix[:, support].sum(axis=1)).ravel().astype(np.int64) & 1

class FlipGate:
    """Use the best bank word in each class and reduce their XOR."""

    def __init__(self, h, logical, weights):
        self.h, self.logical, self.weights = (h, logical, weights)
        self.reducer = ReducedCosetGap(self.h, self.logical, self.weights)

    @classmethod
    def from_graph(cls, graph):
        h, logical, probabilities = load_sparse(graph)
        return cls(h, logical, np.log((1.0 - probabilities) / probabilities))

    def compare(self, incumbent, proposal, syndrome, incumbent_class, proposed_class):
        for support, logical_class in ((incumbent, incumbent_class), (proposal, proposed_class)):
            if support.ndim != 1 or np.any(np.diff(support) <= 0) or np.any(support < 0) or np.any(support >= self.h.shape[1]):
                raise ValueError('Candidate support is invalid')
            if not np.array_equal(signature(self.h, support), syndrome):
                raise ValueError('Candidate does not match the detector syndrome')
            if not np.array_equal(signature(self.logical, support), logical_class):
                raise ValueError('Candidate does not match its logical class')
        incumbent_cost = float(self.weights[incumbent].sum())
        proposal_cost = float(self.weights[proposal].sum())
        reduction = self.reducer.reduce(incumbent, proposal)
        record = {'incumbent_cost': incumbent_cost, 'proposal_cost': proposal_cost, 'logical_flip_bits': np.flatnonzero(incumbent_class ^ proposed_class).tolist(), 'exact': reduction['exact'], 'enumeration_states': reduction['enumeration_states'], 'accept': False}
        if not reduction['exact']:
            return dict(record, reason=reduction['reason'])
        candidate = np.setxor1d(incumbent, reduction['support'], assume_unique=True)
        if not np.array_equal(signature(self.h, candidate), syndrome):
            raise ValueError('Reduced candidate does not match the detector syndrome')
        if not np.array_equal(signature(self.logical, candidate), proposed_class):
            raise ValueError('Reduced candidate does not match the proposed logical class')
        reduced_cost = float(self.weights[candidate].sum())
        delta = reduced_cost - incumbent_cost
        return dict(record, accept=bool(delta < -1e-09), reduced_delta=delta, reduced_cost=reduced_cost, flip_weight=reduction['flip_weight'], reduced_support=candidate.tolist())



THRESHOLD = 2.0

MIN_LENGTH = 4

BLOCK_REVIEW_SCHEMA = 1

FIRST_SEEDS = tuple((20260919 + 10000019 * j for j in range(5)))

FIRST_GAMMAS = (0.0, 0.025, 0.075, 0.1, 0.15)

FIFTY_SEEDS = (20260919, 20268838, 20276757, 20284676, 20292595)

FIFTY_GAMMAS = (0.0, 0.025, 0.05, 0.075, 0.1, 0.15, 0.25, 0.4, 0.65, 0.9)

def scopes(surgery_z):
    z = np.asarray(surgery_z, float)
    assert z.ndim == 2 and z.shape[1] == 18 and np.isfinite(z).all()
    rows = []
    for shot, high in enumerate(z >= THRESHOLD):
        first = 0
        while first < 18:
            if not high[first]:
                first += 1
                continue
            stop = first + 1
            while stop < 18 and high[stop]:
                stop += 1
            if stop - first >= MIN_LENGTH:
                rows.append((shot, first, stop - 1))
            first = stop
    return np.asarray(rows, np.int64).reshape(-1, 3)

def pack_blocks(rows, positions):
    rows = np.asarray(rows, np.int64).reshape(-1, 3)
    positions = np.asarray(positions, np.int64)
    assert len(set(positions.tolist())) == len(positions)
    remap = {int(s): j for j, s in enumerate(positions)}
    kept = np.asarray([(remap[int(s)], int(f), int(l)) for s, f, l in rows if int(s) in remap], np.int64).reshape(-1, 3)
    return dict(review_block_schema=np.asarray([BLOCK_REVIEW_SCHEMA], np.int16), review_block_shot=kept[:, 0], review_block_first=kept[:, 1].astype(np.int8), review_block_last=kept[:, 2].astype(np.int8), review_block_threshold=np.asarray([THRESHOLD]), review_block_min_length=np.asarray([MIN_LENGTH], np.int8))

def unpack_blocks(saved, count):
    if 'review_block_schema' not in saved:
        raise ValueError('Missing block routes for the long-block review')
    assert int(saved['review_block_schema'][0]) == BLOCK_REVIEW_SCHEMA
    assert float(saved['review_block_threshold'][0]) == THRESHOLD
    assert int(saved['review_block_min_length'][0]) == MIN_LENGTH
    rows = np.column_stack([saved['review_block_' + key] for key in ('shot', 'first', 'last')]).astype(np.int64)
    assert len(set(map(tuple, rows))) == len(rows)
    for s, f, l in rows:
        assert 0 <= s < count and 0 <= f <= l < 18 and (l - f + 1 >= MIN_LENGTH)
    return rows

def consensus(converged, prediction, seeds, minimum=3):
    valid = np.flatnonzero(converged)
    if len(valid) < minimum or len(set(np.asarray(seeds)[valid].tolist())) < minimum:
        return (False, None)
    values = np.asarray(prediction, np.uint8)[valid]
    if not np.all(values == values[0]):
        return (False, None)
    return (True, values[0].copy())

def agreement_gate(local_accept, local_prediction, block_rows, block_pass, block_prediction, observable_scope):
    """Compare all observables the block can change, including spectators.

    Disjoint local flips outside a block's physical observable scope are not
    disagreements. The complete local decision is never replaced by this gate.
    """
    accepted = np.asarray(local_accept, bool).copy()
    disagreement = np.zeros(len(accepted), bool)
    for unit, (shot, _, _) in enumerate(block_rows):
        if not block_pass[unit]:
            accepted[shot] = False
            continue
        scope = observable_scope[unit]
        if np.any(local_prediction[shot, scope] != block_prediction[unit, scope]):
            disagreement[shot] = True
            accepted[shot] = False
    return (accepted, disagreement)

def geometry(h, logical, weights, detector, first, last):
    measurement_surgery = np.full(408 + 18 * 546 + 714, -1, np.int16)
    for bit in range(18):
        measurement_surgery[408 + bit * 546:408 + (bit + 1) * 546] = bit
    window = set(range(max(0, first - 1), min(18, last + 2)))
    in_phase = np.zeros(h.shape[0], bool)
    for row in range(h.shape[0]):
        lo, hi = detector['parity_indptr'][row:row + 2]
        touched = measurement_surgery[detector['parity_measurement_ids'][lo:hi]]
        in_phase[row] = bool(set(map(int, touched[touched >= 0])) & window) or (0 in window and str(detector['role'][row]) == 'native_initial') or (17 in window and str(detector['role'][row]) == 'native_terminal')
    columns = np.flatnonzero((np.asarray(h.T @ (~in_phase).astype(np.int32)).ravel() == 0) & (np.diff(h.tocsc().indptr) > 0))
    lh, ll = (h[in_phase][:, columns].tocsr(), logical[:, columns].tocsr())
    return dict(columns=columns, h=lh, l=ll, weights=np.asarray(weights[columns], np.float32), window=sorted(window), observable_scope=np.asarray(ll.getnnz(axis=1)).ravel() > 0, rows=np.flatnonzero(in_phase))

def decode_group(geom, anchor, posterior, first, last, stage):
    """Same Relay family as local reviewers; no requested-only validity filter."""
    import gc
    import cupy as cp
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init.layered_bp import RelayPhase
    assert stage in (1, 2)
    columns, h, logical, weights = (geom[k] for k in ('columns', 'h', 'l', 'weights'))
    local_anchor = anchor[:, columns].toarray().astype(np.uint8)
    syndrome = matrix_parity(sp.csr_matrix(local_anchor), h)
    anchor_pred = matrix_parity(sp.csr_matrix(local_anchor), logical)
    members = list(zip(FIRST_SEEDS, FIRST_GAMMAS)) if stage == 1 else [(s, g) for s in FIFTY_SEEDS for g in FIFTY_GAMMAS]
    seed_offset = 104729 * first + 1000003 * (last - first + 1)
    seeds = [s + seed_offset for s, _ in members]
    gammas = [g for _, g in members]
    warm = np.broadcast_to(weights, local_anchor.shape).copy() if stage == 1 else np.abs(posterior[:, columns]) * (1 - 2 * local_anchor.astype(np.float32))
    Decoder = build_regional_relay()

    def attempt(member_seeds, member_gammas, marginal, ramped=False):
        tick = time.monotonic()
        phase = RelayPhase('long_block', [(1.0, 0.0)], num_sets=40, leg_max_iter=60, gamma0=0.1, gamma0_iters=80, gamma_center=0.21, gamma_width=0.9, alpha=1.0, alpha_const=not ramped, tau=8.0 if ramped else 5.0, quorum=1)
        n = len(anchor.indptr) - 1
        m = len(member_seeds)
        decoder = Decoder(h, weights, obs_matrix=logical, K=16, phase=phase, batch_size=m * n, num_slots=1, prebuild_bundles=False, dc_pad=int(np.diff(h.indptr).max()), dv_pad=int(np.diff(h.tocsc().indptr).max()), base_seed=member_seeds[0], rebatch=True)
        decoder.configure_ensemble(shots=n, gammas=member_gammas, seeds=member_seeds, seed_extra=0)
        bundle = decoder._get_bundle(0, m * n)
        bundle.current_post[...] = cp.asarray(np.ascontiguousarray(np.tile(marginal, (m, 1)).T))
        setup = time.monotonic() - tick
        tick = time.monotonic()
        result = decoder.run(np.tile(syndrome, (m, 1)), run_phase2=True)
        cp.cuda.Stream.null.synchronize()
        seconds = time.monotonic() - tick
        words = np.asarray(result['correction'], np.uint8).reshape(m, n, -1)
        conv = np.asarray(result['converged'], bool).reshape(m, n)
        prediction = np.asarray([matrix_parity(sp.csr_matrix(word), logical) for word in words])
        for member in range(m):
            assert not np.any(conv[member] & np.any(matrix_parity(sp.csr_matrix(words[member]), h) != syndrome, axis=1))
        del decoder, bundle, result
        gc.collect()
        cp.get_default_memory_pool().free_all_blocks()
        return (words, conv, prediction, setup, seconds)
    words, conv, pred, setup, seconds = attempt(seeds, gammas, warm)
    if stage == 1:
        ramp = attempt([CONFIG['seed'] + seed_offset], [0.0], warm, ramped=True)
        words = np.concatenate((words, ramp[0]))
        conv = np.concatenate((conv, ramp[1]))
        pred = np.concatenate((pred, ramp[2]))
        seeds.append(CONFIG['seed'] + seed_offset)
        gammas.append(0.0)
        setup += ramp[3]
        seconds += ramp[4]
    return dict(words=words, converged=conv, delta=pred ^ anchor_pred[None, :, :], member_seed=np.asarray(seeds, np.int64), member_gamma=np.asarray(gammas), setup_seconds=setup, decode_seconds=seconds)

def run_blocks(h, logical, probability, detector, correction, posterior, anchor_prediction, local_prediction, local_accept, bank, rows, stage, output, commit=None):
    """Review the selected scopes and retain both branches for the gate."""
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    rows = np.asarray(rows, np.int64).reshape(-1, 3)
    count, nobs = (len(local_accept), logical.shape[0])
    weights = np.log((1 - probability) / probability)
    passed = np.zeros(len(rows), bool)
    choices = np.zeros((len(rows), nobs), np.uint8)
    masks = np.zeros((len(rows), nobs), bool)
    source_sha = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    for first, last in sorted(set(map(tuple, rows[:, 1:]))):
        units = np.flatnonzero((rows[:, 1] == first) & (rows[:, 2] == last))
        shots = rows[units, 0]
        geom = geometry(h, logical, weights, detector, int(first), int(last))
        anchor = correction[shots].tocsr()
        digest = hashlib.sha256(source_sha.encode())
        for a in (h.data, h.indices, h.indptr, logical.data, logical.indices, logical.indptr, weights, geom['columns'], shots, anchor.indices, anchor.indptr, posterior[shots], anchor_prediction[shots]):
            digest.update(np.ascontiguousarray(a).tobytes())
        fingerprint = digest.hexdigest()
        path = output / f'stage{stage}_first{first}_last{last}.npz'
        if path.exists():
            with np.load(path, allow_pickle=False) as saved:
                assert str(saved['fingerprint']) == fingerprint
                decoded = {k: saved[k].copy() for k in saved.files if k != 'fingerprint'}
        else:
            decoded = decode_group(geom, anchor, posterior[shots], int(first), int(last), stage)
            np.savez_compressed(path, fingerprint=np.asarray(fingerprint), **decoded)
            if commit:
                commit()
        pred = anchor_prediction[shots][None, :, :] ^ decoded['delta']
        for member in range(len(decoded['member_seed'])):
            valid = np.flatnonzero(decoded['converged'][member])
            parts = [np.union1d(np.setdiff1d(anchor[j].indices, geom['columns']), geom['columns'][decoded['words'][member, j].astype(bool)]).astype(np.int32) for j in valid]
            bank.add_many(shots[valid], supports_csr(parts, h.shape[1]), f'block/stage{stage}/f{first}/l{last}/m{member}', pred[member, valid], core=True)
        for j, unit in enumerate(units):
            conv = decoded['converged'][:, j]
            ordinary = slice(None, -1) if stage == 1 else slice(None)
            ok, choice = consensus(conv[ordinary], pred[ordinary, j], decoded['member_seed'][ordinary])
            if stage == 1 and ok:
                ok = bool(conv[-1] and np.array_equal(pred[-1, j], choice))
            passed[unit] = ok
            if ok:
                choices[unit] = choice
            masks[unit] = geom['observable_scope']
    accepted, _ = agreement_gate(local_accept, local_prediction, rows, passed, choices, masks)
    return accepted


# Gurobi helpers

def _parity(matrix, vector):
    import numpy as np
    return np.asarray(matrix @ vector.astype(np.int64)).ravel().astype(np.uint8) & 1

def _status_name(status: int) -> str:
    from gurobipy import GRB
    names = {GRB.OPTIMAL: 'OPTIMAL', GRB.TIME_LIMIT: 'TIME_LIMIT', GRB.INFEASIBLE: 'INFEASIBLE', GRB.INF_OR_UNBD: 'INF_OR_UNBD', GRB.INTERRUPTED: 'INTERRUPTED', GRB.USER_OBJ_LIMIT: 'USER_OBJ_LIMIT'}
    return names.get(int(status), str(int(status)))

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


# Osd1 workers

WORDS = None

POST = None

RESIDUAL = None

def osd1_workers_initialize(words_path, posterior_buffer, residual_buffer, shape, ready):
    global WORDS, POST, RESIDUAL
    with open(words_path, 'rb') as handle:
        WORDS = pickle.load(handle)
    count, ncol, ncheck = map(int, shape)
    POST = np.frombuffer(posterior_buffer, dtype=np.float32).reshape(count, ncol)
    RESIDUAL = np.frombuffer(residual_buffer, dtype=np.uint8).reshape(count, ncheck)
    ready.put(os.getpid())

def complete(index):
    i = int(index)
    posterior = POST[i]
    initial = np.flatnonzero(posterior < 0).astype(np.int32)
    started = time.monotonic()
    cpu_started = time.process_time()
    repair, stats = repair_order1(WORDS, RESIDUAL[i], np.abs(posterior))
    wall_seconds = time.monotonic() - started
    cpu_seconds = time.process_time() - cpu_started
    repair = repair.astype(np.int32, copy=False)
    correction = np.setxor1d(initial, repair, assume_unique=True).astype(np.int32, copy=False)
    return dict(index=i, pid=os.getpid(), wall_seconds=wall_seconds, cpu_seconds=cpu_seconds, initial=initial, repair=repair, correction=correction, stats=stats)



def prepare(out, h, logical, p, syndrome, correction, deferred, global_lo, global_ids):
    import numpy as np
    import scipy.sparse as sp
    import cupy as cp
    from decoders.path_graph_single_X_UQ_306_54_18_X_init.readout import challenge as readout_challenge
    out = Path(out)

    def load(path):
        with np.load(path, allow_pickle=False) as saved:
            return dict(saved)
    front = load(out / 'decisions.npz')
    baseline_keep = front['final_defer'] | (front['retained_gap'] <= 0) | front['joint_triple_mask'].any(axis=1) | front['matching_delta'].any(axis=1)
    extra = challenge(h, logical, p, correction)
    hyper = extra['route_delta']
    with np.load(str(model_root / 'routing.npz')) as routing:
        z = (np.asarray(correction @ routing['bin_weights']) - front['routing_mean']) / front['routing_sd']
    assert np.allclose(np.take_along_axis(z, front['top_bits'], axis=1), front['top_z'], atol=1e-07, rtol=0)
    blocks = scopes(z)
    keep = baseline_keep | hyper.any(axis=1)
    keep[blocks[:, 0]] = True
    weights = np.log((1 - p) / p)
    relay_reviewed = np.zeros((len(global_ids), 18), bool)
    relay_reviewed[front['relay_route_position'], front['relay_bit']] = True
    readout_challengers, _ = readout_challenge(h, logical, weights, correction, np.flatnonzero(~keep), relay_reviewed, str(model_root / 'regions.npz'), front_gap=front['retained_gap'])
    readout_positions = np.asarray(sorted(readout_challengers), np.int64)
    keep[readout_positions] = True
    positions = np.flatnonzero(keep)
    assert np.array_equal(front['global_shot'], global_ids)
    selected_syndrome = syndrome[deferred[positions]]
    ncheck, ncol = h.shape
    with np.load(work_root.get()/'retained/review_input.npz',allow_pickle=False) as captured:
        posterior = captured['posterior'][positions]
        residual = captured['residual'][positions]
    chosen = correction[positions].tocsr()
    assert np.array_equal(five_packet_decoder_common_parity(chosen, h), selected_syndrome)
    assert np.array_equal(five_packet_decoder_common_parity(chosen, logical), front['incumbent_prediction'][positions])
    assert np.array_equal(five_packet_decoder_common_parity(sp.csr_matrix((posterior < 0).astype(np.uint8)), h) ^ selected_syndrome, residual)
    data = dict(global_shot=front['global_shot'][positions], posterior=posterior, residual=residual, syndrome=selected_syndrome, osd_prediction=front['incumbent_prediction'][positions], correction_indices=chosen.indices, correction_indptr=chosen.indptr, correction_shape=np.asarray(chosen.shape))
    bank = CandidateBank(h, logical, weights, selected_syndrome, data['global_shot'])
    bank.add_many(np.arange(len(positions)), chosen, 'osd0', data['osd_prediction'])
    lookup = {int(pos): i for i, pos in enumerate(positions)}
    selected_extra = [j for j, s in enumerate(extra['candidate_shot']) if int(s) in lookup]
    bank.add_many([lookup[int(extra['candidate_shot'][j])] for j in selected_extra], extra['candidates'][selected_extra], 'bounded_hyper_matching', core=False)
    candidates = load(out / 'relay_physical_flip_candidates.npz')
    gids = {int(g): i for i, g in enumerate(data['global_shot'])}
    selected_candidates = [j for j, g in enumerate(candidates['global_shot']) if int(g) in gids]
    ptr, ix = (candidates['correction_indptr'], candidates['correction_indices'])
    bank.add_many([gids[int(candidates['global_shot'][j])] for j in selected_candidates], supports_csr([ix[ptr[j]:ptr[j + 1]] for j in selected_candidates], ncol), 'front_relay')
    independent = load(out / 'independent_challenge_candidates.npz')
    selected_independent = [j for j, g in enumerate(independent['global_shot']) if int(g) in gids]
    ptr, ix = (independent['correction_indptr'], independent['correction_indices'])
    bank.add_many([gids[int(independent['global_shot'][j])] for j in selected_independent], supports_csr([ix[ptr[j]:ptr[j + 1]] for j in selected_independent], ncol), 'independent_challenge')
    bank.add_many([lookup[i] for i in readout_positions], supports_csr([readout_challengers[i]['support'] for i in readout_positions], ncol), 'readout_challenge')
    units, unit_baseline, routes = ([], [], [])
    for j, i in enumerate(positions):
        baseline_routes = routes_from_front(front, int(i))
        old = review_units(baseline_routes, front['top_bits'][i], front['top_z'][i], triple_mask=front['joint_triple_mask'][i]) if baseline_keep[i] else []
        bits = list(dict.fromkeys(baseline_routes + np.flatnonzero(hyper[i, :18]).tolist()))
        if i in readout_challengers:
            bits = list(dict.fromkeys(bits + [readout_challengers[i]['bit']]))
        proposed = review_units(bits, front['top_bits'][i], front['top_z'][i], triple_mask=front['joint_triple_mask'][i])
        for k, f in old + [u for u in proposed if u not in old]:
            units.append((j, k, f))
            unit_baseline.append((k, f) in old)
        routes.append(bits)
        if not baseline_keep[i]:
            bank.protect(j, chosen[j].indices, data['osd_prediction'][j], data['osd_prediction'][j], 0)
    units = np.asarray(units, int).reshape(-1, 3)
    data.update(current_prediction=data['osd_prediction'].copy(), top_bits=front['top_bits'][positions], top_z=front['top_z'][positions], joint_triple_mask=front['joint_triple_mask'][positions], matching_delta=front['matching_delta'][positions], bounded_matching_delta=hyper[positions], review_force_gurobi=hyper[positions, 18:].any(axis=1) | np.isin(positions, readout_positions), route_indptr=np.cumsum([0] + [len(r) for r in routes]), route_indices=np.asarray([b for r in routes for b in r], np.int8), **pack_units(units[:, 0], units[:, 1], units[:, 2], np.arange(len(positions)), unit_baseline), **pack_blocks(blocks, positions), **bank.pack())
    handoff = out / 'review_input'
    handoff.mkdir(exist_ok=True)
    np.savez_compressed(handoff / 'tail_review.npz', **data)
    return positions



KERNEL_SOURCE = """
extern "C" __global__ void memory_bias_init_batched_gamma(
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
    float g = gamma[off];
    prior_out[off] = (1.0f - g) * prior_in[off]
                   + g * memory_marginal[off];
}
"""

def build_regional_relay():
    import cupy as cp
    import numpy as np
    from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init import layered_bp as vendor
    original_bundle = textwrap.dedent(inspect.getsource(vendor.LayeredRelayBP._build_bundle))
    bundle_source = original_bundle
    anchor = """    m, n, E = self.m, self.n, self.E
"""
    assert bundle_source.count(anchor) == 1
    bundle_source = bundle_source.replace(anchor, anchor + """    memory_bias_kernel = _batched_memory_bias_kernel
""", 1)
    anchor = """        c2v_d.fill(0)
"""
    assert bundle_source.count(anchor) == 1
    bundle_source = bundle_source.replace(anchor, anchor + """        posterior_d[...] = prior_in_d
""", 1)
    anchor = """            self._mem_init(
"""
    assert bundle_source.count(anchor) == 1
    bundle_source = bundle_source.replace(anchor, """            memory_bias_kernel(
""", 1)
    anchor = """        m_prev_d[...] = prior_in_d          # M(0) = channel prior
"""
    assert bundle_source.count(anchor) == 1
    bundle_source = bundle_source.replace(anchor, """        m_prev_d[...] = current_post_d       # external M(0) warm marginal
""", 1)
    anchor = """    gamma_d = cp.zeros((n,), dtype=cp.float32)
"""
    assert bundle_source.count(anchor) == 1
    bundle_source = bundle_source.replace(anchor, """    gamma_d = cp.zeros((n, B), dtype=cp.float32)
""", 1)
    original_chunk = textwrap.dedent(inspect.getsource(vendor.LayeredRelayBP._run_chunk_legs))
    chunk_source = original_chunk
    anchor = """    bundle.gamma[...] = cp.full(n_var, np.float32(phase.gamma0))
"""
    assert chunk_source.count(anchor) == 1
    chunk_source = chunk_source.replace(anchor, """    bundle.gamma[...] = self._ensemble_ordered_gamma(
        np.arange(chunk_start, chunk_start + cs, dtype=np.int32)
    )
""", 1)
    anchor = """    gamma_sched = self._sample_gamma_sched(prior_idx, phase.n_runs, chunk_start)
"""
    assert chunk_source.count(anchor) == 1
    chunk_source = chunk_source.replace(anchor, """    gamma_sched = self._sample_ensemble_gamma_sched(
        prior_idx, phase.n_runs, chunk_start
    )
""", 1)
    anchor = """        bundle.gamma[...] = gamma_sched[leg]
"""
    assert chunk_source.count(anchor) == 1
    chunk_source = chunk_source.replace(anchor, """        bundle.gamma[...] = gamma_sched[leg][:, cp.asarray(
            self._ensemble_member_index(live_to_prior), dtype=cp.int32
        )]
""", 1)
    kernel = cp.RawKernel(KERNEL_SOURCE, 'memory_bias_init_batched_gamma')
    kernel.compile()
    namespace = dict(vars(vendor), _batched_memory_bias_kernel=kernel)
    exec(compile(bundle_source, '<batched ensemble Relay bundle>', 'exec'), namespace)
    exec(compile(chunk_source, '<batched ensemble Relay chunk>', 'exec'), namespace)

    def configure_ensemble(self, *, shots, gammas, seeds, seed_extra=0):
        gammas = np.asarray(gammas, dtype=np.float32)
        seeds = np.asarray(seeds, dtype=np.int64)
        if gammas.ndim != 1 or seeds.shape != gammas.shape or (not len(gammas)):
            raise ValueError('gammas and seeds must be nonempty equal-length vectors')
        self._ensemble_shots = int(shots)
        self._ensemble_gammas = gammas
        self._ensemble_seeds = seeds
        self._ensemble_seed_extra = int(seed_extra)

    def _ensemble_member_index(self, positions):
        member = np.asarray(positions, dtype=np.int64) // self._ensemble_shots
        if np.any(member < 0) or np.any(member >= len(self._ensemble_gammas)):
            raise ValueError('ensemble column lies outside configured member blocks')
        return member.astype(np.int32, copy=False)

    def _ensemble_ordered_gamma(self, positions):
        member = self._ensemble_member_index(positions)
        column_gamma = cp.asarray(self._ensemble_gammas[member])
        return cp.broadcast_to(column_gamma[None, :], (self.n, len(member)))

    def _sample_ensemble_gamma_sched(self, prior_idx, n_runs, chunk_start):
        member_count = len(self._ensemble_gammas)
        schedule = cp.empty((n_runs, self.n, member_count), dtype=cp.float32)
        schedule[0].fill(np.float32(0.0))
        for leg in range(1, n_runs):
            for member, seed0 in enumerate(self._ensemble_seeds):
                seed = int(seed0) + int(prior_idx) * 100003 + int(leg) * 7919 + int(self._ensemble_seed_extra) * 2654435761 & 4294967295
                values = np.random.default_rng(seed).uniform(self._gamma_lo, self._gamma_hi, size=self.n).astype(np.float32)
                schedule[leg, :, member] = cp.asarray(values)
        return schedule
    cls = type('PacketT2RelayOSDWarmBatchedEnsemble', (vendor.LayeredRelayBP,), {'_build_bundle': namespace['_build_bundle'], '_run_chunk_legs': namespace['_run_chunk_legs'], 'configure_ensemble': configure_ensemble, '_ensemble_member_index': _ensemble_member_index, '_ensemble_ordered_gamma': _ensemble_ordered_gamma, '_sample_ensemble_gamma_sched': _sample_ensemble_gamma_sched})
    return cls


# Pair

CAP_SECONDS = 150.0

THREADS = 8

MEMORY_MIB = 4096

ALWAYS_SPLIT_CUTOFF = 1e+300

ROUTING_POLICY = 'isolated_top_two_after_xor_reduction'

def write_json(path, value):

    def encode(x):
        if hasattr(x, 'tolist'):
            return x.tolist()
        raise TypeError(type(x).__name__)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, default=encode, indent=2) + """
""")
    temporary.replace(path)

def fingerprints(input_root, reuse_bank_root):
    return dict(input_sha256=file_sha256(Path(work_root.get()) / input_root / 'tail_review.npz'), source_sha256=file_sha256(__file__), graph_sha256=file_sha256(str(model_root / 'graph.npz')), routing_policy=ROUTING_POLICY, cap_seconds=CAP_SECONDS, threads=THREADS, memory_mib=MEMORY_MIB, reuse_bank_root=reuse_bank_root)

def prepare_shot(row, input_root, output_root, reuse_bank_root=None):
    import numpy as np
    gid, position = (int(row['global_shot']), int(row['position']))
    output = Path(work_root.get()) / output_root / 'shots'
    output.mkdir(parents=True, exist_ok=True)
    path = output / f'gid_{gid}_plan.json'
    fp = fingerprints(input_root, reuse_bank_root)
    if reuse_bank_root:
        prior = Path(work_root.get()) / reuse_bank_root / 'shots'
        fp['reused_bank_sha256'] = file_sha256(prior / f'gid_{gid}_candidate_bank.npz')
        fp['reused_solver_sha256'] = file_sha256(prior / f'gid_{gid}.json')
    if path.exists():
        plan = json.loads(path.read_text())
        assert plan['fingerprints'] == fp, 'Stale plan: use a new output root'
        assert file_sha256(output / f'gid_{gid}_inputs.npz') == plan['prepared_inputs_sha256']
        return plan
    tick = time.monotonic()
    h, logical, p = load_sparse(str(model_root / 'graph.npz'))
    weights = np.log((1 - p) / p)
    with np.load(Path(work_root.get()) / input_root / 'tail_review.npz', allow_pickle=False) as z:
        assert int(z['global_shot'][position]) == gid
        posterior = z['posterior'][position].astype(np.float64)
        syndrome = z['syndrome'][position].astype(np.uint8)
        if not reuse_bank_root:
            residual = z['residual'][position].astype(np.uint8)
            expected = z['osd_prediction'][position].astype(np.uint8)
            handoff = {k: z[k].copy() for k in z.files if k.startswith('bank_')}
    bank = CandidateBank(h, logical, weights, syndrome[None, :], [gid])
    if reuse_bank_root:
        old = json.loads((prior / f'gid_{gid}.json').read_text())
        with np.load(prior / f'gid_{gid}_candidate_bank.npz', allow_pickle=False) as z:
            bank.load(z)
        records = [bank.rows[0][np.asarray(r['prediction'], np.uint8).tobytes()] for r in old['starts']]
        for r, s in zip(records, old['starts']):
            assert abs(r['cost'] - s['physical_cost']) < 1e-07
    else:
        best, second, _ = repair_order1_top2(column_words(h), column_words(logical), residual, np.abs(posterior))
        hard = (posterior < 0).astype(np.uint8)
        c0, c1 = (hard.copy(), hard.copy())
        c0[best] ^= 1
        c1[second] ^= 1
        p0, p1 = (_parity(logical, c0), _parity(logical, c1))
        assert np.array_equal(p0, expected) and (not np.array_equal(p0, p1))
        bank.load(handoff)
        bank.add_many([0, 0], supports_csr([np.flatnonzero(c0), np.flatnonzero(c1)], h.shape[1]), ['osd1_best', 'osd1_second'], np.asarray([p0, p1]))
        before = list(bank.rows[0].values())
        for core in (True, False):
            group = [r for r in before if (r['prediction'].tobytes() in bank.core_classes[0]) == core]
            if group:
                bank.polish_and_add(np.zeros(len(group), int), supports_csr([r['support'] for r in group], h.shape[1]), 'handoff', core=core)
        original = bank.select(0, [p0, p1], core_only=not bool(bank.protected[0]))
        bank.recombine(0, np.flatnonzero(c0))
        records = bank.select(0, [r['prediction'] for r in original])
        np.savez_compressed(output / f'gid_{gid}_candidate_bank.npz', **bank.pack(), osd1_best_support=np.flatnonzero(c0), osd1_second_support=np.flatnonzero(c1))
    routing = ReducedCosetGap(h, logical, weights).plan(records, list(bank.rows[0].values()), ALWAYS_SPLIT_CUTOFF)
    if routing['mode'] != 'isolated_pair':
        raise RuntimeError('The tail bank does not contain two distinct logical-class starts')
    routing.update(reason='always_isolated_top_two', policy=ROUTING_POLICY)
    retained = list(records)
    for record in retained + [r for job in routing['jobs'] for r in job['records']]:
        word = np.zeros(h.shape[1], np.uint8)
        word[record['support']] = 1
        assert np.array_equal(_parity(h, word), syndrome)
        assert np.array_equal(_parity(logical, word), record['prediction'])
        assert abs(float(weights @ word) - record['cost']) < 1e-07
    order = np.argsort(np.abs(posterior), kind='stable')
    priorities = np.ones(h.shape[1], np.int32)
    priorities[order] = np.maximum(2, 100 - 98 * np.arange(h.shape[1]) // max(1, h.shape[1] - 1))
    inputs = output / f'gid_{gid}_inputs.npz'
    np.savez_compressed(inputs, syndrome=syndrome, priorities=priorities)
    plan = dict(global_shot=gid, position=position, fingerprints=fp, prepared_inputs_sha256=file_sha256(inputs), routing=routing, retained=retained, prepare_seconds=time.monotonic() - tick, logical_class_constraints=False, physical_objective=True)
    write_json(path, plan)
    return json.loads(path.read_text())

def solve_branch(gid, output_root, name, expected_plan_sha256):
    import numpy as np
    import gurobipy as gp
    from gurobipy import GRB
    folder = Path(work_root.get()) / output_root / 'shots'
    plan_path = folder / f'gid_{gid}_plan.json'
    assert file_sha256(plan_path) == expected_plan_sha256
    plan = json.loads(plan_path.read_text())
    assert file_sha256(__file__) == plan['fingerprints']['source_sha256']
    path = folder / f'gid_{gid}_{name}.json'
    if path.exists():
        result = json.loads(path.read_text())
        assert result['plan_sha256'] == expected_plan_sha256
        return result
    job = next((j for j in plan['routing']['jobs'] if j['name'] == name))
    records = job['records']
    if plan['routing']['mode'] == 'isolated_pair':
        assert len(records) == 1
    h, logical, p = load_sparse(str(model_root / 'graph.npz'))
    assert file_sha256(str(model_root / 'graph.npz')) == plan['fingerprints']['graph_sha256']
    weights = np.log((1 - p) / p)
    input_path = folder / f'gid_{gid}_inputs.npz'
    assert file_sha256(input_path) == plan['prepared_inputs_sha256']
    with np.load(input_path) as z:
        syndrome, priorities = (z['syndrome'], z['priorities'])
    for r in records:
        r['support'] = np.asarray(r['support'], np.int64)
        r['prediction'] = np.asarray(r['prediction'], np.uint8)
    best_start = min(records, key=lambda r: r['cost'])
    hint = np.zeros(h.shape[1], np.uint8)
    hint[best_start['support']] = 1
    configure_license()
    env = _new_environment()
    model = gp.Model(f'always_pair_{gid}_{name}', env=env)
    _configure_model(model, threads=THREADS, time_limit_s=CAP_SECONDS, seed=20260920 + int(gid) % 1000000)
    bits, pv = _add_exact_parity_model(model, h, syndrome, 'correction')
    model.setObjective(weights @ bits, GRB.MINIMIZE)
    attach_complete_starts(model, bits, pv, h, syndrome, records)
    bits.VarHintVal = hint.astype(float)
    bits.VarHintPri = priorities
    bits.setAttr(GRB.Attr.BranchPriority, priorities)
    start_rows = [dict(name=r['source'], physical_cost=r['cost'], correction_weight=len(r['support']), prediction=r['prediction']) for r in records]
    trace = []
    started = time.monotonic()
    started_utc = time.time()
    partial = folder / f'gid_{gid}_{name}_incumbent.json'

    def callback(m, where):
        if where == GRB.Callback.MIPSOL:
            objective = float(m.cbGet(GRB.Callback.MIPSOL_OBJ))
            if not trace or objective < trace[-1]['physical_cost'] - 1e-08:
                word = np.rint(np.asarray(m.cbGetSolution(bits))).astype(np.uint8)
                assert np.array_equal(_parity(h, word), syndrome)
                trace.append(dict(seconds=time.monotonic() - started, physical_cost=float(weights @ word), prediction=_parity(logical, word).tolist()))
                write_json(partial, dict(plan_sha256=expected_plan_sha256, complete=False, correction_support=np.flatnonzero(word), prediction=_parity(logical, word), optimized_cost=float(weights @ word), trace=trace))
    try:
        model.optimize(callback)
        correction = hint.copy()
        chosen = 'start'
        if model.SolCount:
            candidate = np.rint(np.asarray(bits.X)).astype(np.uint8)
            assert np.array_equal(_parity(h, candidate), syndrome)
            if float(weights @ candidate) < float(weights @ correction):
                correction = candidate
                chosen = 'gurobi'
        assert np.array_equal(_parity(h, correction), syndrome)
        result = dict(global_shot=int(gid), branch=name, plan_sha256=expected_plan_sha256, status=_status_name(model.Status), starts=start_rows, chosen=chosen, optimized_cost=float(weights @ correction), correction_support=np.flatnonzero(correction), prediction=_parity(logical, correction), correction_weight=int(correction.sum()), solve_seconds=time.monotonic() - started, started_unix_seconds=started_utc, finished_unix_seconds=time.time(), best_bound=float(model.ObjBound), mip_gap=float(model.MIPGap) if model.SolCount else None, cap_seconds=CAP_SECONDS, threads=THREADS, has_solution=True, trace=trace, logical_class_constraints=False)
        write_json(path, result)
        return json.loads(path.read_text())
    finally:
        model.dispose()
        env.dispose()

def solve_shot(row, input_root, output_root, reuse_bank_root=None):
    """Light controller: dispatch both branches before waiting for either."""
    gid = int(row['global_shot'])
    prepare_shot(row, input_root, output_root, reuse_bank_root)
    folder = Path(work_root.get()) / output_root / 'shots'
    plan_path = folder / f'gid_{gid}_plan.json'
    plan = json.loads(plan_path.read_text())
    plan_hash = file_sha256(plan_path)
    path = folder / f'gid_{gid}.json'
    if path.exists():
        result = json.loads(path.read_text())
        assert result['plan_sha256'] == plan_hash
        return result
    results = [solve_branch(gid, output_root, item['name'], plan_hash) for item in plan['routing']['jobs']]
    results.sort(key=lambda r: r['branch'])
    candidates = [dict(source=r['source'], cost=r['cost'], support=r['support'], prediction=r['prediction']) for r in plan['retained']]
    candidates += [dict(source='gurobi/' + r['branch'], cost=r['optimized_cost'], support=r['correction_support'], prediction=r['prediction']) for r in results]
    chosen = min(candidates, key=lambda r: r['cost'])
    report = dict(global_shot=gid, position=int(row['position']), status='PAIRED_GUROBI_COMPLETE', has_solution=True, plan_sha256=plan_hash, fingerprints=plan['fingerprints'], routing=plan['routing'], optimized_cost=chosen['cost'], correction_support=chosen['support'], correction_weight=len(chosen['support']), prediction=chosen['prediction'], chosen=chosen['source'], starts=[s for result in results for s in result['starts']], branches=results, solve_seconds=max((r['finished_unix_seconds'] for r in results)) - min((r['started_unix_seconds'] for r in results)), sum_solver_seconds=sum((r['solve_seconds'] for r in results)), cap_seconds=CAP_SECONDS, logical_class_constraints=False)
    write_json(path, report)
    return report


# Joint

CAP = 300.0

def solve(row, output_root):
    import numpy as np
    import gurobipy as gp
    from gurobipy import GRB
    started = time.monotonic()
    output = Path(work_root.get()) / output_root
    output.mkdir(parents=True, exist_ok=True)
    path = output / f"gid_{row['global_shot']}.json"
    if path.exists():
        cached = json.loads(path.read_text())
        assert cached['input_sha256'] == row['input_sha256']
        assert cached['source_sha256'] == file_sha256(__file__)
        return cached
    assert file_sha256(row['input_path']) == row['input_sha256']
    h, logical, probability = load_sparse(str(model_root / 'graph.npz'))
    weights = np.log((1 - probability) / probability)
    with np.load(row['input_path']) as data:
        assert int(data['global_shot'][0]) == row['global_shot']
        syndrome = data['syndrome'].astype(np.uint8)
        posterior = data['posterior'].astype(np.float64)
        handoff = {k: data[k].copy() for k in data.files if k.startswith('bank_')}
        starts = []
        for name in ('original', 'relay'):
            word = np.zeros(h.shape[1], np.uint8)
            word[data[name + '_support']] = 1
            assert np.array_equal(_parity(h, word), syndrome)
            starts.append((name, word))
    bank = CandidateBank(h, logical, weights, syndrome[None, :], [row['global_shot']])
    bank.load(handoff)
    priority = [_parity(logical, word) for _, word in starts]
    bank.polish_and_add([0, 0], supports_csr([np.flatnonzero(word) for _, word in starts], h.shape[1]), 'joint_starts')
    original_records = bank.select(0, priority, core_only=not bool(bank.protected[0]))
    original_classes = [r['prediction'] for r in original_records]
    recombination = bank.recombine(0, np.flatnonzero(starts[0][1]))
    records = bank.select(0, original_classes)
    np.savez_compressed(output / f"gid_{row['global_shot']}_candidate_bank.npz", **bank.pack())
    starts = []
    for r in records:
        word = np.zeros(h.shape[1], np.uint8)
        word[r['support']] = 1
        starts.append((r['source'], word))
    configure_license()
    environment = _new_environment()
    model = gp.Model(f"joint_review_{row['global_shot']}", env=environment)
    _configure_model(model, threads=8, time_limit_s=CAP, seed=20260920 + row['global_shot'] % 1000000)
    bits, parity_vars = _add_exact_parity_model(model, h, syndrome, 'correction')
    model.setObjective(weights @ bits, GRB.MINIMIZE)
    attach_complete_starts(model, bits, parity_vars, h, syndrome, records)
    start_rows = [dict(name=r['source'], cost=r['cost'], weight=len(r['support']), prediction=r['prediction'].astype(int).tolist()) for r in records]
    order = np.argsort(np.abs(posterior), kind='stable')
    priority = np.ones(h.shape[1], np.int32)
    priority[order] = np.maximum(2, 100 - 98 * np.arange(h.shape[1]) // max(1, h.shape[1] - 1))
    hint = starts[int(np.argmin([r['cost'] for r in start_rows]))][1]
    bits.VarHintVal = hint.astype(float)
    bits.VarHintPri = priority
    bits.setAttr(GRB.Attr.BranchPriority, priority)
    trace = []
    tick = time.monotonic()

    def callback(active, where):
        if where == GRB.Callback.MIPSOL:
            cost = float(active.cbGet(GRB.Callback.MIPSOL_OBJ))
            if not trace or cost < trace[-1]['cost'] - 1e-08:
                trace.append(dict(seconds=time.monotonic() - tick, cost=cost))
    model.optimize(callback)
    candidates = list(starts)
    if model.SolCount:
        candidate = np.rint(np.asarray(bits.X)).astype(np.uint8)
        assert np.array_equal(_parity(h, candidate), syndrome)
        candidates.append(('gurobi', candidate))
    chosen = int(np.argmin([float(weights @ word) for _, word in candidates]))
    name, word = candidates[chosen]
    report = dict(global_shot=row['global_shot'], status=_status_name(model.Status), input_sha256=row['input_sha256'], source_sha256=file_sha256(__file__), objective='original physical LLR', logical_class_constraints=False, starts=start_rows, start_limit=4, complete_starts_only=True, retained_classes=len(bank.rows[0]), recombination=recombination, protected_classes=len(bank.protected[0]), matching_seconds=bank.polish_seconds, chosen=name, cost=float(weights @ word), weight=int(word.sum()), correction_support=np.flatnonzero(word).astype(int).tolist(), prediction=_parity(logical, word).astype(int).tolist(), solve_seconds=time.monotonic() - tick, elapsed_seconds=time.monotonic() - started, cap_seconds=CAP, bound=float(model.ObjBound), trace=trace)
    assert report['cost'] <= min((r['cost'] for r in start_rows)) + 1e-07
    atomic_json(path, report)
    model.dispose()
    environment.dispose()
    return report


# Dispatch

def review(gids, osd):
    """Freeze the local decisions before reviewing disputed logical classes."""
    results = {}
    with TemporaryDirectory() as folder:
        root = Path(folder)
        token = work_root.set(root)
        try:
            (root / 'retained').mkdir()
            np.savez(root / 'retained/review_input.npz', global_shot=gids, **osd)
            accepted, frames, remaining = local_review()
            results.update(zip(accepted, frames, strict=True))
            if remaining:
                accepted, frames, joint_rows, remaining = six('front/review_input', 'six')
                results.update(zip(accepted, frames, strict=True))
                for row in joint_rows:
                    decision = solve(row, 'joint')
                    results[row['global_shot']] = decision['prediction']
                if remaining:
                    order_one('six', 'order1')
                    accepted, frames, tail = fifty('six', 'order1', 'fifty')
                    results.update(zip(accepted, frames, strict=True))
                    for pos, gid in enumerate(tail):
                        row = dict(position=pos, global_shot=int(gid))
                        results[gid] = solve_shot(row, 'fifty', 'paired')['prediction']
        finally:
            work_root.reset(token)
    if set(results) != set(gids):
        raise ValueError('The decoder returned an incomplete set of logical frames')
    return np.asarray([results[g] for g in gids], np.uint8)
