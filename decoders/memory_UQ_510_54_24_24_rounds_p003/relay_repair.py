"""Full-graph relay search, ordered-statistics repair and minimum-cost selection."""
import hashlib

def csr_from_npz(saved, prefix: str):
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

def seed32(*parts: object) -> int:
    digest = hashlib.blake2s(
        "|".join(map(str, parts)).encode("utf-8"), digest_size=4
    ).digest()
    return int.from_bytes(digest, "little")

def answer_permutation(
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

    def signature(h_matrix, l_matrix, column: int):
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

def parity(matrix, vector):
    import numpy as np

    return np.asarray(matrix @ vector.astype(np.int64)).ravel().astype(np.uint8) & 1

def fast_osd0(h, syndrome, reliability):
    """Direct reliability-ordered OSD-0 without the ldpc constructor RREF.

    The basis combinations are indexed by selected independent columns, so
    their bit masks grow to at most ``rank(H)`` bits rather than ``n`` bits.
    """
    import numpy as np
    import scipy.sparse as sp

    h = sp.csr_matrix(h, dtype=np.uint8)
    syndrome = np.asarray(syndrome, dtype=np.uint8)
    reliability = np.asarray(reliability, dtype=np.float64)
    if syndrome.shape != (h.shape[0],):
        raise ValueError("OSD-0 syndrome has the wrong shape")
    if reliability.shape != (h.shape[1],):
        raise ValueError("OSD-0 reliability vector has the wrong shape")

    residual = 0
    for row in np.flatnonzero(syndrome):
        residual ^= 1 << int(row)
    result = np.zeros(h.shape[1], dtype=np.uint8)
    if residual == 0:
        return result, 0, 0

    columns = h.tocsc()
    column_masks = []
    for column in range(columns.shape[1]):
        mask = 0
        for row in columns.indices[
            columns.indptr[column] : columns.indptr[column + 1]
        ]:
            mask ^= 1 << int(row)
        column_masks.append(mask)

    ordering = np.argsort(reliability, kind="stable")
    basis_vectors = [0] * h.shape[0]
    basis_combinations = [0] * h.shape[0]
    selected_columns = []
    solution_mask = 0
    scanned = 0
    for ordered_column in ordering:
        scanned += 1
        column = int(ordered_column)
        vector = column_masks[column]
        combination = 1 << len(selected_columns)
        while vector:
            pivot = vector.bit_length() - 1
            if basis_vectors[pivot]:
                vector ^= basis_vectors[pivot]
                combination ^= basis_combinations[pivot]
                continue
            basis_vectors[pivot] = vector
            basis_combinations[pivot] = combination
            selected_columns.append(column)
            while residual:
                target_pivot = residual.bit_length() - 1
                if not basis_vectors[target_pivot]:
                    break
                residual ^= basis_vectors[target_pivot]
                solution_mask ^= basis_combinations[target_pivot]
            if residual == 0:
                while solution_mask:
                    bit = solution_mask & -solution_mask
                    result[selected_columns[bit.bit_length() - 1]] = 1
                    solution_mask ^= bit
                if not np.array_equal(parity(h, result), syndrome & 1):
                    raise AssertionError("direct OSD-0 result does not replay")
                return result, len(selected_columns), scanned
            break
    raise ValueError("syndrome is outside the compact check-matrix image")

SCHEDULES = (
    (
        "n2_tight_many", 32, 1.16, 0.055, 160, 40,
        0.18, 90, 0.38, 0.50, 0.94, True, 8.0,
    ),
    (
        "n2_basin_noise_b", 32, 1.02, 0.125, 184, 38,
        0.13, 88, 0.31, 0.82, 0.89, False, 24.0,
    ),
)

def resolve(basis, gid, detector_syndrome, model_dir, compact_graph):
    """Search the scheduled relay members, then repair and optimize the selected word."""
    import cupy as cp
    import numpy as np
    import time
    from decoders.memory_UQ_306_54_18_18_rounds_p003.belief_propagation import QuorumPhase, LayeredQuorumBP
    gari_path = model_dir / "gari.npz"
    compact_h, compact_l, compact_p, init_idx = compact_graph
    with np.load(gari_path, allow_pickle=False) as saved:
        gari_h = csr_from_npz(saved, "h")
        gari_l = csr_from_npz(saved, "l")
        probabilities = np.asarray(saved["probs"], dtype=np.float64)
        detector_count = int(saved["gari_n_detectors"])
        relevant_rows = np.asarray(saved["gari_relevant_rows"], dtype=np.int32)
        relevant_priors = np.asarray(saved["gari_relevant_priors"], dtype=np.float64)
        bounds = np.asarray(saved["gari_col_block_bounds"], dtype=np.int64)
        answer_name = str(saved["gari_answer_block"])
        gari_layers = np.asarray(saved["gari_layers"], dtype=np.int64)
        dc_pad = int(saved["dc_pad"])
        dv_pad = int(saved["dv_pad"])


    answer_index = {"eZ": 0, "eX": 1, "eY": 2, "ebarZ": 3, "ebarX": 4}[
        answer_name
    ]
    low, high = int(bounds[answer_index]), int(bounds[answer_index + 1])
    permutation = answer_permutation(
        gari_h,
        gari_l,
        relevant_rows,
        low,
        high,
        compact_h,
        compact_l,
    )
    if not np.array_equal(init_idx, relevant_rows.astype(np.int64)):
        raise RuntimeError("compact row order differs from GARI relevant rows")
    if not np.allclose(
        relevant_priors, compact_p[permutation], rtol=1e-11, atol=1e-15
    ):
        raise RuntimeError("GARI answer priors differ from compact priors")

    clipped = np.clip(probabilities, 1e-300, 0.5 - 1e-12)
    channel_llr = np.log((1.0 - clipped) / clipped).astype(np.float32)
    compact_clipped = np.clip(compact_p, 1e-300, 0.5 - 1e-12)
    compact_weights = np.log((1.0 - compact_clipped) / compact_clipped)
    weight_llr = np.zeros(gari_h.shape[1], dtype=np.float32)
    prior_clipped = np.clip(relevant_priors, 1e-300, 0.5 - 1e-12)
    weight_llr[low:high] = np.abs(
        np.log((1.0 - prior_clipped) / prior_clipped)
    ).astype(np.float32)

    detector_low, detector_high = map(int, gari_layers[2])
    detector_bounds = np.linspace(detector_low, detector_high, 65, dtype=np.int64)
    layers = [
        (int(gari_layers[0, 0]), int(gari_layers[0, 1])),
        (int(gari_layers[1, 0]), int(gari_layers[1, 1])),
    ] + [
        (int(detector_bounds[index]), int(detector_bounds[index + 1]))
        for index in range(64)
        if detector_bounds[index + 1] > detector_bounds[index]
    ]


    compact_target = detector_syndrome[init_idx]
    full_syndrome = np.zeros(gari_h.shape[0], dtype=np.uint8)
    full_syndrome[:detector_count] = detector_syndrome
    exact = []
    fallback = None
    for schedule in SCHEDULES if basis == "X" else SCHEDULES[:1]:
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
        decoder = LayeredQuorumBP(
            gari_h,
            channel_llr,
            obs_matrix=gari_l,
            K=64,
            phase=phase,
            batch_size=16,
            dc_pad=dc_pad,
            dv_pad=dv_pad,
            base_seed=seed32("full-gari-relay", name),
            rebatch=True,
            num_slots=1,
            n_warps=32,
            conv_rows=relevant_rows,
            weight_llr=weight_llr,
            layers=layers,
        )
        batch = np.repeat(full_syndrome[None, :], int(repeats), axis=0)
        decode_started = time.perf_counter()
        result = decoder.run(batch, run_phase2=True)
        cp.cuda.Stream.null.synchronize()
        decode_seconds = time.perf_counter() - decode_started

        corrections = np.asarray(result["correction"], dtype=np.uint8) & 1
        posteriors = np.asarray(result["posterior_llr"], dtype=np.float32)
        compact = np.zeros((int(repeats), compact_h.shape[1]), dtype=np.uint8)
        compact[:, permutation] = corrections[:, low:high]
        compact_posterior = np.zeros_like(compact, dtype=np.float32)
        compact_posterior[:, permutation] = posteriors[:, low:high]
        replay = np.asarray(compact_h @ compact.astype(np.int32).T).astype(np.uint8).T & 1
        residuals = replay ^ compact_target[None, :]
        residual_weights = residuals.sum(axis=1).astype(np.int64)
        physical_costs = compact.astype(np.float64) @ compact_weights

        for member in range(repeats):
            if basis == "X" and residual_weights[member] == 0:
                exact.append((physical_costs[member], int(compact[member].sum()), f"{name}_m{member:03d}", compact[member].copy()))
        if fallback is None:
            best=min(range(repeats),key=lambda i:(residual_weights[i],physical_costs[i],i))
            fallback=compact[best].copy(),residuals[best].copy(),np.abs(compact_posterior[best]).astype(np.float64)
        del result,decoder,corrections,posteriors
        cp.get_default_memory_pool().free_all_blocks()
    if exact:
        return parity(compact_l,min(exact,key=lambda entry:entry[:3])[3])
    base,residual,reliability=fallback
    repair,_,_=fast_osd0(compact_h,residual,reliability)
    warm=base ^ repair
    if not np.array_equal(parity(compact_h,warm),compact_target):
        raise ValueError("The OSD correction fails its syndrome check")
    return minimum_cost(compact_h,compact_l,compact_weights,compact_target,warm,gid)

def minimum_cost(h, logicals, weights, syndrome, warm, gid, time_limit_s=3600.0):
    import numpy as np
    import scipy.sparse as sp
    import gurobipy as gp
    from gurobipy import GRB
    from decoders.shared.parity_ip import configure_license
    configure_license()
    environment = gp.Env(empty=True)
    environment.setParam("OutputFlag", 0)
    environment.start()
    model = gp.Model(f"memory_{gid}", env=environment)
    model.Params.OutputFlag = 0
    model.Params.DisplayInterval = 30
    model.Params.LogToConsole = 1
    model.Params.Threads = 2
    model.Params.TimeLimit = float(time_limit_s)
    model.Params.MIPFocus = 1
    model.Params.Heuristics = 0.5
    model.Params.Presolve = 2
    model.Params.Cuts = 3
    model.Params.Symmetry = 2
    model.Params.StartNodeLimit = 5000
    model.Params.PumpPasses = 100
    model.Params.RINS = 1
    model.Params.NoRelHeurTime = min(45.0, float(time_limit_s) / 4.0)
    model.Params.Seed = int((9_104_559 + gid) % 2_000_000_000)
    model.Params.FeasibilityTol = 1e-9
    model.Params.IntFeasTol = 1e-9

    bits = model.addMVar(h.shape[1], vtype=GRB.BINARY, name="correction")
    degrees = np.diff(h.indptr)
    parity_vars = model.addMVar(
        h.shape[0],
        vtype=GRB.INTEGER,
        lb=0.0,
        ub=np.ceil(degrees / 2.0).astype(np.float64),
        name="parity",
    )
    matrix = sp.hstack(
        (h.astype(np.float64), -2.0 * sp.eye(h.shape[0], format="csr")),
        format="csr",
    )
    variables = gp.MVar.fromlist(bits.tolist() + parity_vars.tolist())
    model.addMConstr(matrix, variables, GRB.EQUAL, syndrome.astype(np.float64))
    model.setObjective(weights @ bits, GRB.MINIMIZE)

    integer_counts = np.asarray(h @ warm.astype(np.int64)).ravel()
    parity_start_numer = integer_counts - syndrome.astype(np.int64)
    if np.any(parity_start_numer < 0) or np.any(parity_start_numer & 1):
        raise RuntimeError("OSD-0 parity-variable start is invalid")
    parity_start = parity_start_numer // 2
    bits.Start = warm.astype(np.float64)
    parity_vars.Start = parity_start.astype(np.float64)
    bits.VarHintVal = warm.astype(np.float64)
    bits.VarHintPri = np.full(h.shape[1], 10, dtype=np.int32)


    try:
        model.optimize()
        if not model.SolCount:
            return None
        word = (np.rint(bits.X) > 0.5).astype(np.uint8)
        if not np.array_equal(parity(h,word),syndrome):
            raise ValueError("The integer solution fails its syndrome check")
        return parity(logicals,word)
    finally:
        model.dispose()
        environment.dispose()
