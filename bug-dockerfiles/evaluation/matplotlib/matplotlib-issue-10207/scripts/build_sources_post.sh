#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_POST:-matplotlib-post}"
SRC_DIR="${SRC_DIR_POST:-/matplotlib-post}"
REPO_URL="https://github.com/matplotlib/matplotlib.git"
POST_COMMIT_HASH="d7563cd16e71486aa85fd6acc028739fa35bee0e"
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
python -m pip install "numpy>=1.18,<1.24"
python -m pip install ninja meson-python
python -m pip install .
python -m pip install -U pytest-benchmark
cd /
python - <<'PY'
import matplotlib
import matplotlib.pyplot as plt
print("POST matplotlib version:", matplotlib.__version__)
fig, ax = plt.subplots()
ax.plot([0, 1], [0, 1])
fig.canvas.draw()
print("POST sanity OK")
PY
echo "===> matplotlib POST sources installed (rev: ${POST_COMMIT_HASH})"
