#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_POST:-seaborn-post}"
SRC_DIR="${SRC_DIR_POST:-/seaborn-post}"
REPO_URL="https://github.com/mwaskom/seaborn.git"
POST_COMMIT_HASH="09f5746ff214029ff068204a1d781c6ff7a3b25a"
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
git fetch origin "${POST_COMMIT_HASH}" || true
git checkout --detach "${POST_COMMIT_HASH}"
python -m pip install -U pip setuptools wheel
python -m pip install .
python -m pip install -U pytest-benchmark
cd /
python - <<'PY'
import seaborn as sns
import matplotlib.pyplot as plt
import numpy as np
print("POST seaborn version:", sns.__version__)
x = np.random.randn(100)
y = np.random.randn(100)
sns.lineplot(x=x, y=y)
plt.close("all")
print("POST sanity OK")
PY
echo "===> seaborn POST sources installed (rev: ${POST_COMMIT_HASH})"
