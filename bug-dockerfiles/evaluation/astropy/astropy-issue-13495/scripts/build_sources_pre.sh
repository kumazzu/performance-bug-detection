#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_PRE:-astropy-pre}"
SRC_DIR="${SRC_DIR_PRE:-/astropy-pre}"
REPO_URL="https://github.com/astropy/astropy.git"
BUG_COMMIT_HASH="17d6397f83a03a76b412533f3a561f86ca857b9f"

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
                "version = '0.0.0'\n"
                "major = minor = micro = 0\n"
                "release = True\n",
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
