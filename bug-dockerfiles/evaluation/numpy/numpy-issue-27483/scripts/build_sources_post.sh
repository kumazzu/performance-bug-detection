#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_POST:-numpy-post}"
SRC_DIR="${SRC_DIR_POST:-/numpy-post}"
REPO_URL="https://github.com/numpy/numpy.git"
POST_COMMIT_HASH="773a30bed33ed6962c98e14c4810688e95635dcb"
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
            "try:\n"
            "    from distutils.msvccompiler import get_build_version as get_build_msvc_version\n"
            "except ImportError:\n"
            "    def get_build_msvc_version():\n"
            "        return None\n"
        )
        p.write_text(txt, encoding="utf-8")

p2 = root / "msvccompiler.py"
if p2.is_file():
    txt2 = p2.read_text(encoding="utf-8")
    needle2 = "from distutils.msvccompiler import MSVCCompiler as _MSVCCompiler"
    if needle2 in txt2:
        txt2 = txt2.replace(
            needle2,
            "try:\n"
            "    from distutils.msvccompiler import MSVCCompiler as _MSVCCompiler\n"
            "except ImportError:\n"
            "    class _MSVCCompiler:  # dummy fallback for non-Windows builds\n"
            "        pass\n"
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
