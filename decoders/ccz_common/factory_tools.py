"""Numerical workspaces, native libraries and lookup tables for the CCZ factories."""
from functools import lru_cache
import hashlib
import lzma
import os
from pathlib import Path
import platform
import subprocess
import tempfile


class PhysicsCache:
    """Keep memoized evaluations with the model whose parameters define them."""

    cached_methods = {"compile": 65536, "grade": 65536}

    def __init__(self):
        for name, size in self.cached_methods.items():
            setattr(self, name, lru_cache(maxsize=size)(getattr(self, name)))

    def __getstate__(self):
        return {key: value for key, value in vars(self).items() if key not in self.cached_methods}

    def __setstate__(self, state):
        vars(self).update(state)
        PhysicsCache.__init__(self)


def compiled_bp(stem):
    source = Path(__file__).resolve().parents[1] / "shared" / (stem + ".c")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    name = f"{stem}-{platform.system()}-{platform.machine()}-{digest}.so"

    def build(target):
        subprocess.run(["cc", "-O3", "-ffast-math", "-shared", "-fPIC",
                        str(source), "-o", str(target), "-lm"], check=True, capture_output=True)

    return str(cached(name, build))


def bp_library_path(stem, env):
    return os.environ.get(env) or compiled_bp(stem)


def libraries():
    for stem, env in (("checkserial_bp", "CHECKSERIAL_BP_SO"), ("relay_mem_bp", "RELAY_MEM_BP_SO")):
        os.environ[env] = compiled_bp(stem)


def reference():
    """Create an independent numerical workspace for this parity-check presentation."""
    source = Path(__file__).with_name("ensemble.py")
    code = source.read_bytes()
    workspace = {"__name__": __package__ + ".ensemble", "__file__": str(source)}
    exec(compile(code, str(source), "exec"), workspace)
    return workspace, hashlib.sha256(code).hexdigest()


CACHE = Path(os.environ.get("QEC_DECODER_CACHE", Path.home() / ".cache" / "qec-decoders"))
PHASE_HASH = "5ec62da0dd7a5554fdf139b7dc2568c379fb7c035e31de187d1ffef410959ad2"


def cached(name, build):
    import fcntl

    CACHE.mkdir(parents=True, exist_ok=True)
    dest = CACHE / name
    with (CACHE / (name + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not dest.is_file():
            with tempfile.TemporaryDirectory(dir=CACHE) as work:
                tmp = Path(work) / name
                build(tmp)
                tmp.replace(dest)
    return dest


def library(module, stem):
    src = Path(module).with_name(stem + ".cpp")
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    name = f"{stem}-{platform.system()}-{platform.machine()}-{digest}.so"

    def build(target):
        subprocess.run(["c++", "-O3", "-std=c++17", "-include", "stddef.h", "-shared", "-fPIC",
                        str(src), "-o", str(target)], check=True)
    return str(cached(name, build))


def phase_file():
    source = Path(__file__).resolve().parents[1] / "ccz_preparation_120_3_6" / "phase_table.xz"

    def expand(target):
        digest = hashlib.sha256()
        with lzma.open(source, "rb") as packed, target.open("wb") as stream:
            while block := packed.read(1024 * 1024):
                stream.write(block)
                digest.update(block)
        if digest.hexdigest() != PHASE_HASH:
            raise ValueError("Corrupt 120-qubit phase table")

    return cached(PHASE_HASH + ".bin", expand)
