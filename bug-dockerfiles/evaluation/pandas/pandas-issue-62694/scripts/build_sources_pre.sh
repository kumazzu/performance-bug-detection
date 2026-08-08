#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_PRE:-pandas-pre}"
SRC_DIR="${SRC_DIR_PRE:-/pandas-pre}"
REPO_URL="https://github.com/pandas-dev/pandas.git"
BUG_COMMIT_HASH="6cb75d32072356c5dd1d98c1d74f3a855648763e"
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
git fetch --depth 1 origin "${BUG_COMMIT_HASH}"
git checkout --detach "${BUG_COMMIT_HASH}"
python -m pip install -U pip wheel "setuptools<82"
python -m pip install "numpy>=1.18,<1.24"
python -m pip install ninja meson-python
python -m pip install "versioneer[toml]"
python -m pip install -U "Cython>=3.0,<3.1"
python -m pip install "numpy>=1.26,<2"
python -m pip install . --no-build-isolation
python -m pip install -U pytest-benchmark
cd /
python - <<'PY'
import pandas as pd
print("PRE pandas version:", pd.__version__)
s = pd.Series(["a","b","c"]*3, dtype="category")
_ = s.astype("str")
print("PRE sanity OK")
PY
echo "===> pandas PRE sources installed (commit: ${BUG_COMMIT_HASH})"
