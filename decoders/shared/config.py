"""Fixed parameters for CPU belief propagation and ordered-statistics decoding."""
import dataclasses
from typing import Optional

_DEFAULT_PHASE0_VARIANTS = (('std', 1.0, 0.0, 0), ('rnd', 1.0, 0.0, 1000000), ('opt', 0.8, 0.0, 100000), ('pes', 1.2, 0.0, 200000), ('thm', 1.0, 0.2, 300000))

_DEFAULT_PHASE2_VARIANTS = ((1.0, 0.0), (0.8, 0.0), (1.2, 0.0), (1.0, 0.2), (0.8, 0.2), (1.2, 0.2))

_DEFAULT_PHASE3_SINGLE_VARIANTS = (('gc1', 0.8, 1000, 0.3, 0.99, None), ('gc2', 0.6, 1000, 0.1, 0.9, None), ('gc3', 0.7, 500, 0.2, 0.99, None), ('gc5', 0.6, 200, 0.1, 0.8, None), ('gc6', 1.2, 500, 0.3, 0.9, None), ('gc7', 1.1, 1000, 0.2, 0.9, None), ('gc8', 1.5, 1000, 0.2, 0.9, None), ('gc9', 0.5, 200, 0.2, 0.9, None), ('gc10', 1.1, 500, 0.3, 0.8, None), ('gc11', 1.3, 500, 0.0, 0.99, None), ('gc12', 0.5, 1000, 0.1, 0.8, None), ('gc13', 0.5, 1000, 0.3, 0.95, None))

@dataclasses.dataclass(frozen=True)
class GariPipelineConfig:
    """Belief-propagation ensembles, acceptance thresholds and parity-check presentations."""
    stem: str
    dem_file: str = ''
    matrices_npz: str = ''
    base_seed: int = 42
    sampler_circuit_file: str = ''
    t1_use_gari: bool = True
    t1_init_dets_only: bool = False
    t1_shots_per_batch: int = 256
    t1_k: int = 224
    t1_n_iters: int = 30
    t1_algorithm: str = 'hybrid'
    t1_hybrid_sp_iters: int = 6
    t1_var_nwy: int = 4
    t1_alpha_max: float = 0.95
    t1_alpha_tau: float = 4.0
    t1_portfolio: tuple = ()
    t1_portfolio_row_blocks: int = 1
    t1_relay_attempts: int = 0
    t1_relay_batch_size: int = 256
    t1_relay_k: int = 224
    t1_relay_n_iters: int = 30
    t1_relay_algorithm: str = 'hybrid'
    t1_relay_hybrid_sp_iters: int = 6
    t1_relay_var_nwy: int = 4
    t1_relay_alpha_max: float = 0.95
    t1_relay_alpha_tau: float = 4.0
    t1_relay_n_legs: int = 2
    t2_use_gari: bool = True
    t2_init_dets_only: bool = False
    t2_compact_init: bool = False
    t2_n_warps: int = 32
    t2_shots_per_batch: int = 384
    t2_k: int = 64
    t2_batch_size: int = 2048
    t2_portfolio_order_seeds: tuple = ()
    t2_portfolio_row_blocks: int = 1
    t2_relay_base_seed: int = 12345
    t2_priors: tuple = ((1.0, 0.0),)
    t2_quorum: int = 3
    t2_num_slots: int = 1
    t2_num_sets: int = 40
    t2_leg_max_iter: int = 60
    t2_gamma0: float = 0.1
    t2_gamma0_iters: int = 80
    t2_gamma_center: float = 0.21
    t2_gamma_width: float = 0.9
    t2_alpha: float = 1.0
    t2_alpha_const: bool = True
    t2_tau: float = 5.0
    t2_stop_nconv: int = 1
    t3_cpu: int = 64
    t3_prep_timeout_s: int = 3600
    t3_a_batch_size: int = 256
    t3_a_timeout_s: int = 3600
    t3_c_batch_size: int = 64
    t3_c_timeout_s: int = 14400
    t3_d_batch_size: int = 4
    t3_d_timeout_s: int = 14400
    phase0_variants: tuple = _DEFAULT_PHASE0_VARIANTS
    phase0_iters: int = 100
    phase0_alpha_max: float = 0.99
    phase0_tau: float = 5.0
    phase0_require_quorum: bool = False
    phase0_quorum: int = 3
    phase0_seeds_per_variant: int = 1
    t3_pair_phase0_phase2: bool = False
    phase2_variants: tuple = _DEFAULT_PHASE2_VARIANTS
    phase2_runs: int = 40
    phase2_iters: int = 100
    phase2_alpha_max: float = 0.9
    phase2_tau: float = 5.0
    phase2_min_cost_select: bool = False
    phase2_use_memory: bool = True
    phase2_gamma0: float = 0.1
    phase2_gamma0_iters: int = 80
    phase2_gamma_center: float = 0.21
    phase2_gamma_width: float = 0.9
    phase2_stop_nconv: int = 5
    phase2_quorum: int = 3
    phase3_tau: float = 5.0
    phase3_single_variants: tuple = _DEFAULT_PHASE3_SINGLE_VARIANTS
    phase3_n_seeds_default: int = 10
    t3f_timeout_s: int = 1500
    gurobi_license_file: str = ''
    t3f_ip_time_limit_subdem_s: float = 450.0
    t3f_ip_full_time_limit_s: float = 900.0
    t3f_ip_redecode_timeouts: bool = False
    t3f_ip_gap_threshold: float = 0.5
    t3f_ip_full_gap_threshold: float = 0.1
    t3f_ip_hops: int = 1
    t3f_ip_init_dets_only: bool = False
    t3f_ip_timeout_s: int = 1800
    t3f_ip_cpu: int = 64
    t3g_enable: bool = False
    t3g_on_any_uncertified: bool = False
    t3g_cpu: int = 24
    t3g_gap_target: float = 0.1
    t3g_time_limit_s: float = 7200.0
    t3g_timeout_s: int = 8100
    gari_matrices_npz: str = ''
    n_measured_observables: int = 0

    def __post_init__(self) -> None:
        assert not (self.t1_use_gari and self.t1_init_dets_only), 't1_use_gari and t1_init_dets_only are mutually exclusive T1 systems; set at most one.'
        assert int(self.t1_relay_attempts) >= 0, 't1_relay_attempts must be nonnegative.'
        assert int(self.t1_relay_batch_size) >= 1, 't1_relay_batch_size must be positive.'
        assert int(self.t1_relay_n_legs) >= 2, 't1_relay_n_legs must be at least two.'
        assert int(self.t1_relay_k) >= 1 and int(self.t1_relay_n_iters) >= 1
        assert int(self.t1_relay_var_nwy) >= 1
        assert 0 <= int(self.t1_relay_hybrid_sp_iters) <= int(self.t1_relay_n_iters)
        assert self.t1_relay_algorithm in {'hybrid', 'sum_product', 'min_sum'}
        assert 0.0 < float(self.t1_relay_alpha_max) <= 1.0
        assert float(self.t1_relay_alpha_tau) > 0.0
        assert not self.t1_relay_attempts or self.t1_init_dets_only, 'selective T1 relay currently requires t1_init_dets_only=True.'
        assert not self.t1_portfolio or self.t1_init_dets_only, 'the strict T1 portfolio currently requires t1_init_dets_only=True.'
        assert not (self.t1_portfolio and self.t1_relay_attempts), 'the strict T1 portfolio and selective T1 relay cannot be enabled together.'
        assert int(self.t1_portfolio_row_blocks) >= 1
        for member in self.t1_portfolio:
            assert len(member) == 3 and int(member[2]) >= 1, 'T1 portfolio entries must be (label, order_seed, K).'
        assert not (self.t2_use_gari and self.t2_init_dets_only), 't2_use_gari and t2_init_dets_only are mutually exclusive T2 systems; set at most one.'
        assert not (self.t2_compact_init and self.t2_use_gari), 't2_compact_init selects the compact system and cannot be combined with t2_use_gari.'
        assert not self.t2_compact_init or self.t2_init_dets_only, 't2_compact_init requires t2_init_dets_only=True.'
        assert not self.t2_portfolio_order_seeds or self.t2_compact_init, 'the strict T2 portfolio requires t2_compact_init=True.'
        assert int(self.t2_portfolio_row_blocks) >= 1
        assert not self.t2_portfolio_order_seeds or len(self.t2_portfolio_order_seeds) >= 2, 'the strict T2 portfolio needs at least two schedules.'
        assert self.t2_n_warps > 0 and (not self.t2_n_warps & self.t2_n_warps - 1), 't2_n_warps must be a positive power of two.'
        assert int(self.phase0_seeds_per_variant) >= 1, 'phase0_seeds_per_variant must be at least one.'
        if self.phase0_require_quorum:
            assert int(self.phase0_quorum) >= 2, 'phase0_quorum must be at least two when the T3A quorum gate is enabled.'
            assert int(self.phase0_quorum) <= len(self.phase0_variants) * int(self.phase0_seeds_per_variant), 'phase0_quorum exceeds the number of available T3A votes.'
        if self.t3_pair_phase0_phase2:
            assert self.phase0_require_quorum, 'paired T3 requires the phase-0 quorum gate.'
            assert self.phase2_use_memory and int(self.phase2_quorum) >= 2, 'paired T3 requires the protected phase-2 relay quorum.'

    @property
    def matrices_npz_path(self) -> str:
        return self.matrices_npz or f'{self.stem}_matrices.npz'

    @property
    def gari_matrices_npz_path(self) -> str:
        return self.gari_matrices_npz or f'{self.stem}_gari_matrices.npz'

    @property
    def dem_file_path(self) -> str:
        return self.dem_file or f'{self.stem}.dem'

    @property
    def sampler_circuit_file_path(self) -> str:
        return self.sampler_circuit_file
