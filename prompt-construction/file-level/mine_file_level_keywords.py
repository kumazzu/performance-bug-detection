#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mine file-level performance keywords into file_auditor_step1_system.txt."""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

_KP_ROOT = Path(__file__).resolve().parent.parent
if str(_KP_ROOT) not in sys.path:
    sys.path.insert(0, str(_KP_ROOT))
from paths import DATASET_KP, DEFAULT_TYPE_STATS_DIR, resolve_api_key, resolve_base_url, resolve_issue_json


def _log(msg: str) -> None:
    """Log a progress line with a timestamp."""
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)

_SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_PERF_DIR = DATASET_KP
DEFAULT_TEMPLATE = _SCRIPT_DIR / "file_auditor_step1_system.txt.base"
DEFAULT_OUTPUT = _SCRIPT_DIR / "file_auditor_step1_system.txt"
DEFAULT_KEYWORDS_CACHE_FILE = _SCRIPT_DIR / "file_level_keywords_cache.json"
DEFAULT_INPUT_CACHE_FILE = _SCRIPT_DIR / "file_level_inputs_cache.json"
DEFAULT_CLUSTER_CACHE_FILE = _SCRIPT_DIR / "file_level_cluster_cache.json"
LLM_INPUT_DIR = _SCRIPT_DIR / "file_level_llm_inputs"

SOFTWARE_STEMS = [
    "Astropy", "Matplotlib", "NumPy", "Pandas", "SciPy",
    "Scikit-Learn", "Seaborn", "SymPy", "Xarray",
]


def norm_software(x: str) -> str:
    return (x or "").strip().lower()


def _norm_token(x: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (x or "").casefold())


def _software_stem_to_norm(stem: str) -> str:
    s = stem.strip()
    if _norm_token(s) == _norm_token("Scikit-Learn"):
        return "sklearn"
    return norm_software(s)


_DEFAULT_TAGS = {
    "astropy": "py39", "matplotlib": "py39", "numpy": "py311", "pandas": "py39",
    "scipy": "py39", "sklearn": "py38", "seaborn": "py38", "sympy": "py39", "xarray": "py39",
}


def _run_docker_image_ls(repo: str) -> List[Tuple[str, str]]:
    cmd = ["docker", "image", "ls", "--format", "{{.Repository}}\t{{.Tag}}"]
    try:
        p = subprocess.run(cmd, check=True, capture_output=True, text=True)
    except Exception:
        return []
    out = []
    for line in (p.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 2:
            continue
        r, t = parts[0].strip(), parts[1].strip()
        if r != repo or not t or t == "<none>":
            continue
        out.append((r, t))
    return out


def _extract_pyver(tag: str) -> Optional[Tuple[int, int]]:
    m = re.fullmatch(r"py(\d+)", tag.strip())
    if not m:
        return None
    n = int(m.group(1))
    if n < 100:
        return (3, n)
    return (n // 100, n % 100)


def find_issue_image(software_key: str, issue_id: int) -> str:
    software_key = norm_software(software_key)
    repo = f"perfbug/{software_key}-{issue_id}-src"
    images = _run_docker_image_ls(repo)
    if images:
        tags = [t for _, t in images]
        default_tag = _DEFAULT_TAGS.get(software_key)
        if default_tag and default_tag in tags:
            return f"{repo}:{default_tag}"
        scored = [(t, _extract_pyver(t)) for t in tags]
        scored = [(t, v) for t, v in scored if v is not None]
        scored.sort(key=lambda x: x[1], reverse=True)
        if scored:
            return f"{repo}:{scored[0][0]}"
        return f"{repo}:{tags[0]}"
    tag = _DEFAULT_TAGS.get(software_key, "py39")
    return f"{repo}:{tag}"


def repo_root_in_container(software_key: str) -> str:
    return f"/{norm_software(software_key)}-pre"


def conda_env_in_container(software_key: str) -> str:
    return f"{norm_software(software_key)}-pre"


@dataclass
class ContainerHandle:
    name: str
    image: str


def start_container(image: str, mounts: Optional[Dict[Path, str]] = None) -> ContainerHandle:
    mounts = mounts or {}
    name = f"perf-auditor-{uuid.uuid4().hex[:12]}"
    cmd = ["docker", "run", "-d", "--rm", "--name", name]
    for host_p, cont_p in mounts.items():
        host_p = Path(host_p).resolve()
        host_p.mkdir(parents=True, exist_ok=True)
        cmd += ["-v", f"{host_p}:{cont_p}"]
    cmd += [image, "sleep", "infinity"]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"docker run failed: {p.stderr}")
    return ContainerHandle(name=name, image=image)


def stop_container(h: ContainerHandle) -> None:
    subprocess.run(["docker", "stop", h.name], capture_output=True, check=False)


def exec_bash(h: ContainerHandle, bash_cmd: str, check: bool = True, log_stdout: bool = True) -> str:
    p = subprocess.run(
        ["docker", "exec", h.name, "bash", "-lc", bash_cmd],
        capture_output=True,
        text=True,
    )
    if p.stderr:
        print(p.stderr, file=sys.stderr)
    if check and p.returncode != 0:
        raise RuntimeError(f"exec failed: {p.stderr}")
    if log_stdout and p.stdout:
        print(p.stdout, file=sys.stdout)
    return p.stdout or ""


def read_text_file_optional(h: ContainerHandle, conda_env: str, abs_path: str) -> Optional[str]:
    py = "\n".join([
        "import json",
        "from pathlib import Path",
        f"p = Path({abs_path!r})",
        "print(json.dumps({'ok': p.exists(), 'text': p.read_text(encoding='utf-8', errors='replace') if p.exists() else ''}))",
    ])
    cmd = "\n".join([
        "set -e",
        "source $(conda info --base)/etc/profile.d/conda.sh",
        f"conda activate {conda_env}",
        "cd /",
        "PYTHONPATH= PYTHONNOUSERSITE=1 python - <<'PY'",
        py,
        "PY",
    ])
    out = exec_bash(h, cmd, check=True, log_stdout=False).strip()
    try:
        obj = json.loads(out)
        if isinstance(obj, dict) and obj.get("ok") is True:
            return str(obj.get("text", ""))
    except Exception:
        pass
    return None


def _is_test_like_path(p: str) -> bool:
    s = (p or "").replace("\\", "/").lower()
    if not s:
        return False
    if "/tests/" in s or "/test/" in s or "/testing/" in s:
        return True
    base = s.rsplit("/", 1)[-1]
    if base.startswith("test_") or base.endswith("_test.py") or base.endswith("tests.py"):
        return True
    return False


def _is_benchmark_or_asv_path(p: str) -> bool:
    s = (p or "").replace("\\", "/").lower()
    if not s:
        return False
    if "/benchmark" in s or "/benchmarks" in s or "/bench/" in s or "/asv" in s or "/asv_bench" in s:
        return True
    if s.endswith("/benchmark") or s.endswith("/benchmarks") or s.endswith("/bench") or s.endswith("/asv") or s.endswith("/asv_bench"):
        return True
    base = s.rsplit("/", 1)[-1]
    if base.startswith("bench_") or base.startswith("asv_"):
        return True
    return False


def filter_change_files(change_files: Iterable[str], max_items: int = 8) -> List[str]:
    out: List[str] = []
    deferred_tests: List[str] = []
    valid_suffixes = (".py", ".pyx", ".pxi", ".pxd", ".c", ".cc", ".cpp", ".h", ".hpp", ".c.src", ".h.src")
    skip_dirs = ["docs/", "doc/", "bench", "benchmark", "asv", "examples/", "example/"]
    for f in change_files:
        f = str(f).strip().lstrip("/")
        if not f:
            continue
        low = f.lower().replace("\\", "/")
        if any(x in low for x in skip_dirs):
            continue
        if not low.endswith(valid_suffixes):
            continue
        if _is_test_like_path(low):
            deferred_tests.append(f)
            continue
        out.append(f)
        if len(out) >= max_items:
            return out
    if not out and deferred_tests:
        out = deferred_tests[:max_items]
    return out


def _extract_docstring(node: ast.AST) -> Optional[str]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        doc = ast.get_docstring(node, clean=False)
        if doc:
            return doc.strip()
    return None


def _extract_comments_around(lines: List[str], start_line: int, end_line: int) -> List[str]:
    comments: List[str] = []
    for i in range(max(0, start_line - 6), start_line - 1):
        if i < len(lines):
            line = lines[i].strip()
            if line.startswith("#") or line.startswith("//") or line.startswith("/*") or line.startswith("*"):
                comments.append(line)
    if start_line > 0 and start_line <= len(lines):
        line = lines[start_line - 1]
        if "#" in line:
            part = line.split("#", 1)[1].strip()
            if part:
                comments.append(f"# {part}")
        if "//" in line:
            part = line.split("//", 1)[1].strip()
            if part:
                comments.append(f"// {part}")
    body_end = min(start_line + 20, end_line)
    for i in range(start_line, body_end):
        if i < len(lines):
            stripped = lines[i].strip()
            if stripped.startswith("#") or stripped.startswith("//"):
                if not stripped.startswith("#!") and not stripped.startswith("# -*-"):
                    comments.append(lines[i].rstrip())
    return comments


def _extract_leading_comment_block(lines: List[str], start_line: int, max_lookback: int = 30) -> List[str]:
    if start_line < 1:
        return []
    out: List[str] = []
    i = start_line - 2
    start_i = max(-1, i - max_lookback)

    def _is_comment(s: str) -> bool:
        ss = (s or "").lstrip()
        return ss.startswith("#") or ss.startswith("//") or ss.startswith("/*") or ss.startswith("*") or ss.endswith("*/")

    while i > start_i:
        raw = lines[i] if 0 <= i < len(lines) else ""
        if not raw.strip():
            break
        if not _is_comment(raw):
            break
        out.append(raw.rstrip())
        i -= 1
    out.reverse()
    return out


def _extract_file_docstring(file_text: str) -> str:
    if not file_text:
        return ""
    try:
        tree = ast.parse(file_text)
        doc = ast.get_docstring(tree, clean=False)
        if doc:
            return doc.strip()
    except Exception:
        pass
    lines = file_text.splitlines()[:50]
    text_start = "\n".join(lines)
    m = re.search(r'/\*.*?\*/', text_start, re.DOTALL)
    if m:
        return m.group(0)[2:-2].strip()
    return ""


def _extract_file_comments(file_text: str, max_lines: int = 200) -> List[str]:
    if not file_text:
        return []
    lines = file_text.splitlines()
    comments: List[str] = []
    max_scan = min(max_lines, len(lines))
    pat_def = re.compile(r'^\s*(def|class|async\s+def)\s+')
    for i in range(max_scan):
        line = lines[i]
        stripped = line.strip()
        if '/*' in line:
            end = line.find('*/')
            if end != -1:
                comments.append(line[line.find('/*'):end+2])
            continue
        if stripped.startswith('#'):
            if i + 1 < len(lines):
                next_ = next((lines[j] for j in range(i+1, min(i+3, len(lines))) if lines[j].strip()), "")
                if next_ and pat_def.match(next_):
                    continue
            comments.append(line.rstrip())
            continue
        if '//' in line:
            comments.append(line[line.find('//'):].rstrip())
    return comments


def _get_qualified_name(node: ast.FunctionDef | ast.AsyncFunctionDef, tree: ast.AST) -> str:
    for parent in ast.walk(tree):
        if isinstance(parent, ast.ClassDef):
            for item in parent.body:
                if item == node:
                    return f"{parent.name}.{node.name}"
    return node.name


def summarize_file_functions(file_text: str) -> Dict[str, Any]:
    """Extract the file docstring, comments, classes, and functions. Non-Python files return file-level fields only."""
    lines = file_text.splitlines()
    functions: List[Dict[str, Any]] = []
    classes: List[Dict[str, Any]] = []
    file_docstring = _extract_file_docstring(file_text)
    file_comments = _extract_file_comments(file_text, max_lines=200)

    try:
        tree = ast.parse(file_text)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                doc = _extract_docstring(node)
                comments = _extract_comments_around(lines, node.lineno, getattr(node, "end_lineno", node.lineno))
                sig = lines[node.lineno - 1] if 0 < node.lineno <= len(lines) else ""
                name = _get_qualified_name(node, tree)
                functions.append({
                    "name": name,
                    "signature": sig.strip(),
                    "docstring": doc or "",
                    "comments": comments,
                    "line_range": [node.lineno, getattr(node, "end_lineno", node.lineno)],
                })
            elif isinstance(node, ast.AsyncFunctionDef):
                doc = _extract_docstring(node)
                comments = _extract_comments_around(lines, node.lineno, getattr(node, "end_lineno", node.lineno))
                sig = lines[node.lineno - 1] if 0 < node.lineno <= len(lines) else ""
                name = _get_qualified_name(node, tree)
                functions.append({
                    "name": name,
                    "signature": sig.strip(),
                    "docstring": doc or "",
                    "comments": comments,
                    "line_range": [node.lineno, getattr(node, "end_lineno", node.lineno)],
                })
            elif isinstance(node, ast.ClassDef):
                doc = _extract_docstring(node)
                comments = _extract_comments_around(lines, node.lineno, getattr(node, "end_lineno", node.lineno))
                leading = _extract_leading_comment_block(lines, node.lineno)
                sig = lines[node.lineno - 1] if 0 < node.lineno <= len(lines) else ""
                classes.append({
                    "name": node.name,
                    "signature": sig.strip(),
                    "docstring": doc or "",
                    "comments": comments,
                    "leading_comments": leading,
                    "line_range": [node.lineno, getattr(node, "end_lineno", node.lineno)],
                })
        result: Dict[str, Any] = {"functions": functions, "classes": classes}
        if file_docstring:
            result["file_docstring"] = file_docstring
        if file_comments:
            result["file_comments"] = file_comments
        return result
    except Exception:
        result = {"functions": [], "classes": []}
        if file_docstring:
            result["file_docstring"] = file_docstring
        if file_comments:
            result["file_comments"] = file_comments
        return result


def load_performance_issues(perf_dir: Path) -> Dict[str, List[Dict[str, Any]]]:
    result: Dict[str, List[Dict[str, Any]]] = {}
    for stem in SOFTWARE_STEMS:
        path = resolve_issue_json(perf_dir, stem)
        if path is None:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            records = [r for r in (data if isinstance(data, list) else data.get("records", data.get("data", []))) if isinstance(r, dict)]
            result[_software_stem_to_norm(stem)] = records
        except Exception as e:
            print(f"Warning: failed to load {path}: {e}")
    return result


def load_buggy_method_types(type_stats_dir: Path) -> Dict[Tuple[str, int], Dict[str, str]]:
    result: Dict[Tuple[str, int], Dict[str, str]] = {}
    for stem in SOFTWARE_STEMS:
        path = type_stats_dir / f"buggy_method_type_from_{stem}.json"
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            for r in (data if isinstance(data, list) else []):
                if not isinstance(r, dict):
                    continue
                issue_id = r.get("issue id") or r.get("issue_id")
                if issue_id is None:
                    continue
                try:
                    issue_id = int(issue_id)
                except (TypeError, ValueError):
                    continue
                sw = (r.get("software name") or stem or "").strip()
                key = (_software_stem_to_norm(sw), issue_id)
                result[key] = {
                    "set": (r.get("set") or "test").strip().lower(),
                    "buggy method type": (r.get("buggy method type") or "others").strip(),
                }
        except Exception as e:
            print(f"Warning: failed to load {path}: {e}")
    return result


def build_gen_set_and_step_samples(
    perf_by_sw: Dict[str, List[Dict[str, Any]]],
    type_by_key: Dict[Tuple[str, int], Dict[str, str]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    step2, step3, step4 = [], [], []
    for sw_key, records in perf_by_sw.items():
        for rec in records:
            issue_id = rec.get("issue id") or rec.get("issue_id")
            if issue_id is None:
                continue
            try:
                issue_id = int(issue_id)
            except (TypeError, ValueError):
                continue
            key = (sw_key, issue_id)
            meta = type_by_key.get(key)
            if not meta or meta.get("set") != "gen":
                continue
            bmt = (meta.get("buggy method type") or "").strip().lower()
            sample = {**rec, "software_key": sw_key, "issue_id": issue_id, "buggy_method_type": bmt}
            step2.append(sample)
            if "route-split" in bmt or bmt == "route-split":
                step3.append(sample)
            if "hot data-path" in bmt or bmt == "hot data-path":
                step4.append(sample)
    return step2, step3, step4


def get_file_level_input_for_issue(
    software_key: str,
    issue_id: int,
    record: Dict[str, Any],
    no_docker: bool,
    max_change_files: int = 8,
) -> Optional[Dict[str, Any]]:
    """Read change files from the Docker image and extract names, comments, and docs."""
    if no_docker:
        return None
    change_files = record.get("change file") or record.get("change_files") or []
    files = filter_change_files(change_files, max_items=max_change_files)
    if not files:
        return None
    try:
        image = find_issue_image(software_key, issue_id)
        _log(f"  Starting Docker image: {software_key}/{issue_id} ({image})")
        h = start_container(image, mounts={})
        _log(f"  Started Docker image: {software_key}/{issue_id}")
    except Exception as e:
        _log(f"  Warning: container start failed for {software_key}/{issue_id}: {e}")
        return None
    try:
        repo_root = repo_root_in_container(software_key)
        conda_env = conda_env_in_container(software_key)
        files_summary: List[Dict[str, Any]] = []
        for file_path in files:
            if _is_test_like_path(file_path) or _is_benchmark_or_asv_path(file_path):
                continue
            abs_path = str(Path(repo_root) / file_path)
            file_text = read_text_file_optional(h, conda_env, abs_path)
            if file_text is None:
                continue
            try:
                extracted = summarize_file_functions(file_text)
                extracted["file"] = file_path
                files_summary.append(extracted)
            except Exception:
                continue
        if not files_summary:
            return None
        directory = str(Path(files_summary[0]["file"]).parent) if files_summary[0]["file"] else ""
        return {"directory": directory, "files": files_summary}
    finally:
        try:
            stop_container(h)
        except Exception:
            pass


def _truncate(s: str, _max_len: int = 0) -> str:
    return (s or "").strip()


def _format_file_level_summary(files_payload: Optional[Dict[str, Any]]) -> str:
    if not files_payload:
        return "(no file-level input)"
    files = files_payload.get("files") or []
    parts = []
    for f in files[:12]:
        path = f.get("file", "")
        fd = f.get("file_docstring", "")
        fc = f.get("file_comments") or []
        classes = f.get("classes") or []
        funcs = f.get("functions") or []
        parts.append(f"File: {path}")
        if fd:
            parts.append(f"  file_docstring: {fd}")
        if fc:
            parts.append(f"  file_comments: {' '.join(fc)}")
        for c in classes[:5]:
            name = c.get("name", "")
            doc = c.get("docstring", "")
            leading = c.get("leading_comments") or []
            comments = c.get("comments") or []
            parts.append(f"  class {name}: {doc}")
            if leading:
                parts.append(f"    class_leading_comments: {' '.join(leading)}")
            if comments:
                parts.append(f"    class_comments: {' '.join(comments)}")
        for fn in funcs[:10]:
            name = fn.get("name", "")
            sig = fn.get("signature", "")
            doc = fn.get("docstring", "")
            comments = fn.get("comments") or []
            parts.append(f"  fn {name} | {sig}: {doc}")
            if comments:
                parts.append(f"    fn_comments: {' '.join(comments)}")
    return "\n".join(parts) if parts else "(empty)"


def _format_one_sample(sample: Dict[str, Any], file_level: Optional[Dict[str, Any]]) -> str:
    sw = sample.get("software name", sample.get("software_key", ""))
    return (
        f"[{sw} issue #{sample.get('issue_id', '')}]\n"
        f"Title: {sample.get('issue title', '')}\n"
        f"Description: {_truncate(sample.get('issue description', ''))}\n"
        f"Commit: {_truncate(sample.get('commit message', ''))}\n"
        f"Code diff:\n{_truncate(sample.get('code diff', ''))}\n"
        f"File-level signals:\n{_format_file_level_summary(file_level)}\n"
    )


def _save_sample_llm_input(
    software_key: str,
    issue_id: int,
    text: str,
    force_refresh: bool = False,
) -> str:
    """Cache one sample's LLM input and reuse it unless force_refresh is set."""
    software_key = (software_key or "").strip()
    if not software_key or not issue_id:
        return text
    try:
        LLM_INPUT_DIR.mkdir(parents=True, exist_ok=True)
        fname = f"{software_key}_{issue_id}.txt"
        path = LLM_INPUT_DIR / fname
        if path.exists() and not force_refresh:
            try:
                return path.read_text(encoding="utf-8")
            except Exception:
                pass
        path.write_text(text, encoding="utf-8")
    except Exception:
        return text
    return text


def _call_llm(client: Any, model: str, system: str, user: str, timeout_s: int = 120) -> str:
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=0.0,
            extra_body={"reasoning": {"effort": "high"}},
            timeout=timeout_s,
        )
    except Exception as e:
        print(f"LLM call failed: {e}", file=sys.stderr)
        return ""
    if not resp or not getattr(resp, "choices", None):
        return ""
    content = (getattr(resp.choices[0].message, "content", None) or "").strip()
    return content


def _cluster_keywords(client: Any, model: str, keywords_flat: List[str], timeout_s: int) -> str:
    kw_str = " / ".join(keywords_flat[:50])
    system = (
        "You are a taxonomy assistant. Given a list of performance-related keywords, "
        "group them into 5–8 semantic categories. Output ONLY the result in this exact format, "
        "one category per line, no other text:\n  - **category name**: kw1 / kw2 / kw3\n"
        "Use short category names. Do not output any reasoning."
    )
    user = f"Keywords to cluster:\n{kw_str}\n\nOutput the categorized list in the format above only."
    out = _call_llm(client, model, system, user, timeout_s=timeout_s)
    return out.strip() if out else kw_str


def _mine_step_keywords(
    client: Any,
    model: str,
    samples: List[Dict[str, Any]],
    file_level_by_key: Dict[Tuple[str, int], Optional[Dict[str, Any]]],
    step_name: str,
    instruction: str,
    max_samples_per_request: int,
    timeout_s: int,
    *,
    force_refresh: bool = False,
) -> Tuple[str, str]:
    """Return the raw LLM reply and the parsed keyword string."""
    if not samples:
        return "  - (no samples)", "  - (no samples)"
    parts = []
    for s in samples[:max_samples_per_request]:
        key = (s.get("software_key", ""), s.get("issue_id", 0))
        fl = file_level_by_key.get(key)
        text = _format_one_sample(s, fl)
        sw = (s.get("software_key") or "").strip()
        try:
            issue_id = int(s.get("issue_id", 0) or 0)
        except Exception:
            issue_id = 0
        text = _save_sample_llm_input(sw, issue_id, text, force_refresh=force_refresh)
        parts.append(text)
    user = (
        f"You are given {len(parts)} performance bug samples. Each sample includes file-level signals: **file names, function names, class names, comments, and docstrings** from the change files.\n\n"
        f"{instruction}\n\n"
        "RULES: (1) Output ONLY single words (one word per keyword), separated by ' / '. No phrases, no API names (unless extremely common e.g. imshow). "
        "(2) Each word MUST be extracted from the file-level signals above (function names, comments, docstrings)—do not invent. "
        "(3) Words should indicate functionality that is often performance-sensitive. At most 10 words. No explanations."
        f"\nSamples:\n\n" + "\n---\n".join(parts)
    )
    system = "Output only single words as keywords. No phrases, no multi-word terms. Words must come from file/function/class names, comments, or docstrings in the input. No reasoning."
    raw = _call_llm(client, model, system, user, timeout_s=timeout_s)
    if not raw:
        return "", "  - (no keywords)"
    unique = _parse_keywords_lines(raw, max_keywords=10)
    processed = "  - " + " / ".join(unique) if unique else "  - (no keywords)"
    return raw, processed


def _parse_keywords_lines(raw: str, max_keywords: int) -> List[str]:
    """Parse up to max_keywords keywords from the raw LLM output."""
    keywords: List[str] = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "**" in line and ":" in line:
            idx = line.find(":", line.find("**"))
            if idx != -1:
                line = line[idx + 1 :].strip()
        for part in re.split(r"\s*/\s*", line):
            part = part.strip()
            if not part or len(part) <= 1:
                continue
            if " " in part:
                subwords = [w.strip() for w in re.split(r"[\s\-_]+", part) if len(w.strip()) > 1]
                part = max(subwords, key=len) if subwords else (part.split()[0] if part.split() else part)
            if part and len(part) > 1:
                keywords.append(part)
    _skip = {"-", "—", " - ", " -", ""}
    seen: set = set()
    unique: List[str] = []
    for k in keywords:
        k = (k or "").strip()
        if not k or k in _skip or len(k) <= 1:
            continue
        k_low = k.lower()
        if k_low not in seen:
            seen.add(k_low)
            unique.append(k)
        if len(unique) >= max_keywords:
            break
    return unique


def _estimate_tokens(text: str) -> int:
    """Approximate token count as one token per four characters."""
    if not text:
        return 0
    return max(1, len(text) // 4)


def _build_token_batches(
    items: List[Tuple[Tuple[str, int], str]],
    max_tokens: int,
) -> List[List[Tuple[Tuple[str, int], str]]]:
    """Split items into batches that stay under max_tokens."""
    if not items:
        return []

    def total_tokens(sub: List[Tuple[Tuple[str, int], str]]) -> int:
        return sum(_estimate_tokens(t) for _, t in sub)

    batches: List[List[Tuple[Tuple[str, int], str]]] = []

    def _split(sub: List[Tuple[Tuple[str, int], str]]) -> None:
        if not sub:
            return
        if len(sub) == 1 or total_tokens(sub) <= max_tokens:
            batches.append(sub)
            return
        mid = len(sub) // 2
        _split(sub[:mid])
        _split(sub[mid:])

    _split(items)
    return batches


def make_openai_client(api_key: str, base_url: str, timeout_s: int = 600) -> Any:
    try:
        from openai import OpenAI
    except ImportError as e:
        raise RuntimeError("pip install openai") from e
    return OpenAI(api_key=api_key, base_url=base_url.rstrip("/"), timeout=timeout_s)


def _keywords_for_cache(s: str) -> str:
    """Store keywords separated by ' / ', with no leading dash."""
    s = (s or "").strip()
    s = re.sub(r"^(\s*-\s*)+", "", s).strip()
    return s


def _save_keywords_cache(
    cache_path: Path,
    step2_keywords: str,
    step3_keywords: str,
    step4_keywords: str,
    meta: Optional[Dict[str, Any]] = None,
    step2_llm_raw_batches: Optional[List[str]] = None,
    step3_llm_raw_batches: Optional[List[str]] = None,
    step4_llm_raw_batches: Optional[List[str]] = None,
) -> None:
    """Write the Step 2/3/4 keyword cache."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache: Dict[str, Any] = {
        "step2_keywords": step2_keywords,
        "step3_keywords": _keywords_for_cache(step3_keywords),
        "step4_keywords": _keywords_for_cache(step4_keywords),
        "meta": meta or {},
    }
    if step2_llm_raw_batches is not None:
        cache["step2_llm_raw_batches"] = step2_llm_raw_batches
    if step3_llm_raw_batches is not None:
        cache["step3_llm_raw_batches"] = step3_llm_raw_batches
    if step4_llm_raw_batches is not None:
        cache["step4_llm_raw_batches"] = step4_llm_raw_batches
    cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Mine file-level performance keywords")
    p.add_argument("--perf-dir", type=Path, default=DEFAULT_PERF_DIR, help="issue JSON directory (default: dataset/knowledge-preparation)")
    p.add_argument("--type-stats-dir", type=Path, default=DEFAULT_TYPE_STATS_DIR, help="directory of buggy_method_type_from_*.json")
    p.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE, help=".base template path")
    p.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="write file_auditor_step1_system.txt")
    p.add_argument("--cache-file", type=Path, default=DEFAULT_KEYWORDS_CACHE_FILE, help="keyword cache JSON")
    p.add_argument("--input-cache-file", type=Path, default=DEFAULT_INPUT_CACHE_FILE, help="file-level input cache JSON")
    p.add_argument("--cluster-cache-file", type=Path, default=DEFAULT_CLUSTER_CACHE_FILE, help="Step 2 cluster cache JSON")
    p.add_argument("--no-docker", action="store_true", help="do not read change files from Docker (no file-level input)")
    p.add_argument("--no-llm", action="store_true", help="do not call the LLM; write system.txt from the cache")
    p.add_argument("--api-key", type=str, default="", help="API key (default: OPENAI_API_KEY)")
    p.add_argument("--base-url", type=str, default="", help="API base URL (default: OPENAI_BASE_URL)")
    p.add_argument("--model", type=str, default="DeepSeek-V4-Flash", help="model name")
    p.add_argument("--force-refresh", action="store_true", help="ignore the cache and mine again")
    p.add_argument("--max-change-files", type=int, default=8, help="max change files per issue")
    p.add_argument("--parallel-workers", type=int, default=5, help="parallel workers for reading file-level input from Docker (default: 5)")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    api_key = resolve_api_key(args.api_key)
    base_url = resolve_base_url(args.base_url)
    if not args.perf_dir.exists():
        print(f"Error: perf dir not found: {args.perf_dir}")
        sys.exit(1)
    if not args.type_stats_dir.exists():
        print(f"Error: type-stats dir not found: {args.type_stats_dir}")
        sys.exit(1)

    _log("Loading performance issues and buggy method types...")
    perf_by_sw = load_performance_issues(args.perf_dir)
    type_by_key = load_buggy_method_types(args.type_stats_dir)
    step2_samples, step3_samples, step4_samples = build_gen_set_and_step_samples(perf_by_sw, type_by_key)
    _log(f"Gen set: Step2={len(step2_samples)}, Step3={len(step3_samples)}, Step4={len(step4_samples)}")

    keywords_cache_path = args.cache_file.resolve()
    input_cache_path = args.input_cache_file.resolve()
    cluster_cache_path = args.cluster_cache_file.resolve()
    _log(f"Keywords cache: {keywords_cache_path}")
    _log(f"Input cache: {input_cache_path}")
    _log(f"Cluster cache: {cluster_cache_path}")

    cache_keywords: Dict[str, Any] = {}
    cache_inputs: Dict[str, Any] = {}
    cache_cluster: Dict[str, Any] = {}

    if keywords_cache_path.exists() and not args.force_refresh:
        try:
            cache_keywords = json.loads(keywords_cache_path.read_text(encoding="utf-8"))
            _log(f"Loaded keywords cache: {keywords_cache_path}")
        except Exception as e:
            _log(f"Warning: keywords cache load failed: {e}")

    if input_cache_path.exists() and not args.force_refresh:
        try:
            cache_inputs = json.loads(input_cache_path.read_text(encoding="utf-8"))
            _log(f"Loaded input cache: {input_cache_path}")
        except Exception as e:
            _log(f"Warning: input cache load failed: {e}")

    if cluster_cache_path.exists() and not args.force_refresh:
        try:
            cache_cluster = json.loads(cluster_cache_path.read_text(encoding="utf-8"))
            _log(f"Loaded cluster cache: {cluster_cache_path}")
        except Exception as e:
            _log(f"Warning: cluster cache load failed: {e}")

    step2_kw = cache_keywords.get("step2_keywords", "")
    step3_kw = cache_keywords.get("step3_keywords", "")
    step4_kw = cache_keywords.get("step4_keywords", "")
    step2_llm_raw_list: List[str] = list(cache_keywords.get("step2_llm_raw_batches") or [])
    step3_llm_raw_list: List[str] = list(cache_keywords.get("step3_llm_raw_batches") or [])
    step4_llm_raw_list: List[str] = list(cache_keywords.get("step4_llm_raw_batches") or [])
    meta = dict(cache_keywords.get("meta") or {})

    step2_cluster_labels: List[str] = list(cache_cluster.get("step2_cluster_labels") or [])
    step2_sample_to_cluster_cache: Dict[str, str] = dict(cache_cluster.get("step2_sample_to_cluster") or {})
    step2_cluster_keywords_cache: Dict[str, str] = dict(cache_cluster.get("step2_cluster_keywords") or {})
    step2_cluster_labels_llm_raw: List[str] = list(cache_cluster.get("step2_cluster_labels_llm_raw_batches") or [])
    step2_cluster_assign_llm_raw: List[str] = list(cache_cluster.get("step2_cluster_assign_llm_raw_batches") or [])
    step2_cluster_keywords_llm_raw: List[str] = list(cache_cluster.get("step2_cluster_keywords_llm_raw_batches") or [])

    file_level_inputs_cache: Dict[str, Any] = dict(cache_inputs.get("file_level_inputs") or {})
    meta.setdefault("step2_n", len(step2_samples))
    meta.setdefault("step3_n", len(step3_samples))
    meta.setdefault("step4_n", len(step4_samples))

    need_llm = not args.no_llm and (args.force_refresh or not (step2_kw and step3_kw and step4_kw))
    if need_llm:
        if not api_key:
            print("Error: set OPENAI_API_KEY or pass --api-key")
            sys.exit(1)
        if not base_url:
            print("Error: set OPENAI_BASE_URL or pass --base-url")
            sys.exit(1)
        client = make_openai_client(api_key, base_url, timeout_s=600)
        file_level_by_key: Dict[Tuple[str, int], Optional[Dict[str, Any]]] = {}
        for sid, fl in file_level_inputs_cache.items():
            try:
                sw, iid_str = sid.split("#", 1)
                iid = int(iid_str)
            except Exception:
                continue
            file_level_by_key[(sw, iid)] = fl
        seen_keys: set = set()
        tasks: List[Tuple[Tuple[str, int], Dict[str, Any]]] = []
        for s in step2_samples:
            key = (s.get("software_key", ""), s.get("issue_id", 0))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            tasks.append((key, s))
        step3_by_key = {(s.get("software_key", ""), s.get("issue_id", 0)): s for s in step3_samples}
        step4_by_key = {(s.get("software_key", ""), s.get("issue_id", 0)): s for s in step4_samples}
        batch_size = 5
        batches = [tasks[i : i + batch_size] for i in range(0, len(tasks), batch_size)]
        total_batches = len(batches)
        _log(f"Collect 5 → call LLM → write cache; total {len(tasks)} issues, {total_batches} batches.")
        timeout_s = 600

        for batch_idx, batch in enumerate(batches):
            chunk_keys = [k for k, _ in batch]
            batch_to_fetch = [
                (key, sample) for key, sample in batch
                if args.force_refresh or key not in file_level_by_key
            ]
            _log(
                f"Batch {batch_idx + 1}/{total_batches}: collecting file-level for "
                f"{len(batch_to_fetch)} issues: {chunk_keys[0][0]}/{chunk_keys[0][1]} ..."
            )
            if not batch_to_fetch:
                meta["last_updated"] = datetime.now(timezone.utc).isoformat()
                meta["last_updated_step"] = f"batch{batch_idx + 1}"
                meta["file_level_count"] = len(file_level_by_key)
                cache_keywords["meta"] = meta
                keywords_cache_path.parent.mkdir(parents=True, exist_ok=True)
                keywords_cache_path.write_text(
                    json.dumps(cache_keywords, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                time.sleep(0.5)
                continue

            with ThreadPoolExecutor(max_workers=len(batch_to_fetch)) as executor:
                future_to_key = {
                    executor.submit(
                        get_file_level_input_for_issue,
                        key[0], key[1], sample, args.no_docker, args.max_change_files,
                    ): key
                    for key, sample in batch_to_fetch
                }
                for future in as_completed(future_to_key):
                    key = future_to_key[future]
                    try:
                        fl = future.result()
                        file_level_by_key[key] = fl
                        sid = f"{key[0]}#{key[1]}"
                        file_level_inputs_cache[sid] = fl
                        cache_inputs["file_level_inputs"] = file_level_inputs_cache
                        input_cache_path.parent.mkdir(parents=True, exist_ok=True)
                        input_cache_path.write_text(
                            json.dumps(cache_inputs, ensure_ascii=False, indent=2),
                            encoding="utf-8",
                        )
                        _log(f"  Input cache updated for {sid}")
                    except Exception as e:
                        _log(f"  File-level fetch failed for {key[0]}/{key[1]}: {e}")
                        file_level_by_key[key] = None

            meta["last_updated"] = datetime.now(timezone.utc).isoformat()
            meta["last_updated_step"] = f"batch{batch_idx + 1}"
            meta["file_level_count"] = len(file_level_by_key)
            time.sleep(0.5)

        def _sample_key(s: Dict[str, Any]) -> Tuple[str, int]:
            return (s.get("software_key", ""), int(s.get("issue_id", 0) or 0))

        def _sample_id_str(key: Tuple[str, int]) -> str:
            return f"{key[0]}#{key[1]}"

        items_for_step2: List[Tuple[Tuple[str, int], str]] = []
        for s in step2_samples:
            key = _sample_key(s)
            fl = file_level_by_key.get(key)
            text = _format_one_sample(s, fl)
            text = _save_sample_llm_input(key[0], key[1], text, force_refresh=args.force_refresh)
            items_for_step2.append((key, text))

        need_step2_cluster = args.force_refresh or not (
            step2_cluster_labels and step2_sample_to_cluster_cache and step2_cluster_keywords_cache
        )

        if need_step2_cluster and items_for_step2:
            _log("Step2: mining cluster labels from all samples...")
            max_tokens_per_batch = 300000
            batches_for_labels = _build_token_batches(items_for_step2, max_tokens=max_tokens_per_batch)
            cluster_labels_set: Dict[str, None] = {}

            for bi, batch_items in enumerate(batches_for_labels):
                sample_texts = [t for _, t in batch_items]
                user = (
                    "You will see multiple performance bug samples. "
                    "Each sample includes issue title, issue description, commit message, code diff, and file-level signals "
                    "(file names, class/function names, comments, and docstrings).\n\n"
                    "Task: Propose fewer than 10 cluster labels that semantically group buggy files by their behavior or role. "
                    "Each label should be a single English word if possible (short phrase only when truly necessary) that "
                    "captures a distinctive type of performance-sensitive file (e.g., 'indexing', 'resampling', 'io', 'parsing').\n\n"
                    "Output format: one cluster per line, exactly in the form:\n"
                    "- label: short one-line description\n\n"
                    "Do not output any other text.\n\n"
                    "Samples:\n\n"
                    + "\n===== SAMPLE SEPARATOR =====\n".join(sample_texts)
                )
                system = (
                    "You are a deep reasoning assistant for performance bugs. "
                    "Given many samples, you must propose a small set of high-level cluster labels (<10) that describe "
                    "typical kinds of buggy files. Output only lines of the form '- label: description'."
                )
                raw = _call_llm(client, args.model, system, user, timeout_s=timeout_s)
                if raw:
                    step2_cluster_labels_llm_raw.append(raw)
                for line in (raw or "").splitlines():
                    line = line.strip()
                    if not line or not line.startswith("-"):
                        continue
                    m = re.match(r"^-\s*([^:]+):", line)
                    if not m:
                        continue
                    label = m.group(1).strip()
                    if not label:
                        continue
                    low = label.lower()
                    if low not in cluster_labels_set:
                        cluster_labels_set[low] = label
                    if len(cluster_labels_set) >= 10:
                        break
                if len(cluster_labels_set) >= 10:
                    break

            step2_cluster_labels = list(cluster_labels_set.values())
            _log(f"Step2: mined {len(step2_cluster_labels)} cluster labels.")

            cache_cluster["step2_cluster_labels"] = step2_cluster_labels
            cache_cluster["step2_cluster_labels_llm_raw_batches"] = step2_cluster_labels_llm_raw
            cluster_cache_path.parent.mkdir(parents=True, exist_ok=True)
            cluster_cache_path.write_text(
                json.dumps(cache_cluster, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            if step2_cluster_labels:
                _log("Step2: assigning samples to clusters...")
                labels_repr = ", ".join(step2_cluster_labels)
                sample_to_cluster: Dict[str, str] = {}
                for bi, batch_items in enumerate(batches_for_labels):
                    lines = []
                    for key, text in batch_items:
                        sid = _sample_id_str(key)
                        lines.append(f"Sample {sid}:\n{text}")
                    user = (
                        "You are given performance bug samples and a fixed list of cluster labels.\n\n"
                        f"Cluster labels: [{labels_repr}]\n\n"
                        "For each sample, choose exactly ONE best-fitting label from this list. "
                        "Output format: one per line, exactly 'sample_id -> label', where sample_id is the id after 'Sample ' (e.g. astropy#123).\n"
                        "Do not output any explanations.\n\n"
                        "Samples:\n\n" + "\n===== SAMPLE SEPARATOR =====\n".join(lines)
                    )
                    system = (
                        "You are a semantic clustering assistant for performance bugs. "
                        "Assign each sample to exactly one of the provided labels. "
                        "Output only mapping lines in the form 'sample_id -> label'."
                    )
                    raw = _call_llm(client, args.model, system, user, timeout_s=timeout_s)
                    if raw:
                        step2_cluster_assign_llm_raw.append(raw)
                    for line in (raw or "").splitlines():
                        line = line.strip()
                        if "->" not in line:
                            continue
                        parts = [p.strip() for p in line.split("->", 1)]
                        if len(parts) != 2:
                            continue
                        sid, label = parts
                        if not sid or not label:
                            continue
                        if label not in step2_cluster_labels:
                            continue
                        sample_to_cluster[sid] = label

                step2_sample_to_cluster_cache = sample_to_cluster

                cache_cluster["step2_sample_to_cluster"] = step2_sample_to_cluster_cache
                cache_cluster["step2_cluster_assign_llm_raw_batches"] = step2_cluster_assign_llm_raw
                cluster_cache_path.parent.mkdir(parents=True, exist_ok=True)
                cluster_cache_path.write_text(
                    json.dumps(cache_cluster, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

                _log("Step2: mining keywords within each cluster...")
                cluster_keywords: Dict[str, str] = {}
                for label in step2_cluster_labels:
                    cluster_samples: List[Dict[str, Any]] = []
                    for s in step2_samples:
                        key = _sample_key(s)
                        sid = _sample_id_str(key)
                        if step2_sample_to_cluster_cache.get(sid) == label:
                            cluster_samples.append(s)
                    if not cluster_samples:
                        continue
                    items_cluster: List[Tuple[Tuple[str, int], str]] = []
                    for s in cluster_samples:
                        key = _sample_key(s)
                        fl = file_level_by_key.get(key)
                        text = _format_one_sample(s, fl)
                        items_cluster.append((key, text))
                    batches_cluster = _build_token_batches(items_cluster, max_tokens=max_tokens_per_batch)
                    keywords_for_label: List[str] = []
                    for batch_items in batches_cluster:
                        sample_texts = [t for _, t in batch_items]
                        user = (
                            f"You are given performance bug samples that all belong to the same semantic cluster '{label}'.\n\n"
                            "Each sample includes issue title, issue description, commit message, code diff, and file-level signals "
                            "(file names, class/function names, comments, and docstrings).\n\n"
                            "From these, extract at most 15 single-word English keywords (separated by ' / ') that best characterize "
                            "the performance-relevant behavior of this cluster. Keywords must be grounded in function/class/file names, "
                            "comments, or docstrings in the file-level signals. Only when the issue title/description/commit message "
                            "clearly exposes a central performance concept should that concept become a keyword.\n\n"
                            "Output ONLY the keywords in a single line, like:\n"
                            "kw1 / kw2 / kw3\n\n"
                            "Samples:\n\n" + "\n===== SAMPLE SEPARATOR =====\n".join(sample_texts)
                        )
                        system = (
                            "You are a deep reasoning assistant for performance bugs. "
                            "Summarize this cluster with at most 15 grounded, single-word keywords per batch. "
                            "Keywords should primarily come from file-level signals (file/function/class names, comments, docstrings). "
                            "Only promote issue-level concepts to keywords when they are clearly central. "
                            "Output only 'kw1 / kw2 / ...' without explanations."
                        )
                        raw = _call_llm(client, args.model, system, user, timeout_s=timeout_s)
                        if raw:
                            step2_cluster_keywords_llm_raw.append(raw)
                        batch_keywords = _parse_keywords_lines(raw, max_keywords=15)
                        if batch_keywords:
                            keywords_for_label.extend(batch_keywords)
                    final_seen: set = set()
                    final_kw: List[str] = []
                    for k in keywords_for_label:
                        low = k.lower()
                        if low not in final_seen:
                            final_seen.add(low)
                            final_kw.append(k)
                    if final_kw:
                        cluster_keywords[label] = " / ".join(final_kw)

                step2_cluster_keywords_cache = cluster_keywords

            lines_for_step2: List[str] = []
            for label in step2_cluster_labels:
                kw_str = step2_cluster_keywords_cache.get(label, "").strip()
                if not kw_str:
                    continue
                lines_for_step2.append(f"- {label} : {kw_str}")
            step2_kw = "\n".join(lines_for_step2) if lines_for_step2 else "  - (no keywords yet)"

            cache_cluster["step2_cluster_keywords"] = step2_cluster_keywords_cache
            cache_cluster["step2_cluster_keywords_llm_raw_batches"] = step2_cluster_keywords_llm_raw
            cluster_cache_path.parent.mkdir(parents=True, exist_ok=True)
            cluster_cache_path.write_text(
                json.dumps(cache_cluster, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            meta["last_updated"] = datetime.now(timezone.utc).isoformat()
            meta["step2_cluster_label_count"] = len(step2_cluster_labels)
            meta["step2_cluster_assign_n"] = len(step2_sample_to_cluster_cache)

        if step3_samples and (args.force_refresh or not step3_kw):
            _log(f"Step3: calling LLM on all samples ({len(step3_samples)} samples) with Step2 clusters...")
            max_tokens_per_batch = 300000
            lines_for_step3: List[str] = []
            if not step2_cluster_labels:
                step3_kw = "  - (no keywords)"
            else:
                for label in step2_cluster_labels:
                    cluster_samples_step3: List[Dict[str, Any]] = []
                    for s in step3_samples:
                        key = _sample_key(s)
                        sid = _sample_id_str(key)
                        if step2_sample_to_cluster_cache.get(sid) == label:
                            cluster_samples_step3.append(s)
                    if not cluster_samples_step3:
                        continue
                    items_step3_cluster: List[Tuple[Tuple[str, int], str]] = []
                    for s in cluster_samples_step3:
                        key = _sample_key(s)
                        fl = file_level_by_key.get(key)
                        text = _format_one_sample(s, fl)
                        text = _save_sample_llm_input(key[0], key[1], text, force_refresh=args.force_refresh)
                        items_step3_cluster.append((key, text))
                    batches_step3 = _build_token_batches(items_step3_cluster, max_tokens=max_tokens_per_batch)
                    cluster_kws_step3: List[str] = []
                    for batch_items in batches_step3:
                        sample_texts = [t for _, t in batch_items]
                        user = (
                            f"You are given performance bug samples that all belong to the same semantic cluster '{label}' "
                            "for Step3 ('route-split' buggy method types).\n\n"
                            "Each sample includes issue title, issue description, commit message, code diff, and file-level signals "
                            "(file names, class/function names, comments, and docstrings).\n\n"
                            "From these, extract at most 15 single-word English keywords (separated by ' / ') that best characterize "
                            "the performance-relevant behavior of this cluster. Keywords must be grounded in function/class/file names, "
                            "comments, or docstrings in the file-level signals. Only when the issue title/description/commit message "
                            "clearly exposes a central performance concept should that concept become a keyword.\n\n"
                            "Output ONLY the keywords in a single line, like:\n"
                            "kw1 / kw2 / kw3\n\n"
                            "Samples:\n\n" + "\n===== SAMPLE SEPARATOR =====\n".join(sample_texts)
                        )
                        system = (
                            "You are a deep reasoning assistant for performance bugs. "
                            "Summarize this Step3 cluster with at most 15 grounded, single-word keywords per batch. "
                            "Keywords should primarily come from file-level signals (file/function/class names, comments, docstrings). "
                            "Only promote issue-level concepts to keywords when they are clearly central. "
                            "Output only 'kw1 / kw2 / ...' without explanations."
                        )
                        raw3 = _call_llm(client, args.model, system, user, timeout_s=timeout_s)
                        if raw3:
                            step3_llm_raw_list.append(raw3)
                        batch_kws3 = _parse_keywords_lines(raw3, max_keywords=15)
                        if batch_kws3:
                            cluster_kws_step3.extend(batch_kws3)
                    seen3: set = set()
                    final3: List[str] = []
                    for k in cluster_kws_step3:
                        low = k.lower()
                        if low not in seen3:
                            seen3.add(low)
                            final3.append(k)
                    if final3:
                        lines_for_step3.append(f"- {label} : " + " / ".join(final3))
                step3_kw = "\n".join(lines_for_step3) if lines_for_step3 else "  - (no keywords)"
            _log("Step3 done (cluster-style, reusing Step2 clusters).")

        if step4_samples and (args.force_refresh or not step4_kw):
            _log(f"Step4: calling LLM on all samples ({len(step4_samples)} samples) with Step2 clusters...")
            max_tokens_per_batch = 300000
            lines_for_step4: List[str] = []
            if not step2_cluster_labels:
                step4_kw = "  - (no keywords)"
            else:
                for label in step2_cluster_labels:
                    cluster_samples_step4: List[Dict[str, Any]] = []
                    for s in step4_samples:
                        key = _sample_key(s)
                        sid = _sample_id_str(key)
                        if step2_sample_to_cluster_cache.get(sid) == label:
                            cluster_samples_step4.append(s)
                    if not cluster_samples_step4:
                        continue
                    items_step4_cluster: List[Tuple[Tuple[str, int], str]] = []
                    for s in cluster_samples_step4:
                        key = _sample_key(s)
                        fl = file_level_by_key.get(key)
                        text = _format_one_sample(s, fl)
                        text = _save_sample_llm_input(key[0], key[1], text, force_refresh=args.force_refresh)
                        items_step4_cluster.append((key, text))
                    batches_step4 = _build_token_batches(items_step4_cluster, max_tokens=max_tokens_per_batch)
                    cluster_kws_step4: List[str] = []
                    for batch_items in batches_step4:
                        sample_texts = [t for _, t in batch_items]
                        user = (
                            f"You are given performance bug samples that all belong to the same semantic cluster '{label}' "
                            "for Step4 ('hot data-path' buggy method types).\n\n"
                            "Each sample includes issue title, issue description, commit message, code diff, and file-level signals "
                            "(file names, class/function names, comments, and docstrings).\n\n"
                            "From these, extract at most 15 single-word English keywords (separated by ' / ') that best characterize "
                            "the performance-relevant behavior of this cluster. Keywords must be grounded in function/class/file names, "
                            "comments, or docstrings in the file-level signals. Only when the issue title/description/commit message "
                            "clearly exposes a central performance concept should that concept become a keyword.\n\n"
                            "Output ONLY the keywords in a single line, like:\n"
                            "kw1 / kw2 / kw3\n\n"
                            "Samples:\n\n" + "\n===== SAMPLE SEPARATOR =====\n".join(sample_texts)
                        )
                        system = (
                            "You are a deep reasoning assistant for performance bugs. "
                            "Summarize this Step4 cluster with at most 15 grounded, single-word keywords per batch. "
                            "Keywords should primarily come from file-level signals (file/function/class names, comments, docstrings). "
                            "Only promote issue-level concepts to keywords when they are clearly central. "
                            "Output only 'kw1 / kw2 / ...' without explanations."
                        )
                        raw4 = _call_llm(client, args.model, system, user, timeout_s=timeout_s)
                        if raw4:
                            step4_llm_raw_list.append(raw4)
                        batch_kws4 = _parse_keywords_lines(raw4, max_keywords=15)
                        if batch_kws4:
                            cluster_kws_step4.extend(batch_kws4)
                    seen4: set = set()
                    final4: List[str] = []
                    for k in cluster_kws_step4:
                        low = k.lower()
                        if low not in seen4:
                            seen4.add(low)
                            final4.append(k)
                    if final4:
                        lines_for_step4.append(f"- {label} : " + " / ".join(final4))
                step4_kw = "\n".join(lines_for_step4) if lines_for_step4 else "  - (no keywords)"
            _log("Step4 done (cluster-style, reusing Step2 clusters).")

        meta["last_updated"] = datetime.now(timezone.utc).isoformat()
        meta["file_level_count"] = len(file_level_by_key)
        cache_keywords.update(
            {
                "step2_keywords": step2_kw,
                "step3_keywords": _keywords_for_cache(step3_kw or ""),
                "step4_keywords": _keywords_for_cache(step4_kw or ""),
                "meta": meta,
                "step2_llm_raw_batches": step2_llm_raw_list,
                "step3_llm_raw_batches": step3_llm_raw_list,
                "step4_llm_raw_batches": step4_llm_raw_list,
            }
        )
        keywords_cache_path.parent.mkdir(parents=True, exist_ok=True)
        keywords_cache_path.write_text(
            json.dumps(cache_keywords, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        _log("All keywords (Step2/Step3/Step4) written to keywords cache.")
    else:
        if not step2_kw and not step3_kw and not step4_kw:
            _log("No cached keywords and --no-llm: nothing to write. Set OPENAI_API_KEY and run without --no-llm.")
            sys.exit(0)

    _log(f"All keywords ready. Writing target file now (only written once at the end): {args.output}")
    write_system_txt(
        args.template, args.output,
        step2_kw or "  - (no keywords yet)",
        step3_kw or "  - (no keywords yet)",
        step4_kw or "  - (no keywords yet)",
    )
    _log(f"Done. Wrote: {args.output}")


def _parse_keywords_from_block(block: str) -> set:
    """Parse keyword lines into a lowercase set for deduplication."""
    existing = set()
    for line in block.splitlines():
        line = line.strip()
        if not line or not line.startswith("-"):
            continue
        if "**" in line and ":" in line:
            idx = line.find(":", line.find("**"))
            if idx != -1:
                line = line[idx + 1 :].strip()
        else:
            line = line.lstrip("-").strip()
        for part in re.split(r"\s*/\s*", line):
            part = part.strip()
            if part and part not in ("-", "—", " - ", " -") and len(part) > 1:
                existing.add(part.lower())
    return existing


def _extract_step_block(text: str, anchor: str) -> str:
    """Extract one step's keyword block after its anchor."""
    idx = text.find(anchor)
    if idx == -1:
        return ""
    rest = text[idx:]
    line_start = rest.find("\n  - ")
    if line_start == -1:
        return ""
    start = line_start + 1
    end = start
    for line in rest[start:].splitlines():
        stripped = line.strip()
        if not stripped:
            break
        if stripped.startswith("**"):
            break
        if re.match(r"^\s*-\s+Step\s+\d+", stripped, re.I):
            break
        if not re.match(r"^\s*-\s", line):
            break
        next_nl = rest.find("\n", end)
        if next_nl == -1:
            end = len(rest)
            break
        end = next_nl + 1
    return rest[start:end].strip()


def _merge_new_keywords(existing_block: str, new_keywords_str: str, max_new: int = 10) -> str:
    """Append up to max_new keywords that are not already in the block."""
    existing_set = _parse_keywords_from_block(existing_block)
    new_list: List[str] = []
    for line in new_keywords_str.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("  - "):
            line = line[4:].strip()
        if "**" in line and ":" in line:
            idx = line.find(":", line.find("**"))
            if idx != -1:
                line = line[idx + 1 :].strip()
        for part in re.split(r"\s*/\s*", line):
            part = part.strip()
            if not part or part in ("-", "—", " - ", " -") or len(part) <= 1:
                continue
            if part.lower() not in existing_set:
                existing_set.add(part.lower())
                new_list.append(part)
                if len(new_list) >= max_new:
                    break
        if len(new_list) >= max_new:
            break
    if not new_list:
        return existing_block if existing_block.strip() else "  - (none)"
    if not existing_block.strip() or re.match(r"^\s*-\s*$", existing_block.strip()) or "(none)" in existing_block or "(no keywords" in existing_block:
        return "  - " + " / ".join(new_list)
    first_line = existing_block.splitlines()[0].strip()
    if not first_line.startswith("  - "):
        first_line = "  - " + first_line
    return first_line + " / " + " / ".join(new_list)


def write_system_txt(
    template_path: Path,
    output_path: Path,
    step2_keywords: str,
    step3_keywords: str,
    step4_keywords: str,
) -> None:
    step2_anchor = "tag any mention of performance-relevant work such as:"
    step3_anchor = "multiple code paths based on:"
    step4_anchor = "frequent execution paths, indicated by:"

    if output_path.exists():
        text = output_path.read_text(encoding="utf-8")
    else:
        text = template_path.read_text(encoding="utf-8")

    def normalize_one_leading_dash(kw: str) -> str:
        """Strip leading dashes and stray ' / - ' separators."""
        kw = (kw or "").strip()
        kw = re.sub(r"^(\s*-\s*)+", "", kw).strip()
        kw = re.sub(r"\s*/\s*-\s*", " / ", kw).strip()
        return kw

    def dedupe_keywords(kw: str) -> str:
        """Split on ' / ', drop case-insensitive duplicates, and join again."""
        kw = normalize_one_leading_dash(kw)
        if not kw:
            return ""
        parts = [p.strip() for p in re.split(r"\s*/\s*", kw) if p.strip() and p.strip() not in ("-", "—")]
        seen: set = set()
        unique: List[str] = []
        for p in parts:
            low = p.lower()
            if low not in seen:
                seen.add(low)
                unique.append(p)
        return " / ".join(unique)

    def ensure_dash_prefix(kw: str) -> str:
        """Ensure the block has exactly one leading '  - '."""
        kw = (kw or "").strip()
        if not kw:
            return "  - (none)"
        return "  - " + kw

    def prepare_cluster_block(kw: str) -> str:
        """Accept cluster lines like '- cluster_name : kw1 / kw2'."""
        kw = (kw or "").strip()
        if not kw:
            return "  - (none)"
        lines = [ln.strip() for ln in kw.splitlines() if ln.strip()]
        out_lines: List[str] = []
        for ln in lines:
            ln = re.sub(r"^-\s*", "", ln).strip()
            if not ln:
                continue
            out_lines.append(f"  - {ln}")
        return "\n".join(out_lines) if out_lines else "  - (none)"

    step2_final = prepare_cluster_block(step2_keywords or "")
    step3_final = prepare_cluster_block(step3_keywords or "")
    step4_final = prepare_cluster_block(step4_keywords or "")

    def replace_dash_block(content: str, anchor: str, replacement: str) -> str:
        """Replace only the keyword block after the anchor."""
        idx = content.find(anchor)
        if idx == -1:
            return content
        rest = content[idx:]
        line_start = rest.find("\n  - ")
        if line_start == -1:
            return content
        start = line_start + 1
        end = start
        for line in rest[start:].splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("**") or re.match(r"^\s*-\s+Step\s+\d+", stripped, re.I):
                break
            if not re.match(r"^\s*-\s", line):
                break
            next_nl = rest.find("\n", end)
            if next_nl == -1:
                end = len(rest)
                break
            end = next_nl + 1
        new_rest = rest[:start] + replacement.rstrip() + ("\n" if not replacement.endswith("\n") else "") + rest[end:]
        return content[:idx] + new_rest

    text = replace_dash_block(text, step2_anchor, step2_final)
    text = replace_dash_block(text, step3_anchor, step3_final)
    text = replace_dash_block(text, step4_anchor, step4_final)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
