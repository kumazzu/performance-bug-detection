#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mine class-level performance keywords into file_auditor_step2_system.txt."""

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
from paths import (
    DATASET_KP,
    DEFAULT_LABELS_DIR,
    DEFAULT_TYPE_STATS_DIR,
    resolve_api_key,
    resolve_base_url,
    resolve_issue_json,
)

def _log(msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)

MODEL = "DeepSeek-V4-Flash"

_SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_PERF_DIR = DATASET_KP
DEFAULT_CACHE_FILE = _SCRIPT_DIR / "class_level_keywords_cache.json"
DEFAULT_INPUT_CACHE_FILE = _SCRIPT_DIR / "class_level_inputs_cache.json"
DEFAULT_CLUSTER_CACHE_FILE = _SCRIPT_DIR / "class_level_cluster_cache.json"
DEFAULT_TEMPLATE = _SCRIPT_DIR / "file_auditor_step2_system.txt.base"
DEFAULT_OUTPUT = _SCRIPT_DIR / "file_auditor_step2_system.txt"

SOFTWARE_STEMS = [
    "Astropy", "Matplotlib", "NumPy", "Pandas", "SciPy",
    "Scikit-Learn", "Seaborn", "SymPy", "Xarray",
]

LABEL_FILE_BY_KEY = {"sklearn": "scikit-learn"}


def norm_software(x: str) -> str:
    return (x or "").strip().lower()

def _norm_token(x: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (x or "").casefold())

def _software_stem_to_norm(stem: str) -> str:
    s = (stem or "").strip()
    if _norm_token(s) == _norm_token("Scikit-Learn"):
        return "sklearn"
    return norm_software(s)

def _software_key_to_label_stem(software_key: str) -> str:
    return LABEL_FILE_BY_KEY.get(software_key, software_key)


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
            comment_part = line.split("#", 1)[1].strip()
            if comment_part:
                comments.append(f"# {comment_part}")
        if "//" in line:
            comment_part = line.split("//", 1)[1].strip()
            if comment_part:
                comments.append(f"// {comment_part}")
    if end_line > start_line:
        body_size = end_line - start_line
        max_comment_lines = min(20, max(5, body_size // 2))
        body_start = start_line + 1
        body_end = min(start_line + 1 + max_comment_lines, end_line)
        for i in range(body_start, body_end):
            if i < len(lines):
                line = lines[i]
                stripped = line.strip()
                if stripped.startswith("#") or stripped.startswith("//"):
                    if not stripped.startswith("#!") and not stripped.startswith("# -*-"):
                        comments.append(line.rstrip())
                elif "/*" in line:
                    comment_start = line.find("/*")
                    comment_end = line.find("*/", comment_start)
                    if comment_end != -1:
                        comments.append(line[comment_start:comment_end+2].strip())
                    else:
                        comment_lines = [line[comment_start:].rstrip()]
                        for j in range(i + 1, min(i + 10, len(lines))):
                            if j < len(lines):
                                comment_lines.append(lines[j].rstrip())
                                if "*/" in lines[j]:
                                    break
                        comments.append("\n".join(comment_lines))
    return comments

def _extract_leading_comment_block(lines: List[str], start_line: int, max_lookback: int = 30) -> List[str]:
    if start_line < 1:
        return []
    out: List[str] = []
    i = start_line - 2
    start_i = max(-1, i - int(max_lookback))
    def _is_comment_line(s: str) -> bool:
        ss = (s or "").lstrip()
        return ss.startswith("#") or ss.startswith("//") or ss.startswith("/*") or ss.startswith("*") or ss.endswith("*/")
    while i > start_i:
        raw = lines[i] if 0 <= i < len(lines) else ""
        if not raw.strip():
            break
        if not _is_comment_line(raw):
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
        module_doc = ast.get_docstring(tree, clean=False)
        if module_doc:
            return module_doc.strip()
    except Exception:
        pass
    lines = file_text.splitlines()
    text_start = "\n".join(lines[:50])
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
    def_like_patterns = [
        re.compile(r'^\s*(def|class|async\s+def)\s+'),
        re.compile(r'^\s*(cpdef|cdef)\s+'),
        re.compile(r'^\s*(?:static\s+)?(?:inline\s+)?(?:extern\s+)?(?:[A-Za-z_][A-Za-z0-9_]*\s+)*[A-Za-z_][A-Za-z0-9_]*\s*\('),
    ]
    in_c_block_comment = False
    c_block_comment_lines: List[str] = []
    for i in range(max_scan):
        line = lines[i]
        stripped = line.strip()
        if '/*' in line:
            in_c_block_comment = True
            c_block_comment_lines = [line]
            if '*/' in line:
                in_c_block_comment = False
                comments.append(line[line.find('/*'):line.find('*/')+2])
                c_block_comment_lines = []
            continue
        if in_c_block_comment:
            c_block_comment_lines.append(line)
            if '*/' in line:
                in_c_block_comment = False
                comments.append('\n'.join(c_block_comment_lines))
                c_block_comment_lines = []
            continue
        if stripped.startswith('#'):
            if i + 1 < len(lines):
                next_non_empty = next((lines[j] for j in range(i+1, min(i+3, len(lines))) if lines[j].strip()), "")
                if next_non_empty and any(pat.match(next_non_empty) for pat in def_like_patterns):
                    continue
            comments.append(line.rstrip())
            continue
        if '//' in line:
            comments.append(line[line.find('//'):].rstrip())
    return comments

def _extract_docstring_from_lines(lines: List[str], start_line: int, max_lines: int = 20) -> str:
    if start_line < 1 or start_line > len(lines):
        return ""
    end_line = min(start_line + max_lines, len(lines))
    docstring_lines: List[str] = []
    in_docstring = False
    quote_type = None
    for i in range(start_line - 1, end_line):
        line = lines[i]
        if not in_docstring:
            if '"""' in line:
                quote_type = '"""'
                parts = line.split('"""', 2)
                if len(parts) >= 3:
                    docstring_lines.append(parts[1])
                    break
                in_docstring = True
                if len(parts) > 1:
                    docstring_lines.append(parts[1])
            elif "'''" in line:
                quote_type = "'''"
                parts = line.split("'''", 2)
                if len(parts) >= 3:
                    docstring_lines.append(parts[1])
                    break
                in_docstring = True
                if len(parts) > 1:
                    docstring_lines.append(parts[1])
        else:
            if quote_type in line:
                parts = line.split(quote_type, 1)
                if parts:
                    docstring_lines.append(parts[0])
                break
            docstring_lines.append(line)
    if docstring_lines:
        return "\n".join(docstring_lines).strip()
    return ""

def _get_qualified_name(node: ast.FunctionDef | ast.AsyncFunctionDef, tree: ast.AST) -> str:
    for parent in ast.walk(tree):
        if isinstance(parent, ast.ClassDef):
            for item in parent.body:
                if item == node:
                    return f"{parent.name}.{node.name}"
    return node.name

_pat_cy_class = re.compile(r"^\s*cdef\s+class\s+([A-Za-z_][A-Za-z0-9_]*)\s*[\(:]")
_pat_cy_func = re.compile(r"^\s*(cpdef|cdef)\s+(?:.*?\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_pat_py_func = re.compile(r"^\s*def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_pat_c_func = re.compile(r"^\s*(?:static\s+)?(?:inline\s+)?(?:extern\s+)?(?:[A-Za-z_][A-Za-z0-9_]*\s+)*([A-Za-z_][A-Za-z0-9_]*)\s*\(")

def _extract_cython_functions_and_classes(file_text: str) -> Dict[str, Any]:
    lines = file_text.splitlines()
    functions: List[Dict[str, Any]] = []
    classes: List[Dict[str, Any]] = []
    current_class: Optional[str] = None
    class_indent = 0
    for line_idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped:
            continue
        class_match = _pat_cy_class.match(line)
        if class_match:
            class_name = class_match.group(1)
            current_class = class_name
            class_indent = len(line) - len(line.lstrip())
            docstring = _extract_docstring_from_lines(lines, line_idx + 1)
            comments = _extract_comments_around(lines, line_idx, line_idx)
            leading = _extract_leading_comment_block(lines, line_idx)
            classes.append({
                "name": class_name,
                "signature": line.strip(),
                "docstring": docstring,
                "comments": comments,
                "leading_comments": leading,
                "line_range": [line_idx, line_idx],
            })
            continue
        func_match = _pat_cy_func.match(line)
        if func_match:
            func_name = func_match.group(2)
            qualified_name = f"{current_class}.{func_name}" if current_class else func_name
            comments = _extract_comments_around(lines, line_idx, line_idx)
            docstring = _extract_docstring_from_lines(lines, line_idx + 1)
            end_line = line_idx
            base_indent = len(line) - len(line.lstrip())
            for i in range(line_idx + 1, min(line_idx + 200, len(lines))):
                next_line = lines[i]
                if not next_line.strip():
                    continue
                next_indent = len(next_line) - len(next_line.lstrip())
                if next_indent <= base_indent and not next_line.strip().startswith("#"):
                    if _pat_cy_func.match(next_line) or _pat_cy_class.match(next_line) or _pat_py_func.match(next_line):
                        end_line = i - 1
                        break
                    elif next_indent < base_indent:
                        end_line = i - 1
                        break
            else:
                end_line = min(line_idx + 50, len(lines))
            functions.append({
                "name": qualified_name,
                "signature": line.strip(),
                "docstring": docstring,
                "comments": comments,
                "line_range": [line_idx, end_line],
            })
            continue
        py_func_match = _pat_py_func.match(line)
        if py_func_match:
            func_name = py_func_match.group(1)
            qualified_name = f"{current_class}.{func_name}" if current_class else func_name
            comments = _extract_comments_around(lines, line_idx, line_idx)
            docstring = _extract_docstring_from_lines(lines, line_idx + 1)
            end_line = line_idx
            base_indent = len(line) - len(line.lstrip())
            for i in range(line_idx + 1, min(line_idx + 200, len(lines))):
                next_line = lines[i]
                if not next_line.strip():
                    continue
                next_indent = len(next_line) - len(next_line.lstrip())
                if next_indent <= base_indent and not next_line.strip().startswith("#"):
                    if _pat_cy_func.match(next_line) or _pat_cy_class.match(next_line) or _pat_py_func.match(next_line):
                        end_line = i - 1
                        break
                    elif next_indent < base_indent:
                        end_line = i - 1
                        break
            else:
                end_line = min(line_idx + 50, len(lines))
            functions.append({
                "name": qualified_name,
                "signature": line.strip(),
                "docstring": docstring,
                "comments": comments,
                "line_range": [line_idx, end_line],
            })
            continue
        if current_class and not stripped.startswith("#"):
            line_indent = len(line) - len(line.lstrip())
            if line_indent < class_indent and not (_pat_cy_func.match(line) or _pat_cy_class.match(line) or _pat_py_func.match(line)):
                current_class = None
    result = {"functions": functions, "classes": classes}
    fd = _extract_file_docstring(file_text)
    fc = _extract_file_comments(file_text, max_lines=200)
    if fd:
        result["file_docstring"] = fd
    if fc:
        result["file_comments"] = fc
    return result

def summarize_file_functions(file_text: str) -> Dict[str, Any]:
    file_docstring = _extract_file_docstring(file_text)
    file_comments = _extract_file_comments(file_text, max_lines=200)
    try:
        tree = ast.parse(file_text)
        functions: List[Dict[str, Any]] = []
        classes: List[Dict[str, Any]] = []
        lines = file_text.splitlines()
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
        result = {"functions": functions, "classes": classes}
        if file_docstring:
            result["file_docstring"] = file_docstring
        if file_comments:
            result["file_comments"] = file_comments
        return result
    except Exception:
        result = _extract_cython_functions_and_classes(file_text)
        if file_docstring:
            result["file_docstring"] = file_docstring
        if file_comments:
            result["file_comments"] = file_comments
        return result

def _extract_class_code_and_methods(file_text: str, class_info: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    lines = file_text.splitlines()
    class_name = class_info.get("name", "")
    class_start, class_end = class_info.get("line_range", [1, 1])
    if not class_name:
        return None
    try:
        tree = ast.parse(file_text)
        class Visitor(ast.NodeVisitor):
            found_class: Optional[ast.ClassDef] = None
            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                if node.name == class_name:
                    self.found_class = node
                    return
                self.generic_visit(node)
        visitor = Visitor()
        visitor.visit(tree)
        if visitor.found_class is None:
            return None
        node = visitor.found_class
        start_line = getattr(node, "lineno", 1)
        end_line = getattr(node, "end_lineno", start_line)
        if start_line < 1 or end_line < start_line:
            return None
        class_code = "\n".join(lines[start_line - 1 : end_line])
        methods: List[Dict[str, Any]] = []
        for item in ast.walk(node):
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                method_doc = _extract_docstring(item)
                method_comments = _extract_comments_around(lines, item.lineno, getattr(item, "end_lineno", item.lineno))
                method_sig = lines[item.lineno - 1] if item.lineno > 0 and item.lineno <= len(lines) else ""
                methods.append({
                    "name": item.name,
                    "signature": method_sig.strip(),
                    "docstring": method_doc or "",
                    "comments": method_comments,
                })
        return {"class_code": class_code, "start_line": start_line, "methods": methods}
    except Exception:
        if class_start > 0 and class_end >= class_start:
            class_code = "\n".join(lines[class_start - 1 : class_end])
            methods = []
            class_line = lines[class_start - 1] if class_start > 0 else ""
            class_indent = len(class_line) - len(class_line.lstrip())
            for i in range(class_start, min(class_end, len(lines))):
                line = lines[i]
                if not line.strip():
                    continue
                line_indent = len(line) - len(line.lstrip())
                if line_indent <= class_indent:
                    continue
                func_match = _pat_cy_func.match(line)
                if func_match:
                    method_name = func_match.group(2)
                    method_comments = _extract_comments_around(lines, i + 1, i + 1)
                    method_doc = _extract_docstring_from_lines(lines, i + 1)
                    methods.append({
                        "name": method_name,
                        "signature": line.strip(),
                        "docstring": method_doc,
                        "comments": method_comments,
                    })
            return {"class_code": class_code, "start_line": class_start, "methods": methods}
        return None

def _strip_reasoning_from_content(content: str) -> str:
    if not content or not isinstance(content, str):
        return content
    text = content.strip()
    while True:
        m = re.search(r"<think>\s*.*?\s*</think>", text, re.DOTALL | re.IGNORECASE)
        if not m:
            break
        text = (text[: m.start()] + text[m.end() :]).strip()
    lines = text.splitlines()
    start = 0
    for i, line in enumerate(lines):
        s = line.strip()
        if not s:
            continue
        if re.match(r"^(INTENT|GATES|HOTSPOTS|ALLOC|CALLS|SCALE|WASTE|AVOIDABLE)\s*=", s, re.IGNORECASE):
            start = i
            break
        if re.match(r"^(\*\*|<think>|I think|Let me|First,|So,|Thus,)", s, re.IGNORECASE):
            continue
        if start == 0 and i > 0:
            start = i
    text = "\n".join(lines[start:]).strip()
    return text if text else content.strip()

def _call_gpt5_for_class_summary(
    class_info: Dict[str, Any],
    class_code: str,
    methods: List[Dict[str, Any]],
    api_key: str,
    base_url: str,
    model: str,
) -> str:
    import requests
    url = f"{base_url.rstrip('/')}/chat/completions"
    methods_info = []
    for method in methods:
        method_str = f"Method: {method.get('name', 'unknown')}\n"
        method_str += f"  Signature: {method.get('signature', '')}\n"
        if method.get("docstring"):
            method_str += f"  Docstring: {method.get('docstring', '')}\n"
        if method.get("comments"):
            method_str += f"  Comments: {'; '.join(method.get('comments', []))}\n"
        methods_info.append(method_str)
    methods_text = "\n".join(methods_info) if methods_info else "No methods found."
    prompt = f"""Analyze the following Python class and output a PERFORMANCE-RELEVANT CODE SUMMARY for file-level performance bug localization (prioritize RECALL over precision).

Your summary MUST be in this multi-line format (each field on a separate line, fields separated by ';'):
INTENT=<high-level purpose of the class>;
GATES=<key branch/dispatch conditions that choose fast-path vs slow-path (dtype/shape/sortedness/uniqueness/None/flags/etc.)>;
HOTSPOTS=<high-cost work + where: loops (over what), nested loops, repeated passes/scans, sort/dedup/hash/search, regex/parse, recursion>;
ALLOC=<materialization/copies/temporary objects: list/dict builds, ndarray/DataFrame/Series creation, tolist/to_numpy/values, astype/convert/copy>;
CALLS=<expensive internal/external API calls (name them concretely) and whether they occur inside loops>;
SCALE=<dominant time complexity or scaling driver w.r.t. input sizes (n/m/k); if unknown write '?', but still state likely driver>;
WASTE=<whether any of GATES/HOTSPOTS/ALLOC/CALLS/SCALE implies potentially unnecessary/avoidable time ON A CORE EXECUTION PATH; name culprit(s) briefly (e.g., "ALLOC:double materialize", "GATES:extra check", "CALLS:repeated helper"); if non-core/cold-path write 'none'; if none write 'none'; if unsure use '?'>;
AVOIDABLE=<potentially redundant work / repeated conversion / eager setup that could be lazy or cached; mention caching/memoization opportunities if visible>.

Rules:
- Analyze the ENTIRE class and ALL its methods together
- Over-include plausible expensive paths (mark uncertainty with '?') rather than omit perf-relevant details; no generic filler
- Be concrete about WHAT is iterated/materialized/converted and WHERE it happens (e.g., "loop over rows -> builds Python list -> converts to ndarray")
- CORE vs NON-CORE rule (to avoid false "waste"):
  * If INTENT indicates documentation/pretty-printing/logging/debug/test utilities (cold-path),
    then set WASTE=none and do NOT suggest caching as AVOIDABLE unless the summary explicitly indicates it runs per-element/per-row/per-group
    on a core API path.
  * Only use WASTE to highlight avoidable time when the class is likely on a core, frequently-executed path (data transform/compute/indexing/IO/parse/plot core pipeline),
    or when it is explicitly described as being called repeatedly inside a loop/hot path.
- In WASTE, be explicit about WHICH field(s) are likely avoidable and WHY (very short), or 'none' if no clear avoidable overhead is visible.
- Each field can be one or more sentences, but keep it concise and focused on performance aspects

Class name: {class_info.get('name', 'unknown')}
Class signature: {class_info.get('signature', '')}
Class docstring: {class_info.get('docstring', '')}
Class comments: {'; '.join(class_info.get('comments', []))}

Methods in this class:
{methods_text}

Class code:
```python
{class_code}
```

Provide ONLY the summary in the specified format, focusing on performance-related aspects of the entire class."""

    payload_base = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": "You are a code analyzer specializing in performance analysis. Provide concise, technical summaries for classes.",
            },
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.0,
        "extra_body": {"reasoning": {"effort": "high"}},
    }
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
    last_err: Optional[Exception] = None
    backoff = 1.5
    max_retries = 5
    for attempt in range(max_retries):
        try:
            payload = dict(payload_base)
            response = requests.post(url, headers=headers, json=payload, timeout=600)
            response.raise_for_status()
            data = response.json()
            if "choices" in data and len(data["choices"]) > 0:
                content = data["choices"][0]["message"]["content"]
                content = _strip_reasoning_from_content(content)
                if content and content.strip():
                    return content.strip()
        except Exception as e:
            last_err = e
        time.sleep(backoff)
        backoff = min(backoff * 1.8, 12.0)
    return f"[Summary generation failed after {max_retries} retries: {last_err}]"

def _call_gpt5_for_summary(
    function_info: Dict[str, Any],
    function_body: str,
    api_key: str,
    base_url: str,
    model: str,
) -> str:
    import requests
    url = f"{base_url.rstrip('/')}/chat/completions"
    prompt = f"""Analyze the following Python function and output EXACTLY ONE sentence (no line breaks) as a PERFORMANCE-RELEVANT CODE SUMMARY for file-level performance bug localization (prioritize RECALL over precision).

Your ONE-SENTENCE summary MUST be a compact, parseable signature using this schema (separate fields with ';'): 
INTENT=<high-level purpose>;
GATES=<key branch/dispatch conditions that choose fast-path vs slow-path (dtype/shape/sortedness/uniqueness/None/flags/etc.)>;
HOTSPOTS=<high-cost work + where: loops (over what), nested loops, repeated passes/scans, sort/dedup/hash/search, regex/parse, recursion>;
ALLOC=<materialization/copies/temporary objects: list/dict builds, ndarray/DataFrame/Series creation, tolist/to_numpy/values, astype/convert/copy>;
CALLS=<expensive internal/external API calls (name them concretely) and whether they occur inside loops>;
SCALE=<dominant time complexity or scaling driver w.r.t. input sizes (n/m/k); if unknown write '?', but still state likely driver>;
WASTE=<whether any of GATES/HOTSPOTS/ALLOC/CALLS/SCALE implies potentially unnecessary/avoidable time ON A CORE EXECUTION PATH; name culprit(s) briefly (e.g., "ALLOC:double materialize", "GATES:extra check", "CALLS:repeated helper"); if non-core/cold-path write 'none'; if none write 'none'; if unsure use '?'>;
AVOIDABLE=<potentially redundant work / repeated conversion / eager setup that could be lazy or cached; mention caching/memoization opportunities if visible>.

Rules:
- Over-include plausible expensive paths (mark uncertainty with '?') rather than omit perf-relevant details; no generic filler.
- Always state the branch condition (if any) that triggers heavy work; if the function is a thin wrapper, say so and point to the heavy helper calls in CALLS/HOTSPOTS.
- Be concrete about WHAT is iterated/materialized/converted and WHERE it happens (e.g., "loop over rows -> builds Python list -> converts to ndarray").
- CORE vs NON-CORE rule (to avoid false "waste"):
  * If INTENT indicates documentation/pretty-printing/logging/debug/test utilities (cold-path),
    then set WASTE=none and do NOT suggest caching as AVOIDABLE unless the summary explicitly indicates it runs per-element/per-row/per-group
    on a core API path.
  * Only use WASTE to highlight avoidable time when the function is likely on a core, frequently-executed path (data transform/compute/indexing/IO/parse/plot core pipeline),
    or when it is explicitly described as being called repeatedly inside a loop/hot path.
- In WASTE, be explicit about WHICH field(s) are likely avoidable and WHY (very short), or 'none' if no clear avoidable overhead is visible.

Function signature: {function_info.get('signature', '')}
Docstring: {function_info.get('docstring', '')}
Comments: {'; '.join(function_info.get('comments', []))}

Function body:
```python
{function_body}
```

Provide ONLY a single sentence summary in English, focusing on performance-related aspects."""

    payload_base = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": "You are a code analyzer specializing in performance analysis. Provide concise, technical summaries.",
            },
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.0,
        "extra_body": {"reasoning": {"effort": "high"}},
    }
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
    last_err: Optional[Exception] = None
    backoff = 1.5
    max_retries = 5
    for attempt in range(max_retries):
        try:
            payload = dict(payload_base)
            response = requests.post(url, headers=headers, json=payload, timeout=600)
            response.raise_for_status()
            data = response.json()
            if "choices" in data and len(data["choices"]) > 0:
                content = data["choices"][0]["message"]["content"]
                content = _strip_reasoning_from_content(content)
                if content and content.strip():
                    return content.strip()
        except Exception as e:
            last_err = e
        time.sleep(backoff)
        backoff = min(backoff * 1.8, 12.0)
    return f"[Summary generation failed after {max_retries} retries: {last_err}]"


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
            _log(f"Warning: failed to load {path}: {e}")
    return result

def load_labels(labels_dir: Path) -> List[Dict[str, Any]]:
    """Load label records: software name, issue id, and buggy files."""
    all_entries: List[Dict[str, Any]] = []
    for stem in SOFTWARE_STEMS:
        key = _software_stem_to_norm(stem)
        label_stem = _software_key_to_label_stem(key)
        path = labels_dir / f"{label_stem}.json"
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            records = data if isinstance(data, list) else []
            for r in records:
                if isinstance(r, dict):
                    all_entries.append(r)
        except Exception as e:
            _log(f"Warning: failed to load labels {path}: {e}")
    return all_entries

def load_buggy_method_types(type_stats_dir: Path) -> Dict[Tuple[str, int], Dict[str, str]]:
    """Load buggy_method_type_from_*.json as (software_key, issue_id) -> {set, buggy method type}."""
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
            _log(f"Warning: failed to load {path}: {e}")
    return result

def build_class_level_units(
    labels: List[Dict[str, Any]],
    perf_by_sw: Dict[str, List[Dict[str, Any]]],
    type_by_key: Dict[Tuple[str, int], Dict[str, str]],
) -> List[Dict[str, Any]]:
    """Expand labels into units and keep the gen set."""
    units: List[Dict[str, Any]] = []
    for entry in labels:
        sw_name = (entry.get("software name") or "").strip()
        issue_id = entry.get("issue id") or entry.get("issue_id")
        if issue_id is None:
            continue
        try:
            issue_id = int(issue_id)
        except (TypeError, ValueError):
            continue
        software_key = _software_stem_to_norm(sw_name)
        key = (software_key, issue_id)
        meta = type_by_key.get(key)
        if not meta or meta.get("set") != "gen":
            continue
        buggy_method_type = (meta.get("buggy method type") or "others").strip().lower()
        record = None
        if software_key in perf_by_sw:
            for rec in perf_by_sw[software_key]:
                rid = rec.get("issue id") or rec.get("issue_id")
                if rid is not None:
                    try:
                        if int(rid) == issue_id:
                            record = rec
                            break
                    except (TypeError, ValueError):
                        pass
        buggy_files = entry.get("buggy files") or []
        for bf in buggy_files:
            if not isinstance(bf, dict):
                continue
            buggy_file = (bf.get("buggy file") or "").strip()
            if not buggy_file:
                continue
            methods = bf.get("methods") or []
            for m in methods:
                if not isinstance(m, dict):
                    continue
                name = (m.get("name") or "").strip()
                start = m.get("start")
                end = m.get("end")
                if not name:
                    continue
                try:
                    start = int(start) if start is not None else 1
                    end = int(end) if end is not None else start
                except (TypeError, ValueError):
                    start, end = 1, 1
                units.append({
                    "software_key": software_key,
                    "issue_id": issue_id,
                    "buggy_file": buggy_file,
                    "method_name": name,
                    "start": start,
                    "end": end,
                    "buggy_method_type": buggy_method_type,
                    "issue_title": (record or {}).get("issue title") or (record or {}).get("issue_title") or "",
                    "issue_description": (record or {}).get("issue description") or (record or {}).get("issue_description") or "",
                })
    return units


def get_class_level_input_for_issue(
    software_key: str,
    issue_id: int,
    units_for_issue: List[Dict[str, Any]],
    no_docker: bool,
    api_key: str,
    base_url: str,
    model: str,
    no_summary: bool = False,
) -> List[Dict[str, Any]]:
    """Start one container for an issue and summarize each class or function."""
    if no_docker or not units_for_issue:
        return []
    try:
        image = find_issue_image(software_key, issue_id)
        _log(f"  Starting Docker: {software_key}/{issue_id} ({image})")
        h = start_container(image, mounts={})
        _log(f"  Started Docker: {software_key}/{issue_id}")
    except Exception as e:
        _log(f"  Warning: container start failed for {software_key}/{issue_id}: {e}")
        return []

    repo_root = repo_root_in_container(software_key)
    conda_env = conda_env_in_container(software_key)
    file_to_units: Dict[str, List[Dict[str, Any]]] = {}
    for u in units_for_issue:
        f = u.get("buggy_file", "")
        file_to_units.setdefault(f, []).append(u)

    result_units: List[Dict[str, Any]] = []
    try:
        for buggy_file, group in file_to_units.items():
            abs_path = str(Path(repo_root) / buggy_file)
            file_text = read_text_file_optional(h, conda_env, abs_path)
            if file_text is None:
                for u in group:
                    u["code_summary"] = ""
                    u["docstring"] = u.get("docstring", "")
                    u["comments"] = u.get("comments", [])
                    result_units.append(u)
                continue
            extracted = summarize_file_functions(file_text)
            lines = file_text.splitlines()
            classes_by_name = {c["name"]: c for c in extracted.get("classes", [])}
            functions_by_name = {f["name"]: f for f in extracted.get("functions", [])}

            for u in group:
                method_name = u.get("method_name", "")
                start, end = u.get("start", 1), u.get("end", 1)
                docstring = ""
                comments: List[str] = []
                code_summary = ""
                class_name: Optional[str] = None
                class_signature: str = ""
                class_docstring: str = ""
                class_comments: List[str] = []
                class_leading_comments: List[str] = []
                class_code_summary: str = ""

                if "." in method_name:
                    class_name = method_name.split(".", 1)[0]
                    class_info = classes_by_name.get(class_name)
                    if class_info:
                        class_name = class_info.get("name", class_name)
                        class_signature = class_info.get("signature", "") or ""
                        class_docstring = class_info.get("docstring", "") or ""
                        class_comments = list(class_info.get("comments", []) or [])
                        class_leading_comments = list(class_info.get("leading_comments", []) or [])
                        docstring = class_docstring
                        comments = class_comments + class_leading_comments
                        class_data = _extract_class_code_and_methods(file_text, class_info)
                        if class_data and not no_summary:
                            class_code_summary = _call_gpt5_for_class_summary(
                                class_info,
                                class_data["class_code"],
                                class_data["methods"],
                                api_key, base_url, model,
                            )
                            code_summary = class_code_summary
                    else:
                        func_info = functions_by_name.get(method_name)
                        if func_info:
                            docstring = func_info.get("docstring", "") or ""
                            comments = list(func_info.get("comments", []) or [])
                            s, e = func_info.get("line_range", [start, end])
                            body = "\n".join(lines[s - 1 : e]) if s and e else ""
                            if body and not no_summary:
                                code_summary = _call_gpt5_for_summary(func_info, body, api_key, base_url, model)
                        else:
                            body = "\n".join(lines[max(0, start - 1) : end]) if start and end else ""
                            if body and not no_summary:
                                code_summary = _call_gpt5_for_summary(
                                    {"signature": "", "docstring": "", "comments": []},
                                    body,
                                    api_key, base_url, model,
                                )
                else:
                    func_info = functions_by_name.get(method_name)
                    if func_info:
                        docstring = func_info.get("docstring", "") or ""
                        comments = list(func_info.get("comments", []) or [])
                        s, e = func_info.get("line_range", [start, end])
                        body = "\n".join(lines[s - 1 : e]) if s and e else "\n".join(lines[max(0, start - 1) : end])
                        if body and not no_summary:
                            code_summary = _call_gpt5_for_summary(func_info, body, api_key, base_url, model)
                    else:
                        body = "\n".join(lines[max(0, start - 1) : end]) if start and end else ""
                        if body and not no_summary:
                            code_summary = _call_gpt5_for_summary(
                                {"signature": "", "docstring": "", "comments": []},
                                body,
                                api_key, base_url, model,
                            )
                u["docstring"] = docstring
                u["comments"] = comments
                u["code_summary"] = code_summary
                u["class_name"] = class_name or ""
                u["class_signature"] = class_signature or ""
                u["class_docstring"] = class_docstring or ""
                u["class_comments"] = class_comments
                u["class_leading_comments"] = class_leading_comments
                u["class_code_summary"] = class_code_summary or code_summary
                result_units.append(u)
    finally:
        try:
            stop_container(h)
        except Exception:
            pass
    return result_units


def _truncate(s: str, _max: int = 500) -> str:
    s = (s or "").strip()
    return s[:_max] + "..." if len(s) > _max else s

def _format_one_class_unit(unit: Dict[str, Any]) -> str:
    name = unit.get("method_name", "")
    doc = _truncate(unit.get("docstring", ""), 400)
    comments = " ".join((unit.get("comments") or [])[:15])
    summary = _truncate(unit.get("code_summary", ""), 600)

    class_name = unit.get("class_name", "") or ""
    class_sig = unit.get("class_signature", "") or ""
    class_doc = _truncate(unit.get("class_docstring", ""), 400)
    class_comments_list: List[str] = []
    if unit.get("class_comments"):
        class_comments_list.extend(unit.get("class_comments") or [])
    if unit.get("class_leading_comments"):
        class_comments_list.extend(unit.get("class_leading_comments") or [])
    class_comments = " ".join(class_comments_list[:15])
    class_summary = _truncate(unit.get("class_code_summary", ""), 600)

    parts: List[str] = []
    if class_name:
        parts.append(f"Class: {class_name}")
        if class_sig:
            parts.append(f"Class signature: {class_sig}")
        if class_doc:
            parts.append(f"Class docstring: {class_doc}")
        if class_comments:
            parts.append(f"Class comments: {class_comments}")
        if class_summary:
            parts.append(f"Class summary: {class_summary}")

    parts.append(f"Method: {name}")
    if doc:
        parts.append(f"Method docstring: {doc}")
    if comments:
        parts.append(f"Method comments: {comments}")
    if summary:
        parts.append(f"Method/code summary: {summary}")

    return "\n".join(parts) + "\n"

def _call_llm_keywords(client: Any, model: str, system: str, user: str, timeout_s: int = 120) -> str:
    last_err: Optional[Exception] = None
    backoff = 1.5
    max_retries = 5
    for attempt in range(max_retries):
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
            if not resp or not getattr(resp, "choices", None):
                raise RuntimeError("empty response or no choices from LLM")
            content = (getattr(resp.choices[0].message, "content", None) or "").strip()
            if content:
                return content
        except Exception as e:
            last_err = e
        time.sleep(backoff)
        backoff = min(backoff * 1.8, 12.0)
    print(f"LLM call failed after {max_retries} retries: {last_err}", file=sys.stderr)
    return ""


def _call_llm_generic(client: Any, model: str, system: str, user: str, timeout_s: int = 120) -> str:
    """Call the LLM without forcing a keyword-list answer."""
    last_err: Optional[Exception] = None
    backoff = 1.5
    max_retries = 5
    for attempt in range(max_retries):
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
            if not resp or not getattr(resp, "choices", None):
                raise RuntimeError("empty response or no choices from LLM")
            content = (getattr(resp.choices[0].message, "content", None) or "").strip()
            if content:
                return content
        except Exception as e:
            last_err = e
        time.sleep(backoff)
        backoff = min(backoff * 1.8, 12.0)
    print(f"LLM call failed after {max_retries} retries: {last_err}", file=sys.stderr)
    return ""

def _keywords_for_cache(s: str) -> str:
    """Store keywords separated by ' / ', with no leading dash."""
    s = (s or "").strip()
    s = re.sub(r"^(\s*-\s*)+", "", s).strip()
    return s


def _parse_keywords_from_block(block: str) -> set:
    """Parse a keyword block into a lowercase set."""
    existing = set()
    block = _keywords_for_cache(block)
    if not block:
        return existing
    for part in re.split(r"\s*/\s*", block):
        part = part.strip()
        if part and part not in ("-", "—", " - ", " -") and len(part) > 1:
            existing.add(part.lower())
    return existing


def _merge_new_keywords(existing_block: str, new_keywords_str: str, max_new: int = 10) -> str:
    """Merge new keywords into an existing block and drop duplicates."""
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
        return _keywords_for_cache(existing_block) if existing_block.strip() else ""
    existing_clean = _keywords_for_cache(existing_block)
    if not existing_clean or "(none)" in existing_clean or "(no keywords" in existing_clean:
        return " / ".join(new_list)
    return existing_clean + " / " + " / ".join(new_list)


def _mine_class_step_keywords(
    client: Any,
    model: str,
    units: List[Dict[str, Any]],
    instruction: str,
    timeout_s: int,
) -> Tuple[str, str]:
    """Mine one keyword step from class-level units."""
    if not units:
        return "", "  - (no keywords)"
    parts = [_format_one_class_unit(u) for u in units[:30]]
    user = (
        f"You are given {len(parts)} performance-bug class/function samples. Each has: class or function name, docstring, comments, and a performance-relevant code summary (INTENT, GATES, HOTSPOTS, ALLOC, CALLS, SCALE, WASTE, AVOIDABLE).\n\n"
        f"{instruction}\n\n"
        "RULES: (1) Output ONLY single words, separated by ' / '. No phrases, no long API names unless very common (e.g. to_numpy, copy). "
        "(2) Each word MUST be grounded in the input (names, docstrings, comments, or code summary)—do not invent. "
        "(3) At most 10 words. No explanations.\n\n"
        "Samples:\n\n" + "\n---\n".join(parts)
    )
    system = "Output only single words as keywords. No phrases. Words must come from class/function names, docstrings, comments, or code summaries in the input. No reasoning."
    raw = _call_llm_keywords(client, model, system, user, timeout_s=timeout_s)
    if not raw:
        return "", "  - (no keywords)"
    keywords = []
    for line in raw.splitlines():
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
    unique = []
    for k in keywords:
        k = (k or "").strip()
        if not k or k in _skip or len(k) <= 1:
            continue
        k_low = k.lower()
        if k_low not in seen:
            seen.add(k_low)
            unique.append(k)
    unique = unique[:10]
    processed = "  - " + " / ".join(unique) if unique else "  - (no keywords)"
    return raw, processed

def write_class_level_system_txt(
    template_path: Path,
    output_path: Path,
    step1_keywords: str,
    step2_keywords: str,
    step3_keywords: str,
) -> None:
    """Write the three keyword blocks into file_auditor_step2_system.txt."""
    step1_anchor = "Tag performance-relevant work such as:"
    step2_anchor = "multiple code paths based on:"
    step3_anchor = "frequent execution paths, indicated by:"

    if output_path.exists():
        text = output_path.read_text(encoding="utf-8")
    else:
        text = template_path.read_text(encoding="utf-8")

    def normalize_one_leading_dash(kw: str) -> str:
        kw = (kw or "").strip()
        kw = re.sub(r"^(\s*-\s*)+", "", kw).strip()
        kw = re.sub(r"\s*/\s*-\s*", " / ", kw).strip()
        return kw

    def prepare_step1_block(kw: str) -> str:
        """Step 1 accepts lines like '- label : kw1 / kw2 / ...'."""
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

    step1_final = prepare_step1_block(step1_keywords or "")

    def prepare_step_cluster_block(kw: str) -> str:
        """Format each cluster line with a leading '  - '."""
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

    step2_final = prepare_step_cluster_block(step2_keywords or "")
    step3_final = prepare_step_cluster_block(step3_keywords or "")

    def replace_dash_block(content: str, anchor: str, replacement: str) -> str:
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

    text = replace_dash_block(text, step1_anchor, step1_final)
    text = replace_dash_block(text, step2_anchor, step2_final)
    text = replace_dash_block(text, step3_anchor, step3_final)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(text, encoding="utf-8")


def make_openai_client(api_key: str, base_url: str, timeout_s: int = 600) -> Any:
    try:
        from openai import OpenAI
    except ImportError as e:
        raise RuntimeError("pip install openai") from e
    return OpenAI(api_key=api_key, base_url=base_url.rstrip("/"), timeout=timeout_s)


def _estimate_tokens(text: str) -> int:
    """Approximate token count as one token per four characters."""
    if not text:
        return 0
    return max(1, len(text) // 4)


def _build_token_batches(
    items: List[Tuple[Any, str]],
    max_tokens: int,
) -> List[List[Tuple[Any, str]]]:
    """Split items into batches that stay under max_tokens."""
    if not items:
        return []

    def total_tokens(sub: List[Tuple[Any, str]]) -> int:
        return sum(_estimate_tokens(t) for _, t in sub)

    batches: List[List[Tuple[Any, str]]] = []

    def _split(sub: List[Tuple[Any, str]]) -> None:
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


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Mine class- and function-level performance keywords")
    p.add_argument("--perf-dir", type=Path, default=DEFAULT_PERF_DIR, help="issue JSON directory (default: dataset/knowledge-preparation)")
    p.add_argument("--type-stats-dir", type=Path, default=DEFAULT_TYPE_STATS_DIR, help="directory of buggy_method_type_from_*.json, used to keep the gen set")
    p.add_argument("--labels-dir", type=Path, default=DEFAULT_LABELS_DIR, help="buggy-method labels directory")
    p.add_argument("--cache-file", type=Path, default=DEFAULT_CACHE_FILE, help="keyword cache JSON")
    p.add_argument("--input-cache-file", type=Path, default=DEFAULT_INPUT_CACHE_FILE, help="class-level input cache JSON, including code summaries")
    p.add_argument("--cluster-cache-file", type=Path, default=DEFAULT_CLUSTER_CACHE_FILE, help="class-level cluster cache JSON")
    p.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE, help="file_auditor_step2 template path")
    p.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="write file_auditor_step2_system.txt")
    p.add_argument("--no-docker", action="store_true", help="do not use Docker or collect code and code summaries")
    p.add_argument("--no-llm", action="store_true", help="do not call the LLM; write the output from the cache")
    p.add_argument("--no-summary", action="store_true", help="do not call the code-summary LLM; mine from existing docstrings and comments")
    p.add_argument("--api-key", type=str, default="", help="API key (default: OPENAI_API_KEY)")
    p.add_argument("--base-url", type=str, default="", help="API base URL (default: OPENAI_BASE_URL)")
    p.add_argument("--model", type=str, default=MODEL, help="model name")
    p.add_argument("--force-refresh", action="store_true", help="ignore the cache and mine again")
    p.add_argument("--parallel-workers", type=int, default=5, help="issues per batch and parallel workers (default: 5)")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    api_key = resolve_api_key(args.api_key)
    base_url = resolve_base_url(args.base_url)
    if not args.labels_dir.exists():
        print(f"Error: labels dir not found: {args.labels_dir}")
        sys.exit(1)
    if not args.type_stats_dir.exists():
        print(f"Error: type-stats dir not found: {args.type_stats_dir} (gen-set filtering needs buggy_method_type_from_*.json)")
        sys.exit(1)

    _log("Loading labels, performance issues, and buggy method types (gen set only)...")
    labels = load_labels(args.labels_dir)
    perf_by_sw = load_performance_issues(args.perf_dir) if args.perf_dir.exists() else {}
    type_by_key = load_buggy_method_types(args.type_stats_dir)
    units = build_class_level_units(labels, perf_by_sw, type_by_key)
    _log(f"Gen set class-level units: {len(units)}")

    key_to_units: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
    for u in units:
        k = (u["software_key"], u["issue_id"])
        key_to_units.setdefault(k, []).append(u)

    keywords_cache_path = args.cache_file.resolve()
    input_cache_path = args.input_cache_file.resolve()
    cluster_cache_path = args.cluster_cache_file.resolve()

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

    class_level_inputs: Dict[str, Any] = dict(cache_inputs.get("class_level_inputs") or {})
    if not class_level_inputs and cache_keywords.get("units_with_summary"):
        migrated = 0
        for u in cache_keywords.get("units_with_summary") or []:
            if not isinstance(u, dict):
                continue
            sk = u.get("software_key")
            iid = u.get("issue_id")
            name = u.get("method_name")
            if not sk or iid is None or not name:
                continue
            sid = f"{sk}#{iid}#{name}"
            class_level_inputs[sid] = u
            migrated += 1
        if migrated:
            cache_inputs["class_level_inputs"] = class_level_inputs
            cache_inputs.setdefault("meta", {})["migrated_from_keywords"] = migrated
            input_cache_path.parent.mkdir(parents=True, exist_ok=True)
            input_cache_path.write_text(json.dumps(cache_inputs, ensure_ascii=False, indent=2), encoding="utf-8")
            _log(f"Migrated {migrated} units_with_summary from keywords cache into inputs cache.")

    need_fetch_keys: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
    if not args.no_docker:
        for u in units:
            sid = f"{u['software_key']}#{u['issue_id']}#{u['method_name']}"
            if args.force_refresh or sid not in class_level_inputs:
                k = (u["software_key"], u["issue_id"])
                need_fetch_keys.setdefault(k, []).append(u)

    if need_fetch_keys and not args.no_summary and not api_key:
        print("Error: set OPENAI_API_KEY or pass --api-key (code summary needs an API)")
        sys.exit(1)
    if need_fetch_keys and not args.no_summary and not base_url:
        print("Error: set OPENAI_BASE_URL or pass --base-url (code summary needs an API)")
        sys.exit(1)

    if need_fetch_keys and not args.no_summary:
        try:
            import requests  # noqa: F401
        except ImportError:
            print(
                "Error: code summary needs requests in this environment. "
                "Run: pip install requests\n"
            )
            sys.exit(1)

    if need_fetch_keys:
        _log("Fetching file content and generating code summaries per issue...")
        keys_sorted = list(need_fetch_keys.keys())
        batch_size_issues = args.parallel_workers
        for i in range(0, len(keys_sorted), batch_size_issues):
            batch_keys = keys_sorted[i : i + batch_size_issues]
            _log(
                f"  Batch {i // batch_size_issues + 1}/"
                f"{(len(keys_sorted) + batch_size_issues - 1) // batch_size_issues}: {len(batch_keys)} issues"
            )
            with ThreadPoolExecutor(max_workers=len(batch_keys)) as ex:
                future_to_key = {
                    ex.submit(
                        get_class_level_input_for_issue,
                        k[0],
                        k[1],
                        need_fetch_keys[k],
                        args.no_docker,
                        api_key,
                        base_url,
                        args.model,
                        args.no_summary,
                    ): k
                    for k in batch_keys
                }
                for future in as_completed(future_to_key):
                    key = future_to_key[future]
                    try:
                        fetched_units = future.result()
                        for fu in fetched_units:
                            sk = fu.get("software_key")
                            iid = fu.get("issue_id")
                            name = fu.get("method_name")
                            if not sk or iid is None or not name:
                                continue
                            sid = f"{sk}#{iid}#{name}"
                            class_level_inputs[sid] = fu
                    except Exception as e:
                        _log(f"  Failed {key[0]}/{key[1]}: {e}")

            cache_inputs["class_level_inputs"] = class_level_inputs
            meta_in = cache_inputs.setdefault("meta", {})
            meta_in["last_updated"] = datetime.now(timezone.utc).isoformat()
            meta_in["inputs_count"] = len(class_level_inputs)
            input_cache_path.parent.mkdir(parents=True, exist_ok=True)
            input_cache_path.write_text(json.dumps(cache_inputs, ensure_ascii=False, indent=2), encoding="utf-8")
            _log(f"  Input cache written, total units with summary={len(class_level_inputs)}")
            time.sleep(0.3)

    def _unit_id(u: Dict[str, Any]) -> str:
        return f"{u['software_key']}#{u['issue_id']}#{u['method_name']}"

    units_with_summary: List[Dict[str, Any]] = []
    for u in units:
        sid = _unit_id(u)
        if sid in class_level_inputs:
            units_with_summary.append(class_level_inputs[sid])
        else:
            units_with_summary.append(u)

    step1_kw = cache_keywords.get("class_level_keywords_step1", "")
    step2_kw = cache_keywords.get("class_level_keywords_step2", "")
    step3_kw = cache_keywords.get("class_level_keywords_step3", "")

    step1_llm_raw_list: List[str] = list(cache_keywords.get("class_level_step1_llm_raw_batches") or [])
    step2_llm_raw_list: List[str] = list(cache_keywords.get("class_level_step2_llm_raw_batches") or [])
    step3_llm_raw_list: List[str] = list(cache_keywords.get("class_level_step3_llm_raw_batches") or [])

    class_cluster_labels: List[str] = list(cache_cluster.get("class_cluster_labels") or [])
    class_sample_to_cluster: Dict[str, str] = dict(cache_cluster.get("class_sample_to_cluster") or {})
    class_cluster_keywords: Dict[str, str] = dict(cache_cluster.get("class_cluster_keywords") or {})
    class_cluster_labels_llm_raw: List[str] = list(cache_cluster.get("class_cluster_labels_llm_raw_batches") or [])
    class_cluster_assign_llm_raw: List[str] = list(cache_cluster.get("class_cluster_assign_llm_raw_batches") or [])
    class_cluster_keywords_llm_raw: List[str] = list(cache_cluster.get("class_cluster_keywords_llm_raw_batches") or [])

    meta = dict(cache_keywords.get("meta") or {})
    meta.setdefault("units_n", len(units))
    meta["units_with_summary_n"] = len(units_with_summary)

    if (not step1_kw or "(no keywords" in (step1_kw or "")) and class_cluster_labels and class_cluster_keywords:
        lines_for_step1_from_cache: List[str] = []
        for label in class_cluster_labels:
            kw_str = (class_cluster_keywords.get(label) or "").strip()
            if not kw_str:
                continue
            lines_for_step1_from_cache.append(f"- {label} : {kw_str}")
        if lines_for_step1_from_cache:
            step1_kw = "\n".join(lines_for_step1_from_cache)

    def _has_real_keywords(kw: str) -> bool:
        s = (kw or "").strip()
        if not s:
            return False
        if "(no keywords" in s or "(none)" in s:
            return False
        return True

    need_llm = not args.no_llm and (
        args.force_refresh or not (_has_real_keywords(step1_kw) and _has_real_keywords(step2_kw) and _has_real_keywords(step3_kw))
    )

    if need_llm:
        if not api_key:
            print("Error: set OPENAI_API_KEY or pass --api-key (keyword mining needs an API)")
            sys.exit(1)
        if not base_url:
            print("Error: set OPENAI_BASE_URL or pass --base-url (keyword mining needs an API)")
            sys.exit(1)

        client = make_openai_client(api_key, base_url, timeout_s=600)
        timeout_s = 600
        max_tokens_per_batch = 300000

        def _format_unit_for_cluster(u: Dict[str, Any]) -> str:
            name = u.get("method_name", "")
            title = u.get("issue_title", "")
            desc = _truncate(u.get("issue_description", ""), 600)
            bmt = u.get("buggy_method_type", "")
            core = _format_one_class_unit(u)
            return (
                f"[{u.get('software_key', '')} issue #{u.get('issue_id', '')}:{name}]\n"
                f"Buggy method type: {bmt}\n"
                f"Issue title: {title}\n"
                f"Issue description: {desc}\n"
                f"{core}"
            )

        items_for_step1: List[Tuple[str, str]] = [(_unit_id(u), _format_unit_for_cluster(u)) for u in units_with_summary]

        need_step1_labels = args.force_refresh or not class_cluster_labels
        need_step1_assign = args.force_refresh or len(class_sample_to_cluster) < len(units_with_summary)
        need_step1_keywords = args.force_refresh or not class_cluster_keywords

        if need_step1_labels and items_for_step1:
            _log("Step1: mining cluster labels from all class/function units...")
            batches_for_labels = _build_token_batches(items_for_step1, max_tokens=max_tokens_per_batch)
            cluster_labels_map: Dict[str, str] = {}

            for bi, batch_items in enumerate(batches_for_labels):
                sample_texts = [t for _, t in batch_items]
                user = (
                    "You will see multiple performance-bug class/function samples. "
                    "Each sample includes class/function name, docstring, comments, buggy method type, and a performance-focused code summary.\n\n"
                    "Task: Propose fewer than 10 cluster labels that semantically group buggy classes/functions by their behavior or role. "
                    "Each label should be a single English word if possible (short phrase only when truly necessary) that "
                    "captures a distinctive type of performance-sensitive class/function (e.g., 'indexing', 'aggregation', 'io', 'parsing').\n\n"
                    "Output format: one cluster per line, exactly in the form:\n"
                    "- label: short one-line description\n\n"
                    "Do not output any other text.\n\n"
                    "Samples:\n\n"
                    + "\n===== SAMPLE SEPARATOR =====\n".join(sample_texts)
                )
                system = (
                    "You are a deep reasoning assistant for performance bugs. "
                    "Given many class/function-level samples, you must propose a small set of high-level cluster labels (<10) "
                    "that describe typical kinds of buggy classes/functions. Output only lines of the form '- label: description'."
                )
                raw = _call_llm_generic(client, args.model, system, user, timeout_s=timeout_s)
                if raw:
                    class_cluster_labels_llm_raw.append(raw)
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
                    if low not in cluster_labels_map:
                        cluster_labels_map[low] = label
                    if len(cluster_labels_map) >= 10:
                        break
                if len(cluster_labels_map) >= 10:
                    break

            class_cluster_labels = list(cluster_labels_map.values())
            _log(f"Step1: mined {len(class_cluster_labels)} cluster labels.")

            cache_cluster["class_cluster_labels"] = class_cluster_labels
            cache_cluster["class_cluster_labels_llm_raw_batches"] = class_cluster_labels_llm_raw
            cluster_cache_path.parent.mkdir(parents=True, exist_ok=True)
            cluster_cache_path.write_text(json.dumps(cache_cluster, ensure_ascii=False, indent=2), encoding="utf-8")

        if class_cluster_labels and need_step1_assign and items_for_step1:
            _log("Step1: assigning samples to clusters (per-sample)...")
            labels_repr = ", ".join(class_cluster_labels)
            total_units = len(items_for_step1)
            for idx, (sid, text) in enumerate(items_for_step1, start=1):
                if not args.force_refresh and sid in class_sample_to_cluster:
                    continue
                _log(f"  [Step1-assign] {idx}/{total_units} assigning cluster for {sid} ...")
                user = (
                    "You are given ONE performance-bug class/function sample and a fixed list of cluster labels.\n\n"
                    f"Cluster labels: [{labels_repr}]\n\n"
                    "For this sample, choose exactly ONE best-fitting label from this list. "
                    "Output format: exactly 'sample_id -> label', where sample_id is the id after 'Sample ' "
                    "(e.g. pandas#52016#DataFrameGroupBy.aggregate).\n"
                    "Do not output any explanations.\n\n"
                    f"Sample {sid}:\n{text}"
                )
                system = (
                    "You are a semantic clustering assistant for performance bugs. "
                    "Assign the given class/function sample to exactly one of the provided labels. "
                    "Output only one mapping line in the form 'sample_id -> label'."
                )
                raw = _call_llm_generic(client, args.model, system, user, timeout_s=timeout_s)
                if raw:
                    class_cluster_assign_llm_raw.append(raw)
                    assigned = False
                    for line in raw.splitlines():
                        line = line.strip()
                        if "->" not in line:
                            continue
                        parts = [p.strip() for p in line.split("->", 1)]
                        if len(parts) != 2:
                            continue
                        sid_out, label = parts
                        if not sid_out or not label:
                            continue
                        if sid_out != sid:
                            continue
                        if label not in class_cluster_labels:
                            continue
                        class_sample_to_cluster[sid] = label
                        assigned = True
                        _log(f"  [Step1-assign] assigned {sid} -> {label}")
                        break
                    if not assigned:
                        _log(f"  [Step1-assign] WARNING: no valid cluster label parsed for {sid}")
                    cache_cluster["class_sample_to_cluster"] = class_sample_to_cluster
                    cache_cluster["class_cluster_assign_llm_raw_batches"] = class_cluster_assign_llm_raw
                    cluster_cache_path.parent.mkdir(parents=True, exist_ok=True)
                    cluster_cache_path.write_text(
                        json.dumps(cache_cluster, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )

        if class_cluster_labels and class_sample_to_cluster and need_step1_keywords:
            _log("Step1: mining keywords within each cluster...")
            cluster_keywords: Dict[str, str] = {}
            for label in class_cluster_labels:
                cluster_units: List[Dict[str, Any]] = []
                for u in units_with_summary:
                    sid = _unit_id(u)
                    if class_sample_to_cluster.get(sid) == label:
                        cluster_units.append(u)
                if not cluster_units:
                    continue
                items_cluster: List[Tuple[str, str]] = [(_unit_id(u), _format_one_class_unit(u)) for u in cluster_units]
                batches_cluster = _build_token_batches(items_cluster, max_tokens=max_tokens_per_batch)
                keywords_for_label: List[str] = []
                for batch_items in batches_cluster:
                    sample_texts = [t for _, t in batch_items]
                    user = (
                        f"You are given performance-bug class/function samples that all belong to the same semantic cluster '{label}'.\n\n"
                        "Each sample includes class/function name, docstring, comments, buggy method type, and a performance-focused code summary.\n\n"
                        "From these, extract at most 10 single-word English keywords (separated by ' / ') that best characterize "
                        "the performance-relevant behavior of this cluster. Keywords must be grounded in class/function names, "
                        "comments, docstrings, or code summaries—do not invent.\n\n"
                        "Output ONLY the keywords in a single line, like:\n"
                        "kw1 / kw2 / kw3\n\n"
                        "Samples:\n\n" + "\n===== SAMPLE SEPARATOR =====\n".join(sample_texts)
                    )
                    system = (
                        "You are a deep reasoning assistant for performance bugs. "
                        "Summarize this cluster with at most 10 grounded, single-word keywords. "
                        "Output only 'kw1 / kw2 / ...' without explanations."
                    )
                    raw = _call_llm_keywords(client, args.model, system, user, timeout_s=timeout_s)
                    if raw:
                        class_cluster_keywords_llm_raw.append(raw)
                    tmp_keywords: List[str] = []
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
                                subwords = [
                                    w.strip() for w in re.split(r"[\s\-_]+", part) if len(w.strip()) > 1
                                ]
                                part = max(subwords, key=len) if subwords else (
                                    part.split()[0] if part.split() else part
                                )
                            if part and len(part) > 1:
                                tmp_keywords.append(part)
                    seen_kw: set = set()
                    for k in tmp_keywords:
                        low = k.lower()
                        if low not in seen_kw:
                            seen_kw.add(low)
                            keywords_for_label.append(k)
                final_seen: set = set()
                final_kw: List[str] = []
                for k in keywords_for_label:
                    low = k.lower()
                    if low not in final_seen:
                        final_seen.add(low)
                        final_kw.append(k)
                    if len(final_kw) >= 10:
                        break
                if final_kw:
                    cluster_keywords[label] = " / ".join(final_kw)

            class_cluster_keywords = cluster_keywords
            cache_cluster["class_cluster_keywords"] = class_cluster_keywords
            cache_cluster["class_cluster_keywords_llm_raw_batches"] = class_cluster_keywords_llm_raw
            cluster_cache_path.parent.mkdir(parents=True, exist_ok=True)
            cluster_cache_path.write_text(json.dumps(cache_cluster, ensure_ascii=False, indent=2), encoding="utf-8")

            lines_for_step1: List[str] = []
            for label in class_cluster_labels:
                kw_str = class_cluster_keywords.get(label, "").strip()
                if not kw_str:
                    continue
                lines_for_step1.append(f"- {label} : {kw_str}")
            step1_kw = "\n".join(lines_for_step1) if lines_for_step1 else "  - (no keywords yet)"

            meta["last_updated"] = datetime.now(timezone.utc).isoformat()
            meta["step1_cluster_label_count"] = len(class_cluster_labels)
            meta["step1_cluster_assign_n"] = len(class_sample_to_cluster)

        step2_units = [u for u in units_with_summary if "route-split" in (u.get("buggy_method_type") or "")]
        step3_units = [u for u in units_with_summary if "hot data-path" in (u.get("buggy_method_type") or "")]

        if class_cluster_labels and class_sample_to_cluster and step2_units and (args.force_refresh or not _keywords_for_cache(step2_kw or "")):
            _log("Step2: mining cluster-wise keywords for route-split units...")
            lines_for_step2: List[str] = []
            for label in class_cluster_labels:
                cluster_step2_units: List[Dict[str, Any]] = []
                for u in step2_units:
                    sid = _unit_id(u)
                    if class_sample_to_cluster.get(sid) == label:
                        cluster_step2_units.append(u)
                if not cluster_step2_units:
                    continue
                items_cluster: List[Tuple[str, str]] = [(_unit_id(u), _format_one_class_unit(u)) for u in cluster_step2_units]
                batches_cluster = _build_token_batches(items_cluster, max_tokens=max_tokens_per_batch)
                cluster_keywords_step2: List[str] = []
                for batch_items in batches_cluster:
                    sample_texts = [t for _, t in batch_items]
                    user = (
                        f"You are given 'route-split' performance-bug class/function samples that all belong to the same semantic cluster '{label}'.\n\n"
                        "Each sample includes class/function name, docstring, comments, buggy method type, and a performance-focused code summary.\n\n"
                        "From these, extract at most 15 single-word English keywords (separated by ' / ') that best characterize "
                        "dispatch, branching, multiple strategies, or dtype/shape-based routing behavior for this cluster. "
                        "Keywords must be grounded in class/function names, comments, docstrings, or code summaries—do not invent.\n\n"
                        "Output ONLY the keywords in a single line, like:\n"
                        "kw1 / kw2 / kw3\n\n"
                        "Samples:\n\n" + "\n===== SAMPLE SEPARATOR =====\n".join(sample_texts)
                    )
                    system = (
                        "You are a deep reasoning assistant for performance bugs. "
                        "Summarize this 'route-split' cluster with at most 15 grounded, single-word keywords. "
                        "Output only 'kw1 / kw2 / ...' without explanations."
                    )
                    raw = _call_llm_keywords(client, args.model, system, user, timeout_s=timeout_s)
                    if raw:
                        step2_llm_raw_list.append(raw)
                    tmp_keywords: List[str] = []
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
                                subwords = [
                                    w.strip() for w in re.split(r"[\s\-_]+", part) if len(w.strip()) > 1
                                ]
                                part = max(subwords, key=len) if subwords else (
                                    part.split()[0] if part.split() else part
                                )
                            if part and len(part) > 1:
                                tmp_keywords.append(part)
                    seen2: set = set()
                    for k in tmp_keywords:
                        low = k.lower()
                        if low not in seen2:
                            seen2.add(low)
                            cluster_keywords_step2.append(k)
                        if len(cluster_keywords_step2) >= 15:
                            break
                if cluster_keywords_step2:
                    lines_for_step2.append(f"- {label} : " + " / ".join(cluster_keywords_step2))
            step2_kw = "\n".join(lines_for_step2) if lines_for_step2 else "  - (no keywords)"

        if class_cluster_labels and class_sample_to_cluster and step3_units and (args.force_refresh or not _keywords_for_cache(step3_kw or "")):
            _log("Step3: mining cluster-wise keywords for hot data-path units...")
            lines_for_step3: List[str] = []
            for label in class_cluster_labels:
                cluster_step3_units: List[Dict[str, Any]] = []
                for u in step3_units:
                    sid = _unit_id(u)
                    if class_sample_to_cluster.get(sid) == label:
                        cluster_step3_units.append(u)
                if not cluster_step3_units:
                    continue
                items_cluster: List[Tuple[str, str]] = [(_unit_id(u), _format_one_class_unit(u)) for u in cluster_step3_units]
                batches_cluster = _build_token_batches(items_cluster, max_tokens=max_tokens_per_batch)
                cluster_keywords_step3: List[str] = []
                for batch_items in batches_cluster:
                    sample_texts = [t for _, t in batch_items]
                    user = (
                        f"You are given 'hot data-path' performance-bug class/function samples that all belong to the same semantic cluster '{label}'.\n\n"
                        "Each sample includes class/function name, docstring, comments, buggy method type, and a performance-focused code summary.\n\n"
                        "From these, extract at most 15 single-word English keywords (separated by ' / ') that best characterize "
                        "frequently-used or hot execution paths for this cluster. "
                        "Keywords must be grounded in class/function names, comments, docstrings, or code summaries—do not invent.\n\n"
                        "Output ONLY the keywords in a single line, like:\n"
                        "kw1 / kw2 / kw3\n\n"
                        "Samples:\n\n" + "\n===== SAMPLE SEPARATOR =====\n".join(sample_texts)
                    )
                    system = (
                        "You are a deep reasoning assistant for performance bugs. "
                        "Summarize this 'hot data-path' cluster with at most 15 grounded, single-word keywords. "
                        "Output only 'kw1 / kw2 / ...' without explanations."
                    )
                    raw = _call_llm_keywords(client, args.model, system, user, timeout_s=timeout_s)
                    if raw:
                        step3_llm_raw_list.append(raw)
                    tmp_keywords: List[str] = []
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
                                subwords = [
                                    w.strip() for w in re.split(r"[\s\-_]+", part) if len(w.strip()) > 1
                                ]
                                part = max(subwords, key=len) if subwords else (
                                    part.split()[0] if part.split() else part
                                )
                            if part and len(part) > 1:
                                tmp_keywords.append(part)
                    seen3: set = set()
                    for k in tmp_keywords:
                        low = k.lower()
                        if low not in seen3:
                            seen3.add(low)
                            cluster_keywords_step3.append(k)
                        if len(cluster_keywords_step3) >= 15:
                            break
                if cluster_keywords_step3:
                    lines_for_step3.append(f"- {label} : " + " / ".join(cluster_keywords_step3))
            step3_kw = "\n".join(lines_for_step3) if lines_for_step3 else "  - (no keywords)"

        cache_keywords.update(
            {
                "class_level_keywords_step1": step1_kw,
                "class_level_keywords_step2": _keywords_for_cache(step2_kw or ""),
                "class_level_keywords_step3": _keywords_for_cache(step3_kw or ""),
                "meta": meta,
                "class_level_step1_llm_raw_batches": step1_llm_raw_list,
                "class_level_step2_llm_raw_batches": step2_llm_raw_list,
                "class_level_step3_llm_raw_batches": step3_llm_raw_list,
            }
        )
        keywords_cache_path.parent.mkdir(parents=True, exist_ok=True)
        keywords_cache_path.write_text(json.dumps(cache_keywords, ensure_ascii=False, indent=2), encoding="utf-8")
        _log("All class-level keywords (Step1/Step2/Step3) written to keywords cache.")
    else:
        if not step1_kw and not step2_kw and not step3_kw:
            _log("No cached keywords and --no-llm: nothing to write. Set OPENAI_API_KEY and run without --no-llm.")
            sys.exit(0)

    _log(f"All class-level keywords ready. Writing target file now: {args.output}")
    write_class_level_system_txt(
        args.template,
        args.output,
        step1_kw or "  - (no keywords yet)",
        step2_kw or "  - (no keywords yet)",
        step3_kw or "  - (no keywords yet)",
    )
    _log(f"Done. Wrote: {args.output}")


if __name__ == "__main__":
    main()
