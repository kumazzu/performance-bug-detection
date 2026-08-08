import json
import os
import stat
import subprocess
import re
from pathlib import Path
from datetime import datetime, timezone

_SCRIPT_DIR = Path(__file__).resolve().parent
JSON_PATH = (_SCRIPT_DIR / "../../../dataset/knowledge-preparation/xarray.json").resolve()
OUT_ROOT = _SCRIPT_DIR

DEFAULT_PY_VER = "3.8"
REPO_URL       = "https://github.com/pydata/xarray.git"

BASE_DOCKERFILE_TEMPLATE = """FROM ubuntu:22.04
ENV DEBIAN_FRONTEND=noninteractive TZ=Etc/UTC
RUN apt-get update && apt-get install -y --no-install-recommends \\
    bash ca-certificates curl wget git git-lfs \\
    build-essential gcc g++ make pkg-config \\
    tzdata locales sudo tini \\
 && rm -rf /var/lib/apt/lists/*
RUN locale-gen en_US.UTF-8
ENV LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8
ARG CONDA_PREFIX=/opt/miniconda
ARG MINICONDA_SH=Miniconda3-latest-Linux-x86_64.sh
RUN curl -fsSL https://repo.anaconda.com/miniconda/${MINICONDA_SH} -o /tmp/${MINICONDA_SH} \\
 && bash /tmp/${MINICONDA_SH} -b -p ${CONDA_PREFIX} \\
 && rm -f /tmp/${MINICONDA_SH}
ENV PATH="${CONDA_PREFIX}/bin:${PATH}"
RUN conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/main && \\
    conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/r  && \\
    conda config --system --add channels defaults && \\
    conda config --system --set channel_priority strict && \\
    conda update -y conda && conda clean -afy
RUN printf '%s\\n' \\
 'eval "$('"${CONDA_PREFIX}"'/bin/conda shell.bash hook)"' \\
 'conda activate base' \\
 > /etc/profile.d/conda-hook.sh
RUN printf '\\n' >> /etc/bash.bashrc \\
 && printf 'eval "$(%s/bin/conda shell.bash hook)"\\n' "${CONDA_PREFIX}" >> /etc/bash.bashrc \\
 && printf 'conda activate base\\n' >> /etc/bash.bashrc
ENV BASH_ENV=/etc/profile.d/conda-hook.sh
WORKDIR /
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
"""

ENV_DOCKERFILE_TEMPLATE = """FROM perfbug/base:ubuntu22.04

RUN apt-get update && apt-get install -y --no-install-recommends \\
    libhdf5-dev \\
    libnetcdf-dev \\
    libgmp-dev \\
    libmpfr-dev \\
    libmpc-dev \\
    graphviz \\
 && rm -rf /var/lib/apt/lists/*

SHELL ["/bin/bash", "-lc"]
ENV CONDA_HOME=/opt/miniconda
ENV PATH="${CONDA_HOME}/bin:${PATH}"
ARG PYTHON_VER=3.8
ARG ENV_NAME_PRE=xarray-pre
ARG ENV_NAME_POST=xarray-post
COPY env/setup_envs.sh /opt/tools/setup_envs.sh
RUN chmod +x /opt/tools/setup_envs.sh && \\
    /opt/tools/setup_envs.sh

RUN git clone https://github.com/pydata/xarray.git /xarray-pre && \\
    git clone https://github.com/pydata/xarray.git /xarray-post

WORKDIR /
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
"""

SETUP_ENVS_SH = """#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
PYTHON_VER="${PYTHON_VER:-3.8}"
ENV_NAME_PRE="${ENV_NAME_PRE:-xarray-pre}"
ENV_NAME_POST="${ENV_NAME_POST:-xarray-post}"

if [ ! -x "${CONDA_HOME}/bin/conda" ]; then
  for CAND in /opt/miniconda /opt/miniconda3 /opt/conda; do
    if [ -x "${CAND}/bin/conda" ]; then
      CONDA_HOME="$CAND"
      break
    fi
  done
fi
if [ ! -x "${CONDA_HOME}/bin/conda" ]; then
  echo "conda not found under /opt/conda or /opt/miniconda*"; exit 127
fi

export PATH="${CONDA_HOME}/bin:$PATH"
source "${CONDA_HOME}/etc/profile.d/conda.sh"

for ENV_NAME in "${ENV_NAME_PRE}" "${ENV_NAME_POST}"; do
  if ! "${CONDA_HOME}/bin/conda" env list | awk '{print $1}' | grep -q "^${ENV_NAME}$"; then
    "${CONDA_HOME}/bin/conda" create -y -n "${ENV_NAME}" "python=${PYTHON_VER}"
  fi
  conda activate "${ENV_NAME}"

  python -m pip install -U pip "setuptools<70" wheel

  python -m pip install -U "numpy<2" pandas packaging

  python -m pip install -U "dask[array]>=2022.1.0,<2024.0.0" "distributed>=2022.1.0,<2024.0.0" bottleneck numpy-groupies flox

  python -m pip install -U netCDF4 h5netcdf h5py zarr cftime fsspec pooch

  python -m pip install -U pytest pytest-benchmark pytest-memray memray pytest-xdist

  python -m pip install -U ipython jupyter matplotlib memory-profiler

  conda deactivate
done

echo "===> Conda envs [${ENV_NAME_PRE}] & [${ENV_NAME_POST}] prepared (python=${PYTHON_VER})"
"""

INSTANCE_DOCKERFILE_TEMPLATE = """FROM perfbug/xarray-env:{env_tag}
SHELL ["/bin/bash", "-lc"]
ENV CONDA_HOME=/opt/miniconda
ENV PATH="${CONDA_HOME}/bin:${PATH}"

COPY scripts/build_sources_pre.sh  /opt/tools/build_sources_pre.sh
COPY scripts/build_sources_post.sh /opt/tools/build_sources_post.sh
RUN chmod +x /opt/tools/build_sources_pre.sh /opt/tools/build_sources_post.sh

RUN /opt/tools/build_sources_pre.sh
RUN /opt/tools/build_sources_post.sh

COPY instance/activate_pre.sh  /usr/local/bin/activate_pre.sh
COPY instance/activate_post.sh /usr/local/bin/activate_post.sh
RUN chmod +x /usr/local/bin/activate_pre.sh
RUN chmod +x /usr/local/bin/activate_post.sh

WORKDIR /xarray-pre
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
"""

BUILD_SOURCES_PRE = """#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_PRE:-xarray-pre}"
SRC_DIR="${SRC_DIR_PRE:-/xarray-pre}"
REPO_URL="https://github.com/pydata/xarray.git"
BUG_COMMIT_HASH="v0.18.0"  # 占位，后面会被脚本替换成 JSON 里的实际 hash/tag

export PATH="${CONDA_HOME}/bin:$PATH"
source "${CONDA_HOME}/etc/profile.d/conda.sh"
conda activate "${ENV_NAME}"

mkdir -p "$(dirname "$SRC_DIR")"
if [ ! -d "$SRC_DIR/.git" ]; then
  git clone --no-checkout "$REPO_URL" "$SRC_DIR"
fi

cd "$SRC_DIR"
git fetch --tags origin
git checkout --detach "${BUG_COMMIT_HASH}"
git submodule update --init --recursive || true

python -m pip install -U pip "setuptools<70" wheel

if ! python -m pip install . --no-build-isolation; then
  echo "[xarray-pre] First build attempt failed, retrying with isolated PEP 517 build ..."
  python -m pip install .
fi

cd /
python - <<'PY'
import sys
import traceback
import subprocess

if sys.version_info[:2] == (3, 9):
    target = ["pandas==1.3.5", "numpy==1.21.4", "flox>=0.4,<0.7"]
    print("[PRE] Python 3.9 detected, pinning:", " ".join(target))
    subprocess.check_call([sys.executable, "-m", "pip", "install", *target])

try:
    import xarray as xr
    import numpy as np
    import pandas as pd

    print("xarray version:", getattr(xr, "__version__", "UNKNOWN"))
    print("numpy version:", np.__version__)
    print("pandas version:", pd.__version__)

    x = np.arange(10)
    y = np.arange(10)

    arr = xr.DataArray(
        np.random.rand(10, 10),
        coords={"x": x, "y": y},
        dims=("x", "y"),
    )
    ds = xr.Dataset({"foo": arr})

    out = ds.mean(dim="x")
    print("sanity ds.mean(dim='x') shape:", out["foo"].shape)

    gb = ds.groupby("x")          # 注意：按 coordinate 分组
    gb_mean = gb.mean(dim="y")    # 显式说明沿哪个维度约简

    print("sanity groupby mean dims:", gb_mean["foo"].dims)
    print("sanity groupby mean shape:", gb_mean["foo"].shape)

except Exception as e:
    print("PRE sanity FAILED (fatal):", e)
    traceback.print_exc()
    sys.exit(1)
PY

echo "===> xarray PRE sources installed (commit: ${BUG_COMMIT_HASH})"
"""

BUILD_SOURCES_POST = """#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_POST:-xarray-post}"
SRC_DIR="${SRC_DIR_POST:-/xarray-post}"
REPO_URL="https://github.com/pydata/xarray.git"
POST_COMMIT_HASH="v2022.11.0"  # 占位，后面会被脚本替换成 JSON 里的实际 hash/tag

export PATH="${CONDA_HOME}/bin:$PATH"
source "${CONDA_HOME}/etc/profile.d/conda.sh"
conda activate "${ENV_NAME}"

mkdir -p "$(dirname "$SRC_DIR")"
if [ ! -d "$SRC_DIR/.git" ]; then
  git clone --no-checkout "$REPO_URL" "$SRC_DIR"
fi

cd "$SRC_DIR"
git fetch --tags origin
git checkout --detach "$POST_COMMIT_HASH"
git submodule update --init --recursive || true

python -m pip install -U pip "setuptools<70" wheel

if ! python -m pip install . --no-build-isolation; then
  echo "[xarray-post] First build attempt failed, retrying with isolated PEP 517 build ..."
  python -m pip install .
fi

cd /
python - <<'PY'
import sys
import traceback
import subprocess

if sys.version_info[:2] == (3, 9):
    target = ["pandas==1.3.5", "numpy==1.21.4", "flox>=0.4,<0.7"]
    print("[POST] Python 3.9 detected, pinning:", " ".join(target))
    subprocess.check_call([sys.executable, "-m", "pip", "install", *target])

try:
    import xarray as xr
    import numpy as np
    import pandas as pd

    print("xarray version:", getattr(xr, "__version__", "UNKNOWN"))
    print("numpy version:", np.__version__)
    print("pandas version:", pd.__version__)

    x = np.arange(10)
    y = np.arange(10)

    arr = xr.DataArray(
        np.random.rand(10, 10),
        coords={"x": x, "y": y},
        dims=("x", "y"),
    )
    ds = xr.Dataset({"foo": arr})

    out = ds.mean(dim="x")
    print("sanity ds.mean(dim='x') shape:", out["foo"].shape)

    gb = ds.groupby("x")          # 注意：按 coordinate 分组
    gb_mean = gb.mean(dim="y")    # 显式说明沿哪个维度约简

    print("sanity groupby mean dims:", gb_mean["foo"].dims)
    print("sanity groupby mean shape:", gb_mean["foo"].shape)

except Exception as e:
    print("POST sanity FAILED (fatal):", e)
    traceback.print_exc()
    sys.exit(1)
PY

echo "===> xarray POST sources installed (commit: ${POST_COMMIT_HASH})"
"""

ACTIVATE_PRE = """#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate xarray-pre
python -c "import xarray, sys; print('xarray(pre)=', getattr(xarray, '__version__', 'UNKNOWN'), 'python=', sys.version.split()[0])"
"""

ACTIVATE_POST = """#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate xarray-post
python -c "import xarray, sys; print('xarray(post)=', getattr(xarray, '__version__', 'UNKNOWN'), 'python=', sys.version.split()[0])"
"""

def parse_commit_date_iso(s: str) -> datetime:
    s = (s or "").strip()
    if not s:
        return datetime.now(timezone.utc)
    try:
        if s.endswith("Z"):
            return datetime.fromisoformat(s.replace("Z", "+00:00"))
        return datetime.fromisoformat(s)
    except Exception:
        return datetime.now(timezone.utc)

def select_python_by_commit_date(dt: datetime) -> str:
\
\
\
\
\
\
\

    t1 = datetime(2018, 1, 1, tzinfo=timezone.utc)
    t2 = datetime(2020, 1, 1, tzinfo=timezone.utc)
    t3 = datetime(2022, 1, 1, tzinfo=timezone.utc)
    t4 = datetime(2024, 1, 1, tzinfo=timezone.utc)
    if dt < t1:
        return "3.8"
    elif dt < t2:
        return "3.8"
    elif dt < t3:
        return "3.9"
    elif dt < t4:
        return "3.10"
    else:
        return "3.11"

def _detect_issue_id(entry):
    for k in ("issue id", "issue_id", "id", "number", "issueNumber"):
        if k in entry:
            try:
                return int(entry[k])
            except Exception:
                try:
                    return int(str(entry[k]).split("-")[-1])
                except Exception:
                    pass
    return None

def _clean_hash(v: str) -> str:
    if v is None:
        return ""
    s = str(v).strip()
    if s.endswith("}"):
        s = s[:-1]
    return s

def _get_pre_commit(entry):
    for k in ("bug hash", "bug_commit", "pre_commit", "bug_hash", "pre_hash"):
        v = entry.get(k)
        if v:
            return _clean_hash(v)
    iid = _detect_issue_id(entry)
    raise ValueError(f"Missing pre-commit hash for issue {iid if iid is not None else 'UNKNOWN'}")

def _get_post_commit(entry):
    for k in ("related commit hash", "fix_commit", "post_commit", "fix_hash", "post_hash"):
        v = entry.get(k)
        if v:
            return _clean_hash(v)
    iid = _detect_issue_id(entry)
    raise ValueError(f"Missing post-commit hash for issue {iid if iid is not None else 'UNKNOWN'}")

def _mk_env_tag(py_ver: str) -> str:
    return "xarraypy" + py_ver.replace(".", "")

def write_file(path: Path, content: str, make_executable: bool = False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if make_executable:
        st = os.stat(path)
        os.chmod(path, st.st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

def get_existing_src_issue_ids(
    repo_prefix: str = "perfbug/xarray-",
    repo_suffix: str = "-src",
) -> set[int]:
    try:
        out = subprocess.check_output(
            ["docker", "image", "ls", "--format", "{{.Repository}}"],
            text=True,
        )
    except Exception as e:
        print(f"[WARN] 无法执行 'docker image ls'：{e}")
        return set()

    pattern = re.compile(
        rf"^{re.escape(repo_prefix)}(\d+){re.escape(repo_suffix)}$"
    )
    ids: set[int] = set()
    for line in out.splitlines():
        name = line.strip()
        if not name:
            continue
        m = pattern.match(name)
        if m:
            try:
                ids.add(int(m.group(1)))
            except ValueError:
                pass
    return ids

def _read_items_from_json(json_path: Path) -> list[dict]:
    if not json_path.exists():
        raise FileNotFoundError(f"JSON not found: {json_path}")
    raw = json_path.read_text(encoding="utf-8")
    data = json.loads(raw)
    if isinstance(data, dict) and "items" in data and isinstance(data["items"], list):
        return data["items"]
    elif isinstance(data, list):
        return data
    else:
        raise ValueError(f"Unrecognized JSON structure in {json_path}; expected list or {{items: [....]}}.")

def main():
    OUT_ROOT.mkdir(parents=True, exist_ok=True)

    items = _read_items_from_json(JSON_PATH)

    selected = []
    for e in items:
        iid = _detect_issue_id(e)
        if iid is not None:
            selected.append((iid, e))

    if not selected:
        print("No issues found in dataset JSON.")
        return

    selected_ids = {iid for iid, _ in selected}
    existing_src_ids = get_existing_src_issue_ids()
    existing_for_selected = existing_src_ids & selected_ids
    missing_ids = sorted(selected_ids - existing_src_ids)

    print(f"Total slow-execution issues in metadata: {len(selected_ids)}")
    print(f"Existing perfbug/xarray-<id>-src images (subset of above): {sorted(existing_for_selected)}")
    print(f"Missing (no perfbug/xarray-<id>-src yet): {missing_ids}")
    print()

    for iid, entry in sorted(selected, key=lambda x: x[0]):
        issue_dir   = OUT_ROOT / f"xarray-issue-{iid}"
        base_dir    = issue_dir / "base"
        env_dir     = issue_dir / "env"
        inst_dir    = issue_dir / "instance"
        scripts_dir = issue_dir / "scripts"

        pre_hash  = _get_pre_commit(entry)
        post_hash = _get_post_commit(entry)

        commit_date_str = entry.get("commit date") or entry.get("commit_date") or ""
        commit_dt = parse_commit_date_iso(commit_date_str)
        py_ver    = select_python_by_commit_date(commit_dt)
        env_tag   = _mk_env_tag(py_ver)

        write_file(base_dir / "Dockerfile", BASE_DOCKERFILE_TEMPLATE)

        env_docker_txt = ENV_DOCKERFILE_TEMPLATE.replace("ARG PYTHON_VER=3.8", f"ARG PYTHON_VER={py_ver}")
        write_file(env_dir / "Dockerfile", env_docker_txt)
        write_file(env_dir / "setup_envs.sh", SETUP_ENVS_SH, make_executable=True)

        inst_docker = INSTANCE_DOCKERFILE_TEMPLATE.replace("{env_tag}", env_tag)
        write_file(inst_dir / "Dockerfile", inst_docker)

        write_file(
            scripts_dir / "build_sources_pre.sh",
            BUILD_SOURCES_PRE.replace("v0.18.0", pre_hash),
            make_executable=True,
        )
        write_file(
            scripts_dir / "build_sources_post.sh",
            BUILD_SOURCES_POST.replace("v2022.11.0", post_hash),
            make_executable=True,
        )

        write_file(inst_dir / "activate_pre.sh", ACTIVATE_PRE, make_executable=True)
        write_file(inst_dir / "activate_post.sh", ACTIVATE_POST, make_executable=True)

        print(f"[OK] {issue_dir}  pre={pre_hash[:7]}  post={post_hash[:7]}  py={py_ver}  env_tag={env_tag}")

    print("\nDone. Example build:")
    ex = sorted(i for i, _ in selected)[0]
    ex_dir = OUT_ROOT / f"xarray-issue-{ex}"
    demo_env_tag = _mk_env_tag(DEFAULT_PY_VER)
    print(f"  docker build -t perfbug/base:ubuntu22.04 -f {ex_dir}/base/Dockerfile {ex_dir}/base")
    print(f"  docker build -t perfbug/xarray-env:{demo_env_tag} -f {ex_dir}/env/Dockerfile {ex_dir}")
    print(f"  docker build -t perfbug/xarray-issue-{ex}:py{DEFAULT_PY_VER.replace('.', '')} -f {ex_dir}/instance/Dockerfile {ex_dir}")

if __name__ == "__main__":
    main()
