#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_POST:-sympy-post}"
SRC_DIR="${SRC_DIR_POST:-/sympy-post}"
REPO_URL="https://github.com/sympy/sympy.git"
POST_COMMIT_HASH="0c7848b1349a24a9b7eaffb76a37a5e9243d0645"  # 占位，后面会被脚本替换成 JSON 里的实际 hash/tag

export PATH="${CONDA_HOME}/bin:$PATH"
source "${CONDA_HOME}/etc/profile.d/conda.sh"
conda activate "${ENV_NAME}"

mkdir -p "$(dirname "$SRC_DIR")"
if [ ! -d "$SRC_DIR/.git" ]; then
  git clone --no-checkout "$REPO_URL" "$SRC_DIR"
fi

cd "$SRC_DIR"
git fetch --tags origin
git checkout --detach "$POST_COMMIT_HASH"
git submodule update --init --recursive || true

python -m pip install -U pip "setuptools<70" wheel
python -m pip install -U mpmath

if ! python -m pip install . --no-build-isolation; then
  echo "[sympy-post] First build attempt failed, retrying with isolated PEP 517 build ..."
  python -m pip install .
fi

cd /
python - <<'PY'
import sys
import traceback

try:
    import sympy as sp
    from sympy import symbols, sin, integrate, prime

    print("POST sympy version:", getattr(sp, "__version__", "UNKNOWN"))

    x = symbols('x')
    expr = integrate(sin(x)**2, (x, 0, sp.pi))
    print("POST sanity integral ∫₀^π sin²(x) dx =", expr)

    p = prime(1000)
    print("POST sanity prime(1000) =", p)

except Exception as e:
    print("POST sanity FAILED (fatal):", e)
    traceback.print_exc()
    sys.exit(1)
PY

echo "===> sympy POST sources installed (commit: ${POST_COMMIT_HASH})"
