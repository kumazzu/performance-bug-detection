                      
                       

import os
import re
import sys
import shlex
import subprocess
from pathlib import Path
from typing import Optional, List

OUT_ROOT = Path(__file__).resolve().parent
BASE_REPO = "perfbug/base"
BASE_TAG = "ubuntu22.04"
BASE_REF = f"{BASE_REPO}:{BASE_TAG}"

def print_cmd(cmd: List[str]) -> None:
    print("\n$ " + " ".join(shlex.quote(c) for c in cmd), flush=True)

def run_stream(cmd: List[str], cwd: Optional[Path] = None) -> int:
    print_cmd(cmd)
    proc = subprocess.Popen(cmd, cwd=str(cwd) if cwd else None)
    return proc.wait()

def run_capture(cmd: List[str], cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
    print_cmd(cmd)
    return subprocess.run(
        cmd, cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )

def image_exists(ref: str) -> bool:
    cp = run_capture(["docker", "image", "inspect", ref])
    return cp.returncode == 0

def ensure_base_image(issue_dir: Path) -> None:
    if image_exists(BASE_REF):
        print(f"[SKIP] Base image already exists: {BASE_REF}")
        return
    base_dir = issue_dir / "base"
    df = base_dir / "Dockerfile"
    if not df.exists():
        raise FileNotFoundError(f"Base Dockerfile not found: {df}")
    print(f"[BUILD] Base image: {BASE_REF}")
    code = run_stream([
        "docker", "build", "--progress=plain",
        "-t", BASE_REF, "-f", str(df), str(base_dir)
    ])
    if code != 0:
        raise RuntimeError(f"Build base image failed (exit {code}): {BASE_REF}")

def parse_env_tag(issue_dir: Path) -> str:
\
\
\
       
    inst_df = issue_dir / "instance" / "Dockerfile"
    if not inst_df.exists():
        return "sklearnpy38"
    text = inst_df.read_text(encoding="utf-8", errors="ignore")
    m = re.search(r"^FROM\s+perfbug/sklearn-env:([^\s]+)", text, flags=re.MULTILINE)
    if m:
        return m.group(1).strip()
    return "sklearnpy38"

def py_tag_from_env_tag(env_tag: str) -> str:
\
\
       
    m = re.match(r"sklearnpy(\d+)", env_tag)
    if m:
        return "py" + m.group(1)
    return "py38"

def ensure_env_image(issue_dir: Path, env_tag: str) -> None:
\
\
\
       
    env_ref = f"perfbug/sklearn-env:{env_tag}"
    if image_exists(env_ref):
        print(f"[SKIP] Env image already exists: {env_ref}")
        return
    env_df = issue_dir / "env" / "Dockerfile"
    if not env_df.exists():
        raise FileNotFoundError(f"Env Dockerfile not found: {env_df}")
    print(f"[BUILD] Env image: {env_ref}")
    code = run_stream([
        "docker", "build", "--no-cache", "--progress=plain",
        "-t", env_ref, "-f", str(env_df), str(issue_dir)
    ])
    if code != 0:
        raise RuntimeError(f"Build env image failed (exit {code}): {env_ref}")

def build_instance_if_needed(issue_dir: Path, issue_id: int) -> None:
    env_tag = parse_env_tag(issue_dir)
    py_tag = py_tag_from_env_tag(env_tag)
    repo = f"perfbug/sklearn-{issue_id}-src"
    ref = f"{repo}:{py_tag}"

    if image_exists(ref):
        print(f"[SKIP] Instance image already exists: {ref}")
        return

                
    ensure_env_image(issue_dir, env_tag)

    inst_dir = issue_dir / "instance"
    df = inst_dir / "Dockerfile"
    if not df.exists():
        raise FileNotFoundError(f"Instance Dockerfile not found: {df}")

    print(f"[BUILD] Instance image: {ref}")
    code = run_stream([
        "docker", "build", "--no-cache", "--progress=plain",
        "-t", ref, "-f", str(df), str(issue_dir)
    ])
    if code != 0:
        raise RuntimeError(f"Build instance image failed (exit {code}): {ref}")

def main() -> None:
    if not OUT_ROOT.exists():
        print(f"Root not found: {OUT_ROOT}", file=sys.stderr)
        sys.exit(1)

                                          
    issue_dirs = sorted([
        p for p in OUT_ROOT.iterdir()
        if p.is_dir() and re.fullmatch(r"sklearn-issue-\d+", p.name)
    ])
    if not issue_dirs:
        print(f"No issue directories under: {OUT_ROOT}")
        return

    if not image_exists(BASE_REF):
        built = False
        for d in issue_dirs:
            try:
                ensure_base_image(d)
                built = True
                break
            except FileNotFoundError:
                continue
        if not built:
            raise FileNotFoundError(
                "Cannot find any base/Dockerfile to build base image."
            )

    for d in issue_dirs:
        try:
            m = re.fullmatch(r"sklearn-issue-(\d+)", d.name)
            if not m:
                print(f"[WARN] Skip folder with unexpected name: {d.name}")
                continue
            issue_id = int(m.group(1))
            build_instance_if_needed(d, issue_id)
        except Exception as e:
            print(f"[ERROR] {d.name}: {e}")

    print("\nDone.")

if __name__ == "__main__":
    main()
