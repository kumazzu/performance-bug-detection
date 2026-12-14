#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Build file_auditor_step1_system.txt."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

_KP_ROOT = Path(__file__).resolve().parent.parent
if str(_KP_ROOT) not in sys.path:
    sys.path.insert(0, str(_KP_ROOT))
from paths import DATASET_KP, resolve_api_key, resolve_base_url, resolve_issue_json

DEFAULT_MODEL = "DeepSeek-V4-Flash"


ROOT = Path(__file__).resolve().parent
PROMPT_ROOT = ROOT.parent
OVERLAP_DIR = PROMPT_ROOT / "method-level" / "fse_taxonomy_iter03_overlap_samples"
PERF_ISSUES_DIR = DATASET_KP
TEMPLATE_PATH = ROOT / "file_auditor_step1_system.txt.base"
OUTPUT_PATH = ROOT / "file_auditor_step1_system.txt"
CACHE_PATH = PROMPT_ROOT / ".file_level_llm_cache.json"

BUG_PATTERNS_ANCHOR_RE = re.compile(r"BUG PATTERNs to prioritize\s*\(\s*(\d+)\s*\)", re.I)
SECTION_HEADER_RE = re.compile(r"^(\d+)\)\s+(.*)\s*$")

REPO_TO_SOFTWARE: Dict[str, str] = {
    "pandas": "Pandas",
    "numpy": "NumPy",
    "scipy": "SciPy",
    "matplotlib": "Matplotlib",
    "scikit-learn": "Scikit-Learn",
}

TEST_BUILD_PATTERNS = (
    "test", "tests", "__tests__", "testing", "unittest", "pytest",
    "build", "dist", "setup.py", "tox", "conftest", ".github",
    "docs", "examples", "benchmark", "benchmarks", "ci/", ".ci",
)


def _norm(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s


def _one_line(s: str) -> str:
    s = (s or "").replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\s+", " ", s).strip()


def _norm_label(lbl: str) -> str:
    return _norm((lbl or "").strip())


def is_test_or_build_path(path: str) -> bool:
    """Return whether a change-file path is a test or build path."""
    p = (path or "").replace("\\", "/").lower()
    for part in TEST_BUILD_PATTERNS:
        if part in p:
            return True
    if "/test_" in p or "\\test_" in p or "_test.py" in p or "_test." in p:
        return True
    return False


def filter_change_files(files: List[str]) -> List[str]:
    out = []
    for f in (files or []):
        if not isinstance(f, str) or not f.strip():
            continue
        if is_test_or_build_path(f):
            continue
        out.append(f.strip())
    return out


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def clamp_text(s: str, max_chars: int) -> str:
    s = s or ""
    if max_chars <= 0 or len(s) <= max_chars:
        return s
    head = max_chars // 2
    tail = max_chars - head
    return s[:head] + "\n...[TRUNCATED]...\n" + s[-tail:]




@dataclass
class Section:
    header_line_idx: int
    start_idx: int
    end_idx: int
    header_text: str
    label_text: str
    num: str


def parse_sections(lines: List[str]) -> Tuple[Dict[str, Section], Dict[str, List[str]], int]:
    """Return sections, normalized label to section numbers, and the anchor count."""
    anchor_idx = None
    anchor_count = 17
    for i, ln in enumerate(lines):
        m = BUG_PATTERNS_ANCHOR_RE.search(ln)
        if m:
            anchor_idx = i
            try:
                anchor_count = int(m.group(1))
            except Exception:
                pass
            break
    if anchor_idx is None:
        raise RuntimeError("Anchor not found: 'BUG PATTERNs to prioritize (16)' or '(17)'")

    header_idxs: List[Tuple[int, str, str, str]] = []
    for i in range(anchor_idx + 1, len(lines)):
        m = SECTION_HEADER_RE.match(lines[i].rstrip("\n"))
        if m:
            full = lines[i].rstrip("\n")
            num_str = m.group(1).strip()
            label = m.group(2).strip()
            header_idxs.append((i, full, label, num_str))

    if len(header_idxs) < 10:
        raise RuntimeError(f"too few bug-pattern sections: {len(header_idxs)}")

    sections: Dict[str, Section] = {}
    norm_label_to_nums: Dict[str, List[str]] = {}
    for idx, (i, full, label, num_str) in enumerate(header_idxs):
        start = i
        end = header_idxs[idx + 1][0] if idx + 1 < len(header_idxs) else len(lines)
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
        if nlab not in norm_label_to_nums:
            norm_label_to_nums[nlab] = []
        norm_label_to_nums[nlab].append(num_str)
    return sections, norm_label_to_nums, anchor_count


def fuzzy_match_pattern(bp_key: str, norm_labels: List[str], threshold: float = 0.6) -> Optional[str]:
    """Fuzzy-match bp_key against norm_labels and return the matched label."""
    if not bp_key:
        return None
    if bp_key in norm_labels:
        return bp_key
    bp_words = set(bp_key.split())
    best_match, best_score = None, 0.0
    for sk in norm_labels:
        sw = set(sk.split())
        if not sw:
            continue
        inter = len(bp_words & sw)
        union = len(bp_words | sw)
        score = inter / union if union else 0
        if bp_key in sk or sk in bp_key:
            score = max(score, 0.8)
        if score > best_score:
            best_score, best_match = score, sk
    return best_match if best_score >= threshold else None




def load_overlap_samples(overlap_dir: Path) -> List[Dict[str, Any]]:
    """Load samples from fse_taxonomy_iter03_overlap_samples."""
    out: List[Dict[str, Any]] = []
    for p in sorted(overlap_dir.glob("*.json")):
        try:
            data = load_json(p)
        except Exception as e:
            print(f"[WARN] failed to load {p}: {e}", file=sys.stderr)
            continue
        items = data.get("samples") if isinstance(data, dict) else data
        if not isinstance(items, list):
            continue
        for s in items:
            if isinstance(s, dict) and s.get("repo name") and s.get("issue id") is not None and s.get("bug patterns"):
                out.append(s)
    return out


def build_repo_pattern_issues(
    overlap: List[Dict[str, Any]],
    norm_label_to_nums: Dict[str, List[str]],
) -> Dict[str, Dict[str, List[int]]]:
    """Map norm_label -> repo -> issue ids, keeping samples that match a template pattern."""
    norm_labels = list(norm_label_to_nums.keys())
    bp_to_repo_ids: Dict[str, Dict[str, List[int]]] = {}
    for s in overlap:
        repo = (s.get("repo name") or "").strip()
        bp = (s.get("bug patterns") or "").strip()
        iid = s.get("issue id")
        if not repo or not bp or iid is None:
            continue
        try:
            iid = int(iid)
        except Exception:
            continue
        if repo.lower() not in {k.lower() for k in REPO_TO_SOFTWARE}:
            continue
        nbp = _norm_label(bp)
        if nbp not in norm_labels:
            nbp = fuzzy_match_pattern(nbp, norm_labels) or ""
        if not nbp:
            continue
        if nbp not in bp_to_repo_ids:
            bp_to_repo_ids[nbp] = {}
        if repo not in bp_to_repo_ids[nbp]:
            bp_to_repo_ids[nbp][repo] = []
        if iid not in bp_to_repo_ids[nbp][repo]:
            bp_to_repo_ids[nbp][repo].append(iid)
    return bp_to_repo_ids


def load_performance_issues_by_repo(perf_dir: Path) -> Dict[str, List[Dict[str, Any]]]:
    """Map an overlap repo name to its performance-issue records."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    for repo, software in REPO_TO_SOFTWARE.items():
        path = resolve_issue_json(perf_dir, repo) or resolve_issue_json(perf_dir, software)
        if path is None:
            print(f"[WARN] issue JSON for {repo} not found under {perf_dir}", file=sys.stderr)
            continue
        try:
            data = load_json(path)
        except Exception as e:
            print(f"[WARN] failed to load {path}: {e}", file=sys.stderr)
            continue
        records = data if isinstance(data, list) else (data.get("samples") or data.get("data")) or []
        if not isinstance(records, list):
            continue
        out[repo] = [r for r in records if isinstance(r, dict)]
    return out


def _issue_id_match(rec: Dict[str, Any], issue_ids: Set[int]) -> bool:
    iid = rec.get("issue id")
    if iid is None:
        return False
    try:
        return int(iid) in issue_ids
    except Exception:
        pass
    return str(iid) in {str(x) for x in issue_ids}


def fetch_records_for_repo_pattern_set(
    repo: str,
    issue_ids: List[int],
    perf_by_repo: Dict[str, List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    ids_set = set(int(x) for x in issue_ids)
    recs = perf_by_repo.get(repo) or []
    return [r for r in recs if _issue_id_match(r, ids_set)]




def _load_cache(path: Path) -> Dict[str, str]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_cache(path: Path, data: Dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _cache_key(repo: str, bp_key: str) -> str:
    return _norm(f"{repo}||{bp_key}")


def _strip_think_blocks(text: str) -> str:
    """Drop <think> blocks from LLM output."""
    if not (text or "").strip():
        return ""
    t = text
    t = re.sub(r"(?si)<think>.*?</think>", "", t)
    t = re.sub(r"(?si)<think>.*$", "", t)
    return t.strip()


def _postprocess_one_sentence(text: str) -> str:
    """Drop think blocks and collapse whitespace. Do not truncate."""
    t = _strip_think_blocks(text or "")
    t = _one_line(t).strip()
    return t


def summarize_file_level_via_llm(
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
    """Summarize one repo and bug pattern into one file-level sentence."""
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
        "You are a senior Python performance engineer. Your task is to write a FILE-LEVEL CHARACTERIZATION of files that tend to contain a given performance bug pattern.\n\n"
        "You will receive performance-bug samples (same repo, same pattern): issue titles, descriptions, commit messages, code diffs, and change-file paths. "
        "Use them ONLY to infer what the buggy files are like — i.e. **which files** are performance‑sensitive for this pattern — NOT how to fix the bug.\n\n"
        "Output EXACTLY ONE declarative English sentence that states:\n"
        "  • What **data or structures** those files typically handle (e.g. DataFrames, ndarrays, sparse matrices, datetimes, images)\n"
        "  • What **operations or computations** they perform (e.g. indexing, dtype conversion, reduction, parsing, resampling, masking)\n"
        "  • What **domain or subsystem** they belong to (e.g. algorithms, indexing, IO, type dispatch, image rendering)\n\n"
        "The sentence must be a factual, generalizable description useful for triage: “Which files are at risk for this pattern?”\n"
        "Example shape: \"Files that handle DataFrames and ExtensionArrays, perform groupby reductions and dtype dispatch, and belong to core algorithms or indexing subsystems.\"\n\n"
        "STRICT RULES:\n"
        "• Output ONLY that one sentence. No bullets, no paragraphs, no extra text.\n"
        "• Do NOT output <think>, </think>, or similar tags.\n"
        "• Do NOT write as if replying to a user: no “Thanks”, “I see”, “Do you want me to…”, “Point me to…”, “I’ll scan…”, “Let me know”, “Options:”, “Once you confirm”, etc.\n"
        "• Do NOT describe how to fix the bug or repair strategies. The diff/samples are for characterizing **which files** are risky (what they handle, what they do), not for explaining fixes.\n"
        "• Do NOT list specific function names, file paths, or line numbers. Keep it general.\n"
    )
    user = (
        f"Repository: {repo}\nBug pattern: {bug_pattern}\n\n"
        f"Infer file-level characteristics (data, operations, domain) from the samples below. "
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


def make_openai_client(api_key: str, base_url: str, timeout_s: int):
    try:
        from openai import OpenAI
    except Exception as e:
        raise RuntimeError("Install openai: pip install -U openai") from e
    return OpenAI(api_key=api_key, base_url=base_url.rstrip("/"), timeout=timeout_s)




def atomic_write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def apply_insertions(
    lines: List[str],
    sections: Dict[str, Section],
    to_insert: Dict[str, List[str]],
) -> List[str]:
    """Insert lines after each section header. Sections with the same normalized label get the same lines."""
    line_arr = lines[:]
    section_list = sorted(sections.items(), key=lambda kv: kv[1].start_idx, reverse=True)
    for _num, sec in section_list:
        nlab = _norm_label(sec.label_text)
        entries = to_insert.get(nlab) or []
        if not entries:
            continue
        insert_at = sec.start_idx + 1
        chunk: List[str] = []
        for e in entries:
            line = e if e.endswith("\n") else e + "\n"
            chunk.append(line)
        line_arr[insert_at:insert_at] = chunk
    return line_arr


def main() -> None:
    ap = argparse.ArgumentParser(description="Build file_auditor_step1_system.txt")
    ap.add_argument("--template", type=Path, default=TEMPLATE_PATH, help="template path")
    ap.add_argument("--output", type=Path, default=OUTPUT_PATH, help="output path")
    ap.add_argument("--overlap-dir", type=Path, default=OVERLAP_DIR, help="overlap JSON directory")
    ap.add_argument("--perf-dir", type=Path, default=PERF_ISSUES_DIR, help="performance-issue JSON directory")
    ap.add_argument("--dry-run", action="store_true", help="print only; do not write files")
    ap.add_argument("--api-key", type=str, default="", help="API key (default: OPENAI_API_KEY)")
    ap.add_argument("--base-url", type=str, default="", help="OpenAI-compatible base URL (default: OPENAI_BASE_URL)")
    ap.add_argument("--model", type=str, default=DEFAULT_MODEL, help="model name")
    ap.add_argument("--timeout", type=int, default=120, help="request timeout in seconds")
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
    sections, norm_label_to_nums, anchor_count = parse_sections(lines)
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
                sent = summarize_file_level_via_llm(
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
        print("[DRY-RUN] not writing files.")
        print(out_text[:4000] + "\n... (truncated)" if len(out_text) > 4000 else out_text)
        return

    atomic_write(output_path, out_text)
    print(f"[OK] wrote {output_path}")


if __name__ == "__main__":
    main()
