#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Build verify-system priors from pytest-benchmark + cProfile runs.

For each sample, an LLM emits the full pytest-benchmark module (tests + profile_entry_test_* hooks),
written under verify/generated_tests/<repo>/<issue>/; Docker runs benchmark pre/post and cProfile pre/post,
with LLM repair up to PROFILE_CPROFILE_MAX_ATTEMPTS rounds. Then a second LLM call writes one prior line.

Each successful sample produces one prior line inserted under the matching intent in
auditor_verify_system.txt.base. The line format matches the tester-style pipe fields:

  Buggy method feature: ... | Benchmark: ... | cProfile: ... | Verify signal: ...

The template file is rendered with one bullet per line: "- <prior>\\n".

Only samples with status=success are appended to the cache jsonl; failures are not cached and are retried on the next run.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shlex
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
    DEFAULT_BUG_REPORT_DIR,
    DEFAULT_LABELS_DIR,
    DEFAULT_TYPE_STATS_DIR,
    canonical_repo,
    iter_issue_json_files,
    resolve_api_key,
    resolve_base_url,
)


DEFAULT_MODEL = "DeepSeek-V4-Flash"

ROOT = Path(__file__).resolve().parent
PROMPT_ROOT = ROOT.parent

DEFAULT_TEMPLATE = ROOT / "auditor_verify_system.txt.base"
DEFAULT_OUTPUT = ROOT / "auditor_verify_system.txt"
DEFAULT_TESTS_ROOT = PROMPT_ROOT / "tester" / "generated_tests"
DEFAULT_VERIFY_TESTS_ROOT = ROOT / "generated_tests"
DEFAULT_CACHE_FILE = ROOT / ".verify_priors_cache.jsonl"
DEFAULT_TYPE_STATS = DEFAULT_TYPE_STATS_DIR
DEFAULT_PERF_DIR = DATASET_KP

STATUS_SUCCESS = "success"
STATUS_SKIPPED = "skipped"

_PERMANENT_FAILURE_STATUSES: set = {
    "no_image",
    "profile_llm_failed",
    "benchmark_missing",
    "cprofile_incomplete",
    "llm_failed",
    "regression_not_confirmed",
}

REGRESSION_GATE_RATIO = 1.05

PROFILE_CPROFILE_MAX_ATTEMPTS = 5

VERIFY_PRIOR_FORMAT_SPEC = (
    "Buggy method functionality: ... | Buggy method feature: ... | Benchmark: ... | cProfile: ... | Verify signal: ..."
)

MAX_TEST_CODE_CHARS = 24000
MAX_CODE_DIFF_CHARS = 200_000

_DEFAULT_GPT5_MAX_COMPLETION_TOKENS = 128_000

LLM_SYSTEM_NO_THINKING_SUFFIX = (
    "\n\nOutput policy: Do not output internal reasoning, chain-of-thought, or hidden thinking. "
    "Do not emit redacted_thinking / think / scratchpad blocks or any \"thinking\" sections in the reply. "
    "Respond only with the required JSON or structured output, with no preamble or explanation.\n"
)


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _one_line(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip())


def _apply_gpt5_completion_budget(model: str, payload: Dict[str, Any]) -> None:
    """Set max_completion_tokens for GPT-5 family and clamp to model-supported caps."""
    if "gpt-5" not in (model or "").lower():
        return
    model_l = (model or "").lower()
    supported_cap = 128_000
    raw = (os.environ.get("PERF_AUDITOR_VERIFY_MAX_COMPLETION_TOKENS") or "").strip()
    try:
        n = int(raw) if raw else _DEFAULT_GPT5_MAX_COMPLETION_TOKENS
    except ValueError:
        n = _DEFAULT_GPT5_MAX_COMPLETION_TOKENS
    requested = max(1024, n)
    payload["max_completion_tokens"] = min(requested, supported_cap)
    if requested != payload["max_completion_tokens"]:
        log(
            f"[LLM] model={model_l!r}: requested max_completion_tokens={requested} "
            f"clamped to supported cap {supported_cap}"
        )
    log(f"[LLM] model={model!r}: max_completion_tokens={payload['max_completion_tokens']}")


def clamp_text(s: str, max_chars: int) -> str:
    s = s or ""
    if max_chars <= 0 or len(s) <= max_chars:
        return s
    head = max_chars // 2
    tail = max_chars - head
    return s[:head] + "\n...[TRUNCATED]...\n" + s[-tail:]


def normalize_prior_line(s: str) -> str:
    t = _one_line(s)
    if t.startswith("- "):
        t = t[2:].strip()
    return t


PRIOR_FIELD_KEYS: List[str] = [
    "Buggy method functionality",
    "Buggy method feature",
    "Benchmark",
    "cProfile",
    "Verify signal",
]

PRIOR_PLACEHOLDER_VALUES: set = {
    "verified",
    "verified_suspect",
    "verified suspect",
    "skip",
    "skipped",
    "n/a",
    "na",
    "none",
    "null",
    "0",
    "unknown",
    "tbd",
    "todo",
    "no signal",
    "no_signal",
    "not applicable",
    "hot_data_path",
    "route_split",
    "other",
    "profile-entry",
    "profile entry",
}


def _extract_section(text: str, key: str, others: List[str]) -> str:
    i = text.find(key)
    if i == -1:
        return ""
    start = i + len(key)
    end = len(text)
    for k in others:
        j = text.find(k, start)
        if j != -1:
            end = min(end, j)
    return text[start:end].strip(" |")


def _split_prior_fields(s: str) -> Dict[str, str]:
    """Parse a prior line into the 4 named fields, ignoring the deterministic addendum.

    The addendum (build_prefx_perf_tail) is appended after the 4 model-written fields
    inside the same "Verify signal: ..." segment via " | Pre-fix evidence addendum: ...".
    For validation, we only inspect the model-written portion of each field, so we cut
    "Verify signal" at the addendum marker if present.
    """
    t = normalize_prior_line(s)
    if not t:
        return {}
    keys = [f"{k}:" for k in PRIOR_FIELD_KEYS]
    fields: Dict[str, str] = {}
    for k in keys:
        v = _extract_section(t, k, [x for x in keys if x != k])
        fields[k.rstrip(":")] = v.strip()
    vs = fields.get("Verify signal", "")
    for marker in (" | Pre-fix evidence addendum:", "Pre-fix evidence addendum:"):
        idx = vs.find(marker)
        if idx != -1:
            fields["Verify signal"] = vs[:idx].rstrip(" |").strip()
            break
    return fields


def _is_placeholder_value(v: str) -> bool:
    t = re.sub(r"\s+", " ", (v or "").strip().lower()).strip(".,;:!? |")
    if not t:
        return True
    if t in PRIOR_PLACEHOLDER_VALUES:
        return True
    parts = [p.strip() for p in re.split(r"[|,;]", t) if p.strip()]
    if parts and all(p in PRIOR_PLACEHOLDER_VALUES for p in parts):
        return True
    return False


_NODEID_RE = re.compile(r"\b[\w\-]+_tester\.py::\w+|::test_\w+|\btest_\w[\w\-]*", re.I)
_TIME_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:µs|us|ms|s)\b|\d+(?:\.\d+)?e[+-]?\d+\s*s\b",
    re.I,
)
_PCT_OR_SHARE_RE = re.compile(r"\d+(?:\.\d+)?\s*%|\bshare\b|\btop50\b", re.I)
_NATIVE_INVISIBLE_RE = re.compile(
    r"(?i)c[\-\s]?level|native[\-\s]?(?:frame|invisible|method)?|cython|"
    r"cprofile (?:is )?(?:blind|invisible|cannot|unable|not visible)|"
    r"invisible to (?:python|cprofile)|hidden in native|not measurable from (?:python|cprofile)"
)
_VERIFY_VERDICT_RE = re.compile(
    r"(?i)reprodu|dominat|capture[s]?|share|sufficient|insufficient|absent|invisible|"
    r"harness|noise|regress|nodeid|signal|trigger|expose"
)
_BUG_MECHANISM_HINTS = (
    "quadratic",
    "n_alloc",
    "resize",
    "amortiz",
    "scalar",
    "loop",
    "vectoriz",
    "memoiz",
    "cache",
    "redundant",
    "copy",
    "densif",
    "branch",
    "dispatch",
    "wrapper",
    "alloc",
    "recomput",
    "overhead",
    "fallback",
    "object dtype",
    "per-element",
    "per element",
    "construct",
    "concat",
    "factoriz",
    "argsort",
    "indexing",
)


def validate_verify_prior(s: str) -> List[str]:
    """Return human-readable violation messages; empty list = valid.

    Field-level requirements (kept aligned with the system prompt contracts):
      - All 4 fields present and non-empty.
      - No single-token placeholders ("verified", "skip", "0", intent names, ...).
      - `Buggy method feature` is long enough to carry mechanism + trigger evidence
        and contains at least one mechanism-class keyword.
      - `Benchmark` cites a pytest nodeid OR a pre timing scalar (s/ms/us/scientific).
      - `cProfile` cites a share/percentage OR explicitly states the suspect is
        native/Cython-invisible to cProfile.
      - `Verify signal` contains a verdict-style token (reproduce/dominate/share/...).
    """
    violations: List[str] = []
    fields = _split_prior_fields(s)
    if not fields:
        violations.append("output is empty or could not be parsed into fields")
        return violations
    required_keys = ["Buggy method feature", "Benchmark", "cProfile", "Verify signal"]
    for k in required_keys:
        if not fields.get(k, "").strip():
            violations.append(f"`{k}` field is missing or empty")
    if violations:
        return violations
    present_keys = [k for k in PRIOR_FIELD_KEYS if fields.get(k, "").strip()]
    for k in present_keys:
        if _is_placeholder_value(fields[k]):
            violations.append(
                f"`{k}` is a placeholder/echo value (e.g. 'verified', 'skip', 'N/A', "
                f"'hot_data_path'); replace with grounded content per the field contract"
            )
    func = fields.get("Buggy method functionality", "")
    if func and len(func) < 30:
        violations.append(
            "`Buggy method functionality` is too short; must describe the normal purpose "
            "of the method(s) in at least 30 characters"
        )
    bm = fields["Buggy method feature"]
    if len(bm) < 60:
        violations.append(
            "`Buggy method feature` is too short; must cover identity + mechanism class + "
            "trigger condition + evidence link (>=60 chars)"
        )
    if not any(h in bm.lower() for h in _BUG_MECHANISM_HINTS):
        violations.append(
            "`Buggy method feature` must name a concrete performance mechanism "
            "(e.g. quadratic/unamortized resize, scalar fallback, redundant recomputation, "
            "unnecessary copy or densification, branch-into-slow-path, dispatch overhead, ...)"
        )
    bench = fields["Benchmark"]
    if not (_NODEID_RE.search(bench) or _TIME_RE.search(bench)):
        violations.append(
            "`Benchmark` must cite at least one pytest nodeid "
            "(e.g. <repo>_<id>_tester.py::test_*) and/or a pre timing scalar (s/ms/µs)"
        )
    cp = fields["cProfile"]
    if not (_PCT_OR_SHARE_RE.search(cp) or _NATIVE_INVISIBLE_RE.search(cp)):
        violations.append(
            "`cProfile` must give a share/percentage of suspect cumtime in top50 "
            "(e.g. '~70%') OR explicitly state that the suspect is native/Cython-level "
            "and invisible to cProfile"
        )
    vs = fields["Verify signal"]
    if not _VERIFY_VERDICT_RE.search(vs):
        violations.append(
            "`Verify signal` must include a verdict using terms like reproduce/dominate/"
            "share/signal/regression/native-invisible/harness-noise"
        )
    forbidden_post = ("post-fix", "post fix", "after fix", " patch ", "patched", "the fix")
    joined = " ".join(fields.values()).lower()
    if any(tok in joined for tok in forbidden_post):
        violations.append(
            "prior must not discuss fixes/post-fix data; describe ONLY pre-fix bug "
            "characteristics and signals"
        )
    return violations


def is_valid_verify_prior(s: str) -> bool:
    return not validate_verify_prior(s)


def is_garbage_prior_text(s: str) -> bool:
    """
    Reject obvious off-task outputs (prompt echoes / wrong-schema JSON instructions /
    pure-placeholder concatenations).
    """
    t = normalize_prior_line(s).lower()
    bad_markers = [
        "reply with only a json object",
        "\"overall_assessment\"",
        "\"is_regression_fixed\"",
        "\"regression_fixed_reason\"",
        "\"hot_methods\"",
        "\"role_of_changed_methods\"",
        "\"risk_assessment\"",
        "\"further_optimizations\"",
        "the fix was to",
        "buggy method feature: hot_data_path",
        "buggy method feature: route_split",
        "buggy method feature: other ",
        "benchmark: verified | cprofile: verified",
        "benchmark: verified_suspect | cprofile: verified_suspect",
    ]
    return any(m in t for m in bad_markers)


def coerce_prior_line(raw: str) -> str:
    """
    Normalize flexible LLM text into canonical one-line prior format.
    Accepts out-of-order sections and multiline text.
    """
    t = normalize_prior_line(raw)
    if not t:
        return ""
    keys = ["Buggy method functionality:", "Buggy method feature:", "Benchmark:", "cProfile:", "Verify signal:"]
    vals = {}
    for k in keys:
        vals[k] = _extract_section(t, k, [x for x in keys if x != k])
    if all(vals.get(k) for k in keys):
        return normalize_prior_line(
            f"Buggy method functionality: {vals['Buggy method functionality:']} | "
            f"Buggy method feature: {vals['Buggy method feature:']} | "
            f"Benchmark: {vals['Benchmark:']} | "
            f"cProfile: {vals['cProfile:']} | "
            f"Verify signal: {vals['Verify signal:']}"
        )
    old_keys = ["Buggy method feature:", "Benchmark:", "cProfile:", "Verify signal:"]
    if all(vals.get(k) for k in old_keys):
        return normalize_prior_line(
            f"Buggy method feature: {vals['Buggy method feature:']} | "
            f"Benchmark: {vals['Benchmark:']} | "
            f"cProfile: {vals['cProfile:']} | "
            f"Verify signal: {vals['Verify signal:']}"
        )
    return t


def build_prefx_perf_tail(
    *,
    test_code: str,
    pre_bench: Dict[str, Any],
    pre_share: Dict[str, Any],
) -> str:
    """
    Build a deterministic suffix with pre-fix evidence:
    - benchmark workload scale/type hints
    - pre benchmark times (and multi-input comparison if multiple rows)
    - pre cProfile buggy-method share (percentage only)
    """
    wl = extract_benchmark_workload_hints(test_code)
    benches = pre_bench.get("benchmarks") if isinstance(pre_bench.get("benchmarks"), list) else []
    rows: List[Tuple[str, float, str]] = []
    for b in benches:
        if not isinstance(b, dict):
            continue
        fullname = str(b.get("fullname") or b.get("name") or "").strip()
        st = b.get("stats") if isinstance(b.get("stats"), dict) else {}
        try:
            mean = float(st.get("mean") or 0.0)
        except Exception:
            mean = 0.0
        params = b.get("params")
        ptxt = ""
        if isinstance(params, dict) and params:
            try:
                kv = ", ".join(f"{k}={params[k]!r}" for k in sorted(params.keys()))
                ptxt = kv
            except Exception:
                ptxt = str(params)
        rows.append((fullname, mean, ptxt))
    rows.sort(key=lambda x: x[0])
    if rows:
        one = "; ".join(f"{nm} pre_mean={tm:.4g}s" for nm, tm, _ in rows[:6] if nm)
    else:
        one = "pre benchmark timing unavailable"

    if len(rows) >= 2:
        by_t = sorted([r for r in rows if r[1] > 0], key=lambda x: x[1], reverse=True)
        if len(by_t) >= 2:
            hi = by_t[0]
            lo = by_t[-1]
            ratio = (hi[1] / lo[1]) if lo[1] > 0 else 0.0
            multi = (
                f"multi-input pre timing contrast: slowest {hi[0]}={hi[1]:.4g}s"
                f"{(' [' + hi[2] + ']') if hi[2] else ''}, fastest {lo[0]}={lo[1]:.4g}s"
                f"{(' [' + lo[2] + ']') if lo[2] else ''}, slow/fast={ratio:.3g}"
            )
        else:
            multi = ""
    else:
        multi = ""

    pre_s = float(pre_share.get("suspect_share_in_top50") or 0.0)

    parts: List[str] = [f"workload={wl}", f"pre benchmark timings: {one}"]
    if multi:
        parts.append(multi)
    if pre_s > 0.005:
        parts.append(f"pre cProfile buggy-method cumtime share in top50={pre_s:.1%}")
    return normalize_prior_line(" | Pre-fix evidence addendum: " + "; ".join(parts))


def assemble_prior_from_fields(obj: Dict[str, Any]) -> str:
    """
    Build canonical one-line prior from 5 explicit JSON fields (or 4 legacy fields).
    Accept legacy {"prior": "..."} as fallback.
    """
    if not isinstance(obj, dict):
        return ""
    keys5 = ["Buggy method functionality", "Buggy method feature", "Benchmark", "cProfile", "Verify signal"]
    if all(isinstance(obj.get(k), str) and str(obj.get(k)).strip() for k in keys5):
        return normalize_prior_line(
            f"Buggy method functionality: {str(obj['Buggy method functionality']).strip()} | "
            f"Buggy method feature: {str(obj['Buggy method feature']).strip()} | "
            f"Benchmark: {str(obj['Benchmark']).strip()} | "
            f"cProfile: {str(obj['cProfile']).strip()} | "
            f"Verify signal: {str(obj['Verify signal']).strip()}"
        )
    keys4 = ["Buggy method feature", "Benchmark", "cProfile", "Verify signal"]
    if all(isinstance(obj.get(k), str) and str(obj.get(k)).strip() for k in keys4):
        return normalize_prior_line(
            f"Buggy method feature: {str(obj['Buggy method feature']).strip()} | "
            f"Benchmark: {str(obj['Benchmark']).strip()} | "
            f"cProfile: {str(obj['cProfile']).strip()} | "
            f"Verify signal: {str(obj['Verify signal']).strip()}"
        )
    p = obj.get("prior")
    if isinstance(p, str):
        return coerce_prior_line(p)
    return ""


def load_issue_label_entry(labels_dir: Path, repo: str, issue_id: int) -> Optional[Dict[str, Any]]:
    """Raw issue object from perf-auditor labels JSON (includes buggy statements when present)."""
    label_file = labels_dir / ("scikit-learn.json" if repo == "scikit-learn" else f"{repo}.json")
    if not label_file.exists():
        return None
    try:
        rows = load_json(label_file)
    except Exception:
        return None
    if not isinstance(rows, list):
        return None
    for r in rows:
        if not isinstance(r, dict):
            continue
        try:
            if int(r.get("issue id") or 0) != int(issue_id):
                continue
        except Exception:
            continue
        return r
    return None


def load_issue_bug_report_context(repo: str, issue_id: int) -> Dict[str, str]:
    """
    Optional issue context from local-inputs/bug-reports/<repo>-<issue>.json.
    """
    p = DEFAULT_BUG_REPORT_DIR / f"{repo}-{issue_id}.json"
    if not p.exists():
        return {"title": "", "description": ""}
    try:
        o = load_json(p)
    except Exception:
        return {"title": "", "description": ""}
    if not isinstance(o, dict):
        return {"title": "", "description": ""}
    title = str(o.get("title") or "").strip()
    desc = str(o.get("description_text") or o.get("description") or "").strip()
    return {"title": clamp_text(title, 300), "description": clamp_text(desc, 3000)}


def collect_buggy_statement_snippets(label_entry: Optional[Dict[str, Any]], max_chars: int = 600) -> str:
    if not label_entry:
        return ""
    parts: List[str] = []
    for bf in label_entry.get("buggy files") or []:
        if not isinstance(bf, dict):
            continue
        for m in bf.get("methods") or []:
            if not isinstance(m, dict):
                continue
            for stmt in m.get("buggy statements") or []:
                if isinstance(stmt, str) and stmt.strip():
                    parts.append(stmt.strip())
    if not parts:
        return ""
    return clamp_text(" | ".join(parts), max_chars)


def extract_benchmark_workload_hints(test_code: str) -> str:
    """Heuristic: sizes, dtypes, array shapes from the benchmark module (English fragments)."""
    s = test_code or ""
    hints: List[str] = []
    for m in re.finditer(r"\bsize\s*=\s*([^;\n#]+)", s):
        hints.append(f"size={m.group(1).strip()}")
    for m in re.finditer(r"\bshape\s*=\s*([^;\n#]+)", s):
        hints.append(f"shape={m.group(1).strip()}")
    for m in re.finditer(r"dtype\s*=\s*([^,\)\n#]+)", s):
        hints.append(f"dtype {m.group(1).strip()}")
    if re.search(r"randint|random\.|default_rng", s):
        hints.append("synthetic/random data")
    if not hints:
        return "see test module for workload"
    seen: set[str] = set()
    uniq: List[str] = []
    for h in hints:
        if h not in seen:
            seen.add(h)
            uniq.append(h)
    return ", ".join(uniq[:8])


def _infer_perf_bug_hypothesis(method_name: str, snippet_text: str) -> str:
    """Short English hypothesis for fallback when we cannot call the LLM (not a raw code dump)."""
    comb = f"{method_name} {snippet_text}".lower()
    if "_make_image" in method_name or "make_image" in comb:
        if any(x in comb for x in ("rgb", "rgba", "resample", "alpha", "shape[2]")):
            return (
                "hot-path cost likely tied to RGB/RGBA handling and alpha-channel resampling on large buffers "
                "(redundant conversion or extra resample work in draw)"
            )
    if "orthonormal" in comb or "cholesky" in comb:
        return "hot-path cost likely tied to dense linear algebra in the labeled branch"
    if snippet_text.strip():
        toks = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", snippet_text)
        keep = []
        stop = {
            "if",
            "for",
            "while",
            "return",
            "and",
            "or",
            "in",
            "is",
            "not",
            "none",
            "true",
            "false",
            "self",
        }
        for tk in toks:
            low = tk.lower()
            if low in stop:
                continue
            if len(tk) < 4:
                continue
            if tk not in keep:
                keep.append(tk)
            if len(keep) >= 3:
                break
        if keep:
            return (
                "hot-path cost likely comes from repeated heavy operations in the labeled branch "
                f"(e.g., {'/'.join(keep)})"
            )
        return "hot-path cost likely comes from repeated heavy operations in the labeled branch"
    return f"performance-sensitive branch in {method_name or 'labeled method'} likely performs expensive per-call work"


def format_buggy_method_feature_line(
    repo: str,
    issue_id: int,
    buggy_methods: List[Dict[str, Any]],
    label_entry: Optional[Dict[str, Any]],
) -> str:
    snip = collect_buggy_statement_snippets(label_entry, 500)
    if buggy_methods:
        m0 = buggy_methods[0]
        nm = str(m0.get("name") or "")
        fp = str(m0.get("file") or "")
        hyp = _infer_perf_bug_hypothesis(nm, snip)
        base = f"{nm} in {fp} — {hyp}"
        return clamp_text(base, 520)
    if snip:
        hyp = _infer_perf_bug_hypothesis("", snip)
        return clamp_text(f"{repo}#{issue_id} — {hyp}", 520)
    return f"{repo}#{issue_id} (no method in labels; add issue title/description externally if needed)"


def cprofile_row_matches_buggy(r: Dict[str, Any], buggy_methods: List[Dict[str, Any]]) -> bool:
    if not buggy_methods:
        return False
    fp = str(r.get("file") or "").replace("\\", "/")
    fn = str(r.get("func") or "")
    for bm in buggy_methods:
        bfp = str(bm.get("file") or "").replace("\\", "/")
        bname = str(bm.get("name") or "")
        last_name = bname.split(".")[-1]
        if bfp and (fp.endswith(bfp) or bfp.endswith(fp)):
            return True
        if last_name and (fn == last_name or last_name in fn):
            return True
    return False


def misleading_non_suspect_summary(
    cprofile_obj: Dict[str, Any],
    buggy_methods: List[Dict[str, Any]],
    *,
    top_k: int = 4,
) -> str:
    """Non-buggy rows with high cumtime share in top50 (may mislead attribution)."""
    rows = cprofile_obj.get("top50") if isinstance(cprofile_obj.get("top50"), list) else []
    total = 0.0
    for r in rows:
        if isinstance(r, dict):
            total += float(r.get("cumtime") or 0.0)
    if total <= 0:
        return ""
    parts: List[str] = []
    scored: List[Tuple[float, str]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        if cprofile_row_matches_buggy(r, buggy_methods):
            continue
        ct = float(r.get("cumtime") or 0.0)
        fn = str(r.get("func") or "")
        short_fp = str(r.get("file") or "").replace("\\", "/").split("/")[-1]
        scored.append((ct / total, f"{fn}@{short_fp}"))
    scored.sort(key=lambda x: x[0], reverse=True)
    for sh, label in scored[:top_k]:
        if sh < 0.02:
            break
        parts.append(f"{label} ~{sh:.0%} of top50 cumtime")
    if not parts:
        return ""
    return "; ".join(parts)


def _fallback_functionality_summary(buggy_methods: List[Dict[str, Any]]) -> str:
    """Deterministic one-line placeholder for method functionality when LLM is unavailable."""
    names = []
    for bm in (buggy_methods or [])[:3]:
        nm = str(bm.get("name") or "").strip()
        if nm:
            names.append(nm)
    if names:
        return f"Method(s) {', '.join(names)} — functionality not summarized (fallback mode)"
    return "Buggy method functionality not available (fallback mode)"


def fallback_prior_from_metrics(
    *,
    repo: str,
    issue_id: int,
    buggy_methods: List[Dict[str, Any]],
    bench_cmp: Dict[str, Any],
    pre_prof: Dict[str, Any],
    post_prof: Dict[str, Any],
    pre_share: Dict[str, Any],
    post_share: Dict[str, Any],
    test_code: str,
    label_entry: Optional[Dict[str, Any]],
) -> str:
    feat = format_buggy_method_feature_line(repo, issue_id, buggy_methods, label_entry)
    wl = extract_benchmark_workload_hints(test_code)
    comps = bench_cmp.get("comparisons") or []
    if comps and isinstance(comps[0], dict):
        c0 = comps[0]
        bench_txt = (
            f"nodeid {c0.get('fullname', '')}; workload {wl}; "
            f"pre_mean ~{float(c0.get('pre_mean') or 0):.4g}s post_mean ~{float(c0.get('post_mean') or 0):.4g}s "
            f"(ratio pre/post {float(c0.get('pre_over_post') or 0):.3g} for dataset context only)"
        )
    else:
        bench_txt = f"no paired benchmark rows; workload hints: {wl}"
    pre_s = float(pre_share.get("suspect_share_in_top50") or 0.0)
    post_s = float(post_share.get("suspect_share_in_top50") or 0.0)
    mis_pre = misleading_non_suspect_summary(pre_prof, buggy_methods)
    mis_post = misleading_non_suspect_summary(post_prof, buggy_methods)
    prof_txt = (
        f"buggy-method cumtime share in cProfile top50: pre {pre_s:.1%} post {post_s:.1%} "
        f"(shares only, not raw per-line seconds); "
        f"non-suspect hotspots pre: {mis_pre or 'low/none'}; post: {mis_post or 'low/none'}"
    )
    verify = (
        f"Pre-fix only: same nodeid/workload as Benchmark; labeled method(s) capture ~{pre_s:.0%} of top50 cProfile "
        "cumtime; weigh that together with non-suspect hotspots when judging whether the suspect dominates the profile."
    )
    func_txt = _fallback_functionality_summary(buggy_methods)
    return normalize_prior_line(
        f"Buggy method functionality: {func_txt} | "
        f"Buggy method feature: {feat} | Benchmark: {bench_txt} | cProfile: {prof_txt} | Verify signal: {verify}"
    )


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _rewrite_cache_file(path: Path, rows: List[Dict[str, Any]]) -> None:
    """Atomically rewrite the entire cache JSONL (used when retroactive edits are needed)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    tmp.replace(path)


def append_jsonl(path: Path, row: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def load_cache_rows(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    rows: List[Dict[str, Any]] = []
    for ln in path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def make_cache_key(repo: str, issue_id: int) -> str:
    return f"{repo}#{int(issue_id)}"


def list_test_samples(tests_root: Path) -> List[Tuple[str, int, Path]]:
    out: List[Tuple[str, int, Path]] = []
    if not tests_root.exists():
        return out
    for repo_dir in sorted(p for p in tests_root.iterdir() if p.is_dir()):
        repo = repo_dir.name
        for issue_dir in sorted(p for p in repo_dir.iterdir() if p.is_dir()):
            try:
                issue_id = int(issue_dir.name)
            except Exception:
                continue
            cand = issue_dir / f"{repo}_{issue_id}_tester.py"
            if cand.exists():
                out.append((repo, issue_id, cand))
    return out


def _canonical_sw(x: str) -> str:
    s = _norm(x).replace("_", "-")
    if s in {"sklearn", "scikit learn", "scikit_learn", "scikitlearn"}:
        return "scikit-learn"
    return s


_PERF_ISSUE_INDEX_CACHE: Dict[str, Dict[Tuple[str, int], Dict[str, Any]]] = {}


def _maybe_list_records(obj: Any) -> List[Dict[str, Any]]:
    if isinstance(obj, list):
        return [x for x in obj if isinstance(x, dict)]
    if isinstance(obj, dict):
        for k in ("samples", "data", "records"):
            v = obj.get(k)
            if isinstance(v, list):
                return [x for x in v if isinstance(x, dict)]
    return []


def load_perf_issue_index(perf_dir: Path) -> Dict[Tuple[str, int], Dict[str, Any]]:
    key = str(perf_dir.resolve())
    if key in _PERF_ISSUE_INDEX_CACHE:
        return _PERF_ISSUE_INDEX_CACHE[key]
    out: Dict[Tuple[str, int], Dict[str, Any]] = {}
    if not perf_dir.exists():
        _PERF_ISSUE_INDEX_CACHE[key] = out
        return out
    for p in iter_issue_json_files(perf_dir):
        try:
            rows = _maybe_list_records(load_json(p))
        except Exception:
            continue
        stem = p.stem
        prefix = "performance_issues_from_"
        if stem.startswith(prefix):
            stem = stem[len(prefix):]
        fallback_repo = canonical_repo(stem) or _canonical_sw(stem)
        for r in rows:
            try:
                iid = int(r.get("issue id") or 0)
            except Exception:
                continue
            repo_guess = _canonical_sw(
                str(r.get("repo name") or r.get("repo") or r.get("software name") or r.get("software") or "")
            )
            if not repo_guess:
                repo_guess = fallback_repo
            out[(repo_guess, iid)] = r
    _PERF_ISSUE_INDEX_CACHE[key] = out
    return out


def load_real_code_diff(perf_dir: Path, repo: str, issue_id: int) -> str:
    idx = load_perf_issue_index(perf_dir)
    rec = idx.get((_canonical_sw(repo), int(issue_id))) or {}
    if not isinstance(rec, dict):
        return ""
    diff = str(rec.get("code diff") or "")
    if len(diff) <= MAX_CODE_DIFF_CHARS:
        return diff
    head = MAX_CODE_DIFF_CHARS // 2
    tail = MAX_CODE_DIFF_CHARS - head
    return diff[:head] + "\n...[CODE_DIFF_TRUNCATED]...\n" + diff[-tail:]


def load_intent_labels(type_stats_dir: Path) -> Dict[Tuple[str, int], str]:
    out: Dict[Tuple[str, int], str] = {}
    if not type_stats_dir.exists():
        return out
    for p in sorted(type_stats_dir.glob("buggy_method_type_from_*.json")):
        try:
            rows = load_json(p)
        except Exception:
            continue
        if not isinstance(rows, list):
            continue
        for r in rows:
            if not isinstance(r, dict):
                continue
            sw = _canonical_sw(str(r.get("software name") or ""))
            try:
                iid = int(r.get("issue id") or 0)
            except Exception:
                continue
            raw = _norm(str(r.get("buggy method type") or ""))
            if "route" in raw and "split" in raw:
                intent = "route_split"
            elif "hot" in raw and "data" in raw:
                intent = "hot_data_path"
            else:
                intent = "other"
            out[(sw, iid)] = intent
    return out


def load_buggy_methods(labels_dir: Path, repo: str, issue_id: int) -> List[Dict[str, Any]]:
    label_file = labels_dir / ("scikit-learn.json" if repo == "scikit-learn" else f"{repo}.json")
    if not label_file.exists():
        return []
    try:
        rows = load_json(label_file)
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    if not isinstance(rows, list):
        return out
    for r in rows:
        if not isinstance(r, dict):
            continue
        try:
            iid = int(r.get("issue id") or 0)
        except Exception:
            continue
        if iid != issue_id:
            continue
        for bf in r.get("buggy files") or []:
            if not isinstance(bf, dict):
                continue
            fp = str(bf.get("buggy file") or "")
            for m in bf.get("methods") or []:
                if not isinstance(m, dict):
                    continue
                try:
                    st = int(m.get("start") or 0)
                    ed = int(m.get("end") or 0)
                except Exception:
                    continue
                out.append(
                    {
                        "file": fp,
                        "name": str(m.get("name") or ""),
                        "start": st,
                        "end": ed,
                    }
                )
    return out


def list_images() -> List[Tuple[str, str, int, str]]:
    cmd = ["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"]
    p = subprocess.run(cmd, text=True, capture_output=True, check=False)
    if p.returncode != 0:
        return []
    out: List[Tuple[str, str, int, str]] = []
    pat = re.compile(r"^perfbug/([a-zA-Z0-9_-]+)-([0-9]+)-src:(py[0-9]+)$")
    for ln in (p.stdout or "").splitlines():
        m = pat.match(ln.strip())
        if not m:
            continue
        out.append((ln.strip(), m.group(1), int(m.group(2)), m.group(3)))
    return out


def pick_image(repo: str, issue_id: int) -> Optional[Tuple[str, str]]:
    repo_canon = _canonical_sw(repo)
    for ref, sw, iid, tag in list_images():
        if _canonical_sw(sw) == repo_canon and iid == issue_id:
            return (ref, sw)
    return None


def parse_test_names(test_code: str) -> Tuple[List[str], List[str]]:
    """Collect benchmark tests and profile_entry_test_* names (walk whole module AST)."""
    try:
        tree = ast.parse(test_code)
    except Exception:
        return [], []
    tests: List[str] = []
    profile_entries: List[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        nm = node.name
        if nm.startswith("test_"):
            tests.append(nm)
        if nm.startswith("profile_entry_test_"):
            profile_entries.append(nm)
    def _dedup(xs: List[str]) -> List[str]:
        s: set = set()
        out: List[str] = []
        for x in xs:
            if x not in s:
                s.add(x)
                out.append(x)
        return out

    return _dedup(tests), _dedup(profile_entries)


def missing_profile_entry_names(tests: List[str], profile_entries: List[str]) -> List[str]:
    have = set(profile_entries)
    out: List[str] = []
    for t in tests:
        need = f"profile_entry_{t}"
        if need not in have:
            out.append(t)
    return out


def _lint_profile_entries(code: str) -> Optional[str]:
    """
    Reject anti-patterns: profile_entry must mirror the inner target() body, not call test_* or pytest-benchmark.
    """
    try:
        tree = ast.parse(code)
    except Exception:
        return None
    tests, _ = parse_test_names(code)
    test_names = set(tests)
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        if not node.name.startswith("profile_entry_test_"):
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            fn = sub.func
            if isinstance(fn, ast.Attribute) and fn.attr == "pedantic":
                return (
                    f"{node.name} must not call .pedantic(...) or use pytest-benchmark inside a profile_entry. "
                    "Inline the same statements as the benchmark test's inner `target()` (hot path only), using "
                    "module-level _build_* helpers for inputs — never drive the test through a fake Benchmark object."
                )
            if isinstance(fn, ast.Name):
                if fn.id in test_names:
                    return (
                        f"{node.name} must not call pytest test function {fn.id}(...). "
                        "Refactor shared setup into module-level _build_* helpers; call those from profile_entry and "
                        "duplicate the hot-path body that `target()` runs — same as the SciPy-style example."
                    )
                if fn.id == "benchmark":
                    return (
                        f"{node.name} must not reference the `benchmark` fixture; profile_entry runs outside pytest."
                    )
    return None


def _normalize_source_lines(s: str) -> str:
    return s.replace("\r\n", "\n").replace("\r", "\n")


def _test_fn_source_map(source: str) -> Dict[str, str]:
    """Map each top-level `def test_*` name to its exact source segment (including decorators)."""
    tree = ast.parse(source)
    out: Dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
            seg = ast.get_source_segment(source, node)
            if seg is not None:
                out[node.name] = seg
    return out


def _lint_tests_unchanged(baseline_source: str, candidate_source: str) -> Optional[str]:
    try:
        o = _test_fn_source_map(baseline_source)
        c = _test_fn_source_map(candidate_source)
    except Exception as e:
        return f"Could not compare test functions to baseline: {e}"
    if set(o.keys()) != set(c.keys()):
        return (
            f"Test set changed vs baseline: baseline has {sorted(o.keys())!r}, output has {sorted(c.keys())!r}. "
            "Do not add, remove, or rename any def test_*; do not edit pytest tests."
        )
    for name in sorted(o.keys()):
        if _normalize_source_lines(o[name]) != _normalize_source_lines(c[name]):
            return (
                f"`{name}` must be identical to the baseline source (including whitespace). "
                "Append only profile_entry_*, optional _build_* helpers, and imports; never modify existing tests."
            )
    return None


def _lint_profile_entry_no_loops(code: str) -> Optional[str]:
    """profile_entry should invoke the hot path once; no for/while to mimic benchmark rounds."""
    try:
        tree = ast.parse(code)
    except Exception:
        return None
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        if not node.name.startswith("profile_entry_test_"):
            continue
        for sub in ast.walk(node):
            if sub is node:
                continue
            if isinstance(sub, (ast.For, ast.While, ast.AsyncFor)):
                return (
                    f"{node.name}: do not use for/while/async-for in profile_entry; call the hot path once."
                    " Do not loop to replicate benchmark rounds or iterations."
                )
    return None


AUTO_PROFILE_HELPERS_TAG = "# === AUTO-GENERATED VERIFY PROFILE ENTRY HELPERS ==="


def _profile_helpers_already_present(test_code: str) -> bool:
    return AUTO_PROFILE_HELPERS_TAG in (test_code or "")


def _build_auto_profile_helpers_block() -> str:
    return """
# === AUTO-GENERATED VERIFY PROFILE ENTRY HELPERS ===
def _verify_unwrap_fixture_func(obj):
    fn = getattr(obj, "__wrapped__", None)
    return fn if callable(fn) else obj

def _verify_build_arg(name, _cache=None):
    import inspect as _inspect
    if _cache is None:
        _cache = {}
    if name in _cache:
        return _cache[name]
    if name not in globals():
        raise KeyError(f"unable to auto-build argument {name!r}")
    obj = globals()[name]
    if not (_inspect.isfunction(obj) or hasattr(obj, "__wrapped__")):
        _cache[name] = obj
        return obj
    fn = _verify_unwrap_fixture_func(obj)
    sig = _inspect.signature(fn)
    kwargs = {}
    for pname, param in sig.parameters.items():
        if pname == "request":
            raise RuntimeError(f"fixture {name!r} requires request and cannot be auto-built")
        if pname == name:
            raise RuntimeError(f"recursive fixture dependency for {name!r}")
        if param.default is not _inspect._empty:
            kwargs[pname] = param.default
        else:
            kwargs[pname] = _verify_build_arg(pname, _cache)
    value = fn(**kwargs)
    _cache[name] = value
    return value

class _VerifyBenchmark:
    def pedantic(self, target, rounds=1, iterations=1, setup=None, args=None, kwargs=None):
        call_args = args
        call_kwargs = kwargs
        if setup is not None:
            built = setup()
            if isinstance(built, tuple) and len(built) == 2 and isinstance(built[1], dict):
                call_args, call_kwargs = built
            elif built is None:
                call_args, call_kwargs = (), {}
            elif isinstance(built, tuple):
                call_args, call_kwargs = built, {}
            else:
                call_args, call_kwargs = (built,), {}
        if call_args is None:
            call_args = ()
        elif isinstance(call_args, list):
            call_args = tuple(call_args)
        elif not isinstance(call_args, tuple):
            call_args = (call_args,)
        if call_kwargs is None:
            call_kwargs = {}
        return target(*call_args, **call_kwargs)

def _verify_call_test_for_profile(test_name):
    import inspect as _inspect
    test_fn = globals()[test_name]
    sig = _inspect.signature(test_fn)
    cache = {}
    kwargs = {}
    for pname, param in sig.parameters.items():
        if pname == "benchmark":
            kwargs[pname] = _VerifyBenchmark()
        elif param.default is not _inspect._empty:
            kwargs[pname] = param.default
        else:
            kwargs[pname] = _verify_build_arg(pname, cache)
    return test_fn(**kwargs)
""".strip()


def _build_profile_entry_stub(test_name: str) -> str:
    profile_name = f"profile_entry_{test_name}"
    return (
        f"def {profile_name}():\n"
        f"    \"\"\"Mirror of {test_name} for cProfile collection.\"\"\"\n"
        f"    return _verify_call_test_for_profile({test_name!r})\n"
    )


def ensure_profile_entries_from_tests(test_code: str) -> Tuple[str, bool, List[str]]:
    tests, profile_entries = parse_test_names(test_code)
    missing = missing_profile_entry_names(tests, profile_entries)
    if not missing:
        return test_code, False, []
    pieces: List[str] = [test_code.rstrip()]
    if not _profile_helpers_already_present(test_code):
        pieces.append("")
        pieces.append(_build_auto_profile_helpers_block())
    for test_name in missing:
        pieces.append("")
        pieces.append(_build_profile_entry_stub(test_name).rstrip())
    candidate = "\n".join(pieces).rstrip() + "\n"
    try:
        ast.parse(candidate)
    except SyntaxError as e:
        log(f"[profile_entries] auto-generated profile entries syntax error, ignored: {e}")
        return test_code, False, missing
    _tests2, _prof2 = parse_test_names(candidate)
    missing_after = missing_profile_entry_names(_tests2, _prof2)
    if missing_after:
        log(f"[profile_entries] auto-generation incomplete; still missing: {missing_after}")
        return test_code, False, missing_after
    return candidate, True, []


def _try_parse_json_object_from_text(s: str) -> Optional[Dict[str, Any]]:
    """
    Parse a single JSON object from a string that may be surrounded by prose or thinking blocks.
    Prefers objects containing our keys (prior, append_code, replace_file).
    """
    s = (s or "").strip()
    if not s:
        return None
    for marker in ('"prior"', '"append_code"', '"replace_file"'):
        j = s.find(marker)
        if j < 0:
            continue
        k = s.rfind("{", 0, j + 1)
        if k < 0:
            continue
        try:
            obj, _end = json.JSONDecoder().raw_decode(s[k:])
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    i = s.find("{")
    if i < 0:
        return None
    try:
        obj, _end = json.JSONDecoder().raw_decode(s[i:])
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _strip_think(text: str) -> str:
    """
    Remove thinking / scratchpad blocks. If a <thinking>...</thinking> block contains only a JSON object
    (e.g. model wraps the reply), keep that JSON and drop the tags.
    """
    t = text or ""

    def _thinking_repl(m: re.Match) -> str:
        inner = (m.group(1) or "").strip()
        obj = _try_parse_json_object_from_text(inner)
        if obj is not None:
            return json.dumps(obj, ensure_ascii=False)
        return ""

    t = re.sub(r"(?si)<thinking>(.*?)</thinking>", _thinking_repl, t)
    mm = re.search(r"(?si)<thinking>\s*(\{.*)$", t, flags=re.DOTALL)
    if mm:
        inner = mm.group(1).strip()
        obj = _try_parse_json_object_from_text(inner)
        if obj is not None:
            t = re.sub(r"(?si)<thinking>\s*\{.*$", json.dumps(obj, ensure_ascii=False), t, count=1, flags=re.DOTALL)
        else:
            t = re.sub(r"(?si)<thinking>.*$", "", t)
    else:
        t = re.sub(r"(?si)<thinking>.*$", "", t)

    t = re.sub(r"(?si)<redacted_thinking>.*?</redacted_thinking>", "", t)
    t = re.sub(r"(?si)<redacted_thinking>.*$", "", t)
    return t.strip()


def _strip_json_code_fence(text: str) -> str:
    """Remove ```json ... ``` so json.loads works (same idea as tester/build_tester_intents_and_tests.py)."""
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


def _json_mode_user_prefix(user: str) -> str:
    """
    OpenAI json_object mode expects the word JSON in the conversation; put a short contract on the user side.
    """
    head = (user or "")[:3000]
    if re.search(r"\bjson\b", head, flags=re.I):
        return user
    return (
        "The API uses JSON mode (response_format json_object). "
        "You MUST reply with a single JSON object only — valid UTF-8, parseable by json.loads, no markdown fences, no prose before or after.\n"
        "Do not output thinking/reasoning text or thinking tags; only the JSON object.\n\n"
        + user
    )


def _score_json_dict_keys(d: Dict[str, Any]) -> int:
    """Prefer payloads that look like our expected tool outputs."""
    keys = set(d.keys())
    sc = 0
    for k in ("append_code", "replace_file", "prior", "test_code", "buggy_method_feature", "test_idea"):
        if k in keys:
            sc += 10_000_000
    sc += min(len(json.dumps(d, ensure_ascii=False)), 1_000_000)
    return sc


def _extract_json_object_from_api_tree(tree: Any) -> str:
    """
    Some OpenAI-compatible gateways return Chat Completions with empty message.content but stash the
    JSON payload elsewhere in the response (extra pydantic fields, provider-specific keys). Same request
    works in tester/build_tester_intents_and_tests.py because the gateway fills content there for smaller
    prompts; for larger payloads it may omit content while still billing completion_tokens.
    """
    candidates: List[str] = []

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for x in o:
                walk(x)
        elif isinstance(o, str):
            s = o.strip()
            if len(s) < 2 or "{" not in s:
                return
            if s.startswith("{") and s.rstrip().endswith("}"):
                try:
                    json.loads(s)
                    candidates.append(s)
                    return
                except Exception:
                    pass
            m = re.search(r"\{[\s\S]*\}", s)
            if m:
                frag = m.group(0)
                try:
                    json.loads(frag)
                    candidates.append(frag)
                except Exception:
                    return

    walk(tree)
    best = ""
    best_sc = -1
    for c in candidates:
        try:
            obj = json.loads(c)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        sc = _score_json_dict_keys(obj)
        if sc > best_sc:
            best_sc, best = sc, c
    return best


def _extract_prior_dict_from_tree(obj: Any) -> Optional[Dict[str, Any]]:
    """
    Find {\"prior\": \"...\"} anywhere in the chat completion model_dump tree.
    Gateways may omit message.content but still embed the JSON in an extra or nested field.
    """
    found: Optional[Dict[str, Any]] = None

    def walk(o: Any) -> None:
        nonlocal found
        if found is not None:
            return
        if isinstance(o, dict):
            p = o.get("prior")
            if isinstance(p, str) and p.strip():
                found = {"prior": normalize_prior_line(p)}
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for x in o:
                walk(x)
        elif isinstance(o, str):
            s = o.strip()
            if len(s) < 4 or "prior" not in s or "{" not in s:
                return
            if not s.startswith("{"):
                return
            try:
                d = json.loads(s)
            except Exception:
                return
            if isinstance(d, dict) and isinstance(d.get("prior"), str) and str(d.get("prior") or "").strip():
                found = {"prior": normalize_prior_line(str(d["prior"]))}

    walk(obj)
    return found


def _normalize_assistant_json_text(raw: str) -> str:
    """Strip thinking blocks / fences, then extract a JSON object if the model mixed prose and JSON."""
    raw = raw or ""
    if not raw.strip():
        return ""
    obj = _try_parse_json_object_from_text(raw)
    if obj is not None:
        return json.dumps(obj, ensure_ascii=False)
    raw = _strip_think(raw)
    raw = _strip_json_code_fence(raw)
    t = raw.strip()
    if not t:
        return ""
    obj2 = _try_parse_json_object_from_text(t)
    if obj2 is not None:
        return json.dumps(obj2, ensure_ascii=False)
    return t


def _parse_http_body_to_chat_dict(body: str) -> Optional[Dict[str, Any]]:
    """
    Gateway may return:
    - a single JSON object (wolfai curl doc)
    - SSE: many 'data: {...}' lines; assistant text may be split across delta chunks.
    """
    t = (body or "").strip()
    if not t:
        return None
    if t.startswith("{") or t.startswith("["):
        try:
            j = json.loads(t)
            return j if isinstance(j, dict) else None
        except Exception:
            pass
    chunks: List[Dict[str, Any]] = []
    for line in t.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            continue
        try:
            chunk = json.loads(payload)
        except Exception:
            continue
        if isinstance(chunk, dict):
            chunks.append(chunk)
    if not chunks:
        return None
    if len(chunks) == 1:
        return chunks[0]
    for chunk in reversed(chunks):
        ch = chunk.get("choices")
        if not isinstance(ch, list) or not ch:
            continue
        first = ch[0]
        if not isinstance(first, dict):
            continue
        msg = first.get("message")
        if isinstance(msg, dict):
            c = msg.get("content")
            if isinstance(c, str) and c.strip():
                return chunk
            if isinstance(c, list) and c:
                return chunk
    acc = ""
    for chunk in chunks:
        ch = chunk.get("choices")
        if not isinstance(ch, list) or not ch:
            continue
        first = ch[0]
        if not isinstance(first, dict):
            continue
        d = first.get("delta")
        if isinstance(d, dict):
            dc = d.get("content")
            if isinstance(dc, str):
                acc += dc
            elif isinstance(dc, list):
                for part in dc:
                    if isinstance(part, dict):
                        if part.get("type") in ("text", "output_text") and "text" in part:
                            acc += str(part.get("text") or "")
                        elif "text" in part:
                            acc += str(part["text"])
    if acc.strip():
        return {
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": acc},
                    "finish_reason": "stop",
                }
            ]
        }
    return chunks[-1]


def _full_text_from_raw_chat_dict(data: Optional[Dict[str, Any]]) -> str:
    """Extract assistant text from a plain chat.completion dict (same shape as curl example)."""
    if not isinstance(data, dict):
        return ""
    ch = data.get("choices")
    if not isinstance(ch, list) or not ch:
        return ""
    first = ch[0]
    if not isinstance(first, dict):
        return ""
    legacy = first.get("text")
    if isinstance(legacy, str) and legacy.strip():
        log("[LLM] raw dict: using choices[0].text (legacy)")
        return _normalize_assistant_json_text(legacy)

    msg = first.get("message")
    if not isinstance(msg, dict):
        delta = first.get("delta")
        if isinstance(delta, dict):
            msg = delta
    if not isinstance(msg, dict):
        return ""

    c = msg.get("content")
    if isinstance(c, str) and c.strip():
        return _normalize_assistant_json_text(c)
    if isinstance(c, list):
        parts: List[str] = []
        for block in c:
            if isinstance(block, dict):
                bt = block.get("type")
                if bt in ("text", "output_text") and "text" in block:
                    parts.append(str(block.get("text") or ""))
                elif "text" in block:
                    parts.append(str(block["text"]))
            elif isinstance(block, str):
                parts.append(block)
        s = "".join(parts)
        if s.strip():
            return _normalize_assistant_json_text(s)
    parsed = msg.get("parsed")
    if isinstance(parsed, dict) and parsed.get("prior"):
        log("[LLM] raw dict: using message.parsed")
        return json.dumps(parsed, ensure_ascii=False)

    tc = msg.get("tool_calls")
    if isinstance(tc, list):
        for call in tc:
            if not isinstance(call, dict):
                continue
            fn = call.get("function")
            if isinstance(fn, dict):
                args = fn.get("arguments")
                if isinstance(args, str) and args.strip():
                    log("[LLM] raw dict: using tool_calls[].function.arguments")
                    return _normalize_assistant_json_text(args)
    raw = _extract_json_object_from_api_tree(data)
    if raw.strip():
        return _normalize_assistant_json_text(raw)
    prior_d = _extract_prior_dict_from_tree(data)
    if prior_d:
        log("[LLM] recovered assistant JSON via raw HTTP body (deep prior search)")
        return json.dumps(prior_d, ensure_ascii=False)
    return ""


def _post_chat_completions(
    api_key: str,
    base_url: str,
    payload: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """
    POST /v1/chat/completions with `requests` (same pattern as perf-auditor/framework/code_summarizer.py).
    Retries transient 5xx; returns parsed JSON dict or None on failure.
    """
    import requests

    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    last_exc: Optional[BaseException] = None
    for attempt in range(1, 4):
        try:
            r = requests.post(url, headers=headers, json=payload, timeout=240)
            status = r.status_code
            if 500 <= int(status) < 600:
                raise requests.exceptions.HTTPError(
                    f"Server error status code {status}", response=r
                )
            r.raise_for_status()
            try:
                return r.json()
            except Exception:
                parsed = _parse_http_body_to_chat_dict(r.text or "")
                return parsed if isinstance(parsed, dict) else None
        except requests.exceptions.HTTPError as e:
            last_exc = e
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code is not None and 500 <= int(code) < 600 and attempt < 3:
                time.sleep(5 * attempt)
                continue
            log(f"[LLM] chat/completions HTTP error: {repr(e)}")
            try:
                log(f"[LLM] response body head: {e.response.text[:500]!r}")
            except Exception:
                pass
            return None
        except requests.exceptions.RequestException as e:
            last_exc = e
            if attempt < 3:
                time.sleep(5 * attempt)
                continue
            log(f"[LLM] chat/completions request failed: {repr(e)}")
            return None
    if last_exc is not None:
        log(f"[LLM] chat/completions request failed: {repr(last_exc)}")
    return None


def _log_llm_empty_diagnostics(data: Optional[Dict[str, Any]], finish: Optional[str]) -> None:
    """Explain empty assistant text: usage tokens, model id, etc."""
    if not isinstance(data, dict):
        log("[LLM] empty diagnostics: no response dict")
        return
    ch = data.get("choices")
    if not isinstance(ch, list) or not ch:
        log("[LLM] empty diagnostics: no choices")
        return
    first = ch[0] if isinstance(ch[0], dict) else {}
    msg = first.get("message") if isinstance(first, dict) else {}
    if not isinstance(msg, dict):
        msg = {}
    keys = list(msg.keys())
    log(
        f"[LLM] empty assistant text (finish_reason={finish!r}, "
        f"refusal={msg.get('refusal')!r}, message_keys={keys})"
    )
    us = data.get("usage")
    if isinstance(us, dict):
        log(f"[LLM] usage={us}")
    log(f"[LLM] response model={data.get('model')!r} id={data.get('id')!r}")


PROFILE_REPLACE_FILE_JSON_SCHEMA: Dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "profile_replace_file",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "replace_file": {
                    "type": "string",
                    "description": "Full UTF-8 Python source for the pytest-benchmark module.",
                }
            },
            "required": ["replace_file"],
            "additionalProperties": False,
        },
    },
}

VERIFY_PRIOR_JSON_SCHEMA: Dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "verify_prior_line",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "Buggy method functionality": {"type": "string", "minLength": 1},
                "Buggy method feature": {"type": "string", "minLength": 1},
                "Benchmark": {"type": "string", "minLength": 1},
                "cProfile": {"type": "string", "minLength": 1},
                "Verify signal": {"type": "string", "minLength": 1},
            },
            "required": ["Buggy method functionality", "Buggy method feature", "Benchmark", "cProfile", "Verify signal"],
            "additionalProperties": False,
        },
    },
}


def _chat_completion_extract_text(
    api_key: str,
    base_url: str,
    *,
    model: str,
    messages: List[Dict[str, Any]],
    temperature: float,
    response_format: Optional[Dict[str, Any]] = None,
    apply_completion_budget: bool = True,
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """
    One POST /chat/completions via requests; parse assistant text from JSON (same as code_summarizer).
    """
    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "stream": False,
    }
    if response_format is not None:
        payload["response_format"] = response_format

    if apply_completion_budget:
        _apply_gpt5_completion_budget(model, payload)

    data = _post_chat_completions(api_key, base_url, payload)
    if not isinstance(data, dict):
        return "", None

    raw_text = _full_text_from_raw_chat_dict(data)
    dbg = (os.environ.get("PERF_AUDITOR_VERIFY_DEBUG_HTTP") or "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    if dbg:
        try:
            log(f"[LLM] DEBUG_HTTP response_head={json.dumps(data, ensure_ascii=False)[:2500]!r}")
        except Exception:
            log(f"[LLM] DEBUG_HTTP response_head={str(data)[:2500]!r}")

    if not raw_text.strip():
        us = data.get("usage")
        ct = None
        if isinstance(us, dict):
            try:
                ct = int(us.get("completion_tokens") or 0)
            except Exception:
                ct = None
        if ct and ct > 0:
            log(
                "[LLM] completion_tokens>0 but no extractable assistant text. "
                "Set env PERF_AUDITOR_VERIFY_DEBUG_HTTP=1 to log the raw response. "
                "If body shows empty message.content, the gateway/model may be consuming output in a hidden reasoning channel."
            )
            try:
                preview = json.dumps(data, ensure_ascii=False)[:240]
                log(f"[LLM] response json length={len(json.dumps(data, ensure_ascii=False))} (preview first 240 chars): {preview!r}")
            except Exception:
                pass

    return raw_text, data


def call_llm_json(
    api_key: str,
    base_url: str,
    *,
    model: str,
    system: str,
    user: str,
    retries: int,
) -> Dict[str, Any]:
    """
    Chat completions via requests (same transport as framework/code_summarizer.py).
    """
    backoff = 1.5
    system_full = (system or "").rstrip() + LLM_SYSTEM_NO_THINKING_SUFFIX
    user_in = _json_mode_user_prefix(user)
    msgs = [{"role": "system", "content": system_full}, {"role": "user", "content": user_in}]
    for i in range(retries + 1):
        try:
            log(f"[LLM] request start (attempt {i + 1}/{retries + 1})")
            raw, resp = _chat_completion_extract_text(
                api_key,
                base_url,
                model=model,
                messages=msgs,
                temperature=0.0,
                response_format={"type": "json_object"},
            )
            if not raw.strip():
                log("[LLM] retry without response_format (same messages as tester)")
                raw, resp = _chat_completion_extract_text(
                    api_key,
                    base_url,
                    model=model,
                    messages=msgs,
                    temperature=0.0,
                    response_format=None,
                )
            finish = None
            if isinstance(resp, dict):
                ch = resp.get("choices")
                if isinstance(ch, list) and ch and isinstance(ch[0], dict):
                    finish = ch[0].get("finish_reason")
            if not raw.strip():
                _log_llm_empty_diagnostics(resp, finish)
                if i >= retries:
                    return {}
                time.sleep(backoff)
                backoff = min(12.0, backoff * 1.8)
                continue
            try:
                log("[LLM] request success")
                return json.loads(raw)
            except Exception:
                m = re.search(r"\{.*\}", raw, flags=re.S)
                if m:
                    log("[LLM] request success (recovered json block)")
                    return json.loads(m.group(0))
                log("[LLM] response not json")
                return {}
        except Exception as e:
            log(f"[LLM] request failed: {repr(e)}")
            if i >= retries:
                return {}
            time.sleep(backoff)
            backoff = min(12.0, backoff * 1.8)
    return {}


def _parse_json_object_from_raw(raw: str) -> Optional[Dict[str, Any]]:
    try:
        o = json.loads(raw)
        return o if isinstance(o, dict) else None
    except Exception:
        m = re.search(r"\{.*\}", raw, flags=re.S)
        if not m:
            return None
        try:
            o = json.loads(m.group(0))
            return o if isinstance(o, dict) else None
        except Exception:
            return None


def call_llm_replace_file_json(
    api_key: str,
    base_url: str,
    *,
    model: str,
    system: str,
    user: str,
    retries: int,
) -> Dict[str, Any]:
    """
    Profile-module round only: accept JSON whose usable payload is non-empty replace_file.
    Tries response_format json_schema (strict single key), then json_object, then no format.
    """
    backoff = 1.5
    system_full = (system or "").rstrip() + LLM_SYSTEM_NO_THINKING_SUFFIX
    user_in = _json_mode_user_prefix(user)
    msgs = [{"role": "system", "content": system_full}, {"role": "user", "content": user_in}]
    format_sequence: List[Tuple[str, Optional[Dict[str, Any]]]] = [
        ("json_schema", PROFILE_REPLACE_FILE_JSON_SCHEMA),
        ("json_object", {"type": "json_object"}),
        ("none", None),
    ]
    for i in range(retries + 1):
        for fmt_name, fmt in format_sequence:
            try:
                log(f"[LLM] profile_replace attempt {i + 1}/{retries + 1} format={fmt_name}")
                raw, _resp = _chat_completion_extract_text(
                    api_key,
                    base_url,
                    model=model,
                    messages=msgs,
                    temperature=0.0,
                    response_format=fmt,
                    apply_completion_budget=False,
                )
                if not raw.strip():
                    continue
                obj = _parse_json_object_from_raw(raw)
                if not obj:
                    continue
                rf = obj.get("replace_file")
                if isinstance(rf, str) and rf.strip():
                    extra = set(obj.keys()) - {"replace_file"}
                    if extra:
                        log(f"[LLM] profile_replace: ignoring extra keys {sorted(extra)!r}")
                    log("[LLM] request success (replace_file payload)")
                    return {"replace_file": rf.strip()}
            except Exception as e:
                log(f"[LLM] profile_replace format={fmt_name} failed: {repr(e)}")
                continue
        if i >= retries:
            return {}
        time.sleep(backoff)
        backoff = min(12.0, backoff * 1.8)
    return {}


def call_llm_prior_json(
    api_key: str,
    base_url: str,
    *,
    model: str,
    system: str,
    user: str,
    retries: int,
) -> Dict[str, Any]:
    """
    Prior summarization only: prefer 4 explicit fields JSON, fallback accept legacy `prior`.
    Tries json_schema first, then json_object, then no response_format.
    """
    backoff = 1.5
    system_full = (system or "").rstrip() + LLM_SYSTEM_NO_THINKING_SUFFIX
    user_in = _json_mode_user_prefix(user)
    msgs = [{"role": "system", "content": system_full}, {"role": "user", "content": user_in}]
    format_sequence: List[Tuple[str, Optional[Dict[str, Any]]]] = [
        ("json_schema", VERIFY_PRIOR_JSON_SCHEMA),
        ("json_object", {"type": "json_object"}),
        ("none", None),
    ]
    for i in range(retries + 1):
        for fmt_name, fmt in format_sequence:
            try:
                log(f"[LLM] prior_json attempt {i + 1}/{retries + 1} format={fmt_name}")
                raw, _resp = _chat_completion_extract_text(
                    api_key,
                    base_url,
                    model=model,
                    messages=msgs,
                    temperature=0.0,
                    response_format=fmt,
                )
                if not raw.strip():
                    continue
                obj = _parse_json_object_from_raw(raw)
                if not obj:
                    continue
                keys5 = ["Buggy method functionality", "Buggy method feature", "Benchmark", "cProfile", "Verify signal"]
                keys4 = ["Buggy method feature", "Benchmark", "cProfile", "Verify signal"]
                if all(isinstance(obj.get(k), str) and str(obj.get(k)).strip() for k in keys5):
                    return {k: str(obj.get(k)).strip() for k in keys5}
                if all(isinstance(obj.get(k), str) and str(obj.get(k)).strip() for k in keys4):
                    return {k: str(obj.get(k)).strip() for k in keys4}
                prior = obj.get("prior")
                if isinstance(prior, str) and prior.strip():
                    return {"prior": prior.strip()}
            except Exception as e:
                log(f"[LLM] prior_json format={fmt_name} failed: {repr(e)}")
                continue
        if i >= retries:
            return {}
        time.sleep(backoff)
        backoff = min(12.0, backoff * 1.8)
    return {}


def format_benchmark_feedback_for_llm(
    *,
    rc_pre: int,
    rc_post: int,
    bench_pre: Dict[str, Any],
    bench_post: Dict[str, Any],
    bench_pre_tail: str,
    bench_post_tail: str,
) -> str:
    """Compact error payload when pytest-benchmark fails in Docker."""
    parts = [
        f"pytest_benchmark_rc_pre={rc_pre} pytest_benchmark_rc_post={rc_post}",
        "benchmark_pre_summary_json:\n" + clamp_text(json.dumps(bench_pre, ensure_ascii=False), 8000),
        "benchmark_post_summary_json:\n" + clamp_text(json.dumps(bench_post, ensure_ascii=False), 8000),
        "bench_pre_tail:\n" + clamp_text(bench_pre_tail, 12000),
        "bench_post_tail:\n" + clamp_text(bench_post_tail, 12000),
    ]
    return "\n\n".join(parts)


def format_cprofile_feedback_for_llm(
    *,
    ok_pre: bool,
    ok_post: bool,
    pre_obj: Dict[str, Any],
    post_obj: Dict[str, Any],
    pre_tail: str,
    post_tail: str,
) -> str:
    """Compact error payload for the profile-entry repair LLM."""
    parts: List[str] = [f"pre_ok={ok_pre} post_ok={ok_post}"]
    if not ok_pre:
        parts.append("pre_collector_json:\n" + clamp_text(json.dumps(pre_obj, ensure_ascii=False), 8000))
        parts.append("pre_docker_tail:\n" + clamp_text(pre_tail, 12000))
    if not ok_post:
        parts.append("post_collector_json:\n" + clamp_text(json.dumps(post_obj, ensure_ascii=False), 8000))
        parts.append("post_docker_tail:\n" + clamp_text(post_tail, 12000))
    return "\n\n".join(parts)


def _extract_replace_file_from_llm_json(out: Dict[str, Any]) -> str:
    """
    Normalize LLM JSON to a single full-module string: primary key replace_file, then common aliases
    for the same concept (whole file). Does not support partial append snippets.
    """
    if not isinstance(out, dict):
        return ""

    def _s(v: Any) -> str:
        if v is None:
            return ""
        if isinstance(v, str):
            return v.strip()
        return ""

    rf = _s(out.get("replace_file"))
    if rf:
        return rf

    for k in (
        "full_file",
        "file",
        "module",
        "source",
        "python",
        "code",
        "content",
        "body",
        "test_module",
        "output_file",
    ):
        v = _s(out.get(k))
        if len(v) > 30 and ("def " in v or "import " in v):
            return v

    nested = out.get("output") or out.get("data") or out.get("result")
    if isinstance(nested, dict):
        rf2 = _extract_replace_file_from_llm_json(nested)
        if rf2:
            return rf2

    for _k, v in out.items():
        if isinstance(v, str) and len(v.strip()) > 200:
            vv = v.strip()
            if "def " in vv and ("profile_entry" in vv or "test_" in vv):
                return vv

    return ""


def profile_module_full_llm_round(
    *,
    api_key: str,
    base_url: str,
    model: str,
    retries: int,
    merged: str,
    original_test_code: str,
    feedback: Optional[str],
    enforce_test_baseline: bool = True,
) -> Tuple[str, bool, Optional[str]]:
    """
    One LLM call: emit a COMPLETE module = original tests + for each test_* a matching profile_entry_{same_name}
    (see tester doc: profile_entry_test_<name> for test_<name>, standalone, no fixtures inside profile_entry).

    When enforce_test_baseline is True, original_test_code is the immutable baseline for every def test_*.
    When False (after pytest-benchmark failed in Docker), tests may be edited to fix collection/benchmark.

    Returns (new_code, ok). Only full-file {\"replace_file\": \"...\"} (plus alias keys treated as whole file).
    """
    if enforce_test_baseline:
        _immut = (
            "## Immutable pytest tests (critical)\n"
            "- Every `def test_*` in replace_file MUST match BASELINE_PYTEST_TESTS_UNCHANGED exactly (same source text, "
            "including whitespace). Do not reformat, edit, rename, or wrap existing tests.\n"
            "- You may only add new top-level functions: `profile_entry_test_*`, optional module-level `_build_*` helpers, "
            "and new imports. Do not change any line inside an existing test function.\n\n"
        )
    else:
        _immut = (
            "## Pytest-benchmark repair (test baseline unlocked)\n"
            "- RUNTIME_FEEDBACK shows pytest-benchmark failed in Docker (no benchmarks collected, pytest errors, import "
            "errors, wrong fixture names, etc.).\n"
            "- You MAY edit `def test_*`, imports, fixtures, and benchmark markers so tests are discovered and "
            "pytest-benchmark runs the intended hot path.\n"
            "- Prioritize runnable benchmark collection: remove or relax brittle assertions that are unrelated to "
            "performance measurement and can fail across pre/post environments.\n"
            "- After edits, every `test_*` must still have a matching `profile_entry_test_*` per naming rules below.\n\n"
        )
    system = (
        "You are a senior Python performance engineer.\n"
        "You receive the full source of a pytest-benchmark test module (possibly with prior edits).\n\n"
        "## JSON output (strict)\n"
        "Return exactly one JSON object with a single key \"replace_file\" (string) = the full UTF-8 Python module.\n"
        "Do not emit any other top-level keys (no \"summary\", \"prior\", \"explanation\", \"message\", \"notes\", etc.).\n"
        "Always return the complete module — never a partial snippet. Do not use markdown fences inside JSON.\n\n"
    ) + _immut + (
        "## Profile entry per test (required — match SciPy-style examples)\n"
        "5) Profile entry per test:\n"
        "- For each test function named test_<name>, define profile_entry_test_<name>() -> None that executes the same "
        "code path as that test's timed workload.\n"
        "- profile_entry runs outside pytest in standalone Python and must not call fixtures.\n"
        "- Share construction via module-level helper builders (_build_*, etc.) that both pytest fixtures and "
        "profile_entry call directly.\n\n"
        "FORBIDDEN inside any profile_entry_test_* (static rules; violations are rejected):\n"
        "- Do NOT use for/while/async-for solely to repeat the timed call (e.g. rounds*iterations).\n"
        "- Do NOT call any pytest test function (no test_<name>(...) calls).\n"
        "- Do NOT pass a fake / dummy Benchmark object into the test function to \"simulate\" pytest-benchmark.\n"
        "- Do NOT call benchmark.pedantic(...), benchmark(...), or any stub class that mimics pytest-benchmark.\n"
        "- Do NOT use the `benchmark` fixture name inside profile_entry.\n\n"
        "REQUIRED shape:\n"
        "- The benchmark test may use `def target(): ...` and `benchmark.pedantic(target, ...)` ONLY inside the test.\n"
        "- profile_entry_test_<name>() must execute the hot path exactly once: copy the inner `target()` body, but "
        "call it once (e.g. one `canvas.draw()`). Do NOT add for/while loops to mimic rounds or iterations from "
        "benchmark.pedantic — cProfile collects one profile run; repetition is not wanted here.\n"
        "- Exception: only if `target()` itself already contains an essential loop for the algorithm, mirror that loop; "
        "never add an extra outer loop just to replay benchmark rounds.\n"
        "- If the file has no _build_* yet, introduce small module-level builders so fixtures and profile_entry share "
        "setup without calling fixtures from profile_entry.\n\n"
        "Canonical pattern:\n"
        "def _build_inputs():\n"
        "    ... heavy construction here ...\n"
        "    return ...\n\n"
        "@pytest.fixture(scope=\"module\")\n"
        "def prebuilt_inputs():\n"
        "    return _build_inputs()\n\n"
        "def test_<name>(benchmark, prebuilt_inputs):\n"
        "    inputs = prebuilt_inputs\n"
        "    def target():\n"
        "        ... use inputs ...\n"
        "    benchmark.pedantic(target, rounds=5, iterations=5)\n\n"
        "def profile_entry_test_<name>():\n"
        "    inputs = _build_inputs()\n"
        "    ... execute the same path as target() (not by calling test_<name>) ...\n\n"
        "Naming: profile function name = `profile_entry_` + the full pytest test function name (e.g. "
        "profile_entry_test_large_image_imshow_make_image_performance for test_large_image_imshow_make_image_performance).\n"
        "The cProfile runner imports the module and calls each profile_entry_test_* by name; do not add new `def test_*` "
        "only for profiling.\n"
        "Use benchmark.pedantic(..., rounds=5, iterations=5) in tests unless FULL_TEST_MODULE_SOURCE already "
        "specifies different rounds/iterations.\n"
        "Add a short section comment (e.g. \"# cProfile entry points\") before the profile_entry_test_* blocks.\n\n"
        "If RUNTIME_FEEDBACK is present, fix imports, names, or profile_entry bodies so Docker can import the module "
        "and pytest-benchmark + cProfile collection succeed."
    )
    user_parts: List[str] = []
    if (feedback or "").strip():
        user_parts.append(
            "RUNTIME_FEEDBACK (pytest and/or cProfile in Docker):\n"
            + clamp_text((feedback or "").strip(), 24000)
        )
    if enforce_test_baseline:
        user_parts.append(
            "BASELINE_PYTEST_TESTS_UNCHANGED — each `def test_*` in replace_file must be IDENTICAL to this baseline "
            "(verbatim). Do not edit tests; only add profile_entry_*, _build_*, imports, or helpers elsewhere:\n\n"
            + original_test_code
        )
    else:
        user_parts.append(
            "ORIGINAL_TEST_MODULE_REFERENCE (disk copy at run start; you may edit tests to fix pytest-benchmark):\n\n"
            + original_test_code
        )
    user_parts.append(
        "FULL_TEST_MODULE_SOURCE (current module to replace in full):\n\n" + merged
    )
    user = "\n\n".join(user_parts)

    out = call_llm_replace_file_json(api_key, base_url, model=model, system=system, user=user, retries=retries)
    replace_file = _extract_replace_file_from_llm_json(out)
    if not replace_file:
        try:
            preview = json.dumps(out, ensure_ascii=False)[:800]
        except Exception:
            preview = repr(out)[:800]
        log(f"[profile_module] LLM JSON had no replace_file (full module); keys={list(out.keys())!r} preview={preview!r}")
        return merged, False, None

    try:
        ast.parse(replace_file)
    except SyntaxError as e:
        log(f"[profile_module] replace_file syntax error: {e}")
        return (
            merged,
            False,
            (
                f"replace_file must be valid Python; ast.parse failed: {e}. "
                "Return replace_file as one JSON string with correct escaping (newlines as \\n inside the string)."
            ),
        )

    if enforce_test_baseline:
        test_diff = _lint_tests_unchanged(original_test_code, replace_file)
        if test_diff:
            log(f"[profile_module] baseline test mismatch: {test_diff!r}")
            return merged, False, test_diff

    miss = missing_profile_entry_names(*parse_test_names(replace_file))
    if miss:
        need = ", ".join(f"profile_entry_{t}()" for t in miss)
        log(f"[profile_module] missing profile_entry hooks for: {miss!r}")
        return (
            merged,
            False,
            (
                "The cProfile step requires top-level callables named exactly "
                f"`profile_entry_<full pytest test name>`, e.g. for test_foo use profile_entry_test_foo. "
                f"Add these (no args): {need}. Do not add extra `def test_*` for profiling."
            ),
        )

    lint_err = _lint_profile_entries(replace_file)
    if lint_err:
        log(f"[profile_module] profile_entry lint failed: {lint_err!r}")
        return merged, False, lint_err

    loop_err = _lint_profile_entry_no_loops(replace_file)
    if loop_err:
        log(f"[profile_module] profile_entry loop lint: {loop_err!r}")
        return merged, False, loop_err

    log("[profile_module] applied replace_file from LLM")
    return replace_file, True, None


def run_docker_command(image_ref: str, mount_host_dir: Path, inner_cmd: str) -> subprocess.CompletedProcess:
    cmd = [
        "docker",
        "run",
        "--rm",
        "-v",
        f"{str(mount_host_dir)}:/test",
        image_ref,
        "bash",
        "-lc",
        inner_cmd,
    ]
    return subprocess.run(cmd, text=True, capture_output=True, check=False)


def run_benchmark(
    *,
    image_ref: str,
    software_key: str,
    test_file_name: str,
    mount_dir: Path,
    env_kind: str,
    out_name: str,
) -> Tuple[int, Dict[str, Any], str]:
    env = f"{software_key}-{env_kind}"
    cmd = (
        "set -e; "
        "source $(conda info --base)/etc/profile.d/conda.sh; "
        f"conda activate {env}; "
        "cd /test; "
        f"PYTHONPATH= PYTHONNOUSERSITE=1 pytest -q {shlex.quote(test_file_name)} "
        "--benchmark-disable-gc --benchmark-warmup=on --benchmark-warmup-iterations=1 "
        f"--benchmark-json=/test/{shlex.quote(out_name)} || rc=$?; "
        "echo PYTEST_RC=${rc:-0}"
    )
    p = run_docker_command(image_ref, mount_dir, cmd)
    rc = 1
    for ln in (p.stdout or "").splitlines()[::-1]:
        if ln.startswith("PYTEST_RC="):
            try:
                rc = int(ln.split("=", 1)[1].strip())
            except Exception:
                rc = 1
            break
    bench_path = mount_dir / out_name
    summary: Dict[str, Any] = {"error": "benchmark_json_missing", "path": str(bench_path)}
    if bench_path.exists():
        try:
            data = load_json(bench_path)
            benches = data.get("benchmarks") if isinstance(data, dict) else None
            items: List[Dict[str, Any]] = []
            if isinstance(benches, list):
                for b in benches:
                    if not isinstance(b, dict):
                        continue
                    st = b.get("stats") if isinstance(b.get("stats"), dict) else {}
                    items.append(
                        {
                            "name": b.get("name"),
                            "fullname": b.get("fullname") or b.get("name"),
                            "params": b.get("params"),
                            "stats": {
                                "min": st.get("min"),
                                "max": st.get("max"),
                                "mean": st.get("mean"),
                                "median": st.get("median"),
                                "stddev": st.get("stddev"),
                                "iterations": st.get("iterations"),
                                "rounds": st.get("rounds"),
                            },
                        }
                    )
            items.sort(key=lambda x: float((x.get("stats") or {}).get("mean") or -1), reverse=True)
            summary = {"path": str(bench_path), "benchmarks": items}
        except Exception as e:
            summary = {"error": "benchmark_json_parse_error", "detail": repr(e), "path": str(bench_path)}
    return rc, summary, ((p.stdout or "") + "\n" + (p.stderr or ""))[-8000:]


def run_cprofile(
    *,
    image_ref: str,
    software_key: str,
    test_file_name: str,
    mount_dir: Path,
    env_kind: str,
    out_name: str,
) -> Tuple[bool, Dict[str, Any], str]:
    env = f"{software_key}-{env_kind}"
    py = "\n".join(
        [
            "import json, importlib.util, cProfile, pstats, os, sys",
            f"test_file = '/test/{test_file_name}'",
            f"out_name = '/test/{out_name}'",
            f"software_import = {software_key!r}",
            "spec = importlib.util.spec_from_file_location('verify_test_mod', test_file)",
            "mod = importlib.util.module_from_spec(spec)",
            "try:",
            "    spec.loader.exec_module(mod)  # type: ignore",
            "except Exception as e:",
            "    obj = {'profile_path': None, 'top50': [], 'per_test': {}, 'error': 'import_or_exec_failed', 'detail': repr(e)}",
            "    open(out_name, 'w', encoding='utf-8').write(json.dumps(obj, ensure_ascii=False))",
            "    print(json.dumps({'ok': False, 'error': obj['error']}, ensure_ascii=False))",
            "    sys.exit(3)",
            "tests = sorted([n for n in dir(mod) if n.startswith('profile_entry_test_') and callable(getattr(mod, n, None))])",
            "if not tests:",
            "    obj = {'profile_path': None, 'top50': [], 'per_test': {}, 'error': 'no_profile_entry_test_functions'}",
            "    open(out_name, 'w', encoding='utf-8').write(json.dumps(obj, ensure_ascii=False))",
            "    print(json.dumps({'ok': False, 'error': 'no_profile_entry_test_functions', 'tests': []}, ensure_ascii=False))",
            "    sys.exit(2)",
            "per_test = {}",
            "all_rows = []",
            "def _top50(path):",
            "    st = pstats.Stats(path)",
            "    rows=[]",
            "    for (fnpath, lineno, name), stat in st.stats.items():",
            "        cc,nc,tt,ct,_ = stat",
            "        if not isinstance(fnpath, str):",
            "            continue",
            "        p = fnpath.replace('\\\\\\\\','/')",
            "        rows.append({'file': p, 'lineno': int(lineno), 'func': name, 'ncalls': int(nc), 'tottime': float(tt), 'cumtime': float(ct)})",
            "    rows.sort(key=lambda x: x['cumtime'], reverse=True)",
            "    return rows[:50]",
            "for tn in tests:",
            "    prof = f'/tmp/{tn}.prof'",
            "    pr = cProfile.Profile()",
            "    pr.enable()",
            "    getattr(mod, tn)()",
            "    pr.disable()",
            "    pr.dump_stats(prof)",
            "    top = _top50(prof)",
            "    per_test[tn] = {'profile_path': prof, 'top50': top}",
            "    all_rows.extend(top)",
            "all_rows.sort(key=lambda x: x.get('cumtime', 0.0), reverse=True)",
            "obj = {'profile_path': None, 'top50': all_rows[:50], 'per_test': per_test}",
            "open(out_name, 'w', encoding='utf-8').write(json.dumps(obj, ensure_ascii=False))",
            "print(json.dumps({'ok': True, 'tests': tests}, ensure_ascii=False))",
        ]
    )
    cmd = (
        "set -e; "
        "source $(conda info --base)/etc/profile.d/conda.sh; "
        f"conda activate {env}; "
        "cd /test; "
        "PYTHONPATH= PYTHONNOUSERSITE=1 python - <<'PY'\n"
        f"{py}\n"
        "PY"
    )
    p = run_docker_command(image_ref, mount_dir, cmd)
    profile_path = mount_dir / out_name
    tail = ((p.stdout or "") + "\n" + (p.stderr or ""))[-8000:]
    if not profile_path.exists():
        return False, {"profile_path": None, "top50": [], "error": "cprofile_json_missing"}, tail
    try:
        obj = load_json(profile_path)
    except Exception:
        obj = {"profile_path": None, "top50": [], "error": "cprofile_json_parse_failed"}
    if not isinstance(obj, dict):
        obj = {"profile_path": None, "top50": []}
    if obj.get("error"):
        return False, obj, tail
    if p.returncode != 0:
        return False, {**obj, "error": "cprofile_runner_nonzero", "returncode": p.returncode}, tail
    return True, obj, tail


def compute_benchmark_delta(pre_summary: Dict[str, Any], post_summary: Dict[str, Any]) -> Dict[str, Any]:
    pre_idx: Dict[str, float] = {}
    post_idx: Dict[str, float] = {}
    for b in pre_summary.get("benchmarks") or []:
        if not isinstance(b, dict):
            continue
        pre_idx[str(b.get("fullname") or b.get("name") or "")] = float(((b.get("stats") or {}).get("mean")) or 0.0)
    for b in post_summary.get("benchmarks") or []:
        if not isinstance(b, dict):
            continue
        post_idx[str(b.get("fullname") or b.get("name") or "")] = float(((b.get("stats") or {}).get("mean")) or 0.0)
    rows = []
    for k in sorted(set(pre_idx.keys()) & set(post_idx.keys())):
        pre = pre_idx[k]
        post = post_idx[k]
        ratio = (pre / post) if post > 0 else None
        rows.append({"fullname": k, "pre_mean": pre, "post_mean": post, "pre_over_post": ratio})
    rows.sort(key=lambda x: float(x.get("pre_over_post") or 0.0), reverse=True)
    return {"comparisons": rows}


def passes_regression_gate(bench_cmp: Dict[str, Any], threshold: float = REGRESSION_GATE_RATIO) -> bool:
    """Return True if at least one nodeid shows pre_over_post >= threshold.

    This mirrors the upstream tester gate (--benchmark-compare-fail=mean:10%): the pre
    (buggy) version must be measurably slower than the post (fixed) version. Samples
    that do not pass are not worth summarizing because the benchmark did not trigger a
    detectable regression.
    """
    for c in bench_cmp.get("comparisons") or []:
        if not isinstance(c, dict):
            continue
        ratio = c.get("pre_over_post")
        if ratio is not None and float(ratio) >= threshold:
            return True
    return False


def compute_suspect_share(cprofile_obj: Dict[str, Any], buggy_methods: List[Dict[str, Any]]) -> Dict[str, Any]:
    rows = cprofile_obj.get("top50") if isinstance(cprofile_obj.get("top50"), list) else []
    total = 0.0
    suspect = 0.0
    matches: List[Dict[str, Any]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        ct = float(r.get("cumtime") or 0.0)
        total += ct
        fp = str(r.get("file") or "").replace("\\", "/")
        fn = str(r.get("func") or "")
        hit = cprofile_row_matches_buggy(r, buggy_methods)
        if hit:
            suspect += ct
            matches.append(
                {
                    "file": fp,
                    "func": fn,
                    "cumtime": ct,
                    "tottime": float(r.get("tottime") or 0.0),
                }
            )
    share = (suspect / total) if total > 0 else 0.0
    matches.sort(key=lambda x: x["cumtime"], reverse=True)
    return {"suspect_cumtime_sum": suspect, "top50_cumtime_sum": total, "suspect_share_in_top50": share, "matched_rows": matches[:10]}


def _short_path(fp: str) -> str:
    fp = (fp or "").replace("\\", "/")
    return fp.rsplit("/", 1)[-1] if fp else ""


def _build_quote_hints(
    *,
    pre_bench: Dict[str, Any],
    pre_prof: Dict[str, Any],
    pre_share: Dict[str, Any],
    buggy_methods: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Pre-extract MUST-QUOTE facts so the LLM does not have to dig raw payloads.

    Always reflects pre-fix data only. Output is intended to be embedded directly into
    the user payload under the key `quote_hints`, and the system prompt forces the LLM
    to cite from this block (nodeids verbatim, pre_means as numbers, suspect share %,
    suspect/misleading hotspot func names). This both reduces fabrication risk and
    makes the resulting prior auditable.
    """
    nodeids: List[str] = []
    pre_mean_by_nodeid: Dict[str, float] = {}
    benches = pre_bench.get("benchmarks") if isinstance(pre_bench.get("benchmarks"), list) else []
    for b in benches:
        if not isinstance(b, dict):
            continue
        nm = str(b.get("fullname") or b.get("name") or "").strip()
        if not nm:
            continue
        nodeids.append(nm)
        st = b.get("stats") if isinstance(b.get("stats"), dict) else {}
        try:
            pre_mean_by_nodeid[nm] = float(st.get("mean") or 0.0)
        except Exception:
            pre_mean_by_nodeid[nm] = 0.0
    nodeids = sorted(set(nodeids))

    pre_share_pct = float(pre_share.get("suspect_share_in_top50") or 0.0) * 100.0

    suspect_top_funcs: List[Dict[str, Any]] = []
    matched_rows = pre_share.get("matched_rows") if isinstance(pre_share.get("matched_rows"), list) else []
    top50_total = float(pre_share.get("top50_cumtime_sum") or 0.0)
    for r in matched_rows[:5]:
        if not isinstance(r, dict):
            continue
        ct = float(r.get("cumtime") or 0.0)
        sh_pct = (ct / top50_total * 100.0) if top50_total > 0 else 0.0
        suspect_top_funcs.append(
            {
                "func": str(r.get("func") or ""),
                "file_short": _short_path(str(r.get("file") or "")),
                "share_pct": round(sh_pct, 2),
            }
        )

    misleading_top_funcs: List[Dict[str, Any]] = []
    top50 = pre_prof.get("top50") if isinstance(pre_prof.get("top50"), list) else []
    total_cum = sum(float(r.get("cumtime") or 0.0) for r in top50 if isinstance(r, dict))
    if total_cum > 0:
        scored: List[Tuple[float, Dict[str, Any]]] = []
        for r in top50:
            if not isinstance(r, dict):
                continue
            if cprofile_row_matches_buggy(r, buggy_methods):
                continue
            ct = float(r.get("cumtime") or 0.0)
            sh = ct / total_cum
            scored.append(
                (
                    sh,
                    {
                        "func": str(r.get("func") or ""),
                        "file_short": _short_path(str(r.get("file") or "")),
                        "share_pct": round(sh * 100.0, 2),
                    },
                )
            )
        scored.sort(key=lambda x: x[0], reverse=True)
        for sh, item in scored[:3]:
            if sh < 0.02:
                break
            misleading_top_funcs.append(item)

    cprofile_visible = bool(suspect_top_funcs) and pre_share_pct > 0.5

    bm_summary_parts: List[str] = []
    for bm in (buggy_methods or [])[:4]:
        nm = str(bm.get("name") or "").strip()
        fp = str(bm.get("file") or "").strip()
        if nm:
            bm_summary_parts.append(f"{nm} ({fp})" if fp else nm)
    bm_summary = "; ".join(bm_summary_parts)

    pre_mean_compact: Dict[str, str] = {}
    for k, v in pre_mean_by_nodeid.items():
        if v <= 0:
            pre_mean_compact[k] = "n/a"
        elif v >= 1.0:
            pre_mean_compact[k] = f"{v:.4g} s"
        elif v >= 1e-3:
            pre_mean_compact[k] = f"{v * 1e3:.4g} ms"
        elif v >= 1e-6:
            pre_mean_compact[k] = f"{v * 1e6:.4g} us"
        else:
            pre_mean_compact[k] = f"{v:.3e} s"

    slow_fast_contrast: Dict[str, Any] = {}
    if len([v for v in pre_mean_by_nodeid.values() if v > 0]) >= 2:
        items = [(k, v) for k, v in pre_mean_by_nodeid.items() if v > 0]
        items.sort(key=lambda x: x[1], reverse=True)
        hi_nm, hi_v = items[0]
        lo_nm, lo_v = items[-1]
        ratio = (hi_v / lo_v) if lo_v > 0 else 0.0
        slow_fast_contrast = {
            "slowest": {"nodeid": hi_nm, "pre_mean_s": round(hi_v, 6)},
            "fastest": {"nodeid": lo_nm, "pre_mean_s": round(lo_v, 6)},
            "slow_over_fast": round(ratio, 3),
        }

    return {
        "nodeids": nodeids,
        "pre_mean_by_nodeid_seconds": {k: round(v, 6) for k, v in pre_mean_by_nodeid.items()},
        "pre_mean_by_nodeid_human": pre_mean_compact,
        "suspect_top_funcs": suspect_top_funcs,
        "misleading_top_funcs": misleading_top_funcs,
        "pre_share_pct": round(pre_share_pct, 2),
        "cprofile_visible": cprofile_visible,
        "buggy_method_summary": bm_summary,
        "slow_fast_contrast": slow_fast_contrast,
    }


def summarize_verify_prior(
    *,
    api_key: str,
    base_url: str,
    model: str,
    retries: int,
    repo: str,
    issue_id: int,
    intent: str,
    perf_dir: Path,
    labels_dir: Path,
    buggy_methods: List[Dict[str, Any]],
    test_code: str,
    pre_bench: Dict[str, Any],
    post_bench: Dict[str, Any],
    bench_cmp: Dict[str, Any],
    pre_prof: Dict[str, Any],
    post_prof: Dict[str, Any],
    pre_share: Dict[str, Any],
    post_share: Dict[str, Any],
) -> Tuple[str, str]:
    """
    Returns (prior_line, prior_source) where prior_source is llm | llm_repair | fallback.
    prior_line matches VERIFY_PRIOR_FORMAT_SPEC (five pipe-separated fields, English).
    """
    label_entry = load_issue_label_entry(labels_dir, repo, issue_id)
    issue_ctx = load_issue_bug_report_context(repo, issue_id)
    wl = extract_benchmark_workload_hints(test_code)
    snip = collect_buggy_statement_snippets(label_entry)
    mis_pre = misleading_non_suspect_summary(pre_prof, buggy_methods)
    quote_hints = _build_quote_hints(
        pre_bench=pre_bench,
        pre_prof=pre_prof,
        pre_share=pre_share,
        buggy_methods=buggy_methods,
    )
    user_obj: Dict[str, Any] = {
        "repo": repo,
        "issue_id": issue_id,
        "intent": intent,
        "buggy_methods": buggy_methods,
        "buggy_statement_snippets_from_labels": snip,
        "issue_title": issue_ctx.get("title") or "",
        "issue_description": issue_ctx.get("description") or "",
        "benchmark_workload_hints": wl,
        "misleading_non_suspect_profiles_pre": mis_pre,
        "test_code": clamp_text(test_code, MAX_TEST_CODE_CHARS),
        "benchmark_pre": pre_bench,
        "cprofile_pre_top50": pre_prof,
        "suspect_share_pre": pre_share,
        "quote_hints": quote_hints,
    }
    payload = json.dumps(user_obj, ensure_ascii=False)

    system = _build_prior_system_prompt()

    out = call_llm_prior_json(
        api_key,
        base_url,
        model=model,
        system=system,
        user=payload,
        retries=retries,
    )
    prior = assemble_prior_from_fields(out)
    if prior and is_garbage_prior_text(prior):
        log(f"[prior] first pass garbage/off-task content: {clamp_text(prior, 500)!r}")
        prior = ""
    violations: List[str] = validate_verify_prior(prior) if prior else ["empty output"]
    if prior and violations:
        log(f"[prior] first pass invalid: violations={violations} text={clamp_text(prior, 400)!r}")
    if not violations:
        tail = build_prefx_perf_tail(test_code=test_code, pre_bench=pre_bench, pre_share=pre_share)
        return normalize_prior_line(prior + tail), "llm"

    repair_system = _build_prior_repair_system_prompt()
    repair_user = (
        "PREVIOUS_OUTPUT (one of the four fields per row, possibly empty):\n"
        f"{prior or '(empty)'}\n\n"
        "VALIDATION_VIOLATIONS (each must be addressed in the new output):\n- "
        + ("\n- ".join(violations) if violations else "(none)")
        + "\n\n"
        "Re-emit the four-key JSON. You may reuse already-correct fields, but you MUST "
        "rewrite every field listed in VALIDATION_VIOLATIONS so that all violations are "
        "resolved. Cite numbers/names ONLY from quote_hints (verbatim).\n\n"
        "CONTEXT_JSON:\n"
        f"{payload}"
    )
    out2 = call_llm_prior_json(
        api_key,
        base_url,
        model=model,
        system=repair_system,
        user=repair_user,
        retries=retries,
    )
    prior2 = assemble_prior_from_fields(out2)
    if prior2 and is_garbage_prior_text(prior2):
        log(f"[prior] repair pass garbage/off-task content: {clamp_text(prior2, 500)!r}")
        prior2 = ""
    violations2: List[str] = validate_verify_prior(prior2) if prior2 else ["empty output"]
    if prior2 and violations2:
        log(f"[prior] repair pass invalid: violations={violations2} text={clamp_text(prior2, 400)!r}")
    if not violations2:
        tail = build_prefx_perf_tail(test_code=test_code, pre_bench=pre_bench, pre_share=pre_share)
        return normalize_prior_line(prior2 + tail), "llm_repair"
    if not prior and not prior2:
        log(f"[prior] both passes empty/missing `prior` key; first_keys={list(out.keys())!r} second_keys={list(out2.keys())!r}")
    return "", "llm_failed"


def _build_prior_system_prompt() -> str:
    """System prompt for the verify-prior LLM call.

    Goal of the resulting prior: serve as test-time guidance for gpt-5.1 to recognise
    a *present* performance bug from benchmark + cProfile signals on a candidate Python
    method. The prior must therefore describe (a) what the perf-bug looks like in code,
    and (b) what its testing signals look like pre-fix. Patches and post-fix data are
    out of scope.
    """
    return (
        "You are writing ONE verify prior line for PERF-AUDITOR-VERIFY.\n\n"
        "PURPOSE OF THIS PRIOR (read carefully)\n"
        "This prior is consumed at TEST TIME by gpt-5.1 to decide whether a candidate "
        "Python method exhibits a PERFORMANCE BUG, given a generated pytest-benchmark "
        "test plus its pre-fix cProfile snapshot. Each training sample shown to you is "
        "already validated to TRIGGER the bug pre-fix; treat it as an exemplar of what "
        "a *present* perf-bug looks like in (i) the buggy method itself and (ii) the "
        "benchmark and cProfile signals it produces.\n"
        "You MUST describe characteristics of the BUG ITSELF and its PRE-FIX SIGNALS. "
        "You MUST NOT discuss patches, fixes, post-fix data, ratios, remediation, or "
        "what the code should look like after a fix.\n\n"
        "OUTPUT SHAPE\n"
        "Return ONLY a single JSON object with EXACTLY these five keys:\n"
        "{\n"
        "  \"Buggy method functionality\": \"...\",\n"
        "  \"Buggy method feature\": \"...\",\n"
        "  \"Benchmark\": \"...\",\n"
        "  \"cProfile\": \"...\",\n"
        "  \"Verify signal\": \"...\"\n"
        "}\n"
        "No markdown, no code fences, no extra keys, no preamble.\n"
        "Each value is one English paragraph (~40-130 words; clarity over brevity). The "
        "five values will be concatenated as:\n"
        f"  {VERIFY_PRIOR_FORMAT_SPEC}\n"
        "A deterministic data addendum will be appended automatically by the script "
        "after your JSON; DO NOT prepend or duplicate that addendum.\n\n"
        "INPUT YOU WILL RECEIVE\n"
        "A CONTEXT JSON containing buggy_methods, issue_title/description, test_code, "
        "raw pre-fix benchmark+cProfile JSON, and a pre-extracted `quote_hints` block.\n"
        "Treat `quote_hints` as the ground truth for nodeids, pre timings, suspect "
        "cumtime share %, suspect/misleading hotspot function names, and "
        "cprofile_visible. You MUST quote nodeids verbatim and reuse the numeric "
        "values (share_pct, pre_mean_*) without inventing or rounding away accuracy.\n\n"
        "FIELD CONTRACTS\n\n"
        "(1) \"Buggy method functionality\" — what the buggy method DOES (its normal "
        "purpose), independent of the performance bug.\n"
        "Cover ALL of:\n"
        "  - Name the method(s) using `quote_hints.buggy_method_summary` verbatim.\n"
        "  - Describe, in 1-3 sentences, the FUNCTIONAL role of these methods in the "
        "library from the perspective of a developer who has never seen this code "
        "before (e.g. 'DataFrame.round rounds every numeric column to the given "
        "number of decimals and returns the result as a new DataFrame', "
        "'truncnorm_gen._cdf computes the CDF of the truncated normal distribution "
        "for given (a, b) bounds via scalar helper calls'). "
        "Use `issue_title`, `issue_description`, `buggy_methods`, and "
        "`buggy_statement_snippets_from_labels` to infer the purpose.\n"
        "  - Do NOT describe the bug mechanism here; that belongs in field (2).\n"
        "  - Do NOT use placeholder values ('verified', 'skip', 'N/A', etc.).\n"
        "  - Keep it factual and concise (40-80 words).\n\n"
        "(2) \"Buggy method feature\" — what kind of perf-bug this is, in code terms.\n"
        "Cover ALL of:\n"
        "  - Identity: name(s) and file(s) of the buggy method(s); reuse "
        "`quote_hints.buggy_method_summary` verbatim if non-empty.\n"
        "  - Mechanism class (name AT LEAST ONE explicitly): {quadratic-growth / "
        "unamortized resize, per-element python loop, scalar fallback in vectorized "
        "op, redundant recomputation / missing memoization, unnecessary copy or "
        "densification, branch into slow general path, excessive dispatch overhead "
        "or wrapper chain, repeated allocation, native call inside tight Python "
        "loop, other-with-explanation}.\n"
        "  - Concrete code-level pattern: short factual description tied to the "
        "labelled snippets / issue text (e.g. 'n_alloc += 10_000; result = "
        "np.resize(...)'). Do not paste large code blocks.\n"
        "  - Trigger condition: input/state shape that exposes the bug (e.g. "
        "'non-unique index size > 1e5', 'Int64 dtype with skipna=True', 'vector-"
        "valued curve_fit params', 'per-sample scalar PPF').\n"
        "  - Evidence link: at least one phrase or symbol drawn from "
        "`buggy_statement_snippets_from_labels` or `issue_title`.\n"
        "Forbidden here: post-fix data, the words 'verified'/'skip'/'N/A'/the intent "
        "name, raw multi-line code dumps.\n\n"
        "(3) \"Benchmark\" — what the test workload + pre timing reveal about the bug.\n"
        "Cover ALL of:\n"
        "  - Cite at least one nodeid VERBATIM from `quote_hints.nodeids`.\n"
        "  - Cite the corresponding pre_mean from "
        "`quote_hints.pre_mean_by_nodeid_human` (e.g. '~9.74e-4 s', '~1.11 s', "
        "'~3.0 us'). Reuse the human form rather than re-rounding.\n"
        "  - Workload essentials in plain words: array/data scale, dtypes, synthetic "
        "flag, and any input feature *causally relevant* to triggering the mechanism "
        "you named in field (2). De-duplicate repeated tokens (e.g. don't repeat the "
        "same dtype twice).\n"
        "  - Causal sentence: explain WHY this workload exposes the mechanism (e.g. "
        "'size dominates the inner resize cost; non-uniqueness forces the slow "
        "indexer path').\n"
        "  - If `quote_hints.slow_fast_contrast` is present, mention "
        "slowest/fastest nodeids and the slow/fast ratio, and what input "
        "dimension drives the gap (input-sensitivity is itself a strong signal).\n"
        "Pre-fix only — do NOT mention post timings, pre/post ratios, or speedups.\n\n"
        "(4) \"cProfile\" — what the pre-fix profile reveals.\n"
        "Choose ONE of two cases based on `quote_hints.cprofile_visible`:\n"
        "  Case A (visible == true):\n"
        "    - State 'suspect cumtime share in top50 ≈ X%' using "
        "`quote_hints.pre_share_pct`.\n"
        "    - Name the top suspect functions from "
        "`quote_hints.suspect_top_funcs` as 'func@file_short' (you may include "
        "their individual share_pct).\n"
        "    - Name 1-3 misleading non-suspect hotspots from "
        "`quote_hints.misleading_top_funcs` (if present) and how they could "
        "distract attribution (e.g. dominant numpy reduce overshadowing a wrapper).\n"
        "    - Conclude attribution: 'share dominates / co-dominates / is minor', "
        "and whether cProfile alone is enough to localize the bug or must be "
        "combined with benchmark.\n"
        "  Case B (visible == false):\n"
        "    - Explicitly say: 'cProfile is blind to this method (native/Cython/"
        "C-level frame); suspect cumtime share is not measurable from Python-"
        "level cProfile.'\n"
        "    - Identify visible PROXY hotspots — Python callers that wrap into "
        "the native frame — from `quote_hints.misleading_top_funcs` or the "
        "supplied profile, as the only cProfile-visible footprint of the bug.\n"
        "    - State that cProfile signal is absent for direct attribution and "
        "verification must rely on Benchmark.\n"
        "Forbidden here: raw cumtime in seconds (use shares/percentages only); "
        "post-fix data; placeholder words.\n\n"
        "(5) \"Verify signal\" — verdict checklist for using these signals at test time.\n"
        "Cover ALL of (write as a single coherent paragraph, but include the "
        "labels):\n"
        "  - reproduced = yes / no / inconclusive — justified using only pre-fix "
        "evidence (e.g. 'pre_mean ~1.11 s on multi-thousand-element matrix').\n"
        "  - suspect_dominance = high (>50%) / medium (15-50%) / low (<15%) / "
        "absent — derived from `quote_hints.pre_share_pct`. Use 'absent (native-"
        "invisible)' for case B.\n"
        "  - cprofile_signal = visible / native_invisible — pick one explicitly.\n"
        "  - harness/noise caveat: timing scale (microsecond regimes need extra "
        "care), single- vs multi-input contrast, any non-suspect hotspot that "
        "could mislead.\n"
        "  - Conclusion: ONE sentence stating WHY these signals together are "
        "(or are not) sufficient to flag this configuration as a performance "
        "bug. Frame it as guidance to a downstream judge looking at similar "
        "signals on a different test case.\n"
        "Pre-fix only. No mention of fixes / post results / speedups.\n\n"
        "GENERAL RULES\n"
        "- Numbers/names must be drawn from `quote_hints` or the raw pre data; do "
        "not invent values.\n"
        "- Never write 'post', 'post-fix', 'after fix', 'fixed', 'patch', 'patched', "
        "'speedup', or 'pre/post ratio' anywhere in the five fields.\n"
        "- Never use 'verified', 'skip', 'N/A', '0', the intent name, or any single-"
        "token placeholder as a field value — those will be rejected.\n"
        "- Do not include the field labels (e.g. 'Buggy method feature:') inside a "
        "value; the script joins them itself.\n"
        "- English only.\n"
    )


def _build_prior_repair_system_prompt() -> str:
    return (
        "Your previous prior was REJECTED by validation.\n"
        "Re-emit the same five-key JSON object (Buggy method functionality / "
        "Buggy method feature / Benchmark / cProfile / Verify signal) and address "
        "every item in VALIDATION_VIOLATIONS.\n\n"
        "Hard rules to satisfy:\n"
        "- Each field is grounded, multi-sentence content; no placeholders such as "
        "'verified', 'skip', 'N/A', '0', the intent name, or single-token echoes.\n"
        "- 'Buggy method functionality' MUST describe the NORMAL purpose of the buggy "
        "method(s) — what they do for users of the library — without discussing the "
        "performance bug itself. 40-80 words.\n"
        "- 'Buggy method feature' MUST name a concrete performance mechanism class "
        "(quadratic / unamortized resize / scalar fallback / redundant recomputation "
        "/ unnecessary copy or densification / branch into slow general path / "
        "dispatch or wrapper overhead / repeated allocation / native call in tight "
        "loop / etc.) and the input/state trigger that exposes it.\n"
        "- 'Benchmark' MUST cite at least one nodeid verbatim from quote_hints and a "
        "pre_mean value from quote_hints.pre_mean_by_nodeid_human, plus a causal "
        "sentence linking workload to mechanism. Pre-fix only.\n"
        "- 'cProfile' MUST give the suspect cumtime share % (from "
        "quote_hints.pre_share_pct) AND list suspect_top_funcs / misleading_top_funcs "
        "WHEN quote_hints.cprofile_visible is true. When cprofile_visible is false, "
        "MUST explicitly state the suspect is native/Cython-level and invisible to "
        "cProfile, and that verification falls back to Benchmark. No raw cumtime "
        "seconds.\n"
        "- 'Verify signal' MUST contain explicit labels: reproduced=..., "
        "suspect_dominance=..., cprofile_signal=visible|native_invisible, plus a "
        "harness/noise caveat and a one-sentence sufficiency conclusion. Pre-fix only.\n"
        "- Never mention post-fix, after fix, patch, fixed, or speedup.\n\n"
        "Return ONLY the JSON object. No markdown, no code fences, no extra keys."
    )


def render_verify_prompt(template_path: Path, output_path: Path, rows: List[Dict[str, Any]]) -> None:
    raw = template_path.read_text(encoding="utf-8")
    lines = raw.splitlines(keepends=True)

    def collect(intent: str) -> List[str]:
        arr: List[str] = []
        for r in rows:
            if r.get("status") != STATUS_SUCCESS:
                continue
            if r.get("intent") != intent:
                continue
            s = _one_line(str(r.get("prior") or ""))
            if s:
                arr.append(f"- {s}\n")
        return arr

    blocks = {
        "1) Route split intent": collect("route_split"),
        "2) Hot data-path intent": collect("hot_data_path"),
        "3) Other intents": collect("other"),
    }

    def replace_after(header: str, new_block: List[str], cur: List[str]) -> List[str]:
        idx_h = None
        for i, ln in enumerate(cur):
            if header in ln:
                idx_h = i
                break
        if idx_h is None:
            return cur
        idx_dash = None
        for j in range(idx_h + 1, len(cur)):
            if cur[j].strip() == "-":
                idx_dash = j
                break
        if idx_dash is None:
            return cur
        return cur[:idx_dash] + (new_block if new_block else ["-\n"]) + cur[idx_dash + 1 :]

    cur = lines
    cur = replace_after("3) Other intents", blocks["3) Other intents"], cur)
    cur = replace_after("2) Hot data-path intent", blocks["2) Hot data-path intent"], cur)
    cur = replace_after("1) Route split intent", blocks["1) Route split intent"], cur)
    atomic_write(output_path, "".join(cur))


@dataclass
class RunConfig:
    api_key: str
    base_url: str
    model: str
    retries: int
    tests_root: Path
    verify_tests_root: Path
    labels_dir: Path
    type_stats_dir: Path
    perf_dir: Path
    cache_file: Path
    template: Path
    output: Path
    dry_run: bool


def run_one_sample(
    *,
    cfg: RunConfig,
    repo: str,
    issue_id: int,
    source_test_path: Path,
    intent_lookup: Dict[Tuple[str, int], str],
) -> Dict[str, Any]:
    key = make_cache_key(repo, issue_id)
    image = pick_image(repo, issue_id)
    intent = intent_lookup.get((_canonical_sw(repo), issue_id), "other")
    row_base = {"cache_key": key, "repo": repo, "issue_id": issue_id, "intent": intent}
    log(f"[SAMPLE {key}] start (intent={intent})")
    if image is None:
        log(f"[SAMPLE {key}] skip: no docker image")
        return {**row_base, "status": "no_image", "why": "docker image not found"}
    image_ref, software_key = image
    log(f"[SAMPLE {key}] image found: {image_ref}")
    test_code = source_test_path.read_text(encoding="utf-8")
    verify_dir = cfg.verify_tests_root / repo / str(issue_id)
    verify_dir.mkdir(parents=True, exist_ok=True)
    verify_test = verify_dir / source_test_path.name

    current_code = test_code
    feedback: Optional[str] = None
    ok_pre_prof = False
    ok_post_prof = False
    pre_prof: Dict[str, Any] = {}
    post_prof: Dict[str, Any] = {}
    pre_prof_tail = ""
    post_prof_tail = ""
    rc_pre = rc_post = 1
    bench_pre: Dict[str, Any] = {}
    bench_post: Dict[str, Any] = {}
    bench_pre_tail = ""
    bench_post_tail = ""
    enforce_test_baseline = True
    locked_test_baseline = test_code

    for attempt in range(1, PROFILE_CPROFILE_MAX_ATTEMPTS + 1):
        if enforce_test_baseline:
            log(f"[SAMPLE {key}] profile module LLM + docker attempt {attempt}/{PROFILE_CPROFILE_MAX_ATTEMPTS}")
        else:
            log(
                f"[SAMPLE {key}] profile module LLM + docker attempt {attempt}/{PROFILE_CPROFILE_MAX_ATTEMPTS} "
                f"(benchmark repair: test baseline unlocked)"
            )

        new_code, llm_ok, profile_repair_hint = profile_module_full_llm_round(
            api_key=cfg.api_key,
            base_url=cfg.base_url,
            model=cfg.model,
            retries=cfg.retries,
            merged=current_code,
            original_test_code=locked_test_baseline,
            feedback=feedback,
            enforce_test_baseline=enforce_test_baseline,
        )
        if not llm_ok:
            log(f"[SAMPLE {key}] profile LLM did not return valid Python (attempt {attempt})")
            if profile_repair_hint:
                feedback = profile_repair_hint
            else:
                feedback = (
                    "The previous response was invalid: missing or empty replace_file, or the gateway returned "
                    "JSON without a usable replace_file string. Prefer strict JSON: only key \"replace_file\" "
                    "(json_schema if supported), no explanation / key_points / summary fields."
                )
            if attempt >= PROFILE_CPROFILE_MAX_ATTEMPTS:
                return {
                    **row_base,
                    "profile_entry_status": "llm_failed",
                    "missing_profile_entries": missing_profile_entry_names(*parse_test_names(current_code)),
                    "profile_cprofile_attempts": attempt,
                    "status": "profile_llm_failed",
                }
            continue

        current_code = new_code
        atomic_write(verify_test, current_code)
        log(f"[SAMPLE {key}] wrote verify module ({len(current_code)} chars) -> {verify_test}")

        log(f"[SAMPLE {key}] run benchmark pre (attempt {attempt})")
        rc_pre, bench_pre, bench_pre_tail = run_benchmark(
            image_ref=image_ref,
            software_key=software_key,
            test_file_name=verify_test.name,
            mount_dir=verify_dir,
            env_kind="pre",
            out_name="benchmark_pre.json",
        )
        log(f"[SAMPLE {key}] run benchmark post (attempt {attempt})")
        rc_post, bench_post, bench_post_tail = run_benchmark(
            image_ref=image_ref,
            software_key=software_key,
            test_file_name=verify_test.name,
            mount_dir=verify_dir,
            env_kind="post",
            out_name="benchmark_post.json",
        )
        bench_ok = (
            rc_pre == 0
            and rc_post == 0
            and isinstance(bench_pre.get("benchmarks"), list)
            and isinstance(bench_post.get("benchmarks"), list)
        )
        if not bench_ok:
            log(f"[SAMPLE {key}] benchmark failed (pre_rc={rc_pre}, post_rc={rc_post})")
            feedback = format_benchmark_feedback_for_llm(
                rc_pre=rc_pre,
                rc_post=rc_post,
                bench_pre=bench_pre,
                bench_post=bench_post,
                bench_pre_tail=bench_pre_tail,
                bench_post_tail=bench_post_tail,
            )
            feedback = (
                feedback
                + "\n\nFix the module so pytest collects tests and pytest-benchmark runs (imports, test names, "
                "`benchmark` fixture, markers). Next LLM round may edit benchmark tests; prioritize removing/relaxing "
                "non-essential assertions that break collection/execution."
            )
            enforce_test_baseline = False
            if attempt >= PROFILE_CPROFILE_MAX_ATTEMPTS:
                _tm, _tp = parse_test_names(current_code)
                still_missing = missing_profile_entry_names(_tm, _tp)
                return {
                    **row_base,
                    "profile_entry_status": "llm_incomplete",
                    "missing_profile_entries": still_missing,
                    "profile_cprofile_attempts": attempt,
                    "status": "benchmark_missing",
                    "pytest_rc_pre": rc_pre,
                    "pytest_rc_post": rc_post,
                    "bench_pre": bench_pre,
                    "bench_post": bench_post,
                    "bench_log_tail": {"pre": bench_pre_tail, "post": bench_post_tail},
                }
            continue

        locked_test_baseline = current_code
        enforce_test_baseline = True
        log(f"[SAMPLE {key}] run cProfile pre (attempt {attempt})")
        ok_pre_prof, pre_prof, pre_prof_tail = run_cprofile(
            image_ref=image_ref,
            software_key=software_key,
            test_file_name=verify_test.name,
            mount_dir=verify_dir,
            env_kind="pre",
            out_name="cprofile_pre.json",
        )
        log(f"[SAMPLE {key}] run cProfile post (attempt {attempt})")
        ok_post_prof, post_prof, post_prof_tail = run_cprofile(
            image_ref=image_ref,
            software_key=software_key,
            test_file_name=verify_test.name,
            mount_dir=verify_dir,
            env_kind="post",
            out_name="cprofile_post.json",
        )
        if ok_pre_prof and ok_post_prof:
            log(f"[SAMPLE {key}] benchmark + cProfile ok after attempt {attempt}")
            break

        log(f"[SAMPLE {key}] cProfile failed (pre_ok={ok_pre_prof}, post_ok={ok_post_prof})")
        if not ok_pre_prof:
            log(f"[SAMPLE {key}] cProfile pre error: {pre_prof.get('error')!r}")
        if not ok_post_prof:
            log(f"[SAMPLE {key}] cProfile post error: {post_prof.get('error')!r}")
        fb_cp = format_cprofile_feedback_for_llm(
            ok_pre=ok_pre_prof,
            ok_post=ok_post_prof,
            pre_obj=pre_prof,
            post_obj=post_prof,
            pre_tail=pre_prof_tail,
            post_tail=post_prof_tail,
        )
        feedback = (
            fb_cp
            + "\n\nNote: pytest-benchmark succeeded (pre and post). Keep benchmark tests unchanged. "
            "Fix only cProfile/import/profile_entry entry functions."
        )
        if attempt >= PROFILE_CPROFILE_MAX_ATTEMPTS:
            _tm, _tp = parse_test_names(current_code)
            still_missing = missing_profile_entry_names(_tm, _tp)
            log(
                f"[SAMPLE {key}] skip: cProfile still failing after {PROFILE_CPROFILE_MAX_ATTEMPTS} attempts "
                f"(no verify prior summary)"
            )
            return {
                **row_base,
                "profile_entry_status": "incomplete",
                "missing_profile_entries": still_missing,
                "profile_cprofile_attempts": attempt,
                "status": "cprofile_incomplete",
                "bench_pre": bench_pre,
                "bench_post": bench_post,
                "cprofile_pre_ok": ok_pre_prof,
                "cprofile_post_ok": ok_post_prof,
                "cprofile_log_tail": {"pre": pre_prof_tail, "post": post_prof_tail},
            }

    fixed_code = current_code
    _tests_f, _prof_f = parse_test_names(fixed_code)
    still_missing = missing_profile_entry_names(_tests_f, _prof_f)
    if still_missing:
        profile_status = "incomplete"
        log(f"[WARN] {key}: AST still reports missing profile hooks after successful cProfile: {still_missing}")
    else:
        profile_status = "llm_module"

    row_profile = {
        **row_base,
        "profile_entry_status": profile_status,
        "missing_profile_entries": still_missing,
        "profile_cprofile_attempts": attempt,
    }

    buggy_methods = load_buggy_methods(cfg.labels_dir, repo, issue_id)
    bench_cmp = compute_benchmark_delta(bench_pre, bench_post)

    if not passes_regression_gate(bench_cmp):
        best_ratio = max(
            (float(c.get("pre_over_post") or 0.0) for c in bench_cmp.get("comparisons") or [] if isinstance(c, dict)),
            default=0.0,
        )
        log(
            f"[SAMPLE {key}] regression gate FAILED: best pre_over_post={best_ratio:.4g} "
            f"< {REGRESSION_GATE_RATIO} (need pre >= {REGRESSION_GATE_RATIO:.0%} of post)"
        )
        return {
            **row_profile,
            "status": "regression_not_confirmed",
            "bench_compare": bench_cmp,
            "why": f"best pre_over_post={best_ratio:.4g} < {REGRESSION_GATE_RATIO}",
        }

    pre_share = compute_suspect_share(pre_prof, buggy_methods)
    post_share = compute_suspect_share(post_prof, buggy_methods)

    log(f"[SAMPLE {key}] summarize verify prior (LLM with format fallback)")
    prior, prior_source = summarize_verify_prior(
        api_key=cfg.api_key,
        base_url=cfg.base_url,
        model=cfg.model,
        retries=cfg.retries,
        repo=repo,
        issue_id=issue_id,
        intent=intent,
        perf_dir=cfg.perf_dir,
        labels_dir=cfg.labels_dir,
        buggy_methods=buggy_methods,
        test_code=fixed_code,
        pre_bench=bench_pre,
        post_bench=bench_post,
        bench_cmp=bench_cmp,
        pre_prof=pre_prof,
        post_prof=post_prof,
        pre_share=pre_share,
        post_share=post_share,
    )
    if not prior or not is_valid_verify_prior(prior):
        log(f"[SAMPLE {key}] prior summarize failed after fallback")
        return {
            **row_profile,
            "status": "llm_failed",
            "bench_compare": bench_cmp,
            "suspect_share_pre": pre_share,
            "suspect_share_post": post_share,
            "prior_source": prior_source,
        }
    log(f"[SAMPLE {key}] prior ok (source={prior_source})")
    return {
        **row_profile,
        "status": STATUS_SUCCESS,
        "prior": prior,
        "prior_source": prior_source,
        "buggy_methods": buggy_methods,
        "bench_compare": bench_cmp,
        "suspect_share_pre": pre_share,
        "suspect_share_post": post_share,
    }


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Build verify priors and render auditor_verify_system.txt")
    ap.add_argument("--api-key", type=str, default="", help="API key")
    ap.add_argument("--base-url", type=str, default="", help="OpenAI-compatible base URL (default: OPENAI_BASE_URL)")
    ap.add_argument("--model", type=str, default=DEFAULT_MODEL)
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--tests-root", type=Path, default=DEFAULT_TESTS_ROOT)
    ap.add_argument("--verify-tests-root", type=Path, default=DEFAULT_VERIFY_TESTS_ROOT)
    ap.add_argument("--labels-dir", type=Path, default=DEFAULT_LABELS_DIR)
    ap.add_argument("--type-stats-dir", type=Path, default=DEFAULT_TYPE_STATS)
    ap.add_argument("--perf-dir", type=Path, default=DEFAULT_PERF_DIR)
    ap.add_argument("--cache-file", type=Path, default=DEFAULT_CACHE_FILE)
    ap.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE)
    ap.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    ap.add_argument(
        "--software",
        type=str,
        default="",
        help="Optional software filter (e.g. numpy or matplotlib; supports comma-separated list).",
    )
    ap.add_argument("--dry-run", action="store_true")
    return ap.parse_args()


def main() -> None:
    args = parse_args()
    api_key = resolve_api_key(args.api_key)
    base_url = resolve_base_url(args.base_url)
    cfg = RunConfig(
        api_key=api_key,
        base_url=base_url,
        model=args.model,
        retries=max(0, int(args.retries)),
        tests_root=args.tests_root,
        verify_tests_root=args.verify_tests_root,
        labels_dir=args.labels_dir,
        type_stats_dir=args.type_stats_dir,
        perf_dir=args.perf_dir,
        cache_file=args.cache_file,
        template=args.template,
        output=args.output,
        dry_run=bool(args.dry_run),
    )
    if not cfg.tests_root.exists():
        raise FileNotFoundError(f"tests root not found: {cfg.tests_root}")
    if not cfg.template.exists():
        raise FileNotFoundError(f"template not found: {cfg.template}")
    if not cfg.perf_dir.exists():
        raise FileNotFoundError(f"perf dir not found: {cfg.perf_dir}")
    rows = load_cache_rows(cfg.cache_file)

    downgraded = 0
    restored = 0
    rewrite_needed = False
    for r in rows:
        if not isinstance(r, dict):
            continue
        bc = r.get("bench_compare")
        if not isinstance(bc, dict):
            continue
        ck = r.get("cache_key", "?")
        st = r.get("status")
        gate_ok = passes_regression_gate(bc)
        best = max(
            (float(c.get("pre_over_post") or 0.0) for c in bc.get("comparisons") or [] if isinstance(c, dict)),
            default=0.0,
        )
        if st == STATUS_SUCCESS and not gate_ok:
            log(
                f"[GATE] downgrading cached {ck}: best pre_over_post={best:.4g} "
                f"< {REGRESSION_GATE_RATIO}; status success -> {STATUS_SKIPPED}"
            )
            r["status"] = STATUS_SKIPPED
            r["original_failure"] = "regression_not_confirmed"
            r["why"] = f"retroactive gate: best pre_over_post={best:.4g} < {REGRESSION_GATE_RATIO}"
            downgraded += 1
            rewrite_needed = True
        elif (
            st == STATUS_SKIPPED
            and r.get("original_failure") == "regression_not_confirmed"
            and gate_ok
            and r.get("prior")
        ):
            log(
                f"[GATE] restoring cached {ck}: best pre_over_post={best:.4g} "
                f">= {REGRESSION_GATE_RATIO}; status {STATUS_SKIPPED} -> success"
            )
            r["status"] = STATUS_SUCCESS
            r.pop("original_failure", None)
            r.pop("why", None)
            restored += 1
            rewrite_needed = True
    if rewrite_needed:
        _rewrite_cache_file(cfg.cache_file, rows)
        parts = []
        if downgraded:
            parts.append(f"{downgraded} downgraded to {STATUS_SKIPPED}")
        if restored:
            parts.append(f"{restored} restored to success")
        log(f"[GATE] rewritten cache: {', '.join(parts)}")

    done = {str(r.get("cache_key")) for r in rows if isinstance(r, dict) and r.get("cache_key")}

    samples = list_test_samples(cfg.tests_root)
    software_raw = (args.software or "").strip()
    if software_raw:
        wanted = {_canonical_sw(x.strip()) for x in software_raw.split(",") if x.strip()}
        samples = [(r, i, p) for (r, i, p) in samples if _canonical_sw(r) in wanted]
        log(f"[INIT] software filter active: {sorted(wanted)!r}")
    log(f"[INIT] discovered samples: {len(samples)}")
    log(f"[INIT] cache rows loaded: {len(rows)}, done keys: {len(done)}")
    intent_lookup = load_intent_labels(cfg.type_stats_dir)
    log(f"[INIT] intent labels loaded: {len(intent_lookup)}")
    if not cfg.dry_run and not cfg.api_key:
        raise RuntimeError("Set OPENAI_API_KEY or pass --api-key.")
    if not cfg.dry_run and not cfg.base_url:
        raise RuntimeError("Set OPENAI_BASE_URL or pass --base-url.")

    total = len(samples)
    processed = 0
    skipped_by_cache = 0
    for idx, (repo, issue_id, test_path) in enumerate(samples, start=1):
        key = make_cache_key(repo, issue_id)
        log(f"==================== [SAMPLE {idx}/{total}] {key} ====================")
        if key in done:
            skipped_by_cache += 1
            log(f"[SAMPLE {key}] skip: cache already exists")
            continue
        if cfg.dry_run:
            row = {
                "cache_key": key,
                "repo": repo,
                "issue_id": issue_id,
                "intent": intent_lookup.get((_canonical_sw(repo), issue_id), "other"),
                "status": "dry_run_skip",
            }
            log(f"[SAMPLE {key}] dry-run only")
            append_jsonl(cfg.cache_file, row)
            rows.append(row)
            done.add(key)
            log(f"[CACHE] appended row for {key} -> {cfg.cache_file}")
        else:
            row = run_one_sample(
                cfg=cfg,
                repo=repo,
                issue_id=issue_id,
                source_test_path=test_path,
                intent_lookup=intent_lookup,
            )
            st = row.get("status")
            if st == STATUS_SUCCESS:
                append_jsonl(cfg.cache_file, row)
                rows.append(row)
                done.add(key)
                log(f"[CACHE] appended row for {key} -> {cfg.cache_file}")
            elif st in _PERMANENT_FAILURE_STATUSES:
                skip_row = {
                    "cache_key": key,
                    "repo": repo,
                    "issue_id": issue_id,
                    "intent": row.get("intent", ""),
                    "status": STATUS_SKIPPED,
                    "original_failure": st,
                    "why": row.get("why", st),
                }
                append_jsonl(cfg.cache_file, skip_row)
                rows.append(skip_row)
                done.add(key)
                log(
                    f"[CACHE] appended {STATUS_SKIPPED} row for {key} "
                    f"(original_failure={st}) -> {cfg.cache_file}"
                )
            else:
                log(f"[SAMPLE {key}] transient failure (status={st}); not caching — will retry next run")
        processed += 1
        log(f"==================== [END {key}] status={row.get('status')} ====================")

    log(
        f"[FINAL] loop done: processed_new={processed}, "
        f"cache_skipped={skipped_by_cache}, total={total}"
    )
    log("[FINAL] done building/refreshing cache only (no template render in this script)")


if __name__ == "__main__":
    main()
