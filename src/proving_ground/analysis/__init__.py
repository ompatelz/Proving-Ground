"""Pure, storage-independent statistics and failure analysis (documented in docs/STATS.md)."""

from proving_ground.analysis.compare import ANALYSIS_VERSION, compare, compare_paired
from proving_ground.analysis.failures import calibrate, cohens_kappa, tag_trajectory
from proving_ground.analysis.flakes import consistency_summary
from proving_ground.analysis.gate import GatePolicy, check_gate, evaluate_gate, simulate_gate
from proving_ground.analysis.power import exact_power, mde, simulate_power
from proving_ground.analysis.rows import AnalysisInputError, pair_rows
from proving_ground.analysis.stats import mcnemar_exact, newcombe_paired, wilson

__all__ = [
    "ANALYSIS_VERSION",
    "AnalysisInputError",
    "GatePolicy",
    "calibrate",
    "check_gate",
    "cohens_kappa",
    "compare",
    "compare_paired",
    "consistency_summary",
    "evaluate_gate",
    "exact_power",
    "mcnemar_exact",
    "mde",
    "newcombe_paired",
    "pair_rows",
    "simulate_gate",
    "simulate_power",
    "tag_trajectory",
    "wilson",
]
