"""Bounded integer programs for parity-constrained fault histories."""
import atexit
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile
import os
import time

import numpy as np
import scipy.sparse as sp
from typing import Optional

from numpy import ndarray


@lru_cache(maxsize=1)
def _license_file(owner_pid, content):
    with NamedTemporaryFile(mode="w", prefix="qec-gurobi-", suffix=".lic", delete=False) as stream:
        path = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def cleanup():
        if os.getpid() == owner_pid:
            path.unlink(missing_ok=True)

    atexit.register(cleanup)
    return str(path)


def configure_license():
    """Configure Gurobi from license text, WLS settings, or an existing license path."""
    content = os.environ.get("GUROBI_LICENSE_CONTENT")
    keys = ("WLSACCESSID", "WLSSECRET", "LICENSEID")
    if not content and all(os.environ.get(key) for key in keys):
        content = "".join(key + "=" + os.environ[key] + "\n" for key in keys)
    if content:
        os.environ["GRB_LICENSE_FILE"] = _license_file(os.getpid(), content)
    return bool(os.environ.get("GRB_LICENSE_FILE"))


@dataclass
class IntegerSolution:
    values: Optional[ndarray]
    lower_bound: float
    proven: bool
    status: int
    relative_gap: float


def solve_parity_ip(cost, upper, matrix, rhs, equality_rows, seconds, node_limit=None):
    """Minimize cost over bounded nonnegative integers. Rows after the equalities are lower bounds."""
    import math
    import gurobipy as gp
    from gurobipy import GRB

    configure_license()
    with gp.Env(params={"OutputFlag": 0}) as env, gp.Model(env=env) as model:
        model.Params.Threads = 1
        model.Params.TimeLimit = seconds
        if node_limit is not None:
            model.Params.NodeLimit = node_limit
        model.Params.MIPGap = 0
        model.Params.MIPGapAbs = 0
        x = model.addMVar(len(cost), ub=upper, obj=cost, vtype=GRB.INTEGER)
        matrix = matrix.tocsr()
        model.addMConstr(matrix[:equality_rows], x, '=', rhs[:equality_rows])
        if equality_rows < len(rhs):
            model.addMConstr(matrix[equality_rows:], x, '>', rhs[equality_rows:])
        model.optimize()
        status = model.Status
        values = x.X if model.SolCount else None
        if status == GRB.INFEASIBLE:
            bound = math.inf
        else:
            bound = model.ObjBound
            if abs(bound) >= GRB.INFINITY:
                bound = -math.inf
        gap = model.MIPGap if model.SolCount else math.inf
        return IntegerSolution(values, bound, status in (GRB.OPTIMAL, GRB.INFEASIBLE), status, gap)


_GRB_STATUS_NAMES = {
    1: "LOADED", 2: "OPTIMAL", 3: "INFEASIBLE", 4: "INF_OR_UNBD",
    5: "UNBOUNDED", 6: "CUTOFF", 7: "ITERATION_LIMIT", 8: "NODE_LIMIT",
    9: "TIME_LIMIT", 10: "SOLUTION_LIMIT", 11: "INTERRUPTED", 12: "NUMERIC",
    13: "SUBOPTIMAL", 14: "INPROGRESS", 15: "USER_OBJ_LIMIT",
    16: "WORK_LIMIT", 17: "MEM_LIMIT",
}

_GRB_ENV = None

def _gurobi_env():
    """Lazily create a single Gurobi env per process."""
    global _GRB_ENV
    if _GRB_ENV is None:
        import gurobipy as gp
        configure_license()
        env = gp.Env(empty=True)
        env.setParam("OutputFlag", 0)
        env.start()
        _GRB_ENV = env
    return _GRB_ENV

def _solve_ip_gurobi(h_sub_csr, weights_sub, syndrome_sub, l_sub, time_limit,
                     mip_focus=1, heuristics=0.5, presolve=2, symmetry=2,
                     threads=1, mip_gap=None):
    import gurobipy as gp
    from gurobipy import GRB

    if not sp.isspmatrix_csr(h_sub_csr):
        h_sub_csr = h_sub_csr.tocsr()
    n_dets, n_x = h_sub_csr.shape

    env = _gurobi_env()
    m = gp.Model("ip", env=env)
    m.Params.TimeLimit = float(time_limit)
    m.Params.Threads = int(threads)
    m.Params.MIPFocus = int(mip_focus)
    m.Params.Heuristics = float(heuristics)
    m.Params.Presolve = int(presolve)
    m.Params.Symmetry = int(symmetry)
    m.Params.OutputFlag = 0
    # When set, Gurobi terminates (reporting OPTIMAL) as soon as the relative
    # MIP gap drops below this tolerance — i.e. "solve only until gap < X"
    # rather than pushing all the way to the default 1e-4 proof of optimality.
    if mip_gap is not None:
        m.Params.MIPGap = float(mip_gap)

    e = m.addMVar(n_x, vtype=GRB.BINARY, name="e")

    row_supp = np.diff(h_sub_csr.indptr)
    k_ub = np.ceil(row_supp / 2.0).astype(np.float64)
    k = m.addMVar(n_dets, vtype=GRB.INTEGER, lb=0.0, ub=k_ub, name="k")

    # Constraint A x_full = s with x_full = [e; k], A = [H | -2 I]
    neg2I = sp.diags([-2.0], offsets=[0], shape=(n_dets, n_dets), format="csr")
    A = sp.hstack([h_sub_csr.astype(np.float64), neg2I], format="csr")
    x_full = gp.MVar.fromlist(e.tolist() + k.tolist())
    m.addMConstr(A, x_full, GRB.EQUAL, syndrome_sub.astype(np.float64))

    m.setObjective(weights_sub.astype(np.float64) @ e, GRB.MINIMIZE)

    state = {"tff": None, "tbi": None, "first_obj": None}
    t0 = time.time()

    def callback(model, where):
        if where == GRB.Callback.MIPSOL:
            t = time.time() - t0
            obj = model.cbGet(GRB.Callback.MIPSOL_OBJ)
            if state["tff"] is None:
                state["tff"] = t
                state["first_obj"] = obj
            state["tbi"] = t

    m.optimize(callback)
    wall = time.time() - t0

    status = int(m.Status)
    has_solution = m.SolCount > 0

    out = {
        "wall_time": wall,
        "tff": state["tff"],
        "tbi": state["tbi"],
        "first_obj": state["first_obj"],
        "final_obj": float(m.ObjVal) if has_solution else None,
        "best_bound": float(m.ObjBound) if status != GRB.INFEASIBLE else None,
        "mip_gap": float(m.MIPGap) if has_solution else None,
        "node_count": int(m.NodeCount),
        "status_name": _GRB_STATUS_NAMES.get(status, f"UNK_{status}"),
        "n_vars": int(n_x + n_dets),
        "n_x_vars": int(n_x),
        "n_constraints": int(n_dets),
        "has_solution": bool(has_solution),
    }

    if has_solution:
        e_vals = (np.rint(np.asarray(e.X)) > 0.5).astype(np.uint8)
        out["x"] = e_vals
        if l_sub is not None:
            pred = np.asarray(l_sub @ e_vals).ravel() % 2
            out["pred_obs"] = pred.astype(np.uint8)
        else:
            out["pred_obs"] = None
    else:
        out["x"] = None
        out["pred_obs"] = None

    m.dispose()
    return out
