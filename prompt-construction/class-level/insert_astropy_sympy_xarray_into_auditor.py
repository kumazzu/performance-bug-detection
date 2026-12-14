#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Append class-level summaries for Astropy, SymPy, and Xarray."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_root = Path(__file__).resolve().parent.parent
_file_level = _root / "file-level"
_class_level = _root / "class-level"
for _d in (_root, _file_level, _class_level):
    if str(_d) not in sys.path:
        sys.path.insert(0, str(_d))
from paths import DATASET_KP, is_slow_execution_record, resolve_api_key, resolve_base_url, resolve_issue_json

from build_file_auditor_step1_system import (
    DEFAULT_MODEL,
    _cache_key,
    _load_cache,
    _norm_label,
    _postprocess_one_sentence,
    _save_cache,
    atomic_write,
    fuzzy_match_pattern,
    load_json,
    make_openai_client,
    parse_sections,
)
from build_file_auditor_step2_system import summarize_class_level_via_llm

ROOT = Path(__file__).resolve().parent
PROMPT_ROOT = ROOT.parent
DATA_DIR = DATASET_KP
TARGET_PATH = ROOT / "file_auditor_step2_system.txt"
CACHE_PATH = PROMPT_ROOT / ".class_level_llm_cache_astropy_sympy_xarray.json"

ASX_REPOS = ("astropy", "sympy", "xarray")

SOFTWARE_TO_REPO = {
    "astropy": "astropy",
    "sympy": "sympy",
    "xarray": "xarray",
}


def load_filtered_samples(data_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Load astropy, sympy, and xarray records that have a bug pattern."""
    directory = Path(data_dir) if data_dir is not None else DATA_DIR
    out: List[Dict[str, Any]] = []
    for repo in ASX_REPOS:
        path = resolve_issue_json(directory, repo)
        if path is None:
            print(f"[WARN] missing: {repo} under {directory}", file=sys.stderr)
            continue
        try:
            data = load_json(path)
        except Exception as e:
            print(f"[WARN] failed to load {path}: {e}", file=sys.stderr)
            continue
        records = data if isinstance(data, list) else (data.get("samples") or data.get("data")) or []
        if not isinstance(records, list):
            continue
        for r in records:
            if not isinstance(r, dict):
                continue
            if not is_slow_execution_record(r):
                continue
            bp = r.get("bug pattern")
            if not bp or not str(bp).strip():
                continue
            out.append(r)
    return out


def group_by_repo_pattern(
    records: List[Dict[str, Any]],
    norm_labels: List[str],
) -> Dict[str, Dict[str, List[Dict[str, Any]]]]:
    """Map norm_label -> repo -> records for astropy, sympy, and xarray."""
    bp_repo: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    for r in records:
        software = (r.get("software name") or "").strip()
        repo = SOFTWARE_TO_REPO.get(software.lower())
        if repo is None:
            continue
        bp_raw = (r.get("bug pattern") or "").strip()
        if not bp_raw:
            continue
        nlab = fuzzy_match_pattern(_norm_label(bp_raw), norm_labels)
        if nlab is None:
            continue
        if nlab not in bp_repo:
            bp_repo[nlab] = {}
        if repo not in bp_repo[nlab]:
            bp_repo[nlab][repo] = []
        bp_repo[nlab][repo].append(r)
    return bp_repo


def append_to_section_ends(
    lines: List[str],
    sections: Dict[str, Any],
    norm_label_to_nums: Dict[str, List[str]],
    to_append: Dict[str, List[str]],
) -> List[str]:
    """Append lines for each section before the next section."""
    line_arr = lines[:]
    section_list = sorted(
        sections.items(),
        key=lambda kv: (kv[1].end_idx, -kv[1].start_idx),
        reverse=True,
    )
    for _num, sec in section_list:
        nlab = _norm_label(sec.label_text)
        entries = to_append.get(nlab) or []
        if not entries:
            continue
        insert_at = sec.end_idx
        chunk: List[str] = []
        for e in entries:
            line = e if e.endswith("\n") else e + "\n"
            chunk.append(line)
        line_arr[insert_at:insert_at] = chunk
    return line_arr


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Append class-level summaries for Astropy, SymPy, and Xarray"
    )
    ap.add_argument("--data-dir", type=Path, default=DATA_DIR, help="issue JSON directory (default: dataset/knowledge-preparation)")
    ap.add_argument("--target", type=Path, default=TARGET_PATH, help="file_auditor_step2_system.txt to append to")
    ap.add_argument("--cache-file", type=Path, default=CACHE_PATH, help="LLM cache path")
    ap.add_argument("--api-key", type=str, default="", help="API key")
    ap.add_argument("--base-url", type=str, default="", help="OpenAI-compatible base URL (default: OPENAI_BASE_URL)")
    ap.add_argument("--model", type=str, default=DEFAULT_MODEL, help="model name")
    ap.add_argument("--timeout", type=int, default=120, help="request timeout in seconds")
    ap.add_argument("--retries", type=int, default=3, help="LLM retries")
    ap.add_argument("--max-desc-chars", type=int, default=10000, help="max characters per description")
    ap.add_argument("--max-diff-chars", type=int, default=18000, help="max characters per diff")
    ap.add_argument("--no-llm", action="store_true", help="skip the LLM and use a placeholder sentence")
    ap.add_argument("--dry-run", action="store_true", help="do not write files")
    args = ap.parse_args()

    data_dir = args.data_dir
    target_path = args.target
    cache_path = args.cache_file

    if not data_dir.exists():
        raise FileNotFoundError(f"data directory not found: {data_dir}")
    if not target_path.exists():
        raise FileNotFoundError(
            f"target not found: {target_path}; run class-level/build_file_auditor_step2_system.py first"
        )

    no_llm = getattr(args, "no_llm", False)
    api_key = resolve_api_key(args.api_key)
    base_url = resolve_base_url(args.base_url)
    if not no_llm and not api_key:
        raise RuntimeError("Set OPENAI_API_KEY or pass --api-key")
    if not no_llm and not base_url:
        raise RuntimeError("Set OPENAI_BASE_URL or pass --base-url")

    client = None
    cache: Dict[str, str] = {}
    if not no_llm:
        client = make_openai_client(api_key=api_key, base_url=base_url, timeout_s=args.timeout)
        cache = _load_cache(cache_path)

    print("[INFO] loading Astropy, SymPy, and Xarray samples...", file=sys.stderr)
    records = load_filtered_samples(data_dir)
    print(
        f"[INFO] {len(records)} records with a bug pattern",
        file=sys.stderr,
    )

    print("[INFO] parsing file_auditor_step2_system.txt...", file=sys.stderr)
    raw = target_path.read_text(encoding="utf-8")
    lines = raw.splitlines(keepends=True)
    sections, norm_label_to_nums, _ = parse_sections(lines)
    norm_labels = list(norm_label_to_nums.keys())

    bp_repo = group_by_repo_pattern(records, norm_labels)
    to_append: Dict[str, List[str]] = {nlab: [] for nlab in norm_labels}
    llm_calls = 0
    cache_hits = 0

    def _display_label(nlab: str) -> str:
        nums = norm_label_to_nums.get(nlab)
        if nums and sections.get(nums[0]):
            return sections[nums[0]].label_text
        return nlab

    def _sort_key(nlab: str) -> int:
        nums = norm_label_to_nums.get(nlab)
        if not nums or not sections.get(nums[0]):
            return 0
        return sections[nums[0]].start_idx

    for nlab in sorted(bp_repo.keys(), key=_sort_key):
        repos = bp_repo.get(nlab) or {}
        if not repos:
            continue
        for repo in sorted(repos.keys()):
            recs = repos[repo]
            if not recs:
                continue
            ck = _cache_key(repo, nlab)
            sent = cache.get(ck, "").strip() if cache else ""
            if sent:
                cache_hits += 1
                sent = _postprocess_one_sentence(sent) or "(no summary)"
            elif no_llm:
                sent = "(no LLM run)"
            else:
                llm_calls += 1
                print(
                    f"[INFO] summarizing repo={repo} pattern={_display_label(nlab)[:50]}...",
                    file=sys.stderr,
                )
                sent = summarize_class_level_via_llm(
                    client=client,
                    model=args.model,
                    repo=repo,
                    bug_pattern=_display_label(nlab),
                    records=recs,
                    max_desc_chars=args.max_desc_chars,
                    max_diff_chars=args.max_diff_chars,
                    timeout_s=args.timeout,
                    retries=args.retries,
                )
                if not sent:
                    sent = "(no summary)"
                cache[ck] = sent
                _save_cache(cache_path, cache)
            to_append[nlab].append(f"- {sent}")

    print(f"[INFO] LLM calls {llm_calls}, cache hits {cache_hits}", file=sys.stderr)

    new_lines = append_to_section_ends(lines, sections, norm_label_to_nums, to_append)
    out_text = "".join(new_lines)

    if args.dry_run:
        print("[DRY-RUN] not writing files.", file=sys.stderr)
        print(out_text[:5000] + "\n... (truncated)" if len(out_text) > 5000 else out_text)
        return

    atomic_write(target_path, out_text)
    print(f"[OK] appended to {target_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
