#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_PRE:-sympy-pre}"
SRC_DIR="${SRC_DIR_PRE:-/sympy-pre}"
REPO_URL="https://github.com/sympy/sympy.git"
BUG_COMMIT_HASH="aaaad08ecb5377c5b175e1a007dfe70079978d4f"  # 占位，后面会被脚本替换成 JSON 里的实际 hash/tag

export PATH="${CONDA_HOME}/bin:$PATH"
source "${CONDA_HOME}/etc/profile.d/conda.sh"
conda activate "${ENV_NAME}"

mkdir -p "$(dirname "$SRC_DIR")"
if [ ! -d "$SRC_DIR/.git" ]; then
  git clone --no-checkout "$REPO_URL" "$SRC_DIR"
fi

cd "$SRC_DIR"
git fetch --tags origin
git checkout --detach "${BUG_COMMIT_HASH}"
git submodule update --init --recursive || true

python -m pip install -U pip "setuptools<70" wheel
python -m pip install -U mpmath

if ! python -m pip install . --no-build-isolation; then
  echo "[sympy-pre] First build attempt failed, retrying with isolated PEP 517 build ..."
  python -m pip install .
fi

cd /
python - <<'PY'
import sys
import traceback

try:
    import sympy as sp
    from sympy import symbols, sin, integrate, prime

    print("PRE sympy version:", getattr(sp, "__version__", "UNKNOWN"))

    x = symbols('x')
    expr = integrate(sin(x)**2, (x, 0, sp.pi))
    print("PRE sanity integral ∫₀^π sin²(x) dx =", expr)

    p = prime(1000)
    print("PRE sanity prime(1000) =", p)

except Exception as e:
    print("PRE sanity FAILED (fatal):", e)
    traceback.print_exc()
    sys.exit(1)
PY

echo "===> sympy PRE sources installed (commit: ${BUG_COMMIT_HASH})"
