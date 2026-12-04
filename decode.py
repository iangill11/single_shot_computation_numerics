"""Decode detector records with the model assigned to their noisy Stim circuit."""
import argparse
import importlib
import json
from pathlib import Path

import numpy as np
import stim

from circuit_io import CATALOG, ROOT, digest, matches_sample_sidecar, output_path, save_records


def implementation(spec):
    return ROOT / "decoders" / spec["decoder"] / "decoder.py"


def inspect_circuit(spec):
    path = ROOT / spec["circuit"]
    if digest(path) != spec["sha256"]:
        raise ValueError(f"Circuit checksum mismatch for {path.name}")
    return stim.Circuit.from_file(str(path))


def load_decoder(path):
    name = path.resolve().relative_to(ROOT).with_suffix("")
    return importlib.import_module(".".join(name.parts))


def receiver_records(packed, layout):
    """Extract the terminal receiver syndromes and measured flag parities."""
    width = (layout["WIDTH"] + 63) // 64
    if packed.ndim != 2 or packed.shape[1] != width or packed.dtype.kind != "u" or packed.dtype.itemsize != 8:
        raise ValueError("Invalid packed factory record width or dtype")
    fields = [(layout[pos], (1 << layout[size]) - 1)
              for pos, size in (("SX", "NX"), ("SZ", "NZ"), ("META", "NFLAGS"))]
    rows = []
    for record in packed:
        word = int.from_bytes(record.astype("<u8", copy=False).tobytes(), "little")
        rows.append(tuple((word >> offset) & mask for offset, mask in fields))
    return rows


def acquisition_seed(value):
    value = np.asarray(value)
    if value.ndim or value.dtype.kind not in "iu" or not 0 <= int(value) < 2**64:
        raise ValueError("Expected an unsigned 64-bit acquisition seed")
    return int(value)


def decode(path, first_shot, chunk_seed=None):
    if first_shot < 0:
        raise ValueError("Expected a nonnegative within-cohort shot offset")
    with np.load(path, allow_pickle=False) as data:
        key = "stim_sha256" if "records" in data else "circuit_sha256"
        fingerprint = str(data[key])
        match = [v for v in CATALOG.values() if v["sha256"] == fingerprint]
        if len(match) != 1:
            raise ValueError("The sample does not identify a packaged noisy circuit")
        spec, = match
        if ("records" in data) != ("record_layout" in spec):
            raise ValueError("Sample record type differs from the circuit")
        circ = inspect_circuit(spec)
        source = implementation(spec)
        if "records" in data:
            if first_shot:
                raise ValueError("Factory records do not use a within-cohort offset")
            if float(data["noise_scale"]) != 1:
                raise ValueError("Factory recovery requires the nominal circuit noise")
            sidecar = (ROOT / spec["circuit"]).with_suffix(".T.json")
            if digest(sidecar) != spec["sidecar_sha256"] or not matches_sample_sidecar(spec, str(data["sidecar_sha256"])):
                raise ValueError("The T-sign file does not match the sample")
            layout = spec["record_layout"]
            if json.loads(str(data["layout"])) != layout:
                raise ValueError("Factory record layout differs from the layout derived from its circuit")
            rows = receiver_records(data["records"], layout)
            if not rows:
                return dict(decision=np.empty(0, np.uint8), resolved=np.empty(0, bool))
            decisions = load_decoder(source).recover(rows, spec)
            if decisions.shape != (len(rows),) or decisions.dtype != np.uint8 or np.any(decisions > 64):
                raise ValueError("Invalid factory recovery decisions")
            return dict(decision=decisions, resolved=decisions < 64)
        if spec.get("uses_chunk_seed"):
            saved_seed = acquisition_seed(data["seed"]) if "seed" in data else None
            if chunk_seed is not None:
                chunk_seed = acquisition_seed(chunk_seed)
                if saved_seed is not None and saved_seed != chunk_seed:
                    raise ValueError("--chunk-seed differs from the sample's acquisition seed")
            else:
                chunk_seed = saved_seed
            if chunk_seed is None:
                raise ValueError("Supply the seed from the acquisition with --chunk-seed")
        records = data["detectors"]
        if records.ndim != 2 or records.shape[1] != circ.num_detectors:
            raise ValueError(f"Expected {circ.num_detectors} full detector bits per shot")
        if records.dtype != np.bool_ and (records.dtype != np.uint8 or np.any(records > 1)):
            raise ValueError("Expected boolean or uint8 binary detector records")
        if "p" in data and float(data["p"]) not in (-1, spec["p"]):
            raise ValueError("The sample has a different physical error rate")
    if len(records) == 0:
        return dict(predictions=np.empty((0, circ.num_observables), np.uint8), resolved=np.empty(0, bool))
    if spec.get("packed_predictions"):
        module = load_decoder(source)
        stage = np.empty(len(records), dtype=np.uint8)
        words = np.empty(len(records), dtype="<u8")
        start = 0
        for tiers, predictions in module.predict(records, ROOT / spec["model"], spec["basis"]):
            tiers, predictions = np.asarray(tiers), np.asarray(predictions)
            if (tiers.ndim != 1 or tiers.dtype != np.uint8 or predictions.shape != tiers.shape
                    or predictions.dtype.kind != "u" or predictions.dtype.itemsize != 8):
                raise ValueError("Expected one decoder tier and packed logical word per shot")
            end = start + len(tiers)
            if end > len(records):
                raise ValueError("Decoder returned excess shots")
            stage[start:end], words[start:end] = tiers, predictions
            start = end
        if start != len(records):
            raise ValueError("Incomplete decoder output")
        predicted = np.unpackbits(words.view("u1").reshape(-1, 8), axis=1, bitorder="little")
        return dict(predictions=predicted[:, :circ.num_observables], resolved=stage != 0)
    options = {"seed": chunk_seed} if spec.get("uses_chunk_seed") else {}
    predicted, resolved = load_decoder(source).predict(ROOT / spec.get("model", ""), records, first_shot, **options)
    if predicted.shape != (len(records), circ.num_observables) or resolved.shape != (len(records),):
        raise ValueError("Decoder returned an inconsistent number of shots or logical bits")
    if predicted.dtype.kind not in "bui" or np.any((predicted != 0) & (predicted != 1)) or resolved.dtype != np.bool_:
        raise ValueError("Expected binary logical predictions and a boolean resolution mask")
    return dict(predictions=predicted, resolved=resolved)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="List each circuit, its decoder, and its pip requirements")
    run = commands.add_parser("run", help="Decode a sample.py NPZ using its circuit fingerprint")
    run.add_argument("sample", type=Path, help="NPZ produced by sample.py")
    run.add_argument("output", type=Path, help="Output NPZ for logical corrections and resolution flags")
    run.add_argument("--first-shot", type=int, default=0, help="Starting shot index within the acquisition cohort")
    run.add_argument("--chunk-seed", type=int, help="Acquisition seed for a sample without seed metadata")
    args = parser.parse_args()
    if args.command == "run":
        try:
            destination = output_path(args.output, args.sample)
        except ValueError as error:
            parser.error(str(error))
        save_records(destination, **decode(args.sample, args.first_shot, args.chunk_seed))
        return
    if len(set(row["sha256"] for row in CATALOG.values())) != len(CATALOG):
        raise ValueError("Each noisy circuit must have exactly one catalog entry")
    for row in CATALOG.values():
        print(f"{row['circuit']}  {implementation(row).relative_to(ROOT)}  {row['requirements']}")


if __name__ == "__main__":
    main()
