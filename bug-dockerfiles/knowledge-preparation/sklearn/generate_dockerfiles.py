import json
import os
import stat
from pathlib import Path
from datetime import datetime, timezone

_SCRIPT_DIR = Path(__file__).resolve().parent
JSON_PATH = (_SCRIPT_DIR / "../../../dataset/knowledge-preparation/scikit-learn.json").resolve()
OUT_ROOT = _SCRIPT_DIR

DEFAULT_PRE_COMMIT  = "b197cc04e55fc2890a0199f46040d3d7cb3c4a12"
DEFAULT_POST_COMMIT = "94efc4ffe4fd0531ea3fca6969990e6d454999ee"
DEFAULT_PY_VER      = "3.8"
REPO_URL            = "https://github.com/scikit-learn/scikit-learn.git"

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
SHELL ["/bin/bash", "-lc"]
ENV CONDA_HOME=/opt/miniconda
ENV PATH="${CONDA_HOME}/bin:${PATH}"
ARG PYTHON_VER=3.8
ARG ENV_NAME_PRE=sklearn-pre
ARG ENV_NAME_POST=sklearn-post
COPY env/setup_envs.sh /opt/tools/setup_envs.sh
RUN chmod +x /opt/tools/setup_envs.sh && \\
    /opt/tools/setup_envs.sh
WORKDIR /
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
"""

SETUP_ENVS_SH = """#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
PYTHON_VER="${PYTHON_VER:-3.8}"
ENV_NAME_PRE="${ENV_NAME_PRE:-sklearn-pre}"
ENV_NAME_POST="${ENV_NAME_POST:-sklearn-post}"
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
  python -m pip install -U pip setuptools wheel
  python -m pip install "numpy>=1.23" "scipy>=1.9" joblib threadpoolctl \\
      pytest pytest-benchmark pandas matplotlib
  conda deactivate
done
echo "===> Conda envs [${ENV_NAME_PRE}] & [${ENV_NAME_POST}] prepared (python=${PYTHON_VER})"
"""

INSTANCE_DOCKERFILE_TEMPLATE = """FROM perfbug/sklearn-env:{env_tag}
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
WORKDIR /sklearn-pre
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
"""

BUILD_SOURCES_PRE = """#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_PRE:-sklearn-pre}"
SRC_DIR="${SRC_DIR_PRE:-/sklearn-pre}"
REPO_URL="https://github.com/scikit-learn/scikit-learn.git"
BUG_COMMIT_HASH="b197cc04e55fc2890a0199f46040d3d7cb3c4a12"
export PATH="${CONDA_HOME}/bin:$PATH"
source "${CONDA_HOME}/etc/profile.d/conda.sh"
conda activate "${ENV_NAME}"
export CFLAGS="${CFLAGS:-} -Wno-error=array-bounds -Wno-error=maybe-uninitialized"
export CXXFLAGS="${CXXFLAGS:-} -Wno-error=array-bounds -Wno-error=maybe-uninitialized"
mkdir -p "$(dirname "$SRC_DIR")"
if [ ! -d "$SRC_DIR/.git" ]; then
  echo "===> cloning scikit-learn repo (shallow, with retry) ..."
  n=0
  max_retry=3
  while [ $n -lt $max_retry ]; do
    if git clone --no-checkout --depth 1 --filter=blob:none "$REPO_URL" "$SRC_DIR"; then
      echo "===> git clone succeeded."
      break
    fi
    n=$((n+1))
    echo "git clone failed (attempt $n/$max_retry), retrying in 10s ..."
    sleep 10
  done
  if [ $n -ge $max_retry ]; then
    echo "FATAL: git clone failed after $max_retry attempts."
    exit 128
  fi
fi
cd "$SRC_DIR"
git fetch --depth 1 origin "${BUG_COMMIT_HASH}"
git checkout --detach "${BUG_COMMIT_HASH}"
python -m pip install -U pip setuptools wheel

SKLEARN_VERSION=$(python - <<'PY'
import pathlib, re

init_path = pathlib.Path("sklearn/__init__.py")
text = init_path.read_text(encoding="utf-8")
m = re.search(r"__version__\\s*=\\s*['\\"]([0-9]+\\.[0-9]+)", text)
print(m.group(1) if m else "")
PY
)

MAJOR="${SKLEARN_VERSION%%.*}"
MINOR="${SKLEARN_VERSION#*.}"

CYTHON_SPEC="Cython>=0.29.36,<3.0.0"  # sklearn <1.6
NUMPY_SPEC="numpy<1.20"
PANDAS_SPEC="pandas>=1.2,<1.5"
MPL_SPEC="matplotlib>=3.3,<3.7"

if [ -n "$MAJOR" ] && [ -n "$MINOR" ]; then
  if [ "$MAJOR" -ge 1 ] && [ "$MINOR" -ge 6 ]; then
    CYTHON_SPEC="Cython>=3.0.10,<3.1.0"
    NUMPY_SPEC="numpy>=1.24,<2.0"
    PANDAS_SPEC="pandas>=2.0,<2.2"
    MPL_SPEC="matplotlib>=3.7,<3.9"
  fi
fi

echo "Detected sklearn version: ${SKLEARN_VERSION:-unknown}"
echo "  -> CYTHON_SPEC = ${CYTHON_SPEC}"
echo "  -> NUMPY_SPEC  = ${NUMPY_SPEC}"
echo "  -> PANDAS_SPEC = ${PANDAS_SPEC}"
echo "  -> MPL_SPEC    = ${MPL_SPEC}"

python -m pip install \\
  "pip<25.0" \\
  "setuptools<60" \\
  "wheel<0.38"

if python -c "import importlib; importlib.import_module('distutils')" 2>/dev/null; then
  echo "distutils module is available."
else
  echo "distutils module not found in stdlib, trying to install 'setuptools' shim (already pinned) ..."
fi

python -m pip install \\
  "$NUMPY_SPEC" \\
  "$CYTHON_SPEC" \\
  "$PANDAS_SPEC" \\
  "$MPL_SPEC"

python -m pip install meson-python "ninja>=1.8.2"

python -m pip install . --no-build-isolation

if [[ "${SKLEARN_VERSION}" == 1.4* ]]; then
  echo "Detected sklearn 1.4.x dev; pinning numpy<2.0 to keep ComplexWarning available..."
  python -m pip install "numpy<2.0" --no-deps
fi

python -m pip install -U pytest-benchmark
cd /
python - <<'PY'
import sklearn
from sklearn.datasets import make_classification
from sklearn.linear_model import LogisticRegression

print("PRE sklearn version:", sklearn.__version__)
X, y = make_classification(n_samples=200, n_features=20, random_state=0)
clf = LogisticRegression(max_iter=100).fit(X, y)
print("PRE sanity OK, train score:", clf.score(X, y))
PY
echo "===> scikit-learn PRE sources installed (commit: ${BUG_COMMIT_HASH})"
"""

BUILD_SOURCES_POST = """#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_POST:-sklearn-post}"
SRC_DIR="${SRC_DIR_POST:-/sklearn-post}"
REPO_URL="https://github.com/scikit-learn/scikit-learn.git"
POST_COMMIT_HASH="94efc4ffe4fd0531ea3fca6969990e6d454999ee"
export PATH="${CONDA_HOME}/bin:$PATH}"
source "${CONDA_HOME}/etc/profile.d/conda.sh"
conda activate "${ENV_NAME}"
export CFLAGS="${CFLAGS:-} -Wno-error=array-bounds -Wno-error=maybe-uninitialized"
export CXXFLAGS="${CXXFLAGS:-} -Wno-error=array-bounds -Wno-error=maybe-uninitialized"
mkdir -p "$(dirname "$SRC_DIR")"
if [ ! -d "$SRC_DIR/.git" ]; then
  echo "===> cloning scikit-learn repo (shallow, with retry) ..."
  n=0
  max_retry=3
  while [ $n -lt $max_retry ]; do
    if git clone --no-checkout --depth 1 --filter=blob:none "$REPO_URL" "$SRC_DIR"; then
      echo "===> git clone succeeded."
      break
    fi
    n=$((n+1))
    echo "git clone failed (attempt $n/$max_retry), retrying in 10s ..."
    sleep 10
  done
  if [ $n -ge $max_retry ]; then
    echo "FATAL: git clone failed after $max_retry attempts."
    exit 128
  fi
fi
cd "$SRC_DIR"
git fetch --depth 1 origin "$POST_COMMIT_HASH"
git checkout --detach "$POST_COMMIT_HASH"
python -m pip install -U pip setuptools wheel

SKLEARN_VERSION=$(python - <<'PY'
import pathlib, re

init_path = pathlib.Path("sklearn/__init__.py")
text = init_path.read_text(encoding="utf-8")
m = re.search(r"__version__\\s*=\\s*['\\"]([0-9]+\\.[0-9]+)", text)
print(m.group(1) if m else "")
PY
)

MAJOR="${SKLEARN_VERSION%%.*}"
MINOR="${SKLEARN_VERSION#*.}"

CYTHON_SPEC="Cython>=0.29.36,<3.0.0"  # sklearn <1.6
NUMPY_SPEC="numpy<1.20"
PANDAS_SPEC="pandas>=1.2,<1.5"
MPL_SPEC="matplotlib>=3.3,<3.7"

if [ -n "$MAJOR" ] && [ -n "$MINOR" ]; then
  if [ "$MAJOR" -ge 1 ] && [ "$MINOR" -ge 6 ]; then
    CYTHON_SPEC="Cython>=3.0.10,<3.1.0"
    NUMPY_SPEC="numpy>=1.24,<2.0"
    PANDAS_SPEC="pandas>=2.0,<2.2"
    MPL_SPEC="matplotlib>=3.7,<3.9"
  fi
fi

echo "Detected sklearn version: ${SKLEARN_VERSION:-unknown}"
echo "  -> CYTHON_SPEC = ${CYTHON_SPEC}"
echo "  -> NUMPY_SPEC  = ${NUMPY_SPEC}"
echo "  -> PANDAS_SPEC = ${PANDAS_SPEC}"
echo "  -> MPL_SPEC    = ${MPL_SPEC}"

python -m pip install \\
  "pip<25.0" \\
  "setuptools<60" \\
  "wheel<0.38"

if python -c "import importlib; importlib.import_module('distutils')" 2>/dev/null; then
  echo "distutils module is available."
else
  echo "distutils module not found in stdlib, trying to install 'setuptools' shim (already pinned) ..."
fi

python -m pip install \\
  "$NUMPY_SPEC" \\
  "$CYTHON_SPEC" \\
  "$PANDAS_SPEC" \\
  "$MPL_SPEC"

python -m pip install meson-python "ninja>=1.8.2"

python -m pip install . --no-build-isolation

if [[ "${SKLEARN_VERSION}" == 1.4* ]]; then
  echo "Detected sklearn 1.4.x dev; pinning numpy<2.0 to keep ComplexWarning available..."
  python -m pip install "numpy<2.0" --no-deps
fi

python -m pip install -U pytest-benchmark
cd /
python - <<'PY'
import sklearn
print("POST sklearn version:", sklearn.__version__)
print("POST sanity OK")
PY
echo "===> scikit-learn POST sources installed (commit: ${POST_COMMIT_HASH})"
"""

ACTIVATE_PRE = """#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate sklearn-pre
python -c "import sklearn, sys; print('sklearn(pre)=', sklearn.__version__, 'python=', sys.version.split()[0])"
"""

ACTIVATE_POST = """#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate sklearn-post
python -c "import sklearn, sys; print('sklearn(post)=', sklearn.__version__, 'python=', sys.version.split()[0])"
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
\

    t1 = datetime(2022, 5, 1, tzinfo=timezone.utc)
    t2 = datetime(2023, 6, 1, tzinfo=timezone.utc)
    t3 = datetime(2024, 5, 1, tzinfo=timezone.utc)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    if dt < t1:
        return "3.8"
    elif dt < t2:
        return "3.8"
    elif dt < t3:
        return "3.9"
    else:
        return "3.10"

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

def _get_pre_commit(entry):
    for k in ("bug hash", "bug_commit", "pre_commit", "bug_hash", "pre_hash"):
        v = entry.get(k)
        if v:
            return str(v).strip()
    return DEFAULT_PRE_COMMIT

def _get_post_commit(entry):
    for k in ("related commit hash", "fix_commit", "post_commit", "fix_hash", "post_hash"):
        v = entry.get(k)
        if v:
            return str(v).strip()
    return DEFAULT_POST_COMMIT

def _mk_env_tag(py_ver: str) -> str:
    return "sklearnpy" + py_ver.replace(".", "")

def write_file(path: Path, content: str, make_executable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if make_executable:
        st = os.stat(path)
        os.chmod(path, st.st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

def main():
    if not JSON_PATH.exists():
        raise FileNotFoundError(f"JSON not found: {JSON_PATH}")
    OUT_ROOT.mkdir(parents=True, exist_ok=True)

    raw = JSON_PATH.read_text(encoding="utf-8")
    data = json.loads(raw)
    if isinstance(data, dict) and "items" in data and isinstance(data["items"], list):
        items = data["items"]
    elif isinstance(data, list):
        items = data
    else:
        raise ValueError("Unrecognized JSON structure; expected list or {items: [...]}.")

    selected = []
    for e in items:
        iid = _detect_issue_id(e)
        if iid is not None:
            selected.append((iid, e))

    if not selected:
        print("No issues found in dataset JSON.")
        return

    for iid, entry in sorted(selected, key=lambda x: x[0]):
        issue_dir   = OUT_ROOT / f"sklearn-issue-{iid}"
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
            BUILD_SOURCES_PRE.replace(
                "b197cc04e55fc2890a0199f46040d3d7cb3c4a12", pre_hash
            ),
            make_executable=True,
        )
        write_file(
            scripts_dir / "build_sources_post.sh",
            BUILD_SOURCES_POST.replace(
                "94efc4ffe4fd0531ea3fca6969990e6d454999ee", post_hash
            ),
            make_executable=True,
        )

        write_file(inst_dir / "activate_pre.sh", ACTIVATE_PRE, make_executable=True)
        write_file(inst_dir / "activate_post.sh", ACTIVATE_POST, make_executable=True)

        print(f"[OK] {issue_dir}  pre={pre_hash[:7]}  post={post_hash[:7]}  py={py_ver}  env_tag={env_tag}")

    print("\nDone. Example build:")

    ex = sorted(i for i, _ in selected)[0]
    ex_dir = OUT_ROOT / f"sklearn-issue-{ex}"
    demo_env_tag = _mk_env_tag(DEFAULT_PY_VER)
    print(f"  docker build -t perfbug/base:ubuntu22.04 -f {ex_dir}/base/Dockerfile {ex_dir}/base")
    print(f"  docker build -t perfbug/sklearn-env:{demo_env_tag} -f {ex_dir}/env/Dockerfile {ex_dir}")
    print(f"  docker build -t perfbug/sklearn-issue-{ex}:py{DEFAULT_PY_VER.replace('.', '')} -f {ex_dir}/instance/Dockerfile {ex_dir}")

if __name__ == "__main__":
    main()
