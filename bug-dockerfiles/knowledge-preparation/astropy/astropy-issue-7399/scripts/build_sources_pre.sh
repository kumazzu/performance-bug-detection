#!/usr/bin/env bash
set -euo pipefail

CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_PRE:-astropy-pre}"
SRC_DIR="${SRC_DIR_PRE:-/astropy-pre}"
REPO_URL="https://github.com/astropy/astropy.git"
BUG_COMMIT_HASH="74a8c7a22dbcbcb18945d521dd0c77de787ce43a"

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

python -m pip install -U "pip<25" "setuptools<69" "wheel<0.46"
python -m pip install -U "Cython<3" "jinja2>=2.7,<3.2" extension-helpers
python -m pip install -U "numpy>=1.17,<1.23" "PyYAML>=6" "packaging>=22,<25"

if ! python -m pip install . --no-build-isolation --no-deps; then
  echo "[astropy-pre] First build attempt failed, retrying with refreshed but still legacy-compatible toolchain ..."
  python -m pip install -U \
    "pip<25" \
    "setuptools>=65,<69" \
    "wheel>=0.41,<0.46" \
    "Cython<3" \
    "jinja2>=2.7,<3.2" \
    extension-helpers \
    "numpy>=1.17,<1.23" \
    "PyYAML>=6" \
    "packaging>=22,<25"

  if ! python -m pip install . --no-build-isolation --no-deps; then
    echo "[astropy-pre] Second build attempt failed, falling back to editable install ..."
    python -m pip install -e . --no-build-isolation --no-deps
  fi
fi

cd /

if [ "${RUN_ASTROPY_PRE_SANITY:-1}" = "1" ]; then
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
else
  echo "[astropy-pre] Skip pre sanity import (RUN_ASTROPY_PRE_SANITY=0)"
fi

echo "===> astropy PRE sources installed (commit: ${BUG_COMMIT_HASH})"