import json
import os
import stat
import subprocess
import re
from pathlib import Path
from datetime import datetime, timezone

_SCRIPT_DIR = Path(__file__).resolve().parent
JSON_PATH = (_SCRIPT_DIR / "../../../dataset/knowledge-preparation/astropy.json").resolve()
OUT_ROOT = _SCRIPT_DIR

DEFAULT_PY_VER = "3.8"
REPO_URL       = "https://github.com/astropy/astropy.git"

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
    libcfitsio-dev \\
    wcslib-dev \\
    libexpat1-dev \\
    graphviz \\
 && rm -rf /var/lib/apt/lists/*

SHELL ["/bin/bash", "-lc"]
ENV CONDA_HOME=/opt/miniconda
ENV PATH="${CONDA_HOME}/bin:${PATH}"
ARG PYTHON_VER=3.8
ARG ENV_NAME_PRE=astropy-pre
ARG ENV_NAME_POST=astropy-post
COPY env/setup_envs.sh /opt/tools/setup_envs.sh
RUN chmod +x /opt/tools/setup_envs.sh && \\
    /opt/tools/setup_envs.sh
RUN git clone https://github.com/astropy/astropy.git /astropy-pre && \\
    git clone https://github.com/astropy/astropy.git /astropy-post
WORKDIR /
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
"""

SETUP_ENVS_SH = """#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
PYTHON_VER="${PYTHON_VER:-3.8}"
ENV_NAME_PRE="${ENV_NAME_PRE:-astropy-pre}"
ENV_NAME_POST="${ENV_NAME_POST:-astropy-post}"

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

  python -m pip install -U pip "setuptools<69" wheel

  python -m pip install -U "Cython<3" "jinja2>=2.7"
  python -m pip install -U pytest pytest-benchmark pytest-memray
  python -m pip install -U memray

  NUMPY_SPEC="numpy<2"
  case "${PYTHON_VER}" in
    3.8) NUMPY_SPEC="numpy>=1.17,<2" ;;
    3.9) NUMPY_SPEC="numpy>=1.19,<2" ;;
    3.10) NUMPY_SPEC="numpy>=1.21,<2" ;;
    3.11) NUMPY_SPEC="numpy>=1.24,<2" ;;
  esac

  python -m pip install -U \\
    "${NUMPY_SPEC}" \\
    pyerfa PyYAML packaging \\
    scipy \\
    matplotlib \\
    pandas \\
    h5py \\
    bottleneck \\
    jplephem \\
    pytz \\
    beautifulsoup4 html5lib bleach \\
    asdf-astropy \\
    pytest-astropy pytest-xdist \\
    extension-helpers

  conda deactivate
done

echo "===> Conda envs [${ENV_NAME_PRE}] & [${ENV_NAME_POST}] prepared (python=${PYTHON_VER})"
"""

INSTANCE_DOCKERFILE_TEMPLATE = """FROM perfbug/astropy-env:{env_tag}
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
WORKDIR /astropy-pre
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
"""

BUILD_SOURCES_PRE = """#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_PRE:-astropy-pre}"
SRC_DIR="${SRC_DIR_PRE:-/astropy-pre}"
REPO_URL="https://github.com/astropy/astropy.git"
BUG_COMMIT_HASH="v4.2"

export PATH="${CONDA_HOME}/bin:$PATH"
source "${CONDA_HOME}/etc/profile.d/conda.sh"
conda activate "${ENV_NAME}"

export CFLAGS="${CFLAGS:-} -Wno-error=deprecated-declarations"
export CXXFLAGS="${CXXFLAGS:-} -Wno-error=deprecated-declarations"

mkdir -p "$(dirname "$SRC_DIR")"
if [ ! -d "$SRC_DIR/.git" ]; then
  git clone --no-checkout "$REPO_URL" "$SRC_DIR"
fi
cd "$SRC_DIR"
git fetch --tags origin
git checkout --detach "${BUG_COMMIT_HASH}"

git submodule update --init --recursive || true

python -m pip install -U pip "setuptools<69" wheel extension-helpers
python -m pip install -U "Cython<3" "jinja2>=2.7"

python -m pip install -U "numpy>=1.17,<1.23" "pyerfa>=2.0.1.1" "PyYAML>=6" "packaging>=22"

if ! python -m pip install . --no-build-isolation; then
  echo "[astropy-pre] First build attempt failed, retrying with slightly newer toolchain (still setuptools<69) ..."
  python -m pip install -U "Cython>=3.0.6" "setuptools>=65,<69" "wheel>=0.41" "pip>=23" extension-helpers
  python -m pip install -U "numpy>=1.24,<2" "pyerfa>=2.0.1.1" "PyYAML>=6" "packaging>=22" "matplotlib>=3.3,<3.8"
  if ! python -m pip install . --no-build-isolation; then
    echo "[astropy-pre] Second build attempt failed, falling back to isolated PEP 517 build (may break on very新 setuptools) ..."
    python -m pip install .
  fi
fi

cd /
python - <<'PY'
import sys
import traceback
import importlib
import importlib.util
import pathlib

def ensure_astropy():
    try:
        import astropy
        import numpy as np
        return astropy, np, False
    except ModuleNotFoundError as e:
        if e.name not in ("astropy", "astropy.version"):
            raise

        spec = importlib.util.find_spec("astropy")
        if spec is None or spec.origin is None:
            raise

        pkg_dir = pathlib.Path(spec.origin).resolve().parent
        ver_file = pkg_dir / "version.py"

        if not ver_file.exists():
            ver_file.write_text(
                "version = '0.0.0'\\n"
                "major = minor = micro = 0\\n"
                "release = True\\n",
                encoding="utf-8",
            )
            print("[astropy-pre] Created fallback astropy/version.py at", ver_file)

        importlib.invalidate_caches()
        import astropy  # noqa: E401
        import numpy as np  # noqa: E401
        return astropy, np, True

try:
    astropy, np, patched = ensure_astropy()
    tag = "PATCHED" if patched else "OK"
    print(f"PRE astropy import {tag}")
    print("PRE astropy version:", getattr(astropy, "__version__", "UNKNOWN"))
    print("PRE numpy version:", np.__version__)
    try:
        from astropy import units as u
        from astropy.time import Time
        t = Time("2020-01-01T00:00:00") + 1*u.day
        print("PRE sanity time:", t.iso)
    except Exception as inner:
        print("PRE sanity (units/time) FAILED (fatal):", inner)
        traceback.print_exc()
        sys.exit(1)
except Exception as e:
    print("PRE sanity import FAILED (fatal):", e)
    traceback.print_exc()
    sys.exit(1)
PY
echo "===> astropy PRE sources installed (commit: ${BUG_COMMIT_HASH})"
"""

BUILD_SOURCES_POST = """#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_POST:-astropy-post}"
SRC_DIR="${SRC_DIR_POST:-/astropy-post}"
REPO_URL="https://github.com/astropy/astropy.git"
POST_COMMIT_HASH="v5.2"

export PATH="${CONDA_HOME}/bin:$PATH"
source "${CONDA_HOME}/etc/profile.d/conda.sh"
conda activate "${ENV_NAME}"

export CFLAGS="${CFLAGS:-} -Wno-error=deprecated-declarations"
export CXXFLAGS="${CXXFLAGS:-} -Wno-error=deprecated-declarations"

mkdir -p "$(dirname "$SRC_DIR")"
if [ ! -d "$SRC_DIR/.git" ]; then
  git clone --no-checkout "$REPO_URL" "$SRC_DIR"
fi
cd "$SRC_DIR"
git fetch --tags origin
git checkout --detach "$POST_COMMIT_HASH"

git submodule update --init --recursive || true

python -m pip install -U pip "setuptools<69" wheel extension-helpers
python -m pip install -U "Cython<3" "jinja2>=2.7"

python -m pip install -U "numpy>=1.17,<1.23" "pyerfa>=2.0.1.1" "PyYAML>=6" "packaging>=22"  "matplotlib>=3.3,<3.8"

if ! python -m pip install . --no-build-isolation; then
  echo "[astropy-post] First build attempt failed, retrying with newer toolchain (still setuptools<69) ..."
  python -m pip install -U "Cython>=3.0.6" "setuptools>=65,<69" "wheel>=0.41" "pip>=23" extension-helpers
  python -m pip install -U "numpy>=1.25,<2" "pyerfa>=2.0.1.1" "PyYAML>=6" "packaging>=22"
  if ! python -m pip install . --no-build-isolation; then
    echo "[astropy-post] Second build attempt failed, falling back to isolated PEP 517 build ..."
    python -m pip install .
  fi
fi

cd /
python - <<'PY'
import sys
import traceback
import importlib
import importlib.util
import pathlib
import subprocess

def ensure_astropy():
    try:
        import astropy
        import numpy as np
        return astropy, np, False
    except ModuleNotFoundError as e:
        if e.name not in ("astropy", "astropy.version"):
            raise

        spec = importlib.util.find_spec("astropy")
        if spec is None or spec.origin is None:
            raise

        pkg_dir = pathlib.Path(spec.origin).resolve().parent
        ver_file = pkg_dir / "version.py"

        if not ver_file.exists():
            ver_file.write_text(
                "version = '0.0.0'\\n"
                "major = minor = micro = 0\\n"
                "release = True\\n",
                encoding="utf-8",
            )
            print("[astropy-post] Created fallback astropy/version.py at", ver_file)

        importlib.invalidate_caches()
        import astropy  # noqa: E401
        import numpy as np  # noqa: E401
        return astropy, np, True

def sanity_check_coords():
    from astropy.coordinates import SkyCoord
    from astropy import units as u
    c = SkyCoord(1*u.deg, 2*u.deg, frame="icrs")
    print("POST sanity coord:", c.to_string())

try:
    astropy, np, patched = ensure_astropy()
    tag = "PATCHED" if patched else "OK"
    print(f"POST astropy import {tag}")
    print("POST astropy version:", getattr(astropy, "__version__", "UNKNOWN"))
    print("POST numpy version:", np.__version__)
    try:
        sanity_check_coords()
    except Exception as inner:
        if isinstance(inner, AttributeError) and "asscalar" in str(inner):
            print("[astropy-post] Detected missing np.asscalar, downgrading numpy to <1.22 and retrying sanity ...")
            try:
                subprocess.check_call(
                    [sys.executable, "-m", "pip", "install", "numpy>=1.17,<1.22"]
                )
                import numpy as _np2
                importlib.reload(_np2)
                print("POST numpy version after downgrade:", _np2.__version__)

                sanity_check_coords()
            except Exception as inner2:
                print("POST sanity (coords) FAILED after numpy downgrade (fatal):", inner2)
                traceback.print_exc()
                sys.exit(1)
        else:
            print("POST sanity (coords) FAILED (fatal):", inner)
            traceback.print_exc()
            sys.exit(1)
except Exception as e:
    print("POST sanity import FAILED (fatal):", e)
    traceback.print_exc()
    sys.exit(1)
PY
echo "===> astropy POST sources installed (commit: ${POST_COMMIT_HASH})"
"""

ACTIVATE_PRE = """#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate astropy-pre
python -c "import astropy, sys; print('astropy(pre)=', getattr(astropy, '__version__', 'UNKNOWN'), 'python=', sys.version.split()[0])"
"""

ACTIVATE_POST = """#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate astropy-post
python -c "import astropy, sys; print('astropy(post)=', getattr(astropy, '__version__', 'UNKNOWN'), 'python=', sys.version.split()[0])"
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

    t1 = datetime(2019, 1, 1, tzinfo=timezone.utc)
    t2 = datetime(2022, 1, 1, tzinfo=timezone.utc)
    t3 = datetime(2024, 1, 1, tzinfo=timezone.utc)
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
    return "astropypy" + py_ver.replace(".", "")

def write_file(path: Path, content: str, make_executable: bool = False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if make_executable:
        st = os.stat(path)
        os.chmod(path, st.st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

def get_existing_src_issue_ids(
    repo_prefix: str = "perfbug/astropy-",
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
    print(f"Existing perfbug/astropy-<id>-src images (subset of above): {sorted(existing_for_selected)}")
    print(f"Missing (no perfbug/astropy-<id>-src yet): {missing_ids}")
    print()

    for iid, entry in sorted(selected, key=lambda x: x[0]):
        issue_dir   = OUT_ROOT / f"astropy-issue-{iid}"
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
            BUILD_SOURCES_PRE.replace("v4.2", pre_hash),
            make_executable=True,
        )
        write_file(
            scripts_dir / "build_sources_post.sh",
            BUILD_SOURCES_POST.replace("v5.2", post_hash),
            make_executable=True,
        )

        write_file(inst_dir / "activate_pre.sh", ACTIVATE_PRE, make_executable=True)
        write_file(inst_dir / "activate_post.sh", ACTIVATE_POST, make_executable=True)

        print(f"[OK] {issue_dir}  pre={pre_hash[:7]}  post={post_hash[:7]}  py={py_ver}  env_tag={env_tag}")

    print("\nDone. Example build:")
    ex = sorted(i for i, _ in selected)[0]
    ex_dir = OUT_ROOT / f"astropy-issue-{ex}"
    demo_env_tag = _mk_env_tag(DEFAULT_PY_VER)
    print(f"  docker build -t perfbug/base:ubuntu22.04 -f {ex_dir}/base/Dockerfile {ex_dir}/base")
    print(f"  docker build -t perfbug/astropy-env:{demo_env_tag} -f {ex_dir}/env/Dockerfile {ex_dir}")
    print(f"  docker build -t perfbug/astropy-issue-{ex}:py{DEFAULT_PY_VER.replace('.', '')} -f {ex_dir}/instance/Dockerfile {ex_dir}")

if __name__ == "__main__":
    main()
