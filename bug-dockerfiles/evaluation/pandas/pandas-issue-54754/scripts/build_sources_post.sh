#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_POST:-pandas-post}"
SRC_DIR="${SRC_DIR_POST:-/pandas-post}"
REPO_URL="https://github.com/pandas-dev/pandas.git"
POST_COMMIT_HASH="0c87e2d63fbcfe496bf96f0d7ccd9fbbf7f153b7"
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
git fetch --depth 1 origin "$POST_COMMIT_HASH"
git checkout --detach "$POST_COMMIT_HASH"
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
print("POST pandas version:", pd.__version__)
print("POST sanity OK")
PY
echo "===> pandas POST sources installed (commit: ${POST_COMMIT_HASH})"
