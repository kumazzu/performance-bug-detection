#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Render auditor_verify_system.txt from auditor_verify_system.txt.base.

Two passes are applied to the new verify template:

(1) Intent priors from the verify cache jsonl (rows with status == "success")
    are inserted into the three "Selection priors" sub-sections:
      - "1) Route split intent"
      - "2) Hot data-path intent"
      - "3) Other intents"
    This reuses ``build_verify_priors.render_verify_prompt`` unchanged.

(2) File-level characterizations are filled into the 16 numbered bug-pattern
    entries that live near the top of the new template, anchored by the line
    "Use the following 16 empirical performance bug patterns ...:". For each
    (repo, pattern) we reuse cached one-sentence summaries produced by
    ``build_file_auditor_step1_system.py`` (pandas / numpy / scipy / matplotlib
    / scikit-learn / seaborn) and ``insert_astropy_sympy_xarray_into_auditor.py``
    (astropy / sympy / xarray). The main-repo summaries are inserted right
    after each "N) Pattern" header; the astropy/sympy/xarray summaries are
    appended at the end of each section, mirroring the file-level scripts.

By default the bug-pattern filler is cache-only (no LLM calls). Pass
``--enable-llm`` to allow live LLM calls (with cache write-back); pass
``--skip-bug-patterns`` to skip step (2) entirely.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple



_HERE = Path(__file__).resolve().parent
_PROMPT_ROOT = _HERE.parent
_FILE_LEVEL_DIR = _PROMPT_ROOT / "file-level"
for _p in (str(_PROMPT_ROOT), str(_HERE), str(_FILE_LEVEL_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from paths import resolve_api_key, resolve_base_url



from build_verify_priors import (
    DEFAULT_CACHE_FILE,
    DEFAULT_OUTPUT,
    DEFAULT_TEMPLATE,
    STATUS_SUCCESS,
    load_cache_rows,
    render_verify_prompt,
)

from build_file_auditor_step1_system import (
    CACHE_PATH as MAIN_CACHE_PATH,
    DEFAULT_MODEL as FLS_DEFAULT_MODEL,
    OVERLAP_DIR,
    PERF_ISSUES_DIR,
    Section,
    _cache_key,
    _load_cache,
    _norm_label,
    _postprocess_one_sentence,
    _save_cache,
    apply_insertions,
    atomic_write,
    build_repo_pattern_issues,
    fetch_records_for_repo_pattern_set,
    load_overlap_samples,
    load_performance_issues_by_repo,
    make_openai_client,
    summarize_file_level_via_llm,
)

from insert_astropy_sympy_xarray_into_auditor import (
    CACHE_PATH as ASX_CACHE_PATH,
    DATA_DIR as ASX_DATA_DIR,
    append_to_section_ends,
    group_by_repo_pattern,
    load_filtered_samples,
)



VERIFY_PATTERN_ANCHOR_RE = re.compile(
    r"Use the following\s+(\d+)\s+empirical performance bug patterns",
    re.I,
)
SECTION_HEADER_RE = re.compile(r"^(\d+)\)\s+(.*)\s*$")


def parse_verify_sections(
    lines: List[str],
) -> Tuple[Dict[str, Section], Dict[str, List[str]], int]:
    """Parse the bug-pattern section in auditor_verify_system.txt(.base).

    Returns ``(sections, norm_label_to_nums, anchor_count)`` where ``sections``
    is keyed by the textual number ("1".."16") and the ``Section.end_idx`` of
    the LAST pattern points at the first non-blank, non-numbered line after
    the section (the natural section terminator), so that
    ``append_to_section_ends`` does not spill content beyond the bug-pattern
    block into unrelated tail sections (e.g. STRICT OUTPUT examples).
    """
    anchor_idx: Optional[int] = None
    anchor_count = 16
    for i, ln in enumerate(lines):
        m = VERIFY_PATTERN_ANCHOR_RE.search(ln)
        if m:
            anchor_idx = i
            try:
                anchor_count = int(m.group(1))
            except Exception:
                pass
            break
    if anchor_idx is None:
        raise RuntimeError(
            "Anchor not found: 'Use the following N empirical performance bug patterns'"
        )

    header_idxs: List[Tuple[int, str, str, str]] = []
    boundary_idx = len(lines)
    for i in range(anchor_idx + 1, len(lines)):
        raw = lines[i].rstrip("\n")
        m = SECTION_HEADER_RE.match(raw)
        if m:
            header_idxs.append((i, raw, m.group(2).strip(), m.group(1).strip()))
            continue
        if not raw.strip():
            continue
        if header_idxs:
            boundary_idx = i
            break

    if not header_idxs:
        raise RuntimeError("No bug-pattern section found after the anchor")

    sections: Dict[str, Section] = {}
    norm_label_to_nums: Dict[str, List[str]] = {}
    for idx, (i, full, label, num_str) in enumerate(header_idxs):
        start = i
        end = (
            header_idxs[idx + 1][0]
            if idx + 1 < len(header_idxs)
            else boundary_idx
        )
        sec = Section(
            header_line_idx=i,
            start_idx=start,
            end_idx=end,
            header_text=full,
            label_text=label,
            num=num_str,
        )
        sections[num_str] = sec
        nlab = _norm_label(label)
        norm_label_to_nums.setdefault(nlab, []).append(num_str)

    return sections, norm_label_to_nums, anchor_count




def _display_label(
    nlab: str,
    sections: Dict[str, Section],
    norm_label_to_nums: Dict[str, List[str]],
) -> str:
    nums = norm_label_to_nums.get(nlab) or []
    if nums and sections.get(nums[0]):
        return sections[nums[0]].label_text
    return nlab


def _section_sort_key(
    nlab: str,
    sections: Dict[str, Section],
    norm_label_to_nums: Dict[str, List[str]],
) -> int:
    nums = norm_label_to_nums.get(nlab) or []
    if not nums or not sections.get(nums[0]):
        return 0
    return sections[nums[0]].start_idx


def fill_bug_patterns(
    *,
    target_path: Path,
    overlap_dir: Path,
    perf_dir: Path,
    main_cache_path: Path,
    asx_cache_path: Path,
    enable_llm: bool,
    api_key: str,
    base_url: str,
    model: str,
    timeout_s: int,
    retries: int,
    max_desc_chars: int,
    max_diff_chars: int,
    asx_data_dir: Path,
) -> None:
    """Fill the 16 file-level bug-pattern entries in ``target_path`` in place.

    Pass 1 (insert after header): pandas/numpy/scipy/matplotlib/scikit-learn
    /seaborn summaries from the main file-level cache (and optionally fresh
    LLM calls), grouped by (norm_label, repo) via the same logic as
    ``build_file_auditor_step1_system.main``.

    Pass 2 (append at section end): astropy/sympy/xarray summaries from the
    asx file-level cache, grouped via ``group_by_repo_pattern`` exactly like
    ``insert_astropy_sympy_xarray_into_auditor.main``.

    Cache-first: cached summaries are reused; missing ones are filled by LLM
    only when ``enable_llm`` is True (otherwise the entry is skipped silently).
    """
    raw = target_path.read_text(encoding="utf-8")
    lines = raw.splitlines(keepends=True)
    sections, norm_label_to_nums, _ = parse_verify_sections(lines)

    client = None

    def _ensure_client() -> Any:
        nonlocal client
        if client is None and enable_llm:
            client = make_openai_client(
                api_key=api_key, base_url=base_url, timeout_s=timeout_s
            )
        return client

    main_cache: Dict[str, str] = (
        _load_cache(main_cache_path) if main_cache_path.exists() else {}
    )
    overlap = load_overlap_samples(overlap_dir)
    bp_repo_ids = build_repo_pattern_issues(overlap, norm_label_to_nums)
    perf_by_repo = load_performance_issues_by_repo(perf_dir)

    to_insert: Dict[str, List[str]] = {nlab: [] for nlab in norm_label_to_nums}
    main_cache_hits = main_llm_calls = main_skipped = 0

    for nlab in sorted(
        bp_repo_ids.keys(),
        key=lambda n: _section_sort_key(n, sections, norm_label_to_nums),
    ):
        repos = bp_repo_ids.get(nlab) or {}
        for repo in sorted(repos.keys()):
            issue_ids = repos[repo]
            recs = fetch_records_for_repo_pattern_set(repo, issue_ids, perf_by_repo)
            if not recs:
                continue
            ck = _cache_key(repo, nlab)
            cached = (main_cache.get(ck) or "").strip()
            if cached:
                main_cache_hits += 1
                sent = _postprocess_one_sentence(cached) or "(no summary)"
            elif enable_llm:
                cli = _ensure_client()
                if cli is None:
                    main_skipped += 1
                    continue
                main_llm_calls += 1
                disp = _display_label(nlab, sections, norm_label_to_nums)
                print(
                    f"[PATTERNS][LLM][main] repo={repo} pattern={disp[:40]}",
                    file=sys.stderr,
                )
                sent = summarize_file_level_via_llm(
                    client=cli,
                    model=model,
                    repo=repo,
                    bug_pattern=disp,
                    records=recs,
                    max_desc_chars=max_desc_chars,
                    max_diff_chars=max_diff_chars,
                    timeout_s=timeout_s,
                    retries=retries,
                )
                sent = sent or "(no summary)"
                main_cache[ck] = sent
                _save_cache(main_cache_path, main_cache)
            else:
                main_skipped += 1
                continue
            to_insert[nlab].append(f"- {sent}")

    new_lines = apply_insertions(lines, sections, to_insert)
    print(
        f"[PATTERNS][main] cache_hits={main_cache_hits} "
        f"llm_calls={main_llm_calls} skipped={main_skipped}",
        file=sys.stderr,
    )

    sections2, norm_label_to_nums2, _ = parse_verify_sections(new_lines)
    norm_labels2 = list(norm_label_to_nums2.keys())

    asx_cache: Dict[str, str] = (
        _load_cache(asx_cache_path) if asx_cache_path.exists() else {}
    )
    asx_records = load_filtered_samples(asx_data_dir)
    bp_repo_asx = group_by_repo_pattern(asx_records, norm_labels2)

    to_append: Dict[str, List[str]] = {nlab: [] for nlab in norm_labels2}
    asx_cache_hits = asx_llm_calls = asx_skipped = 0

    for nlab in sorted(
        bp_repo_asx.keys(),
        key=lambda n: _section_sort_key(n, sections2, norm_label_to_nums2),
    ):
        repos = bp_repo_asx.get(nlab) or {}
        for repo in sorted(repos.keys()):
            recs = repos[repo]
            if not recs:
                continue
            ck = _cache_key(repo, nlab)
            cached = (asx_cache.get(ck) or "").strip()
            if cached:
                asx_cache_hits += 1
                sent = _postprocess_one_sentence(cached) or "(no summary)"
            elif enable_llm:
                cli = _ensure_client()
                if cli is None:
                    asx_skipped += 1
                    continue
                asx_llm_calls += 1
                disp = _display_label(nlab, sections2, norm_label_to_nums2)
                print(
                    f"[PATTERNS][LLM][asx] repo={repo} pattern={disp[:40]}",
                    file=sys.stderr,
                )
                sent = summarize_file_level_via_llm(
                    client=cli,
                    model=model,
                    repo=repo,
                    bug_pattern=disp,
                    records=recs,
                    max_desc_chars=max_desc_chars,
                    max_diff_chars=max_diff_chars,
                    timeout_s=timeout_s,
                    retries=retries,
                )
                sent = sent or "(no summary)"
                asx_cache[ck] = sent
                _save_cache(asx_cache_path, asx_cache)
            else:
                asx_skipped += 1
                continue
            to_append[nlab].append(f"- {sent}")

    final_lines = append_to_section_ends(
        new_lines, sections2, norm_label_to_nums2, to_append
    )
    print(
        f"[PATTERNS][asx] cache_hits={asx_cache_hits} "
        f"llm_calls={asx_llm_calls} skipped={asx_skipped}",
        file=sys.stderr,
    )

    atomic_write(target_path, "".join(final_lines))




def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=(
            "Render auditor_verify_system.txt from existing verify cache jsonl "
            "(no LLM/Docker for the verify priors) and fill the 16 file-level "
            "bug-pattern entries (cache-first; LLM optional)."
        )
    )
    ap.add_argument("--cache-file", type=Path, default=DEFAULT_CACHE_FILE,
                    help="verify priors cache jsonl (default: %(default)s)")
    ap.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE,
                    help="auditor_verify_system.txt.base template (default: %(default)s)")
    ap.add_argument("--output", type=Path, default=DEFAULT_OUTPUT,
                    help="output auditor_verify_system.txt (default: %(default)s)")

    ap.add_argument("--skip-bug-patterns", action="store_true",
                    help="skip filling the 16 file-level bug-pattern entries")
    ap.add_argument("--enable-llm", action="store_true",
                    help="allow live LLM calls when a (repo, pattern) summary is "
                         "missing from the file-level cache (default: cache only)")
    ap.add_argument("--overlap-dir", type=Path, default=OVERLAP_DIR,
                    help="overlap JSON dir for main repos (default: %(default)s)")
    ap.add_argument("--perf-dir", type=Path, default=PERF_ISSUES_DIR,
                    help="performance_issues_from_*.json directory (default: %(default)s)")
    ap.add_argument("--asx-data-dir", type=Path, default=ASX_DATA_DIR,
                    help="astropy/sympy/xarray issue JSON dir "
                         "(default: %(default)s)")
    ap.add_argument("--main-cache", type=Path, default=MAIN_CACHE_PATH,
                    help="cache file for main-repo file-level summaries "
                         "(default: %(default)s)")
    ap.add_argument("--asx-cache", type=Path, default=ASX_CACHE_PATH,
                    help="cache file for astropy/sympy/xarray summaries "
                         "(default: %(default)s)")

    ap.add_argument("--api-key", type=str, default="",
                    help="API key (default: OPENAI_API_KEY)")
    ap.add_argument("--base-url", type=str, default="",
                    help="OpenAI-compatible base URL (default: OPENAI_BASE_URL)")
    ap.add_argument("--model", type=str, default=FLS_DEFAULT_MODEL,
                    help="model id (default: %(default)s)")
    ap.add_argument("--timeout", type=int, default=120, help="LLM request timeout (s)")
    ap.add_argument("--retries", type=int, default=3, help="LLM retry count")
    ap.add_argument("--max-desc-chars", type=int, default=10000)
    ap.add_argument("--max-diff-chars", type=int, default=18000)

    return ap.parse_args()


def main() -> None:
    args = parse_args()
    cache_path: Path = args.cache_file
    template_path: Path = args.template
    output_path: Path = args.output

    if not cache_path.exists():
        raise FileNotFoundError(f"cache file not found: {cache_path}")
    if not template_path.exists():
        raise FileNotFoundError(f"template not found: {template_path}")

    rows: List[Dict[str, Any]] = [
        r
        for r in load_cache_rows(cache_path)
        if isinstance(r, dict) and r.get("status") == STATUS_SUCCESS
    ]
    print(f"[RENDER] loaded {len(rows)} success rows from cache={cache_path}")

    render_verify_prompt(template_path, output_path, rows)
    print(f"[RENDER] wrote intent priors -> {output_path}")

    if args.skip_bug_patterns:
        print("[RENDER] skip bug-pattern filling (--skip-bug-patterns)")
        return

    api_key = resolve_api_key(args.api_key)
    base_url = resolve_base_url(args.base_url)
    if args.enable_llm and not api_key:
        raise RuntimeError(
            "LLM calls need OPENAI_API_KEY or --api-key;"
            "without --enable-llm, only the cache is used and missing entries are skipped."
        )
    if args.enable_llm and not base_url:
        raise RuntimeError("LLM calls need OPENAI_BASE_URL or --base-url.")

    fill_bug_patterns(
        target_path=output_path,
        overlap_dir=args.overlap_dir,
        perf_dir=args.perf_dir,
        main_cache_path=args.main_cache,
        asx_cache_path=args.asx_cache,
        enable_llm=args.enable_llm,
        api_key=api_key,
        base_url=base_url,
        model=args.model,
        timeout_s=args.timeout,
        retries=args.retries,
        max_desc_chars=args.max_desc_chars,
        max_diff_chars=args.max_diff_chars,
        asx_data_dir=args.asx_data_dir,
    )
    print(f"[RENDER] filled bug patterns -> {output_path}")


if __name__ == "__main__":
    main()
