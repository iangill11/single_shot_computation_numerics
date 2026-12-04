"""Public recovery after the package sampler has applied the native-root X frames."""
import gzip
import hashlib
import json
import os
import pickle
import re
import tempfile
from pathlib import Path

import stim

from decoders.ccz_preparation_224_9_6.receiver import component

HERE = Path(__file__).resolve().parent
FACTORIES = HERE.parents[1] / "circuits/ccz_preparation/CNOT_native"
STEM = "factory_224_9_6_df5"
CERTIFICATE = "554af788115d8662fa66b2611c12bda31d9512b1410681b17390136d1c49391b"
RECEIPT = "75c93885155b60e34c7f5061c41aeb519f3f818fd454f5c6d797f854c43b2771"


def verify(factory_dir):
    raw = (HERE / "distance5.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != RECEIPT:
        raise ValueError("224-qubit certificate receipt failed its integrity check")
    receipt = json.loads(raw)
    if (receipt["certificate_sha256"] != CERTIFICATE or not receipt["full_factory_fault_distance_certified"]
            or receipt["accepted_fault_distance_lower_bound"] != 5 or receipt["corrects_through"] != 4):
        raise ValueError("Invalid 224-qubit factory certificate")
    for ext, expected in receipt["export_sha256"].items():
        if hashlib.sha256((factory_dir / (STEM + ext)).read_bytes()).hexdigest() != expected:
            raise ValueError(f"224-qubit certificate binding failed for {ext}")

    # In the basis |root, extra>, the reported bit controls X on the surviving root.
    branches = receipt["kraus_branches"]
    if {(b["outcome"], b["flip"]) for b in branches} != {(a, b) for a in range(2) for b in range(2)}:
        raise ValueError("Missing measurement branch")
    for b in branches:
        actual = [[int((j & 1) == b["outcome"] and i == ((j >> 1) ^ b["outcome"] ^ b["flip"]))
                   for j in range(4)] for i in range(2)]
        if actual != b["matrix"]:
            raise ValueError("Measured-bit X frame violates the certified Kraus action")

    side = json.loads((factory_dir / (STEM + ".T.json")).read_text())
    records = side["measurement_record_map_from_OpenQASM"]["xx_decode"]
    qasm = (factory_dir / (STEM + ".qasm")).read_text()
    wire = r"xx_decode\[(\d+)\] = measure q\[(\d+)\];\s*if \(xx_decode\[\1\] == 1\) \{ x q\[(\d+)\]; \}"
    frames = [tuple(map(int, match)) for match in re.findall(wire, qasm)]
    if [j for j, _, _ in frames] != list(range(147)) or len(records) != len(frames):
        raise ValueError("The certified receiver requires 147 decoding readouts")

    measurements, feedback = {}, {}
    pos = 0
    for op in stim.Circuit.from_file(str(factory_dir / (STEM + ".stim"))):
        if op.name == "M" and op.gate_args_copy() == [0.001]:
            for j, q in enumerate(op.targets_copy()):
                measurements[pos + j] = q.value
        if op.name == "CX":
            targets = op.targets_copy()
            for c, t in zip(targets[::2], targets[1::2]):
                if c.is_measurement_record_target:
                    feedback.setdefault(pos + c.value, []).append(t.value)
        pos += op.num_measurements
    native = set(side["native_receiver_qubit_indices"])
    if len(native) != 630 or len({root for _, _, root in frames}) != len(frames):
        raise ValueError("Unexpected native receiver register")
    for j, extra, root in frames:
        record = records[j]
        if root not in native or measurements.get(record) != extra or feedback.get(record) != [root]:
            raise ValueError(f"Measurement/frame mismatch for readout {j}")
    return side, frames



class Recovery:
    def __init__(self):
        import sample
        side, _ = verify(FACTORIES)
        self.projections = []
        self.widths = []
        for axis in ("Z", "X"):
            checks = [int(v, 0) for v in side[f"receiver_{axis}_evaluation_rows"]]
            basis = sample._independent(checks)
            dual = sample._dual(basis, len(side["native_receiver_qubit_indices"]))
            rows = [sum(((h & d).bit_count() & 1) << j for j, d in enumerate(dual)) for h in checks]
            if any(sample.lin(basis, m) != h for m, h in zip(rows, checks)):
                raise ValueError("Receiver check basis does not span the recovery checks")
            self.projections.append(rows)
            self.widths.append(len(basis))
        os.environ["QEC_224_DISTANCE_CERTIFICATE"] = str(HERE / "distance5.json")
        self.system = HERE / "parameters"
        os.environ.update(FACTORY224_NATIVE_COLD="1", FACTORY224_FAST_FOUR="1")

        # The physics module imports the numerical references installed by environment.
        component("environment")
        Channel = component("fast224").Channel
        Decoder = component("public_decoder").Decoder
        self.channel = Channel(self.system)
        self.decoder = Decoder(self.channel)
        if self.decoder.cp._FRONT.certificate.theorem_SHA256 != CERTIFICATE:
            raise ValueError("The numerical recovery did not load the distance-five certificate")

    def public(self, sx, sz, flags):
        if flags or sx < 0 or sz < 0 or sx.bit_length() > self.widths[0] or sz.bit_length() > self.widths[1]:
            raise ValueError("Expected the two independent, frame-updated receiver syndromes")
        expanded = [sum(((value & row).bit_count() & 1) << j for j, row in enumerate(rows))
                    for value, rows in zip((sx, sz), self.projections)]
        target = (expanded[0] << 782) | (expanded[1] << 1314)
        PublicShot = component("physics").PublicShot
        return PublicShot(target, 0, *expanded)

    def tail(self, query):
        refine = component("refine_gpu_batch").refine
        with tempfile.TemporaryDirectory() as tmp:
            public, sealed = (Path(tmp) / name for name in ("public.gz", "candidates.gz"))
            raw = gzip.compress(pickle.dumps([query], protocol=5))
            public.write_bytes(raw)
            component("gari64_batch").solve(public, sealed)
            result = refine(raw, sealed.read_bytes())
        answer, = result["answers"]
        if not answer["GARI64_full_schedule"] or not answer["resolved"]:
            return 64
        candidate = answer["answer"]
        # Reconstruct the selected events in the physical circuit before accepting the frame.
        PhysicalAliases = component("categorical_oracle").PhysicalAliases
        aliases = PhysicalAliases(limit=512)
        events = []
        for loc, mask, _ in candidate["proof"]["physical_events"]:
            r = aliases.cat.locations[loc]
            events.append((self.channel.origins[r["stage"], r["index"]], mask))
        witness = self.channel.history(events)
        if (self.channel.public(int(witness["value"], 0)) != query or
                witness["decision"] != candidate["decision"] or
                abs(witness["score"] - candidate["joint_history_cost"]) >= 1e-8):
            raise ValueError("Invalid recovery witness")
        return int(witness["decision"])

    def solve(self, rows):
        queries = [self.public(*q) for q in rows]
        return [int(r["decision"]) if int(r["decision"]) >= 0 else self.tail(q)
                for q, r in zip(queries, self.decoder.solve_many(queries))]

def recover(rows, spec):
    import numpy as np
    solver = Recovery()
    output = []
    for start in range(0, len(rows), 20000):
        output.extend(solver.solve(rows[start:start + 20000]))
    return np.asarray(output,dtype=np.uint8)
