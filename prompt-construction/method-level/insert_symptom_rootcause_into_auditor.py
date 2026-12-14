#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Run from prompt-construction/ or prompt-construction/method-level.

Goal:
  1) Read overlap issue list from:
       ./fse_taxonomy_iter03_overlap_samples/*.json
     Each JSON contains samples with:
       - repo name
       - issue id
       - bug patterns

  2) Read detailed taxonomy iter_01 (detailed) from:
       prompt-construction/fse-data/FSE_Datasets_PBs_in_DS_libs_FINAL/RQ1&2_Impacts_and_Root_Causes/
         Symptoms and Root Causes Taxonomy_iter_01(detailed).xlsx

     This xlsx has multiple sheets (repos). Header is messy:
       - Issue-id (spans two rows)
       - Symptom -> (Extracted Text, Code)
       - Root Cause -> (Extracted Text, Code)
       - Optimization Pattern -> (ignore)

     We only care 6 repos:
       pandas, scikit-learn, scipy, numpy, matplotlib, seaborn

  3) For each overlap (repo, issue id), find matching iter_01 row(s) and extract:
       - Symptom / Extracted Text
       - Root Cause / Extracted Text

  4) Read ./auditor_system.txt (same directory) and, under:
       Root-cause patterns to prioritize (17) (SYMPTOM-ONLY)
     for the corresponding bug pattern item, insert bullet lines:
       - [repo #issue_id] Symptom: <symptom extracted text>. Root Cause: <root cause extracted text>

  Output behavior:
    - Always write a backup: auditor_system.txt.bak
    - Overwrite auditor_system.txt in-place.
    - Idempotent-ish: avoids duplicating identical lines (also dedups old-format bullets).

Usage:
  python insert_symptom_rootcause_into_auditor.py
  Optional:
    --overlap-dir fse_taxonomy_iter03_overlap_samples
    --xlsx-path   <path-to-iter01-xlsx>
    --auditor-txt auditor_system.txt
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import pandas as pd

_KP_ROOT = Path(__file__).resolve().parent.parent
if str(_KP_ROOT) not in sys.path:
    sys.path.insert(0, str(_KP_ROOT))
from paths import FSE_ITER01_XLSX



TARGET_REPOS: Set[str] = {"pandas", "scikit-learn", "scipy", "numpy", "matplotlib"}

REPO_ALIASES: Dict[str, str] = {
    "sklearn": "scikit-learn",
}

DEFAULT_OVERLAP_DIR = Path("fse_taxonomy_iter03_overlap_samples")

DEFAULT_XLSX_PATH = FSE_ITER01_XLSX

DEFAULT_AUDITOR_TXT = Path("auditor_system.txt")

PATTERN_SECTION_HEADER = "BUG PATTERNs to prioritize (17)"
PATTERN_LINE_RE = re.compile(r"^\s*(\d+)\)\s*(.+?)\s*$")

_WS_RE = re.compile(r"\s+")



def norm_repo_name(x: Any) -> str:
    if x is None:
        return ""
    s = str(x).strip().lower()
    s = s.replace("_", "-").replace(" ", "-")
    while "--" in s:
        s = s.replace("--", "-")
    return s


def canonical_repo_name(x: Any) -> str:
    """
    Normalize repo names and apply aliases:
      - "Sklearn" -> "scikit-learn"
    """
    r = norm_repo_name(x)
    return REPO_ALIASES.get(r, r)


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


def clean_text(x: Any) -> str:
    if x is None:
        return ""
    try:
        if isinstance(x, float) and x != x:
            return ""
    except Exception:
        pass
    s = str(x)
    s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ")
    s = _WS_RE.sub(" ", s).strip()
    return s


def pattern_key_exact(s: str) -> str:
    s = s.strip()
    s = _WS_RE.sub(" ", s)
    return s


def pattern_key_lower(s: str) -> str:
    return pattern_key_exact(s).casefold()


def ensure_sentence_end(s: str) -> str:
    s = s.strip()
    if not s:
        return s
    if s[-1] in ".!?":
        return s
    return s + "."


def find_col_single_or_multi(
    df: pd.DataFrame,
    first_level_must_contain: Sequence[str],
    second_level_must_contain: Optional[Sequence[str]] = None,
) -> Optional[Any]:
    """
    Try to locate a column in df.

    Supports:
      - MultiIndex columns (tuples like ("Symptom", "Extracted Text"))
      - Single-level columns (strings)

    Matching is "contains" (case-insensitive) after collapsing whitespace.
    """
    def _norm_cell(v: Any) -> str:
        if v is None:
            return ""
        s = str(v).strip().lower()
        s = _WS_RE.sub(" ", s)
        return s

    first_need = [k.strip().lower() for k in first_level_must_contain]
    second_need = [k.strip().lower() for k in (second_level_must_contain or [])]

    cols = list(df.columns)

    for c in cols:
        if isinstance(c, tuple) and len(c) >= 2:
            c0 = _norm_cell(c[0])
            c1 = _norm_cell(c[1])
            if all(k in c0 for k in first_need):
                if second_level_must_contain is None:
                    return c
                if all(k in c1 for k in second_need):
                    return c

    for c in cols:
        if isinstance(c, tuple):
            continue
        cn = _norm_cell(c)
        if all(k in cn for k in first_need):
            if second_level_must_contain is None:
                return c
            if all(k in cn for k in second_need):
                return c

    return None



def load_overlap_samples(overlap_dir: Path) -> List[Dict[str, Any]]:
    """
    Return list of dict items:
      {
        "repo": <canonical repo>,
        "issue_id": <int>,
        "bug_pattern": <str>
      }
    """
    out: List[Dict[str, Any]] = []
    if not overlap_dir.exists():
        raise SystemExit(f"[ERR] overlap dir not found: {overlap_dir}")

    json_files = sorted([p for p in overlap_dir.glob("*.json") if p.is_file()])
    if not json_files:
        raise SystemExit(f"[ERR] no json files found in: {overlap_dir}")

    for p in json_files:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[WARN] failed to read json: {p} ({e})")
            continue

        if not isinstance(data, dict):
            continue

        repo = canonical_repo_name(data.get("repo name")) or canonical_repo_name(p.stem)
        if repo not in TARGET_REPOS:
            continue

        samples = data.get("samples", [])
        if not isinstance(samples, list):
            continue

        for s in samples:
            if not isinstance(s, dict):
                continue
            iid = to_int(s.get("issue id"))
            bp = clean_text(s.get("bug patterns"))
            if iid is None or not bp:
                continue
            out.append({"repo": repo, "issue_id": iid, "bug_pattern": bp})

    return out



def load_iter01_issue_details(xlsx_path: Path) -> Dict[Tuple[str, int], List[Tuple[str, str]]]:
    """
    Return mapping:
      (repo, issue_id) -> list of (symptom_extracted_text, rootcause_extracted_text)
    Dedup identical pairs and skip completely empty pairs.
    """
    if not xlsx_path.exists():
        raise SystemExit(f"[ERR] xlsx not found: {xlsx_path}")

    try:
        sheets = pd.read_excel(xlsx_path, sheet_name=None, header=[0, 1], engine="openpyxl")
    except Exception:
        sheets = pd.read_excel(xlsx_path, sheet_name=None, header=0, engine="openpyxl")

    out: Dict[Tuple[str, int], List[Tuple[str, str]]] = {}

    for sheet_name, df in sheets.items():
        if df is None or df.empty:
            continue

        repo = canonical_repo_name(sheet_name)

        if repo not in TARGET_REPOS:
            repo_col = find_col_single_or_multi(df, ["repo"])
            if repo_col is not None:
                try:
                    series = df[repo_col]
                    for v in series.tolist():
                        r = canonical_repo_name(v)
                        if r in TARGET_REPOS:
                            repo = r
                            break
                except Exception:
                    pass

        if repo not in TARGET_REPOS:
            continue

        issue_col = (
            find_col_single_or_multi(df, ["issue"], ["id"])
            or find_col_single_or_multi(df, ["issue-id"])
            or find_col_single_or_multi(df, ["issue id"])
        )
        symp_ext_col = find_col_single_or_multi(df, ["symptom"], ["extracted", "text"])
        root_ext_col = find_col_single_or_multi(df, ["root", "cause"], ["extracted", "text"])

        if issue_col is None or symp_ext_col is None or root_ext_col is None:
            print(
                f"[WARN] sheet={sheet_name} repo={repo}: missing required cols "
                f"(issue_col={issue_col}, symptom_ext={symp_ext_col}, root_ext={root_ext_col})"
            )
            continue

        for _, row in df.iterrows():
            iid = to_int(row.get(issue_col))
            if iid is None:
                continue
            symp = clean_text(row.get(symp_ext_col))
            root = clean_text(row.get(root_ext_col))
            if not symp and not root:
                continue

            key = (repo, iid)
            out.setdefault(key, [])

            pair = (symp, root)
            if pair not in out[key]:
                out[key].append(pair)

    return out



def parse_prompt_patterns(lines: List[str]) -> Tuple[int, List[Tuple[int, str, int, int]]]:
    """
    Find the pattern section and parse its numbered items.

    Returns:
      (section_start_idx, items)
    where items is list of:
      (num, name, start_idx, end_idx_exclusive)
    """
    sec_idx = -1
    for i, ln in enumerate(lines):
        if PATTERN_SECTION_HEADER in ln:
            sec_idx = i
            break
    if sec_idx < 0:
        raise SystemExit(f"[ERR] cannot find section header in auditor_system.txt: {PATTERN_SECTION_HEADER}")

    end_section = len(lines)
    for i in range(sec_idx + 1, len(lines)):
        if lines[i].strip() == "Return JSON only.":
            end_section = i
            break

    items_raw: List[Tuple[int, str, int]] = []
    for i in range(sec_idx + 1, end_section):
        m = PATTERN_LINE_RE.match(lines[i])
        if not m:
            continue
        num = int(m.group(1))
        name = m.group(2).strip()
        items_raw.append((num, name, i))

    if not items_raw:
        raise SystemExit("[ERR] no numbered patterns found under the pattern section header")

    items: List[Tuple[int, str, int, int]] = []
    for idx, (num, name, start_i) in enumerate(items_raw):
        end_i = end_section
        if idx + 1 < len(items_raw):
            end_i = items_raw[idx + 1][2]
        items.append((num, name, start_i, end_i))

    return sec_idx, items


def is_symptom_rootcause_bullet(line: str) -> bool:
    s = line.strip()
    return s.startswith("-") and ("Symptom:" in s) and ("Root Cause:" in s)


def bullet_signature(line: str) -> str:
    """
    Normalize bullet for dedup across formats:
      "- Symptom: X. Root Cause: Y"
      "- [pandas #15364] Symptom: X. Root Cause: Y"
    -> "Symptom: X. Root Cause: Y"
    """
    s = line.strip()
    if s.startswith("-"):
        s = s[1:].strip()
    if s.startswith("["):
        j = s.find("]")
        if j != -1:
            s = s[j + 1 :].strip()
    s = _WS_RE.sub(" ", s)
    return s


def insert_bullets_into_prompt(
    prompt_text: str,
    bullets_by_pattern_exact: Dict[str, List[str]],
    bullets_by_pattern_lower: Dict[str, List[str]],
    lower_collisions: Set[str],
) -> Tuple[str, Dict[str, int]]:
    """
    Insert bullet lines under each matching pattern item.

    - Exact match by whitespace-collapsed key (case preserved)
    - Fallback to casefold key only when NOT ambiguous (no collisions)
    """
    lines = prompt_text.splitlines(keepends=False)
    _, items = parse_prompt_patterns(lines)

    inserted_total = 0
    inserted_per_pattern: Dict[str, int] = {}

    new_lines: List[str] = []
    cur = 0

    for _, name, start_i, end_i in items:
        new_lines.extend(lines[cur:start_i])
        segment = lines[start_i:end_i]

        pkey_exact = pattern_key_exact(name)
        bullets = bullets_by_pattern_exact.get(pkey_exact, [])

        if not bullets:
            pkey_lower = pattern_key_lower(name)
            if pkey_lower in bullets_by_pattern_lower and pkey_lower not in lower_collisions:
                bullets = bullets_by_pattern_lower[pkey_lower]

        if not bullets:
            new_lines.extend(segment)
            cur = end_i
            continue

        existing_sig: Set[str] = set()
        for ln in segment:
            if is_symptom_rootcause_bullet(ln):
                existing_sig.add(bullet_signature(ln))

        last_bullet_idx = -1
        for i, ln in enumerate(segment):
            if is_symptom_rootcause_bullet(ln):
                last_bullet_idx = i

        if last_bullet_idx >= 0:
            ins_at = last_bullet_idx + 1
        else:
            ins_at = min(1, len(segment))

        trim_end = len(segment)
        while trim_end > 0 and segment[trim_end - 1].strip() == "":
            trim_end -= 1
        tail_blanks = segment[trim_end:]
        core = segment[:trim_end]

        to_add: List[str] = []
        for b in bullets:
            b_strip = b.strip()
            if not b_strip:
                continue
            sig = bullet_signature(b_strip)
            if sig in existing_sig:
                continue
            to_add.append(b_strip)
            existing_sig.add(sig)

        if not to_add:
            new_lines.extend(segment)
            cur = end_i
            continue

        core_new = core[:]
        if ins_at > len(core_new):
            ins_at = len(core_new)

        core_new = core_new[:ins_at] + to_add + core_new[ins_at:]
        new_segment = core_new + tail_blanks

        new_lines.extend(new_segment)

        inserted_total += len(to_add)
        inserted_per_pattern[name] = inserted_per_pattern.get(name, 0) + len(to_add)

        cur = end_i

    new_lines.extend(lines[cur:])

    stats = {
        "inserted_total": inserted_total,
        "patterns_touched": len(inserted_per_pattern),
    }
    return "\n".join(new_lines) + ("\n" if prompt_text.endswith("\n") else ""), {
        **stats,
        **{f"pattern::{k}": v for k, v in inserted_per_pattern.items()},
    }



def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--overlap-dir", default=str(DEFAULT_OVERLAP_DIR), help="dir with overlap json files")
    ap.add_argument("--xlsx-path", default=str(DEFAULT_XLSX_PATH), help="iter_01 detailed xlsx path")
    ap.add_argument("--auditor-txt", default=str(DEFAULT_AUDITOR_TXT), help="auditor_system.txt path")
    args = ap.parse_args()

    here = Path(__file__).resolve().parent
    overlap_dir = (here / Path(args.overlap_dir)).resolve()
    xlsx_arg = Path(args.xlsx_path)
    xlsx_path = xlsx_arg if xlsx_arg.is_absolute() else (here / xlsx_arg).resolve()
    auditor_txt = (here / Path(args.auditor_txt)).resolve()

    if auditor_txt.name.endswith(".base"):
        raise SystemExit(f"[ERR] refusing to modify template: {auditor_txt}")
    if not auditor_txt.exists():
        template = here / "auditor_system.txt.base"
        if not template.exists():
            raise SystemExit(f"[ERR] auditor prompt not found: {auditor_txt} (and no template at {template})")
        shutil.copyfile(template, auditor_txt)
        print(f"[INFO] seeded {auditor_txt.name} from {template.name}")

    overlap_samples = load_overlap_samples(overlap_dir)
    print(f"[OK] loaded overlap samples: {len(overlap_samples)} from {overlap_dir}")

    details = load_iter01_issue_details(xlsx_path)
    print(f"[OK] loaded iter_01 details: {len(details)} (repo,issue) keys from {xlsx_path}")

    bullets_by_pattern_exact: Dict[str, List[str]] = {}
    bullets_by_pattern_lower: Dict[str, List[str]] = {}
    lower_to_exact_keys: Dict[str, Set[str]] = {}

    missing_detail = 0

    for s in overlap_samples:
        repo = str(s["repo"])
        iid = int(s["issue_id"])
        bug_pattern = str(s["bug_pattern"])

        pairs = details.get((repo, iid))
        if not pairs:
            missing_detail += 1
            continue

        bp_exact = pattern_key_exact(bug_pattern)
        bp_lower = pattern_key_lower(bug_pattern)

        lower_to_exact_keys.setdefault(bp_lower, set()).add(bp_exact)

        for symp, root in pairs:
            symp_c = clean_text(symp)
            root_c = clean_text(root)
            if not symp_c and not root_c:
                continue
            if not root_c:
                continue

            symp_c = ensure_sentence_end(symp_c) if symp_c else ""
            bullet = f"- Symptom: {symp_c} Root Cause: {root_c}".strip()

            bullets_by_pattern_exact.setdefault(bp_exact, [])
            if bullet not in bullets_by_pattern_exact[bp_exact]:
                bullets_by_pattern_exact[bp_exact].append(bullet)

            bullets_by_pattern_lower.setdefault(bp_lower, [])
            if bullet not in bullets_by_pattern_lower[bp_lower]:
                bullets_by_pattern_lower[bp_lower].append(bullet)

    lower_collisions: Set[str] = {lk for lk, ex in lower_to_exact_keys.items() if len(ex) >= 2}

    print(f"[INFO] overlap rows missing iter_01 details: {missing_detail}")
    if lower_collisions:
        print(f"[INFO] case-insensitive key collisions (fallback disabled for these): {len(lower_collisions)}")

    if not bullets_by_pattern_exact:
        print("[WARN] no bullets to insert (no overlaps had iter_01 details). Nothing changed.")
        return

    orig = auditor_txt.read_text(encoding="utf-8")
    new_text, stats = insert_bullets_into_prompt(
        orig,
        bullets_by_pattern_exact=bullets_by_pattern_exact,
        bullets_by_pattern_lower=bullets_by_pattern_lower,
        lower_collisions=lower_collisions,
    )

    backup_path = auditor_txt.with_suffix(auditor_txt.suffix + ".bak")
    shutil.copy2(auditor_txt, backup_path)
    auditor_txt.write_text(new_text, encoding="utf-8")

    print(f"[OK] wrote updated: {auditor_txt}")
    print(f"[OK] backup saved: {backup_path}")
    print(f"[STATS] inserted_total={stats.get('inserted_total', 0)} patterns_touched={stats.get('patterns_touched', 0)}")

    touched = [(k.replace("pattern::", ""), v) for k, v in stats.items() if k.startswith("pattern::")]
    if touched:
        print("[STATS] per-pattern inserted:")
        for name, cnt in sorted(touched, key=lambda x: (-x[1], x[0]))[:30]:
            print(f"  {cnt:4d}  {name}")


if __name__ == "__main__":
    main()
