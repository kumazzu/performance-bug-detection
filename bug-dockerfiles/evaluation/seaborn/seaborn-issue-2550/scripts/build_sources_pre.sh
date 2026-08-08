#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_PRE:-seaborn-pre}"
SRC_DIR="${SRC_DIR_PRE:-/seaborn-pre}"
REPO_URL="https://github.com/mwaskom/seaborn.git"
BUG_COMMIT_HASH="ec8fcc9930eec778d42c4fb39e60e16400e7940c"
export PATH="${CONDA_HOME}/bin:$PATH"
source "${CONDA_HOME}/etc/profile.d/conda.sh"
conda activate "${ENV_NAME}"
export CFLAGS="${CFLAGS:-} -Wno-error=array-bounds -Wno-error=maybe-uninitialized"
export CXXFLAGS="${CXXFLAGS:-} -Wno-error=array-bounds -Wno-error=maybe-uninitialized"
mkdir -p "$(dirname "$SRC_DIR")"
if [ ! -d "$SRC_DIR/.git" ]; then
  git clone "$REPO_URL" "$SRC_DIR"
fi
cd "$SRC_DIR"
git fetch origin "${BUG_COMMIT_HASH}" || true
git checkout --detach "${BUG_COMMIT_HASH}"
python -m pip install -U pip setuptools wheel
python -m pip install .
python -m pip install -U pytest-benchmark
cd /
python - <<'PY'
import seaborn as sns
import matplotlib.pyplot as plt
import numpy as np
print("PRE seaborn version:", sns.__version__)
x = np.random.randn(100)
y = np.random.randn(100)
sns.lineplot(x=x, y=y)
plt.close("all")
print("PRE sanity OK")
PY
echo "===> seaborn PRE sources installed (rev: ${BUG_COMMIT_HASH})"
