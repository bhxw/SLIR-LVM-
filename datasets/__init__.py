"""TrustLogic frozen evaluation datasets: deterministic oracles + generators.

Sub-modules:
    oracles.py      make_stimulus / evaluate_trace_oracle / task_to_prompt_view
                    (20 deterministic behavioural judgements, ORACLE_IDS)
    families.py     18 scenario families used to build task instances
    verify.py       reference-vs-oracle self-consistency audit (100% / empty<15%)
    gen_datasets.py `python datasets/gen_datasets.py` -> *.jsonl + HOLDOUT_SHA256.txt
"""
from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

DATASETS_DIR = Path(__file__).resolve().parent

__all__ = ["DATASETS_DIR"]
