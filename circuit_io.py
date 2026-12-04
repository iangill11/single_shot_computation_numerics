"""Catalog and NumPy record I/O shared by the sampler and decoder."""
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np

ROOT = Path(__file__).resolve().parent
CATALOG = json.loads((ROOT / "circuits.json").read_text())


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def matches_sample_sidecar(spec, fingerprint):
    """Check whether the signed T layer is bound to this noisy circuit."""
    return (fingerprint == spec.get("sidecar_sha256")
            or fingerprint in spec.get("equivalent_sample_sidecar_sha256", ()))


def output_path(path, *inputs):
    path = Path(path)
    if not path.name.endswith(".npz"):
        path = path.with_name(path.name + ".npz")
    for source in inputs:
        if path.resolve() == source.resolve() or (path.exists() and source.exists() and path.samefile(source)):
            raise ValueError("The output would overwrite an input file")
    return path


def save_records(path, **fields):
    """Replace the output only after the compressed archive has been written."""
    tmp = NamedTemporaryFile(dir=path.parent, delete=False)
    tmp_path = Path(tmp.name)
    try:
        with tmp:
            np.savez_compressed(tmp, **fields)
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def pack_detector_columns(records, columns):
    """Select detector columns and pack each shot in little-endian bit order."""
    packed = np.empty((len(records), (len(columns) + 7) // 8), dtype=np.uint8)
    for start in range(0, len(records), 128):
        rows = np.ascontiguousarray(records[start:start + 128, columns])
        packed[start:start + len(rows)] = np.packbits(rows, axis=1, bitorder="little")
    return packed
