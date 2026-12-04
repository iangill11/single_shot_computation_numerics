"""Review three-surgery windows and minimize both initial corrections."""
import time
import numpy as np
import scipy.sparse as sp
from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init.layered_bp import RelayPhase
from decoders.path_graph_same_sector_XX_UQ_306_54_18_Z_init import decoder as shared
RELAY_BATCH=256

def parity(words, matrix):
    return (words @ matrix.T).toarray().astype(np.uint8)&1

def review_windows(model,h,logical,probabilities,groups):
    import cupy as cp
    channel=np.log((1-probabilities)/probabilities).astype(np.float32)
    weights=channel.astype(np.float64)
    reducer=shared.ReducedCosetGap(h,logical,weights)
    Relay=shared.packet_t2_relay_first_exact_hybrid_build_decoder_class()[0]
    surgeries=18
    geometries={}
    decoders={}
    pairs={}
    build_seconds=relay_decode_seconds=0.
    used={int(row['bit']) for batch in groups for row in batch}
    with np.load(model/'windows.npz') as data:
        windows={bit:(data[f'rows_{bit}'],data[f'cols_{bit}']) for bit in sorted(used)}
    for bit,(phase_rows,columns) in windows.items():
        local_h = h[phase_rows][:, columns].tocsr().astype(np.uint8)
        local_l = logical[:, columns].tocsr().astype(np.uint8)
        phase = RelayPhase(
            f"front_z_b{bit}", [(1.0, 0.0)], num_sets=40, leg_max_iter=60,
            gamma0=0.1, gamma0_iters=80, gamma_center=0.21, gamma_width=0.90,
            alpha=1.0, alpha_const=True, tau=5.0, quorum=3,
        )
        tick = time.monotonic()
        decoders[bit] = Relay(
            local_h, channel[columns], obs_matrix=local_l, K=16, phase=phase,
            batch_size=RELAY_BATCH, num_slots=1, prebuild_bundles=False,
            dc_pad=int(np.diff(local_h.indptr).max()),
            dv_pad=int(np.diff(local_h.tocsc().indptr).max()),
            base_seed=12345 + 104729 * bit,
        )
        build_seconds += time.monotonic() - tick
        geometries[bit] = (phase_rows, columns, local_h, local_l)

    def build_supplemental_decoders(extra=False):
        nonlocal build_seconds
        bank = {}
        for bit in windows:
            _, columns, local_h, local_l = geometries[bit]
            phase = RelayPhase(
                f"front_z_b{bit}" if extra else f"front_z_supplemental_b{bit}", [(1.0, 0.0)], num_sets=40,
                leg_max_iter=60, gamma0=0.1, gamma0_iters=80,
                gamma_center=0.21, gamma_width=0.90, alpha=1.0,
                alpha_const=True, tau=5.0, quorum=3,
            )
            tick = time.monotonic()
            bank[bit] = Relay(
                local_h, channel[columns], obs_matrix=local_l, K=16, phase=phase,
                batch_size=RELAY_BATCH, num_slots=1, prebuild_bundles=False,
                dc_pad=int(np.diff(local_h.indptr).max()),
                dv_pad=int(np.diff(local_h.tocsc().indptr).max()),
                base_seed=12345 + 104729 * bit,
            )
            build_seconds += time.monotonic() - tick
        return bank

    def dense_parity(dense, matrix):
        return (sp.csr_matrix(dense.astype(np.int32)) @ matrix.T.astype(np.int32)).toarray().astype(np.uint8) & 1
    def persist_deferral(candidate, alternate, alternate_prediction, relay_converged, relay_exact):
        gid = int(candidate['gid'])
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
        pairs.setdefault(gid, []).append((starts, predictions))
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
    def review_candidates(candidates, decoder_bank, stream):
        nonlocal relay_decode_seconds
        if not candidates:
            return set()
        deferred_gids = set()
        for bit in range(surgeries):
            positions = [i for i, row in enumerate(candidates) if int(row['bit']) == bit]
            if not positions:
                continue
            phase_rows, columns, local_h, local_l = geometries[bit]
            incumbent = np.vstack([candidates[i]['correction'] for i in positions]).astype(np.uint8)
            anchor = incumbent[:, columns]
            local_syndrome = dense_parity(anchor, local_h)
            anchor_prediction = dense_parity(anchor, local_l)
            for off in range(0, len(positions), RELAY_BATCH):
                stop = min(off + RELAY_BATCH, len(positions))
                tick = time.monotonic()
                result = decoder_bank[bit].run(local_syndrome[off:stop], run_phase2=True)
                cp.cuda.Stream.null.synchronize()
                relay_decode_seconds += time.monotonic() - tick
                words = np.asarray(result['correction'], np.uint8)
                converged = np.asarray(result['converged'], bool)
                replay = dense_parity(words, local_h)
                exact = np.all(replay == local_syndrome[off:stop], axis=1)
                local_prediction = dense_parity(words, local_l)
                delta = local_prediction ^ anchor_prediction[off:stop]
                defer = ~converged | np.any(delta, axis=1)
                for j in range(stop - off):
                    position = positions[off + j]
                    candidate = candidates[position]
                    label = candidate['stage']
                    assert candidate['stream'] == stream
                    if not defer[j]:
                        continue
                    deferred_gids.add(int(candidate['gid']))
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
                    persist_deferral(candidate, alternate, alternate_prediction, converged[j], full_exact)
        return deferred_gids
    for index,rows in enumerate(groups):
        if rows:
            bank=decoders if index==0 else build_supplemental_decoders(extra=index==2)
            review_candidates(rows,bank,'supplemental' if index==1 else 'primary')
    return pairs
