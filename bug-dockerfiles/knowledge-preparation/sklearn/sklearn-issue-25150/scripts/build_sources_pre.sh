#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_PRE:-sklearn-pre}"
SRC_DIR="${SRC_DIR_PRE:-/sklearn-pre}"
REPO_URL="https://github.com/scikit-learn/scikit-learn.git"
BUG_COMMIT_HASH="bd1d1657898a2f301f76ac3ca2c50c6c4540c602"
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
m = re.search(r"__version__\s*=\s*['\"]([0-9]+\.[0-9]+)", text)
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

python -m pip install \
  "pip<25.0" \
  "setuptools<60" \
  "wheel<0.38"

if python -c "import importlib; importlib.import_module('distutils')" 2>/dev/null; then
  echo "distutils module is available."
else
  echo "distutils module not found in stdlib, trying to install 'setuptools' shim (already pinned) ..."
fi

python -m pip install \
  "$NUMPY_SPEC" \
  "$CYTHON_SPEC" \
  "$PANDAS_SPEC" \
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
