#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Build verify_ranker_setwise_system.txt from verify_ranker_setwise_system.base.txt by inserting
file → class → method prior blocks plus tester/test-idea lines from:
  - ../.file_level_llm_cache.json
  - ../.class_level_llm_cache.json
  - ../.llm_rootcause_cache.json (method-level one-liners: prefer overlap issue ids,
    then same-repo cache entries, then cross-repo same-pattern examples)
  - ../tester/.tester_intents_cache.jsonl (LLM summaries: buggy feature + test ideas), keyed by overlap (repo, issue id) within each pattern block

Run from prompt-construction/verify-ranker or the repository root.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, DefaultDict, Dict, List, Optional, Set, Tuple

_FILE_LEVEL = Path(__file__).resolve().parent.parent / "file-level"
if str(_FILE_LEVEL) not in sys.path:
    sys.path.insert(0, str(_FILE_LEVEL))

from build_file_auditor_step1_system import (  # type: ignore
    _cache_key,
    _norm,
    _norm_label,
    fuzzy_match_pattern,
    load_json,
    load_overlap_samples,
)


DEFAULT_PROMPT_DIR = Path(__file__).resolve().parent
DEFAULT_OVERLAP_DIR = (
    Path(__file__).resolve().parent.parent / "method-level" / "fse_taxonomy_iter03_overlap_samples"
)
DEFAULT_TEMPLATE = DEFAULT_PROMPT_DIR / "verify_ranker_setwise_system.base.txt"
DEFAULT_OUT = DEFAULT_PROMPT_DIR / "verify_ranker_setwise_system.txt"
PROMPT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TESTER_CACHE = PROMPT_ROOT / "tester" / ".tester_intents_cache.jsonl"


def _load_str_dict(path: Path) -> Dict[str, str]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}
    except Exception:
        return {}


def _overlap_repo_to_cache_repo(repo: str) -> str:
    r = (repo or "").strip().lower()
    if r in ("sklearn", "scikit_learn", "scikit learn"):
        return "scikit-learn"
    return r


def _collect_overlap_pairs(samples: List[Dict[str, Any]], only_repo: Optional[str]) -> List[Tuple[str, str, int]]:
    """List of (cache_repo, norm_bug_pattern, issue_id)."""
    out: List[Tuple[str, str, int]] = []
    for s in samples:
        repo = (s.get("repo name") or "").strip()
        bp = (s.get("bug patterns") or "").strip()
        iid = s.get("issue id")
        if not repo or not bp or iid is None:
            continue
        try:
            iid_int = int(iid)
        except Exception:
            continue
        cache_repo = _overlap_repo_to_cache_repo(repo)
        if only_repo:
            want = _overlap_repo_to_cache_repo(only_repo)
            if _norm(want) != _norm(cache_repo):
                continue
        nbp = _norm_label(bp)
        out.append((cache_repo, nbp, iid_int))
    return out


def _overlap_ids_by_repo(samples: List[Dict[str, Any]]) -> Dict[str, Set[int]]:
    m: DefaultDict[str, Set[int]] = defaultdict(set)
    for s in samples:
        repo = _overlap_repo_to_cache_repo((s.get("repo name") or "").strip())
        iid = s.get("issue id")
        if not repo or iid is None:
            continue
        try:
            m[repo].add(int(iid))
        except Exception:
            continue
    return dict(m)


def _parse_rootcause_key(key: str) -> Optional[Tuple[str, int, str]]:
    """
    Expect norm key: software||issue_id||title||commit||bug_pattern
    If title/commit contain '||', take last segment as bug_pattern, second as issue_id.
    """
    parts = key.split("||")
    if len(parts) < 3:
        return None
    software = parts[0].strip()
    try:
        issue_id = int(parts[1].strip())
    except Exception:
        return None
    bug_pattern = parts[-1].strip()
    return software, issue_id, bug_pattern


def _norm_keys_in_caches(file_cache: Dict[str, str], class_cache: Dict[str, str]) -> List[str]:
    seen = set(file_cache.keys()) | set(class_cache.keys())
    out: List[str] = []
    for k in sorted(seen):
        if "||" not in k:
            continue
        out.append(k)
    return out


def _bug_pattern_matches(nbp: str, ebp_raw: str) -> bool:
    enb = _norm_label(ebp_raw)
    if enb == nbp:
        return True
    if fuzzy_match_pattern(nbp, [enb], threshold=0.85) is not None:
        return True
    if fuzzy_match_pattern(enb, [nbp], threshold=0.85) is not None:
        return True
    return False


def _gather_method_exemplars(
    *,
    cache_repo: str,
    nbp: str,
    overlap_ids: Set[int],
    rootcause_cache: Dict[str, str],
    max_n: int,
    max_cross_repo: int,
) -> List[str]:
    """
    Return markdown bullet lines only (no meta prose). Empty if no match.
    Tiers: (1) same repo + issue in overlap_ids, (2) same repo any issue, (3) other repos same pattern.
    """
    rows: List[Tuple[str, int, str, str]] = []
    for rk, rv in rootcause_cache.items():
        parsed = _parse_rootcause_key(rk)
        if not parsed:
            continue
        sw, iid, ebp = parsed
        if not _bug_pattern_matches(nbp, ebp):
            continue
        rows.append((sw, iid, ebp, _one_line(rv)))

    def norm_repo(r: str) -> str:
        return _overlap_repo_to_cache_repo(r)

    cr = norm_repo(cache_repo)
    tier1: List[str] = []
    for sw, iid, _ebp, text in rows:
        if norm_repo(sw) != cr or not text:
            continue
        if iid not in overlap_ids:
            continue
        line = f"- {text}"
        if line not in tier1:
            tier1.append(line)
        if len(tier1) >= max_n:
            break
    if tier1:
        return tier1

    tier2: List[str] = []
    for sw, iid, _ebp, text in rows:
        if norm_repo(sw) != cr or not text:
            continue
        line = f"- {text}"
        if line not in tier2:
            tier2.append(line)
        if len(tier2) >= max_n:
            break
    if tier2:
        return tier2

    tier3: List[str] = []
    for sw, iid, _ebp, text in rows:
        if norm_repo(sw) == cr or not text:
            continue
        osw = norm_repo(sw)
        line = f"- (`{osw}`) {text}"
        if line not in tier3:
            tier3.append(line)
        if len(tier3) >= max_cross_repo:
            break
    if tier3:
        return tier3

    return []


def _lookup_cache_sentence(
    cache: Dict[str, str],
    cache_repo: str,
    nbp: str,
    norm_label_pool: List[str],
) -> Optional[str]:
    ck = _cache_key(cache_repo, nbp)
    if ck in cache:
        return cache[ck]
    alt = fuzzy_match_pattern(nbp, norm_label_pool, threshold=0.55)
    if alt:
        ck2 = _cache_key(cache_repo, alt)
        if ck2 in cache:
            return cache[ck2]
    return None


def build_prior_markdown(
    *,
    overlap_dir: Path,
    file_cache: Dict[str, str],
    class_cache: Dict[str, str],
    rootcause_cache: Dict[str, str],
    tester_by_repo_issue: Dict[Tuple[str, int], Tuple[str, str]],
    only_repo: Optional[str],
    max_exemplars_per_repo_pattern: int,
    max_cross_repo_exemplars: int,
) -> str:
    samples = load_overlap_samples(overlap_dir)
    overlap_ids = _overlap_ids_by_repo(samples)
    triples = _collect_overlap_pairs(samples, only_repo)
    rp_to_issues: DefaultDict[Tuple[str, str], Set[int]] = defaultdict(set)
    for cache_repo, nbp, iid in triples:
        rp_to_issues[(cache_repo, nbp)].add(iid)

    norm_pool = list({k.split("||", 1)[-1] for k in _norm_keys_in_caches(file_cache, class_cache)})

    seen_rp: Set[Tuple[str, str]] = set()
    ordered_rp: List[Tuple[str, str]] = []
    for cache_repo, nbp, _ in triples:
        key = (cache_repo, nbp)
        if key in seen_rp:
            continue
        seen_rp.add(key)
        ordered_rp.append(key)

    sections: List[str] = []
    for cache_repo, nbp in ordered_rp:
        file_sent = _lookup_cache_sentence(file_cache, cache_repo, nbp, norm_pool)
        class_sent = _lookup_cache_sentence(class_cache, cache_repo, nbp, norm_pool)
        ids_for_repo = overlap_ids.get(cache_repo, set())
        exemplar_lines = _gather_method_exemplars(
            cache_repo=cache_repo,
            nbp=nbp,
            overlap_ids=ids_for_repo,
            rootcause_cache=rootcause_cache,
            max_n=max_exemplars_per_repo_pattern,
            max_cross_repo=max_cross_repo_exemplars,
        )
        tester_lines: List[str] = []
        for iid in sorted(rp_to_issues.get((cache_repo, nbp), set())):
            ent = tester_by_repo_issue.get((cache_repo, iid))
            if not ent:
                continue
            intent, summ = ent
            if intent:
                tester_lines.append(f"- Issue #{iid} [`{intent}`]: {summ}")
            else:
                tester_lines.append(f"- Issue #{iid}: {summ}")

        if not file_sent and not class_sent and not exemplar_lines and not tester_lines:
            continue

        title_bp = nbp or "(unknown pattern)"
        sec_lines = [f"## Pattern: {title_bp}", f"### Repository: `{cache_repo}`", ""]
        if file_sent:
            sec_lines.append("#### File-level prior")
            sec_lines.append(file_sent.strip())
            sec_lines.append("")
        if class_sent:
            sec_lines.append("#### Class-level prior")
            sec_lines.append(class_sent.strip())
            sec_lines.append("")

        if exemplar_lines:
            sec_lines.append("#### Method-level exemplars (root-cause one-liners)")
            sec_lines.extend(exemplar_lines)
            sec_lines.append("")

        if tester_lines:
            sec_lines.append("#### Tester intent & test ideas (LLM cache)")
            sec_lines.extend(tester_lines)
            sec_lines.append("")

        sections.append("\n".join(sec_lines).rstrip())

    if not sections:
        return (
            "(No prior blocks could be built from overlap samples and caches. "
            "Run file/class cache builders, ensure overlap JSON exists, and "
            "optionally populate ../tester/.tester_intents_cache.jsonl for test-plan lines.)"
        )
    return "\n\n---\n\n".join(sections)


def _one_line(s: str) -> str:
    s = (s or "").replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _load_tester_intents_jsonl(path: Path) -> Dict[Tuple[str, int], Tuple[str, str]]:
    """
    Map (cache_repo, issue_id) -> (intent, one_line summary).
    Lines are JSON objects with repo, issue_id, intent, summary (from LLM).
    """
    out: Dict[Tuple[str, int], Tuple[str, str]] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        repo = obj.get("repo")
        iid = obj.get("issue_id")
        if repo is None or iid is None:
            continue
        try:
            iid_i = int(iid)
        except Exception:
            continue
        cache_repo = _overlap_repo_to_cache_repo(str(repo).strip())
        intent = str(obj.get("intent") or "").strip()
        summary = _one_line(str(obj.get("summary") or ""))
        out[(cache_repo, iid_i)] = (intent, summary)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="Build verify_ranker_setwise_system.txt with priors.")
    ap.add_argument("--prompt-dir", type=Path, default=DEFAULT_PROMPT_DIR)
    ap.add_argument("--overlap-dir", type=Path, default=DEFAULT_OVERLAP_DIR)
    ap.add_argument(
        "--template",
        type=Path,
        default=None,
        help="Defaults to <prompt-dir>/verify_ranker_setwise_system.base.txt",
    )
    ap.add_argument(
        "--tester-cache",
        type=Path,
        default=None,
        help="JSONL from tester (.tester_intents_cache.jsonl); defaults to <prompt-root>/tester/.tester_intents_cache.jsonl",
    )
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--only-repo", type=str, default="", help="Only include priors for this repo (e.g. pandas)")
    ap.add_argument(
        "--max-exemplars",
        type=int,
        default=5,
        help="Max root-cause exemplars per (repo, pattern) block (tiers 1–2)",
    )
    ap.add_argument(
        "--max-cross-repo-exemplars",
        type=int,
        default=3,
        help="When this repo has no cache hits, max exemplars from other repos (same pattern)",
    )
    args = ap.parse_args()

    prompt_dir = args.prompt_dir.resolve()
    overlap_dir = args.overlap_dir.resolve()
    template = (args.template or (prompt_dir / DEFAULT_TEMPLATE.name)).resolve()
    out_path = args.out.resolve()

    if not template.is_file():
        print(
            f"[ERROR] Setwise template not found: {template}\n"
            "Expected verify_ranker_setwise_system.base.txt next to this script (or pass --template PATH).",
            file=sys.stderr,
        )
        sys.exit(1)

    tester_cache_path = (args.tester_cache or DEFAULT_TESTER_CACHE).resolve()
    if not tester_cache_path.is_file():
        print(
            f"[WARN] Tester intents cache not found (no test-idea lines): {tester_cache_path}",
            file=sys.stderr,
        )
    tester_by_repo_issue = _load_tester_intents_jsonl(tester_cache_path)

    file_cache = _load_str_dict(PROMPT_ROOT / ".file_level_llm_cache.json")
    class_cache = _load_str_dict(PROMPT_ROOT / ".class_level_llm_cache.json")
    rootcause_cache = _load_str_dict(PROMPT_ROOT / ".llm_rootcause_cache.json")

    only_repo = (args.only_repo or "").strip() or None
    prior_md = build_prior_markdown(
        overlap_dir=overlap_dir,
        file_cache=file_cache,
        class_cache=class_cache,
        rootcause_cache=rootcause_cache,
        tester_by_repo_issue=tester_by_repo_issue,
        only_repo=only_repo,
        max_exemplars_per_repo_pattern=int(args.max_exemplars),
        max_cross_repo_exemplars=int(args.max_cross_repo_exemplars),
    )

    text = template.read_text(encoding="utf-8")
    if "{{FILE_CLASS_METHOD_PRIOR}}" not in text:
        print("[ERROR] Template missing {{FILE_CLASS_METHOD_PRIOR}}", file=sys.stderr)
        sys.exit(1)
    filled = text.replace("{{FILE_CLASS_METHOD_PRIOR}}", prior_md.strip())
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(filled, encoding="utf-8")
    print(f"[OK] Wrote {out_path} ({len(filled)} chars)")


if __name__ == "__main__":
    main()
