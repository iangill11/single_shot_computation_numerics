# Circuits, samplers, and decoders

This package contains the numerical assets associated with *Single-shot universal computation with high-rate codes*. This includes circuits, decoders, and non-Clifford samplers for UQ code memory, path-graph surgery, and CCZ state preparation.

`circuits.json` lists each noisy circuit, its decoder, and its requirements file. For CCZ preparation, the sampler reads the `.stim` circuit together with the matching `.T.json` file, which specifies the signed transversal T layer. The `.qasm` file gives the complete circuit in OpenQASM 3.

## Example

To sample and decode ten accepted outputs from the 80-qubit CNOT-native CCZ factory, run the following commands from the package root. This example uses Python 3.11 and a C++17 compiler and runs on CPU.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r decoders/ccz_common/requirements.txt

python sample.py circuits/ccz_preparation/CNOT_native/factory_80_3_4_df4.stim \
  --shots 10 --seed 1 --output samples.npz
python decode.py run samples.npz decoded.npz
```

For another circuit, use `python decode.py list` to find its path and requirements file. Some decoders require a CUDA 12 GPU on Linux or a Gurobi license.

For memory and surgery, `--shots` counts circuit samples and `decoded.npz` contains the logical observable predictions in `predictions`. For CCZ preparation, `--shots` counts accepted factory outputs and `decision` contains the chosen Pauli recovery for each output. In both cases, `resolved` indicates whether the decoder returned a correction.
