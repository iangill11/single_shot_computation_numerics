"""Named components of the receiver recovery. Each component owns its numerical state."""
from __future__ import annotations
from pathlib import Path
import sys
from types import FunctionType, ModuleType

from threading import RLock

_sections = {}
_loaded = set()
_load_lock = RLock()
_root = Path(__file__).resolve().parent


def section(name):
    def register(initializer):
        module = ModuleType(f"{__name__}.{name}")

        def lookup(attr):
            if not attr.startswith("__"):
                component(name)
                if attr in vars(module):
                    return vars(module)[attr]
            raise AttributeError(f"{module.__name__} has no attribute {attr!r}")

        module.__getattr__ = lookup
        _sections[name] = initializer, module
        sys.modules[module.__name__] = module
        return module
    return register


def component(name):
    initializer, module = _sections[name]
    with _load_lock:
        if name in _loaded:
            return module
        namespace = vars(module)
        initial = namespace.copy()
        namespace.update(__builtins__=__builtins__, component=component, native_source=native_source,
                         native_shared=native_shared, parameters=_root / "parameters")
        _loaded.add(name)
        try:
            FunctionType(initializer.__code__, namespace)()
            for value in tuple(namespace.values()):
                if isinstance(value, (type, FunctionType)) and value.__module__ == module.__name__:
                    value.__qualname__ = value.__name__
        except BaseException:
            _loaded.remove(name)
            namespace.clear()
            namespace.update(initial)
            raise
        return module


import hashlib
import os
import subprocess
import tempfile
from functools import lru_cache

@lru_cache(None)
def native_source(name):
    source = _root / ("search.cpp" if name.endswith(".cpp") else "messages.c")
    unit = ("#define UNIT_" + Path(name).stem + "\n").encode() + source.read_bytes()
    digest = hashlib.sha256(unit).hexdigest()[:20]
    cache = Path(tempfile.gettempdir()) / ("factory224-" + digest)
    cache.mkdir(exist_ok=True)
    output = cache / name
    if not output.is_file():
        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as tmp:
            tmp.write(unit)
        os.replace(tmp.name, output)
    return output

@lru_cache(None)
def native_shared(name):
    from decoders.ccz_common.factory_tools import cached
    import platform

    filename = name if Path(name).suffix else name + ".cpp"
    source = native_source(filename)
    if source.suffix == ".c":
        compiler, flags, libs = "cc", ["-O3", "-ffast-math", "-march=native"], ["-lm"]
    else:
        compiler, flags, libs = "c++", ["-O3", "-std=c++17"], []
        if source.stem in ("native_local", "fast_four"):
            flags.extend(["-include", "stddef.h"])
    args = [compiler, *flags, "-shared", "-fPIC"]
    fingerprint = hashlib.sha256(source.read_bytes() + repr((args, libs)).encode())
    if "-march=native" in flags:
        macros = subprocess.check_output([compiler, "-march=native", "-dM", "-E", "-x", "c", "-"], input=b"")
        fingerprint.update(macros)
    key = fingerprint.hexdigest()
    cache_name = f"{source.stem}-{platform.system()}-{platform.machine()}-{key}.so"

    def build(target):
        subprocess.run([*args, str(source), "-o", str(target), *libs], check=True)

    return str(cached(cache_name, build))


@section('catalog')
def catalog():
    global Catalog, ExactPhysics, INPUTS, OUT, PARENT, Path, RESULTS, hashlib, math, np, pickle, sparse, sys, words

    from pathlib import Path

    import hashlib

    import math

    import pickle

    import sys

    import numpy as np

    from scipy import sparse



    INPUTS = component('environment').INPUTS


    words = component('reduce_degrees').words

    ExactPhysics = component('physics').ExactPhysics


    class Catalog:

        def __init__(self):
            self.H = sparse.load_npz(INPUTS / 'H_joint_circuit.npz')
            self.T = sparse.load_npz(INPUTS / 'T_joint_response.npz')
            self.h = words(self.H.T)
            self.tags = words(self.T.T)
            banks = pickle.loads((INPUTS / 'categorical_fault_bank.pkl').read_bytes())
            origins = pickle.loads((INPUTS / 'joint_column_origins.pkl').read_bytes())
            self.offsets = {}
            offset = 0
            self.locations = []
            for name, bank in banks.items():
                self.offsets[name] = offset
                for j, location in enumerate(bank['locations']):
                    p = location['probability']
                    cost = -math.log(p / ((1 - p) * location['nonidentity_outcomes']))
                    self.locations.append(dict(stage=name, index=j, cost=cost))
                offset += len(bank['locations'])
            self.aliases = []
            for entries in origins:
                by_location = {}
                for stage, index, mask in entries:
                    location = self.offsets[stage] + index
                    item = (self.locations[location]['cost'], location, mask)
                    if location not in by_location or item < by_location[location]:
                        by_location[location] = item
                self.aliases.append(sorted(by_location.values())[:4])
            self.costs = np.array([v[0][0] for v in self.aliases])
            self.minimum_fault_cost = min((item['cost'] for item in self.locations))
            self.physics = ExactPhysics()
            self.by_h = {}
            for j, h in enumerate(self.h):
                self.by_h.setdefault(h, []).append(j)

        def assignment(self, groups):
            """Best mutually compatible individual locations for <=4 responses."""
            groups = sorted(map(int, groups), key=lambda j: (len(self.aliases[j]), j))
            best = [math.inf, None]
            floor = sum((self.aliases[g][0][0] for g in groups))

            def search(index, used, cost, events):
                if best[1] is not None and best[0] <= floor + 1e-12:
                    return
                if cost > best[0] + 1e-12:
                    return
                if index == len(groups):
                    if cost < best[0] - 1e-12 or (abs(cost - best[0]) <= 1e-12 and (best[1] is None or events < best[1])):
                        best[:] = (cost, list(events))
                    return
                group = groups[index]
                for value, location, mask in self.aliases[group]:
                    if location in used:
                        continue
                    search(index + 1, used | {location}, cost + value, events + [(location, mask, group)])
            search(0, set(), 0.0, [])
            return best

        def candidate(self, groups, known=0):
            cost, events = self.assignment(groups)
            if events is None:
                return None
            tag = 0
            for j in groups:
                tag ^= self.tags[j]
            value = self.physics.interpret(tag, known)
            if not value['admissible']:
                return None
            score = cost + value['postselection_rank'] * math.log(2)
            return dict(groups=list(map(int, groups)), events=events, fault_count=len(groups), physical_history_negative_log_odds=cost, source_X_Born_negative_log_probability=value['postselection_rank'] * math.log(2), negative_log_likelihood_up_to_common_constant=score, response_tag=tag, decision=value['decision'], best_conditional_fidelity=value['best_conditional_fidelity'])

@section('categorical_ip_worker')
def categorical_ip_worker():
    global _ORACLE, _SEED, os, solve_categorical_ip, time, warm_categorical_ip

    import os

    import time

    _ORACLE = None

    _SEED = None

    def warm_categorical_ip(seeded=False):
        global _ORACLE, _SEED
        if _ORACLE is None:
            CategoricalOracle = component('categorical_oracle').CategoricalOracle
            _ORACLE = CategoricalOracle()
        if seeded and _SEED is None:
            RareTailSeed = component('rare_tail_seed').RareTailSeed
            _SEED = RareTailSeed()
        return dict(ready=True, PID=os.getpid(), objective='individual_categorical_fault_history')

    def solve_categorical_ip(task):
        index, q, options, seconds = task[:4]
        options = options or {}
        warm_categorical_ip(bool(options.get('seeded')))
        if len(task) > 4:
            seconds = min(seconds, task[4] - time.monotonic() - 1)
        if seconds < 0.1:
            return dict(index=index, resolved=False, reason='CPU_queue_deadline')
        initial_bare = None
        seed_seconds = 0.0
        if options.get('seeded'):
            import numpy as np
            as_answer = component('rare_tail_seed').as_answer
            began = time.monotonic()
            seed = _SEED.propose(index, q)
            seed_seconds = time.monotonic() - began
            if seed is not None and seed['certified_MPE_recovery']:
                answer = as_answer(q, seed, _ORACLE.models.physics, _ORACLE.order)
                answer.update(index=index, total_seconds=seed_seconds, seed_seconds=seed_seconds)
                return answer
            if seed is not None:
                initial_bare = np.zeros(_ORACLE.b, np.uint8)
                initial_bare[np.argsort(_ORACLE.order)[np.asarray(seed['groups'], np.int64)]] = 1
        answer = _ORACLE.decode(index, q, seconds=seconds, initial_bare=initial_bare)
        answer['seed_seconds'] = seed_seconds
        bound = (_ORACLE.physical.limit + 1) * _ORACLE.physical.cat.minimum_fault_cost
        if answer.get('proved_global_individual_categorical_MPE') and answer['joint_history_cost'] >= bound - 1e-08:
            answer.update(proved_global_individual_categorical_MPE=False, proved_global_joint_history_optimal=False, proof_incomplete_reason='alias_limit_higher_order_bound_not_satisfied')
        return answer

@section('categorical_oracle')
def categorical_oracle():
    global Catalog, CategoricalOracle, GlobalChannelIP, HERE, INPUTS, Path, PhysicalAliases, lin, math, np, pickle, sys

    from pathlib import Path

    import math

    import pickle

    import sys

    import numpy as np



    Catalog = component('catalog').Catalog

    GlobalChannelIP = component('global_channel_ip').GlobalChannelIP

    INPUTS = component('environment').INPUTS

    lin = component('physics').lin

    class PhysicalAliases:

        def __init__(self, limit=32):
            self.cat = cat = Catalog()
            origins = pickle.loads((INPUTS / 'joint_column_origins.pkl').read_bytes())
            self.aliases = []
            for entries in origins:
                best = {}
                for stage, index, mask in entries:
                    location = cat.offsets[stage] + index
                    item = (cat.locations[location]['cost'], location, mask)
                    if location not in best or item < best[location]:
                        best[location] = item
                self.aliases.append(sorted(best.values())[:limit])
            self.limit = limit

        def assign(self, groups):
            from scipy.optimize import linear_sum_assignment
            groups = sorted(map(int, groups), key=lambda j: (len(self.aliases[j]), j))
            if len(groups) > self.limit:
                return (math.inf, None)
            if not groups:
                return (0.0, [])
            used = set()
            events = []
            floor = sum((self.aliases[g][0][0] for g in groups))
            cost = 0.0
            for group in groups:
                available = next((a for a in self.aliases[group] if a[1] not in used), None)
                if available is None:
                    break
                value, location, mask = available
                used.add(location)
                cost += value
                events.append((location, mask, group))
            if len(events) == len(groups) and abs(cost - floor) < 1e-12:
                return (cost, events)
            locations = sorted({location for group in groups for _, location, _ in self.aliases[group]})
            if len(locations) < len(groups):
                return (math.inf, None)
            columns = {location: j for j, location in enumerate(locations)}
            costs = np.full((len(groups), len(locations)), np.inf)
            masks = {}
            for row, group in enumerate(groups):
                for value, location, mask in self.aliases[group]:
                    column = columns[location]
                    costs[row, column] = value
                    masks[row, column] = mask
            try:
                rows, cols = linear_sum_assignment(costs)
            except ValueError:
                return (math.inf, None)
            events = [(locations[int(col)], masks[int(row), int(col)], groups[int(row)]) for row, col in zip(rows, cols)]
            return (float(costs[rows, cols].sum()), events)

    class CategoricalOracle(GlobalChannelIP):

        def __init__(self):
            super().__init__()
            self.physical = PhysicalAliases()
            self.order = np.asarray(self.base['merged_order'], np.int64)
            assert len(self.order) == self.b
            self.weights = self.physical.cat.costs[self.order]
            self.model.setObjective(self.weights @ self.e, self.GRB.MINIMIZE)
            self.model.update()

        def attest(self, answer, support):
            if not answer.get('resolved'):
                return answer
            groups = self.order[np.asarray(support, np.int64)]
            cost, events = self.physical.assign(groups)
            if events is None:
                answer.update(resolved=False, reason='physical_alias_assignment_not_found')
                return answer
            tag = 0
            for group in groups:
                tag ^= self.physical.cat.tags[int(group)]
            assert tag == answer['proposed_response_tag']
            group_cost = float(self.weights[np.asarray(support, np.int64)].sum())
            assert cost >= group_cost - 1e-08
            attained = abs(cost - group_cost) < 1e-08
            answer.update(physical_events=events, physical_fault_count=len(events), individual_categorical_negative_log_odds=cost, group_relaxation_negative_log_odds=group_cost, categorical_alias_bound_attained=attained, full_generator_LLR=cost, joint_history_cost=cost + answer['postselection_rank'] * math.log(2), categorical_history_valid=True, proved_context_optimal=answer.get('proved_context_optimal', False) and attained)
            if not attained and answer['optimization']['status_name'] == 'OPTIMAL':
                answer['optimization'] = dict(answer['optimization'], status_name='CATEGORICAL_ASSIGNMENT_GAP')
            return answer

        def candidate(self, index, q, bare, optimization):
            answer, sx = super().candidate(index, q, bare, optimization)
            if answer is not None:
                answer = self.attest(answer, np.flatnonzero(bare))
                if not answer['resolved']:
                    return (None, sx)
            return (answer, sx)

        def conditional(self, index, q, sx, seconds):
            solve = component('full_circuit_ip_oracle').solve
            answer = solve((index, q, sx, max(0.1, seconds), self.weights))
            if answer.get('resolved'):
                answer = self.attest(answer, answer['proposed_physical_generator_support'])
            return answer

        def decode(self, index, q, seconds=20.0, max_contexts=8, initial_bare=None):
            answer = super().decode(index, q, seconds, max_contexts, initial_bare=initial_bare)
            answer['proved_global_individual_categorical_MPE'] = bool(answer.get('proved_global_joint_history_optimal') and answer.get('categorical_history_valid'))
            answer['objective'] = 'Individual categorical physical history times exact source-X Born probability; no logical-class sums.'
            return answer

@section('categorical_response')
def categorical_response():
    global CategoricalResponseProposal, np, response_from_answer, sparse

    import numpy as np

    from scipy import sparse

    response_from_answer = component('physical_response_score').response_from_answer

    class CategoricalResponseProposal:

        def __init__(self, model, physical):
            import pymatching
            self.model = model
            self.physical = physical
            self.bare = model['bare_variables']
            self.order = np.asarray(model['merged_order'], np.int64)
            self.C = model['bare_to_augmented'][self.bare:].tocsr()
            self.weights = physical.cat.costs[self.order]
            assert np.all((np.diff(self.C.tocsc().indptr) == 1) | (np.diff(self.C.tocsc().indptr) == 2))
            self.matching = pymatching.Matching.from_check_matrix(self.C, weights=self.weights, faults_matrix=sparse.eye(self.bare, dtype=np.uint8, format='csc'), merge_strategy='smallest-weight')

        def propose(self, answer):
            response = response_from_answer(answer, self.model)
            response = response[:self.C.shape[0]]
            bare = np.asarray(self.matching.decode(response), np.uint8)
            assert np.array_equal(np.asarray(self.C @ bare).ravel() & 1, response)
            return bare

@section('complete_record_decoder')
def complete_record_decoder():
    global CompleteRecordDecoder, CompleteRecordModels, Counter, JointDecoder, OrderedDict, np, sys, time, word

    from collections import Counter, OrderedDict

    import sys

    import time

    import numpy as np

    CompleteRecordModels = component('complete_record_model').CompleteRecordModels

    JointDecoder = component('decoder').JointDecoder

    word = component('decoder').word

    class CompleteRecordDecoder:

        def __init__(self, tiers=('A',), max_hypotheses=4, progress=None, public_seed=False, max_contexts=8, template_name=None, require_history=False):
            MODEL = component('environment').MODEL
            self.models = CompleteRecordModels(None if template_name is None else MODEL / template_name)
            self.tiers = tuple(tiers)
            self.max_hypotheses = int(max_hypotheses)
            self.progress = progress
            self.contexts = OrderedDict()
            self.counts = Counter()
            self.receipts = []
            self.public_seed = bool(public_seed)
            self.seed_search = None
            self.max_contexts = int(max_contexts)
            self.require_history = bool(require_history)
            self.active_shot = None
            self.proposals = {}
            self.seconds = Counter()

        def context(self, syndrome):
            syndrome = int(syndrome)
            if syndrome in self.contexts:
                self.contexts.move_to_end(syndrome)
                return self.contexts[syndrome]
            model = self.models.model(syndrome)

            def propose(bits, converged, residual):
                tag = word(np.asarray(model['L'][:189] @ bits).ravel() & 1)
                sx = tag ^ self.active_shot.known_tag_shift & (1 << 189) - 1
                if sx == syndrome:
                    return
                weights = np.log1p(-model['rates']) - np.log(model['rates']) if self.require_history else model['cost_response_weights']
                score = float(weights @ bits)
                key = (residual, score)
                if sx not in self.proposals or key < self.proposals[sx]:
                    self.proposals[sx] = key
            context = JointDecoder(tiers=self.tiers, model=model, require_history=self.require_history, target_fn=lambda q: self.models.target(model, q), proposal_hook=propose)
            self.contexts[syndrome] = context
            while len(self.contexts) > self.max_contexts:
                self.contexts.popitem(last=False)
            return context

        def decode(self, shots):
            result = []
            for shot in shots:
                if shot.target & (1 << 637) - 1:
                    raise ValueError('Source and independently selected receiver preparations must have zero flags/metachecks')
                start = time.monotonic()
                self.active_shot = shot
                self.proposals = {}
                attempted = set()
                nodes = []
                answers = []
                pending = [0]
                if self.public_seed:
                    if self.seed_search is None:
                        LatentProposals = component('latent_proposals').LatentProposals
                        self.seed_search = LatentProposals()
                    seeds, events = self.seed_search.propose(shot, trials=1)
                    converged = {int(e['syndrome'], 16) for e in events if e['converged']}
                    pending = [s for s in seeds if s in converged]
                    if 0 not in pending:
                        pending.append(0)
                    self.counts['public_relaxation_seeds'] += len(converged)
                while pending and len(attempted) < self.max_hypotheses:
                    sx = pending.pop(0)
                    if sx in attempted:
                        continue
                    attempted.add(sx)
                    try:
                        context = self.context(sx)
                        answer = context.decode([shot])[0]
                    except ValueError as error:
                        if 'zero-row' not in str(error):
                            raise
                        nodes.append(dict(source_syndrome=hex(sx), resolved=False, reason='inconsistent_conditional_hypothesis'))
                        answer = dict(resolved=False)
                    else:
                        node = dict(source_syndrome=hex(sx), quantum_random_bits=context.m['quantum_random_bits'], resolved=answer['resolved'], stages=context.receipts[-1]['stages'])
                        nodes.append(node)
                        if answer['resolved']:
                            answer.update(conditional_source_syndrome=sx, observed_source_X_in_BP=True, source_X_candidate_veto_used=False, conditional_quantum_random_bits=context.m['quantum_random_bits'])
                            answers.append(answer)
                    pool = [s for s in self.proposals if s not in attempted]
                    pool.sort(key=lambda s: (self.proposals[s], s))
                    if answers:
                        best = min((a['proposal_LLR_plus_postselection_cost'] for a in answers))
                        pool = [s for s in pool if self.proposals[s][1] < best]
                    pending = list(dict.fromkeys(pool + [s for s in pending if s not in attempted]))
                if answers:
                    best = min(answers, key=lambda a: a['proposal_LLR_plus_postselection_cost'])
                    best.update(conditional_hypotheses_examined=len(attempted), ml_certified=False)
                    result.append(best)
                    self.counts['resolved'] += 1
                else:
                    result.append(dict(resolved=False, reason='complete_record_hierarchy_deferred', conditional_hypotheses_examined=len(attempted)))
                    self.counts['unresolved'] += 1
                self.counts['shots'] += 1
                self.counts['conditional_hypotheses'] += len(attempted)
                self.seconds['decode'] += time.monotonic() - start
                receipt = dict(record=self.counts['shots'] - 1, nodes=nodes, resolved=result[-1]['resolved'])
                self.receipts.append(receipt)
                if len(self.receipts) > 128:
                    del self.receipts[:-128]
                if self.progress:
                    self.progress(receipt)
            return result

        def stats(self):
            return dict(
                counts=dict(self.counts),
                seconds=dict(self.seconds),
                receipts=list(self.receipts),
                conditional_BP_contexts=len(self.contexts),
                public_record_hypothesis_initialization=self.public_seed,
                context_cache_limit=self.max_contexts,
                maximum_hypotheses=self.max_hypotheses,
                full_history_convergence_required=self.require_history,
                maximum_unsplit_check_degree=max((int(np.diff(c.H.indptr).max()) for c in self.contexts.values()), default=0),
                maximum_unsplit_variable_degree=max((int(np.diff(c.H.tocsc().indptr).max()) for c in self.contexts.values()), default=0),
            )

@section('complete_record_model')
def complete_record_model():
    global CACHE, CompleteRecordModels, ExactPhysics, MODEL, OrderedDict, Path, RESULTS, Section, affine_support, bits, each, geometry, hashlib, json, matrix, np, pair_reduce, pickle, product, rank, restore_native, sparse, time, two_row_reduce, words, zero_dependent

    from pathlib import Path

    from collections import OrderedDict

    import hashlib

    import json

    import pickle

    import time

    import numpy as np

    from scipy import sparse

    MODEL = component('environment').MODEL


    ExactPhysics = component('physics').ExactPhysics

    Section = component('physics').Section

    bits = component('physics').bits

    words = component('reduce_degrees').words

    matrix = component('reduce_degrees').matrix

    product = component('reduce_degrees').product

    geometry = component('reduce_degrees').geometry

    pair_reduce = component('reduce_degrees').pair_reduce

    zero_dependent = component('reduce_degrees').zero_dependent

    two_row_reduce = component('reduce_degrees').two_row_reduce

    rank = component('reduce_degrees').rank

    each = component('reduce_degrees').each

    restore_native = component('reduce_degrees').restore_native

    CACHE = MODEL / 'complete_record_template.pkl'

    def affine_support(engine, syndrome):
        quantum_rank, conditions, _, _ = engine.compile(int(syndrome))
        basis = {}
        for row, sign in conditions:
            value = int(row)
            target = int(sign)
            while value:
                p = value.bit_length() - 1
                if p not in basis:
                    basis[p] = (value, target)
                    break
                other, b = basis[p]
                value ^= other
                target ^= b
            if not value:
                assert target == 0
        origin = 0
        for p in sorted(basis):
            w, b = basis[p]
            if (w & origin).bit_count() & 1 ^ b:
                origin ^= 1 << p
        vectors = []
        for j in range(len(engine.H)):
            if j in basis:
                continue
            value = 1 << j
            for p in sorted(basis):
                w, _ = basis[p]
                if (w & value).bit_count() & 1:
                    value ^= 1 << p
            vectors.append(value)
        assert len(vectors) == quantum_rank
        assert all(((w & origin).bit_count() & 1 == b for w, b in conditions))
        assert all((not (w & v).bit_count() & 1 for w, _ in conditions for v in vectors))
        return (origin, vectors)

    class CompleteRecordModels:

        def __init__(self, path=None):
            path = CACHE if path is None else Path(path)
            self.m = pickle.loads(path.read_bytes())
            self.physics = ExactPhysics()
            self.cache = OrderedDict()
            self.template_hash = hashlib.sha256(path.read_bytes()).hexdigest()

        def model(self, syndrome):
            syndrome = int(syndrome)
            if syndrome in self.cache:
                self.cache.move_to_end(syndrome)
                return self.cache[syndrome]
            origin, vectors = affine_support(self.physics.engine, syndrome)
            m = self.m
            public = m['public_rows']
            n = m['H'].shape[1]
            r = len(vectors)
            nb = 56
            extended = product(m['phase_extension'], matrix([origin] + vectors, len(self.physics.engine.H)).T).tocsc()
            expanded = []
            for j in range(extended.shape[1]):
                expanded.append(sum((1 << int(k) for k in extended.indices[extended.indptr[j]:extended.indptr[j + 1]])))
            origin, vectors = (expanded[0], expanded[1:])
            b = matrix(vectors, nb).T.tocsr()
            raw_q = sparse.vstack([sparse.csr_matrix((1846 + 189, r), dtype=np.uint8), b], format='csr')
            q = product(m['template_public_transform'], raw_q)
            q = sparse.vstack([q, sparse.csr_matrix((m['H'].shape[0] - public, r), dtype=np.uint8)], format='csr')
            h = sparse.hstack([m['H'], q], format='csr')
            result = dict(m, H=h, L=sparse.hstack([m['L'], sparse.csr_matrix((260, r), dtype=np.uint8)], format='csr'), rates=np.r_[m['rates'], np.full(r, 0.5)], cost_response_weights=np.r_[m['cost_response_weights'], np.zeros(r)], quantum_random_bits=r, conditional_source_syndrome=syndrome, phase_affine_origin=origin, phase_affine_basis=vectors, model_SHA256=hashlib.sha256((self.template_hash + ':' + hex(syndrome)).encode()).hexdigest(), assert_complete_record=True)
            self.cache[syndrome] = result
            while len(self.cache) > 16:
                self.cache.popitem(last=False)
            return result

        def target(self, model, shot):
            sx = model['conditional_source_syndrome'] ^ shot.known_tag_shift & (1 << 189) - 1
            beta = shot.known_tag_shift >> 189 & (1 << 56) - 1
            outcome = getattr(shot, 'source_X_outcome', 0)
            shift = beta ^ outcome
            phase = model['phase_affine_origin'] ^ shift
            return int(shot.target) | sx << 1846 | phase << 1846 + 189

@section('cpu_paired_front')
def cpu_paired_front():
    global CPUCertifiedFront, CompleteRecordModels, ExactPhysics, JointDecoder, Path, Presentation, RESULTS, argparse, gzip, hashlib, json, np, pickle, random, time, vector, word

    from pathlib import Path

    import argparse

    import gzip

    import hashlib

    import json

    import pickle

    import random

    import time

    import numpy as np


    CompleteRecordModels = component('complete_record_model').CompleteRecordModels

    JointDecoder = component('decoder').JointDecoder

    vector = component('decoder').vector

    word = component('decoder').word

    ExactPhysics = component('physics').ExactPhysics

    class Presentation:

        def __init__(self, name, iterations=12, retain_response=False):
            self.models = CompleteRecordModels(None if name is None else parameters / name)
            self.m = self.models.model(0)
            self.context = JointDecoder(tiers=(), model=self.m, target_fn=lambda q: self.models.target(self.m, q))
            self.iterations = iterations
            self.retain_response = bool(retain_response)
            self.alpha = self.context.g['_schedule_alpha'](iterations, 0.95, 4.0)

        def solve(self, q, seed):
            raw = vector(self.models.target(self.m, q), self.m['public_rows'])
            public = np.asarray(self.m['public_transform'] @ raw).ravel() & 1
            rhs = np.r_[public, np.zeros(self.m['H'].shape[0] - len(public), np.uint8)]
            conv, res, llr = self.context.g['_call_bp'](rhs, self.context.channel, self.iterations, self.alpha, int(seed))
            if not conv:
                return dict(resolved=False, residual=int(res))
            bits = (llr < 0).astype(np.uint8)
            assert np.array_equal(np.asarray(self.m['H'][:len(public)] @ bits).ravel() & 1, public)
            tag = word(np.asarray(self.m['L'] @ bits).ravel() & 1)
            value = self.context.physics.interpret(tag, q.known_tag_shift)
            assert value['admissible']
            answer = dict(resolved=True, decision=value['decision'], response_tag=tag)
            if self.retain_response:
                answer['proposed_GARI_response_bytes'] = np.packbits(bits[self.m['bare_variables']:], bitorder='little').tobytes()
            return answer

    class CPUCertifiedFront:

        def __init__(self, iterations=12):
            MPERecoveryCertificate = component('stronger_certificate').StrongMPERecoveryCertificate
            CategoricalResponseProposal = component('categorical_response').CategoricalResponseProposal
            self.first = Presentation('complete_record_template_native_receiver.pkl', iterations, True)
            self.second = Presentation(None, iterations, True)
            self.certificate = MPERecoveryCertificate()
            self.proposal = CategoricalResponseProposal(self.first.m, self.certificate.physical)

        def checked(self, q, answer):
            if not answer['resolved']:
                return answer
            bare = self.proposal.propose(answer)
            groups = self.proposal.order[np.flatnonzero(bare)]
            proof = self.certificate.certify(q, groups)
            assert proof.get('decision', answer['decision']) == answer['decision']
            if proof['certified_MPE_recovery']:
                return dict(resolved=True, decision=answer['decision'], stage='finite4_MPE_recovery_CPU', certified_MPE_recovery=True, proof=proof)
            return dict(answer, best_known_history=proof, best_known_groups=list(map(int, groups)))

        def solve(self, q, index):
            first = self.checked(q, self.first.solve(q, 2410180000 + int(index) % 10000000))
            if first.get('certified_MPE_recovery'):
                return first
            second = self.checked(q, self.second.solve(q, 3410180000 + int(index) % 10000000))
            if second.get('certified_MPE_recovery'):
                return second
            if first['resolved'] and second['resolved'] and (first['decision'] == second['decision']):
                best = min([first, second], key=lambda a: a.get('best_known_history', {}).get('joint_history_cost', float('inf')))
                return dict(best, stage='paired_CPU_BP', paired_agreement=True)
            return dict(resolved=False, stage='paired_CPU_BP_deferred', presentations=[first, second])

@section('cpu_pipeline')
def cpu_pipeline():
    global Counter, HERE, MODEL, Path, _DEEP, _ENGINE, _FRONT, _LOCAL, _LOCAL_MODE, _LOCAL_SEPARABLE, _RECOMB, augment, concurrent, gzip, hashlib, json, multiprocessing, np, pickle, shard, sys, time

    from pathlib import Path

    from collections import Counter

    import concurrent.futures, gzip, hashlib, json, multiprocessing, pickle, sys, time

    import numpy as np



    MODEL = component('environment').MODEL

    _ENGINE = _FRONT = _DEEP = _RECOMB = _LOCAL = None

    _LOCAL_MODE = 'off'

    _LOCAL_SEPARABLE = False


    def augment(q, answer):
        if answer.get('certified_MPE_recovery'):
            return answer
        pool = _RECOMB.propose(q, answer)
        if not pool:
            return answer
        best = min(pool, key=lambda a: a['score'])
        return dict(resolved=True, decision=best['decision'], stage=answer.get('stage', 'CPU_hierarchy') if best['recombination'] == 'original' else 'CPU_likelihood_recombination', certified_MPE_recovery=best['certified_MPE_recovery'], joint_history_cost=best['score'], physical_faults=best['proof']['physical_faults'], groups=best['groups'], proof=best['proof'])

    def shard(task):
        lane, queries = task
        counts = Counter()
        rows = []
        pending = []
        details = {}
        certified_cache = {}
        began = time.perf_counter()
        for index, q in queries:
            a = None
            qkey = (q.target, q.known_tag_shift)
            cached = certified_cache.get(qkey)
            if cached is not None:
                d, route, certified = cached
                counts['runtime_certified_cache'] += 1
                counts['certified_MPE_recovery'] += 1
                rows.append((index, d, route, True))
                continue
            if _LOCAL is not None:
                local = _LOCAL.solve(q)
                if not local['resolved'] and _LOCAL_SEPARABLE:
                    local = _LOCAL.solve_separable(q)
                if local['resolved'] and (local['certified_MPE_recovery'] or _LOCAL_MODE == 'fast'):
                    d = local['decision']
                    certified = local['certified_MPE_recovery']
                    route = ('local_separable_native_history_' if local['stage'] == 'local_separable_native_history' else 'local_native_history_') + ('certified' if certified else 'approximate')
                    counts[route] += 1
                    counts['certified_MPE_recovery'] += bool(certified)
                    if certified:
                        certified_cache[qkey] = (d, route, True)
                    rows.append((index, d, route, bool(certified)))
                    details[index] = local
                    continue
            a = _ENGINE.solve(q)
            if a['resolved']:
                d = a['decision']
                route = 'categorical_MPE3'
                certified = a['certified_against_all_higher_fault_orders']
                if not certified:
                    proof = _FRONT.certificate.certify(q, a['groups'])
                    certified = proof['certified_MPE_recovery']
            else:
                a = _FRONT.solve(q, index)
                if a['resolved']:
                    a = augment(q, a)
                    d = a['decision']
                    route = a['stage']
                    certified = a.get('certified_MPE_recovery', False)
                else:
                    pool = [augment(q, b) for b in a.get('presentations', []) if b.get('resolved')]
                    deep = _DEEP.decode([q])[0]
                    if deep['resolved']:
                        deep = dict(deep, stage='CPU_complete_record_hierarchy', decision=deep['logical_X_recovery'] | deep['logical_Z_recovery'] << 3)
                        pool.append(augment(q, deep))
                    if pool:
                        a = min(pool, key=lambda b: b.get('joint_history_cost', float('inf')))
                        d = a['decision']
                        route = a['stage']
                        certified = a.get('certified_MPE_recovery', False)
                    else:
                        d = -1
                        route = 'deferred'
                        certified = False
                        pending.append((index, q))
                if a.get('groups') is not None or a.get('proof') is not None:
                    details[index] = a
            if d >= 0 and index not in details:
                details[index] = a
            if certified:
                certified_cache[qkey] = (d, route, True)
            counts[route] += 1
            counts['certified_MPE_recovery'] += bool(certified)
            rows.append((index, d, route, bool(certified)))
        return dict(lane=lane, rows=rows, counts=dict(counts), pending=pending, details=details, seconds=time.perf_counter() - began)

@section('css_hook_front')
def css_hook_front():
    global BpDecoder, HistoryNormalizer, LocalHistoryFront, MPERecoveryCertificate, Path, PhysicalAliases, argparse, decode, gzip, hashlib, json, np, pickle, product, propose, refine_large_history, rref, solve_parity_ip, sparse, time

    from pathlib import Path

    from itertools import product

    import argparse, gzip, hashlib, json, pickle, time

    import numpy as np

    from scipy import sparse

    from decoders.shared.parity_ip import solve_parity_ip

    from ldpc import BpDecoder

    PhysicalAliases = component('categorical_oracle').PhysicalAliases

    HistoryNormalizer = component('history_normalize').HistoryNormalizer

    LocalHistoryFront = component('local_history_front').LocalHistoryFront

    MPERecoveryCertificate = component('mpe_recovery_certificate').MPERecoveryCertificate

    rref = component('osd1_canonical_candidates').rref

    def propose(cat, b, kind, target, seconds, stern_seconds=0.0):
        began = time.monotonic()
        F = LocalHistoryFront
        mask = (1 << 140) - 1 << 38 if kind == 'x' else (1 << 38) - 1 | (1 << 140) - 1 << 178
        by_h = {}
        for g, (h, t) in enumerate(zip(cat.h, cat.tags)):
            if t & (1 << 189) - 1 or t >> 189 & (1 << 56) - 1:
                continue
            local = F.local(h, b)
            if not local or local & ~mask:
                continue
            raw = (local & (1 << 38) - 1) << 637 + 38 * b | (local >> 38 & (1 << 140) - 1) << 782 + 140 * b | local >> 178 << 1314 + 140 * b
            if raw != h:
                continue
            by_h.setdefault(local, []).append(g)
        signatures = list(by_h)
        groups = [min(by_h[h], key=lambda g: (cat.costs[g], g)) for h in signatures]
        rows = []
        cols = []
        for j, v in enumerate(signatures):
            while v:
                i = (v & -v).bit_length() - 1
                v &= v - 1
                rows.append(i)
                cols.append(j)
        h = sparse.csr_matrix((np.ones(len(rows), np.uint8), (rows, cols)), shape=(318, len(groups)))
        used = np.flatnonzero(np.diff(h.indptr))
        h = h[used].tocsr()
        rhs = np.asarray([target >> int(i) & 1 for i in used], np.uint8)
        if target & ~sum((1 << int(i) for i in used)):
            return ([], dict(block=b, kind=kind, reason='outside_pure_CSS_column_span_support', seconds=time.monotonic() - began))
        weights = cat.costs[groups]
        n = len(groups)
        found = {}
        bp_receipts = []
        stern_receipt = None

        def accept(x, label):
            x = np.asarray(x, np.uint8)
            if not np.array_equal(np.asarray(h @ x).ravel() & 1, rhs):
                return
            ids = tuple((int(j) for j in np.flatnonzero(x)))
            cost = float(weights[list(ids)].sum())
            if ids not in found:
                found[ids] = dict(indices=ids, cost=cost, label=label)
        if not target:
            accept(np.zeros(n, np.uint8), 'zero')
        else:
            for schedule, iterations in [('parallel', 100), ('serial', 200), ('parallel', 1000)]:
                dec = BpDecoder(h, error_channel=(1 / (1 + np.exp(weights))).tolist(), max_iter=iterations, bp_method='minimum_sum', ms_scaling_factor=0.8, schedule=schedule, omp_thread_count=1, input_vector_type='syndrome')
                x = np.asarray(dec.decode(rhs), np.uint8)
                accept(x, 'BP_' + schedule + str(iterations))
                llr = np.nan_to_num(np.asarray(dec.log_prob_ratios, float), nan=0.0, posinf=1000000.0, neginf=-1000000.0)
                permutation = np.argsort(llr, kind='stable')
                pivots, rr = rref(h, rhs, permutation)
                base = np.zeros(n, np.uint8)
                base[pivots] = [s for _, s in rr]
                packed = np.asarray([np.frombuffer(v.to_bytes((n + 7) // 8, 'little'), np.uint8) for v, _ in rr])
                matrix = np.unpackbits(packed, axis=1, bitorder='little')[:, :n]
                signed = weights[permutation] * (1.0 - 2 * base.astype(float))
                costs = np.asarray(matrix.T @ signed[pivots]).ravel() + signed
                costs[pivots] = np.inf
                costs = np.r_[costs + float(weights[permutation] @ base), float(weights[permutation] @ base)]
                for j in np.argsort(costs, kind='stable')[:128]:
                    if not np.isfinite(costs[j]):
                        continue
                    xx = base.copy()
                    if j < n:
                        xx[pivots] ^= matrix[:, j]
                        xx[j] ^= 1
                    original = np.zeros(n, np.uint8)
                    original[permutation] = xx
                    accept(original, 'OSD1_' + schedule + str(iterations))
                bp_receipts.append(dict(schedule=schedule, iterations=iterations, converged=bool(dec.converge), best=min((a['cost'] for a in found.values()), default=None)))
            if stern_seconds and min((len(a['indices']) for a in found.values()), default=999) > 4:
                solve = component('stern_native').solve
                candidates, stern_receipt = solve(h, rhs, weights, seconds=stern_seconds, stop_at_faults=6)
                for a in candidates:
                    x = np.zeros(n, np.uint8)
                    x[a['indices']] = 1
                    accept(x, 'Stern_native')
            if seconds and min((len(a['indices']) for a in found.values()), default=999) > 4:
                full = sparse.hstack([h.astype(float), -2 * sparse.eye(h.shape[0])], format='csc')
                upper = np.r_[np.ones(n), np.ceil(np.diff(h.indptr) / 2)]
                result = solve_parity_ip(np.r_[weights, np.zeros(h.shape[0])], upper,
                                         full, rhs.astype(float), h.shape[0], seconds)
                if result.values is not None:
                    accept(np.rint(result.values[:n]), 'Gurobi_IP')
                ip = dict(solver='Gurobi', status=result.status, bound=result.lower_bound,
                          gap=result.relative_gap)
            else:
                ip = None
        ranked = sorted(found.values(), key=lambda a: (a['cost'], a['indices']))[:12]
        proposals = []
        for a in ranked:
            choices = [sorted(by_h[signatures[j]], key=lambda g: (cat.costs[g], g)) for j in a['indices']]
            beam = [((), 0, 0.0)]
            for options in choices:
                unique = {}
                for gs, tag, cost in beam:
                    for g in options:
                        tt = tag ^ cat.tags[g]
                        cc = cost + float(cat.costs[g])
                        gg = gs + (g,)
                        if tt not in unique or cc < unique[tt][2]:
                            unique[tt] = (gg, tt, cc)
                beam = sorted(unique.values(), key=lambda a: (a[2], a[0]))[:64]
            proposals += beam
        unique = {}
        for gs, t, c in proposals:
            if t not in unique or c < unique[t][2]:
                unique[t] = (gs, t, c)
        proposals = sorted(unique.values(), key=lambda a: (a[2], a[0]))[:24]
        receipt = dict(block=b, kind=kind, shape=h.shape, target_weight=target.bit_count(), BP=bp_receipts, IP=ip if target else None, Stern=stern_receipt, best_faults=min((len(a[0]) for a in proposals), default=None), lists=len(proposals), seconds=time.monotonic() - began)
        print(json.dumps(dict(stage='CSS_COMPONENT', **receipt)), flush=True)
        return (proposals, receipt)

    def decode(q, physical=None, seconds=0.0, stern_seconds=120.0, output=None):
        began = time.monotonic()
        physical = physical or PhysicalAliases(limit=512)
        normalizer = HistoryNormalizer(physical)
        certificate = MPERecoveryCertificate(physical)
        cat = physical.cat
        out = Path(output) if output else None
        if out:
            out.mkdir(exist_ok=True, parents=True)
        lists = []
        receipts = []
        for b in range(3):
            target = LocalHistoryFront.local(q.target, b)
            for kind in ['x', 'z']:
                mask = (1 << 140) - 1 << 38 if kind == 'x' else (1 << 38) - 1 | (1 << 140) - 1 << 178
                proposals, receipt = propose(cat, b, kind, target & mask, seconds, stern_seconds)
                lists.append(proposals)
                receipts.append(receipt)
                if out:
                    (out / 'components.json').write_text(json.dumps(dict(receipts=receipts, lists=lists), indent=2) + """
""")
        beam = [((), 0, 0.0)]
        for options in lists:
            rows = {}
            for aa in beam:
                for bb in options:
                    gs = aa[0] + bb[0]
                    t = aa[1] ^ bb[1]
                    c = aa[2] + bb[2]
                    if t not in rows or c < rows[t][2]:
                        rows[t] = (gs, t, c)
            beam = sorted(rows.values(), key=lambda a: (a[2], a[0]))[:256]
        answers = []
        for gs, tag, cost in beam:
            folded, steps = normalizer.simplify(gs, max_seconds=0.5)
            proof = certificate.certify(q, folded)
            if 'joint_history_cost' in proof:
                answers.append(dict(groups=folded, proof=proof, normalization=steps))
        result = dict(global_mpe_certified=False, receipts=receipts, answers=answers, seconds=time.monotonic() - began, best=min(answers, key=lambda a: (a['proof']['joint_history_cost'], a['groups'])) if answers else None)
        return result

    def refine_large_history(q, baseline, physical=None, minimum_faults=20, stern_seconds=120.0):
        """Refine a candidate using native groups."""
        physical = physical or PhysicalAliases(limit=512)
        certificate = MPERecoveryCertificate(physical)
        groups, normalization = HistoryNormalizer(physical).simplify(baseline['groups'], max_seconds=1.0)
        proof = certificate.certify(q, groups)
        if 'joint_history_cost' not in proof:
            raise ValueError('Initial correction must reproduce the full detector record')
        old = dict(groups=groups, proof=proof, normalization=normalization, method='normalized_baseline')
        if proof['physical_faults'] < minimum_faults:
            return dict(best=old, structural_search_activated=False, global_mpe_certified=False)
        proposal = decode(q, physical=physical, stern_seconds=stern_seconds)
        choices = [old] + ([dict(proposal['best'], method='CSS_native_Stern')] if proposal['best'] else [])
        return dict(best=min(choices, key=lambda a: (a['proof']['joint_history_cost'], a['proof']['decision'], a['groups'])), structural_search_activated=True, global_mpe_certified=False, structural_receipts=proposal['receipts'])

@section('data_response_recombination')
def data_response_recombination():
    global BlockDataLookup, CategoricalResponseProposal, DataResponseRecombination, R, bits, lin, np, os, response_from_answer

    import os

    import numpy as np

    R = component('physics').R

    bits = component('physics').bits

    lin = component('physics').lin

    response_from_answer = component('physical_response_score').response_from_answer

    CategoricalResponseProposal = component('categorical_response').CategoricalResponseProposal

    class BlockDataLookup:
        """One shared local index and memo for three identical B35 blocks."""

        def __init__(self, check, max_weight=3):
            assert max_weight in (3, 4) and check.shape == (420, 630)
            self.max_weight = max_weight
            self.local = list(map(bits, check[:140, :210].T))
            for b in range(3):
                assert np.array_equal(check[140 * b:140 * (b + 1), 210 * b:210 * (b + 1)], check[:140, :210])
            self.columns = list(map(bits, check.T))
            self.pairs = {0: ()}
            self.cache = {}
            for j, s in enumerate(self.local):
                self.pairs.setdefault(s, (j,))
            for j, s in enumerate(self.local):
                for k, t in enumerate(self.local[:j]):
                    self.pairs.setdefault(s ^ t, (k, j))
            self.native = None
            if not os.environ.get('LP224_DATA_LOOKUP_PYTHON'):
                NativeDataLookup = component('native_data_lookup').NativeDataLookup
                self.native = NativeDataLookup(self.local, self.pairs, self.max_weight)

        def block(self, target):
            if target in self.cache:
                return self.cache[target]
            found = self.pairs.get(target)
            if found is not None:
                self.cache[target] = found
                return found
            if self.native is not None:
                found = self.native.find(target)
                self.cache[target] = found
                return found
            found = None
            if found is None:
                for j, s in enumerate(self.local):
                    other = self.pairs.get(target ^ s)
                    if other is not None:
                        found = tuple(sorted((j,) + other))
                        break
            if found is None and self.max_weight >= 4:
                for s, support in self.pairs.items():
                    other = self.pairs.get(target ^ s)
                    if other is not None:
                        found = tuple(sorted(set(support) ^ set(other)))
                        break
            self.cache[target] = found
            return found

        def decode(self, syndrome):
            result = []
            mask = (1 << 140) - 1
            for b in range(3):
                found = self.block(int(syndrome) >> 140 * b & mask)
                if found is None:
                    return None
                result.extend((210 * b + j for j in found))
            value = 0
            for j in result:
                value ^= self.columns[j]
            assert value == syndrome
            return result

    class DataResponseRecombination:

        def __init__(self, model, certificate, max_data_weight=3):
            self.model = model
            self.certificate = certificate
            self.proposal = CategoricalResponseProposal(model, certificate.physical)
            cat = certificate.physical.cat
            keys = {(h, t): j for j, (h, t) in enumerate(zip(cat.h, cat.tags))}
            inverse = np.argsort(self.proposal.order)
            C = self.proposal.C.tocsc()
            self.point_rows = {}
            self.masks = {}
            bare = model['bare_variables']
            for axis, checks, grades, hs, ts, block in [('X', R['HZ'], R['carried_Z'], 782, 254, 'ebarX'), ('Z', R['HX'], R['carried_X'], 1314, 257, 'ebarZ')]:
                rows = []
                for h, t in zip(map(bits, checks.T), map(bits, grades.T)):
                    group = keys[h << hs, t << ts]
                    j = int(inverse[group])
                    rr = C.indices[C.indptr[j]:C.indptr[j + 1]]
                    assert len(rr) == 1
                    rows.append(int(rr[0]))
                sl = model['col_blocks'][block]
                low, high = (sl.start - bare, sl.stop - bare)
                assert all((low <= j < high for j in rows))
                self.point_rows[axis] = rows
                self.masks[axis] = (1 << high - low) - 1 << low
            self.x = BlockDataLookup(R['HZ'], max_data_weight)
            self.z = BlockDataLookup(R['HX'], max_data_weight)
            self.width = self.proposal.C.shape[0]

        def evaluate(self, q, response):
            answer = {'proposed_GARI_response_bytes': int(response).to_bytes((self.width + 7) // 8, 'little')}
            bare = self.proposal.propose(answer)
            groups = self.proposal.order[np.flatnonzero(bare)]
            proof = self.certificate.certify(q, groups)
            if 'joint_history_cost' not in proof:
                return None
            return dict(resolved=True, decision=proof['decision'], groups=list(map(int, groups)), score=proof['joint_history_cost'], certified_MPE_recovery=proof['certified_MPE_recovery'], proof=proof)

        def propose(self, q, answer):
            if 'proposed_GARI_response_bytes' in answer or 'proposed_GARI_word' in answer:
                raw = response_from_answer(answer, self.model)
            else:
                bare = np.zeros(self.proposal.bare, np.uint8)
                bare[np.asarray(answer['proposed_physical_generator_support'], np.int64)] = 1
                raw = np.asarray(self.proposal.C @ bare).ravel() & 1
            original = int.from_bytes(np.packbits(raw, bitorder='little').tobytes(), 'little')
            variants = [('original', original)]
            replacements = {}
            point_masks = {}
            for axis, lookup, checks in [('X', self.x, R['HZ']), ('Z', self.z, R['HX'])]:
                columns = list(map(bits, checks.T))
                representatives = {}
                for qi, row in enumerate(self.point_rows[axis]):
                    representatives.setdefault(row, qi)
                syndrome = 0
                mask = 0
                for row, qi in representatives.items():
                    mask |= 1 << row
                    if original >> row & 1:
                        syndrome ^= columns[qi]
                point_masks[axis] = mask
                support = lookup.decode(syndrome)
                if support is None:
                    continue
                word = 0
                for j in support:
                    word ^= 1 << self.point_rows[axis][j]
                replacements[axis] = word
                variants.append(('data_' + axis, original & ~mask | word))
            if len(replacements) == 2:
                variants.append(('data_XZ', original & ~(point_masks['X'] | point_masks['Z']) | replacements['X'] | replacements['Z']))
            candidates = []
            seen = set()
            for route, response in variants:
                if response in seen:
                    continue
                seen.add(response)
                proof = answer.get('best_known_history', {})
                if route == 'original' and 'joint_history_cost' in proof and ('best_known_groups' in answer):
                    candidate = dict(resolved=True, decision=proof['decision'], groups=answer['best_known_groups'], score=proof['joint_history_cost'], certified_MPE_recovery=proof['certified_MPE_recovery'], proof=proof)
                else:
                    candidate = self.evaluate(q, response)
                if candidate is not None:
                    candidates.append(dict(candidate, recombination=route))
            return candidates

@section('decoder')
def decoder():
    global Counter, ExactPhysics, JointDecoder, MODEL, REFERENCE, Section, hashlib, json, math, np, pickle, sparse, time, vector, word

    from collections import Counter

    import hashlib, json, math, pickle, time

    import numpy as np

    from scipy import sparse

    MODEL = component('environment').MODEL


    ExactPhysics = component('physics').ExactPhysics

    Section = component('physics').Section

    def word(v):
        return int.from_bytes(np.packbits(np.asarray(v, np.uint8), bitorder='little').tobytes(), 'little')

    def vector(v, n):
        return np.unpackbits(np.frombuffer(int(v).to_bytes((n + 7) // 8, 'little'), np.uint8), bitorder='little')[:n]

    class JointDecoder:

        def __init__(self, tiers=('A', 'C', 'D'), progress=None, require_history=False, model_name='circuit_gari_balanced.pkl', model=None, target_fn=None, proposal_hook=None):
            began = time.monotonic()
            self.model_path = MODEL / model_name
            self.m = pickle.loads(self.model_path.read_bytes()) if model is None else dict(model)
            self.target_fn = target_fn or (lambda q: q.target)
            self.proposal_hook = proposal_hook
            self.public_rows = int(self.m['public_rows'])
            if 'bp_H' not in self.m:
                self.m.update(bp_H=self.m['H'], bp_L=self.m['L'], bp_rates=self.m['rates'], bp_row_source=np.arange(self.m['H'].shape[0], dtype=np.int64), completion_rows=np.zeros(0, np.int64), completion_columns=np.zeros(0, np.int64))
            self.H = self.m['bp_H']
            self.L = self.m['bp_L']
            self.n = self.H.shape[1]
            self.physics = ExactPhysics()
            self.tiers = tuple(tiers)
            self.progress = progress
            self.require_history = bool(require_history)
            self.completion_rows = self.m['completion_rows']
            self.completion_columns = self.m['completion_columns']
            self.relevant = np.setdiff1d(np.arange(self.public_rows), self.completion_rows)
            self.zero_public_rows = np.flatnonzero(np.diff(self.m['H'][:self.public_rows].indptr) == 0)
            self.complete = Section(self.m['H'][self.completion_rows][:, self.completion_columns].toarray())
            assert len(self.complete.basis) == len(self.completion_rows)
            assert self.m['L'][:, self.completion_columns].nnz == 0
            assert self.m['H'][self.relevant][:, self.completion_columns].nnz == 0
            self.counts = Counter()
            self.receipts = []
            self.seconds = Counter()
            libraries = component('memory_cpu').libraries
            reference = component('memory_cpu').reference
            libraries()
            g, self.ensemble_sha256 = reference()
            self.g = g
            rates = self.m['bp_rates']
            self.channel = np.ascontiguousarray(np.log1p(-rates) - np.log(rates), np.float32)
            cfg = g['GariPipelineConfig'](stem='receiver_joint_graph', base_seed=42, phase0_require_quorum=True, phase0_quorum=3, phase0_seeds_per_variant=2, phase2_quorum=3)
            g['_install_cfg'](cfg)
            self.cfg = cfg
            n0 = self.m['H'].shape[1]
            if 'cost_response_weights' in self.m:
                self.response_weights = np.asarray(self.m['cost_response_weights'], np.float64)
            else:
                answer_lift = self.m['bare_to_augmented'][self.m['bare_variables']:]
                probabilities = self.m['rates'][:self.m['bare_variables']]
                marginals = -0.5 * np.expm1(answer_lift @ np.log1p(-2 * probabilities))
                self.response_weights = np.zeros(self.n, np.float64)
                self.response_weights[self.m['bare_variables']:n0] = np.log1p(-marginals) - np.log(marginals)
            rhs_rows = np.array([int(np.flatnonzero(self.m['bp_row_source'] == i)[0]) for i in range(self.public_rows)])
            rel = self.H if self.require_history else sparse.hstack([self.m['H'][self.relevant], sparse.csr_matrix((len(self.relevant), self.n - n0), dtype=np.uint8)], format='csr')
            g['_G'].update(lib=g['_load_lib'](), relay_lib=g['_load_relay_lib'](), H_csr=self.H, H_csc=self.H.tocsc(), L_csr=sparse.csr_matrix((6, self.n), dtype=np.uint8), H_csr_T=self.H.T.tocsr(), h_indptr=np.ascontiguousarray(self.H.indptr, np.int32), h_indices=np.ascontiguousarray(self.H.indices, np.int32), probs=rates, channel_llr=self.channel, n_checks=self.H.shape[0], n_vars=self.n, nnz=self.H.nnz, n_det_rows=self.H.shape[0], synd_pad=0, rel_rows=np.arange(self.H.shape[0]) if self.require_history else rhs_rows[self.relevant], H_rel=rel, weight_llr=np.abs(self.channel) if self.require_history else self.response_weights.astype(np.float32), alpha_phase0=g['_schedule_alpha'](cfg.phase0_iters, cfg.phase0_alpha_max, cfg.phase0_tau), alpha_phase2=g['_schedule_alpha'](cfg.phase2_iters, cfg.phase2_alpha_max, cfg.phase2_tau), _ready=True)
            g['_pool_init']()
            self.model_hash = self.m.get('model_SHA256') or hashlib.sha256(self.model_path.read_bytes()).hexdigest()
            self.seconds['setup'] = time.monotonic() - began

        def decode(self, shots):
            answers = []
            for index, q in enumerate(shots):
                if q.target & (1 << 637) - 1:
                    raise ValueError('Source flags/metachecks were not postselected')
                start = time.monotonic()
                public = np.asarray(self.m['public_transform'] @ vector(self.target_fn(q), self.public_rows)).ravel() & 1
                if public[self.zero_public_rows].any():
                    raise ValueError('Measured record violates an exact zero-row detector consistency relation')
                original_rhs = np.r_[public, np.zeros(self.m['H'].shape[0] - self.public_rows, np.uint8)]
                src = self.m['bp_row_source']
                rhs = np.zeros(self.H.shape[0], np.uint8)
                inherited = src >= 0
                rhs[inherited] = original_rhs[src[inherited]]
                g = self.g
                names = ['_call_bp', '_call_relay_bp', '_predict_obs', '_correction_cost', '_classify_obs']
                old = {k: g[k] for k in names}
                cache = {}
                best = {}
                costs = {}
                chosen = {}
                stages = []

                def candidate(bits):
                    bits = np.asarray(bits, np.uint8)
                    key = word(bits)
                    if key in cache:
                        return cache[key]
                    self.counts['candidate_words'] += 1
                    actual = np.asarray(self.m['H'][:self.public_rows] @ bits[:self.m['H'].shape[1]]).ravel() & 1
                    valid = np.array_equal(np.asarray(self.H @ bits).ravel() & 1, rhs) if self.require_history else np.array_equal(actual[self.relevant], public[self.relevant])
                    if not valid:
                        value = dict(admissible=False, reason='full_circuit_response_unverified')
                    else:
                        raw_bits = bits
                        if not self.require_history:
                            support = self.complete(word((actual ^ public)[self.completion_rows]))
                            bits = bits.copy()
                            while support:
                                low = support & -support
                                support ^= low
                                bits[self.completion_columns[low.bit_length() - 1]] ^= 1
                            assert np.array_equal(np.asarray(self.m['H'][:self.public_rows] @ bits[:self.m['H'].shape[1]]).ravel() & 1, public)
                        tag = word(np.asarray(self.L @ bits).ravel() & 1)
                        value = dict(self.physics.interpret(tag, q.known_tag_shift), response_tag=tag)
                        if self.m.get('assert_complete_record'):
                            assert value['admissible'], 'A source-X-inconsistent response escaped the complete observed-record constraints'
                        if value['admissible']:
                            weights = self.channel if self.require_history else self.response_weights
                            cost = float(weights @ raw_bits) + value['postselection_rank'] * math.log(2)
                            value.update(cost=cost, word=word(bits))
                    self.counts['admissible' if value['admissible'] else value['reason']] += 1
                    cache[key] = value
                    return value

                def call(name, *args):
                    conv, res, llr = old[name](*args)
                    if self.proposal_hook:
                        self.proposal_hook((llr < 0).astype(np.uint8), bool(conv), int(res))
                    if conv and (not candidate((llr < 0).astype(np.uint8))['admissible']):
                        return (0, max(1, res), llr)
                    return (conv, res, llr)

                def predict(bits):
                    value = candidate(bits)
                    assert value['admissible']
                    decision = value['decision']
                    if decision not in costs or value['cost'] < costs[decision]:
                        costs[decision] = value['cost']
                        best[decision] = value
                    return vector(decision, 6)

                def classify(prediction, unused):
                    chosen['decision'] = word(prediction)
                    return (False, 0)
                g['_call_bp'] = lambda *args: call('_call_bp', *args)
                g['_call_relay_bp'] = lambda *args: call('_call_relay_bp', *args)
                g['_predict_obs'] = predict
                g['_classify_obs'] = classify
                g['_correction_cost'] = lambda bits: candidate(bits).get('cost', math.inf)
                solved = False
                try:
                    if not rhs.any():
                        b = np.zeros(self.n, np.uint8)
                        value = candidate(b)
                        if value['admissible']:
                            predict(b)
                            chosen['decision'] = value['decision']
                            solved = True
                    if not solved:
                        for tier in self.tiers:
                            began = time.monotonic()
                            result = g[{'A': '_tier0_step', 'C': '_tier2_step', 'D': '_tier3_step'}[tier]](rhs, np.zeros(6, np.uint8), index, self.n, self.channel, self.cfg)
                            stages.append(dict(tier=tier, resolved=result[0] == 'solved', seconds=time.monotonic() - began))
                            if self.progress:
                                self.progress(dict(record=index, **stages[-1]))
                            if result[0] == 'solved':
                                solved = True
                                break
                    if solved:
                        decision = chosen['decision']
                        v = best[decision]
                        x, z = self.physics.recovery(q, decision)
                        answer = dict(resolved=True, logical_X_recovery=decision & 7, logical_Z_recovery=decision >> 3, X_recovery=x, Z_recovery=z, proposal_LLR_plus_postselection_cost=v['cost'], cost_namespace='joint_generator_history' if self.require_history else 'GARi_response_marginal', requires_physical_fault_history=self.require_history, proposed_GARI_word=v['word'], proposed_response_tag=v['response_tag'], postselection_probability=2.0 ** (-v['postselection_rank']), best_conditional_fidelity=v['best_conditional_fidelity'], full_circuit_response_verified=True, model_SHA256=self.model_hash, source_frame_changed=False)
                    else:
                        answer = dict(resolved=False, reason='hierarchy_deferred', model_SHA256=self.model_hash)
                finally:
                    g.update(old)
                self.counts['shots'] += 1
                self.counts['resolved' if answer['resolved'] else 'unresolved'] += 1
                self.seconds['decode'] += time.monotonic() - start
                self.receipts.append(dict(stages=stages, resolved=answer['resolved']))
                if len(self.receipts) > 128:
                    del self.receipts[:-128]
                answers.append(answer)
            return answers

        def stats(self):
            return dict(
                counts=dict(self.counts),
                seconds=dict(self.seconds),
                receipts=list(self.receipts),
                ensemble_sha256=self.ensemble_sha256,
                history_reconstruction_required=self.require_history,
                zero_response_completion_rank=len(self.completion_rows),
                zero_row_consistency_tests=len(self.zero_public_rows),
                check_splitting_used=self.H.shape != self.m['H'].shape,
                conditional_latent_source_coordinates=int(self.m.get('conditional_source_rows', 0)),
                observed_source_X_checks=56 if self.m.get('assert_complete_record') else 0,
                source_X_record_inside_BP=bool(self.m.get('assert_complete_record')),
            )

@section('environment')
def environment():
    global BASE, BBB_INPUTS, HERE, INPUTS, MODEL, PHYSICS, Path, REFERENCE, RESULTS, ROOT, sys

    from pathlib import Path

    import sys

    INPUTS = MODEL = BBB_INPUTS = parameters

@section('exact_frame_rule')
def exact_frame_rule():
    global DataResponseRecombination, FastFrameRule, FastGlobalPairs, FastRecombination, MPERecoveryCertificate, NativeQuotient, OriginalFrameRule, OriginalQuotient, OriginalRecombination, Path, StrongMPERecoveryCertificate, _compiled, _installed, _prototype, ctypes, fcntl, frame_module, hashlib, install, lin, np, product, quotient, subprocess, tempfile, threading

    from pathlib import Path

    from itertools import product

    import ctypes, fcntl, hashlib, subprocess, tempfile, threading

    import numpy as np

    frame_module = component('frame_rule')

    lin = component('physics').lin

    StrongMPERecoveryCertificate = component('stronger_certificate').StrongMPERecoveryCertificate

    MPERecoveryCertificate = component('mpe_recovery_certificate').MPERecoveryCertificate

    DataResponseRecombination = component('data_response_recombination').DataResponseRecombination

    OriginalFrameRule = frame_module.FrameRule

    OriginalQuotient = StrongMPERecoveryCertificate.quotient

    OriginalRecombination = DataResponseRecombination

    _prototype = None

    _compiled = None

    _installed = False

    class FastFrameRule(OriginalFrameRule):

        def __init__(self):
            global _prototype, _compiled
            if _prototype is None:
                _prototype = OriginalFrameRule()
                _compiled = []
                for b, choices in enumerate(_prototype.choices):
                    block = {}
                    ports = [q for q in _prototype.ports if 210 * b <= q < 210 * (b + 1)]
                    for meta, frames in choices.items():
                        rows = []
                        for f in frames:
                            c = int(f['state'], 16)
                            main = lin(_prototype.fc, c & (1 << 140) - 1) << 210 * b
                            source = lin(_prototype.kc, main)
                            for j, q in enumerate(ports):
                                if c >> 140 + j & 1:
                                    source ^= 1 << _prototype.second[q]
                            beta = lin(_prototype.gc, source)
                            admission = int(f['admission'], 16)
                            assert beta & (1 << 56) - 1 == admission
                            known = beta << 189 | lin(_prototype.lc, main) << 257
                            rows.append((admission, known, main, source, lin(_prototype.hc, main)))
                        block[int(meta)] = tuple(rows)
                    _compiled.append(block)
            self.__dict__ = _prototype.__dict__.copy()
            self.cache = {}
            self.compiled = _compiled
            self.last_block = {d: {a: next((r for r in rows if r[0] == a)) for a in dict.fromkeys((r[0] for r in rows))} for d, rows in self.compiled[2].items()}

        @staticmethod
        def combine(a, b, c):
            return dict(known=a[1] ^ b[1] ^ c[1], main=a[2] ^ b[2] ^ c[2], source=a[3] ^ b[3] ^ c[3], phase_check_shift=a[4] ^ b[4] ^ c[4])

        def contexts(self, meta):
            out = {}
            for a, b, c in product(*(self.compiled[b][int(d)] for b, d in enumerate(meta))):
                admission = a[0] ^ b[0] ^ c[0]
                if admission not in out:
                    out[admission] = self.combine(a, b, c)
            return out

        def selected(self, meta, admission):
            key = (tuple(meta), int(admission))
            if key in self.cache:
                return self.cache[key]
            third = self.last_block[int(meta[2])]
            answer = None
            for a in self.compiled[0][int(meta[0])]:
                for b in self.compiled[1][int(meta[1])]:
                    c = third.get(int(admission) ^ a[0] ^ b[0])
                    if c is not None:
                        answer = self.combine(a, b, c)
                        break
                if answer is not None:
                    break
            if len(self.cache) >= 65536:
                self.cache.clear()
            self.cache[key] = answer
            return answer

    class NativeQuotient:

        def __init__(self, basis):
            self.lib = ctypes.CDLL(native_shared('native_quotient'))
            self.call = self.lib.native_quotient
            self.call.argtypes = [ctypes.c_uint32] + [ctypes.c_void_p] * 4
            self.call.restype = None
            self.nw = 29
            self.flags = np.zeros(self.nw * 64, np.uint8)
            self.rows = np.zeros((self.nw * 64, self.nw), np.uint64)
            for pivot, word in basis.items():
                assert word.bit_length() - 1 == pivot
                self.flags[pivot] = 1
                self.rows[pivot] = np.frombuffer(int(word).to_bytes(8 * self.nw, 'little'), np.uint64)
            self.fp = self.flags.ctypes.data
            self.rp = self.rows.ctypes.data
            self.local = threading.local()
            self.last = None

        def __call__(self, word):
            word = int(word)
            if self.last is not None and self.last[0] == word:
                return self.last[1]
            if not hasattr(self.local, 'work'):
                self.local.work = (ctypes.c_uint64 * self.nw)()
                self.local.result = (ctypes.c_uint64 * self.nw)()
            ctypes.memmove(self.local.work, word.to_bytes(8 * self.nw, 'little'), 8 * self.nw)
            self.call(self.nw, self.fp, self.rp, self.local.work, self.local.result)
            result = int.from_bytes(bytes(self.local.result), 'little')
            self.last = (word, result)
            return result

    class FastGlobalPairs:
        """Enumerate complete XOR pairs in index order."""

        def __init__(self, columns):
            PairIndex = component('pair_index').PairIndex
            self.index = PairIndex(columns)
            self.mask = (1 << 782) - 1
            groups = {}
            ids = []
            for h in columns:
                prep = h & self.mask
                if prep not in groups:
                    groups[prep] = len(groups)
                ids.append(groups[prep])
            self.prep = np.asarray(ids, np.int32)
            self.zero = groups[0]

        def pairs(self, target):
            result = self.index.pairs(target)
            if not target & self.mask and len(result):
                prep = self.prep[result[:, 0]]
                keep = (result[:, 0] != result[:, 1]) | (prep == self.zero)
                result = result[keep]
                prep = prep[keep]
                primary = np.where(prep == self.zero, -1, prep)
                result = result[np.argsort(primary, kind='stable')]
            return result

    def quotient(self, word):
        if int(word).bit_length() > 1856:
            return OriginalQuotient(self, int(word))
        if not hasattr(self, '_native_quotient'):
            self._native_quotient = NativeQuotient(self.cheap_basis)
        return self._native_quotient(word)

    class FastRecombination(OriginalRecombination):

        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.point_columns = {}
            self.point_masks = {}
            for axis, lookup in [('X', self.x), ('Z', self.z)]:
                columns = {}
                for qi, row in enumerate(self.point_rows[axis]):
                    columns.setdefault(row, lookup.columns[qi])
                self.point_columns[axis] = columns
                self.point_masks[axis] = sum((1 << row for row in columns))

        def propose(self, q, answer):
            response_from_answer = component('physical_response_score').response_from_answer
            if 'proposed_GARI_response_bytes' in answer or 'proposed_GARI_word' in answer:
                raw = response_from_answer(answer, self.model)
            else:
                bare = np.zeros(self.proposal.bare, np.uint8)
                bare[np.asarray(answer['proposed_physical_generator_support'], np.int64)] = 1
                raw = np.asarray(self.proposal.C @ bare).ravel() & 1
            original = int.from_bytes(np.packbits(raw, bitorder='little').tobytes(), 'little')
            variants = [('original', original)]
            replacements = {}
            for axis, lookup in [('X', self.x), ('Z', self.z)]:
                mask = self.point_masks[axis]
                active = original & mask
                syndrome = 0
                while active:
                    bit = active & -active
                    active ^= bit
                    syndrome ^= self.point_columns[axis][bit.bit_length() - 1]
                support = lookup.decode(syndrome)
                if support is None:
                    continue
                word = 0
                for j in support:
                    word ^= 1 << self.point_rows[axis][j]
                replacements[axis] = word
                variants.append(('data_' + axis, original & ~mask | word))
            if len(replacements) == 2:
                variants.append(('data_XZ', original & ~(self.point_masks['X'] | self.point_masks['Z']) | replacements['X'] | replacements['Z']))
            candidates = []
            seen = set()
            for route, response in variants:
                if response in seen:
                    continue
                seen.add(response)
                proof = answer.get('best_known_history', {})
                if route == 'original' and 'joint_history_cost' in proof and ('best_known_groups' in answer):
                    candidate = dict(resolved=True, decision=proof['decision'], groups=answer['best_known_groups'], score=proof['joint_history_cost'], certified_MPE_recovery=proof['certified_MPE_recovery'], proof=proof)
                else:
                    candidate = self.evaluate(q, response)
                if candidate is not None:
                    candidates.append(dict(candidate, recombination=route))
            return candidates

    def install():
        global _installed
        if _installed:
            return
        frame_module.FrameRule = FastFrameRule
        frame_module._RULE = None
        StrongMPERecoveryCertificate.quotient = quotient
        MPERecoveryCertificate.outside_cheap_span = lambda self, target: bool(quotient(self, target))
        data_response_recombination = component('data_response_recombination')
        data_response_recombination.DataResponseRecombination = FastRecombination
        import sys
        FaultMLDecoder = component('fault_decoder').FaultMLDecoder
        original_init = FaultMLDecoder.__init__

        def initialize(self, *a, **k):
            original_init(self, *a, **k)
            if self.triples is not None:
                self.pairs = FastGlobalPairs(self.catalog.h)
        FaultMLDecoder.__init__ = initialize
        _installed = True

@section('failure_witness')
def failure_witness():
    global compact

    def compact(answer, decision):
        if answer is None:
            return None
        proof = answer.get('proof') or answer.get('best_known_history') or {}
        events = proof.get('physical_events', answer.get('physical_events', answer.get('events')))
        groups = answer.get('groups', answer.get('best_known_groups'))
        if groups is None and events is not None:
            groups = [e[2] for e in events]
        if groups is None:
            return None
        score = proof.get('joint_history_cost', answer.get('joint_history_cost', answer.get('negative_log_likelihood_up_to_common_constant')))
        return dict(decision=int(decision), groups=tuple(map(int, groups)), physical_events=None if events is None else tuple((tuple(map(int, e)) for e in events)), joint_history_cost=None if score is None else float(score), selected_by_public_decoder=True)

@section('fast224')
def fast224():
    global Channel, ExactPhysics, HERE, MASK, Path, PublicShot, gzip, lin, math, np, pickle

    from pathlib import Path

    import gzip, math, pickle

    import numpy as np

    ExactPhysics = component('physics').ExactPhysics

    PublicShot = component('physics').PublicShot

    lin = component('physics').lin

    MASK = lambda n: (1 << n) - 1


    class Channel:

        def __init__(self, path):
            self.path = Path(path)
            with gzip.open(self.path / 'recovery_responses.pkl.gz', 'rb') as f:
                self.source_rx, self.source_lx, self.locations = pickle.load(f)
            self.physics = ExactPhysics()
            self.origins = {(r['_origin_stage'], r['_origin_index']): j for j, r in enumerate(self.locations)}
            if len(self.origins) != len(self.locations):
                raise ValueError('Duplicated physical witness origin')
            self.repairs = {}
            self.candidates = {}

        def parts(self, v):
            return (v >> 1846 & MASK(189), v >> 2035 & MASK(65))

        def repair(self, sx):
            if sx not in self.repairs:
                rep = self.physics.engine.repair(sx)
                self.repairs[sx] = (lin(self.source_rx, rep), lin(self.source_lx, rep))
            return self.repairs[sx]

        def public(self, v):
            sx, beta = self.parts(v)
            sy, lx = self.repair(sx)
            h = v & MASK(1846)
            h ^= sy << 782
            return PublicShot(h, 0, h >> 782 & MASK(532), h >> 1314)

        def candidate(self, v):
            if v & MASK(782):
                return None
            tag = v >> 1846
            if tag not in self.candidates:
                a = self.physics.interpret(tag)
                self.candidates[tag] = dict(a) if a['admissible'] else None
            return self.candidates[tag]

        def history(self, events):
            v = 0
            cost = 0.0
            seen = set()
            out = []
            for j, mask in events:
                j = int(j)
                mask = int(mask)
                assert j not in seen
                seen.add(j)
                r = self.locations[j]
                assert 0 < mask < 1 << len(r['atoms'])
                v ^= lin(r['atoms'], mask)
                p = r['probability']
                cost += math.log((1 - p) * ((1 << len(r['atoms'])) - 1) / p)
                out.append((j, mask))
            a = self.candidate(v)
            assert a is not None
            return dict(value=hex(v), score=cost + a['postselection_rank'] * math.log(2), decision=a['decision'], Born_probability=2.0 ** (-a['postselection_rank']), events=out, physical_faults=len(events), best_conditional_fidelity=a['best_conditional_fidelity'])

@section('fast_four')
def fast_four():
    global FastFour, Path, ctypes, json, np, product, time

    from pathlib import Path

    from itertools import product

    import ctypes, json, time

    import numpy as np

    class FastFour:

        def __init__(self, front, global_cap=6, max_axis_faults=4):
            self.global_cap = int(global_cap)
            self.max_axis_faults = int(max_axis_faults)
            self.front = front
            self.base_solve = front.solve
            self.lib = ctypes.CDLL(str(native_shared('fast_four')))
            p = ctypes.c_void_p
            u = ctypes.c_uint32
            self.lib.four_create.argtypes = [u, p, p, p]
            self.lib.four_create.restype = p
            self.lib.four_find.argtypes = [p, p, p, p]
            self.lib.four_find.restype = u
            if self.max_axis_faults == 5:
                self.lib.five_find.argtypes = [p, p, p, p, ctypes.c_uint64]
                self.lib.five_find.restype = u
            self.indices = {}
            self.groups = {}
            self.cache = {}
            for b in range(3):
                for axis, offset in (('X', 38), ('Z', 178)):
                    gs = []
                    grades = []
                    for g in front.ids[b]:
                        h = front.local(front.cat.h[g], b)
                        tag = front.cat.tags[g]
                        if h & ~((1 << 140) - 1 << offset) or tag >> 189 & (1 << 65) - 1:
                            continue
                        if axis == 'X' and tag >> 257:
                            continue
                        if axis == 'Z' and tag >> 254 & 7:
                            continue
                        gs.append(g)
                        grades.append(tag >> (254 if axis == 'X' else 257) & 7)
                    words = np.frombuffer(b''.join(((front.local(front.cat.h[g], b) >> offset).to_bytes(24, 'little') for g in gs)), np.uint64)
                    cost = np.asarray([front.cat.costs[g] for g in gs], np.float64)
                    grade = np.asarray(grades, np.uint32)
                    self.indices[b, axis] = self.lib.four_create(len(gs), words.ctypes.data, cost.ctypes.data, grade.ctypes.data)
                    self.groups[b, axis] = gs

        def block(self, b, axis, target):
            key = (b, axis, target)
            if key in self.cache:
                return self.cache[key]
            q = np.frombuffer(target.to_bytes(24, 'little'), np.uint64)
            out = np.empty((8, 4), np.uint32)
            cost = np.empty(8, np.float64)
            n = self.lib.four_find(self.indices[b, axis], q.ctypes.data, out.ctypes.data, cost.ctypes.data)
            rows = []
            if n == 0 and self.max_axis_faults == 5:
                out = np.empty((8, 5), np.uint32)
                n = self.lib.five_find(self.indices[b, axis], q.ctypes.data, out.ctypes.data, cost.ctypes.data, 50000)
                if n == 2 ** 32 - 1:
                    n = 0
            offset = 38 if axis == 'X' else 178
            for raw, value in zip(out[:n], cost[:n]):
                gs = tuple(sorted((self.groups[b, axis][int(g)] for g in raw)))
                h = tag = 0
                for g in gs:
                    h ^= self.front.cat.h[g]
                    tag ^= self.front.cat.tags[g]
                assert self.front.local(h, b) == target << offset
                rows.append((gs, tag, float(value)))
            rows.sort(key=lambda r: (r[2], r[0]))
            self.cache[key] = rows
            return rows

        def solve(self, q):
            f = self.front
            restore = {}
            changed = False
            tick = time.monotonic()
            old_cap = f.max_faults
            f.max_faults = self.global_cap
            try:
                for b in range(3):
                    target = f.local(q.target, b)
                    old = f.block(b, target)
                    if old:
                        continue
                    x = target & (1 << 140) - 1 << 38
                    z = target & (1 << 140) - 1 << 178
                    meta = target ^ x ^ z
                    if meta:
                        return dict(resolved=False, stage='fast_four_native_meta_deferred')
                    xx = f.block(b, x)
                    zz = f.block(b, z)
                    if not xx:
                        xx = self.block(b, 'X', x >> 38)
                    if not zz:
                        zz = self.block(b, 'Z', z >> 178)
                    if not xx or not zz:
                        return dict(resolved=False, stage='fast_four_native_list_miss')
                    rows = {}
                    for a, c in product(xx, zz):
                        gs = f.compact(tuple(sorted(set(a[0]) ^ set(c[0]))))
                        if len(gs) > self.global_cap:
                            continue
                        h = tag = 0
                        for g in gs:
                            h ^= f.cat.h[g]
                            tag ^= f.cat.tags[g]
                        assert f.local(h, b) == target
                        cost = sum((f.cat.costs[g] for g in gs))
                        if tag not in rows or (cost, gs) < (rows[tag][2], rows[tag][0]):
                            rows[tag] = (gs, tag, cost)
                    if not rows:
                        return dict(resolved=False, stage='fast_four_native_join_miss')
                    restore[b, target] = old
                    f.cache[b][target] = sorted(rows.values(), key=lambda r: (r[2], r[0]))[:f.keep]
                    changed = True
                a = self.base_solve(q)
                if a.get('resolved'):
                    a.update(stage='fast_four_native_proposal', seconds=time.monotonic() - tick, expanded_four_fault_local_lists=changed, global_mpe_certified=False)
                return a
            finally:
                f.max_faults = old_cap
                for (b, target), old in restore.items():
                    f.cache[b][target] = old

@section('fault_decoder')
def fault_decoder():
    global Catalog, Counter, FaultMLDecoder, PairIndex, TripleIndex, math, np, pickle, time

    from collections import Counter

    import math

    import pickle

    import time

    import numpy as np

    Catalog = component('catalog').Catalog

    TripleIndex = component('search').TripleIndex

    PairIndex = component('pair_index').PairIndex


    class FaultMLDecoder:

        def __init__(self, radius=3, fast_index=False, defer_recovery=False):
            if radius not in (1, 2, 3):
                raise ValueError('The complete indexed search currently supports radii 1, 2, and 3')
            self.catalog = Catalog()
            self.radius = int(radius)
            self.defer_recovery = bool(defer_recovery)
            self.triples = TripleIndex(self.catalog) if radius >= 3 else None
            self.pairs = self.triples if self.triples is not None else PairIndex(self.catalog.h)
            if fast_index:
                self.triples.prepare_fast()
            self.cache = {}
            self.counts = Counter()
            self.seconds = Counter()

        def solve(self, shot):
            start = time.perf_counter()
            target = int(shot.target)
            cat = self.catalog
            key = (target, int(shot.known_tag_shift))
            if shot.source_X_outcome or target & (1 << 637) - 1:
                raise ValueError('Expected the receiver-postselected public interface with a fixed frame')
            if key in self.cache:
                self.counts['cache_hits'] += 1
                return dict(self.cache[key], cache_hit=True)
            self.counts['cache_misses'] += 1
            best = None
            classes = set()
            ties = 0
            searches = []
            certified_radius = 0

            def consider(ids):
                nonlocal best, classes, ties
                candidate = cat.candidate(ids, shot.known_tag_shift)
                if candidate is None:
                    return
                score = candidate['negative_log_likelihood_up_to_common_constant']
                if best is None or score < best['negative_log_likelihood_up_to_common_constant'] - 1e-10:
                    best = candidate
                    classes = {candidate['decision']}
                    ties = 1
                elif abs(score - best['negative_log_likelihood_up_to_common_constant']) <= 1e-10:
                    classes.add(candidate['decision'])
                    ties += 1
                    if tuple(candidate['events']) < tuple(best['events']):
                        best = candidate

            def cost_bound(faults):
                return best is not None and best['negative_log_likelihood_up_to_common_constant'] < faults * cat.minimum_fault_cost - 1e-10
            if target == 0:
                consider([])
            for j in sorted(cat.by_h.get(target, ()), key=lambda j: cat.costs[j]):
                if best is not None and cat.costs[j] > best['negative_log_likelihood_up_to_common_constant'] + 1e-10:
                    break
                consider([j])
            certified_radius = 1
            if self.radius >= 2 and (not cost_bound(2)):
                pairs = self.pairs.pairs(target)
                if len(pairs):
                    lower = cat.costs[pairs[:, 0]] + cat.costs[pairs[:, 1]]
                    for p in np.argsort(lower, kind='stable'):
                        if best is not None and lower[p] > best['negative_log_likelihood_up_to_common_constant'] + 1e-10:
                            break
                        ids = list(map(int, pairs[p]))
                        if ids[0] != ids[1]:
                            consider(ids)
                certified_radius = 2
            if self.radius >= 3 and (not cost_bound(3)):
                keep = 8192
                while True:
                    cap = float('inf') if best is None else best['negative_log_likelihood_up_to_common_constant'] + 1e-10
                    tick = time.perf_counter()
                    triples, lower, stats = self.triples.find(target, cap=cap, keep=keep, structured=True, known_phase=shot.known_tag_shift >> 189 & (1 << 56) - 1)
                    searches.append(dict(radius=3, seconds=time.perf_counter() - tick, **stats))
                    for ids, value in zip(triples, lower):
                        if best is not None and value > best['negative_log_likelihood_up_to_common_constant'] + 1e-10:
                            break
                        consider(ids)
                    if math.isinf(stats['omitted_cost_lower_bound']) or (best is not None and stats['omitted_cost_lower_bound'] > best['negative_log_likelihood_up_to_common_constant'] + 1e-10):
                        certified_radius = 3
                        break
                    keep *= 2
                    if keep > 1048576:
                        certified_radius = 2
                        break
            elapsed = time.perf_counter() - start
            if best is None:
                answer = dict(resolved=False, reason='no_admissible_history_within_radius', searched_radius=certified_radius, searches=searches, seconds=elapsed)
            else:
                recovery = {} if self.defer_recovery else dict(zip(['X_recovery', 'Z_recovery'], cat.physics.recovery(shot, best['decision'])))
                answer = dict(resolved=True, stage='individual_fault_ML', logical_X_recovery=best['decision'] & 7, logical_Z_recovery=best['decision'] >> 3, **recovery, **best, best_history_tied_decisions=sorted(classes), best_history_ties=ties, certified_optimal_within_radius=certified_radius, higher_order_negative_log_likelihood_lower_bound=(certified_radius + 1) * cat.minimum_fault_cost, certified_against_all_higher_fault_orders=cost_bound(certified_radius + 1), searches=searches, seconds=elapsed, cache_hit=False)
                if certified_radius >= self.radius or answer['certified_against_all_higher_fault_orders']:
                    self.cache[key] = answer
            self.counts['queries'] += 1
            self.counts['resolved'] += answer['resolved']
            self.seconds['cold_query'] += elapsed
            return answer

        def decode(self, shots):
            return [self.solve(q) for q in shots]

@section('frame_rule')
def frame_rule():
    global FrameRule, G, Path, R, S, _RULE, bits, json, lin, np, product, validate_public

    from pathlib import Path

    from itertools import product

    import json

    import numpy as np

    R = component('physics').R

    G = component('physics').G

    bits = component('physics').bits

    lin = component('physics').lin


    class FrameRule:

        def __init__(self):
            blocks = json.loads((parameters / 'receiver_frame_choices.json').read_text())['blocks']
            self.choices = []
            for index, row in enumerate(blocks):
                if row['block'] != index:
                    raise ValueError("Receiver frame blocks are out of order")
                choices = {0: [dict(state='0x0', admission='0x0', choice=-1)]}
                choices.update({int(d, 16): sorted(cs, key=lambda c: (int(c['admission'], 16), c['choice'])) for d, cs in row['frames'].items()})
                self.choices.append(choices)
            F = np.load(parameters / 'full_factory_interface.npz')['receiver_frame'][294:504, 196:336]
            self.fc = list(map(bits, F.T))
            self.gc = list(map(bits, G.T))
            self.kc = list(map(bits, R['K'].T))
            self.hc = list(map(bits, R['HX'].T))
            self.lc = list(map(bits, R['carried_X'].T))
            self.ports = sorted(map(int, np.flatnonzero(R['K'].sum(0))))
            self.second = {int(r): int(s) for s, r in R['layer1']}
            self.cache = {}

        def allowed(self, meta):
            return all((int(d) in self.choices[b] for b, d in enumerate(meta)))

        def contexts(self, meta):
            out = {}
            for frames in product(*(self.choices[b][int(d)] for b, d in enumerate(meta))):
                admission = 0
                for f in frames:
                    admission ^= int(f['admission'], 16)
                if admission in out:
                    continue
                main = source = 0
                for b, f in enumerate(frames):
                    c = int(f['state'], 16)
                    em = lin(self.fc, c & (1 << 140) - 1)
                    main ^= em << 210 * b
                    source ^= lin(self.kc, em << 210 * b)
                    lp = [q for q in self.ports if 210 * b <= q < 210 * (b + 1)]
                    for j, q in enumerate(lp):
                        if c >> 140 + j & 1:
                            source ^= 1 << self.second[q]
                beta = lin(self.gc, source)
                assert beta & (1 << 56) - 1 == admission
                known = beta << 189 | lin(self.lc, main) << 257
                out[admission] = dict(known=known, main=main, source=source, phase_check_shift=lin(self.hc, main))
            return out

        def selected(self, meta, admission):
            key = (tuple(meta), int(admission))
            if key not in self.cache:
                if len(self.cache) >= 65536:
                    self.cache.clear()
                self.cache[key] = self.contexts(meta).get(int(admission))
            return self.cache[key]

    _RULE = None

    def validate_public(q):
        global _RULE
        if _RULE is None:
            _RULE = FrameRule()
        if q.source_X_outcome or q.target & (1 << 637) - 1:
            raise ValueError('Expected a postselected source record')
        meta = tuple((q.target >> 637 + 38 * b & (1 << 38) - 1 for b in range(3)))
        if not _RULE.allowed(meta):
            raise ValueError('Receiver meta is outside the public policy')
        c = _RULE.selected(meta, q.source_admission)
        if c is None or (q.known_tag_shift, q.frame_main_Z, q.frame_source_shift) != (c['known'], c['main'], c['source']):
            raise ValueError('Public affine frame disagrees with the observed records')
        if q.receiver_X_syndrome != q.target >> 782 & (1 << 532) - 1:
            raise ValueError('Receiver X syndrome disagrees with raw record')
        if q.receiver_Z_syndrome ^ c['phase_check_shift'] != q.target >> 1314:
            raise ValueError('Normalized receiver phase syndrome disagrees with raw record')
        return True

@section('full_circuit_ip_oracle')
def full_circuit_ip_oracle():
    global CompleteRecordModels, _MODELS, _RELAXED, environment, math, np, pickle, product, solve, sparse, time, vector, word

    import time, pickle, math

    import numpy as np

    from scipy import sparse

    environment = component('environment')

    CompleteRecordModels = component('complete_record_model').CompleteRecordModels

    product = component('reduce_degrees').product

    vector = component('decoder').vector

    word = component('decoder').word

    _MODELS = None

    _RELAXED = None

    def solve(task):
        global _MODELS
        began = time.monotonic()
        configure_license = component('memory_cpu').configure_license
        configure_license()
        _solve_ip_gurobi = component('parity_ip_backend')._solve_ip_gurobi
        if _MODELS is None:
            _MODELS = CompleteRecordModels()
        index, q, sx, seconds = task[:4]
        m = _MODELS.model(sx)
        p = m['public_rows']
        b = m['bare_variables']
        r = m['quantum_random_bits']
        n = m['bare_to_augmented'].shape[0]
        lift = sparse.block_diag([m['bare_to_augmented'], sparse.eye(r, dtype=np.uint8)], format='csr')
        assert lift.shape == (m['H'].shape[1], b + r)
        h = product(m['H'][:p], lift)
        l = product(m['L'], lift)
        assert product(m['H'][p:], lift).nnz == 0
        rhs = np.asarray(m['public_transform'] @ vector(_MODELS.target(m, q), p)).ravel() & 1
        rates = np.r_[m['rates'][:b], np.full(r, 0.5)]
        weights = np.log1p(-rates) - np.log(rates)
        if len(task) > 4:
            supplied = np.asarray(task[4], np.float64)
            assert supplied.shape == (b,)
            weights = np.r_[supplied, np.zeros(r)]
        result = _solve_ip_gurobi(h, weights, rhs, l, seconds, threads=1, mip_gap=0.0)
        answer = dict(index=index, conditional_source_syndrome=sx, quantum_random_bits=r, full_physical_variables=b, public_equations=p, full_circuit_rows_verified=True, model_SHA256=m['model_SHA256'], optimization={k: v for k, v in result.items() if k not in ('x', 'pred_obs')})
        if result['has_solution']:
            x = result['x']
            assert np.array_equal(np.asarray(h @ x).ravel() & 1, rhs)
            full = np.asarray(lift @ x).ravel() & 1
            assert np.array_equal(np.asarray(m['H'] @ full).ravel() & 1, np.r_[rhs, np.zeros(m['H'].shape[0] - p, np.uint8)])
            tag = word(result['pred_obs'])
            value = _MODELS.physics.interpret(tag, q.known_tag_shift)
            assert value['admissible']
            decision = value['decision']
            rx, rz = _MODELS.physics.recovery(q, decision)
            answer.update(resolved=True, logical_X_recovery=decision & 7, logical_Z_recovery=decision >> 3, X_recovery=rx, Z_recovery=rz, proposed_response_tag=tag, proposed_physical_generator_support=np.flatnonzero(x[:b]).tolist(), quantum_bit_support=np.flatnonzero(x[b:]).tolist(), full_generator_LLR=float(weights @ x), postselection_rank=value['postselection_rank'], proved_context_optimal=result['status_name'] == 'OPTIMAL' and result['mip_gap'] < 1e-08, global_ml_certified=False, source_frame_changed=False)
        else:
            answer['resolved'] = False
        answer['total_seconds'] = time.monotonic() - began
        return answer

@section('global_channel_ip')
def global_channel_ip():
    global CompleteRecordModels, GlobalChannelIP, MODEL, _DECODER, math, np, pickle, product, sparse, time, vector, word

    import math, pickle, time

    import numpy as np

    from scipy import sparse

    MODEL = component('environment').MODEL

    CompleteRecordModels = component('complete_record_model').CompleteRecordModels

    product = component('reduce_degrees').product

    vector = component('decoder').vector

    word = component('decoder').word

    class GlobalChannelIP:

        def __init__(self):
            configure_license = component('memory_cpu').configure_license
            configure_license()
            _gurobi_env = component('parity_ip_backend')._gurobi_env
            import gurobipy as gp
            from gurobipy import GRB
            self.gp = gp
            self.GRB = GRB
            self.models = CompleteRecordModels()
            base = pickle.loads((MODEL / 'circuit_gari_balanced.pkl').read_bytes())
            self.base = base
            self.b = base['bare_variables']
            self.p = base['public_rows']
            self.H = product(base['H'][:self.p], base['bare_to_augmented'])
            self.L = product(base['L'], base['bare_to_augmented'])
            self.S = self.L[:189].tocsr()
            self.weights = np.log1p(-base['rates'][:self.b]) - np.log(base['rates'][:self.b])
            assert self.p == 1846
            model = gp.Model('all_latent_source_contexts', env=_gurobi_env())
            model.Params.OutputFlag = 0
            model.Params.Threads = 1
            model.Params.MIPGap = 0.0
            model.Params.MIPGapAbs = 0.0
            model.Params.MIPFocus = 1
            model.Params.Heuristics = 0.5
            model.Params.Presolve = 2
            model.Params.Symmetry = 2
            e = model.addMVar(self.b, vtype=GRB.BINARY, name='physical_generator')
            k = model.addMVar(self.p, vtype=GRB.INTEGER, lb=0, ub=np.ceil(np.diff(self.H.indptr) / 2), name='physical_parity_slack')
            u = model.addMVar(189, vtype=GRB.BINARY, name='latent_source_syndrome')
            v = model.addMVar(189, vtype=GRB.INTEGER, lb=0, ub=np.ceil(np.diff(self.S.indptr) / 2), name='latent_parity_slack')
            public_matrix = sparse.hstack([self.H.astype(float), -2 * sparse.eye(self.p)], format='csr')
            public_vars = gp.MVar.fromlist(e.tolist() + k.tolist())
            self.constraints = model.addMConstr(public_matrix, public_vars, GRB.EQUAL, np.zeros(self.p))
            latent_matrix = sparse.hstack([self.S.astype(float), -2 * sparse.eye(189), -sparse.eye(189)], format='csr')
            latent_vars = gp.MVar.fromlist(e.tolist() + v.tolist() + u.tolist())
            model.addMConstr(latent_matrix, latent_vars, GRB.EQUAL, np.zeros(189))
            model.setObjective(self.weights @ e, GRB.MINIMIZE)
            self.model = model
            self.e = e
            self.u = u
            self.cuts = []

        def exclude(self, sx):
            mask = vector(sx, 189)
            coeff = 1.0 - 2.0 * mask.astype(float)
            self.cuts.append(self.model.addConstr(coeff @ self.u >= 1 - int(mask.sum())))

        def conditional(self, index, q, sx, seconds):
            solve = component('full_circuit_ip_oracle').solve
            return solve((index, q, sx, max(0.1, seconds)))

        def candidate(self, index, q, bare, optimization):
            Section = component('physics').Section
            tag = word(np.asarray(self.L @ bare).ravel() & 1)
            value = self.models.physics.interpret(tag, q.known_tag_shift)
            if not value['admissible']:
                return (None, tag & (1 << 189) - 1)
            sx = tag & (1 << 189) - 1
            m = self.models.model(sx)
            r = m['quantum_random_bits']
            p = m['public_rows']
            assert value['postselection_rank'] == r
            physical = np.asarray(m['bare_to_augmented'] @ bare).ravel() & 1
            rhs = np.asarray(m['public_transform'] @ vector(self.models.target(m, q), p)).ravel() & 1
            delta = rhs ^ np.asarray(m['H'][:p, :len(physical)] @ physical).ravel() & 1
            if r:
                quantum = vector(Section(m['H'][:p, len(physical):].toarray())(word(delta)), r)
            else:
                assert not delta.any()
                quantum = np.zeros(0, np.uint8)
            full = np.r_[physical, quantum]
            assert np.array_equal(np.asarray(m['H'] @ full).ravel() & 1, np.r_[rhs, np.zeros(m['H'].shape[0] - p, np.uint8)])
            decision = value['decision']
            rx, rz = self.models.physics.recovery(q, decision)
            score = float(self.weights @ bare)
            optimal = optimization['status_name'] == 'OPTIMAL' and optimization['mip_gap'] < 1e-08
            return (dict(index=index, resolved=True, conditional_source_syndrome=sx, quantum_random_bits=r, logical_X_recovery=decision & 7, logical_Z_recovery=decision >> 3, X_recovery=rx, Z_recovery=rz, proposed_response_tag=tag, proposed_physical_generator_support=np.flatnonzero(bare).tolist(), quantum_bit_support=np.flatnonzero(quantum).tolist(), full_generator_LLR=score, postselection_rank=r, joint_history_cost=score + r * math.log(2), optimization=optimization, proved_context_optimal=optimal, full_circuit_rows_verified=True, source_frame_changed=False, model_SHA256=m['model_SHA256']), sx)

        def decode(self, index, q, seconds=45.0, max_contexts=8, initial_bare=None):
            began = time.monotonic()
            deadline = began + seconds
            if self.cuts:
                self.model.remove(self.cuts)
                self.cuts = []
            assert q.source_X_outcome == 0
            rhs = np.asarray(self.base['public_transform'] @ vector(q.target, self.p)).ravel() & 1
            self.constraints.RHS = rhs.astype(float)
            self.model.reset()
            self.e.Start = np.full(self.b, self.GRB.UNDEFINED)
            best = None
            nodes = []
            attempted = set()
            open_bounds = {}
            certified = False
            lower_bound = 0.0
            reason = None
            if initial_bare is not None:
                bare = np.asarray(initial_bare, np.uint8)
                assert bare.shape == (self.b,) and np.all(bare <= 1)
                assert np.array_equal(np.asarray(self.H @ bare).ravel() & 1, rhs)
                seed_optimization = dict(status_name='SEED', has_solution=True, final_obj=float(self.weights @ bare), best_bound=0.0, mip_gap=float('inf'), wall_time=0.0, node_count=0)
                best, _ = self.candidate(index, q, bare, seed_optimization)
                assert best is not None and best['resolved'], 'Seed must be an admitted physical history'
                self.e.Start = bare.astype(float)
            while len(attempted) < max_contexts and time.monotonic() < deadline - 0.1:
                self.model.Params.TimeLimit = max(0.1, min(10.0, deadline - time.monotonic()))
                tick = time.monotonic()
                self.model.optimize()
                _GRB_STATUS_NAMES = component('parity_ip_backend')._GRB_STATUS_NAMES
                status = int(self.model.Status)
                remaining_bound = float(self.model.ObjBound)
                if status == self.GRB.INFEASIBLE:
                    remaining_bound = float('inf')
                lower_bound = min([remaining_bound] + list(open_bounds.values()))
                if best is not None and lower_bound >= best['joint_history_cost'] - 1e-07:
                    certified = True
                    break
                if not self.model.SolCount:
                    reason = 'no_remaining_context_incumbent'
                    break
                bare = (np.rint(np.asarray(self.e.X)) > 0.5).astype(np.uint8)
                assert np.array_equal(np.asarray(self.H @ bare).ravel() & 1, rhs)
                opt = dict(status_name=_GRB_STATUS_NAMES.get(status, str(status)), has_solution=True, final_obj=float(self.model.ObjVal), best_bound=remaining_bound, mip_gap=float(self.model.MIPGap), wall_time=time.monotonic() - tick, node_count=int(self.model.NodeCount), n_vars=int(self.model.NumVars), n_x_vars=self.b, n_constraints=int(self.model.NumConstrs))
                candidate, sx = self.candidate(index, q, bare, opt)
                assert sx not in attempted
                node = dict(source_syndrome=hex(sx), relaxed_optimization=opt)
                if candidate is not None:
                    if best is None or candidate['joint_history_cost'] < best['joint_history_cost']:
                        best = candidate
                    node.update(optimization=opt, resolved=True, joint_history_cost=candidate['joint_history_cost'], conditional_optimum_proven_by_valid_global_relaxation=candidate['proved_context_optimal'])
                    if not candidate['proved_context_optimal']:
                        open_bounds[sx] = remaining_bound + candidate['postselection_rank'] * math.log(2)
                    lower_bound = min([remaining_bound] + list(open_bounds.values()))
                    if lower_bound >= best['joint_history_cost'] - 1e-07:
                        nodes.append(node)
                        attempted.add(sx)
                        certified = True
                        break
                else:
                    remaining = deadline - time.monotonic()
                    if remaining < 0.1:
                        reason = 'time_limit_before_exact_T_context'
                        break
                    conditional = self.conditional(index, q, sx, min(15.0, remaining))
                    co = conditional['optimization']
                    node.update(optimization=co, resolved=conditional['resolved'])
                    if conditional['resolved']:
                        conditional['joint_history_cost'] = conditional['full_generator_LLR'] + conditional['postselection_rank'] * math.log(2)
                        if best is None or conditional['joint_history_cost'] < best['joint_history_cost']:
                            best = conditional
                        node['joint_history_cost'] = conditional['joint_history_cost']
                        assert conditional['postselection_rank'] == conditional['quantum_random_bits']
                    proven = co['status_name'] == 'INFEASIBLE' or (co['status_name'] == 'OPTIMAL' and co['mip_gap'] < 1e-08)
                    if not proven:
                        rank = self.models.model(sx)['quantum_random_bits']
                        open_bounds[sx] = float(co['best_bound']) + rank * math.log(2)
                nodes.append(node)
                attempted.add(sx)
                self.exclude(sx)
                self.model.update()
            if not certified and reason is None:
                reason = 'context_or_time_budget_exhausted'
            if best is None:
                answer = dict(resolved=False, reason=reason or 'no_exact_T_compatible_history')
            else:
                answer = dict(best)
            answer.update(index=index, stage='full_circuit_global_IP', proved_global_joint_history_optimal=bool(certified and best is not None), conditional_contexts_examined=len(attempted), context_search=nodes, remaining_context_lower_bound=lower_bound, unproven_context_lower_bounds={hex(k): v for k, v in open_bounds.items()}, global_logical_ml_certified=False, proof_incomplete_reason=reason, total_seconds=time.monotonic() - began)
            if initial_bare is not None:
                answer['valid_initial_history_supplied'] = True
            return answer

    _DECODER = None

@section('history_normalize')
def history_normalize():
    global HistoryNormalizer, INPUTS, Path, combinations, math, np, pickle, time

    from itertools import combinations

    from pathlib import Path

    import math, pickle, time

    import numpy as np

    INPUTS = component('environment').INPUTS

    class HistoryNormalizer:

        def __init__(self, physical):
            self.physical = physical
            self.cat = physical.cat
            origins = pickle.loads((INPUTS / 'joint_column_origins.pkl').read_bytes())
            self.location_mask_group = {}
            for g, entries in enumerate(origins):
                for stage, index, mask in entries:
                    self.location_mask_group[self.cat.offsets[stage] + index, int(mask)] = g
            self.responses = {(int(h), int(t)): g for g, (h, t) in enumerate(zip(self.cat.h, self.cat.tags))}

        def response(self, groups):
            h = t = 0
            for g in groups:
                h ^= int(self.cat.h[g])
                t ^= int(self.cat.tags[g])
            return (h, t)

        def fold_gates(self, groups):
            events = {}
            for g in groups:
                _, location, mask = self.physical.aliases[g][0]
                events[location] = events.get(location, 0) ^ mask
            out = set()
            for location, mask in events.items():
                if not mask:
                    continue
                g = self.location_mask_group.get((location, mask))
                if g is not None:
                    if g in out:
                        out.remove(g)
                    else:
                        out.add(g)
            assert self.response(out) == self.response(groups)
            return tuple(sorted(out))

        def simplify(self, groups, max_seconds=20.0, triple_limit=200):
            began = time.monotonic()
            current = tuple(sorted((g for g in set(groups) if list(groups).count(g) % 2)))
            original_response = self.response(current)
            steps = []
            while time.monotonic() - began < max_seconds:
                old = current
                old_floor = float(self.cat.costs[list(current)].sum())
                folded = self.fold_gates(current)
                if float(self.cat.costs[list(folded)].sum()) < old_floor - 1e-09:
                    current = folded
                    steps.append(dict(kind='same_gate_Pauli_product', before=len(old), after=len(current)))
                    continue
                best = current
                best_cost = old_floor
                for count in [2, 3]:
                    if count == 3 and len(current) > triple_limit:
                        continue
                    for chosen in combinations(current, count):
                        h, t = self.response(chosen)
                        replacement = self.responses.get((h, t))
                        if replacement is None and (h or t):
                            continue
                        candidate = set(current) ^ set(chosen)
                        if replacement is not None:
                            if replacement in candidate:
                                candidate.remove(replacement)
                            else:
                                candidate.add(replacement)
                        cost = float(self.cat.costs[list(candidate)].sum())
                        if cost < best_cost - 1e-09:
                            best = tuple(sorted(candidate))
                            best_cost = cost
                    if time.monotonic() - began >= max_seconds:
                        break
                if best == current:
                    break
                current = best
                steps.append(dict(kind='two_or_three_response_replacement', before=len(old), after=len(current)))
            assert self.response(current) == original_response
            return (current, dict(seconds=time.monotonic() - began, steps=steps, original_groups=len(groups), final_groups=len(current)))


@section('latent_proposals')
def latent_proposals():
    global JointDecoder, LatentProposals, math, np, time, vector, word

    import math, time

    import numpy as np

    JointDecoder = component('decoder').JointDecoder

    vector = component('decoder').vector

    word = component('decoder').word

    class LatentProposals:

        def __init__(self):
            self.context = JointDecoder(tiers=())
            self.count = 0
            self.seconds = 0.0

        def propose(self, shot, trials=3):
            began = time.monotonic()
            d = self.context
            g = d.g
            public = np.asarray(d.m['public_transform'] @ vector(shot.target, d.public_rows)).ravel() & 1
            rhs = np.r_[public, np.zeros(d.H.shape[0] - d.public_rows, np.uint8)]
            result = {}
            events = []
            for j, (scale, noise) in enumerate([(1.0, 0.0), (0.8, 0.0), (1.2, 0.0), (1.0, 0.2)][:trials]):
                channel = d.channel * scale
                if noise:
                    channel = channel * (1 + np.random.default_rng(2410173001 + j).normal(0, noise, len(channel)))
                prior = np.ascontiguousarray(channel, np.float32)
                converged, residual, llr = g['_call_bp'](rhs, prior, 100, g['_G']['alpha_phase0'], g['_seed32'](42, 'latent_relaxation', j))
                bits = (llr < 0).astype(np.uint8)
                tag = word(np.asarray(d.m['L'] @ bits).ravel() & 1)
                sx = (tag ^ shot.known_tag_shift) & (1 << 189) - 1
                score = float(d.response_weights @ bits)
                key = (0 if converged else 1, int(residual), score)
                if sx not in result or key < result[sx]:
                    result[sx] = key
                events.append(dict(converged=bool(converged), residual=int(residual), syndrome=hex(sx), score=score))
            self.count += 1
            self.seconds += time.monotonic() - began
            return (sorted(result, key=lambda s: (result[s], s)), events)

@section('ler_model')
def ler_model():
    global A, BASE, ExactAcceptance, G, LogicalResource, Path, R, Section, bits, combinations, each, independent, lin, np, parity, pauli_vector, rank, row_indices, stim

    from pathlib import Path

    from itertools import combinations

    import numpy as np

    import stim


    A = dict(np.load(parameters / 'unfixed_source_interface.npz'))

    R = np.load(parameters / 'receiver_798.npz')

    G = np.vstack([A['HX'], A['LX']])

    def bits(v):
        return int.from_bytes(np.packbits(v, bitorder='little').tobytes(), 'little')

    def independent(a):
        basis = {}
        out = []
        for v in np.asarray(a, dtype=np.uint8):
            w = bits(v)
            while w:
                p = w.bit_length() - 1
                if p not in basis:
                    basis[p] = w
                    out.append(v)
                    break
                w ^= basis[p]
        return np.array(out, dtype=np.uint8).reshape(-1, a.shape[1])

    def rank(a):
        return len(independent(a))

    def row_indices(a):
        basis = {}
        out = []
        for j, row in enumerate(a):
            w = bits(row)
            while w:
                p = w.bit_length() - 1
                if p not in basis:
                    basis[p] = w
                    out.append(j)
                    break
                w ^= basis[p]
        return out

    def parity(v):
        return v.bit_count() & 1

    class ExactAcceptance:

        def __init__(self):
            self.zoff = len(A['HZ'])
            self.xmask = (1 << self.zoff) - 1
            self.nhx = len(A['HX'])
            self.hids = row_indices(A['HX'])
            self.H = A['HX'][self.hids]
            self.hrows = list(map(bits, self.H))
            G = np.vstack([A['HX'], A['LX']])
            self.C = independent(G)
            self.ccols = list(map(bits, self.C.T))
            self.hcols = list(map(bits, self.H.T))
            self.lrows = list(map(bits, A['LX']))
            self.xcols = list(map(bits, A['HZ'].T))
            self.zcols = list(map(bits, G.T))
            self.plus = bits(A['T_exponents'] == 1)
            self.minus = bits(A['T_exponents'] == -1)
            self.active = self.plus | self.minus
            self.decoder = {}
            self.one = {0: 0}
            self.cache = {}
            self.hcache = {}
            self.xreps = {0: 0}
            self.long_reps = 0
            self.blocks = [list(range(8 * j, 8 * j + 8)) for j in range(21)] + [list(range(168 + 4 * j, 172 + 4 * j)) for j in range(14)]
            for q, col in enumerate(self.xcols):
                w = col
                r = 1 << q
                while w:
                    p = w.bit_length() - 1
                    if p not in self.decoder:
                        self.decoder[p] = (w, r)
                        break
                    v, u = self.decoder[p]
                    w ^= v
                    r ^= u
            self.locals = []
            for qs in self.blocks:
                local = {}
                for mask in range(1 << len(qs)):
                    w = sum((1 << q for k, q in enumerate(qs) if mask >> k & 1))
                    v = lin(self.xcols, w)
                    if v not in local or w.bit_count() < local[v].bit_count():
                        local[v] = w
                self.locals.append(local)
                for v, w in local.items():
                    if v not in self.one or w.bit_count() < self.one[v].bit_count():
                        self.one[v] = w
            self.xreps.update(self.one)

        def repair(self, s):
            if s in self.xreps:
                return self.xreps[s]
            best = None
            for table in self.locals:
                for v, w in table.items():
                    other = self.one.get(s ^ v)
                    if other is None:
                        continue
                    q = w ^ other
                    if best is None or q.bit_count() < best.bit_count():
                        best = q
            if best is None:
                w = s
                best = 0
                self.long_reps += 1
                while w:
                    v, u = self.decoder[w.bit_length() - 1]
                    w ^= v
                    best ^= u
            self.xreps[s] = best
            return best

        def seed_pair_repair(self, s, t):
            a = s & self.xmask
            b = t & self.xmask
            r = self.repair(a) ^ self.repair(b)
            v = a ^ b
            if v not in self.xreps or r.bit_count() < self.xreps[v].bit_count():
                self.xreps[v] = r

        def hgrade(self, b):
            if b not in self.hcache:
                self.hcache[b] = sum(((b >> j & 1) << k for k, j in enumerate(self.hids)))
            return self.hcache[b]

        def compile(self, s):
            if s in self.cache:
                return self.cache[s]
            a = self.repair(s)
            active = a & self.active
            cols = [0] * len(self.H)
            for q in each(active):
                for j in each(self.hcols[q]):
                    cols[j] ^= self.ccols[q]
            basis = {}
            kernel = []
            for j, col in enumerate(cols):
                v = col
                coeff = 1 << j
                while v:
                    p = v.bit_length() - 1
                    if p not in basis:
                        basis[p] = (v, coeff)
                        break
                    w, u = basis[p]
                    v ^= w
                    coeff ^= u
                if not v:
                    kernel.append(coeff)

            def char(w):
                signed = (w & a & self.plus).bit_count() - (w & a & self.minus).bit_count()
                assert signed % 2 == 0
                return signed // 2 & 1
            constraints = [(k, char(lin(self.hrows, k))) for k in kernel]
            queries = []
            for l in self.lrows:
                target = lin(self.ccols, l & active)
                coeff = 0
                while target:
                    p = target.bit_length() - 1
                    if p not in basis:
                        break
                    v, u = basis[p]
                    target ^= v
                    coeff ^= u
                queries.append(None if target else (coeff, char(l ^ lin(self.hrows, coeff))))
            self.cache[s] = (len(basis), constraints, queries, a)
            return self.cache[s]

        def evaluate(self, state, logical=False):
            s = state & self.xmask
            b = state >> self.zoff
            bh = self.hgrade(b)
            r, conditions, queries, a = self.compile(s)
            if any((parity(k & bh) != v for k, v in conditions)):
                return (None, None)
            grades = None
            if logical:
                grades = [0 if q is None else -1 if b >> self.nhx + j & 1 ^ parity(q[0] & bh) ^ q[1] else 1 for j, q in enumerate(queries)]
            return (r, grades)

    def lin(cols, word):
        out = 0
        while word:
            b = word & -word
            word ^= b
            out ^= cols[b.bit_length() - 1]
        return out

    def each(word):
        while word:
            bit = word & -word
            word ^= bit
            yield (bit.bit_length() - 1)

    class Section:
        """A simulation coordinate choice, not a decoder for unknown faults."""

        def __init__(self, H):
            self.cols = list(map(bits, H.T))
            self.basis = {}
            self.cache = {0: 0}
            for j, col in enumerate(self.cols):
                v = col
                w = 1 << j
                while v:
                    p = v.bit_length() - 1
                    if p not in self.basis:
                        self.basis[p] = (v, w)
                        break
                    u, z = self.basis[p]
                    v ^= u
                    w ^= z

        def __call__(self, s):
            if s in self.cache:
                return self.cache[s]
            v = s
            w = 0
            while v:
                u, z = self.basis[v.bit_length() - 1]
                v ^= u
                w ^= z
            self.cache[s] = w
            return w

    def pauli_vector(vec, x, z):
        out = np.zeros(8, complex)
        phase = 1j ** (x & z).bit_count()
        for j in range(8):
            out[j ^ x] = phase * (-1 if (z & j).bit_count() % 2 else 1) * vec[j]
        return out

    class LogicalResource:

        def __init__(self, engine):
            self.engine = engine
            self.C = np.vstack([engine.H, A['LX']])
            assert rank(self.C) == 62
            self.cols = list(map(bits, self.C.T))
            self.nh = len(engine.H)
            self.cache = {}
            self.graphs = {}
            self.f = R['source_logical_Z_combinations']
            self.v = R['carried_X'] @ R['all_carried_Z'].T % 2
            assert np.array_equal(self.v @ self.f.T % 2, np.eye(3, dtype=np.uint8))
            assert rank(np.vstack([R['HX'], self.v @ R['all_carried_X'] % 2 ^ R['carried_X']])) == rank(R['HX'])
            self.observables = []
            for code in range(64):
                x, z = (code & 7, code >> 3)
                p = stim.PauliString(62)
                for axis, mask, rows in [('X', x, self.v), ('Z', z, self.f)]:
                    for j in each(mask):
                        q = stim.PauliString(62)
                        for k in np.flatnonzero(rows[j]):
                            q[self.nh + int(k)] = axis
                        p *= q
                p *= 1j ** (x & z).bit_count()
                assert p.sign in [-1, 1]
                self.observables.append(p)
            self.characters = []
            self.orbit = {}
            magic = np.ones(8, complex) / np.sqrt(8)
            magic[7] *= -1
            for code in range(64):
                chi = pauli_vector(magic, code & 7, code >> 3)
                chi[7] *= -1
                chars = np.array([round(float(np.vdot(chi, pauli_vector(chi, j & 7, j >> 3)).real)) for j in range(64)], np.int8)
                assert np.count_nonzero(chars) == 8
                self.characters.append(chars)
                assert chars.tobytes() not in self.orbit
                self.orbit[chars.tobytes()] = code
            self.logical_phase_columns = list(map(bits, self.v.T))
            self.hmask = sum((1 << int(j) for j in self.engine.hids))
            self.phase_signs = [np.array([-1 if (code & 7 & z).bit_count() % 2 else 1 for code in range(64)], np.int8) for z in range(8)]

        def graph(self, sx):
            if sx in self.graphs:
                return self.graphs[sx].copy()
            a = self.engine.repair(sx)
            phase = np.zeros(62, np.int16)
            edges = set()
            for q in each(a & self.engine.active):
                sites = list(each(self.cols[q]))
                phase[sites] -= int(A['T_exponents'][q])
                for edge in combinations(sites, 2):
                    if edge in edges:
                        edges.remove(edge)
                    else:
                        edges.add(edge)
            sim = stim.TableauSimulator()
            sim.h(*range(62))
            for j, t in enumerate(phase % 4):
                if t == 1:
                    sim.s(j)
                elif t == 2:
                    sim.z(j)
                elif t == 3:
                    sim.s_dag(j)
            for i, j in edges:
                sim.cz(i, j)
            self.graphs[sx] = sim.copy()
            return sim

        def state(self, sx, beta):
            z = lin(self.logical_phase_columns, beta >> len(A['HX']))
            gauge = beta & self.hmask
            if sx == 0:
                if gauge:
                    return (None, None, None)
                orbit = z << 3
                return (0, self.characters[orbit], orbit)
            key = (sx, gauge)
            if key in self.cache:
                r, chars, orbit = self.cache[key]
                if r is None:
                    return (r, chars, orbit)
                return (r, chars * self.phase_signs[z], None if orbit is None else orbit ^ z << 3)
            sim = self.graph(sx)
            bg = sum(((gauge >> j & 1) << k for k, j in enumerate(self.engine.hids)))
            qs = list(each(bg))
            if qs:
                sim.z(*qs)
            r = 0
            for j in range(self.nh):
                v = sim.peek_x(j)
                if v == -1:
                    self.cache[key] = (None, None, None)
                    return self.cache[key]
                if v == 0:
                    r += 1
                    sim.postselect_x(j, desired_value=False)
            chars = np.array([sim.peek_observable_expectation(p) for p in self.observables], np.int8)
            orbit = self.orbit.get(chars.tobytes())
            purity = float(chars @ chars.astype(np.int16)) / 8
            assert 0.125 <= purity <= 1
            self.cache[key] = (r, chars, orbit)
            return (r, chars * self.phase_signs[z], None if orbit is None else orbit ^ z << 3)

        def score(self, sx, beta, residual_pauli):
            r, chars, orbit = self.state(sx, beta)
            assert r is not None
            fid = int(chars.astype(np.int16) @ self.characters[residual_pauli].astype(np.int16)) / 8
            assert 0 <= fid <= 1
            if fid == 1:
                assert orbit == residual_pauli
            ax = residual_pauli & 7
            bz = residual_pauli >> 3
            expectations = []
            for i in range(3):
                j, k = [q for q in range(3) if q != i]
                z = (ax >> k & 1) << j | (ax >> j & 1) << k
                code = 1 << i | z << 3
                sign = -1 if bz >> i & 1 ^ (ax >> j & 1) * (ax >> k & 1) else 1
                expectations.append(sign * int(chars[code]))
            logical_failure = any((v != 1 for v in expectations))
            assert logical_failure == (fid != 1)
            return dict(fidelity=fid, CCZ_stabilizer_expectations=expectations, logical_failure=logical_failure, Pauli_orbit=orbit, residual_logical_Pauli=None if orbit is None else orbit ^ residual_pauli, non_Pauli_distortion=orbit is None, acceptance_probability=2.0 ** (-r))

@section('likelihood_local_refine')
def likelihood_local_refine():
    global HistoryNormalizer, LikelihoodLocalRefiner, MPERecoveryCertificate, Path, PhysicalAliases, combinations, gzip, hashlib, json, math, pickle, time

    from pathlib import Path

    from itertools import combinations

    import gzip, hashlib, json, math, pickle, time

    PhysicalAliases = component('categorical_oracle').PhysicalAliases

    HistoryNormalizer = component('history_normalize').HistoryNormalizer

    MPERecoveryCertificate = component('mpe_recovery_certificate').MPERecoveryCertificate

    class LikelihoodLocalRefiner:

        def __init__(self, physical):
            self.physical = physical
            self.cat = physical.cat
            self.normalizer = HistoryNormalizer(physical)
            self.certificate = MPERecoveryCertificate(physical)
            self.by_h = self.cat.by_h

        def solve(self, q, groups, seconds=10.0):
            began = time.monotonic()
            current, initial = self.normalizer.simplify(groups, max_seconds=1.0)
            proof = self.certificate.certify(q, current)
            assert 'joint_history_cost' in proof
            steps = []
            evaluated = 0
            seen = set()
            while time.monotonic() - began < seconds:
                old_score = proof['joint_history_cost']
                neighbors = {}
                timed = False
                for count in [1, 2, 3]:
                    for removed in combinations(current, count):
                        hh = 0
                        for g in removed:
                            hh ^= self.cat.h[g]
                        alternatives = ([None] if not hh else []) + self.by_h.get(hh, [])
                        for replacement in alternatives:
                            gs = set(current) ^ set(removed)
                            if replacement is not None:
                                if replacement in gs:
                                    gs.remove(replacement)
                                else:
                                    gs.add(replacement)
                            if gs == set(current):
                                continue
                            gs = self.normalizer.fold_gates(gs)
                            if gs in seen:
                                continue
                            floor = float(self.cat.costs[list(gs)].sum())
                            if floor < old_score - 1e-08:
                                neighbors[gs] = floor
                        if time.monotonic() - began >= seconds:
                            timed = True
                            break
                    if timed:
                        break
                best = current
                best_proof = proof
                for gs, floor in sorted(neighbors.items(), key=lambda a: (a[1], a[0])):
                    if floor >= best_proof['joint_history_cost'] - 1e-08:
                        break
                    if time.monotonic() - began >= seconds:
                        break
                    seen.add(gs)
                    evaluated += 1
                    candidate = self.certificate.certify(q, gs)
                    if 'joint_history_cost' in candidate and candidate['joint_history_cost'] < best_proof['joint_history_cost'] - 1e-08:
                        best = gs
                        best_proof = candidate
                if best == current:
                    break
                assert best_proof['joint_history_cost'] < proof['joint_history_cost'] - 1e-08
                steps.append(dict(before=len(current), after=len(best), old_cost=proof['joint_history_cost'], new_cost=best_proof['joint_history_cost'], decision=best_proof['decision']))
                current = best
                proof = best_proof
                print(json.dumps(dict(stage='EXACT_LIKELIHOOD_LOCAL_STEP', **steps[-1])), flush=True)
            return dict(groups=current, proof=proof, seconds=time.monotonic() - began, steps=steps, evaluated=evaluated, global_mpe_certified=False)

@section('local_history_front')
def local_history_front():
    global Counter, LocalHistoryFront, PairIndex, np, product

    from itertools import product

    from collections import Counter

    import numpy as np

    PairIndex = component('pair_index').PairIndex

    class LocalHistoryFront:

        def __init__(self, cat, certificate, keep=12, max_faults=4, max_local_faults=2, cache_limit=100000):
            self.cat = cat
            self.certificate = certificate
            self.keep = keep
            self.max_faults = max_faults
            self.max_local_faults = max_local_faults
            self.triples = [None] * 3
            self.cache = [{} for b in range(3)]
            self.ids = [[] for b in range(3)]
            self.by_h = [{} for b in range(3)]
            self.counts = Counter()
            self.cache_limit = cache_limit
            self.zero = {}
            self.response_group = {(h, t): g for g, (h, t) in enumerate(zip(cat.h, cat.tags))}
            self.compact_cache = {}
            for g, (h, t) in enumerate(zip(cat.h, cat.tags)):
                if h & (1 << 637) - 1 or t & (1 << 189) - 1:
                    continue
                if not h:
                    beta = t >> 189 & (1 << 56) - 1
                    self.zero.setdefault(beta, []).append(g)
                    continue
                touched = []
                for b in range(3):
                    mask = (1 << 38) - 1 << 637 + 38 * b | (1 << 140) - 1 << 782 + 140 * b | (1 << 140) - 1 << 1314 + 140 * b
                    if h & mask:
                        touched.append((b, mask))
                if len(touched) != 1 or h & ~touched[0][1]:
                    continue
                b = touched[0][0]
                self.ids[b].append(g)
            self.local_h = []
            self.index = []
            for b in range(3):
                hh = [self.local(cat.h[g], b) for g in self.ids[b]]
                self.local_h.append(hh)
                for i, h in enumerate(hh):
                    self.by_h[b].setdefault(h, []).append(i)
                self.index.append(PairIndex(hh, width=318))
            for beta, gs in self.zero.items():
                gs.sort(key=lambda g: (cat.costs[g], g))

        @staticmethod
        def local(h, b):
            return h >> 637 + 38 * b & (1 << 38) - 1 | (h >> 782 + 140 * b & (1 << 140) - 1) << 38 | (h >> 1314 + 140 * b & (1 << 140) - 1) << 178

        def block(self, b, target):
            if target in self.cache[b]:
                self.counts['local_cache_hit'] += 1
                return self.cache[b][target]
            self.counts['local_cache_miss'] += 1
            if not target:
                return [((), 0, 0.0)]
            candidates = []
            for i in self.by_h[b].get(target, []):
                g = self.ids[b][i]
                candidates.append(((g,), self.cat.tags[g], float(self.cat.costs[g])))
            for i, j in self.index[b].pairs(target):
                if i == j:
                    continue
                a = self.ids[b][i]
                z = self.ids[b][j]
                candidates.append(((a, z), self.cat.tags[a] ^ self.cat.tags[z], float(self.cat.costs[a] + self.cat.costs[z])))
            if not candidates and self.max_local_faults >= 3:
                if self.triples[b] is None:
                    from types import SimpleNamespace
                    TripleIndex = component('search').TripleIndex
                    proxy = SimpleNamespace(h=[self.cat.h[g] for g in self.ids[b]], tags=[1] * len(self.ids[b]), costs=np.asarray([self.cat.costs[g] for g in self.ids[b]]))
                    self.triples[b] = TripleIndex(proxy)
                    self.triples[b].prepare_fast()
                raw = (target & (1 << 38) - 1) << 637 + 38 * b | (target >> 38 & (1 << 140) - 1) << 782 + 140 * b | target >> 178 << 1314 + 140 * b
                triples, lower, stats = self.triples[b].find(raw, keep=256)
                for row, cost in zip(triples, lower):
                    gs = tuple((self.ids[b][int(i)] for i in row))
                    tag = 0
                    for g in gs:
                        tag ^= self.cat.tags[g]
                    candidates.append((gs, tag, float(cost)))
                self.counts['local_three_queries'] += 1
            candidates.sort(key=lambda r: (r[2], r[0]))
            out = []
            seen = set()
            for gs, t, cost in candidates:
                if t in seen:
                    continue
                seen.add(t)
                out.append((gs, t, cost))
                if len(out) >= self.keep:
                    break
            if len(self.cache[b]) < self.cache_limit:
                self.cache[b][target] = out
            return out

        def compact(self, groups):
            key = tuple(sorted(groups))
            if key in self.compact_cache:
                return self.compact_cache[key]
            current = key
            while len(current) >= 2:
                best = current
                best_cost = sum((self.cat.costs[g] for g in current))
                from itertools import combinations
                for count in [2, 3]:
                    if len(current) < count:
                        continue
                    for chosen in combinations(current, count):
                        h = tag = 0
                        for g in chosen:
                            h ^= self.cat.h[g]
                            tag ^= self.cat.tags[g]
                        replacement = self.response_group.get((h, tag))
                        if replacement is None:
                            continue
                        others = set(current) - set(chosen)
                        if replacement in others:
                            others.remove(replacement)
                        else:
                            others.add(replacement)
                        candidate = tuple(sorted(others))
                        cost = sum((self.cat.costs[g] for g in candidate))
                        if cost < best_cost - 1e-10:
                            best = candidate
                            best_cost = cost
                if best == current:
                    break
                current = best
                self.counts['exact_native_history_compactions'] += 1
            if len(self.compact_cache) < 100000:
                self.compact_cache[key] = current
            return current

        def solve(self, q):
            lists = [self.block(b, self.local(q.target, b)) for b in range(3)]
            if any((not v for v in lists)):
                return dict(resolved=False, stage='local_history_list_miss')
            best = None
            known = q.known_tag_shift >> 189 & (1 << 56) - 1
            for rows in product(*lists):
                gs = rows[0][0] + rows[1][0] + rows[2][0]
                if len(gs) > self.max_faults or len(set(gs)) != len(gs):
                    continue
                tag = rows[0][1] ^ rows[1][1] ^ rows[2][1]
                lower = sum((row[2] for row in rows))
                missing = tag >> 189 & (1 << 56) - 1 ^ known
                variants = [gs] if not missing else [gs + (g,) for g in self.zero.get(missing, [])[:4] if len(gs) < self.max_faults and g not in gs]
                expanded = []
                for groups in variants:
                    if len(groups) >= 4 and sum((self.cat.costs[g] for g in groups)) >= self.certificate.bound(q.target)[0] - 1e-08:
                        folded = self.compact(groups)
                        if folded != tuple(sorted(groups)):
                            expanded.append(folded)
                    expanded.append(groups)
                for groups in expanded:
                    lower = sum((self.cat.costs[g] for g in groups))
                    if best is not None and lower > best['negative_log_likelihood_up_to_common_constant'] + 1e-10:
                        continue
                    if len(groups) <= 4:
                        candidate = self.cat.candidate(groups, q.known_tag_shift)
                        if candidate is None:
                            continue
                    else:
                        proof = self.certificate.certify(q, groups)
                        if 'joint_history_cost' not in proof:
                            continue
                        candidate = dict(groups=list(groups), response_tag=proof['response_tag'], decision=proof['decision'], events=proof['physical_events'], fault_count=proof['physical_faults'], negative_log_likelihood_up_to_common_constant=proof['joint_history_cost'])
                    h = 0
                    for g in groups:
                        h ^= self.cat.h[g]
                    assert h == q.target
                    if best is None or candidate['negative_log_likelihood_up_to_common_constant'] < best['negative_log_likelihood_up_to_common_constant']:
                        best = candidate
                    if len(candidate['groups']) <= 4 and candidate['negative_log_likelihood_up_to_common_constant'] < self.certificate.bound(q.target)[0] - 1e-08:
                        proof = self.certificate.certify(q, candidate['groups'])
                        if proof['certified_MPE_recovery']:
                            return dict(candidate, resolved=True, stage='local_native_history', physical_faults=proof['physical_faults'], joint_history_cost=proof['joint_history_cost'], certified_MPE_recovery=True, proof=proof)
            if best is None:
                return dict(resolved=False, stage='local_history_no_admissible_join')
            proof = self.certificate.certify(q, best['groups'])
            return dict(best, resolved=True, stage='local_native_history', physical_faults=proof['physical_faults'], joint_history_cost=proof['joint_history_cost'], certified_MPE_recovery=proof['certified_MPE_recovery'], proof=proof)

        def solve_separable(self, q):
            """Propose mixed histories from native X and phase/metacheck lists.

            The split is only a proposal. solve() still replays the full record,
            enforces physical location exclusivity and scores the exact Born factor.
            """
            restore = {}
            try:
                for b in range(3):
                    target = self.local(q.target, b)
                    old = self.block(b, target)
                    if old:
                        continue
                    x = target & (1 << 140) - 1 << 38
                    z = target ^ x
                    if not x or not z:
                        return dict(resolved=False, stage='local_separable_list_miss')
                    xx = self.block(b, x)
                    zz = self.block(b, z)
                    if not xx or not zz:
                        return dict(resolved=False, stage='local_separable_list_miss')
                    rows = {}
                    for aa, bb in product(xx, zz):
                        gs = self.compact(tuple(sorted(set(aa[0]) ^ set(bb[0]))))
                        h = tag = 0
                        for g in gs:
                            h ^= self.cat.h[g]
                            tag ^= self.cat.tags[g]
                        assert self.local(h, b) == target
                        cost = sum((self.cat.costs[g] for g in gs))
                        if tag not in rows or cost < rows[tag][2]:
                            rows[tag] = (gs, tag, cost)
                    restore[b, target] = old
                    self.cache[b][target] = sorted(rows.values(), key=lambda a: (a[2], a[0]))[:self.keep]
                result = self.solve(q)
                result['stage'] = 'local_separable_native_history'
                return result
            finally:
                for (b, target), old in restore.items():
                    self.cache[b][target] = old

@section('memory_cpu')
def memory_cpu():
    global configure_license, libraries, reference
    from decoders.ccz_common.factory_tools import libraries, reference
    from decoders.shared.parity_ip import configure_license


@section('mpe_recovery_certificate')
def mpe_recovery_certificate():
    global MPERecoveryCertificate, Path, PhysicalAliases, hashlib, json, math, np

    from pathlib import Path

    import hashlib

    import json

    import math

    import numpy as np

    PhysicalAliases = component('categorical_oracle').PhysicalAliases

    class MPERecoveryCertificate:

        def __init__(self, physical=None):
            self.physical = physical or PhysicalAliases()
            cat = self.physical.cat
            import os
            path = Path(os.environ['QEC_224_DISTANCE_CERTIFICATE'])
            theorem = json.loads(path.read_text())
            if theorem['certificate_sha256'] != '554af788115d8662fa66b2611c12bda31d9512b1410681b17390136d1c49391b' or not theorem['full_factory_fault_distance_certified'] or theorem['accepted_fault_distance_lower_bound'] != 5:
                raise ValueError('The 224-qubit decoder requires the bound distance-five measurement certificate')
            validate_public = component('frame_rule').validate_public
            self.validate_public = validate_public
            self.theorem_SHA256 = theorem['certificate_sha256']
            self.cheap = float(cat.minimum_fault_cost)
            self.noncheap = min((float(loc['cost']) for loc in cat.locations if loc['cost'] > self.cheap + 1e-08))
            self.cheap_basis = {}
            for h, cost in zip(cat.h, cat.costs):
                if abs(float(cost) - self.cheap) > 1e-08:
                    continue
                v = int(h)
                while v:
                    pivot = v.bit_length() - 1
                    if pivot not in self.cheap_basis:
                        self.cheap_basis[pivot] = v
                        break
                    v ^= self.cheap_basis[pivot]

        def outside_cheap_span(self, target):
            v = int(target)
            while v:
                pivot = v.bit_length() - 1
                if pivot not in self.cheap_basis:
                    return True
                v ^= self.cheap_basis[pivot]
            return False

        def certify(self, q, groups):
            self.validate_public(q)
            cat = self.physical.cat
            groups = list(map(int, groups))
            if q.source_X_outcome or q.target & (1 << 637) - 1:
                raise ValueError('This certificate uses the fixed accepted public interface')
            h = tag = 0
            for group in groups:
                h ^= cat.h[group]
                tag ^= cat.tags[group]
            assert h == q.target, 'A proposed physical explanation must reproduce the complete public record'
            value = cat.physics.interpret(tag, q.known_tag_shift)
            if not value['admissible']:
                return dict(certified_MPE_recovery=False, reason='source_X_inadmissible')
            cost, events = self.physical.assign(groups)
            if events is None:
                return dict(certified_MPE_recovery=False, reason='physical_alias_assignment_not_found')
            score = cost + value['postselection_rank'] * math.log(2.0)
            requires_noncheap = self.outside_cheap_span(q.target)
            bound = 5 * self.cheap + (self.noncheap - self.cheap if requires_noncheap else 0.0)
            proven = len(events) <= 4 and score < bound - 1e-08 and (value['best_conditional_fidelity'] == 1.0)
            return dict(certified_MPE_recovery=bool(proven), history_mpe_certified=False, decision=value['decision'], physical_faults=len(events), physical_events=events, response_tag=tag, joint_history_cost=score, higher_order_negative_log_likelihood_lower_bound=bound, every_explanation_requires_nonreadout_fault=requires_noncheap, bound_margin=bound - score, theorem_SHA256=self.theorem_SHA256, reason='finite_four_fault_uniqueness_and_higher_order_bound' if proven else 'finite_certificate_not_applicable')

@section('native_data_lookup')
def native_data_lookup():
    global NativeDataLookup, Path, ctypes, fcntl, hashlib, library, np, subprocess, tempfile

    import ctypes, fcntl, hashlib, subprocess, tempfile

    from pathlib import Path

    import numpy as np

    def library():
        lib = ctypes.CDLL(native_shared('native_data_lookup'))
        ptr = ctypes.c_void_p
        lib.data_lookup_create.argtypes = [ctypes.c_size_t, ptr, ctypes.c_size_t, ptr, ptr]
        lib.data_lookup_create.restype = ptr
        lib.data_lookup_destroy.argtypes = [ptr]
        lib.data_lookup_find.argtypes = [ptr, ptr, ctypes.c_int, ptr]
        lib.data_lookup_find.restype = ctypes.c_int
        return lib

    class NativeDataLookup:

        def __init__(self, columns, pairs, max_weight):

            def packed(values):
                return np.frombuffer(b''.join((int(v).to_bytes(24, 'little') for v in values)), np.uint64).copy()
            self.lib = library()
            self.max_weight = max_weight
            cols = packed(columns)
            keys = packed(pairs)
            support = np.full((len(pairs), 2), -1, np.int32)
            for j, values in enumerate(pairs.values()):
                support[j, :len(values)] = values
            self.handle = self.lib.data_lookup_create(len(columns), cols.ctypes.data, len(pairs), keys.ctypes.data, support.ctypes.data)

        def find(self, target):
            query = np.frombuffer(int(target).to_bytes(24, 'little'), np.uint64)
            result = np.empty(4, np.int32)
            n = self.lib.data_lookup_find(self.handle, query.ctypes.data, self.max_weight, result.ctypes.data)
            return None if n < 0 else tuple(map(int, result[:n]))

        def __del__(self):
            if getattr(self, 'handle', None):
                self.lib.data_lookup_destroy(self.handle)

@section('native_four_stage')
def native_four_stage():
    global FastFour, FourStage

    FastFour = component('fast_four').FastFour

    class FourStage:

        def __init__(self, decoder):
            self.decoder = decoder
            self.front = decoder.cp._LOCAL
            self.old = self.front.solve
            self.separable = self.front.solve_separable
            self.four = FastFour(self.front)
            self.busy = False
            self.refiner = None
            self.counts = dict(queries=0, resolved=0, invalid_physical_explanation=0, refined=0)
            self.front.solve = self.solve
            decoder.cp._LOCAL_SEPARABLE = False

        def solve(self, q):
            a = self.old(q)
            if a.get('resolved') or self.busy or self.front.max_faults != 6:
                return a
            self.busy = True
            try:
                a = self.separable(q)
            finally:
                self.busy = False
            if a.get('resolved'):
                return a
            engine = self.decoder.cp._ENGINE
            indexed = engine.solve(q)
            if indexed.get('resolved'):
                return a
            engine.cache[q.target, q.known_tag_shift] = indexed
            self.counts['queries'] += 1
            a = self.four.solve(q)
            if not a.get('resolved'):
                return a
            decision = a['decision']
            try:
                w = self.decoder.physical_witness(q, decision, a)
            except AssertionError:
                w = None
            if w is None:
                self.counts['invalid_physical_explanation'] += 1
                return dict(resolved=False, stage='four_local_physical_history_deferred')
            if not a.get('certified_MPE_recovery'):
                if self.refiner is None:
                    LikelihoodLocalRefiner = component('likelihood_local_refine').LikelihoodLocalRefiner
                    self.refiner = LikelihoodLocalRefiner(self.decoder.cp._FRONT.certificate.physical)
                    simplify = self.refiner.normalizer.simplify
                    self.refiner.normalizer.simplify = lambda groups, **kw: simplify(groups, **dict(kw, max_seconds=min(0.00025, kw.get('max_seconds', 0.00025))))
                candidate = self.refiner.solve(q, a['groups'], seconds=0.001)
                try:
                    alternative = self.decoder.physical_witness(q, candidate['proof']['decision'], candidate)
                except AssertionError:
                    alternative = None
                if alternative is not None and alternative['score'] < w['score'] - 1e-08:
                    a = dict(candidate, resolved=True, decision=candidate['proof']['decision'], certified_MPE_recovery=candidate['proof']['certified_MPE_recovery'])
                    w = alternative
                    self.counts['refined'] += 1
            a.update(_native_physical_witness=w, stage='four_local_likelihood_review')
            self.counts['resolved'] += 1
            return a

@section('native_local')
def native_local():
    global MASK189, NativeLocal, NativeWitness, Path, ctypes, hashlib, json, lin, np, os, time

    from pathlib import Path

    import ctypes, hashlib, json, time, os

    import numpy as np

    lin = component('physics').lin

    NativeWitness = component('packed_witness').NativeWitness

    MASK189 = (1 << 189) - 1

    class NativeLocal:

        def __init__(self, decoder):
            self.decoder = decoder
            front = decoder.cp._LOCAL
            self.front = front
            self.original = decoder.cp.shard
            cat = front.cat
            physical = front.certificate.physical
            lib = ctypes.CDLL(str(native_shared('native_local')))
            self.lib = lib
            ptr = ctypes.c_void_p
            u = ctypes.c_uint32
            w = ctypes.c_uint64
            lib.local224_create.argtypes = [u] + [ptr] * 8 + [w]
            lib.local224_create.restype = ptr
            lib.local224_zero.argtypes = [ptr, w, u, ptr]
            lib.local224_blocks.argtypes = [ptr, u, u] + [ptr] * 4
            lib.local224_batch.argtypes = [ptr, u] + [ptr] * 6
            lib.local224_refine.argtypes = [ptr, ptr, u, ptr, ptr, ptr]
            lib.local224_refine.restype = ctypes.c_int
            n = len(cat.h)
            hs = np.frombuffer(b''.join((int(h).to_bytes(232, 'little') for h in cat.h)), np.uint64)
            tags = np.frombuffer(b''.join((int(t).to_bytes(40, 'little') for t in cat.tags)), np.uint64)
            costs = np.asarray(cat.costs, np.float64)
            loc = np.asarray([a[0][1] for a in physical.aliases], np.uint32)
            masks = np.asarray([a[0][2] for a in physical.aliases], np.uint32)
            plen = np.asarray([len(a) for a in physical.aliases], np.uint32)
            assert int(masks.max()) < 16 and max(decoder.catalog_to_packet.values()) < 1 << 20
            c = decoder.channel
            engine = c.physics.engine
            zero = engine.compile(0)
            assert zero[0] == 0 and set(zero[1]) == {(1 << i, 0) for i in range(len(engine.H))}, 'Zero-displacement exact acceptance must be the identity'
            nhx = len(component('ler_model').A['HX'])
            phase = c.physics.resource.logical_phase_columns
            gauge = c.physics.resource.hmask
            assert gauge.bit_length() <= 64
            decisions = np.asarray([0 if int(t) & MASK189 else int(t) >> 254 & 63 ^ lin(phase, (int(t) >> 189 & (1 << 65) - 1) >> nhx) << 3 for t in cat.tags], np.uint32)
            raw_h = []
            for g, t in enumerate(cat.tags):
                if int(t) & MASK189:
                    raw_h.append(int(cat.h[g]))
                    loc[g] = np.uint32(4294967295)
                    continue
                j = decoder.catalog_to_packet[int(loc[g])]
                r = c.locations[j]
                v = lin(r['atoms'], int(masks[g]))
                raw_h.append(v & (1 << 1846) - 1)
                if v >> 1846 != int(t):
                    loc[g] = np.uint32(4294967295)
            raw_h = np.frombuffer(b''.join((h.to_bytes(232, 'little') for h in raw_h)), np.uint64)
            self.handle = lib.local224_create(n, hs.ctypes.data, tags.ctypes.data, raw_h.ctypes.data, costs.ctypes.data, loc.ctypes.data, masks.ctypes.data, plen.ctypes.data, decisions.ctypes.data, gauge)
            for key, gs in front.zero.items():
                ids = np.asarray(gs[:4], np.uint32)
                lib.local224_zero(self.handle, key, len(ids), ids.ctypes.data)
            self.known_keys = [set() for b in range(3)]
            for b, cache in enumerate(front.cache):
                self.insert(b, cache)
            self.counts = dict(queries=0, resolved=0, fallback=0)
            self.four_stage = None
            if os.environ.get('FACTORY224_FAST_FOUR') == '1':
                FourStage = component('native_four_stage').FourStage
                self.four_stage = FourStage(decoder)

        def insert(self, b, cache):
            if not cache:
                return
            keys = list(cache)
            packed = np.frombuffer(b''.join((int(k).to_bytes(40, 'little') for k in keys)), np.uint64)
            key_offsets = [0]
            row_offsets = [0]
            groups = []
            for key in keys:
                for gs, tag, cost in cache[key]:
                    groups.extend(gs)
                    row_offsets.append(len(groups))
                key_offsets.append(len(row_offsets) - 1)
            ko = np.asarray(key_offsets, np.uint64)
            ro = np.asarray(row_offsets, np.uint64)
            gg = np.asarray(groups, np.uint32)
            self.lib.local224_blocks(self.handle, b, len(keys), packed.ctypes.data, ko.ctypes.data, ro.ctypes.data, gg.ctypes.data)
            self.known_keys[b].update(keys)

        def shard(self, task):
            lane, queries = task
            if not queries:
                return self.original(task)
            eligible = []
            other = []
            for index, q in queries:
                if q.known_tag_shift or q.source_X_outcome or q.frame_main_Z or q.frame_source_shift or q.source_admission or q.target & (1 << 782) - 1:
                    other.append((index, q))
                    continue
                assert q.receiver_X_syndrome == q.target >> 782 & (1 << 532) - 1 and q.receiver_Z_syndrome == q.target >> 1314
                eligible.append((index, q))
            rows, details = self.kernel(eligible)
            accepted = {index for index, decision, route, cert in rows}
            other.extend(((index, q) for index, q in eligible if index not in accepted))
            if os.environ.get('FACTORY224_NATIVE_COLD') == '1':
                cold = [(index, q) for index, q in eligible if index not in accepted]
                computed_entries = [{} for _ in range(3)]
                for index, q in cold:
                    for b in range(3):
                        target = self.front.local(q.target, b)
                        if target and target not in self.known_keys[b]:
                            computed_entries[b][target] = self.front.block(b, target)
                for b in range(3):
                    self.insert(b, computed_entries[b])
                new_rows, new_details = self.kernel(cold)
                new_ids = {i for i, d, r, c in new_rows}
                rows += new_rows
                details.update(new_details)
                other = [(i, q) for i, q in other if i not in new_ids]
            self.counts['queries'] += len(queries)
            self.counts['resolved'] += len(rows)
            self.counts['fallback'] += len(other)
            result = self.original((lane, sorted(other))) if other else dict(lane=lane, rows=[], counts={}, pending=[], details={}, seconds=0.0)
            if other:
                for b in range(3):
                    computed_entries = {}
                    for _, q in other:
                        target = self.front.local(q.target, b)
                        if target and target not in self.known_keys[b] and (target in self.front.cache[b]):
                            computed_entries[target] = self.front.cache[b][target]
                    self.insert(b, computed_entries)
            result['rows'] += rows
            result['details'].update(details)
            return result

        def refine(self, q, groups):
            if q.known_tag_shift or len(groups) > 12:
                return None
            target = np.frombuffer(int(q.target).to_bytes(232, 'little'), np.uint64)
            gs = np.asarray(groups, np.uint32)
            out = np.empty(13, np.uint32)
            score = np.empty(1, np.float64)
            if not self.lib.local224_refine(self.handle, target.ctypes.data, len(gs), gs.ctypes.data, out.ctypes.data, score.ctypes.data):
                return None
            groups = list(map(int, out[1:1 + int(out[0])]))
            proof = self.front.certificate.certify(q, groups)
            if 'joint_history_cost' not in proof:
                return None
            assert abs(proof['joint_history_cost'] - score[0]) < 1e-08
            return dict(groups=groups, proof=proof, decision=proof['decision'], resolved=True, certified_MPE_recovery=proof['certified_MPE_recovery'])

        def kernel(self, eligible):
            n = len(eligible)
            targets = np.frombuffer(b''.join((int(q.target).to_bytes(232, 'little') for i, q in eligible)), np.uint64)
            bounds = np.asarray([self.front.certificate.bound(q.target)[0] for i, q in eligible], np.float64)
            success = np.zeros(n, np.uint32)
            out = np.zeros((n, 20), np.uint32)
            tags = np.zeros((n, 5), np.uint64)
            scores = np.zeros(n, np.float64)
            self.lib.local224_batch(self.handle, n, targets.ctypes.data, bounds.ctypes.data, success.ctypes.data, out.ctypes.data, tags.ctypes.data, scores.ctypes.data)
            rows = []
            details = {}
            for at, (index, q) in enumerate(eligible):
                if not success[at]:
                    continue
                r = out[at]
                count = int(r[0])
                decision = int(r[19])
                tag = int.from_bytes(tags[at].tobytes(), 'little')
                score = float(scores[at])
                certified = int(success[at]) == 1
                assert count <= 6 and (not certified or (count <= 4 and score < bounds[at] - 1e-08))
                events = [(self.decoder.catalog_to_packet[int(r[7 + j])], int(r[13 + j])) for j in range(count)]
                if score < 70.0:
                    details[index] = {'_native_physical_witness': NativeWitness.from_events(q.target, tag, score, decision, events)}
                else:
                    value = q.target | tag << 1846
                    witness = dict(value=hex(value), score=score, decision=decision, Born_probability=1.0, events=events, physical_faults=count, best_conditional_fidelity=1.0, public_record_only=True, selected_by_public_decoder=True)
                    groups = list(map(int, r[1:1 + count]))
                    locations = list(map(int, r[7:7 + count]))
                    masks = list(map(int, r[13:13 + count]))
                    proof = dict(certified_MPE_recovery=certified, history_mpe_certified=False, decision=decision, physical_faults=count, physical_events=[(j, m, g) for j, m, g in zip(locations, masks, groups)], response_tag=tag, joint_history_cost=score, higher_order_negative_log_likelihood_lower_bound=float(bounds[at]), theorem_SHA256=self.front.certificate.theorem_SHA256)
                    details[index] = dict(resolved=True, groups=groups, decision=decision, proof=proof, _native_physical_witness=witness)
                rows.append((index, decision, 'local_native_history_' + ('certified' if certified else 'approximate'), certified))
            return (rows, details)

@section('observed_bp')
def observed_bp():
    global ObservedBP, Path, ct, np, subprocess, vector, word

    import ctypes as ct

    from pathlib import Path

    import subprocess

    import numpy as np

    vector = component('decoder').vector

    word = component('decoder').word

    class ObservedBP:

        def __init__(self, d):
            self.decoder = d
            self.front = d.cp._FRONT
            self.lib = ct.CDLL(native_shared('observed_bp.c'))
            self.kernel = self.lib.observed_bp_decode
            ptr = ct.POINTER(ct.c_int)
            byte = ct.POINTER(ct.c_uint8)
            orig = self.front.first.context.g['_G']['lib'].checkserial_bp_decode_fast
            self.kernel.argtypes = list(orig.argtypes) + [ptr, ptr, byte, ct.c_int]
            self.kernel.restype = None
            self.items = []
            for p in (self.front.first, self.front.second):
                h = p.context.H
                obs = p.m['H'][:p.m['public_rows']]
                n = h.shape[1]
                self.items.append(dict(p=p, indptr=np.ascontiguousarray(h.indptr, np.int32), indices=np.ascontiguousarray(h.indices, np.int32), obs_ptr=np.ascontiguousarray(obs.indptr, np.int32), obs_idx=np.ascontiguousarray(obs.indices, np.int32), llr=np.empty(n, np.float32), c2v=np.empty(h.nnz, np.float32), order=np.empty(h.shape[0], np.int32), bits=np.empty(n, np.uint8)))

        def proposal(self, q, index, side):
            item = self.items[side]
            p = item['p']
            h = p.context.H
            raw = vector(p.models.target(p.m, q), p.m['public_rows'])
            public = np.ascontiguousarray(np.asarray(p.m['public_transform'] @ raw).ravel() & 1, np.uint8)
            rhs = np.r_[public, np.zeros(h.shape[0] - len(public), np.uint8)]
            pi = ct.POINTER(ct.c_int)
            pb = ct.POINTER(ct.c_uint8)
            pf = ct.POINTER(ct.c_float)
            iters = ct.c_int()
            conv = ct.c_int()
            res = ct.c_int()
            self.kernel(item['indptr'].ctypes.data_as(pi), item['indices'].ctypes.data_as(pi), h.shape[0], h.shape[1], h.nnz, rhs.ctypes.data_as(pb), p.context.channel.ctypes.data_as(pf), 12, p.alpha.ctypes.data_as(pf), ct.c_float(0), 1, ct.c_uint((2410180000 if side == 0 else 3410180000) + int(index) % 10000000), item['llr'].ctypes.data_as(pf), item['c2v'].ctypes.data_as(pf), item['order'].ctypes.data_as(pi), item['bits'].ctypes.data_as(pb), ct.byref(iters), ct.byref(conv), ct.byref(res), item['obs_ptr'].ctypes.data_as(pi), item['obs_idx'].ctypes.data_as(pi), public.ctypes.data_as(pb), len(public))
            if not conv.value:
                return (None, iters.value)
            bits = (item['llr'] < 0).astype(np.uint8)
            if not np.array_equal(np.asarray(p.m['H'][:len(public)] @ bits).ravel() & 1, public):
                return (None, iters.value)
            tag = word(np.asarray(p.m['L'] @ bits).ravel() & 1)
            v = p.context.physics.interpret(tag, q.known_tag_shift)
            if not v['admissible']:
                return (None, iters.value)
            a = dict(resolved=True, decision=v['decision'], response_tag=tag, proposed_GARI_response_bytes=np.packbits(bits[p.m['bare_variables']:], bitorder='little').tobytes())
            try:
                a = self.front.checked(q, a)
                w = self.decoder.physical_witness(q, a['decision'], a)
            except AssertionError:
                return (None, iters.value)
            return ((a, w) if w is not None else None, iters.value)

        def solve(self, q, index):
            first, n1 = self.proposal(q, index, 0)
            if first is not None and first[0].get('certified_MPE_recovery'):
                return (first, (n1, 0))
            second, n2 = self.proposal(q, index, 1)
            if second is not None and second[0].get('certified_MPE_recovery'):
                return (second, (n1, n2))
            if first is None or second is None or first[1]['decision'] != second[1]['decision']:
                return (None, (n1, n2))
            return (min((first, second), key=lambda r: r[1]['score']), (n1, n2))

@section('osd1_canonical_candidates')
def osd1_canonical_candidates():
    global BpDecoder, Path, hashlib, json, math, np, rref, time

    from pathlib import Path

    import hashlib, json, math, time

    import numpy as np

    from ldpc import BpDecoder

    def rref(h, rhs, permutation):
        a = h[:, permutation].tocsr()
        basis = {}
        for i in range(a.shape[0]):
            v = 0
            for j in a.indices[a.indptr[i]:a.indptr[i + 1]]:
                v ^= 1 << int(j)
            b = int(rhs[i])
            while v:
                p = (v & -v).bit_length() - 1
                if p not in basis:
                    basis[p] = (v, b)
                    break
                w, c = basis[p]
                v ^= w
                b ^= c
            if not v and b:
                raise ValueError('Inconsistent observed syndrome')
        pivots = sorted(basis)
        for p in reversed(pivots):
            w, c = basis[p]
            mask = 1 << p
            for q in pivots:
                if q >= p:
                    break
                v, b = basis[q]
                if v & mask:
                    basis[q] = (v ^ w, b ^ c)
        return (pivots, [basis[p] for p in pivots])

@section('packed_witness')
def packed_witness():
    global ClassVar, NativeWitness, dataclass

    from dataclasses import dataclass

    from typing import ClassVar

    @dataclass(frozen=True, slots=True)
    class NativeWitness:
        target: int
        response_tag: int
        score: float
        decision: int
        event_bytes: bytes
        Born_probability: ClassVar[float] = 1.0
        best_conditional_fidelity: ClassVar[float] = 1.0
        public_record_only: ClassVar[bool] = True
        selected_by_public_decoder: ClassVar[bool] = True

        @classmethod
        def from_events(cls, target, response_tag, score, decision, events):
            encoded = b''.join(((location << 4 | mask).to_bytes(3, 'little') for location, mask in events))
            return cls(target, response_tag, score, decision, encoded)

        @property
        def value(self):
            return hex(self.target | self.response_tag << 1846)

        @property
        def physical_faults(self):
            return len(self.event_bytes) // 3

        @property
        def events(self):
            codes = (int.from_bytes(self.event_bytes[offset:offset + 3], 'little') for offset in range(0, len(self.event_bytes), 3))
            return [(code >> 4, code & 15) for code in codes]

        def __getitem__(self, key):
            return getattr(self, key)

@section('pair_index')
def pair_index():
    global PairIndex, Path, ctypes, hashlib, np, subprocess, sys

    import ctypes

    import hashlib

    from pathlib import Path

    import subprocess

    import sys

    import numpy as np

    class PairIndex:

        def __init__(self, words, width=1846):
            self.lib = ctypes.CDLL(native_shared('pair_index'))
            self.nw = (width + 63) // 64
            data = np.frombuffer(b''.join((int(v).to_bytes(8 * self.nw, 'little') for v in words)), np.uint64).reshape(len(words), self.nw)
            self.lib.pair_index_create.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
            self.lib.pair_index_create.restype = ctypes.c_void_p
            self.lib.pair_index_find.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint64]
            self.lib.pair_index_find.restype = ctypes.c_uint64
            self.lib.pair_index_destroy.argtypes = [ctypes.c_void_p]
            self.handle = self.lib.pair_index_create(len(words), self.nw, data.ctypes.data)
            self.owned_signature_bytes = data.nbytes

        def pairs(self, target):
            raw = np.frombuffer(int(target).to_bytes(8 * self.nw, 'little'), np.uint64)
            result = np.empty((4096, 2), np.uint32)
            count = self.lib.pair_index_find(self.handle, raw.ctypes.data, result.ctypes.data, len(result))
            if count > len(result):
                result = np.empty((count, 2), np.uint32)
                assert self.lib.pair_index_find(self.handle, raw.ctypes.data, result.ctypes.data, count) == count
            return result[:count]

        def __del__(self):
            if getattr(self, 'handle', None):
                self.lib.pair_index_destroy(self.handle)
                self.handle = None

@section('physical_response_score')
def physical_response_score():
    global np, response_from_answer, sparse, time

    import time

    import numpy as np

    from scipy import sparse

    def response_from_answer(answer, model):
        vector = component('decoder').vector
        b = model['bare_variables']
        n = model['H'].shape[1]
        if 'proposed_GARI_response_bytes' in answer:
            return np.unpackbits(np.frombuffer(answer['proposed_GARI_response_bytes'], np.uint8), bitorder='little')[:n - b]
        if 'proposed_GARI_word' in answer:
            return vector(answer['proposed_GARI_word'], n)[b:]
        raise ValueError('Answer has no public GARI response witness')

@section('physics')
def physics():
    global A, BBB_INPUTS, ExactAcceptance, ExactPhysics, G, K, LogicalResource, MISSING, PublicShot, R, Section, bits, dataclass, environment, lin, np

    from dataclasses import dataclass, MISSING

    import numpy as np

    environment = component('environment')

    A = component('ler_model').A

    G = component('ler_model').G

    ExactAcceptance = component('ler_model').ExactAcceptance

    LogicalResource = component('ler_model').LogicalResource

    Section = component('ler_model').Section

    bits = component('ler_model').bits

    lin = component('ler_model').lin

    BBB_INPUTS = component('environment').BBB_INPUTS

    R = dict(np.load(BBB_INPUTS / 'receiver_630.npz'))

    K = R['K']

    @dataclass(frozen=True)
    class PublicShot:
        target: int
        known_tag_shift: int
        receiver_X_syndrome: int
        receiver_Z_syndrome: int
        source_X_outcome: int = 0
        frame_main_Z: int = 0
        frame_source_shift: int = 0
        source_admission: int = 0


    class ExactPhysics:

        def __init__(self):
            self.engine = ExactAcceptance()
            self.resource = LogicalResource(self.engine)
            self.xfill = Section(R['HZ'])
            self.zfill = Section(R['HX'])
            self.xchecks = list(map(bits, R['HZ'].T))
            self.zchecks = list(map(bits, R['HX'].T))
            self.xlogical = list(map(bits, R['carried_Z'].T))
            self.zlogical = list(map(bits, R['carried_X'].T))
            self.xoperators = list(map(bits, R['carried_X']))
            self.zoperators = list(map(bits, R['carried_Z']))
            self.transfer = list(map(bits, K))
            self.cache = {}

        def interpret(self, tag, known=0):
            """Interpret a full proposed response; never change the source frame."""
            key = int(tag) ^ int(known)
            if key in self.cache:
                return self.cache[key]
            sx = key & (1 << 189) - 1
            beta = key >> 189 & (1 << 65) - 1
            rx = key >> 254 & 7
            rz = key >> 257 & 7
            rank, chars, orbit = self.resource.state(sx, beta)
            if rank is None:
                answer = dict(admissible=False, reason='zero_source_X_postselection_probability')
            else:
                if orbit is None:
                    fidelities = np.asarray([int(chars.astype(np.int16) @ c.astype(np.int16)) / 8 for c in self.resource.characters])
                    orbit = int(np.argmax(fidelities))
                    fidelity = float(fidelities[orbit])
                else:
                    fidelity = 1.0
                rx ^= lin(self.xlogical, lin(self.transfer, self.engine.repair(sx)))
                answer = dict(admissible=True, decision=(rx | rz << 3) ^ orbit, postselection_rank=int(rank), best_conditional_fidelity=fidelity, non_Pauli_conditional_state=fidelity < 1.0)
            self.cache[key] = answer
            return answer

        def recovery(self, q, decision):
            x = self.xfill(q.receiver_X_syndrome)
            z = self.zfill(q.receiver_Z_syndrome)
            x ^= lin(self.xoperators, decision & 7 ^ lin(self.xlogical, x))
            z ^= lin(self.zoperators, decision >> 3 ^ lin(self.zlogical, z))
            assert lin(self.xchecks, x) == q.receiver_X_syndrome
            assert lin(self.zchecks, z) == q.receiver_Z_syndrome
            return (x, z)

        def grade(self, truth, answer):
            p = truth['protected_X'] ^ answer['logical_X_recovery'] | (truth['protected_Z'] ^ answer['logical_Z_recovery']) << 3
            return self.resource.score(truth['sx'], truth['beta'], p)

@section('public_decoder')
def public_decoder():
    global Decoder, OrderedDict, Path, gzip, hashlib, pickle, time

    from pathlib import Path

    from collections import OrderedDict

    import gzip, hashlib, pickle, time

    class Decoder:

        def __init__(self, channel):
            witness_pipeline = component('witness_pipeline')
            frozen = component('stream_setup')
            frozen.setup('fast')
            cp = component('cpu_pipeline')
            self.cp = cp
            self.channel = channel
            self.cache = {}
            self.review_count = 0
            self.review_seconds = 0.0
            self.review_improved = 0
            self.refiner = None
            self.heavy_review_count = 0
            cat = cp._FRONT.certificate.physical.cat
            self.catalog_to_packet = {j: channel.origins[loc['stage'], loc['index']] for j, loc in enumerate(cat.locations)}
            self.local_order = OrderedDict()
            self.expensive_order = OrderedDict()
            cp._LOCAL.cache_limit = 1000000
            NativeLocal = component('native_local').NativeLocal
            self.native = NativeLocal(self)
            self.shard = self.native.shard
            ObservedBP = component('observed_bp').ObservedBP
            self.observed_bp = ObservedBP(self)
            previous = self.cp._FRONT.solve

            def faster(q, index):
                candidate, iterations = self.observed_bp.solve(q, index)
                if candidate is None:
                    return previous(q, index)
                answer, witness = candidate
                return dict(answer, resolved=True, stage='paired_observed_BP', _native_physical_witness=witness, public_BP_iterations=iterations)
            self.cp._FRONT.solve = faster

        def physical_witness(self, q, decision, answer):
            if answer is not None and '_native_physical_witness' in answer:
                w = answer['_native_physical_witness']
                assert w['decision'] == decision
                return w
            compact = component('failure_witness').compact
            w = compact(answer, decision)
            if w is None:
                return None
            events = w.get('physical_events')
            if events is None:
                _, events = self.cp._FRONT.certificate.physical.assign(w['groups'])
            if events is None:
                return None
            result = self.channel.history([(self.catalog_to_packet[int(j)], int(mask)) for j, mask, *rest in events])
            assert self.channel.public(int(result['value'], 0)) == q and result['decision'] == decision
            return dict(result, public_record_only=True, selected_by_public_decoder=True)

        def review(self, index, q, decision, answer, witness):
            if witness is None or (witness['score'] < 70.0 and witness['physical_faults'] < 8):
                return (decision, answer, witness, None)
            start = time.monotonic()
            self.review_count += 1
            original = witness
            heavy = original['score'] >= 130.0 or original['physical_faults'] >= 16
            compact = component('failure_witness').compact
            seed = compact(answer, decision)
            if seed is not None and seed.get('groups') is not None:
                if self.refiner is None:
                    LikelihoodLocalRefiner = component('likelihood_local_refine').LikelihoodLocalRefiner
                    self.refiner = LikelihoodLocalRefiner(self.cp._FRONT.certificate.physical)
                    simplify = self.refiner.normalizer.simplify
                    self.refiner.normalizer.simplify = lambda groups, **kwargs: simplify(groups, **dict(kwargs, max_seconds=min(0.01, kwargs.get('max_seconds', 0.01))))
                candidate = self.refiner.solve(q, seed['groups'], seconds=0.02)
                candidate = dict(candidate, resolved=True, decision=candidate['proof']['decision'])
                alternative = self.physical_witness(q, candidate['decision'], candidate)
                if alternative is not None and alternative['score'] < witness['score'] - 1e-08:
                    decision, answer, witness = (candidate['decision'], candidate, alternative)
            if heavy:
                solve_categorical_ip = component('categorical_ip_worker').solve_categorical_ip
                self.heavy_review_count += 1
                candidate = solve_categorical_ip((index, q, dict(seeded=True), 15.0))
                if candidate.get('resolved'):
                    proposed = candidate.get('decision', candidate.get('logical_X_recovery', 0) | candidate.get('logical_Z_recovery', 0) << 3)
                    alternative = self.physical_witness(q, proposed, candidate)
                    if alternative is not None and alternative['score'] < witness['score'] - 1e-08:
                        decision, answer, witness = (proposed, candidate, alternative)
            improved = witness['score'] < original['score'] - 1e-08
            self.review_improved += improved
            seconds = time.monotonic() - start
            self.review_seconds += seconds
            return (decision, answer, witness, dict(trigger='bounded_public_local_review_with_rare_full_model_review', seconds=seconds, improved=improved, heavy_review=heavy, old_cost=original['score'], new_cost=witness['score'], original_faults=original['physical_faults']))

        def solve_many(self, queries):
            ready = {}
            for q in queries:
                key = (q.target, q.known_tag_shift)
                if key in self.cache:
                    ready[key] = self.cache[key]
                    order = self.local_order if key in self.local_order else self.expensive_order
                    order.move_to_end(key)
            unique = {}
            pending = []
            for q in queries:
                key = (q.target, q.known_tag_shift)
                if key not in self.cache and key not in unique:
                    index = len(pending)
                    unique[key] = index
                    pending.append((index, q))
            temporary = {}
            if pending:
                r = self.shard((0, pending))
                details = r['details']
                rows = {i: (d, route, cert) for i, d, route, cert in r['rows']}
                for i, q in pending:
                    d, route, cert = rows[i]
                    w = None if d < 0 else self.physical_witness(q, d, details.get(i))
                    if w is None:
                        route = 'full_GARi64_deferred'
                    d, details[i], w, review = self.review(i, q, d, details.get(i), w)
                    if review and review['improved']:
                        route = 'public_high_cost_likelihood_review'
                        cert = bool(details[i].get('certified_MPE_recovery') or details[i].get('proved_global_individual_categorical_MPE'))
                    result = dict(decision=d if w is not None else -1, route=route, certified=cert, witness=w, review=review)
                    key = (q.target, q.known_tag_shift)
                    temporary[key] = result
                    if result['decision'] >= 0:
                        order = self.local_order if result['route'].startswith('local_') else self.expensive_order
                        limit = 200000 if order is self.local_order else 100000
                        if key not in order and len(order) >= limit:
                            evicted, _ = order.popitem(last=False)
                            self.cache.pop(evicted, None)
                        self.cache[key] = result
                        order[key] = None
                    else:
                        temporary[key] = dict(result, unresolved=True)
            return [ready.get((q.target, q.known_tag_shift), temporary.get((q.target, q.known_tag_shift))) for q in queries]

@section('rare_tail_seed')
def rare_tail_seed():
    global CPUCertifiedFront, CompleteRecordDecoder, DataResponseRecombination, RareTailSeed, as_answer, np

    import numpy as np

    CPUCertifiedFront = component('cpu_paired_front').CPUCertifiedFront

    CompleteRecordDecoder = component('complete_record_decoder').CompleteRecordDecoder

    DataResponseRecombination = component('data_response_recombination').DataResponseRecombination

    class RareTailSeed:

        def __init__(self):
            self.front = CPUCertifiedFront()
            self.recombination = DataResponseRecombination(self.front.first.m, self.front.certificate, max_data_weight=4)
            self.deep = CompleteRecordDecoder(tiers=('A', 'C'), max_hypotheses=4, template_name='complete_record_template_native_receiver.pkl')
            self.deep.context(0)

        def propose(self, index, q):
            answer = self.front.solve(q, index)
            if answer.get('certified_MPE_recovery'):
                proof = answer['proof']
                return dict(groups=[event[2] for event in proof['physical_events']], decision=proof['decision'], score=proof['joint_history_cost'], proof=proof, certified_MPE_recovery=True, recombination='finite4_CPU_seed')
            if answer.get('resolved'):
                pool = [answer]
            else:
                pool = [a for a in answer.get('presentations', []) if a.get('resolved')]
            deep = self.deep.decode([q])[0]
            if deep.get('resolved'):
                pool.append(deep)
            candidates = [candidate for a in pool for candidate in self.recombination.propose(q, a)]
            return min(candidates, key=lambda a: a['score']) if candidates else None

    def as_answer(q, seed, physics, order):
        d = seed['decision']
        x, z = physics.recovery(q, d)
        inverse = np.argsort(order)
        support = inverse[np.asarray(seed['groups'], np.int64)]
        return dict(resolved=True, logical_X_recovery=d & 7, logical_Z_recovery=d >> 3, X_recovery=x, Z_recovery=z, stage='finite4_certified_CPU_seed', proposed_physical_generator_support=list(map(int, support)), proposed_response_tag=seed['proof']['response_tag'], physical_events=seed['proof']['physical_events'], physical_fault_count=seed['proof']['physical_faults'], joint_history_cost=seed['score'], certified_MPE_recovery=True, history_mpe_certified=False, proved_global_individual_categorical_MPE=False, proof=seed['proof'])

@section('reduce_degrees')
def reduce_degrees():
    global HERE, Path, argparse, each, geometry, hashlib, json, math, matrix, np, pair_reduce, pickle, product, random, rank, restore_native, sparse, time, two_row_reduce, words, zero_dependent

    from pathlib import Path

    import argparse

    import hashlib

    import json

    import pickle

    import random

    import math

    import time

    import numpy as np

    from scipy import sparse


    def each(word):
        while word:
            low = word & -word
            word ^= low
            yield (low.bit_length() - 1)

    def words(matrix):
        matrix = matrix.tocsr()
        return [sum((1 << int(j) for j in matrix.indices[matrix.indptr[i]:matrix.indptr[i + 1]])) for i in range(matrix.shape[0])]

    def matrix(rows, width):
        rr, cc = ([], [])
        for i, word in enumerate(rows):
            for j in each(word):
                rr.append(i)
                cc.append(j)
        return sparse.csr_matrix((np.ones(len(rr), np.uint8), (rr, cc)), shape=(len(rows), width))

    def product(a, b):
        c = (a.astype(np.int64) @ b.astype(np.int64)).tocsr()
        c.data &= 1
        c.eliminate_zeros()
        return c.astype(np.uint8)

    def geometry(h):
        r, c = (np.diff(h.tocsr().indptr), np.diff(h.tocsc().indptr))
        return dict(shape=list(h.shape), edges=int(h.nnz), maximum_check_degree=int(r.max(initial=0)), maximum_variable_degree=int(c.max(initial=0)), row_quantiles=np.percentile(r, [50, 90, 99]).tolist(), column_quantiles=np.percentile(c, [50, 90, 99]).tolist())

    def restore_native(m):
        """Undo the saved triangular receiver elimination, including its RHS."""
        public, offset = (m['public_rows'], m['bare_variables'])
        h, u = (m['H'].tocsr(), m['public_transform'].tocsr())
        assert h[:public, :offset].nnz == 0
        current = words(h[:public, offset:])
        original, inverse = ([], [])
        for i in range(public):
            js = u.indices[u.indptr[i]:u.indptr[i + 1]]
            assert i in js and all((j <= i for j in js))
            value, change = (current[i], 1 << i)
            for j in js:
                if j != i:
                    value ^= original[j]
                    change ^= inverse[j]
            original.append(value)
            inverse.append(change)
        inv = matrix(inverse, public)
        assert (product(inv, u) != sparse.eye(public, dtype=np.uint8, format='csr')).nnz == 0
        restored = sparse.hstack([sparse.csr_matrix((public, offset), dtype=np.uint8), matrix(original, h.shape[1] - offset)], format='csr')
        assert (product(inv, h[:public]) != restored).nnz == 0
        return (original, restored, inverse)

    def pair_reduce(values, coordinates, *, sweeps=12):
        """Strictly edge-decreasing elementary row additions, with full witness."""
        values, coordinates = (list(values), list(coordinates))
        history = []
        for sweep in range(sweeps):
            began, changes = (time.monotonic(), 0)
            degree = [v.bit_count() for v in values]
            for i in sorted(range(len(values)), key=lambda j: (degree[j], j)):
                while degree[i]:
                    best = (degree[i], -1, 0)
                    for j, other in enumerate(values):
                        if i == j or not other or degree[j] >= 2 * degree[i]:
                            continue
                        value = values[i] ^ other
                        weight = value.bit_count()
                        if weight < best[0]:
                            best = (weight, j, value)
                    if best[1] < 0:
                        break
                    degree[i], j, values[i] = best
                    coordinates[i] ^= coordinates[j]
                    changes += 1
            item = dict(sweep=sweep, changes=changes, public_edges=sum(degree), maximum_public_row_degree=max(degree), seconds=time.monotonic() - began)
            history.append(item)
            print(json.dumps(item), flush=True)
            if not changes:
                break
        return (values, coordinates, history)

    def rank(rows):
        basis = {}
        for word in rows:
            while word:
                p = word.bit_length() - 1
                if p not in basis:
                    basis[p] = word
                    break
                word ^= basis[p]
        return len(basis)

    def zero_dependent(values, coordinates):
        """Retain a minimum-weight subset basis and all exact zero-RHS tests.

        Pivots are used only to establish dependencies. Independent rows keep
        their original sparse support, avoiding Gaussian fill-in. A dependent
        row is replaced by its exact zero relation, never silently discarded.
        """
        values, coordinates = (list(values), list(coordinates))
        basis = {}
        for i in sorted(range(len(values)), key=lambda j: (values[j].bit_count(), j)):
            value, change = (values[i], coordinates[i])
            while value:
                p = value.bit_length() - 1
                if p not in basis:
                    basis[p] = (value, change)
                    break
                other, delta = basis[p]
                value ^= other
                change ^= delta
            if not value:
                values[i], coordinates[i] = (0, change)
        print(json.dumps(dict(stage='sparse_subset_basis', rank=len(basis), zero_equations=sum((v == 0 for v in values)), edges=sum((v.bit_count() for v in values)), maximum_degree=max((v.bit_count() for v in values)))), flush=True)
        return (values, coordinates)

    def two_row_reduce(values, coordinates, *, target=292, beam=96, sweeps=3):
        """Escape single-addition local minima with two exact row additions."""
        values, coordinates = (list(values), list(coordinates))
        history = []
        for sweep in range(sweeps):
            began = time.monotonic()
            changes = 0
            for i in sorted(range(len(values)), key=lambda j: (-values[j].bit_count(), j)):
                weight = values[i].bit_count()
                if weight <= target:
                    continue
                options = []
                for j, other in enumerate(values):
                    if j != i and other and values[i] & other:
                        v = values[i] ^ other
                        options.append((v.bit_count(), j, v))
                options.sort(key=lambda v: (v[0], v[1]))
                best = (weight, -1, -1, 0)
                for _, j, v in options[:beam]:
                    for k, other in enumerate(values):
                        if k == i or k == j or (not other):
                            continue
                        nxt = v ^ other
                        w = nxt.bit_count()
                        if w < best[0]:
                            best = (w, j, k, nxt)
                if best[1] >= 0:
                    w, j, k, values[i] = best
                    coordinates[i] ^= coordinates[j] ^ coordinates[k]
                    changes += 1
                    print(json.dumps(dict(stage='two_row_improvement', row=i, before=weight, after=w)), flush=True)
            item = dict(stage='two_row_search', sweep=sweep, changes=changes, maximum_degree=max((v.bit_count() for v in values)), edges=sum((v.bit_count() for v in values)), seconds=time.monotonic() - began)
            history.append(item)
            print(json.dumps(item), flush=True)
            if not changes:
                break
        return (values, coordinates, history)

@section('parity_ip_backend')
def parity_ip_backend():
    global _GRB_STATUS_NAMES, _gurobi_env, _solve_ip_gurobi

    import os
    license_path = os.environ.get("C51_GUROBI_LICENSE_FILE")
    if license_path:
        os.environ.setdefault("GRB_LICENSE_FILE", license_path)
    from decoders.shared.parity_ip import _GRB_STATUS_NAMES, _gurobi_env, _solve_ip_gurobi

@section('refine_gpu_batch')
def refine_gpu_batch():
    global HistoryNormalizer, MPERecoveryCertificate, Path, PhysicalAliases, gzip, hashlib, json, pickle, refine, refine_large_history, sys, time

    from pathlib import Path

    import gzip, hashlib, json, pickle, sys, time

    PhysicalAliases = component('categorical_oracle').PhysicalAliases

    refine_large_history = component('css_hook_front').refine_large_history

    HistoryNormalizer = component('history_normalize').HistoryNormalizer

    MPERecoveryCertificate = component('mpe_recovery_certificate').MPERecoveryCertificate

    def refine(public_raw, gpu_raw):
        began = time.monotonic()
        queries = pickle.loads(gzip.decompress(public_raw))
        gpu = pickle.loads(gzip.decompress(gpu_raw))
        assert gpu['public_SHA256'] == hashlib.sha256(public_raw).hexdigest()
        physical = PhysicalAliases(limit=512)
        certificate = MPERecoveryCertificate(physical)
        normalizer = HistoryNormalizer(physical)
        answers = []
        for i, (q, row) in enumerate(zip(queries, gpu['answers'])):
            assert row['index'] == i
            tick = time.monotonic()
            checked = []
            seen = set()
            for member in row['candidates']:
                raw = tuple(sorted(member['groups']))
                if raw in seen:
                    continue
                seen.add(raw)
                groups, receipt = normalizer.simplify(raw, max_seconds=1.0, triple_limit=180)
                proof = certificate.certify(q, groups)
                if 'joint_history_cost' in proof:
                    checked.append(dict(groups=groups, proof=proof, normalization=receipt, method='normalized_full_GARI64'))
            contexts = next((r['contexts'] for r in gpu['receipts'] if r.get('stage') == 'PUBLIC_CONTEXT_PLAN' and r['index'] == i), None)
            schedules = {(r['template'], r['sx'], r['schedule']) for r in gpu['receipts'] if r.get('index') == i and 'template' in r and (len(r.get('members', [])) == 32)}
            expected = {(template, sx, name) for template in ['complete_record_template_native_receiver.pkl', 'complete_record_template.pkl'] for sx in contexts or [] for name in ['n2_tight_many', 'n2_basin_noise_b']}
            full_schedule = bool(contexts) and expected <= schedules
            best = min(checked, key=lambda a: (a['proof']['joint_history_cost'], a['proof']['decision'], a['groups'])) if checked else None
            structural = None
            if best is not None and best['proof']['physical_faults'] >= 20:
                structural = refine_large_history(q, best, physical=physical, minimum_faults=20, stern_seconds=120.0)
                best = structural['best']
            answer = None
            if best:
                proof = best['proof']
                d = proof['decision']
                x, z = certificate.physical.cat.physics.recovery(q, d)
                answer = dict(best, index=i, decision=d, logical_X_recovery=d & 7, logical_Z_recovery=d >> 3, X_recovery=x, Z_recovery=z, joint_history_cost=proof['joint_history_cost'], physical_faults=proof['physical_faults'], certified_MPE_recovery=proof['certified_MPE_recovery'], global_mpe_certified=False)
            answers.append(dict(index=i, resolved=answer is not None, answer=answer, GARI64_full_schedule=full_schedule, valid_GPU_history_count=len(checked), structural_search_activated=structural is not None, seconds=time.monotonic() - tick))
            print(json.dumps(dict(stage='REFINED_PUBLIC_TAIL', index=i, resolved=answer is not None, physical_faults=answer['physical_faults'] if answer else None, decision=answer['decision'] if answer else None, full_GARI64=full_schedule, seconds=answers[-1]['seconds'])), flush=True)
        assert len(answers) == len(queries)
        return dict(public_SHA256=hashlib.sha256(public_raw).hexdigest(), GPU_seal_SHA256=hashlib.sha256(gpu_raw).hexdigest(), global_mpe_certified=False, seconds=time.monotonic() - began, answers=answers)

@section('stream_setup')
def stream_setup():
    global Counter, P, Path, argparse, concurrent, cp, gzip, has_logical_failure, hashlib, json, multiprocessing, np, pickle, resource, setup, sys, time, validate_strict_public

    from pathlib import Path

    from collections import Counter

    import argparse, gzip, hashlib, json, multiprocessing, pickle, resource, sys, time, concurrent.futures

    import numpy as np



    cp = component('cpu_pipeline')

    validate_strict_public = component('zero_metacheck_frame').validate_strict_public

    has_logical_failure = component('zero_metacheck_frame').has_logical_failure

    def setup(mode):
        FaultMLDecoder = component('fault_decoder').FaultMLDecoder
        CPUCertifiedFront = component('cpu_paired_front').CPUCertifiedFront
        CompleteRecordDecoder = component('complete_record_decoder').CompleteRecordDecoder
        DataResponseRecombination = component('data_response_recombination').DataResponseRecombination
        LocalHistoryFront = component('local_history_front').LocalHistoryFront
        cp._ENGINE = FaultMLDecoder(fast_index=True, defer_recovery=True)
        cp._FRONT = CPUCertifiedFront()
        cp._RECOMB = DataResponseRecombination(cp._FRONT.first.m, cp._FRONT.certificate, max_data_weight=4)
        cp._DEEP = CompleteRecordDecoder(tiers=('A', 'C'), max_hypotheses=4, template_name='complete_record_template_native_receiver.pkl')
        cp._DEEP.context(0)
        cp._LOCAL_MODE = mode
        cp._LOCAL_SEPARABLE = True
        cp._LOCAL = None if mode == 'off' else LocalHistoryFront(cp._FRONT.certificate.physical.cat, cp._FRONT.certificate, max_faults=6, max_local_faults=3, cache_limit=200000)

@section('search')
def search():
    global Path, TripleIndex, ctypes, hashlib, np, subprocess, sys

    import ctypes

    import hashlib

    import subprocess

    import sys

    from pathlib import Path

    import numpy as np

    class TripleIndex:

        def __init__(self, catalog):
            binary = native_shared('search')
            self.nw = (1846 + 63) // 64
            h = np.frombuffer(b''.join((v.to_bytes(8 * self.nw, 'little') for v in catalog.h)), np.uint64)
            t = np.frombuffer(b''.join((v.to_bytes(40, 'little') for v in catalog.tags)), np.uint64)
            c = np.ascontiguousarray(catalog.costs, np.float64)
            self.lib = ctypes.CDLL(str(binary))
            ptr = ctypes.c_void_p
            u = ctypes.c_uint32
            self.lib.ml_index_create.argtypes = [u, u, ptr, ptr, ptr]
            self.lib.ml_index_create.restype = ptr
            self.lib.ml_index_destroy.argtypes = [ptr]
            self.lib.ml_set_observed_phase.argtypes = [ptr, ctypes.c_uint64]
            self.lib.ml_search_three.argtypes = [ptr, ptr, ctypes.c_double, u, ptr, ptr, ptr]
            self.lib.ml_search_three.restype = ctypes.c_uint64
            self.lib.ml_search_three_structured.argtypes = self.lib.ml_search_three.argtypes
            self.lib.ml_search_three_structured.restype = ctypes.c_uint64
            self.lib.ml_index_stats.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            self.handle = self.lib.ml_index_create(len(catalog.h), self.nw, h.ctypes.data, t.ctypes.data, c.ctypes.data)
            stats = np.zeros(4, np.uint64)
            self.lib.ml_index_stats(self.handle, stats.ctypes.data)
            self.index_stats = dict(zip(['preparation_patterns', 'zero_preparation_groups', 'neutral_nonzero_pairs', 'preparation_triangles'], map(int, stats)))
            self.lib.ml_fast_size.argtypes = [ptr, ptr]
            self.lib.ml_prepare_fast.argtypes = [ptr, ctypes.c_uint64]
            self.lib.ml_prepare_fast.restype = ctypes.c_bool
            self.lib.ml_search_two.argtypes = [ptr, ptr, ptr, ctypes.c_uint64]
            self.lib.ml_search_two.restype = ctypes.c_uint64

        def prepare_fast(self, max_entries=120000000):
            sizes = np.zeros(2, np.uint64)
            self.lib.ml_fast_size(self.handle, sizes.ctypes.data)
            ready = self.lib.ml_prepare_fast(self.handle, max_entries)
            self.index_stats.update(fast_zero_pairs=int(sizes[0]), fast_triangle_products=int(sizes[1]), fast_ready=bool(ready))
            if not ready:
                raise MemoryError('Fast indexes exceed the declared entry budget')

        def pairs(self, target):
            q = np.frombuffer(int(target).to_bytes(8 * self.nw, 'little'), np.uint64)
            result = np.empty((4096, 2), np.uint32)
            count = self.lib.ml_search_two(self.handle, q.ctypes.data, result.ctypes.data, len(result))
            if count == 2 ** 64 - 1:
                raise ValueError('The exact structured pair index requires selected source preparation')
            if count > len(result):
                result = np.empty((count, 2), np.uint32)
                assert self.lib.ml_search_two(self.handle, q.ctypes.data, result.ctypes.data, count) == count
            return result[:count]

        def find(self, target, cap=float('inf'), keep=8192, structured=True, known_phase=0):
            self.lib.ml_set_observed_phase(self.handle, int(known_phase))
            q = np.frombuffer(int(target).to_bytes(8 * self.nw, 'little'), np.uint64)
            triples = np.empty((keep, 3), np.uint32)
            lower = np.empty(keep, np.float64)
            stats = np.zeros(3, np.float64)
            method = self.lib.ml_search_three_structured if structured else self.lib.ml_search_three
            n = method(self.handle, q.ctypes.data, cap, keep, triples.ctypes.data, lower.ctypes.data, stats.ctypes.data)
            return (triples[:n], lower[:n], dict(candidates=int(stats[0]), selected_row_degree=int(stats[1]), omitted_cost_lower_bound=float(stats[2])))

        def __del__(self):
            if getattr(self, 'handle', None):
                self.lib.ml_index_destroy(self.handle)


@section('stern_native')
def stern_native():
    global Path, ctypes, hashlib, json, np, rref, solve, subprocess, tempfile, time

    from pathlib import Path

    import ctypes, hashlib, json, subprocess, time, tempfile

    import numpy as np

    rref = component('osd1_canonical_candidates').rref

    def solve(h, rhs, weights, seconds=120.0, seed=281019, max_faults=8, progress=True, stop_at_faults=None):
        lib = ctypes.CDLL(native_shared('stern_native'))
        call = lib.native_stern
        call.argtypes = [ctypes.c_uint32] * 4 + [ctypes.c_void_p] * 7
        call.restype = ctypes.c_uint32
        n = h.shape[1]
        rng = np.random.default_rng(seed)
        began = time.monotonic()
        best = float('inf')
        found = []
        trials = 0
        while time.monotonic() - began < seconds:
            permutation = rng.permutation(n)
            pivots, rows = rref(h, rhs, permutation)
            rank = len(pivots)
            assert rank <= 192
            packed = np.asarray([np.frombuffer(v.to_bytes((n + 7) // 8, 'little'), np.uint8) for v, _ in rows])
            binary = np.unpackbits(packed, axis=1, bitorder='little')[:, :n].T
            words = np.zeros((n, 24), np.uint8)
            bits = np.packbits(binary, axis=1, bitorder='little')
            words[:, :bits.shape[1]] = bits
            values = np.ascontiguousarray(words).view(np.uint64).reshape(n, 3)
            target = np.zeros(24, np.uint8)
            encoded = np.packbits(np.asarray([b for _, b in rows], np.uint8), bitorder='little')
            target[:len(encoded)] = encoded
            pivot_ids = np.asarray(pivots, np.uint32)
            mark = np.zeros(n, np.uint8)
            mark[pivot_ids] = 1
            costs = np.ascontiguousarray(weights[permutation], np.float64)
            output = np.empty(192, np.uint32)
            bound = ctypes.c_double(best)
            count = call(n, rank, min(20, max(1, rank // 3)), max_faults, values.ctypes.data, pivot_ids.ctypes.data, mark.ctypes.data, target.ctypes.data, costs.ctypes.data, output.ctypes.data, ctypes.byref(bound))
            trials += 1
            if count:
                indices = permutation[output[:count]]
                x = np.zeros(n, np.uint8)
                x[indices] = 1
                assert np.array_equal(np.asarray(h @ x).ravel() & 1, rhs)
                best = bound.value
                found.append(dict(indices=indices.tolist(), cost=best, trial=trials, rank=rank, seconds=time.monotonic() - began))
                if progress:
                    print(json.dumps(dict(stage='NATIVE_STERN_CANDIDATE', faults=count, **{k: v for k, v in found[-1].items() if k != 'indices'})), flush=True)
                if stop_at_faults is not None and count <= stop_at_faults:
                    break
            if progress and trials % 100 == 0:
                print(json.dumps(dict(stage='NATIVE_STERN_PROGRESS', trials=trials, rank=rank, seconds=time.monotonic() - began, best=best)), flush=True)
        return (found, dict(trials=trials, seconds=time.monotonic() - began, seed=seed, max_faults=max_faults, stop_at_faults=stop_at_faults, global_mpe_certified=False))

@section('checkpoint_pipeline')
def checkpoint_pipeline():
    global _augment_with_stage, _augment_without_metadata_default, _cpu_pipeline, install

    install = component('exact_frame_rule').install

    install()

    _cpu_pipeline = component('cpu_pipeline')

    _augment_without_metadata_default = _cpu_pipeline.augment

    def _augment_with_stage(q, answer):
        result = _augment_without_metadata_default(q, answer)
        if result.get('resolved') and 'stage' not in result:
            result = dict(result, stage='CPU_hierarchy')
        return result

    _cpu_pipeline.augment = _augment_with_stage

@section('witness_pipeline')
def witness_pipeline():
    global _augment_with_stage, install_strict

    _augment_with_stage = component('checkpoint_pipeline')._augment_with_stage

    install_strict = component('zero_metacheck_frame').install

    install_strict()

@section('zero_metacheck_frame')
def zero_metacheck_frame():
    global FastFrameRule, StrictZeroFrameRule, has_logical_failure, install, validate_strict_public

    FastFrameRule = component('exact_frame_rule').FastFrameRule

    class StrictZeroFrameRule(FastFrameRule):

        def __init__(self):
            super().__init__()
            self.choices = [{0: choices[0]} for choices in self.choices]
            self.compiled = [{0: choices[0]} for choices in self.compiled]
            self.last_block = {0: {0: self.compiled[2][0][0]}}
            self.cache = {}

    def validate_strict_public(q):
        assert not q.target >> 637 & (1 << 145) - 1, 'Nonzero receiver preparation metacheck'
        assert not (q.known_tag_shift or q.frame_main_Z or q.frame_source_shift or q.source_admission)

    def has_logical_failure(failures):
        return any((f['decision'] >= 0 and f['grade']['logical_failure'] for f in failures))

    def install():
        frame_rule = component('frame_rule')
        frame_rule.FrameRule = StrictZeroFrameRule
        frame_rule._RULE = None

@section('stronger_certificate')
def stronger_certificate():
    global MPERecoveryCertificate, StrongMPERecoveryCertificate

    MPERecoveryCertificate = component('mpe_recovery_certificate').MPERecoveryCertificate

    class StrongMPERecoveryCertificate(MPERecoveryCertificate):

        def __init__(self, physical=None):
            super().__init__(physical)
            cat = self.physical.cat
            self.single_noncheap = {}
            for h, cost in zip(cat.h, cat.costs):
                r = self.quotient(h)
                if not r:
                    continue
                self.single_noncheap[r] = min(float(cost), self.single_noncheap.get(r, float('inf')))
            self.quotient_cache = {}

        def quotient(self, word):
            word = int(word)
            result = 0
            while word:
                pivot = word.bit_length() - 1
                basis = self.cheap_basis.get(pivot)
                if basis is not None:
                    word ^= basis
                else:
                    bit = 1 << pivot
                    result ^= bit
                    word ^= bit
            return result

        def bound(self, target):
            if target in self.quotient_cache:
                return self.quotient_cache[target]
            r = self.quotient(target)
            if not r:
                answer = (5 * self.cheap, 0)
            else:
                one = self.single_noncheap.get(r)
                two = 5 * self.cheap + 2 * (self.noncheap - self.cheap)
                if one is None:
                    answer = (two, 2)
                else:
                    answer = (min(4 * self.cheap + one, two), 1)
            if len(self.quotient_cache) < 100000:
                self.quotient_cache[target] = answer
            return answer

        def certify(self, q, groups):
            a = super().certify(q, groups)
            if 'joint_history_cost' not in a:
                return a
            bound, count = self.bound(q.target)
            assert bound >= a['higher_order_negative_log_likelihood_lower_bound'] - 1e-08
            a['higher_order_negative_log_likelihood_lower_bound'] = bound
            a['minimum_noncheap_faults_from_public_quotient'] = count
            a['bound_margin'] = bound - a['joint_history_cost']
            if a['physical_faults'] <= 4 and a['bound_margin'] > 1e-08:
                value = self.physical.cat.physics.interpret(a['response_tag'], q.known_tag_shift)
                if value['best_conditional_fidelity'] == 1.0:
                    a['certified_MPE_recovery'] = True
                    a['reason'] = 'finite_four_fault_uniqueness_and_noncheap_quotient_bound'
            return a

@section('gari64_batch')
def gari64_batch():
    global BASE, CategoricalResponseProposal, CompleteRecordModels, LatentProposals, MODEL, MPERecoveryCertificate, Path, PhysicalAliases, SCHEDULES, gc, gzip, hashlib, importlib, json, np, pickle, seed32, solve, sys, time, vector, word

    from pathlib import Path

    import gc, gzip, hashlib, importlib.util, json, pickle, sys, time

    import numpy as np



    CompleteRecordModels = component('complete_record_model').CompleteRecordModels

    PhysicalAliases = component('categorical_oracle').PhysicalAliases

    CategoricalResponseProposal = component('categorical_response').CategoricalResponseProposal

    MPERecoveryCertificate = component('mpe_recovery_certificate').MPERecoveryCertificate

    LatentProposals = component('latent_proposals').LatentProposals

    MODEL = component('environment').MODEL

    vector = component('decoder').vector

    word = component('decoder').word

    SCHEDULES = (('n2_tight_many', 32, 1.16, 0.055, 160, 40, 0.18, 90, 0.38, 0.5, 0.94, True, 8.0), ('n2_basin_noise_b', 32, 1.02, 0.125, 184, 38, 0.13, 88, 0.31, 0.82, 0.89, False, 24.0))

    def seed32(*parts):
        return int.from_bytes(hashlib.blake2s('|'.join(map(str, parts)).encode(), digest_size=4).digest(), 'little')

    def solve(public_path, target):
        import cupy as cp
        began = time.monotonic()
        raw = Path(public_path).read_bytes()
        queries = pickle.loads(gzip.decompress(raw))
        target = Path(target)
        mod = component('layered_quorum_gpu')
        certificate = MPERecoveryCertificate(PhysicalAliases(limit=256))
        seeds = LatentProposals()
        candidates = [[] for q in queries]
        receipts = []
        plan = dict(public_SHA256=hashlib.sha256(raw).hexdigest())

        def seal():
            result = dict(plan, seconds=time.monotonic() - began, receipts=receipts, answers=[dict(index=i, resolved=bool(pool), answer=min(pool, key=lambda a: (a['joint_history_cost'], a['decision'], a['groups'])) if pool else None, candidates=pool) for i, pool in enumerate(candidates)])
            target.write_bytes(gzip.compress(pickle.dumps(result, protocol=5)))
            print(json.dumps(dict(stage='GARI64_COMPLETE', seconds=result['seconds'], candidates=[len(p) for p in candidates])), flush=True)
        seal()
        for index, q in enumerate(queries):
            query_began = time.monotonic()
            proposed, events = seeds.propose(q, trials=4)
            contexts = list(dict.fromkeys([0] + proposed))[:4]
            receipts.append(dict(stage='PUBLIC_CONTEXT_PLAN', index=index, contexts=list(map(hex, contexts)), events=events))
            for sx in contexts:
                for template in ('complete_record_template_native_receiver.pkl', 'complete_record_template.pkl'):
                    if time.monotonic() - query_began > 490:
                        seal()
                        return
                    models = CompleteRecordModels(MODEL / template)
                    model = models.model(sx)
                    h0 = model['H']
                    b = model['bare_variables']
                    p = model['public_rows']
                    order = np.r_[np.arange(p, h0.shape[0]), np.arange(p)]
                    h = h0[order].tocsr()
                    internal = h.shape[0] - p
                    nz = model['col_blocks']['ebarZ'].stop - model['col_blocks']['ebarZ'].start
                    boundaries = np.linspace(internal, h.shape[0], 65, dtype=np.int64)
                    layers = [(0, nz), (nz, internal)] + [(int(a), int(c)) for a, c in zip(boundaries[:-1], boundaries[1:]) if c > a]
                    relevant = np.arange(internal, h.shape[0], dtype=np.int32)
                    dc = int(np.diff(h.indptr).max())
                    dv = int(np.diff(h.tocsc().indptr).max())
                    assert dc <= 2048
                    llr = np.asarray(np.log1p(-model['rates']) - np.log(model['rates']), np.float32)
                    weights = np.asarray(model['cost_response_weights'], np.float32)
                    rhs = np.r_[np.asarray(model['public_transform'] @ vector(models.target(model, q), p)).ravel() & 1, np.zeros(internal, np.uint8)]
                    lift = CategoricalResponseProposal(model, certificate.physical)
                    for schedule in SCHEDULES:
                        if time.monotonic() - query_began > 490:
                            seal()
                            return
                        name, repeats, scale, noise, sets, iters, g0, t0, center, width, alpha, const, tau = schedule
                        phase = mod.QuorumPhase('GARI_' + name, [(scale, noise)], num_sets=sets, leg_max_iter=iters, gamma0=g0, gamma0_iters=t0, gamma_center=center, gamma_width=width, alpha=alpha, alpha_const=const, tau=tau, quorum=1)
                        tick = time.monotonic()
                        decoder = mod.LayeredQuorumBP(h, llr, obs_matrix=model['L'], K=64, phase=phase, batch_size=16, dc_pad=dc, dv_pad=dv, base_seed=seed32('full-gari-relay', name), rebatch=True, num_slots=1, n_warps=32, conv_rows=relevant, weight_llr=weights, layers=layers)
                        result = decoder.run(np.repeat(rhs[order][None, :], repeats, axis=0), run_phase2=True)
                        cp.cuda.Stream.null.synchronize()
                        record = dict(index=index, template=template, sx=hex(sx), schedule=name, seconds=time.monotonic() - tick, members=[], shape=h.shape, dc=dc, dv=dv)
                        for j, corr in enumerate(np.asarray(result['correction'], np.uint8)):
                            public_residual = int(np.count_nonzero(np.asarray(h0[:p] @ corr).ravel() & 1 ^ rhs[:p]))
                            member = dict(member=j, public_residual=public_residual)
                            if public_residual == 0:
                                response = corr[b:b + lift.C.shape[0]]
                                try:
                                    bare = np.asarray(lift.matching.decode(response), np.uint8)
                                    assert np.array_equal(np.asarray(lift.C @ bare).ravel() & 1, response)
                                    groups = lift.order[np.flatnonzero(bare)]
                                    proof = certificate.certify(q, groups)
                                except ValueError as error:
                                    member['history_rejected'] = str(error)
                                else:
                                    member['history_validation'] = proof
                                    if 'joint_history_cost' in proof:
                                        d = proof['decision']
                                        x, z = models.physics.recovery(q, d)
                                        candidates[index].append(dict(index=index, decision=d, logical_X_recovery=d & 7, logical_Z_recovery=d >> 3, X_recovery=x, Z_recovery=z, groups=list(map(int, groups)), joint_history_cost=proof['joint_history_cost'], proof=proof, physical_faults=proof['physical_faults'], certified_MPE_recovery=proof['certified_MPE_recovery'], global_mpe_certified=False, template=template, sx=sx, schedule=name, member=j))
                            record['members'].append(member)
                        receipts.append(record)
                        print(json.dumps(dict(stage='GARI64_SCHEDULE', index=index, template=template, sx=hex(sx), schedule=name, seconds=record['seconds'], exact_public_members=sum((m['public_residual'] == 0 for m in record['members'])), valid_histories=len(candidates[index]))), flush=True)
                        seal()
                        del decoder, result
                        gc.collect()
                        cp.get_default_memory_pool().free_all_blocks()
                    del lift, model, models
                    gc.collect()
        seal()

@section('layered_quorum_gpu')
def layered_quorum_gpu():
    global QuorumPhase, LayeredQuorumBP, QUORUM_PHASE, _BWARP, _DC_PAD, _DV_PAD, _GraphBundle, _NONTEMPLATED_KERNELS_SRC, _N_WARPS, _REBATCH_BUCKETS, _TEMPLATED_KERNELS_SRC, _alpha_schedule, _bucket_size, _build_arrays, _build_layer_touched_vars_from_ranges, _layer_ranges, _validate_layers, cp, dataclass, np, sp, threading

    import threading

    from dataclasses import dataclass

    import numpy as np

    import scipy.sparse as sp

    import cupy as cp

    _DC_PAD = 160

    _DV_PAD = 24

    _BWARP = 32

    _N_WARPS = 32

    _REBATCH_BUCKETS = (32, 64, 96, 128, 256, 512)

    _NONTEMPLATED_KERNELS_SRC = """
extern "C" __global__ void residual_count(
    const float* __restrict__ posterior,         // (n, B)
    const int*   __restrict__ c_neighbors_real,  // (m, dc_max_real)
    const int*   __restrict__ c_valid_real,      // (m, dc_max_real)
    const unsigned char* __restrict__ synd,      // (m, B)
    const int B, const int m, const int n, const int DC_REAL,
    int* __restrict__ residual,                  // (B,)
    unsigned char* __restrict__ unsat            // (m, B)
) {
    int c = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || c >= m) return;
    const int* nbr = c_neighbors_real + (long long)c * DC_REAL;
    const int* val = c_valid_real + (long long)c * DC_REAL;
    int s = 0;
    for (int k = 0; k < DC_REAL; k++) {
        int v = nbr[k];
        if (val[k] && v < n) {
            if (posterior[(long long)v * B + b] < 0.0f) s ^= 1;
        }
    }
    int s_target = synd[(long long)c * B + b];
    int u = (s != s_target) ? 1 : 0;
    unsat[(long long)c * B + b] = (unsigned char)u;
    if (u) atomicAdd(residual + b, 1);
}

// math to residual_count, but block x indexes into conv_rows (length n_rel)
// instead of covering all m rows. Rows outside the subset never contribute
// to `residual`, so per-leg "converged" becomes the subset rule.
extern "C" __global__ void residual_count_idx(
    const float* __restrict__ posterior,         // (n, B)
    const int*   __restrict__ c_neighbors_real,  // (m, dc_max_real)
    const int*   __restrict__ c_valid_real,      // (m, dc_max_real)
    const unsigned char* __restrict__ synd,      // (m, B)
    const int*   __restrict__ conv_rows,         // (n_rel,)
    const int B, const int n_rel, const int n, const int DC_REAL,
    int* __restrict__ residual,                  // (B,)
    unsigned char* __restrict__ unsat            // (m, B) — subset rows only
) {
    int k_row = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || k_row >= n_rel) return;
    int c = conv_rows[k_row];
    const int* nbr = c_neighbors_real + (long long)c * DC_REAL;
    const int* val = c_valid_real + (long long)c * DC_REAL;
    int s = 0;
    for (int k = 0; k < DC_REAL; k++) {
        int v = nbr[k];
        if (val[k] && v < n) {
            if (posterior[(long long)v * B + b] < 0.0f) s ^= 1;
        }
    }
    int s_target = synd[(long long)c * B + b];
    int u = (s != s_target) ? 1 : 0;
    unsat[(long long)c * B + b] = (unsigned char)u;
    if (u) atomicAdd(residual + b, 1);
}

// Per-shot correction weight: w[b] = sum_v (posterior[v,b] < 0) * chan_w[v].
// One block per shot; threads stride over variables; shared-mem reduction.
extern "C" __global__ void compute_weight(
    const float* __restrict__ posterior,  // (n, B)
    const float* __restrict__ chan_w,      // (n,)  (weight vector, all >= 0)
    const int n, const int B,
    float* __restrict__ weight             // (B,)
) {
    int b = blockIdx.x;
    if (b >= B) return;
    int tid = threadIdx.x;
    int nthreads = blockDim.x;
    float local = 0.0f;
    for (int v = tid; v < n; v += nthreads) {
        if (posterior[(long long)v * B + b] < 0.0f) local += chan_w[v];
    }
    extern __shared__ float sdata[];
    sdata[tid] = local;
    __syncthreads();
    for (int s = nthreads / 2; s > 0; s >>= 1) {
        if (tid < s) sdata[tid] += sdata[tid + s];
        __syncthreads();
    }
    if (tid == 0) weight[b] = sdata[0];
}

// ---- selection: leg-0 init ----
//   best_res[b]    = residual[b]
//   n_conv[b]      = (residual==0) ? 1 : 0
//   best_weight[b] = (residual==0) ? weight[b] : +inf
//   found[b]       = (n_conv >= stop_nconv)
extern "C" __global__ void select_perb_init(
    const int* __restrict__ residual, const float* __restrict__ weight,
    const int B, const int stop_nconv,
    int* __restrict__ best_res, float* __restrict__ best_weight,
    int* __restrict__ n_conv, unsigned char* __restrict__ found
) {
    int b = blockIdx.x * blockDim.x + threadIdx.x;
    if (b >= B) return;
    int r = residual[b];
    bool conv = (r == 0);
    best_res[b] = r;
    int nc = conv ? 1 : 0;
    n_conv[b] = nc;
    best_weight[b] = conv ? weight[b] : 3.4e38f;
    found[b] = (nc >= stop_nconv) ? 1 : 0;
}

// ---- selection: leg-0 per-(v,b) init ----
//   best_post = current_post = posterior; corr = (posterior < 0)
extern "C" __global__ void select_var_init(
    const float* __restrict__ posterior, const int n, const int B,
    float* __restrict__ best_post, float* __restrict__ current_post,
    unsigned char* __restrict__ corr
) {
    int v = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || v >= n) return;
    long long off = (long long)v * B + b;
    float p = posterior[off];
    best_post[off]    = p;
    current_post[off] = p;
    corr[off] = (p < 0.0f) ? 1 : 0;
}

// ---- selection: leg-N per-(v,b) step (reads PRE-step per-shot scalars) ----
// Must run BEFORE select_perb_step in the same stream (intra-stream ordering).
//   take_conv = (residual==0) && (weight < best_weight)
//   take_nc   = (residual!=0) && (n_conv==0) && (residual < best_res)
//   if take_conv||take_nc: best_post = posterior; corr = (posterior<0)
//   current_post = posterior   unless the shot is frozen AFTER this leg
extern "C" __global__ void select_var_step(
    const float* __restrict__ posterior,
    const int*   __restrict__ residual,
    const float* __restrict__ weight,
    const int*   __restrict__ best_res,
    const float* __restrict__ best_weight,
    const int*   __restrict__ n_conv,
    const unsigned char* __restrict__ found,
    const int stop_nconv, const int n, const int B,
    float* __restrict__ best_post,
    float* __restrict__ current_post,
    unsigned char* __restrict__ corr
) {
    int v = blockIdx.x;
    int b = blockIdx.y * blockDim.x + threadIdx.x;
    if (b >= B || v >= n) return;
    if (found[b]) return;            // frozen: no updates
    int r = residual[b];
    float w = weight[b];
    int nc = n_conv[b];
    bool conv = (r == 0);
    bool take_conv = conv && (w < best_weight[b]);
    bool take_nc   = (!conv) && (nc == 0) && (r < best_res[b]);
    long long off = (long long)v * B + b;
    float p = posterior[off];
    if (take_conv || take_nc) {
        best_post[off] = p;
        corr[off] = (p < 0.0f) ? 1 : 0;
    }
    int nc_after = nc + (conv ? 1 : 0);
    bool frozen_after = (nc_after >= stop_nconv);
    if (!frozen_after) current_post[off] = p;
}

// ---- selection: leg-N per-shot step (runs AFTER select_var_step) ----
extern "C" __global__ void select_perb_step(
    const int* __restrict__ residual, const float* __restrict__ weight,
    const int B, const int stop_nconv,
    int* __restrict__ best_res, float* __restrict__ best_weight,
    int* __restrict__ n_conv, unsigned char* __restrict__ found
) {
    int b = blockIdx.x * blockDim.x + threadIdx.x;
    if (b >= B) return;
    if (found[b]) return;
    int r = residual[b];
    float w = weight[b];
    int nc = n_conv[b];
    bool conv = (r == 0);
    bool take_conv = conv && (w < best_weight[b]);
    bool take_nc   = (!conv) && (nc == 0) && (r < best_res[b]);
    if (take_conv) best_weight[b] = w;
    if (take_nc)   best_res[b] = r;
    if (conv) { nc += 1; n_conv[b] = nc; }
    found[b] = (nc >= stop_nconv) ? 1 : 0;
}
"""

    _TEMPLATED_KERNELS_SRC = """
#define DC_PAD {dc_pad}
#define DV_PAD {dv_pad}
#define BW {bwarp}
#define N_WARPS {n_warps}
#define LB_MIN_BLOCKS {lb_min_blocks}

extern "C" __global__ __launch_bounds__(BW * N_WARPS, LB_MIN_BLOCKS)
void layered_check_compute_inplace(
    const int*   __restrict__ c2e,
    const int*   __restrict__ c_neigh,
    const int*   __restrict__ check_order,
    const int*   __restrict__ c_degrees,
    const unsigned char* __restrict__ synd,
    const float alpha,
    const int B, const int m, const int n, const int E,
    const int layer_start,
    const float* __restrict__ posterior,
    float* __restrict__ c2v
) {{
    int c_pos = layer_start + blockIdx.x;
    if (c_pos >= m) return;
    int c = check_order[c_pos];
    int dc_c = c_degrees[c];

    int tx  = threadIdx.x;
    int wid = threadIdx.y;
    int b   = blockIdx.y * BW + tx;

    int k_start = (dc_c * wid) / N_WARPS;
    int k_end   = (dc_c * (wid + 1)) / N_WARPS;

    extern __shared__ unsigned char smem_raw[];
    int*   sh_c2e         = (int*)smem_raw;
    int*   sh_nbr         = sh_c2e + DC_PAD;
    float* part_min1      = (float*)(sh_nbr + DC_PAD);
    float* part_min2      = part_min1 + N_WARPS * BW;
    int*   part_argmin1   = (int*)(part_min2 + N_WARPS * BW);
    int*   part_count_neg = part_argmin1 + N_WARPS * BW;

    int total_threads = BW * N_WARPS;
    int linear_tid = wid * BW + tx;
    for (int i = linear_tid; i < dc_c; i += total_threads) {{
        sh_c2e[i] = c2e[c * DC_PAD + i];
        sh_nbr[i] = c_neigh[c * DC_PAD + i];
    }}
    __syncthreads();

    if (b >= B) return;
    int s_idx = synd[(long long)c * B + b];

    float min1 = 1e30f, min2 = 1e30f;
    int argmin1 = -1;
    unsigned long long my_signs = 0ULL;
    int slice_idx = 0;
    #pragma unroll 4
    for (int k = k_start; k < k_end; k++) {{
        int e = sh_c2e[k];
        int v_idx = sh_nbr[k];
        float v = posterior[(long long)v_idx * B + b] - c2v[(long long)e * B + b];
        my_signs |= ((unsigned long long)(v < 0.0f) << slice_idx);
        float av = fabsf(v);
        if (av < min1) {{ min2 = min1; min1 = av; argmin1 = k; }}
        else if (av < min2) {{ min2 = av; }}
        slice_idx++;
    }}
    int count_neg = __popcll(my_signs);

    part_min1     [wid * BW + tx] = min1;
    part_min2     [wid * BW + tx] = min2;
    part_argmin1  [wid * BW + tx] = argmin1;
    part_count_neg[wid * BW + tx] = count_neg;
    __syncthreads();

    if (wid == 0) {{
        #pragma unroll
        for (int w = 1; w < N_WARPS; w++) {{
            float w_min1      = part_min1     [w * BW + tx];
            float w_min2      = part_min2     [w * BW + tx];
            int   w_argmin1   = part_argmin1  [w * BW + tx];
            int   w_count_neg = part_count_neg[w * BW + tx];
            count_neg += w_count_neg;
            if (w_min1 < min1) {{
                float new_min2 = (min1 < w_min2) ? min1 : w_min2;
                min1 = w_min1; argmin1 = w_argmin1; min2 = new_min2;
            }} else if (w_min1 == min1) {{
                int new_argmin1 = (w_argmin1 < argmin1) ? w_argmin1 : argmin1;
                float new_min2 = (min2 < w_min2) ? min2 : w_min2;
                if (w_min1 < new_min2) new_min2 = w_min1;
                argmin1 = new_argmin1; min2 = new_min2;
            }} else {{
                float new_min2 = (min2 < w_min1) ? min2 : w_min1;
                min2 = new_min2;
            }}
        }}
        part_min1     [tx] = min1;
        part_min2     [tx] = min2;
        part_argmin1  [tx] = argmin1;
        part_count_neg[tx] = count_neg;
    }}
    __syncthreads();

    min1      = part_min1     [tx];
    min2      = part_min2     [tx];
    argmin1   = part_argmin1  [tx];
    count_neg = part_count_neg[tx];

    int parity = (count_neg + s_idx) & 1;
    float pre = (parity ? -alpha : alpha);

    int slice_idx2 = 0;
    #pragma unroll 4
    for (int k = k_start; k < k_end; k++) {{
        int e = sh_c2e[k];
        float min_excl = (k == argmin1) ? min2 : min1;
        float sign_k = ((my_signs >> slice_idx2) & 1ULL) ? -1.0f : 1.0f;
        float new_msg = pre * sign_k * min_excl;
        c2v[(long long)e * B + b] = new_msg;
        slice_idx2++;
    }}
}}

extern "C" __global__ void layered_var_resync_subset(
    const float* __restrict__ c2v,
    const int*   __restrict__ v2e,
    const float* __restrict__ prior,
    const int*   __restrict__ subset_idx,
    const int B, const int n_layer, const int E, const int DV_unused,
    float* __restrict__ posterior
) {{
    int blk = blockIdx.x;
    if (blk >= n_layer) return;
    int v = subset_idx[blk];
    int tx = threadIdx.x;
    int b = blockIdx.y * BW + tx;

    extern __shared__ int sh_v2e[];
    #pragma unroll
    for (int i = 0; i < (DV_PAD + BW - 1) / BW; i++) {{
        int kk = tx + i * BW;
        if (kk < DV_PAD) {{
            sh_v2e[kk] = v2e[v * DV_PAD + kk];
        }}
    }}
    __syncthreads();

    if (b >= B) return;
    float sum = 0.0f;
    #pragma unroll
    for (int k = 0; k < DV_PAD; k++) {{
        sum += c2v[(long long)sh_v2e[k] * B + b];
    }}
    posterior[(long long)v * B + b] = prior[(long long)v * B + b] + sum;
}}

//   bias = Lambda(t) = (1 - gamma[v]) * prior_in[v,b] + gamma[v] * M_prev[v,b]
//   prior_out[v,b] = bias                 (per-iteration bias for resyncs)
//   posterior[v,b] = bias + sum_e(c2v)    (seeds the layered sweep this iter)
extern "C" __global__ void memory_iter_init(
    const float* __restrict__ prior_in,   // Lambda0 (n, B)
    const float* __restrict__ M_prev,      // (n, B)
    const float* __restrict__ gamma,       // (n,)
    const float* __restrict__ c2v,         // (E+1, B)
    const int*   __restrict__ v2e,         // (n, DV_PAD)
    const int B, const int n, const int E,
    float* __restrict__ prior_out,         // (n, B)
    float* __restrict__ posterior          // (n, B)
) {{
    int v = blockIdx.x;
    int b = blockIdx.y * BW + threadIdx.x;
    if (b >= B || v >= n) return;
    long long off = (long long)v * B + b;
    float g = gamma[v];
    float bias = (1.0f - g) * prior_in[off] + g * M_prev[off];
    float sum = 0.0f;
    const int* e = v2e + (long long)v * DV_PAD;
    #pragma unroll
    for (int k = 0; k < DV_PAD; k++) {{
        sum += c2v[(long long)e[k] * B + b];
    }}
    prior_out[off] = bias;
    posterior[off] = bias + sum;
}}
"""

    def _build_arrays(H, dc_pad: int, dv_pad: int):
        if sp.issparse(H):
            csr = H.tocsr().astype(np.uint8)
        else:
            csr = sp.csr_matrix(np.asarray(H, dtype=np.uint8))
        csr.sort_indices()
        csr.eliminate_zeros()
        m, n = csr.shape
        indptr = csr.indptr.astype(np.int32)
        indices = csr.indices.astype(np.int32)
        nnz = csr.nnz
        dc_real = int(np.diff(indptr).max())
        if dc_real > dc_pad:
            raise ValueError(f'dc_max={dc_real} > dc_pad={dc_pad}')
        csc = csr.tocsc()
        csc_indptr = csc.indptr.astype(np.int32)
        csc_indices = csc.indices.astype(np.int32)
        dv_real = int(np.diff(csc_indptr).max())
        if dv_real > dv_pad:
            raise ValueError(f'dv_max={dv_real} > dv_pad={dv_pad}')
        edge_v = indices
        c2e = np.full((m, dc_pad), nnz, dtype=np.int32)
        c_neigh_padded = np.full((m, dc_pad), n, dtype=np.int32)
        c_neighbors = np.full((m, dc_real), n, dtype=np.int32)
        c_valid = np.zeros((m, dc_real), dtype=np.int32)
        for c in range(m):
            s, e = (indptr[c], indptr[c + 1])
            d = e - s
            c2e[c, :d] = np.arange(s, e)
            c_neigh_padded[c, :d] = indices[s:e]
            c_neighbors[c, :d] = indices[s:e]
            c_valid[c, :d] = 1
        v2e = np.full((n, dv_pad), nnz, dtype=np.int32)
        counts = np.zeros(n, dtype=np.int32)
        for ei in range(nnz):
            v = edge_v[ei]
            v2e[v, counts[v]] = ei
            counts[v] += 1
        v_checks = np.full((n, dv_real), m, dtype=np.int32)
        v_valid = np.zeros((n, dv_real), dtype=np.int32)
        for v in range(n):
            s, e = (csc_indptr[v], csc_indptr[v + 1])
            v_checks[v, :e - s] = csc_indices[s:e]
            v_valid[v, :e - s] = 1
        return dict(m=m, n=n, nnz=nnz, dc_pad=dc_pad, dv_pad=dv_pad, dc_real=dc_real, dv_real=dv_real, edge_v=edge_v, c2e=c2e, v2e=v2e, c_neigh_padded=c_neigh_padded, c_neighbors=c_neighbors, c_valid=c_valid, v_checks=v_checks, v_valid=v_valid)

    def _alpha_schedule(max_iter: int, alpha_max: float, tau: float, const: bool) -> np.ndarray:
        """Build the per-iteration damping schedule."""
        if const:
            return np.full(max_iter, np.float32(alpha_max), dtype=np.float32)
        return np.array([alpha_max * (1.0 - np.exp(-(t + 1) / tau)) for t in range(max_iter)], dtype=np.float32)

    def _layer_ranges(m: int, K: int):
        if K < 1 or K > m:
            raise ValueError(f'K must satisfy 1<=K<=m; got K={K}, m={m}')
        base = m // K
        rem = m - base * K
        ranges = []
        s = 0
        for k in range(K):
            sz = base + (1 if k < rem else 0)
            ranges.append((s, s + sz))
            s += sz
        return ranges

    def _validate_layers(layers, m: int):
        """Explicit layers must exactly tile [0, m): every row in exactly one
        range. Processing ORDER is the list order (need not be ascending)."""
        norm = [(int(s), int(e)) for s, e in layers]
        for s, e in norm:
            if not 0 <= s < e <= m:
                raise ValueError(f'layer range ({s}, {e}) out of bounds for m={m}')
        by_start = sorted(norm)
        cursor = 0
        for s, e in by_start:
            if s != cursor:
                raise ValueError(f'explicit layers must tile [0, {m}) exactly; gap/overlap at row {cursor} (next range starts at {s})')
            cursor = e
        if cursor != m:
            raise ValueError(f'explicit layers must tile [0, {m}) exactly; coverage ends at {cursor}')
        return norm

    def _build_layer_touched_vars_from_ranges(H: sp.spmatrix, layer_ranges):
        """Per-layer touched-variable subsets, in the given (processing) order."""
        H = sp.csr_matrix(H)
        K = len(layer_ranges)
        pieces = []
        offsets = np.zeros(K + 1, dtype=np.int32)
        for k, (ls, le) in enumerate(layer_ranges):
            rows = H[ls:le]
            v_uniq = np.unique(rows.indices).astype(np.int32)
            pieces.append(v_uniq)
            offsets[k + 1] = offsets[k] + v_uniq.size
        flat = np.concatenate(pieces) if pieces else np.empty(0, dtype=np.int32)
        return (flat.astype(np.int32), offsets)

    def _bucket_size(target: int, buckets=_REBATCH_BUCKETS) -> int:
        for b in buckets:
            if b >= target:
                return b
        return buckets[-1]

    @dataclass
    class QuorumPhase:
        """One ordered relay leg followed by num_sets disordered legs."""
        name: str
        priors: list
        num_sets: int = 40
        leg_max_iter: int = 60
        gamma0: float = 0.1
        gamma0_iters: int = 80
        gamma_center: float = 0.21
        gamma_width: float = 0.9
        alpha: float = 1.0
        alpha_const: bool = True
        tau: float = 5.0
        quorum: int = 2

        @property
        def n_runs(self) -> int:
            return self.num_sets + 1

    QUORUM_PHASE = QuorumPhase('layered_quorum', [(1.0, 0.0)], num_sets=40, leg_max_iter=60, gamma0=0.1, gamma0_iters=80, gamma_center=0.21, gamma_width=0.9, alpha=1.0, alpha_const=True, quorum=2)

    @dataclass
    class _GraphBundle:
        """Per-(slot, B) bundle: persistent device buffers + 2 cuda graphs."""
        leg0_graph: object
        legN_graph: object
        synd: cp.ndarray
        prior_in: cp.ndarray
        prior: cp.ndarray
        c2v: cp.ndarray
        posterior: cp.ndarray
        m_prev: cp.ndarray
        residual: cp.ndarray
        unsat: cp.ndarray
        weight: cp.ndarray
        best_post: cp.ndarray
        best_res: cp.ndarray
        best_weight: cp.ndarray
        n_conv: cp.ndarray
        corr: cp.ndarray
        found: cp.ndarray
        current_post: cp.ndarray
        gamma: cp.ndarray
        B: int

    class LayeredQuorumBP:
        """Layered belief propagation with configurable check order and coset-quorum acceptance."""
        BASE_SEED = 12345
        record_cosets = True

        def __init__(self, H, channel_llr, *, obs_matrix, K: int=64, phase: QuorumPhase=QUORUM_PHASE, batch_size: int=64, dc_pad: int=_DC_PAD, dv_pad: int=_DV_PAD, base_seed: int=12345, rebatch: bool=True, rebatch_buckets: tuple=_REBATCH_BUCKETS, num_slots: int=1, prebuild_bundles: bool=False, n_warps: int=_N_WARPS, lb_min_blocks: int | None=1, conv_rows=None, weight_llr=None, layers=None):
            if num_slots < 1:
                raise ValueError(f'num_slots must be >= 1; got {num_slots}')
            if int(phase.quorum) < 1:
                raise ValueError(f'quorum must be >= 1; got {phase.quorum}')
            arr = _build_arrays(H, dc_pad, dv_pad)
            self.m = arr['m']
            self.n = arr['n']
            self.E = arr['nnz']
            self.dc_pad = arr['dc_pad']
            self.dv_pad = arr['dv_pad']
            self.dc_real = arr['dc_real']
            self.dv_real = arr['dv_real']
            self.channel_llr = np.ascontiguousarray(channel_llr, dtype=np.float32)
            self.K = K
            self.phase = phase
            import cupyx.scipy.sparse as cusp
            L_csr = sp.csr_matrix(obs_matrix)
            self.k = int(L_csr.shape[0])
            self._L_gpu = cusp.csr_matrix(L_csr.astype(np.float32))
            self.batch_size = batch_size
            self.BASE_SEED = base_seed
            self.rebatch = bool(rebatch)
            self.rebatch_buckets = tuple(rebatch_buckets)
            self.num_slots = int(num_slots)
            if int(n_warps) < 1 or int(n_warps) & int(n_warps) - 1 != 0:
                raise ValueError(f'n_warps must be a positive power of 2; got {n_warps}')
            self.n_warps = int(n_warps)
            max_elems_per_warp = (int(self.dc_pad) + self.n_warps - 1) // self.n_warps
            if max_elems_per_warp > 64:
                raise ValueError(f'n_warps={self.n_warps} too small for dc_pad={self.dc_pad}: max_elems_per_warp={max_elems_per_warp} exceeds 64-bit sign cache.')
            if lb_min_blocks is None:
                self.lb_min_blocks = max(1, 2048 // (self.n_warps * _BWARP))
            else:
                self.lb_min_blocks = int(lb_min_blocks)
            if layers is not None:
                self._layers = _validate_layers(layers, self.m)
            else:
                self._layers = _layer_ranges(self.m, self.K)
            if conv_rows is not None:
                cr = np.ascontiguousarray(np.asarray(conv_rows, dtype=np.int32))
                if cr.ndim != 1 or cr.size == 0:
                    raise ValueError('conv_rows must be a non-empty 1-D index array')
                if int(cr.min()) < 0 or int(cr.max()) >= self.m:
                    raise ValueError(f'conv_rows indices out of range [0, {self.m})')
                self._conv_rows_d = cp.asarray(cr)
                self.n_conv_rows = int(cr.size)
            else:
                self._conv_rows_d = None
                self.n_conv_rows = self.m
            self._c2e_d = cp.asarray(arr['c2e'])
            self._c_neigh_padded_d = cp.asarray(arr['c_neigh_padded'])
            self._v2e_d = cp.asarray(arr['v2e'])
            self._c_neighbors_d = cp.asarray(arr['c_neighbors'])
            self._c_valid_d = cp.asarray(arr['c_valid'])
            self._v_checks_d = cp.asarray(arr['v_checks'])
            self._v_valid_d = cp.asarray(arr['v_valid'])
            H_csr = sp.csr_matrix(H)
            c_degrees = np.diff(H_csr.indptr).astype(np.int32)
            self._c_degrees_d = cp.asarray(c_degrees)
            flat, offsets = _build_layer_touched_vars_from_ranges(H, self._layers)
            self._touched_flat_d = cp.asarray(flat)
            self._touched_offsets = offsets
            self._check_order_d = cp.arange(self.m, dtype=cp.int32)
            self._mod = cp.RawModule(code=_NONTEMPLATED_KERNELS_SRC)
            self._resid = self._mod.get_function('residual_count')
            self._resid_idx = self._mod.get_function('residual_count_idx')
            self._weight = self._mod.get_function('compute_weight')
            self._sel_perb_init = self._mod.get_function('select_perb_init')
            self._sel_perb_step = self._mod.get_function('select_perb_step')
            self._sel_var_init = self._mod.get_function('select_var_init')
            self._sel_var_step = self._mod.get_function('select_var_step')
            src = _TEMPLATED_KERNELS_SRC.format(dc_pad=int(self.dc_pad), dv_pad=int(self.dv_pad), bwarp=int(_BWARP), n_warps=int(self.n_warps), lb_min_blocks=int(self.lb_min_blocks))
            self._tmod = cp.RawModule(code=src)
            self._lcompute = self._tmod.get_function('layered_check_compute_inplace')
            self._lresync_sub = self._tmod.get_function('layered_var_resync_subset')
            self._mem_init = self._tmod.get_function('memory_iter_init')
            smem_check = self._smem_check()
            if smem_check > 48 * 1024:
                cap = int(cp.cuda.Device().attributes.get('MaxSharedMemoryPerBlockOptin', 0))
                if cap and smem_check > cap:
                    raise RuntimeError(f'check kernel needs {smem_check} B of dynamic shmem but device opt-in cap is {cap} B.')
                self._lcompute.max_dynamic_shared_size_bytes = smem_check
            self._slot_streams = [cp.cuda.Stream(non_blocking=True) for _ in range(self.num_slots)]
            self._slot_graph_caches: list[dict[tuple, _GraphBundle]] = [{} for _ in range(self.num_slots)]
            self._channel_llr_d = cp.asarray(self.channel_llr)
            if weight_llr is not None:
                wl = np.ascontiguousarray(np.asarray(weight_llr, dtype=np.float32))
                if wl.shape != (self.n,):
                    raise ValueError(f'weight_llr must have shape ({self.n},); got {wl.shape}')
                self._weight_vec_d = cp.asarray(wl)
                self._weight_vec_uses_channel = False
            else:
                self._weight_vec_d = self._channel_llr_d
                self._weight_vec_uses_channel = True
            if c_degrees.size:
                print(f"[layered quorum] dc: min={int(c_degrees.min())} avg={float(c_degrees.mean()):.1f} max={int(c_degrees.max())} DC_PAD={int(self.dc_pad)} N_WARPS={self.n_warps} lb={self.lb_min_blocks} num_sets={phase.num_sets} Tr={phase.leg_max_iter} T0={phase.gamma0_iters} gamma0={phase.gamma0} gctr={phase.gamma_center} gwid={phase.gamma_width} alpha={phase.alpha} const={phase.alpha_const} quorum={phase.quorum} num_slots={self.num_slots} conv_rows={self.n_conv_rows}/{self.m} layers={len(self._layers)} weight_vec={('custom' if weight_llr is not None else 'channel_llr')}")
            self._alpha0 = _alpha_schedule(phase.gamma0_iters, phase.alpha, phase.tau, phase.alpha_const)
            self._alphaN = _alpha_schedule(phase.leg_max_iter, phase.alpha, phase.tau, phase.alpha_const)
            self._gamma_lo = float(phase.gamma_center - phase.gamma_width / 2.0)
            self._gamma_hi = float(phase.gamma_center + phase.gamma_width / 2.0)
            if prebuild_bundles:
                import time as _time
                t_pb = _time.perf_counter()
                n_built = 0
                for slot in range(self.num_slots):
                    with self._slot_streams[slot]:
                        for B in self.rebatch_buckets:
                            self._get_bundle(slot, int(B))
                            n_built += 1
                print(f'[layered quorum] prebuilt {n_built} bundles in {_time.perf_counter() - t_pb:.1f}s')

        def set_channel_llr(self, channel_llr) -> None:
            """Replace the channel prior without rebuilding the CUDA graph."""
            updated = np.ascontiguousarray(channel_llr, dtype=np.float32)
            if updated.shape != (self.n,):
                raise ValueError(f'channel_llr must have shape ({self.n},); got {updated.shape}')
            if not np.all(np.isfinite(updated)):
                raise ValueError('channel_llr must be finite')
            self.channel_llr = updated
            self._channel_llr_d[...] = cp.asarray(updated)

        def set_weight_llr(self, weight_llr) -> None:
            """Update the converged-leg selection objective without rebuilding.

            This is available only when the decoder was constructed with an
            explicit ``weight_llr`` vector.  Keeping that device allocation
            separate from the channel allocation makes repeated affine/kernel
            decodes safe: changing the selection objective cannot silently change
            the BP prior (and vice versa).
            """
            if self._weight_vec_uses_channel:
                raise RuntimeError('set_weight_llr requires an explicit weight_llr at construction')
            updated = np.ascontiguousarray(weight_llr, dtype=np.float32)
            if updated.shape != (self.n,):
                raise ValueError(f'weight_llr must have shape ({self.n},); got {updated.shape}')
            if not np.all(np.isfinite(updated)):
                raise ValueError('weight_llr must be finite')
            self._weight_vec_d[...] = cp.asarray(updated)

        def _smem_check(self) -> int:
            return (2 * self.dc_pad + 4 * self.n_warps * _BWARP) * 4

        def _smem_resync(self) -> int:
            return self.dv_pad * 4

        def _build_bundle(self, B: int) -> _GraphBundle:
            """Allocate persistent buffers + capture leg-0 and leg-N graphs."""
            m, n, E = (self.m, self.n, self.E)
            synd_d = cp.zeros((m, B), dtype=cp.uint8)
            prior_in_d = cp.zeros((n, B), dtype=cp.float32)
            prior_d = cp.zeros((n, B), dtype=cp.float32)
            c2v_d = cp.zeros((E + 1, B), dtype=cp.float32)
            posterior_d = cp.zeros((n, B), dtype=cp.float32)
            m_prev_d = cp.zeros((n, B), dtype=cp.float32)
            residual_d = cp.zeros((B,), dtype=cp.int32)
            unsat_d = cp.zeros((m, B), dtype=cp.uint8)
            weight_d = cp.zeros((B,), dtype=cp.float32)
            best_post_d = cp.zeros((n, B), dtype=cp.float32)
            best_res_d = cp.zeros((B,), dtype=cp.int32)
            best_weight_d = cp.zeros((B,), dtype=cp.float32)
            n_conv_d = cp.zeros((B,), dtype=cp.int32)
            corr_d = cp.zeros((n, B), dtype=cp.uint8)
            found_d = cp.zeros((B,), dtype=cp.uint8)
            current_post_d = cp.zeros((n, B), dtype=cp.float32)
            gamma_d = cp.zeros((n,), dtype=cp.float32)
            gy = (B + _BWARP - 1) // _BWARP
            check_block = (_BWARP, self.n_warps)
            resync_block = (_BWARP,)
            smem_check = self._smem_check()
            smem_resync = self._smem_resync()
            layer_ranges = self._layers
            offsets = self._touched_offsets
            quorum_nconv = np.int32(self.phase.quorum)
            pb_block = (64,)
            pb_grid = ((B + 63) // 64,)
            w_block = (256,)
            w_smem = 256 * 4

            def _capture_bp_iters(alpha_np):
                """Per-iteration memory BP. M_prev must be seeded before this call;
                c2v is reset here (messages do not warm-start, only marginals)."""
                c2v_d.fill(0)
                n_iters = int(alpha_np.shape[0])
                for it in range(n_iters):
                    a = float(alpha_np[it])
                    self._mem_init((n, gy), (_BWARP,), (prior_in_d, m_prev_d, gamma_d, c2v_d, self._v2e_d, np.int32(B), np.int32(n), np.int32(E), prior_d, posterior_d))
                    for k_layer, (ls, le) in enumerate(layer_ranges):
                        self._lcompute((le - ls, gy), check_block, (self._c2e_d, self._c_neigh_padded_d, self._check_order_d, self._c_degrees_d, synd_d, np.float32(a), np.int32(B), np.int32(m), np.int32(n), np.int32(E), np.int32(ls), posterior_d, c2v_d), shared_mem=smem_check)
                        off0 = int(offsets[k_layer])
                        off1 = int(offsets[k_layer + 1])
                        n_layer = off1 - off0
                        if n_layer == 0:
                            continue
                        subset_view = self._touched_flat_d[off0:off1]
                        self._lresync_sub((n_layer, gy), resync_block, (c2v_d, self._v2e_d, prior_d, subset_view, np.int32(B), np.int32(n_layer), np.int32(E), np.int32(self.dv_pad), posterior_d), shared_mem=smem_resync)
                    m_prev_d[...] = posterior_d

            def _capture_residual_weight():
                residual_d.fill(0)
                if self._conv_rows_d is not None:
                    self._resid_idx((self.n_conv_rows, gy), (_BWARP,), (posterior_d, self._c_neighbors_d, self._c_valid_d, synd_d, self._conv_rows_d, np.int32(B), np.int32(self.n_conv_rows), np.int32(n), np.int32(self.dc_real), residual_d, unsat_d))
                else:
                    self._resid((m, gy), (_BWARP,), (posterior_d, self._c_neighbors_d, self._c_valid_d, synd_d, np.int32(B), np.int32(m), np.int32(n), np.int32(self.dc_real), residual_d, unsat_d))
                weight_d.fill(0)
                self._weight((B,), w_block, (posterior_d, self._weight_vec_d, np.int32(n), np.int32(B), weight_d), shared_mem=w_smem)
            cap0 = cp.cuda.Stream(non_blocking=True)
            with cap0:
                cap0.begin_capture()
                m_prev_d[...] = prior_in_d
                _capture_bp_iters(self._alpha0)
                _capture_residual_weight()
                self._sel_var_init((n, gy), (_BWARP,), (posterior_d, np.int32(n), np.int32(B), best_post_d, current_post_d, corr_d))
                self._sel_perb_init(pb_grid, pb_block, (residual_d, weight_d, np.int32(B), quorum_nconv, best_res_d, best_weight_d, n_conv_d, found_d))
                graph0 = cap0.end_capture()
            capN = cp.cuda.Stream(non_blocking=True)
            with capN:
                capN.begin_capture()
                m_prev_d[...] = current_post_d
                _capture_bp_iters(self._alphaN)
                _capture_residual_weight()
                self._sel_var_step((n, gy), (_BWARP,), (posterior_d, residual_d, weight_d, best_res_d, best_weight_d, n_conv_d, found_d, quorum_nconv, np.int32(n), np.int32(B), best_post_d, current_post_d, corr_d))
                self._sel_perb_step(pb_grid, pb_block, (residual_d, weight_d, np.int32(B), quorum_nconv, best_res_d, best_weight_d, n_conv_d, found_d))
                graphN = capN.end_capture()
            return _GraphBundle(leg0_graph=graph0, legN_graph=graphN, synd=synd_d, prior_in=prior_in_d, prior=prior_d, c2v=c2v_d, posterior=posterior_d, m_prev=m_prev_d, residual=residual_d, unsat=unsat_d, weight=weight_d, best_post=best_post_d, best_res=best_res_d, best_weight=best_weight_d, n_conv=n_conv_d, corr=corr_d, found=found_d, current_post=current_post_d, gamma=gamma_d, B=B)

        def _get_bundle(self, slot: int, B: int) -> _GraphBundle:
            cache = self._slot_graph_caches[slot]
            bundle = cache.get(B)
            if bundle is None:
                bundle = self._build_bundle(B)
                cache[B] = bundle
            return bundle

        def _gen_prior_single(self, n_shots, scale, noise_std, seed_offset):
            n_var = self.n
            if noise_std == 0.0:
                return np.tile((self.channel_llr * scale)[:, None], (1, n_shots))
            priors = np.empty((n_var, n_shots), dtype=np.float32)
            for si in range(n_shots):
                seed = self.BASE_SEED + seed_offset + si * 997 & 4294967295
                rng = np.random.default_rng(seed)
                noise = rng.normal(0, noise_std, size=n_var).astype(np.float32)
                priors[:, si] = self.channel_llr * scale * (1.0 + noise)
            return priors

        def _run_phase(self, syndromes, phase, batch_size):
            n_shots = syndromes.shape[0]
            n_var = self.n
            out_conv = np.zeros(n_shots, dtype=bool)
            out_res = np.full(n_shots, 999999, dtype=np.int32)
            out_weight = np.full(n_shots, np.inf, dtype=np.float64)
            out_corr = np.zeros((n_shots, n_var), dtype=np.uint8)
            out_llr = np.zeros((n_shots, n_var), dtype=np.float32)
            out_variant = np.full(n_shots, -1, dtype=np.int32)
            out_nconv = np.zeros(n_shots, dtype=np.int32)
            remaining_idx = np.arange(n_shots)
            for prior_idx, (scale, noise_std) in enumerate(phase.priors):
                if len(remaining_idx) == 0:
                    break
                R = len(remaining_idx)
                rem_syndromes = syndromes[remaining_idx]
                conv_R = np.zeros(R, dtype=bool)
                best_res_R = np.full(R, 999999, dtype=np.int32)
                best_w_R = np.full(R, np.inf, dtype=np.float64)
                best_corr_R = np.zeros((R, n_var), dtype=np.uint8)
                best_llr_R = np.zeros((R, n_var), dtype=np.float32)
                nconv_R = np.zeros(R, dtype=np.int32)
                chunk_starts = list(range(0, R, batch_size))
                if self.num_slots == 1 or len(chunk_starts) == 1:
                    with self._slot_streams[0]:
                        for chunk_start in chunk_starts:
                            self._run_chunk_legs(0, rem_syndromes, chunk_start, batch_size, prior_idx, scale, noise_std, phase, conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R, nconv_R)
                else:
                    slot_chunk_starts = [chunk_starts[s::self.num_slots] for s in range(self.num_slots)]
                    threads = []
                    worker_excs: list = [None] * self.num_slots
                    for slot in range(self.num_slots):
                        t = threading.Thread(target=self._slot_worker, args=(slot, slot_chunk_starts[slot], rem_syndromes, batch_size, prior_idx, scale, noise_std, phase, conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R, nconv_R, worker_excs))
                        threads.append(t)
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join()
                    for exc in worker_excs:
                        if exc is not None:
                            raise exc
                out_nconv[remaining_idx] = nconv_R
                cg = remaining_idx[conv_R]
                if cg.size:
                    loc = np.where(conv_R)[0]
                    better = best_w_R[loc] < out_weight[cg]
                    upd_loc = loc[better]
                    upd_g = cg[better]
                    out_conv[upd_g] = True
                    out_res[upd_g] = 0
                    out_weight[upd_g] = best_w_R[upd_loc]
                    out_corr[upd_g] = best_corr_R[upd_loc]
                    out_llr[upd_g] = best_llr_R[upd_loc]
                    out_variant[upd_g] = prior_idx
                    out_conv[cg] = True
                nc = ~conv_R
                ncg = remaining_idx[nc]
                if ncg.size:
                    loc = np.where(nc)[0]
                    imp = ~out_conv[ncg] & (best_res_R[loc] < out_res[ncg])
                    upd_loc = loc[imp]
                    upd_g = ncg[imp]
                    out_res[upd_g] = best_res_R[upd_loc]
                    out_corr[upd_g] = best_corr_R[upd_loc]
                    out_llr[upd_g] = best_llr_R[upd_loc]
                remaining_idx = ncg
            return {'converged': out_conv, 'best_llr': out_llr, 'best_res': out_res, 'best_weight': out_weight, 'best_corr': out_corr, 'variant_idx': out_variant, 'n_conv': out_nconv}

        def _slot_worker(self, slot, my_chunk_starts, rem_syndromes, batch_size, prior_idx, scale, noise_std, phase, conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R, nconv_R, worker_excs):
            try:
                with self._slot_streams[slot]:
                    for chunk_start in my_chunk_starts:
                        self._run_chunk_legs(slot, rem_syndromes, chunk_start, batch_size, prior_idx, scale, noise_std, phase, conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R, nconv_R)
            except BaseException as e:
                worker_excs[slot] = e

        def _sample_gamma_sched(self, prior_idx, n_runs, seed_extra):
            """Draw a disordered-γ schedule for one batch on device.

            Returns a (n_runs, n) array; row `leg` is the γ vector broadcast across
            all shots in disordered leg `leg` (row 0 unused — leg 0 uses gamma0).
            The seed mixes in `seed_extra` (the batch's chunk_start) so different
            batches get independent γ draws while remaining reproducible run-to-run.
            """
            legs = cp.empty((n_runs, self.n), dtype=cp.float32)
            for leg in range(1, n_runs):
                seed = self.BASE_SEED + prior_idx * 100003 + leg * 7919 + int(seed_extra) * 2654435761 & 4294967295
                g = np.random.default_rng(seed).uniform(self._gamma_lo, self._gamma_hi, size=self.n).astype(np.float32)
                legs[leg] = cp.asarray(g)
            return legs

        def _run_chunk_legs(self, slot, rem_syndromes, chunk_start, batch_size, prior_idx, scale, noise_std, phase, conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R, nconv_R):
            n_var = self.n
            R = rem_syndromes.shape[0]
            chunk_end = min(chunk_start + batch_size, R)
            cs = chunk_end - chunk_start
            synd_chunk = rem_syndromes[chunk_start:chunk_end]
            synd_mB = np.ascontiguousarray(synd_chunk.T)
            seed_off = prior_idx * 10000 + chunk_start
            B = cs
            bundle = self._get_bundle(slot, B)
            bundle.synd[...] = cp.asarray(synd_mB)
            if noise_std == 0.0:
                bundle.prior_in[...] = cp.broadcast_to(self._channel_llr_d[:, None] * np.float32(scale), (n_var, B))
            else:
                priors_nB = self._gen_prior_single(cs, scale, noise_std, seed_off)
                bundle.prior_in[...] = cp.asarray(priors_nB)
            quorum = int(phase.quorum)
            rec_cosets: list[list[bytes]] = [[] for _ in range(cs)]
            n_rec = np.zeros(cs, dtype=np.int32)

            def _capture_cosets(bnd, l2p):
                """Record this leg's coset for every newly-converged live shot that
                has not yet reached `quorum`. Computes ob = L @ ê (mod 2) on the GPU
                and copies only the tiny (k,) labels to host."""
                res = cp.asnumpy(bnd.residual)
                conv_cols = np.nonzero(res == 0)[0]
                if conv_cols.size == 0:
                    return
                gl = l2p[conv_cols] - chunk_start
                keep = n_rec[gl] < quorum
                conv_cols = conv_cols[keep]
                gl = gl[keep]
                if conv_cols.size == 0:
                    return
                cols_d = cp.asarray(conv_cols)
                corr_gpu = (bnd.posterior[:, cols_d] < 0.0).astype(cp.float32)
                coset_gpu = (self._L_gpu @ corr_gpu).astype(cp.uint8) & 1
                coset_h = cp.asnumpy(coset_gpu).T
                for j in range(conv_cols.size):
                    gi = int(gl[j])
                    rec_cosets[gi].append(coset_h[j].tobytes())
                    n_rec[gi] += 1
            bundle.gamma[...] = cp.full(n_var, np.float32(phase.gamma0))
            bundle.leg0_graph.launch(stream=self._slot_streams[slot])
            live_to_prior = np.arange(chunk_start, chunk_start + cs, dtype=np.int32)
            if self.record_cosets:
                _capture_cosets(bundle, live_to_prior)
            gamma_sched = self._sample_gamma_sched(prior_idx, phase.n_runs, chunk_start)
            for leg in range(1, phase.n_runs):
                live_count = int((bundle.found == 0).sum().get())
                if live_count == 0:
                    break
                if self.rebatch and live_count < B:
                    target_B = _bucket_size(live_count, self.rebatch_buckets)
                    if live_count <= target_B < B:
                        bundle, B, live_to_prior = self._rebatch(slot, bundle, target_B, live_to_prior, conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R, nconv_R)
                bundle.gamma[...] = gamma_sched[leg]
                bundle.legN_graph.launch(stream=self._slot_streams[slot])
                if self.record_cosets:
                    _capture_cosets(bundle, live_to_prior)
            best_post_h = cp.asnumpy(bundle.best_post)
            best_res_h = cp.asnumpy(bundle.best_res)
            best_w_h = cp.asnumpy(bundle.best_weight).astype(np.float64)
            corr_h = cp.asnumpy(bundle.corr)
            nconv_h = cp.asnumpy(bundle.n_conv)
            conv_h = nconv_h >= 1
            best_llr_R[live_to_prior] = best_post_h.T
            best_res_R[live_to_prior] = best_res_h
            best_w_R[live_to_prior] = best_w_h
            best_corr_R[live_to_prior] = corr_h.T
            conv_R[live_to_prior] = conv_h
            nconv_R[live_to_prior] = nconv_h
            conv_quorum = np.zeros(cs, dtype=bool)
            for i in range(cs):
                cs_list = rec_cosets[i]
                if len(cs_list) >= quorum and len(set(cs_list)) == 1:
                    conv_quorum[i] = True
            conv_R[chunk_start:chunk_start + cs] = conv_quorum

        def _rebatch(self, slot, old_bundle, target_B, live_to_prior, conv_R, best_res_R, best_w_R, best_corr_R, best_llr_R, nconv_R):
            """Slice active and padding columns into a smaller batch."""
            B = old_bundle.B
            live_idx_d = cp.where(old_bundle.found == 0)[0]
            frozen_idx_d = cp.where(old_bundle.found != 0)[0]
            live_count = int(live_idx_d.size)
            n_pad = target_B - live_count
            pad_idx_d = frozen_idx_d[:n_pad]
            new_order_d = cp.concatenate([live_idx_d, pad_idx_d])
            dropped_idx_d = frozen_idx_d[n_pad:]
            if dropped_idx_d.size > 0:
                dropped_idx_h = cp.asnumpy(dropped_idx_d)
                dp = live_to_prior[dropped_idx_h]
                best_llr_R[dp] = cp.asnumpy(old_bundle.best_post[:, dropped_idx_d]).T
                best_res_R[dp] = cp.asnumpy(old_bundle.best_res[dropped_idx_d])
                best_w_R[dp] = cp.asnumpy(old_bundle.best_weight[dropped_idx_d]).astype(np.float64)
                best_corr_R[dp] = cp.asnumpy(old_bundle.corr[:, dropped_idx_d]).T
                nconv_dropped = cp.asnumpy(old_bundle.n_conv[dropped_idx_d])
                nconv_R[dp] = nconv_dropped
                conv_R[dp] = nconv_dropped >= 1
            new_bundle = self._get_bundle(slot, target_B)
            new_bundle.synd[...] = old_bundle.synd[:, new_order_d]
            new_bundle.prior_in[...] = old_bundle.prior_in[:, new_order_d]
            new_bundle.best_post[...] = old_bundle.best_post[:, new_order_d]
            new_bundle.best_res[...] = old_bundle.best_res[new_order_d]
            new_bundle.best_weight[...] = old_bundle.best_weight[new_order_d]
            new_bundle.n_conv[...] = old_bundle.n_conv[new_order_d]
            new_bundle.corr[...] = old_bundle.corr[:, new_order_d]
            new_bundle.current_post[...] = old_bundle.current_post[:, new_order_d]
            new_bundle.found[...] = cp.concatenate([cp.zeros(live_count, dtype=cp.uint8), cp.ones(n_pad, dtype=cp.uint8)])
            new_order_h = cp.asnumpy(new_order_d)
            return (new_bundle, target_B, live_to_prior[new_order_h])

        def run(self, syndromes, *, run_phase2: bool=True):
            """Decode a batch of syndromes."""
            syndromes = np.asarray(syndromes, dtype=np.uint8)
            n_shots = syndromes.shape[0]
            p = self._run_phase(syndromes, self.phase, self.batch_size)
            conv = p['converged']
            config = np.array(['NC'] * n_shots, dtype=object)
            for i in range(n_shots):
                vi = int(p['variant_idx'][i])
                if conv[i] and 0 <= vi < len(self.phase.priors):
                    ps = self.phase.priors[vi][0]
                    config[i] = f'{self.phase.name}_p{ps}'
            return {'converged': conv, 'correction': p['best_corr'], 'posterior_llr': p['best_llr'], 'best_residual': p['best_res'], 'best_weight': p['best_weight'], 'n_conv': p['n_conv'], 'config': config}
