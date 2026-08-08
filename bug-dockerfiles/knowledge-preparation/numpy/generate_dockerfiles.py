import json
import os
import stat
from pathlib import Path
from datetime import datetime, timezone

_SCRIPT_DIR = Path(__file__).resolve().parent
JSON_PATH = (_SCRIPT_DIR / "../../../dataset/knowledge-preparation/numpy.json").resolve()
OUT_ROOT = _SCRIPT_DIR

DEFAULT_PY_VER = "3.8"
REPO_URL       = "https://github.com/numpy/numpy.git"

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
ARG ENV_NAME_PRE=numpy-pre
ARG ENV_NAME_POST=numpy-post
COPY env/setup_envs.sh /opt/tools/setup_envs.sh
RUN chmod +x /opt/tools/setup_envs.sh && \\
    /opt/tools/setup_envs.sh
RUN git clone https://github.com/numpy/numpy.git /numpy-pre && \\
    git clone https://github.com/numpy/numpy.git /numpy-post
WORKDIR /
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
"""

SETUP_ENVS_SH = """#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
PYTHON_VER="${PYTHON_VER:-3.8}"
ENV_NAME_PRE="${ENV_NAME_PRE:-numpy-pre}"
ENV_NAME_POST="${ENV_NAME_POST:-numpy-post}"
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
  python -m pip install "Cython<3" meson-python
  python -m pip install pytest pytest-benchmark hypothesis
  python -m pip install memray pytest-memray
  python -m pip install scipy pandas matplotlib scikit-learn psutil joblib threadpoolctl
  conda deactivate
done
echo "===> Conda envs [${ENV_NAME_PRE}] & [${ENV_NAME_POST}] prepared (python=${PYTHON_VER})"
"""

INSTANCE_DOCKERFILE_TEMPLATE = """FROM perfbug/numpy-env:{env_tag}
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
WORKDIR /numpy-pre
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
"""

BUILD_SOURCES_PRE = """#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_PRE:-numpy-pre}"
SRC_DIR="${SRC_DIR_PRE:-/numpy-pre}"
REPO_URL="https://github.com/numpy/numpy.git"
BUG_COMMIT_HASH="v1.24.0"
export PATH="${CONDA_HOME}/bin:$PATH"
source "${CONDA_HOME}/etc/profile.d/conda.sh"
conda activate "${ENV_NAME}"
export CFLAGS="${CFLAGS:-} -Wno-error=array-bounds -Wno-error=maybe-uninitialized"
export CXXFLAGS="${CXXFLAGS:-} -Wno-error=array-bounds -Wno-error=maybe-uninitialized"
mkdir -p "$(dirname "$SRC_DIR")"
if [ ! -d "$SRC_DIR/.git" ]; then
  git clone --no-checkout "$REPO_URL" "$SRC_DIR"
fi
cd "$SRC_DIR"
git fetch --tags origin
git checkout --detach "${BUG_COMMIT_HASH}"
git submodule update --init --recursive

python - <<PY
import pathlib

root = pathlib.Path("${SRC_DIR}") / "numpy" / "distutils"

p = root / "mingw32ccompiler.py"
if p.is_file():
    txt = p.read_text(encoding="utf-8")
    needle = "from distutils.msvccompiler import get_build_version as get_build_msvc_version"
    if needle in txt:
        txt = txt.replace(
            needle,
            "try:\\n"
            "    from distutils.msvccompiler import get_build_version as get_build_msvc_version\\n"
            "except ImportError:\\n"
            "    def get_build_msvc_version():\\n"
            "        return None\\n"
        )
        p.write_text(txt, encoding="utf-8")

p2 = root / "msvccompiler.py"
if p2.is_file():
    txt2 = p2.read_text(encoding="utf-8")
    needle2 = "from distutils.msvccompiler import MSVCCompiler as _MSVCCompiler"
    if needle2 in txt2:
        txt2 = txt2.replace(
            needle2,
            "try:\\n"
            "    from distutils.msvccompiler import MSVCCompiler as _MSVCCompiler\\n"
            "except ImportError:\\n"
            "    class _MSVCCompiler:  # dummy fallback for non-Windows builds\\n"
            "        pass\\n"
        )
        p2.write_text(txt2, encoding="utf-8")

p3 = root / "command" / "config_compiler.py"
if p3.is_file():
    txt3 = p3.read_text(encoding="utf-8")
    needle3 = "v = getattr(c, a)"
    if needle3 in txt3:
        txt3 = txt3.replace(needle3, "v = getattr(c, a, None)")
        p3.write_text(txt3, encoding="utf-8")
PY

if [ -d "branding" ]; then
  echo "Removing branding/ to avoid setuptools auto-discovery of multiple top-level packages"
  rm -rf branding
fi

python - <<PY
import pathlib

p = pathlib.Path("${SRC_DIR}") / "numpy" / "random" / "_generator.pyx"
if p.is_file():
    txt = p.read_text(encoding="utf-8")
    needle = "elif isinstance(size, (int, long, np.integer)):"
    if needle in txt:
        txt = txt.replace(needle, "elif isinstance(size, (int, np.integer)):")
        p.write_text(txt, encoding="utf-8")
PY

export SETUPTOOLS_USE_DISTUTILS=stdlib
python -m pip install -U "setuptools<60" wheel

python -m pip install -U "Cython<3" meson-python

python -m pip install -U "ninja>=1.8.2"

if [ -f "setup.py" ]; then
  if ! python -m pip install . --no-build-isolation; then
    echo "pip install . --no-build-isolation failed, falling back to 'python setup.py install'"
    python setup.py install
  fi
else
  echo "[numpy-pre] setup.py not found, using meson-python (pyproject) build with -Dallow-noblas=true"
  if ! python -m pip install . --no-build-isolation --config-settings=setup-args=-Dallow-noblas=true; then
    echo "[numpy-pre] meson/pyproject build failed, retrying with Cython>=3.0.6"
    python -m pip install -U "Cython>=3.0.6"
    python -m pip install . --no-build-isolation --config-settings=setup-args=-Dallow-noblas=true
  fi
fi

python -m pip install -U pytest-benchmark
cd /
python - <<'PY'
import numpy as np
print("PRE numpy version:", np.__version__)
import numpy.linalg as la
a = la.norm(np.array([1.0, 2.0, 3.0]))
print("PRE sanity OK, norm:", a)
PY
echo "===> numpy PRE sources installed (commit: ${BUG_COMMIT_HASH})"
"""

BUILD_SOURCES_POST = """#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_POST:-numpy-post}"
SRC_DIR="${SRC_DIR_POST:-/numpy-post}"
REPO_URL="https://github.com/numpy/numpy.git"
POST_COMMIT_HASH="v1.26.0"
export PATH="${CONDA_HOME}/bin:$PATH"
source "${CONDA_HOME}/etc/profile.d/conda.sh"
conda activate "${ENV_NAME}"
export CFLAGS="${CFLAGS:-} -Wno-error=array-bounds -Wno-error=maybe-uninitialized"
export CXXFLAGS="${CXXFLAGS:-} -Wno-error=array-bounds -Wno-error=maybe-uninitialized"
mkdir -p "$(dirname "$SRC_DIR")"
if [ ! -d "$SRC_DIR/.git" ]; then
  git clone --no-checkout "$REPO_URL" "$SRC_DIR"
fi
cd "$SRC_DIR"
git fetch --tags origin
git checkout --detach "$POST_COMMIT_HASH"
git submodule update --init --recursive

python - <<PY
import pathlib

root = pathlib.Path("${SRC_DIR}") / "numpy" / "distutils"

p = root / "mingw32ccompiler.py"
if p.is_file():
    txt = p.read_text(encoding="utf-8")
    needle = "from distutils.msvccompiler import get_build_version as get_build_msvc_version"
    if needle in txt:
        txt = txt.replace(
            needle,
            "try:\\n"
            "    from distutils.msvccompiler import get_build_version as get_build_msvc_version\\n"
            "except ImportError:\\n"
            "    def get_build_msvc_version():\\n"
            "        return None\\n"
        )
        p.write_text(txt, encoding="utf-8")

p2 = root / "msvccompiler.py"
if p2.is_file():
    txt2 = p2.read_text(encoding="utf-8")
    needle2 = "from distutils.msvccompiler import MSVCCompiler as _MSVCCompiler"
    if needle2 in txt2:
        txt2 = txt2.replace(
            needle2,
            "try:\\n"
            "    from distutils.msvccompiler import MSVCCompiler as _MSVCCompiler\\n"
            "except ImportError:\\n"
            "    class _MSVCCompiler:  # dummy fallback for non-Windows builds\\n"
            "        pass\\n"
        )
        p2.write_text(txt2, encoding="utf-8")

p3 = root / "command" / "config_compiler.py"
if p3.is_file():
    txt3 = p3.read_text(encoding="utf-8")
    needle3 = "v = getattr(c, a)"
    if needle3 in txt3:
        txt3 = txt3.replace(needle3, "v = getattr(c, a, None)")
        p3.write_text(txt3, encoding="utf-8")
PY

if [ -d "branding" ]; then
  echo "Removing branding/ to avoid setuptools auto-discovery of multiple top-level packages"
  rm -rf branding
fi

python - <<PY
import pathlib

p = pathlib.Path("${SRC_DIR}") / "numpy" / "random" / "_generator.pyx"
if p.is_file():
    txt = p.read_text(encoding="utf-8")
    needle = "elif isinstance(size, (int, long, np.integer)):"
    if needle in txt:
        txt = txt.replace(needle, "elif isinstance(size, (int, np.integer)):")
        p.write_text(txt, encoding="utf-8")
PY

export SETUPTOOLS_USE_DISTUTILS=stdlib
python -m pip install -U "setuptools<60" wheel

python -m pip install -U "Cython<3" meson-python

python -m pip install -U "ninja>=1.8.2"

if [ -f "setup.py" ]; then
  if ! python -m pip install . --no-build-isolation; then
    echo "pip install . --no-build-isolation failed, falling back to 'python setup.py install'"
    python setup.py install
  fi
else
  echo "[numpy-post] setup.py not found, using meson-python (pyproject) build with -Dallow-noblas=true"
  if ! python -m pip install . --no-build-isolation --config-settings=setup-args=-Dallow-noblas=true; then
    echo "[numpy-post] meson/pyproject build failed, retrying with Cython>=3.0.6"
    python -m pip install -U "Cython>=3.0.6"
    python -m pip install . --no-build-isolation --config-settings=setup-args=-Dallow-noblas=true
  fi
fi

python -m pip install -U pytest-benchmark
cd /
python - <<'PY'
import numpy as np
print("POST numpy version:", np.__version__)
print("POST sanity OK")
PY
echo "===> numpy POST sources installed (commit: ${POST_COMMIT_HASH})"
"""

ACTIVATE_PRE = """#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate numpy-pre
python -c "import numpy as np, sys; print('numpy(pre)=', np.__version__, 'python=', sys.version.split()[0])"
"""

ACTIVATE_POST = """#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate numpy-post
python -c "import numpy as np, sys; print('numpy(post)=', np.__version__, 'python=', sys.version.split()[0])"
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

    t1 = datetime(2021, 1, 30, tzinfo=timezone.utc)            
    t2 = datetime(2022, 12, 18, tzinfo=timezone.utc)           
    t3 = datetime(2024, 6, 16, tzinfo=timezone.utc)           
    if dt < t1:
        return "3.8"
    elif dt < t2:
        return "3.9"
    elif dt < t3:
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
\
\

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
    return "numpypy" + py_ver.replace(".", "")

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
        issue_dir   = OUT_ROOT / f"numpy-issue-{iid}"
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
                "v1.24.0", pre_hash
            ),
            make_executable=True,
        )
        write_file(
            scripts_dir / "build_sources_post.sh",
            BUILD_SOURCES_POST.replace(
                "v1.26.0", post_hash
            ),
            make_executable=True,
        )

        write_file(inst_dir / "activate_pre.sh", ACTIVATE_PRE, make_executable=True)
        write_file(inst_dir / "activate_post.sh", ACTIVATE_POST, make_executable=True)

        print(f"[OK] {issue_dir}  pre={pre_hash[:7]}  post={post_hash[:7]}  py={py_ver}  env_tag={env_tag}")

    print("\nDone. Example build:")

    ex = sorted(i for i, _ in selected)[0]
    ex_dir = OUT_ROOT / f"numpy-issue-{ex}"
    demo_env_tag = _mk_env_tag(DEFAULT_PY_VER)
    print(f"  docker build -t perfbug/base:ubuntu22.04 -f {ex_dir}/base/Dockerfile {ex_dir}/base")
    print(f"  docker build -t perfbug/numpy-env:{demo_env_tag} -f {ex_dir}/env/Dockerfile {ex_dir}")
    print(f"  docker build -t perfbug/numpy-issue-{ex}:py{DEFAULT_PY_VER.replace('.', '')} -f {ex_dir}/instance/Dockerfile {ex_dir}")

if __name__ == "__main__":
    main()
