import hashlib
import time


def _run_spec(basis):
    return dict(stem=f'c51_fullcheck_306_54_18_xyz_p0.002_r18_{basis.lower()}init_uniform')

def _csr(saved, prefix: str):
    import numpy as np
    import scipy.sparse as sp

    return sp.csr_matrix(
        (
            saved[f"{prefix}_data"],
            saved[f"{prefix}_indices"],
            saved[f"{prefix}_indptr"],
        ),
        shape=tuple(saved[f"{prefix}_shape"]),
        dtype=np.uint8,
    )

def _seed32(*parts: object) -> int:
    digest = hashlib.blake2s(
        "|".join(map(str, parts)).encode("utf-8"), digest_size=4
    ).digest()
    return int.from_bytes(digest, "little")

def _build_compact(original_path: str, gari_path: str):
    """Build the compact initialization-detector system."""
    import numpy as np
    import scipy.sparse as sp

    with np.load(original_path, allow_pickle=False) as saved:
        original_h = _csr(saved, "h")
        original_l = _csr(saved, "l")
        original_p = np.asarray(saved["probs"], dtype=np.float64)

    with np.load(gari_path, allow_pickle=False) as saved:
        mask = np.asarray(saved["gari_is_x_detector"], dtype=bool)
        init_basis = str(saved["gari_init_basis"])
    init_idx = np.flatnonzero(mask if init_basis == "X" else ~mask).astype(
        np.int64
    )

    h_rows = original_h[init_idx, :].tocsc()
    h_rows.sort_indices()
    l_csc = original_l.tocsc()
    l_csc.sort_indices()
    hi, hp = h_rows.indices, h_rows.indptr
    li, lp = l_csc.indices, l_csc.indptr

    groups: dict[tuple[tuple[int, ...], tuple[int, ...]], int] = {}
    merged_p: list[float] = []
    merged_h: list[tuple[int, ...]] = []
    merged_l: list[tuple[int, ...]] = []
    for column in range(original_h.shape[1]):
        h_sig = tuple(hi[hp[column] : hp[column + 1]])
        l_sig = tuple(li[lp[column] : lp[column + 1]])
        if not h_sig and not l_sig:
            continue
        key = (h_sig, l_sig)
        target = groups.get(key)
        probability = float(original_p[column])
        if target is None:
            groups[key] = len(merged_p)
            merged_p.append(probability)
            merged_h.append(h_sig)
            merged_l.append(l_sig)
        else:
            prior = merged_p[target]
            merged_p[target] = (
                prior * (1.0 - probability) + probability * (1.0 - prior)
            )

    def from_signatures(signatures, rows: int):
        lengths = np.fromiter(
            (len(value) for value in signatures),
            dtype=np.int64,
            count=len(signatures),
        )
        indptr = np.concatenate([[0], np.cumsum(lengths)]).astype(np.int32)
        indices = np.fromiter(
            (row for signature in signatures for row in signature),
            dtype=np.int32,
            count=int(lengths.sum()),
        )
        data = np.ones(indices.size, dtype=np.uint8)
        return sp.csc_matrix(
            (data, indices, indptr), shape=(rows, len(signatures))
        ).tocsr()

    compact_h = from_signatures(merged_h, init_idx.size)
    compact_l = from_signatures(merged_l, original_l.shape[0])
    return (
        compact_h,
        compact_l,
        np.asarray(merged_p, dtype=np.float64),
        init_idx,
    )

def _answer_permutation(
    gari_h, gari_l, relevant_rows, low, high, compact_h, compact_l
):
    """Map GARI answer columns to compact-column order."""
    import numpy as np

    answer_h = gari_h[relevant_rows, low:high].tocsc()
    answer_l = gari_l[:, low:high].tocsc()
    target_h = compact_h.tocsc()
    target_l = compact_l.tocsc()
    for matrix in (answer_h, answer_l, target_h, target_l):
        matrix.sort_indices()
    if answer_h.shape != target_h.shape or answer_l.shape != target_l.shape:
        raise RuntimeError("GARI answer block and compact system shapes differ")

    def signature(h_matrix, l_matrix, column: int) -> tuple[bytes, bytes]:
        return (
            h_matrix.indices[
                h_matrix.indptr[column] : h_matrix.indptr[column + 1]
            ].tobytes(),
            l_matrix.indices[
                l_matrix.indptr[column] : l_matrix.indptr[column + 1]
            ].tobytes(),
        )

    positions = {}
    for column in range(target_h.shape[1]):
        key = signature(target_h, target_l, column)
        if key in positions:
            raise RuntimeError("Compact signatures are not unique")
        positions[key] = column
    permutation = np.empty(answer_h.shape[1], dtype=np.int64)
    for column in range(answer_h.shape[1]):
        target = positions.get(signature(answer_h, answer_l, column))
        if target is None:
            raise RuntimeError(f"missing GARI answer signature {column}")
        permutation[column] = int(target)
    if np.unique(permutation).size != permutation.size:
        raise RuntimeError("GARI answer mapping is not bijective")
    return permutation

def ensemble_candidates(payload, directory, schedules) -> list:
    import gc

    import cupy as cp
    import numpy as np

    from decoders.memory_UQ_306_54_18_18_rounds_p002.belief_propagation import (
        QuorumPhase,
        LayeredQuorumBP,
    )

    basis = str(payload["basis"]).upper()
    spec = _run_spec(basis)
    gari_path = f"{directory}/{spec['stem']}_gari_matrices.npz"
    original_path = f"{directory}/{spec['stem']}_matrices.npz"

    with np.load(gari_path, allow_pickle=False) as saved:
        gari_h = _csr(saved, "h")
        gari_l = _csr(saved, "l")
        probabilities = np.asarray(saved["probs"], dtype=np.float64)
        detector_count = int(saved["gari_n_detectors"])
        relevant_rows = np.asarray(saved["gari_relevant_rows"], dtype=np.int32)
        relevant_priors = np.asarray(
            saved["gari_relevant_priors"], dtype=np.float64
        )
        bounds = np.asarray(saved["gari_col_block_bounds"], dtype=np.int64)
        answer_name = str(saved["gari_answer_block"])
        gari_layers = np.asarray(saved["gari_layers"], dtype=np.int64)
        row_bounds = np.asarray(saved["gari_row_block_bounds"], dtype=np.int64)
        dc_pad = int(saved["dc_pad"])
        dv_pad = int(saved["dv_pad"])

    compact_h, compact_l, compact_p, init_idx = _build_compact(
        original_path, gari_path
    )
    answer_index = {
        "eZ": 0, "eX": 1, "eY": 2, "ebarZ": 3, "ebarX": 4
    }[answer_name]
    answer_low = int(bounds[answer_index])
    answer_high = int(bounds[answer_index + 1])
    permutation = _answer_permutation(
        gari_h,
        gari_l,
        relevant_rows,
        answer_low,
        answer_high,
        compact_h,
        compact_l,
    )
    if not np.array_equal(init_idx, relevant_rows.astype(np.int64)):
        raise RuntimeError("compact row order differs from GARI relevant rows")
    if not np.allclose(
        relevant_priors, compact_p[permutation], rtol=1e-11, atol=1e-15
    ):
        raise RuntimeError("GARI answer priors differ from compact priors")

    channel_llr = np.log(
        (1.0 - np.clip(probabilities, 1e-300, 0.5 - 1e-12))
        / np.clip(probabilities, 1e-300, 0.5 - 1e-12)
    ).astype(np.float32)
    compact_weights = np.log(
        (1.0 - np.clip(compact_p, 1e-300, 0.5 - 1e-12))
        / np.clip(compact_p, 1e-300, 0.5 - 1e-12)
    )
    weight_llr = np.zeros(gari_h.shape[1], dtype=np.float32)
    weight_llr[answer_low:answer_high] = np.abs(
        np.log(
            (1.0 - np.clip(relevant_priors, 1e-300, 0.5 - 1e-12))
            / np.clip(relevant_priors, 1e-300, 0.5 - 1e-12)
        )
    ).astype(np.float32)

    detector_low, detector_high = map(int, gari_layers[2])
    detector_bounds = np.linspace(
        detector_low, detector_high, 65, dtype=np.int64
    )
    layers = [
        (int(gari_layers[0, 0]), int(gari_layers[0, 1])),
        (int(gari_layers[1, 0]), int(gari_layers[1, 1])),
    ] + [
        (int(detector_bounds[index]), int(detector_bounds[index + 1]))
        for index in range(64)
        if detector_bounds[index + 1] > detector_bounds[index]
    ]

    gids = np.asarray(payload["gids"], dtype=np.uint64)
    detector_syndromes = np.asarray(payload["syndromes"], dtype=np.uint8)
    if detector_syndromes.shape != (gids.size, detector_count):
        raise RuntimeError(
            f"tail syndrome shape {detector_syndromes.shape} != "
            f"({gids.size}, {detector_count})"
        )

    other_detector_rows = np.setdiff1d(
        np.arange(detector_count, dtype=np.int32),
        relevant_rows,
        assume_unique=True,
    )
    # Pack shots and ensemble members into the same GPU batch.
    compact_targets = detector_syndromes[:, init_idx]
    full_syndromes = np.zeros(
        (gids.size, gari_h.shape[0]), dtype=np.uint8
    )
    full_syndromes[:, :detector_count] = detector_syndromes
    members_by_shot = [[] for _ in range(gids.size)]

    for schedule in schedules:
        (
            name,
            repeats,
            prior_scale,
            prior_noise,
            num_sets,
            leg_max_iter,
            gamma0,
            gamma0_iters,
            gamma_center,
            gamma_width,
            alpha,
            alpha_const,
            tau,
        ) = schedule
        repeats = int(repeats)
        phase = QuorumPhase(
            f"GARI_{name}",
            [(float(prior_scale), float(prior_noise))],
            num_sets=int(num_sets),
            leg_max_iter=int(leg_max_iter),
            gamma0=float(gamma0),
            gamma0_iters=int(gamma0_iters),
            gamma_center=float(gamma_center),
            gamma_width=float(gamma_width),
            alpha=float(alpha),
            alpha_const=bool(alpha_const),
            tau=float(tau),
            quorum=1,
        )
        call_started = time.perf_counter()
        batch = np.repeat(full_syndromes, repeats, axis=0)
        decoder = LayeredQuorumBP(
            gari_h,
            channel_llr,
            obs_matrix=gari_l,
            K=64,
            phase=phase,
            batch_size=min(16, int(batch.shape[0])),
            dc_pad=dc_pad,
            dv_pad=dv_pad,
            base_seed=_seed32("full-gari-relay", name),
            rebatch=True,
            num_slots=1,
            n_warps=32,
            conv_rows=relevant_rows,
            weight_llr=weight_llr,
            layers=layers,
        )
        result = decoder.run(batch, run_phase2=True)
        cp.cuda.Stream.null.synchronize()
        corrections = (
            np.asarray(result["correction"], dtype=np.uint8) & np.uint8(1)
        )
        replay = np.asarray(
            gari_h @ corrections.astype(np.int32).T
        ).astype(np.uint8) & 1
        residual = replay ^ batch.T
        answer = corrections[:, answer_low:answer_high]
        compact = np.zeros_like(answer)
        compact[:, permutation] = answer
        compact_replay = np.asarray(
            compact_h @ compact.astype(np.int32).T
        ).astype(np.uint8).T & 1
        repeated_targets = np.repeat(compact_targets, repeats, axis=0)
        syndrome_residual = compact_replay ^ repeated_targets
        observables = np.asarray(
            compact_l @ compact.astype(np.int32).T
        ).astype(np.uint8).T & 1
        costs = compact.astype(np.float64) @ compact_weights
        exact_count = 0
        for shot_index in range(gids.size):
            for member in range(repeats):
                flat = shot_index * repeats + member
                exact = not np.any(syndrome_residual[flat])
                exact_count += int(exact)
                member_residual = residual[:, flat]
                row = {
                    "name": f"{name}_m{member:03d}",
                    "schedule": str(name),
                    "member": int(member),
                    "decoder_reported_converged": bool(
                        result["converged"][flat]
                    ),
                    "syndrome_residual_weight": int(
                        syndrome_residual[flat].sum()
                    ),
                    "all_detector_residual_weight": int(
                        member_residual[:detector_count].sum()
                    ),
                    "other_family_detector_residual_weight": int(
                        member_residual[other_detector_rows].sum()
                    ),
                    "relevant_detector_residual_weight": int(
                        member_residual[relevant_rows].sum()
                    ),
                    "u_consistency_residual_weight": int(
                        member_residual[
                            int(row_bounds[1]) : int(row_bounds[2])
                        ].sum()
                    ),
                    "v_consistency_residual_weight": int(
                        member_residual[
                            int(row_bounds[2]) : int(row_bounds[3])
                        ].sum()
                    ),
                    "full_gari_residual_weight": int(member_residual.sum()),
                    "answer_weight": int(compact[flat].sum()),
                    "answer_llr_cost": float(costs[flat]),
                    "observable_support": [
                        int(value)
                        for value in np.flatnonzero(observables[flat])
                    ],
                }
                if exact:
                    row["compact_support"] = [
                        int(value)
                        for value in np.flatnonzero(compact[flat])
                    ]
                members_by_shot[shot_index].append(row)
        print(
            f"shots={gids.size} schedule={name} members/shot={repeats} "
            f"exact={exact_count}/{batch.shape[0]} "
            f"seconds={time.perf_counter() - call_started:.1f}",
            flush=True,
        )
        del decoder, result, corrections, replay, residual
        del answer, compact, compact_replay, observables, batch
        gc.collect()
        cp.get_default_memory_pool().free_all_blocks()

    shots = []
    for gid, members in zip(gids, members_by_shot, strict=True):
        exact = (row for row in members if row["syndrome_residual_weight"] == 0)
        selection = min(exact, key=lambda row: (row["answer_llr_cost"], row["answer_weight"], row["name"]), default=None)
        shots.append({"gid": int(gid), "selection": selection})
    return shots


def candidates(payload, directory, repeats):
    schedules = (
        ('n2_tight_many',repeats,1.16,.055,160,40,.18,90,.38,.50,.94,True,8.),
        ('n2_basin_noise_b',repeats,1.02,.125,184,38,.13,88,.31,.82,.89,False,24.),
    )
    return ensemble_candidates(payload, directory, schedules)
