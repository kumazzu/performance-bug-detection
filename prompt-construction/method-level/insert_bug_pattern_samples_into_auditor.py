#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Insert bug-pattern examples into prompt-construction/method-level/auditor_system.txt.

This version:
- For each sample with non-empty "bug pattern", call LLM (gpt-5.1) to summarize the
  performance defect root cause in EXACTLY ONE detailed sentence.
- Use that ONE sentence as "Root Cause" in the inserted line.
- Keep optional "New PR comments" extracted from added '#' lines in the fix PR diff (if any).
- Each inserted sample is ONE LINE:
    - Symptom and Root Cause are on the SAME line.

Run from prompt-construction/method-level.

Example:
  python insert_bug_pattern_samples_into_auditor.py --model gpt-5.1
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_KP_ROOT = Path(__file__).resolve().parent.parent
if str(_KP_ROOT) not in sys.path:
    sys.path.insert(0, str(_KP_ROOT))
from paths import (
    DATASET_KP,
    DEFAULT_REPOS_ROOT,
    is_slow_execution_record,
    iter_issue_json_files,
    resolve_api_key,
    resolve_base_url,
)

DEFAULT_MODEL = "DeepSeek-V4-Flash"


DEFAULT_PROMPT_DIR = Path(__file__).resolve().parent
DEFAULT_PROMPT_FILE = DEFAULT_PROMPT_DIR / "auditor_system.txt"

DEFAULT_JSON_DIR = DATASET_KP


def _norm(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s


def _one_line(s: str) -> str:
    s = (s or "").replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _timestamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def backup_file(path: Path) -> Path:
    bak = path.with_suffix(path.suffix + f".bak.{_timestamp()}")
    shutil.copy2(path, bak)
    return bak


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def iter_samples(obj: Any) -> List[Dict[str, Any]]:
    if isinstance(obj, list):
        return [x for x in obj if isinstance(x, dict)]
    if isinstance(obj, dict):
        for key in ("data", "samples", "records", "items"):
            v = obj.get(key)
            if isinstance(v, list):
                return [x for x in v if isinstance(x, dict)]
    raise TypeError("Unsupported JSON structure: expected list[dict] or dict containing list[dict].")


def clamp_text(s: str, max_chars: int) -> str:
    """
    Keep text within max_chars by keeping head+tail. Useful for huge diffs/descriptions.
    """
    s = s or ""
    if max_chars <= 0:
        return s
    if len(s) <= max_chars:
        return s
    head = max_chars // 2
    tail = max_chars - head
    return s[:head] + "\n...[TRUNCATED]...\n" + s[-tail:]


SOFTWARE_TO_REPO_DIR = {
    "pandas": "pandas",
    "numpy": "numpy",
    "scipy": "scipy",
    "matplotlib": "matplotlib",
    "astropy": "astropy",
    "sympy": "sympy",
    "xarray": "xarray",
    "scikit-learn": "scikit-learn",
    "scikit learn": "scikit-learn",
    "scikitlearn": "scikit-learn",
    "sklearn": "scikit-learn",
}


def guess_repo_dir(software_name: str) -> Optional[str]:
    key = _norm(software_name)
    key = key.replace("_", "-")
    if key in SOFTWARE_TO_REPO_DIR:
        return SOFTWARE_TO_REPO_DIR[key]
    key2 = re.sub(r"[^a-z0-9\-]+", "-", key)
    key2 = re.sub(r"-+", "-", key2).strip("-")
    if key2 in SOFTWARE_TO_REPO_DIR:
        return SOFTWARE_TO_REPO_DIR[key2]
    return key2 if key2 else None


@dataclass
class Section:
    header_line_idx: int
    start_idx: int
    end_idx: int
    header_text: str
    label_text: str


SECTION_HEADER_RE = re.compile(r"^(\d+)\)\s+(.*)\s*$")
BUG_PATTERNS_ANCHOR = "BUG PATTERNs to prioritize (17)"


def parse_sections(lines: List[str]) -> Dict[str, Section]:
    anchor_idx = None
    for i, ln in enumerate(lines):
        stripped = ln.strip()
        if stripped == BUG_PATTERNS_ANCHOR:
            anchor_idx = i
            break
        if _norm(stripped) == _norm(BUG_PATTERNS_ANCHOR):
            anchor_idx = i
            break
    
    if anchor_idx is None:
        raise RuntimeError(f"Cannot find anchor line: {BUG_PATTERNS_ANCHOR!r} in prompt file.")

    header_idxs: List[Tuple[int, str, str]] = []
    for i in range(anchor_idx + 1, len(lines)):
        m = SECTION_HEADER_RE.match(lines[i].rstrip("\n"))
        if m:
            full = lines[i].rstrip("\n")
            label = m.group(2).strip()
            header_idxs.append((i, full, label))

    if len(header_idxs) < 10:
        raise RuntimeError(
            f"Found too few bug pattern section headers ({len(header_idxs)}). "
            "Check the prompt file formatting."
        )

    sections: Dict[str, Section] = {}
    for idx, (i, full, label) in enumerate(header_idxs):
        start = i
        end = header_idxs[idx + 1][0] if idx + 1 < len(header_idxs) else len(lines)
        sec = Section(
            header_line_idx=i,
            start_idx=start,
            end_idx=end,
            header_text=full,
            label_text=label,
        )
        sections[_norm(label)] = sec

    return sections


def extract_existing_symptoms(lines: List[str], sec: Section) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for i in range(sec.start_idx, sec.end_idx):
        ln = lines[i].rstrip("\n")
        if ln.startswith("- Symptom:"):
            rest = ln[len("- Symptom:") :].strip()
            if "Root Cause:" in rest:
                sym_part = rest.split("Root Cause:", 1)[0].strip()
            else:
                sym_part = rest.split("|", 1)[0].strip()
            out[_norm(sym_part)] = sym_part
    return out


def extract_examples_from_base_file(base_file: Path, sections: Dict[str, Section]) -> Dict[str, List[str]]:
    """
    Extract example Root Cause sentences from auditor_system.txt.base for each bug pattern.
    Returns a dict mapping normalized bug pattern key to list of example root cause sentences.
    
    Note: We need to re-parse the base file to get correct section boundaries,
    since the sections dict contains indices from auditor_system.txt, not the base file.
    """
    if not base_file.exists():
        return {}
    
    lines = base_file.read_text(encoding="utf-8").splitlines(keepends=True)
    
    base_sections = parse_sections(lines)
    
    examples: Dict[str, List[str]] = {}
    
    for bp_key, sec in sections.items():
        examples[bp_key] = []
        root_causes: List[str] = []
        
        base_sec = base_sections.get(bp_key)
        if not base_sec:
            continue
        
        for i in range(base_sec.start_idx, base_sec.end_idx):
            if i >= len(lines):
                break
            ln = lines[i].rstrip("\n")
            if ln.startswith("- Symptom:"):
                if "Root Cause:" in ln:
                    parts = ln.split("Root Cause:", 1)
                    if len(parts) == 2:
                        root_cause = parts[1].strip()
                        if " | New PR comments:" in root_cause:
                            root_cause = root_cause.split(" | New PR comments:")[0].strip()
                        if root_cause:
                            root_causes.append(root_cause)
        
        if root_causes:
            half_count = (len(root_causes) + 1) // 2
            examples[bp_key] = root_causes[:half_count]
    
    return examples


def fuzzy_match_pattern(bp_key: str, sections: Dict[str, Section], threshold: float = 0.7) -> Optional[str]:
    """
    Try to find a similar pattern in sections using simple string similarity.
    Returns the matched section key if found, None otherwise.
    """
    if not bp_key:
        return None
    
    if bp_key in sections:
        return bp_key
    
    bp_words = set(bp_key.split())
    best_match = None
    best_score = 0.0
    
    for sec_key in sections.keys():
        sec_words = set(sec_key.split())
        if not sec_words:
            continue
        
        intersection = len(bp_words & sec_words)
        union = len(bp_words | sec_words)
        if union == 0:
            continue
        
        score = intersection / union
        
        if bp_key in sec_key or sec_key in bp_key:
            score = max(score, 0.8)
        
        if score > best_score:
            best_score = score
            best_match = sec_key
    
    if best_score >= threshold:
        return best_match
    
    return None


def run_git_show(repo_dir: Path, commit_hash: str) -> Optional[str]:
    commit_hash = (commit_hash or "").strip()
    if not commit_hash:
        return None
    if not repo_dir.exists():
        return None

    cmd = ["git", "show", commit_hash, "--no-color", "--unified=0"]
    try:
        p = subprocess.run(
            cmd,
            cwd=str(repo_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
    except Exception:
        return None

    if p.returncode != 0:
        return None
    return p.stdout


def extract_added_hash_comments_from_diff(diff_text: str, max_comments: int = 8) -> List[str]:
    """
    Extract comment lines that are newly added and start with '#'
    in the added lines of unified diff.

    We treat lines like:
      +    # comment...
    as comments, but ignore diff headers like "+++ b/file", "--- a/file", "@@" etc.
    Also ignore shebang '#!'.
    """
    if not diff_text:
        return []

    comments: List[str] = []
    seen = set()

    for raw in diff_text.splitlines():
        if not raw:
            continue
        if raw.startswith("+++ ") or raw.startswith("--- "):
            continue
        if raw.startswith("@@"):
            continue

        if not raw.startswith("+"):
            continue
        if raw.startswith("+++") or raw.startswith("++++"):
            continue

        line = raw[1:]
        if not re.match(r"^\s*#", line):
            continue

        stripped = line.strip()
        if stripped.startswith("#!"):
            continue

        cleaned = re.sub(r"\s+$", "", stripped)
        if cleaned in ("#", "# noqa", "# noqa:"):
            continue

        key = _norm(cleaned)
        if key in seen:
            continue
        seen.add(key)
        comments.append(cleaned)

        if len(comments) >= max_comments:
            break

    return comments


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


def _make_cache_key(s: Dict[str, Any]) -> str:
    software = _one_line(str(s.get("software name", "") or ""))
    issue_id = str(s.get("issue id", "") or "")
    issue_title = _one_line(str(s.get("issue title", "") or ""))
    related = _one_line(str(s.get("related commit hash", "") or ""))
    bp = _one_line(str(s.get("bug pattern", "") or ""))
    return _norm(f"{software}||{issue_id}||{issue_title}||{related}||{bp}")


def _postprocess_one_sentence(text: str, max_chars: int = 2000) -> str:
    """
    Process the LLM output to ensure it's one line.
    Keep the entire sentence without premature truncation.
    Only truncate if it exceeds max_chars at the very end.
    """
    t = _one_line(text)
    if not t:
        return ""

    t = t.strip()
    
    if len(t) > max_chars:
        truncated = t[:max_chars]
        last_space = truncated.rfind(' ')
        if last_space > max_chars * 0.8:
            t = truncated[:last_space].rstrip() + " ...[TRUNC]"
        else:
            t = truncated.rstrip() + " ...[TRUNC]"
    
    return t


def summarize_root_cause_via_llm(
    *,
    client: Any,
    model: str,
    sample: Dict[str, Any],
    max_desc_chars: int,
    max_diff_chars: int,
    timeout_s: int,
    retries: int,
    examples: List[str] = None,
) -> str:
    """
    Returns ONE detailed sentence (English), describing the core performance root cause mechanism.
    The sentence should be generalizable and specify which public APIs, patterns, or inefficient algorithms cause the defect.
    """
    software_name = str(sample.get("software name", "") or "")
    issue_title = str(sample.get("issue title", "") or "")
    issue_description = str(sample.get("issue description", "") or "")
    commit_message = str(sample.get("commit message", "") or "")
    code_diff = str(sample.get("code diff", "") or "")
    bug_pattern = str(sample.get("bug pattern", "") or "")

    issue_description = clamp_text(issue_description, max_desc_chars)
    code_diff = clamp_text(code_diff, max_diff_chars)

    examples_text = ""
    if examples:
        examples_text = "\n\nExample Root Cause sentences from similar issues:\n"
        for i, ex in enumerate(examples, 1):
            examples_text += f"{i}. {ex}\n"

    system = (
        "You are a senior Python software performance engineer. "
        "Given a performance issue report and the fixing code diff, write a DETAILED ROOT CAUSE mechanism.\n"
        "Strict rules:\n"
        "- Output EXACTLY ONE detailed English sentence (can be longer for clarity).\n"
        "- The sentence must be GENERALIZABLE and specify:\n"
        "  * Which public APIs, methods, or patterns cause the performance defect\n"
        "  * What inefficient algorithms or mechanisms are involved (e.g., redundant passes, slow fallback paths, per-element Python loops, missing caches, unnecessary conversions)\n"
        "  * The root cause mechanism in a way that applies to similar scenarios\n"
        "- Focus on the mechanism causing slowdown, not specific implementation details.\n"
        "- Do NOT mention specific function names, line numbers, or file paths.\n"
        "- Do NOT output bullets, quotes, or extra text.\n"
        "- Make it detailed enough to help identify similar issues, but keep it as ONE sentence.\n"
    )

    user = (
        f"Software: {software_name}\n"
        f"Issue Title: {issue_title}\n"
        f"Issue Description: {issue_description}\n"
        f"Commit Message: {commit_message}\n"
        f"Code Diff: {code_diff}\n"
        f"Bug Pattern: {bug_pattern}"
        f"{examples_text}"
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
                max_tokens=2000,
                timeout=timeout_s,
            )
            text = resp.choices[0].message.content if resp and resp.choices else ""
            out = _postprocess_one_sentence(text)
            return out
        except Exception as e:
            last_err = e
            if attempt >= retries:
                break
            time.sleep(backoff)
            backoff = min(backoff * 1.8, 12.0)

    print(f"[WARN] LLM failed after retries: {last_err}", file=sys.stderr)
    return ""


def make_openai_client(api_key: str, base_url: str, timeout_s: int):
    try:
        from openai import OpenAI  # type: ignore
    except Exception as e:
        raise RuntimeError(
            "Missing dependency: openai. Install with:\n"
            "  pip install -U openai\n"
            f"Import error: {e}"
        )
    return OpenAI(api_key=api_key, base_url=base_url, timeout=timeout_s)


def build_entry_one_line(
    issue_title: str,
    root_cause_one_sentence: str,
    new_comments: List[str],
    max_root_chars: int = 3000,
) -> str:
    """
    ONE LINE ONLY:
    - Symptom: <issue title> Root Cause: <one-sentence root cause> [ | New PR comments: ... ]
    """
    title = _one_line(issue_title)
    root = _one_line(root_cause_one_sentence)

    if title and not title.rstrip().endswith("."):
        title = title.rstrip() + "."
    
    if root and not root.rstrip().endswith("."):
        root = root.rstrip() + "."

    if new_comments:
        joined = " ; ".join(_one_line(c) for c in new_comments)
        if root:
            root = f"{root} | New PR comments: {joined}"
        else:
            root = f"New PR comments: {joined}"

    if len(root) > max_root_chars:
        truncated = root[:max_root_chars]
        last_space = truncated.rfind(' ')
        if last_space > max_root_chars * 0.9:
            root = truncated[:last_space].rstrip() + " ...[TRUNC]"
        else:
            root = truncated.rstrip() + " ...[TRUNC]"

    if not title:
        title = "(missing issue title)"
    if not root:
        root = "(missing LLM root cause)"

    return f"- Symptom: {title} Root Cause: {root}\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompt-file", type=Path, default=DEFAULT_PROMPT_FILE, help="Path to auditor_system.txt")
    ap.add_argument("--json-dir", type=Path, default=DEFAULT_JSON_DIR, help="Dir of <repo>.json or performance_issues_from_*.json")
    ap.add_argument("--repos-root", type=Path, default=DEFAULT_REPOS_ROOT, help="Root of local library checkouts")
    ap.add_argument("--dry-run", action="store_true", help="Don't write prompt file; only print stats")
    ap.add_argument("--max-comments", type=int, default=8, help="Max extracted '#' comment lines per sample")
    ap.add_argument("--max-per-pattern", type=int, default=0, help="Limit insertions per bug pattern (0 = no limit)")
    ap.add_argument("--only-repo", type=str, default="", help="Only process a repo (e.g., pandas/scipy), empty=all")
    ap.add_argument(
        "--software",
        type=str,
        nargs="+",
        default=[
            "astropy",
            "matplotlib",
            "numpy",
            "pandas",
            "scikit learn",
            "scipy",
            "sympy",
            "xarray",
        ],
        help=(
            "Only process specified software(s). "
            "Default excludes seaborn. Pass explicit values to override."
        ),
    )

    ap.add_argument("--api-key", type=str, default="", help="API key (default: OPENAI_API_KEY)")
    ap.add_argument("--base-url", type=str, default="", help="OpenAI-compatible base URL (default: OPENAI_BASE_URL)")
    ap.add_argument("--model", type=str, default=DEFAULT_MODEL, help="Model name, e.g. DeepSeek-V4-Flash")
    ap.add_argument("--timeout", type=int, default=120, help="Request timeout (seconds)")
    ap.add_argument("--retries", type=int, default=3, help="Retries for LLM call")

    ap.add_argument("--max-desc-chars", type=int, default=12000, help="Max chars for issue description sent to LLM")
    ap.add_argument("--max-diff-chars", type=int, default=24000, help="Max chars for code diff sent to LLM")

    ap.add_argument(
        "--cache-file",
        type=Path,
        default=DEFAULT_PROMPT_DIR.parent / ".llm_rootcause_cache.json",
        help="Cache file for LLM root causes",
    )

    args = ap.parse_args()

    prompt_file: Path = args.prompt_file
    json_dir: Path = args.json_dir
    repos_root: Path = args.repos_root

    if prompt_file.name.endswith(".base"):
        raise FileNotFoundError(f"refusing to modify template: {prompt_file}")
    if not prompt_file.exists():
        template = prompt_file.parent / "auditor_system.txt.base"
        if template.exists() and prompt_file.name == "auditor_system.txt":
            shutil.copyfile(template, prompt_file)
            print(f"[INFO] seeded {prompt_file.name} from {template.name}", file=sys.stderr)
        else:
            raise FileNotFoundError(f"prompt file not found: {prompt_file}")
    if not json_dir.exists():
        raise FileNotFoundError(f"json dir not found: {json_dir}")
    if not repos_root.exists():
        print(f"[WARN] repos root not found: {repos_root} (will fall back to sample['code diff'] for comments)", file=sys.stderr)

    api_key = resolve_api_key(args.api_key)
    base_url = resolve_base_url(args.base_url)
    if not api_key:
        raise RuntimeError("Set OPENAI_API_KEY or pass --api-key.")
    if not base_url:
        raise RuntimeError("Set OPENAI_BASE_URL or pass --base-url.")

    client = make_openai_client(api_key=api_key, base_url=base_url, timeout_s=args.timeout)

    cache_path: Path = args.cache_file
    cache: Dict[str, str] = _load_cache(cache_path)

    print("[INFO] Loading prompt file and parsing sections...", file=sys.stderr)
    lines = prompt_file.read_text(encoding="utf-8").splitlines(keepends=True)
    sections = parse_sections(lines)
    print(f"[INFO] Found {len(sections)} bug pattern sections", file=sys.stderr)
    
    base_file = prompt_file.parent / "auditor_system.txt.base"
    examples_by_pattern = extract_examples_from_base_file(base_file, sections)
    total_examples = sum(len(exs) for exs in examples_by_pattern.values())
    print(f"[INFO] Loaded {total_examples} example root causes from base file", file=sys.stderr)

    json_files = list(iter_issue_json_files(json_dir))
    if not json_files:
        print("[WARN] no json files matched", file=sys.stderr)
        return

    print(f"[INFO] Found {len(json_files)} JSON file(s) to process", file=sys.stderr)
    print(f"[INFO] Loaded {len(cache)} cached root causes", file=sys.stderr)

    inserted_counts: Dict[str, int] = {k: 0 for k in sections.keys()}
    skipped_unknown = 0
    skipped_dup = 0
    skipped_empty_bp = 0
    skipped_wrong_classification = 0
    skipped_repo_filter = 0
    skipped_max_limit = 0
    skipped_software_filter = 0
    llm_calls = 0
    llm_cache_hits = 0
    total_samples_processed = 0
    fuzzy_matches = 0
    
    software_filter = [_norm(sw) for sw in args.software] if args.software else []

    to_insert_lines: Dict[str, List[str]] = {k: [] for k in sections.keys()}

    seen_titles_per_section: Dict[str, set] = {}
    for bp_key, sec in sections.items():
        seen_titles_per_section[bp_key] = set(extract_existing_symptoms(lines, sec).keys())

    for file_idx, jf in enumerate(json_files, 1):
        print(f"\n[INFO] Processing JSON file {file_idx}/{len(json_files)}: {jf.name}", file=sys.stderr)
        obj = load_json(jf)
        samples = iter_samples(obj)
        print(f"[INFO] Found {len(samples)} sample(s) in this file", file=sys.stderr)

        for sample_idx, s in enumerate(samples, 1):
            total_samples_processed += 1
            if sample_idx % 10 == 0 or sample_idx == 1 or sample_idx == len(samples):
                print(f"  [INFO] Processing sample {sample_idx}/{len(samples)} (total processed: {total_samples_processed})", file=sys.stderr)
            
            if not is_slow_execution_record(s):
                skipped_wrong_classification += 1
                continue

            bp = (s.get("bug pattern") or "").strip()
            if not bp:
                skipped_empty_bp += 1
                print(f"  [WARN] Sample {sample_idx}: slow-execution sample missing bug pattern, skipping", file=sys.stderr)
                continue

            bp_key = _norm(bp)
            original_bp_key = bp_key
            
            if bp_key not in sections:
                fuzzy_match = fuzzy_match_pattern(bp_key, sections, threshold=0.6)
                if fuzzy_match:
                    print(f"  [INFO] Sample {sample_idx}: fuzzy matched '{bp}' -> '{sections[fuzzy_match].label_text}'", file=sys.stderr)
                    bp_key = fuzzy_match
                    fuzzy_matches += 1
                else:
                    skipped_unknown += 1
                    print(f"  [WARN] Sample {sample_idx}: unknown bug pattern '{bp}' (normalized: '{bp_key}')", file=sys.stderr)
                    available = list(sections.keys())[:3]
                    print(f"         Available patterns (first 3): {[sections[k].label_text for k in available]}", file=sys.stderr)
                    continue

            software_name = str(s.get("software name", "") or "")
            
            if software_filter:
                software_norm = _norm(software_name)
                if software_norm not in software_filter:
                    skipped_software_filter += 1
                    print(f"  [SKIP] Sample {sample_idx}: software '{software_name}' not in filter list, skipping", file=sys.stderr)
                    continue
            
            repo_dirname = guess_repo_dir(software_name)
            if args.only_repo:
                if not repo_dirname or _norm(repo_dirname) != _norm(args.only_repo):
                    skipped_repo_filter += 1
                    print(f"  [SKIP] Sample {sample_idx}: repo filter mismatch (got: {repo_dirname}, expected: {args.only_repo})", file=sys.stderr)
                    continue

            issue_title = str(s.get("issue title", "") or "")
            related_hash = str(s.get("related commit hash", "") or "")
            code_diff_field = str(s.get("code diff", "") or "")

            title_key = _norm(_one_line(issue_title))

            if title_key in seen_titles_per_section[bp_key]:
                skipped_dup += 1
                print(
                    f"  [SKIP] Sample {sample_idx}: duplicate title '{issue_title}', skipping",
                    file=sys.stderr,
                )
                continue

            if args.max_per_pattern and args.max_per_pattern > 0:
                if inserted_counts[bp_key] >= args.max_per_pattern:
                    skipped_max_limit += 1
                    print(f"  [SKIP] Sample {sample_idx}: reached max limit ({args.max_per_pattern}) for pattern '{bp}'", file=sys.stderr)
                    continue

            diff_text = None
            new_comments: List[str] = []
            if repo_dirname:
                repo_path = repos_root / repo_dirname
                diff_text = run_git_show(repo_path, related_hash)

            if diff_text:
                new_comments = extract_added_hash_comments_from_diff(diff_text, max_comments=args.max_comments)
            else:
                new_comments = extract_added_hash_comments_from_diff(code_diff_field, max_comments=args.max_comments)

            ckey = _make_cache_key(s)
            root_cause = cache.get(ckey, "").strip()
            if root_cause:
                llm_cache_hits += 1
            else:
                llm_calls += 1
                issue_title_short = (_one_line(issue_title) or "(no title)")[:60]
                print(f"\n  [INFO] Calling LLM ({llm_calls} call(s) so far) for: {issue_title_short}...", file=sys.stderr, end="")
                sys.stderr.flush()
                pattern_examples = examples_by_pattern.get(bp_key, [])
                root_cause = summarize_root_cause_via_llm(
                    client=client,
                    model=args.model,
                    sample=s,
                    max_desc_chars=args.max_desc_chars,
                    max_diff_chars=args.max_diff_chars,
                    timeout_s=args.timeout,
                    retries=args.retries,
                    examples=pattern_examples,
                ).strip()
                print(" done", file=sys.stderr)

                if not root_cause:
                    fallback = _one_line(str(s.get("commit message", "") or ""))
                    root_cause = fallback if fallback else "(missing root cause)"

                cache[ckey] = root_cause
                _save_cache(cache_path, cache)

            entry_line = build_entry_one_line(issue_title, root_cause, new_comments)
            to_insert_lines[bp_key].append(entry_line)
            inserted_counts[bp_key] += 1
            seen_titles_per_section[bp_key].add(title_key)
        
        print(f"  [INFO] File {file_idx}/{len(json_files)} done: {sum(inserted_counts.values())} entries inserted so far, "
              f"{llm_calls} LLM calls, {llm_cache_hits} cache hits", file=sys.stderr)

    print(f"\n[INFO] Applying insertions to prompt file...", file=sys.stderr)
    section_items = sorted(sections.items(), key=lambda kv: kv[1].start_idx, reverse=True)

    total_inserted = 0
    sections_with_insertions = sum(1 for bp_key, _ in section_items if to_insert_lines.get(bp_key))
    sections_inserted = 0
    for bp_key, sec in section_items:
        entries = to_insert_lines.get(bp_key) or []
        if not entries:
            continue

        last_nonempty = None
        for i in range(sec.end_idx - 1, sec.start_idx - 1, -1):
            if lines[i].strip():
                last_nonempty = i
                break
        insert_at = (last_nonempty + 1) if last_nonempty is not None else sec.end_idx

        insert_chunk: List[str] = []
        if insert_at > 0 and lines[insert_at - 1].strip():
            insert_chunk.append("\n")

        insert_chunk.extend(entries)
        lines[insert_at:insert_at] = insert_chunk
        total_inserted += len(entries)
        sections_inserted += 1
        print(f"  [INFO] Inserted {len(entries)} entry/entries into section '{sec.label_text}' "
              f"({sections_inserted}/{sections_with_insertions} sections done)", file=sys.stderr)

    print("========== SUMMARY ==========")
    print(f"Prompt file: {prompt_file}")
    print(f"JSON dir:    {json_dir}")
    print(f"Repos root:  {repos_root}")
    print(f"Total samples processed: {total_samples_processed}")
    print(f"Inserted:    {total_inserted}")
    print(f"\nSkip reasons:")
    print(f"  Missing bug pattern: {skipped_empty_bp}")
    print(f"  Wrong classification (not 'slow execution time'): {skipped_wrong_classification}")
    print(f"  Software filter mismatch: {skipped_software_filter}")
    print(f"  Unknown pattern label: {skipped_unknown}")
    print(f"  Duplicate symptom title: {skipped_dup}")
    print(f"  Repo filter mismatch: {skipped_repo_filter}")
    print(f"  Max per pattern limit: {skipped_max_limit}")
    print(f"\nProcessing stats:")
    print(f"  Fuzzy matches: {fuzzy_matches}")
    print(f"  LLM calls:   {llm_calls}")
    print(f"  Cache hits:  {llm_cache_hits}")
    print(f"  Cache file:  {cache_path}")

    new_text = "".join(lines)
    if args.dry_run:
        print("[DRY-RUN] Not writing file.")
        return

    bak = backup_file(prompt_file)
    atomic_write_text(prompt_file, new_text)
    print(f"[OK] Wrote updated prompt. Backup: {bak.name}")


if __name__ == "__main__":
    main()
