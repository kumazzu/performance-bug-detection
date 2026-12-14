"""Repository-relative locations used by the prompt-construction scripts.

Issue records default to ``dataset/knowledge-preparation/``. That directory uses
``<repo>.json`` (for example ``pandas.json``). Loaders also accept the older
``performance_issues_from_<Software>.json`` names, so a private metadata
directory can still be passed with ``--perf-dir`` or ``--json-dir``.

Buggy-method labels are in ``labels/`` at the repository root.
Buggy method types are in ``prompt-construction/buggy-method-types/``.
Library checkouts and call-chain artifacts are not part of this release.
Scripts that need them look under ``prompt-construction/local-inputs/``.

The original FSE taxonomy workbook package lives under ``prompt-construction/fse-data/``.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterator, Optional

PROMPT_ROOT = Path(__file__).resolve().parent
REPO_ROOT = PROMPT_ROOT.parent

DATASET_KP = REPO_ROOT / "dataset" / "knowledge-preparation"

FSE_DATA_ROOT = PROMPT_ROOT / "fse-data" / "FSE_Datasets_PBs_in_DS_libs_FINAL"
FSE_TAXONOMY_DIR = FSE_DATA_ROOT / "RQ1&2_Impacts_and_Root_Causes"
FSE_ITER03_XLSX = (
    FSE_TAXONOMY_DIR / "Symptoms and Root Causes Taxonomy_iter_03(Final Results).xlsx"
)
FSE_ITER01_XLSX = (
    FSE_TAXONOMY_DIR / "Symptoms and Root Causes Taxonomy_iter_01(detailed).xlsx"
)

LOCAL_INPUTS = PROMPT_ROOT / "local-inputs"
DEFAULT_LABELS_DIR = REPO_ROOT / "labels"
DEFAULT_TYPE_STATS_DIR = PROMPT_ROOT / "buggy-method-types"
DEFAULT_ARTIFACTS_ROOT = LOCAL_INPUTS / "artifacts"
DEFAULT_REPOS_ROOT = LOCAL_INPUTS / "repos"
DEFAULT_BUG_REPORT_DIR = LOCAL_INPUTS / "bug-reports"

SLOW_EXECUTION = "slow execution time"


def resolve_api_key(cli_value: str = "") -> str:
    """API key from --api-key or OPENAI_API_KEY. No key is stored in the repo."""
    return (cli_value or os.getenv("OPENAI_API_KEY") or "").strip()


def resolve_base_url(cli_value: str = "") -> str:
    """Base URL from --base-url, OPENAI_BASE_URL, or OPENAI_API_BASE_URL."""
    return (
        cli_value
        or os.getenv("OPENAI_BASE_URL")
        or os.getenv("OPENAI_API_BASE_URL")
        or ""
    ).strip().rstrip("/")

DATASET_FILENAME_BY_REPO = {
    "pandas": "pandas.json",
    "numpy": "numpy.json",
    "scipy": "scipy.json",
    "matplotlib": "matplotlib.json",
    "scikit-learn": "scikit-learn.json",
    "astropy": "astropy.json",
    "sympy": "sympy.json",
    "xarray": "xarray.json",
    "seaborn": "seaborn.json",
}

LEGACY_FILENAME_BY_REPO = {
    "pandas": "performance_issues_from_Pandas.json",
    "numpy": "performance_issues_from_NumPy.json",
    "scipy": "performance_issues_from_SciPy.json",
    "matplotlib": "performance_issues_from_Matplotlib.json",
    "scikit-learn": "performance_issues_from_Scikit-Learn.json",
    "astropy": "performance_issues_from_Astropy.json",
    "sympy": "performance_issues_from_Sympy.json",
    "xarray": "performance_issues_from_Xarray.json",
    "seaborn": "performance_issues_from_Seaborn.json",
}

_ALIAS_KEY = {
    "pandas": "pandas",
    "numpy": "numpy",
    "scipy": "scipy",
    "matplotlib": "matplotlib",
    "scikitlearn": "scikit-learn",
    "sklearn": "scikit-learn",
    "astropy": "astropy",
    "sympy": "sympy",
    "xarray": "xarray",
    "seaborn": "seaborn",
}


def canonical_repo(name: str) -> str:
    key = re.sub(r"[^a-z0-9]+", "", (name or "").casefold())
    return _ALIAS_KEY.get(key, (name or "").strip().lower())


def is_slow_execution_record(record: dict) -> bool:
    """True when a record should be used as a knowledge-preparation sample.

    Records that still carry ``human 1 classification`` must be labeled
    ``slow execution time``. The released dataset omits that field because
    every record is already in the knowledge-preparation split, so a missing
    label is kept.
    """
    if not isinstance(record, dict):
        return False
    label = str(record.get("human 1 classification") or "").strip()
    if not label:
        return True
    return label == SLOW_EXECUTION


def resolve_issue_json(directory: Path, software_or_repo: str) -> Optional[Path]:
    """Return the issue JSON for one library, or None if it is not in ``directory``."""
    repo = canonical_repo(software_or_repo)
    names = []
    published = DATASET_FILENAME_BY_REPO.get(repo)
    legacy = LEGACY_FILENAME_BY_REPO.get(repo)
    if published:
        names.append(published)
    if legacy:
        names.append(legacy)
    for name in names:
        path = directory / name
        if path.is_file():
            return path
    return None


def iter_issue_json_files(directory: Path) -> Iterator[Path]:
    """Yield issue JSON files, skipping caches."""
    if not directory.is_dir():
        return
    seen = set()
    for name in DATASET_FILENAME_BY_REPO.values():
        path = directory / name
        if path.is_file():
            seen.add(path)
            yield path
    for path in sorted(directory.glob("performance_issues_from_*.json")):
        if path in seen or "cache" in path.name:
            continue
        seen.add(path)
        yield path
