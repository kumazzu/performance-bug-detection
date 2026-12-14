#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Run from prompt-construction/ or prompt-construction/method-level.

Goal:
  Parse:
    prompt-construction/fse-data/FSE_Datasets_PBs_in_DS_libs_FINAL/RQ1&2_Impacts_and_Root_Causes/
      Symptoms and Root Causes Taxonomy_iter_03(Final Results).xlsx
  This xlsx has multiple sheets, each sheet is a repo table with columns:
    Repo Name, Issue-id, Symptoms, Bug Patterns

  We only care these repos that overlap with the released dataset, excluding seaborn:
    pandas, scikit-learn, scipy, numpy, matplotlib

  Load issue records from:
    dataset/knowledge-preparation/<repo>.json
  Records without "human 1 classification" are kept. When that field is present,
  only "slow execution time" is kept.

  For each repo, find issue-ids that appear in BOTH:
    - FSE taxonomy xlsx
    - your metadata (and classification is slow execution time)

Notes:
  The taxonomy file may use repo aliases such as "Sklearn". This script canonicalizes
  repo names (e.g., sklearn -> scikit-learn) before matching.

Output:
  Create an output directory under script dir (method-level):
    ./fse_taxonomy_iter03_overlap_samples/
  And for each repo, write one json file, containing:
    - repo name
    - matched issues: list of {issue id, bug patterns}
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import pandas as pd

_KP_ROOT = Path(__file__).resolve().parent.parent
if str(_KP_ROOT) not in sys.path:
    sys.path.insert(0, str(_KP_ROOT))
from paths import DATASET_KP, FSE_ITER03_XLSX, is_slow_execution_record, resolve_issue_json


TARGET_REPOS: Set[str] = {"pandas", "scikit-learn", "scipy", "numpy", "matplotlib"}

OUTDIR_NAME = "fse_taxonomy_iter03_overlap_samples"

_WS_RE = re.compile(r"\s+")

REPO_ALIASES: Dict[str, str] = {
    "sklearn": "scikit-learn",
    "scikitlearn": "scikit-learn",
    "scikit-learn": "scikit-learn",
    "scikitlearn": "scikit-learn",
    "scikit-learn-": "scikit-learn",
    "scikit learn": "scikit-learn",
    "scikit  learn": "scikit-learn",
}


def norm_repo_name(s: Any) -> str:
    if s is None:
        return ""
    t = str(s).strip().lower()
    t = t.replace("_", "-").replace(" ", "-")
    while "--" in t:
        t = t.replace("--", "-")
    return t


def canonical_repo_name(s: Any) -> str:
    """
    Normalize + map aliases (e.g., Sklearn -> scikit-learn).
    """
    t = norm_repo_name(s)
    if not t:
        return ""
    t2 = t.replace("-", "")
    if t2 in {"scikitlearn"}:
        return "scikit-learn"
    return REPO_ALIASES.get(t, t)


def to_int(x: Any) -> Optional[int]:
    if x is None:
        return None
    try:
        if isinstance(x, float):
            if x != x:
                return None
            return int(x)
        if isinstance(x, int):
            return int(x)
        s = str(x).strip()
        if not s:
            return None
        if s.endswith(".0"):
            s = s[:-2]
        return int(s)
    except Exception:
        return None


def safe_str(x: Any) -> str:
    if x is None:
        return ""
    try:
        if isinstance(x, float) and x != x:
            return ""
    except Exception:
        pass
    return str(x)


def clean_bug_patterns(x: Any) -> str:
    """
    - Replace any line breaks with spaces
    - Collapse all whitespace into single spaces
    - Strip
    - Capitalize the FIRST character (capitalize the first character), keep the rest as-is
    """
    s = safe_str(x)
    s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ")
    s = _WS_RE.sub(" ", s).strip()
    if not s:
        return ""
    return s[0].upper() + s[1:]


def load_metadata_issue_set(meta_path: Path) -> Set[int]:
    """
    Return issue ids to intersect with the taxonomy.

    Released dataset records have no human-classification field and are kept.
    Older metadata files are filtered to "slow execution time".
    """
    with open(meta_path, "r", encoding="utf-8") as f:
        records = json.load(f)

    out: Set[int] = set()
    if not isinstance(records, list):
        return out

    for r in records:
        if not isinstance(r, dict):
            continue
        if not is_slow_execution_record(r):
            continue
        iid = to_int(r.get("issue id"))
        if iid is None:
            continue
        out.add(iid)
    return out


def detect_columns(df: pd.DataFrame) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Return column names for:
      repo_col, issue_col, bug_patterns_col
    Robust against minor header variations.
    """
    cols = list(df.columns)
    norm_map: Dict[str, str] = {}
    for c in cols:
        k = str(c).strip().lower()
        k = " ".join(k.split())
        norm_map[k] = c

    repo_col = None
    issue_col = None
    bug_col = None

    for k, orig in norm_map.items():
        if k in {"repo name", "reponame", "repo"}:
            repo_col = orig
        if k in {"issue-id", "issue id", "issueid", "issue"}:
            issue_col = orig
        if k in {"bug patterns", "bug pattern", "bugpatterns", "bugpattern"}:
            bug_col = orig

    return repo_col, issue_col, bug_col


def main() -> None:
    here = Path(__file__).resolve().parent
    excel_path = FSE_ITER03_XLSX

    if not excel_path.exists():
        raise SystemExit(f"[ERR] Excel not found: {excel_path}")

    metadata_dir = DATASET_KP
    if not metadata_dir.is_dir():
        raise SystemExit(f"[ERR] dataset dir not found: {metadata_dir}")

    out_dir = (here / OUTDIR_NAME).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    for stale in out_dir.glob("*.json"):
        if stale.stem not in TARGET_REPOS:
            stale.unlink()

    sheets: Dict[str, pd.DataFrame] = pd.read_excel(excel_path, sheet_name=None, engine="openpyxl")

    excel_rows_by_repo: Dict[str, List[Tuple[int, str]]] = {r: [] for r in TARGET_REPOS}

    for sheet_name, df in sheets.items():
        if df is None or df.empty:
            continue

        repo_col, issue_col, bug_col = detect_columns(df)
        if issue_col is None or bug_col is None:
            continue

        sheet_repo_guess = canonical_repo_name(sheet_name)

        for _, row in df.iterrows():
            repo_val = sheet_repo_guess
            if repo_col is not None:
                rv = canonical_repo_name(row.get(repo_col))
                if rv:
                    repo_val = rv

            if repo_val not in TARGET_REPOS:
                continue

            iid = to_int(row.get(issue_col))
            if iid is None:
                continue

            bug_patterns = clean_bug_patterns(row.get(bug_col))
            if not bug_patterns:
                continue

            excel_rows_by_repo[repo_val].append((iid, bug_patterns))

    for repo in sorted(TARGET_REPOS):
        meta_path = resolve_issue_json(metadata_dir, repo)
        if meta_path is None:
            print(f"[WARN] metadata file not found for repo={repo} under {metadata_dir}, skip")
            continue

        meta_issue_set = load_metadata_issue_set(meta_path)
        if not meta_issue_set:
            print(f"[WARN] no matched metadata issues (slow-time) for repo={repo}")
            continue

        seen: Set[Tuple[int, str]] = set()
        matched: List[Dict[str, Any]] = []

        for iid, bug_patterns in excel_rows_by_repo.get(repo, []):
            if iid not in meta_issue_set:
                continue
            key = (iid, bug_patterns)
            if key in seen:
                continue
            seen.add(key)
            matched.append(
                {
                    "repo name": repo,
                    "issue id": iid,
                    "bug patterns": bug_patterns,
                }
            )

        matched.sort(key=lambda d: int(d["issue id"]))

        out = {
            "repo name": repo,
            "count": len(matched),
            "samples": matched,
        }

        out_path = out_dir / f"{repo}.json"
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)

        print(f"[OK] repo={repo} matched={len(matched)} -> {out_path}")

    print(f"[DONE] outputs in: {out_dir}")


if __name__ == "__main__":
    main()
