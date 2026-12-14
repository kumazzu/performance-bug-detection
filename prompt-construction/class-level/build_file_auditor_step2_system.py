#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Build class-level file_auditor_step2_system.txt."""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

_file_level = Path(__file__).resolve().parent.parent / "file-level"
if str(_file_level) not in sys.path:
    sys.path.insert(0, str(_file_level))

from build_file_auditor_step1_system import (
    DEFAULT_MODEL,
    resolve_api_key,
    resolve_base_url,
    _cache_key,
    _load_cache,
    _norm_label,
    _postprocess_one_sentence,
    _save_cache,
    apply_insertions,
    build_repo_pattern_issues,
    clamp_text,
    filter_change_files,
    fetch_records_for_repo_pattern_set,
    load_json,
    load_overlap_samples,
    load_performance_issues_by_repo,
    make_openai_client,
    parse_sections,
    atomic_write,
    PERF_ISSUES_DIR,
)

ROOT = Path(__file__).resolve().parent
PROMPT_ROOT = ROOT.parent
OVERLAP_DIR = PROMPT_ROOT / "method-level" / "fse_taxonomy_iter03_overlap_samples"
TEMPLATE_PATH = ROOT / "file_auditor_step2_system.txt.base"
OUTPUT_PATH = ROOT / "file_auditor_step2_system.txt"
CACHE_PATH = PROMPT_ROOT / ".class_level_llm_cache.json"


def summarize_class_level_via_llm(
    *,
    client: Any,
    model: str,
    repo: str,
    bug_pattern: str,
    records: List[Dict[str, Any]],
    max_desc_chars: int,
    max_diff_chars: int,
    timeout_s: int,
    retries: int,
) -> str:
    """Summarize one repo and bug pattern into one class-level sentence."""
    parts: List[str] = []
    for i, r in enumerate(records):
        title = str(r.get("issue title") or "")
        desc = clamp_text(str(r.get("issue description") or ""), max_desc_chars)
        msg = str(r.get("commit message") or "")
        diff = clamp_text(str(r.get("code diff") or ""), max_diff_chars)
        cf = r.get("change file") or []
        if isinstance(cf, str):
            cf = [cf] if cf.strip() else []
        cf = filter_change_files(cf)
        cf_str = ", ".join(cf) if cf else "(none)"
        parts.append(
            f"[Sample {i+1}]\n"
            f"Issue Title: {title}\n"
            f"Issue Description: {desc}\n"
            f"Commit Message: {msg}\n"
            f"Code Diff: {diff}\n"
            f"Change Files (excl. test/build): {cf_str}"
        )
    combined = "\n\n---\n\n".join(parts)

    system = (
        "You are a senior Python performance engineer. Your task is to write a CLASS-LEVEL or FILE-LEVEL CHARACTERIZATION of **classes** (or **files**, when the code has no classes) that tend to contain a given performance bug pattern.\n\n"
        "You will receive performance-bug samples (same repo, same pattern): issue titles, descriptions, commit messages, code diffs, and change-file paths. "
        "Use them ONLY to infer what the buggy **classes** or **files** are like — i.e. **which classes** (or **which files** for function-only modules) are performance‑sensitive for this pattern — NOT how to fix the bug.\n\n"
        "Output EXACTLY ONE declarative English sentence that states:\n"
        "  • What **data or structures** those classes/files typically handle (e.g. DataFrames, ndarrays, sparse matrices, datetimes, images)\n"
        "  • What **operations or computations** they perform (e.g. indexing, dtype conversion, reduction, parsing, resampling, masking)\n"
        "  • What **domain or subsystem** they belong to (e.g. algorithms, indexing, IO, type dispatch, image rendering)\n\n"
        "The sentence must be a factual, generalizable description useful for triage: \"Which classes or files are at risk for this pattern?\"\n"
        "Example shape (classes): \"Classes that handle DataFrames and ExtensionArrays, perform groupby reductions and dtype dispatch, and belong to core algorithms or indexing subsystems.\"\n"
        "Example shape (function-only files): \"Files (function-only modules) that handle table/format parsing and IO, perform format conversion and validation, and belong to table or format support.\"\n\n"
        "STRICT RULES:\n"
        "• Output ONLY that one sentence. No bullets, no paragraphs, no extra text.\n"
        "• Do NOT output <think>, </think>, or similar tags.\n"
        "• Do NOT write as if replying to a user: no \"Thanks\", \"I see\", \"Do you want me to…\", \"Point me to…\", \"I'll scan…\", \"Let me know\", \"Options:\", \"Once you confirm\", etc.\n"
        "• Do NOT describe how to fix the bug or repair strategies. The diff/samples are for characterizing **which classes or files** are risky (what they handle, what they do), not for explaining fixes.\n"
        "• Do NOT list specific function names, file paths, or line numbers. Keep it general.\n"
    )
    user = (
        f"Repository: {repo}\nBug pattern: {bug_pattern}\n\n"
        f"Infer class-level or file-level characteristics (data, operations, domain) from the samples below. "
        f"Output exactly ONE declarative sentence. No questions, no options, no fix descriptions.\n\n"
        f"Samples:\n\n{combined}"
    )

    last_err = None
    backoff = 1.5
    for attempt in range(retries + 1):
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                temperature=0.0,
                max_tokens=8000,
                timeout=timeout_s,
            )
            text = (resp.choices[0].message.content or "").strip() if resp and resp.choices else ""
            return _postprocess_one_sentence(text)
        except Exception as e:
            last_err = e
            if attempt >= retries:
                break
            time.sleep(backoff)
            backoff = min(backoff * 1.8, 12.0)
    print(f"[WARN] LLM call failed: {last_err}", file=sys.stderr)
    return ""


def main() -> None:
    ap = argparse.ArgumentParser(description="Build the class-level file_auditor_step2_system.txt")
    ap.add_argument("--template", type=Path, default=TEMPLATE_PATH, help="template path")
    ap.add_argument("--output", type=Path, default=OUTPUT_PATH, help="output path")
    ap.add_argument("--overlap-dir", type=Path, default=OVERLAP_DIR, help="overlap JSON directory")
    ap.add_argument("--perf-dir", type=Path, default=PERF_ISSUES_DIR, help="performance-issue JSON directory")
    ap.add_argument("--dry-run", action="store_true", help="print only; do not write files")
    ap.add_argument("--api-key", type=str, default="", help="API key")
    ap.add_argument("--base-url", type=str, default="", help="OpenAI-compatible base URL (default: OPENAI_BASE_URL)")
    ap.add_argument("--model", type=str, default=DEFAULT_MODEL, help="model name")
    ap.add_argument("--timeout", type=int, default=240, help="request timeout in seconds")
    ap.add_argument("--retries", type=int, default=3, help="LLM retries")
    ap.add_argument("--max-desc-chars", type=int, default=10000, help="max characters per description")
    ap.add_argument("--max-diff-chars", type=int, default=18000, help="max characters per diff")
    ap.add_argument("--cache-file", type=Path, default=CACHE_PATH, help="LLM cache path")
    ap.add_argument("--no-llm", action="store_true", help="do not call the LLM; use a placeholder sentence")
    args = ap.parse_args()

    template_path = args.template
    output_path = args.output
    overlap_dir = args.overlap_dir
    perf_dir = args.perf_dir
    cache_path = args.cache_file

    if not template_path.exists():
        raise FileNotFoundError(f"template not found: {template_path}")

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

    print("[INFO] parsing template...", file=sys.stderr)
    raw = template_path.read_text(encoding="utf-8")
    lines = raw.splitlines(keepends=True)
    sections, norm_label_to_nums, _ = parse_sections(lines)
    n_headers = len(sections)
    n_unique = len(norm_label_to_nums)
    dup_nums: List[str] = []
    dup_label = ""
    for nlab, nums in norm_label_to_nums.items():
        if len(nums) > 1:
            dup_nums = sorted(nums, key=lambda x: int(x) if x.isdigit() else 0)
            dup_label = sections[nums[0]].label_text if nums and sections.get(nums[0]) else nlab
            break
    if dup_nums:
        print(
            f"[INFO] parsed {n_headers} entries; pattern {' and '.join(dup_nums)} is duplicated"
            f" ({dup_label}, case-insensitive) and merged into {n_unique} unique bug patterns.",
            file=sys.stderr,
        )
    else:
        print(f"[INFO] parsed {n_headers} bug-pattern sections ({n_unique} unique)", file=sys.stderr)

    print("[INFO] loading overlap samples...", file=sys.stderr)
    overlap = load_overlap_samples(overlap_dir)
    print(f"[INFO] {len(overlap)} overlap samples", file=sys.stderr)

    bp_repo_ids = build_repo_pattern_issues(overlap, norm_label_to_nums)
    print("[INFO] loading performance issues...", file=sys.stderr)
    perf_by_repo = load_performance_issues_by_repo(perf_dir)

    to_insert: Dict[str, List[str]] = {nlab: [] for nlab in norm_label_to_nums}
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

    for nlab in sorted(bp_repo_ids.keys(), key=_sort_key):
        repos = bp_repo_ids.get(nlab) or {}
        if not repos:
            continue
        for repo in sorted(repos.keys()):
            issue_ids = repos[repo]
            recs = fetch_records_for_repo_pattern_set(repo, issue_ids, perf_by_repo)
            if not recs:
                print(f"[WARN] no performance records: repo={repo} pattern={nlab} issue_ids={issue_ids[:5]}...", file=sys.stderr)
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
                print(f"[INFO] summarizing repo={repo} pattern={_display_label(nlab)[:40]}...", file=sys.stderr)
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
            to_insert[nlab].append(f"- {sent}")
    print(f"[INFO] LLM calls {llm_calls}, cache hits {cache_hits}", file=sys.stderr)

    new_lines = apply_insertions(lines, sections, to_insert)
    out_text = "".join(new_lines)

    if args.dry_run:
        print("[DRY-RUN] not writing files.", file=sys.stderr)
        print(out_text[:4000] + "\n... (truncated)" if len(out_text) > 4000 else out_text)
        return

    atomic_write(output_path, out_text)
    print(f"[OK] wrote {output_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
