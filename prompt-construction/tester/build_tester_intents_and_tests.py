#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Build tester intents and gen-tests for overlapping slow-execution-time samples.

This script:
- Loads overlap gen-test samples (repo + issue id) from method-level outputs.
- Loads issue JSON from dataset/knowledge-preparation/ (or --perf-dir / --extra-perf-dir).
  Records without a human-classification field are kept; otherwise only
  "slow execution time" is kept. Astropy / SymPy / Xarray can still be read
  from --extra-perf-dir and merged into the sample list.
- Loads buggy methods from labels/<repo>.json and, when available,
  call-chain context from local-inputs/artifacts/<repo>/<issue>/r*/callers_h*.json.
- Calls an LLM (gpt-5.1) to generate pytest-benchmark pedantic tests that directly
  trigger the performance bug, with small input scales (<= ~30s per pytest run).
- Runs those tests inside docker images:
    perfbug/<software>-<issue>-src:pyXX
  comparing {software}-post vs {software}-pre environments via pytest-benchmark
  --benchmark-save / --benchmark-compare (similar to run_swe_agent_baseline_compare.py).
- For successful samples (clear performance regression detected), calls LLM to
  summarize only: "Buggy method feature: ... | Test idea: ...". The intent
  (route_split / hot_data_path / other) is taken from pre-defined labels in
  prompt-construction/buggy-method-types (buggy_method_type_from_*.json), not from the LLM.
- Samples whose (repo, issue id) already appear in .tester_intents_cache.jsonl are
  skipped (no LLM, no docker) unless --ignore-cache is passed.
- Cache writes upsert by (repo, issue id) (dedupe before each rewrite). Before any sample
  runs, the full JSONL is scanned and deduped; after all lanes finish, the full cache is
  scanned and deduped again and verified unique (no duplicate repo/issue keys), then
  tester_system.txt is written.
- Finally, reads tester_system.txt.base and writes tester_system.txt with one
  summary line per sample inserted under:
    1) Route split intent:
    2) Hot data-path intent:
    3) Other intents:
  replacing the single placeholder "-" line under each section.

NOTE:
- This script is intentionally self-contained: it does NOT import internal
  helper modules from outside this directory; instead it
  reimplements only what is necessary (JSON helpers, normalization, etc.).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

_KP_ROOT = Path(__file__).resolve().parent.parent
if str(_KP_ROOT) not in sys.path:
    sys.path.insert(0, str(_KP_ROOT))
from paths import (
    DATASET_KP,
    DEFAULT_ARTIFACTS_ROOT,
    DEFAULT_LABELS_DIR,
    DEFAULT_REPOS_ROOT,
    DEFAULT_TYPE_STATS_DIR,
    is_slow_execution_record,
    resolve_api_key,
    resolve_base_url,
    resolve_issue_json,
)



DEFAULT_MODEL = "DeepSeek-V4-Flash"



ROOT = Path(__file__).resolve().parent
PROMPT_ROOT = ROOT

DEFAULT_TEMPLATE_PATH = ROOT / "tester_system.txt.base"
DEFAULT_OUTPUT_PATH = ROOT / "tester_system.txt"

DEFAULT_OVERLAP_DIR = (
    ROOT.parent / "method-level" / "fse_taxonomy_iter03_overlap_samples"
)
DEFAULT_PERF_DIR = DATASET_KP
DEFAULT_EXTRA_PERF_DIR = DATASET_KP

DEFAULT_TESTS_ROOT = ROOT / "generated_tests"

DEFAULT_CACHE_FILE = ROOT / ".tester_intents_cache.jsonl"

DEFAULT_SAMPLES_TYPE_STATS = DEFAULT_TYPE_STATS_DIR

MAX_DESC_CHARS = 12000
MAX_DIFF_CHARS = 24000
MAX_CODE_SNIPPET_CHARS = 12000
MAX_TEST_CODE_CHARS = 24000

MAX_ITERS_DEFAULT = 10

DEFAULT_LANES = 2

DOCKER_TEST_TIMEOUT_SEC = 5 * 60



_WS_RE = re.compile(r"\s+")


def _norm(s: str) -> str:
    s = (s or "").strip().lower()
    s = _WS_RE.sub(" ", s)
    return s


def _one_line(s: str) -> str:
    s = (s or "").replace("\r\n", "\n").replace("\r", "\n")
    s = _WS_RE.sub(" ", s).strip()
    return s


def clamp_text(s: str, max_chars: int) -> str:
    """Keep head+tail when text is too long."""
    s = s or ""
    if max_chars <= 0 or len(s) <= max_chars:
        return s
    head = max_chars // 2
    tail = max_chars - head
    return s[:head] + "\n...[TRUNCATED]...\n" + s[-tail:]


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def atomic_write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def add_line_numbers(src: str, *, start: int = 1) -> str:
    """Add 1-based line numbers as in perf-auditor."""
    lines = src.splitlines()
    out: List[str] = []
    ln = start
    for line in lines:
        out.append(f"{ln:4d}: {line}")
        ln += 1
    return "\n".join(out)



REPO_TO_SOFTWARE: Dict[str, str] = {
    "pandas": "Pandas",
    "numpy": "NumPy",
    "scipy": "SciPy",
    "matplotlib": "Matplotlib",
    "scikit-learn": "Scikit-Learn",
    "astropy": "Astropy",
    "sympy": "Sympy",
    "xarray": "Xarray",
}

EXTRA_PERF_REPOS: Tuple[str, ...] = ("astropy", "sympy", "xarray")


def _issue_id_match(rec: Dict[str, Any], issue_id: int) -> bool:
    iid = rec.get("issue id")
    if iid is None:
        return False
    try:
        return int(iid) == int(issue_id)
    except Exception:
        return str(iid) == str(issue_id)


def load_overlap_samples(overlap_dir: Path) -> List[Dict[str, Any]]:
    """
    Load overlap samples from fse_taxonomy_iter03_overlap_samples/*.json.

    We treat each entry with 'repo name' and 'issue id' as a sample.
    """
    out: List[Dict[str, Any]] = []
    if not overlap_dir.exists():
        return out
    for p in sorted(overlap_dir.glob("*.json")):
        try:
            data = load_json(p)
        except Exception as e:
            print(f"[WARN] failed to load overlap file {p}: {e}", file=sys.stderr)
            continue
        items = data.get("samples") if isinstance(data, dict) else data
        if not isinstance(items, list):
            continue
        for s in items:
            if not isinstance(s, dict):
                continue
            repo = (s.get("repo name") or "").strip()
            iid = s.get("issue id")
            if not repo or iid is None:
                continue
            try:
                iid_int = int(iid)
            except Exception:
                continue
            out.append(
                {
                    "repo name": repo,
                    "issue id": iid_int,
                    "bug patterns": s.get("bug patterns") or s.get("bug pattern") or "",
                }
            )
    return out


def _performance_issues_json_path(
    repo: str,
    software: str,
    perf_dir: Path,
    extra_perf_dir: Optional[Path],
) -> Optional[Path]:
    if repo in EXTRA_PERF_REPOS and extra_perf_dir is not None:
        extra_path = resolve_issue_json(extra_perf_dir, repo)
        if extra_path is not None:
            return extra_path
        print(
            f"[WARN] extra issue JSON for {repo} not found under {extra_perf_dir}; "
            "falling back to --perf-dir.",
            file=sys.stderr,
        )
    return resolve_issue_json(perf_dir, repo) or resolve_issue_json(perf_dir, software)


def load_performance_issues_by_repo(
    perf_dir: Path,
    extra_perf_dir: Optional[Path] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Map an overlap repo name, such as pandas, to its performance-issue records.
    Keeps records labeled "slow execution time". Released records with no
    human-classification field are kept.

    Astropy / SymPy / Xarray are read from extra_perf_dir when that file exists;
    other repos use perf_dir.
    """
    out: Dict[str, List[Dict[str, Any]]] = {}
    for repo, software in REPO_TO_SOFTWARE.items():
        path = _performance_issues_json_path(repo, software, perf_dir, extra_perf_dir)
        if path is None:
            if repo not in EXTRA_PERF_REPOS:
                print(
                    f"[WARN] issue JSON not found for {repo} under {perf_dir}",
                    file=sys.stderr,
                )
            continue
        try:
            records = load_json(path)
        except Exception as e:
            print(f"[WARN] failed to load {path}: {e}", file=sys.stderr)
            continue
        if isinstance(records, dict):
            records = (
                records.get("samples")
                or records.get("data")
                or records.get("records")
                or []
            )
        if not isinstance(records, list):
            continue
        filtered: List[Dict[str, Any]] = []
        for r in records:
            if not isinstance(r, dict):
                continue
            if not is_slow_execution_record(r):
                continue
            filtered.append(r)
        out[repo] = filtered
    return out


@dataclass
class Sample:
    repo: str
    issue_id: int
    record: Dict[str, Any]


def build_samples(
    overlap: List[Dict[str, Any]],
    perf_by_repo: Dict[str, List[Dict[str, Any]]],
) -> List[Sample]:
    """
    Join overlap (repo, issue id) with performance_issues records (only slow exec).
    """
    idx: Dict[Tuple[str, int], Dict[str, Any]] = {}
    for repo, recs in perf_by_repo.items():
        for r in recs:
            iid = r.get("issue id")
            try:
                iid_int = int(iid)
            except Exception:
                continue
            idx[(repo, iid_int)] = r

    samples: List[Sample] = []
    seen: set[Tuple[str, int]] = set()
    for s in overlap:
        repo = (s.get("repo name") or "").strip()
        iid = s.get("issue id")
        try:
            iid_int = int(iid)
        except Exception:
            continue
        key = (repo, iid_int)
        if key in seen:
            continue
        rec = idx.get(key)
        if not rec:
            continue
        seen.add(key)
        samples.append(Sample(repo=repo, issue_id=iid_int, record=rec))
    return samples


def merge_overlap_with_extra_slow_repos(
    overlap: List[Dict[str, Any]],
    perf_by_repo: Dict[str, List[Dict[str, Any]]],
    extra_repo_names: Tuple[str, ...],
) -> List[Dict[str, Any]]:
    """
    Keep overlap entries as-is, then append one entry per slow issue in perf_by_repo
    for extra_repo_names (astropy/sympy/xarray), deduping by (repo, issue id).
    """
    seen: set[Tuple[str, int]] = set()
    out: List[Dict[str, Any]] = []
    for s in overlap:
        repo = (s.get("repo name") or "").strip()
        iid = s.get("issue id")
        try:
            iid_int = int(iid)
        except Exception:
            continue
        key = (repo, iid_int)
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    for repo in extra_repo_names:
        for r in perf_by_repo.get(repo, []):
            if not isinstance(r, dict):
                continue
            try:
                iid_int = int(r.get("issue id"))
            except Exception:
                continue
            key = (repo, iid_int)
            if key in seen:
                continue
            seen.add(key)
            out.append(
                {
                    "repo name": repo,
                    "issue id": iid_int,
                    "bug patterns": (r.get("bug pattern") or r.get("bug patterns") or ""),
                }
            )
    return out



def _norm_software_key(software_name: str) -> str:
    s = (software_name or "").strip().lower()
    s = s.replace("_", "-")
    return s


def _canonical_software_for_labels(software_name: str) -> str:
    lower = _norm_software_key(software_name)
    aliases = {
        "sklearn": "scikit-learn",
        "scikit_learn": "scikit-learn",
        "scikit learn": "scikit-learn",
        "scikitlearn": "scikit-learn",
    }
    return aliases.get(lower, lower)


def load_buggy_method_type_labels(samples_type_stats_dir: Path) -> Dict[Tuple[str, int], str]:
    """
    Load pre-defined buggy method type from buggy-method-types/buggy_method_type_from_*.json.
    Returns dict (repo_key, issue_id) -> "route_split" | "hot_data_path" | "other".
    Repo_key is normalized (e.g. numpy, pandas, scikit-learn).
    """
    out: Dict[Tuple[str, int], str] = {}
    if not samples_type_stats_dir.exists():
        return out
    for path in sorted(samples_type_stats_dir.glob("buggy_method_type_from_*.json")):
        try:
            data = load_json(path)
        except Exception:
            continue
        if not isinstance(data, list):
            continue
        for rec in data:
            if not isinstance(rec, dict):
                continue
            software = (rec.get("software name") or "").strip()
            try:
                iid = int(rec.get("issue id") or 0)
            except Exception:
                continue
            if not software:
                continue
            repo_key = _canonical_software_for_labels(software)
            raw_type = (rec.get("buggy method type") or "").strip().lower()
            if "route" in raw_type and "split" in raw_type:
                intent = "route_split"
            elif "hot" in raw_type and "data" in raw_type:
                intent = "hot_data_path"
            else:
                intent = "other"
            out[(repo_key, iid)] = intent
    return out


def load_buggy_methods_from_labels(
    labels_dir: Path, software_name: str, issue_id: int
) -> List[Dict[str, Any]]:
    """
    Load buggy methods from labels JSON file for a specific issue.
    Returns list of dicts with keys: file, name, start, end.
    """
    software = _canonical_software_for_labels(software_name)
    label_candidates = {
        "pandas": ["pandas.json"],
        "scipy": ["scipy.json"],
        "numpy": ["numpy.json"],
        "matplotlib": ["matplotlib.json"],
        "astropy": ["astropy.json"],
        "sympy": ["sympy.json"],
        "xarray": ["xarray.json"],
        "scikit-learn": ["scikit-learn.json", "sklearn.json"],
    }
    cands = label_candidates.get(software, [])
    label_path = None
    for cand in cands:
        p = labels_dir / cand
        if p.exists():
            label_path = p
            break
    if label_path is None:
        return []
    try:
        data = load_json(label_path)
    except Exception:
        return []

    methods: List[Dict[str, Any]] = []
    for sample in data:
        if not isinstance(sample, dict):
            continue
        try:
            iid = int(sample.get("issue id", 0))
        except Exception:
            continue
        if iid != int(issue_id):
            continue
        for bf in sample.get("buggy files", []) or []:
            buggy_file = bf.get("buggy file")
            if not buggy_file:
                continue
            for m in bf.get("methods", []) or []:
                name = m.get("name")
                start = m.get("start")
                end = m.get("end")
                if name and start is not None and end is not None:
                    methods.append(
                        {
                            "file": str(buggy_file),
                            "name": str(name),
                            "start": int(start),
                            "end": int(end),
                        }
                    )
    return methods


def _iter_callers_files(
    artifacts_root: Path, repo: str, issue_id: int
) -> Iterable[Path]:
    base = artifacts_root / repo / str(issue_id)
    if not base.exists():
        return []
    for rdir in sorted(base.glob("r*")):
        if not rdir.is_dir():
            continue
        for p in sorted(rdir.glob("callers_h*.json")):
            yield p


def _match_callers_for_method(
    callers_files: Iterable[Path],
    buggy_file: str,
    method_name: str,
    start: int,
    end: int,
) -> Optional[Dict[str, Any]]:
    """
    Heuristically pick the best callers_h*.json whose suspect_file + suspect_method
    roughly match the buggy method (file + name + line range).
    """
    buggy_file_norm = buggy_file.replace("\\", "/")
    best: Optional[Dict[str, Any]] = None
    best_score = -1

    for p in callers_files:
        try:
            obj = load_json(p)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        sf = str(obj.get("suspect_file") or "").replace("\\", "/")
        sm = str(obj.get("suspect_method") or "") or str(
            obj.get("suspect_symbol") or ""
        )
        lr = obj.get("line_range") if isinstance(obj.get("line_range"), dict) else {}
        try:
            s_start = int(lr.get("start") or 0)
            s_end = int(lr.get("end") or 0)
        except Exception:
            s_start = s_end = 0

        score = 0
        if buggy_file_norm and (sf.endswith(buggy_file_norm) or buggy_file_norm.endswith(sf)):
            score += 2
        if method_name and method_name in str(sm):
            score += 2
        if start and end and s_start and s_end:
            if not (end < s_start or start > s_end):
                score += 1
        if score > best_score:
            best_score = score
            best = obj

    return best


def _read_source_snippet(
    repos_root: Path,
    repo: str,
    rel_path: str,
    start: int,
    end: int,
) -> str:
    """
    Read buggy method source from repos_root/<repo>/<rel_path>.
    """
    repo_dir = repos_root / repo
    if not repo_dir.exists():
        if repo == "scikit-learn":
            repo_dir = repos_root / "scikit-learn"
        if repo == "sklearn":
            repo_dir = repos_root / "scikit-learn"
    path = repo_dir / rel_path
    if not path.exists():
        return ""
    try:
        txt = path.read_text(encoding="utf-8")
    except Exception:
        return ""
    lines = txt.splitlines()
    if start <= 0 or end <= 0 or start > len(lines):
        return txt
    slice_lines = lines[start - 1 : end]
    return "\n".join(slice_lines)


def build_suspect_method_full(
    buggy_file: str,
    method_name: str,
    start: int,
    end: int,
    raw_code: str,
) -> str:
    """
    Format SUSPECT_METHOD_FULL payload similar to loop_controller:
      [SUSPECT_METHOD_FULL] file=... lines=start-end name=... kind=def
      <numbered body>
    """
    header = (
        f"[SUSPECT_METHOD_FULL] file={buggy_file} lines={start}-{end} "
        f"name={method_name} kind=def"
    )
    body_numbered = add_line_numbers(raw_code, start=start)
    return "\n".join([header, body_numbered])


@dataclass
class BuggyMethodContext:
    file: str
    name: str
    start: int
    end: int
    suspect_method_full: str
    suspect_context: Dict[str, Any]


def gather_buggy_contexts_for_sample(
    *,
    labels_dir: Path,
    repos_root: Path,
    sample: Sample,
) -> List[BuggyMethodContext]:
    methods = load_buggy_methods_from_labels(
        labels_dir, sample.record.get("software name") or sample.repo, sample.issue_id
    )
    if not methods:
        return []
    out: List[BuggyMethodContext] = []
    for m in methods:
        rel_file = str(m["file"])
        name = str(m["name"])
        start = int(m["start"])
        end = int(m["end"])
        src = _read_source_snippet(repos_root, sample.repo, rel_file, start, end)
        if not src:
            continue
        sm_full = build_suspect_method_full(rel_file, name, start, end, src)
        lines = src.splitlines()
        first_line = lines[0] if lines else ""
        signature = first_line.strip() if first_line.strip().startswith("def ") else f"def {name}(...):"
        frame = {
            "file": rel_file,
            "name": name,
            "lineno": start,
            "signature": signature,
            "body": {
                "kind": "def",
                "name": name,
                "start": start,
                "end": end,
                "signature": signature,
                "code": src,
            },
            "callsite": {
                "lineno": start,
                "line": _one_line(first_line),
            },
        }
        callers = {
            "suspect_file": rel_file,
            "suspect_method": name,
            "line_range": {"start": start, "end": end},
            "up_chains": [[frame]],
            "down_calls": [],
            "class_context": {},
        }
        out.append(
            BuggyMethodContext(
                file=rel_file,
                name=name,
                start=start,
                end=end,
                suspect_method_full=sm_full,
                suspect_context=callers,
            )
        )
    return out




def make_openai_client(api_key: str, base_url: str):
    try:
        from openai import OpenAI  # type: ignore[import]
    except Exception as e:
        raise RuntimeError(
            "Missing dependency: openai. Install with:\n"
            "  pip install -U openai\n"
            f"Import error: {e}"
        )
    return OpenAI(api_key=api_key, base_url=base_url.rstrip("/"))


def _strip_think_blocks(text: str) -> str:
    if not (text or "").strip():
        return ""
    t = text
    t = re.sub(r"(?si)<think>.*?</think>", "", t)
    t = re.sub(r"(?si)<think>.*$", "", t)
    return t.strip()


def _strip_json_code_fence(text: str) -> str:
    """Remove markdown code fence so we can parse JSON (e.g. ```json ... ```)."""
    if not (text or "").strip():
        return text or ""
    t = text.strip()
    if t.startswith("```"):
        first = t.find("\n")
        if first != -1:
            t = t[first + 1 :]
        if t.endswith("```"):
            t = t[: t.rfind("```")].rstrip()
    return t


def call_llm_json(
    *,
    client: Any,
    model: str,
    system: str,
    user: str,
    retries: int,
) -> Dict[str, Any]:
    last_err: Optional[BaseException] = None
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
                response_format={"type": "json_object"},
            )
            raw = (resp.choices[0].message.content or "").strip() if resp and resp.choices else ""
            raw = _strip_think_blocks(raw)
            raw = _strip_json_code_fence(raw)
            if not raw:
                return {
                    "__invalid_json_reason": "empty response",
                    "__raw_response": "",
                }
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    return obj
                return {
                    "__invalid_json_reason": f"top-level JSON value is {type(obj).__name__}, not object",
                    "__raw_response": clamp_text(raw, 2000),
                }
            except Exception as parse_err:
                m = re.search(r"\{.*\}", raw, flags=re.S)
                if m:
                    try:
                        obj = json.loads(m.group(0))
                        if isinstance(obj, dict):
                            return obj
                        return {
                            "__invalid_json_reason": f"recovered JSON value is {type(obj).__name__}, not object",
                            "__raw_response": clamp_text(raw, 2000),
                        }
                    except Exception:
                        pass
                return {
                    "__invalid_json_reason": f"json parse failed: {parse_err}",
                    "__raw_response": clamp_text(raw, 2000),
                }
        except Exception as e:
            last_err = e
            err_str = str(e).lower()
            is_400 = "400" in err_str or "invalid_request_error" in err_str
            if is_400 and attempt < retries:
                print(f"    [RETRY] 400/invalid_request (attempt {attempt + 1}/{retries + 1}), retrying...", file=sys.stderr)
            if attempt >= retries:
                break
            time.sleep(backoff)
            backoff = min(backoff * 1.8, 12.0)
    print(f"[WARN] LLM JSON call failed: {last_err}", file=sys.stderr)
    return {
        "__llm_error": str(last_err) if last_err else "unknown LLM failure",
    }



IMAGE_RE = re.compile(r"^perfbug/([a-zA-Z0-9_-]+)-([0-9]+)-src:(py[0-9]+)$")
SAVED_RE = re.compile(r"Saved benchmark data in:\s*(\S+baseline\.json)")
MARK_RE = re.compile(r"##BASELINE_SAVED##\s+(\S+baseline\.json)")

REPO_TO_DOCKER_SOFTWARE: Dict[str, str] = {
    "scikit-learn": "sklearn",
}


def repo_to_docker_software(repo: str) -> str:
    return REPO_TO_DOCKER_SOFTWARE.get(repo, repo)


def run_cmd(
    cmd: List[str],
    *,
    capture: bool = True,
    check: bool = False,
    cwd: Optional[Path] = None,
    timeout_sec: Optional[int] = None,
) -> subprocess.CompletedProcess:
    print("$", " ".join(shlex.quote(c) for c in cmd))
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=capture,
        check=check,
        timeout=timeout_sec,
    )


def list_candidate_images() -> List[Tuple[str, str, str, str]]:
    """
    List local docker images of the form perfbug/<software>-<issue>-src:pyXX
    (scikit-learn uses software name sklearn in the image ref).
    Returns (full_ref, software, issue, tag).
    """
    try:
        cp = run_cmd(
            ["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"],
            capture=True,
        )
    except Exception as e:
        print(f"[WARN] docker image ls failed: {e}", file=sys.stderr)
        return []
    lines = (cp.stdout or "").strip().splitlines()
    results: List[Tuple[str, str, str, str]] = []
    for ref in lines:
        ref = ref.strip()
        if not ref:
            continue
        m = IMAGE_RE.match(ref)
        if not m:
            continue
        software, issue, tag = m.group(1), m.group(2), m.group(3)
        results.append((ref, software, issue, tag))
    return results


def py_from_tag(tag: str) -> str:
    assert tag.startswith("py"), f"unexpected tag: {tag}"
    digits = tag[2:]
    if len(digits) == 2:
        return f"{digits[0]}.{digits[1]}"
    if len(digits) in (3, 4):
        return f"{digits[0]}.{digits[1:]}"
    return f"{digits[0]}.{digits[1:]}"


def build_docker_shell_for_test(software: str, issue: str, py_ver: str, test_file_abs: str) -> str:
    """
    In a single container run baseline+compare:
      - activate {software}-post, run pytest with --benchmark-save=baseline
      - echo the saved baseline path
      - activate {software}-pre, run pytest with --benchmark-compare and fail on regression
    """
    py_platform_dir = f"/.benchmarks/Linux-CPython-{py_ver}-64bit"
    return (
        "set -e; "
        "cd /; "
        f'echo "[phase] baseline -> activate {software}-post"; '
        f"conda activate {software}-post; "
        f'echo "[phase] baseline -> pytest save {test_file_abs}"; '
        f"pytest -q {shlex.quote(test_file_abs)} --benchmark-save=baseline; "
        f'baseline_file=$(ls -t {shlex.quote(py_platform_dir)}/*_baseline.json | head -n1 || true); '
        f'echo "##BASELINE_SAVED## $baseline_file"; '
        f'echo "[phase] compare -> activate {software}-pre"; '
        f"conda activate {software}-pre; "
        f'echo "[phase] compare -> pytest compare using $baseline_file"; '
        f"pytest -q {shlex.quote(test_file_abs)} "
        f'--benchmark-compare="$baseline_file" '
        f"--benchmark-compare-fail=mean:10%"
    )


def docker_run_with_mount(
    image_ref: str,
    host_test_dir: Path,
    inner_cmd: str,
    timeout_sec: Optional[int] = None,
) -> subprocess.CompletedProcess:
    cmd = [
        "docker",
        "run",
        "--rm",
        "-v",
        f"{str(host_test_dir)}:/test",
        image_ref,
        "bash",
        "-lc",
        inner_cmd,
    ]
    return run_cmd(cmd, capture=True, timeout_sec=timeout_sec)


def decide_result(returncode: int, stdout: str, stderr: str) -> str:
    blob = f"{stdout}\n{stderr}"
    if "Performance has regressed." in blob:
        return "Performance has regressed."
    if returncode == 0:
        return "OK"
    return "ERROR"


@dataclass
class DockerRunResult:
    returncode: int
    stdout: str
    stderr: str
    result: str


def run_test_in_docker(
    *,
    repo: str,
    issue_id: int,
    tests_root: Path,
) -> Optional[DockerRunResult]:
    """
    Run the generated pytest file in docker {software}-post vs {software}-pre envs.
    """
    images = list_candidate_images()
    docker_name = repo_to_docker_software(repo)
    target = None
    for ref, software, issue, tag in images:
        if software == docker_name and int(issue) == int(issue_id):
            target = (ref, software, issue, tag)
            break
    if not target:
        print(f"[WARN] no docker image for {repo}-{issue_id}", file=sys.stderr)
        return None

    image_ref, software, issue_str, tag = target
    py_ver = py_from_tag(tag)

    host_test_dir = tests_root / repo / str(issue_id)
    test_file = host_test_dir / f"{repo}_{issue_id}_tester.py"
    if not test_file.exists():
        print(f"[WARN] test file not found: {test_file}", file=sys.stderr)
        return None

    test_file_abs = f"/test/{test_file.name}"
    inner_cmd = build_docker_shell_for_test(software, issue_str, py_ver, test_file_abs)
    try:
        cp = docker_run_with_mount(
            image_ref,
            host_test_dir,
            inner_cmd,
            timeout_sec=DOCKER_TEST_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired as e:
        stdout = e.stdout if isinstance(e.stdout, str) else ""
        stderr = e.stderr if isinstance(e.stderr, str) else ""
        timeout_msg = (
            f"[TIMEOUT] docker baseline+compare exceeded {DOCKER_TEST_TIMEOUT_SEC}s; "
            "killed and will ask LLM to reduce input scale."
        )
        if stderr:
            stderr = stderr + "\n" + timeout_msg
        else:
            stderr = timeout_msg
        print(
            f"[WARN] docker run timed out for {repo}-{issue_id} after {DOCKER_TEST_TIMEOUT_SEC}s",
            file=sys.stderr,
        )
        return DockerRunResult(
            returncode=124,
            stdout=stdout,
            stderr=stderr,
            result="TIMEOUT",
        )
    res = decide_result(cp.returncode, cp.stdout or "", cp.stderr or "")
    return DockerRunResult(
        returncode=cp.returncode,
        stdout=cp.stdout or "",
        stderr=cp.stderr or "",
        result=res,
    )




def _format_call_chains_for_llm(cc: Dict[str, Any]) -> str:
    """
    Very small reimplementation: format up_chains + class_context for LLM.
    """
    parts: List[str] = []
    up = cc.get("up_chains") if isinstance(cc.get("up_chains"), list) else []
    if up:
        parts.append("Upward call chains to public APIs:")
        for chain in up:
            if not isinstance(chain, list):
                continue
            segs = []
            for frame in chain:
                if not isinstance(frame, dict):
                    continue
                f_file = frame.get("file") or ""
                f_name = frame.get("name") or ""
                f_sig = frame.get("signature") or ""
                segs.append(f"{f_name} @ {f_file} :: {f_sig}")
            if segs:
                parts.append("  - " + " -> ".join(segs))
        parts.append("")

    class_ctx = cc.get("class_context")
    if isinstance(class_ctx, dict) and class_ctx.get("methods"):
        cname = class_ctx.get("class_name") or ""
        parts.append(f"Class {cname} instantiation and helper methods:")
        methods = class_ctx.get("methods") or {}
        for mname, minfo in sorted(methods.items()):
            if not isinstance(minfo, dict):
                continue
            code = minfo.get("code")
            if not code:
                continue
            start = minfo.get("start")
            end = minfo.get("end")
            parts.append(f"  --- {mname} (lines {start}-{end}) ---")
            parts.append(str(code))
            parts.append("")
    return "\n".join(parts).rstrip()


def build_generate_tests_prompt(
    *,
    sample: Sample,
    buggy_ctxs: List[BuggyMethodContext],
    prev_feedback: Optional[Dict[str, Any]],
) -> Tuple[str, str]:
    """
    Build (system, user) prompt for LLM to generate pytest-benchmark tests.
    """
    rec = sample.record
    title = str(rec.get("issue title") or "")
    desc = clamp_text(str(rec.get("issue description") or ""), MAX_DESC_CHARS)
    commit_msg = str(rec.get("commit message") or "")
    code_diff = clamp_text(str(rec.get("code diff") or ""), MAX_DIFF_CHARS)

    system = (
        "You are a senior Python performance engineer.\n"
        "You MUST generate pytest-benchmark test cases only: ONE pytest file that contains ONLY\n"
        "pytest-benchmark tests (using the benchmark fixture and benchmark.pedantic). No other test\n"
        "formats (e.g. plain pytest without benchmark, cProfile, or custom harness) are allowed.\n"
        "The tests MUST follow the structure below.\n\n"
        "1) Output format:\n"
        "- You MUST output a single JSON object: { \"test_code\": \"...\" }.\n"
        "- test_code must be a COMPLETE pytest file (imports + fixtures + test functions) that can be\n"
        "  written to disk and run with: pytest -q <file>.\n"
        "- No cProfile, no custom profiling harness; tests must be runnable with plain pytest.\n\n"
        "2) Benchmark structure:\n"
        "- The pytest file must contain only pytest-benchmark tests.\n"
        "- Each benchmark test function must call the benchmark fixture exactly once.\n"
        "- Each benchmark test function must contain exactly one benchmark.pedantic call.\n"
        "- The timed region must execute the suspect-heavy work.\n"
        "- benchmark.pedantic calls the target many times and may reuse closure objects across\n"
        "  iterations, so do not reuse mutable state across iterations unless you reset it per call.\n\n"
        "Canonical pattern (no setup):\n"
        "def test_<name>(benchmark, prebuilt_inputs):\n"
        "    args = prebuilt_inputs\n"
        "    def target():\n"
        "        ... call the entrypoint that reaches suspect-heavy work ...\n"
        "    benchmark.pedantic(target, rounds=5, iterations=5)\n\n"
        "3) Test entrypoint (strict priority):\n"
        "- Prefer using the BUGGY METHOD directly to generate tests that trigger the performance defect.\n"
        "  The callable passed to benchmark.pedantic should invoke the buggy method (or an entrypoint\n"
        "  that directly reaches it) so the timed region executes the suspect-heavy work.\n"
        "- Only if the buggy method cannot be used to trigger the performance defect, use an API from\n"
        "  the call chains (SUSPECT_CALLERS_AND_CLASS_BY_HYP below) as the test entrypoint.\n"
        "- Only if that still does not work, use any other API described in the issue.\n"
        "- The test MUST directly trigger the performance defect (buggy vs fixed version shows a clear\n"
        "  runtime difference). Input construction must be outside the timed region.\n\n"
        "4) Multiple buggy methods:\n"
        "- If the issue has multiple buggy methods, you may include multiple test_<name> functions in\n"
        "  the same file (one test per buggy method or scenario). Each test must have a unique name;\n"
        "  use the test_ prefix once per function (e.g. test_foo, test_bar).\n\n"
        "5) Scale and imports:\n"
        "- Build inputs at a conservative scale so a single pytest run finishes in under ~30 seconds\n"
        "  on a typical 10-core / 32GB machine. Use fixtures or module-level setup for heavy inputs.\n"
        "- Import only public APIs from the target library; all tests must be valid pytest.\n"
    )

    lines: List[str] = []
    lines.append(f"SOFTWARE(REPO): {sample.repo}")
    lines.append(f"ISSUE_ID: {sample.issue_id}")
    lines.append("")
    lines.append("ISSUE METADATA:")
    lines.append(f"- Title: {title}")
    lines.append(f"- Description: {desc}")
    lines.append(f"- Commit message: {commit_msg}")
    lines.append("")
    lines.append("Code diff (clamped):")
    lines.append(code_diff)
    lines.append("")

    for idx, ctx in enumerate(buggy_ctxs, start=1):
        lines.append(f"=== Buggy method #{idx} ===")
        lines.append(f"File: {ctx.file}")
        lines.append(f"Name: {ctx.name}")
        lines.append(f"Line range: {ctx.start}-{ctx.end}")
        lines.append("")
        lines.append("SUSPECT_METHOD (with line numbers):")
        sm_clamped = clamp_text(ctx.suspect_method_full, MAX_CODE_SNIPPET_CHARS)
        lines.append(sm_clamped)
        lines.append("")
        lines.append("SUSPECT_CALLERS_AND_CLASS_BY_HYP (call chains + class context):")
        ctx_txt = _format_call_chains_for_llm(ctx.suspect_context)
        lines.append(clamp_text(ctx_txt, MAX_CODE_SNIPPET_CHARS))
        lines.append("")

    if prev_feedback:
        lines.append("PREV_FEEDBACK_JSON (previous pytest / compare run, summarised):")
        lines.append(json.dumps(prev_feedback, ensure_ascii=False, indent=2))
        lines.append("")
        lines.append(
            "You MUST treat this feedback as authoritative and repair the tests so that\n"
            "they (a) run without errors, and (b) produce a strong pre-vs-post runtime\n"
            "difference for the suspected hotspot."
        )

    lines.append("")
    lines.append(
        "Generate a single json object: { \"test_code\": \"...\" }. The test_code must be a complete "
        "pytest-benchmark file following the Benchmark structure and Canonical pattern above. Use the "
        "buggy method directly as the target to trigger the performance defect whenever possible; only "
        "if that does not work, use an API from the call chains (SUSPECT_CALLERS_AND_CLASS_BY_HYP) as "
        "the test entrypoint. Inputs must be built outside the timed region."
    )

    user = "\n".join(lines)
    return system, user




def build_summarize_intent_prompt(
    *,
    sample: Sample,
    buggy_ctxs: List[BuggyMethodContext],
    final_test_code: str,
    audit_test_ideas: List[str],
) -> Tuple[str, str]:
    rec = sample.record
    title = str(rec.get("issue title") or "")
    desc = clamp_text(str(rec.get("issue description") or ""), MAX_DESC_CHARS)
    commit_msg = str(rec.get("commit message") or "")
    code_diff = clamp_text(str(rec.get("code diff") or ""), MAX_DIFF_CHARS)

    system = (
        "You are a senior Python performance engineer.\n"
        "You receive: a performance issue (title/description/commit/diff), optionally buggy methods\n"
        "with code and call-chain context, and a final pytest-benchmark test file that exposes a\n"
        "performance regression. Your job is to output exactly two short text fields (do NOT classify\n"
        "or output any type/intent; that is taken from pre-defined labels).\n\n"
        "Output STRICT JSON ONLY with exactly these two keys:\n"
        '  { \"buggy_method_feature\": \"...\", \"test_idea\": \"...\" }\n\n'
        "Rules (both REQUIRED; never empty or omitted):\n"
        "- buggy_method_feature: ONE short sentence. If buggy methods were provided, describe the\n"
        "  key performance-relevant property. If none, describe the aspect inferred from issue/diff.\n"
        "- test_idea: ONE short sentence describing how the test triggers the performance defect.\n"
        "- Both MUST be single-line, non-empty.\n"
    )

    lines: List[str] = []
    lines.append(f"SOFTWARE(REPO): {sample.repo}")
    lines.append(f"ISSUE_ID: {sample.issue_id}")
    lines.append("")
    lines.append("ISSUE METADATA:")
    lines.append(f"- Title: {title}")
    lines.append(f"- Description: {desc}")
    lines.append(f"- Commit message: {commit_msg}")
    lines.append("")
    lines.append("Code diff (clamped):")
    lines.append(code_diff)
    lines.append("")

    for idx, ctx in enumerate(buggy_ctxs, start=1):
        lines.append(f"=== Buggy method #{idx} ===")
        lines.append(f"File: {ctx.file}")
        lines.append(f"Name: {ctx.name}")
        lines.append(f"Line range: {ctx.start}-{ctx.end}")
        lines.append("SUSPECT_METHOD (clamped):")
        lines.append(clamp_text(ctx.suspect_method_full, MAX_CODE_SNIPPET_CHARS))
        lines.append("")
        lines.append("Call-chain + class context (clamped):")
        lines.append(
            clamp_text(_format_call_chains_for_llm(ctx.suspect_context), MAX_CODE_SNIPPET_CHARS)
        )
        lines.append("")

    if audit_test_ideas:
        lines.append("Existing test_idea texts from auditor (may be high level):")
        for ti in audit_test_ideas:
            lines.append(f"- {ti}")
        lines.append("")

    lines.append("FINAL TEST FILE (pytest-benchmark pedantic, clamped):")
    lines.append(clamp_text(final_test_code, MAX_TEST_CODE_CHARS))
    lines.append("")
    lines.append("Reply with a single json object only (keys: buggy_method_feature, test_idea).")

    user = "\n".join(lines)
    return system, user



_cache_lock = threading.Lock()


def _cache_row_key(row: Dict[str, Any]) -> Optional[Tuple[str, int]]:
    repo = (row.get("repo") or "").strip()
    iid = row.get("issue_id")
    if not repo or iid is None:
        return None
    try:
        return (repo, int(iid))
    except Exception:
        return None


def dedupe_summaries_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    One record per (repo, issue_id); if duplicates exist, the later row wins (file order).
    Output sorted by (repo, issue_id) for stable template generation.
    """
    by_key: Dict[Tuple[str, int], Dict[str, Any]] = {}
    for r in rows:
        key = _cache_row_key(r)
        if key is None:
            continue
        by_key[key] = r
    out = list(by_key.values())
    out.sort(key=lambda r: (str(r.get("repo") or ""), int(r.get("issue_id") or 0)))
    return out


def atomic_write_jsonl(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    atomic_write(path, text)


def upsert_summary_cache(path: Path, row: Dict[str, Any]) -> None:
    """Read cache, append new row, dedupe by (repo, issue_id), rewrite atomically."""
    with _cache_lock:
        rows = load_summaries(path)
        rows.append(row)
        rows = dedupe_summaries_rows(rows)
        atomic_write_jsonl(path, rows)


def dedupe_cache_file(path: Path) -> Tuple[int, int]:
    """
    Rewrite the JSONL so each (repo, issue_id) appears once (last occurrence kept).
    Returns (line_count_before, row_count_after).
    """
    if not path.exists():
        return (0, 0)
    with _cache_lock:
        raw_lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        before = len(raw_lines)
        rows = load_summaries(path)
        after_rows = dedupe_summaries_rows(rows)
        after = len(after_rows)
        atomic_write_jsonl(path, after_rows)
        return (before, after)


def cache_has_duplicate_keys(path: Path) -> bool:
    """True if two valid rows share the same (repo, issue_id)."""
    if not path.exists():
        return False
    rows = load_summaries(path)
    seen: set[Tuple[str, int]] = set()
    for r in rows:
        k = _cache_row_key(r)
        if k is None:
            continue
        if k in seen:
            return True
        seen.add(k)
    return False


def ensure_cache_unique_or_fail(path: Path, *, max_rounds: int = 5) -> None:
    """
    Re-dedupe until no duplicate (repo, issue_id) remain, or raise.
    Used after full-file scans so we only proceed when the cache is unique.
    """
    if not path.exists():
        return
    for _ in range(max_rounds):
        if not cache_has_duplicate_keys(path):
            return
        dedupe_cache_file(path)
    if cache_has_duplicate_keys(path):
        raise RuntimeError(
            f"Cache still has duplicate (repo, issue_id) after {max_rounds} dedupe rounds: {path}"
        )


def scan_and_dedupe_cache(
    path: Path,
    *,
    phase: str,
) -> Tuple[int, int]:
    """
    Full read of JSONL + dedupe + rewrite. phase is 'initial' or 'final' for logging.
    Returns (lines_before, rows_after).
    """
    n_before, n_after = dedupe_cache_file(path)
    if n_before > 0:
        tag = "initial (before any sample)" if phase == "initial" else "final (before prompt template)"
        if n_before != n_after:
            print(
                f"[INFO] cache {tag}: {n_before} lines -> {n_after} unique rows -> {path}",
                file=sys.stderr,
            )
        else:
            print(
                f"[INFO] cache {tag}: already unique ({n_after} rows) -> {path}",
                file=sys.stderr,
            )
    elif path.exists() and n_before == 0:
        print(f"[INFO] cache {phase}: empty file -> {path}", file=sys.stderr)
    ensure_cache_unique_or_fail(path)
    return (n_before, n_after)


def load_summaries(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    out: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
            except Exception:
                continue
            if isinstance(obj, dict):
                out.append(obj)
    return out


def load_cached_sample_keys(path: Path) -> set[Tuple[str, int]]:
    """
    (repo, issue_id) pairs already recorded in the JSONL cache.
    Used to skip LLM (and docker) for completed samples on reruns.
    Duplicates in the file do not affect membership.
    """
    keys: set[Tuple[str, int]] = set()
    for r in load_summaries(path):
        repo = (r.get("repo") or "").strip()
        iid = r.get("issue_id")
        if not repo or iid is None:
            continue
        try:
            keys.add((repo, int(iid)))
        except Exception:
            continue
    return keys




def fill_tester_system(
    *,
    template_path: Path,
    output_path: Path,
    cache_file: Path,
) -> None:
    raw = template_path.read_text(encoding="utf-8")
    lines = raw.splitlines(keepends=True)

    def find_placeholder(header: str) -> Optional[int]:
        idx_header = None
        for i, ln in enumerate(lines):
            if header in ln:
                idx_header = i
                break
        if idx_header is None:
            return None
        for j in range(idx_header + 1, len(lines)):
            if lines[j].strip() == "-":
                return j
        return None

    idx_route = find_placeholder("1) Route split intent")
    idx_hot = find_placeholder("2) Hot data-path intent")
    idx_other = find_placeholder("3) Other intents")

    summaries = dedupe_summaries_rows(load_summaries(cache_file))
    route: List[str] = []
    hot: List[str] = []
    other: List[str] = []
    summaries.sort(key=lambda r: (str(r.get("repo") or ""), int(r.get("issue_id") or 0)))
    for r in summaries:
        intent = r.get("intent") or "other"
        summary = r.get("summary") or ""
        line = f"- {summary}\n"
        if intent == "route_split":
            route.append(line)
        elif intent == "hot_data_path":
            hot.append(line)
        else:
            other.append(line)

    new_lines = list(lines)

    def replace_block(idx_placeholder: Optional[int], new_block: List[str]) -> None:
        if idx_placeholder is None:
            return
        before = new_lines[:idx_placeholder]
        after = new_lines[idx_placeholder + 1 :]
        if new_block:
            mid = new_block
        else:
            mid = ["-\n"]
        new = before + mid + after
        new_lines.clear()
        new_lines.extend(new)

    sections = [
        ("other", idx_other, other),
        ("hot", idx_hot, hot),
        ("route", idx_route, route),
    ]
    for _name, _idx, _block in sections:
        if _name == "route":
            idx = None
            for i, ln in enumerate(new_lines):
                if "1) Route split intent" in ln:
                    for j in range(i + 1, len(new_lines)):
                        if new_lines[j].strip() == "-":
                            idx = j
                            break
                    break
        elif _name == "hot":
            idx = None
            for i, ln in enumerate(new_lines):
                if "2) Hot data-path intent" in ln:
                    for j in range(i + 1, len(new_lines)):
                        if new_lines[j].strip() == "-":
                            idx = j
                            break
                    break
        else:
            idx = None
            for i, ln in enumerate(new_lines):
                if "3) Other intents" in ln:
                    for j in range(i + 1, len(new_lines)):
                        if new_lines[j].strip() == "-":
                            idx = j
                            break
                    break
        replace_block(idx, _block)

    out_text = "".join(new_lines)
    atomic_write(output_path, out_text)
    print(f"[OK] wrote tester_system.txt -> {output_path}")




def build_prev_feedback(
    result: Optional[DockerRunResult],
    iter_index: int,
) -> Dict[str, Any]:
    if result is None:
        return {
            "iter": iter_index,
            "status": "no_docker_image",
        }
    base = {
        "iter": iter_index,
        "returncode": result.returncode,
        "result": result.result,
        "stdout_tail": (result.stdout or "")[-4000:],
        "stderr_tail": (result.stderr or "")[-4000:],
    }
    if result.result == "TIMEOUT":
        base["action_hint"] = (
            "Execution exceeded 5 minutes. Reduce workload/input size significantly; "
            "keep the same bug-trigger path but make each run finish well under 5 minutes."
        )
    return base


def maybe_load_audit_test_ideas(
    *,
    artifacts_root: Path,
    repo: str,
    issue_id: int,
) -> List[str]:
    """
    Previously used auditor_results artifacts to seed test_idea examples.
    To respect the constraint of not using perf-auditor files (except labels),
    this helper is now a stub and always returns an empty list.
    """
    _ = (artifacts_root, repo, issue_id)
    return []


def process_one_sample(
    *,
    sample: Sample,
    labels_dir: Path,
    artifacts_root: Path,
    repos_root: Path,
    tests_root: Path,
    client: Any,
    model: str,
    retries: int,
    max_iters: int,
    cache_file: Path,
    label_intent_lookup: Dict[Tuple[str, int], str],
) -> None:
    print(f"[SAMPLE] repo={sample.repo} issue={sample.issue_id}")
    buggy_ctxs = gather_buggy_contexts_for_sample(
        labels_dir=labels_dir,
        repos_root=repos_root,
        sample=sample,
    )

    host_dir = tests_root / sample.repo / str(sample.issue_id)
    host_dir.mkdir(parents=True, exist_ok=True)
    test_path = host_dir / f"{sample.repo}_{sample.issue_id}_tester.py"

    final_success_result: Optional[DockerRunResult] = None
    final_test_code: Optional[str] = None
    prev_feedback: Optional[Dict[str, Any]] = None

    for iter_idx in range(1, max_iters + 1):
        print(f"  [ITER {iter_idx}] LLM generate tests")
        sys_prompt, user_prompt = build_generate_tests_prompt(
            sample=sample,
            buggy_ctxs=buggy_ctxs,
            prev_feedback=prev_feedback,
        )
        out = call_llm_json(
            client=client,
            model=model,
            system=sys_prompt,
            user=user_prompt,
            retries=retries,
        )
        code = out.get("test_code") or ""
        if not isinstance(code, str) or "pytest" not in code:
            invalid_reasons: List[str] = []
            if out.get("__llm_error"):
                invalid_reasons.append(f"LLM request failed: {out.get('__llm_error')}")
            if out.get("__invalid_json_reason"):
                invalid_reasons.append(str(out.get("__invalid_json_reason")))
            if "test_code" not in out:
                invalid_reasons.append("missing required `test_code` key")
            elif not isinstance(out.get("test_code"), str):
                invalid_reasons.append("`test_code` is not a string")
            elif "pytest" not in code:
                invalid_reasons.append("`test_code` does not look like a pytest file")
            print("    -> invalid test_code from LLM, retry next iter", file=sys.stderr)
            prev_feedback = {
                "iter": iter_idx,
                "result": "INVALID_TEST_CODE",
                "invalid_reasons": invalid_reasons,
                "problem": (
                    "The previous LLM response did not contain a valid string field "
                    "`test_code` with a complete pytest-benchmark test file."
                ),
                "required_fix": (
                    "Return strict JSON only, exactly {\"test_code\": \"...\"}; "
                    "the test_code value must import pytest or use pytest fixtures and "
                    "must include pytest-benchmark tests using benchmark.pedantic."
                ),
                "response_keys": sorted(str(k) for k in out.keys()) if isinstance(out, dict) else [],
                "raw_response_excerpt": clamp_text(str(out.get("__raw_response") or ""), 1200),
                "test_code_excerpt": clamp_text(code if isinstance(code, str) else str(code), 1200),
            }
            if iter_idx >= max_iters:
                print("    -> reached max iters without valid test_code", file=sys.stderr)
            continue
        final_test_code = code
        atomic_write(test_path, code)
        print(f"    -> wrote test file: {test_path}")

        print("    -> run in docker pre/post for regression compare")
        docker_res = run_test_in_docker(
            repo=sample.repo,
            issue_id=sample.issue_id,
            tests_root=tests_root,
        )
        if docker_res and docker_res.result == "Performance has regressed.":
            print("    -> SUCCESS: performance regression detected")
            final_success_result = docker_res
            break

        if docker_res and docker_res.result == "TIMEOUT":
            print(
                "    -> docker compare timed out (>5 min), will ask LLM to reduce input scale",
                file=sys.stderr,
            )

        prev_feedback = build_prev_feedback(docker_res, iter_idx)

        if iter_idx >= max_iters:
            print("    -> reached max iters without success", file=sys.stderr)

    if not (final_success_result and final_test_code):
        return

    audit_ideas = maybe_load_audit_test_ideas(
        artifacts_root=artifacts_root, repo=sample.repo, issue_id=sample.issue_id
    )
    sys_prompt, user_prompt = build_summarize_intent_prompt(
        sample=sample,
        buggy_ctxs=buggy_ctxs,
        final_test_code=final_test_code,
        audit_test_ideas=audit_ideas,
    )
    out: Dict[str, Any] = {}
    try:
        out = call_llm_json(
            client=client,
            model=model,
            system=sys_prompt,
            user=user_prompt,
            retries=retries,
        )
    except Exception as e:
        print(f"    [WARN] summarize LLM call raised: {e}", file=sys.stderr)
    repo_key = _canonical_software_for_labels(sample.repo)
    intent = label_intent_lookup.get((repo_key, sample.issue_id), "other")
    feat = _one_line(
        str(
            out.get("buggy_method_feature")
            or out.get("buggyMethodFeature")
            or ""
        )
    )
    idea = _one_line(
        str(out.get("test_idea") or out.get("testIdea") or "")
    )
    if not feat:
        feat = _one_line(str(sample.record.get("issue title") or "")) or "Performance issue from issue/diff (no method context)."
    if not idea:
        idea = "Test stresses the scenario or workload described in the issue/diff."
    summary = f"Buggy method feature: {feat} | Test idea: {idea}"
    row = {
        "repo": sample.repo,
        "issue_id": sample.issue_id,
        "intent": intent,
        "summary": summary,
    }
    upsert_summary_cache(cache_file, row)
    print(f"    -> summarized intent: {intent}")
    if not out:
        print(f"    -> wrote summary to cache (fallback: LLM returned no json): {cache_file}", file=sys.stderr)
    else:
        print(f"    -> wrote summary to cache: {cache_file}")




def lane_worker(
    lane_id: int,
    samples: List[Sample],
    *,
    labels_dir: Path,
    artifacts_root: Path,
    repos_root: Path,
    tests_root: Path,
    api_key: str,
    base_url: str,
    model: str,
    retries: int,
    max_iters: int,
    cache_file: Path,
    label_intent_lookup: Dict[Tuple[str, int], str],
) -> None:
    print(f"[LANE {lane_id}] start, {len(samples)} samples")
    client = make_openai_client(api_key=api_key, base_url=base_url)
    for s in samples:
        try:
            process_one_sample(
                sample=s,
                labels_dir=labels_dir,
                artifacts_root=artifacts_root,
                repos_root=repos_root,
                tests_root=tests_root,
                client=client,
                model=model,
                retries=retries,
                max_iters=max_iters,
                cache_file=cache_file,
                label_intent_lookup=label_intent_lookup,
            )
        except Exception as e:
            print(
                f"[LANE {lane_id}] ERROR processing sample {s.repo}-{s.issue_id}: {e}",
                file=sys.stderr,
            )
    print(f"[LANE {lane_id}] done")


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Build tester intents and generate pytest-benchmark tests for overlap samples."
    )
    ap.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE_PATH)
    ap.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_PATH)
    ap.add_argument("--overlap-dir", type=Path, default=DEFAULT_OVERLAP_DIR)
    ap.add_argument("--perf-dir", type=Path, default=DEFAULT_PERF_DIR)
    ap.add_argument(
        "--extra-perf-dir",
        type=Path,
        default=DEFAULT_EXTRA_PERF_DIR,
        help="Optional second issue-JSON dir for astropy/sympy/xarray. Default is dataset/knowledge-preparation.",
    )
    ap.add_argument("--labels-dir", type=Path, default=DEFAULT_LABELS_DIR)
    ap.add_argument("--artifacts-root", type=Path, default=DEFAULT_ARTIFACTS_ROOT)
    ap.add_argument("--repos-root", type=Path, default=DEFAULT_REPOS_ROOT)
    ap.add_argument("--tests-root", type=Path, default=DEFAULT_TESTS_ROOT)
    ap.add_argument("--cache-file", type=Path, default=DEFAULT_CACHE_FILE)
    ap.add_argument(
        "--ignore-cache",
        action="store_true",
        help="Process all samples even if already present in --cache-file (re-run LLM + docker).",
    )
    ap.add_argument("--samples-type-stats", type=Path, default=DEFAULT_SAMPLES_TYPE_STATS, help="Dir with buggy_method_type_from_*.json for intent labels")

    ap.add_argument("--api-key", type=str, default="", help="API key")
    ap.add_argument("--base-url", type=str, default="", help="OpenAI-compatible base URL (default: OPENAI_BASE_URL)")
    ap.add_argument("--model", type=str, default=DEFAULT_MODEL, help="Model name")
    ap.add_argument("--retries", type=int, default=3, help="LLM retries")
    ap.add_argument("--max-iters", type=int, default=MAX_ITERS_DEFAULT, help="Max gen+run iterations per sample")
    ap.add_argument("--lanes", type=int, default=DEFAULT_LANES, help="Parallel lanes (ThreadPool workers)")

    ap.add_argument("--dry-run", action="store_true", help="Only build sample list and exit (no LLM, no docker, no prompt write)")

    args = ap.parse_args()

    template_path: Path = args.template
    output_path: Path = args.output
    overlap_dir: Path = args.overlap_dir
    perf_dir: Path = args.perf_dir
    extra_perf_dir: Optional[Path] = args.extra_perf_dir
    labels_dir: Path = args.labels_dir
    artifacts_root: Path = args.artifacts_root
    repos_root: Path = args.repos_root
    tests_root: Path = args.tests_root
    cache_file: Path = args.cache_file

    if not template_path.exists():
        raise FileNotFoundError(f"template not found: {template_path}")
    if not overlap_dir.exists():
        raise FileNotFoundError(f"overlap dir not found: {overlap_dir}")
    if not perf_dir.exists():
        raise FileNotFoundError(f"perf dir not found: {perf_dir}")
    if not labels_dir.exists():
        raise FileNotFoundError(f"labels dir not found: {labels_dir}")

    api_key = resolve_api_key(args.api_key)
    base_url = resolve_base_url(args.base_url)
    if not args.dry_run and not api_key:
        raise RuntimeError("Set OPENAI_API_KEY or pass --api-key.")
    if not args.dry_run and not base_url:
        raise RuntimeError("Set OPENAI_BASE_URL or pass --base-url.")

    print("[INFO] loading performance_issues (main + extra for astropy/sympy/xarray)...", file=sys.stderr)
    perf_by_repo = load_performance_issues_by_repo(perf_dir, extra_perf_dir)
    for er in EXTRA_PERF_REPOS:
        n = len(perf_by_repo.get(er, []))
        src = "extra"
        if extra_perf_dir:
            extra_path = resolve_issue_json(extra_perf_dir, er)
            if extra_path is not None:
                src = str(extra_path)
        print(f"[INFO]   {er} slow-exec count: {n} ({src})", file=sys.stderr)

    print("[INFO] loading overlap samples...", file=sys.stderr)
    overlap = load_overlap_samples(overlap_dir)
    print(f"[INFO] overlap samples: {len(overlap)}", file=sys.stderr)

    overlap = merge_overlap_with_extra_slow_repos(overlap, perf_by_repo, EXTRA_PERF_REPOS)
    print(
        f"[INFO] overlap + astropy/sympy/xarray (deduped): {len(overlap)}",
        file=sys.stderr,
    )

    print("[INFO] building joined samples (repo+issue)...", file=sys.stderr)
    samples = build_samples(overlap, perf_by_repo)
    print(f"[INFO] total joined samples: {len(samples)}", file=sys.stderr)

    if not args.dry_run:
        print("[INFO] scanning cache (pre-run dedupe)...", file=sys.stderr)
        scan_and_dedupe_cache(cache_file, phase="initial")

    if not args.ignore_cache:
        cached_keys = load_cached_sample_keys(cache_file)
        before = len(samples)
        samples = [s for s in samples if (s.repo, s.issue_id) not in cached_keys]
        skipped = before - len(samples)
        if skipped:
            print(
                f"[INFO] skipping {skipped} sample(s) already in cache ({cache_file}); "
                "use --ignore-cache to re-run LLM for all.",
                file=sys.stderr,
            )
    else:
        print("[INFO] --ignore-cache: will run LLM for all joined samples.", file=sys.stderr)

    if args.dry_run:
        for s in samples[:20]:
            print(f"- {s.repo} #{s.issue_id}")
        print("[DRY-RUN] stop before LLM/docker/tester_system.txt", file=sys.stderr)
        return

    samples_type_stats_dir: Path = args.samples_type_stats or DEFAULT_SAMPLES_TYPE_STATS
    label_intent_lookup = load_buggy_method_type_labels(samples_type_stats_dir)
    print(f"[INFO] loaded {len(label_intent_lookup)} intent labels from {samples_type_stats_dir}", file=sys.stderr)

    lanes = max(1, int(args.lanes))
    lane_buckets: List[List[Sample]] = [[] for _ in range(lanes)]
    for idx, s in enumerate(sorted(samples, key=lambda x: (x.repo, x.issue_id))):
        lane_buckets[idx % lanes].append(s)

    with ThreadPoolExecutor(max_workers=lanes) as ex:
        futs = []
        for lane_id, lane_samples in enumerate(lane_buckets):
            if not lane_samples:
                continue
            fut = ex.submit(
                lane_worker,
                lane_id,
                lane_samples,
                labels_dir=labels_dir,
                artifacts_root=artifacts_root,
                repos_root=repos_root,
                tests_root=tests_root,
                api_key=api_key,
                base_url=base_url,
                model=args.model,
                retries=args.retries,
                max_iters=args.max_iters,
                cache_file=cache_file,
                label_intent_lookup=label_intent_lookup,
            )
            futs.append(fut)
        for fut in as_completed(futs):
            _ = fut.result()

    print("[INFO] scanning cache (pre-template dedupe)...", file=sys.stderr)
    scan_and_dedupe_cache(cache_file, phase="final")

    fill_tester_system(
        template_path=template_path,
        output_path=output_path,
        cache_file=cache_file,
    )


if __name__ == "__main__":
    main()
