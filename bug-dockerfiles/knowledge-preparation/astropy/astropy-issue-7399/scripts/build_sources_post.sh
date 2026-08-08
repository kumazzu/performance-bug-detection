#!/usr/bin/env bash
set -euo pipefail

CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_POST:-astropy-post}"
SRC_DIR="${SRC_DIR_POST:-/astropy-post}"
REPO_URL="https://github.com/astropy/astropy.git"
POST_COMMIT_HASH="2029feccd5e3803ac8666f1d1bc79e3c29f78d89"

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
git checkout --detach "${POST_COMMIT_HASH}"

git submodule update --init --recursive || true

python -m pip install -U "pip<25" "setuptools<69" "wheel<0.46"
python -m pip install -U "Cython<3" "jinja2>=2.7,<3.2" extension-helpers
python -m pip install -U "numpy>=1.17,<1.23" "PyYAML>=6" "packaging>=22,<25"

if ! python -m pip install . --no-build-isolation --no-deps; then
  echo "[astropy-post] First build attempt failed, retrying with refreshed but still legacy-compatible toolchain ..."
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
    echo "[astropy-post] Second build attempt failed, falling back to editable install ..."
    python -m pip install -e . --no-build-isolation --no-deps
  fi
fi

cd /

if [ "${RUN_ASTROPY_POST_SANITY:-0}" = "1" ]; then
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
            print("[astropy-post] Created fallback astropy/version.py at", ver_file)

        importlib.invalidate_caches()
        import astropy  # noqa: E401
        import numpy as np  # noqa: E401
        return astropy, np, True

def sanity_check_coords():
    from astropy.coordinates import SkyCoord
    from astropy import units as u
    c = SkyCoord(1*u.deg, 2*u.deg, frame="icrs")
    print("POST sanity coord:", c.to_string())

try:
    astropy, np, patched = ensure_astropy()
    tag = "PATCHED" if patched else "OK"
    print(f"POST astropy import {tag}")
    print("POST astropy version:", getattr(astropy, "__version__", "UNKNOWN"))
    print("POST numpy version:", np.__version__)
    sanity_check_coords()
except Exception as e:
    print("POST sanity import FAILED (fatal):", e)
    traceback.print_exc()
    sys.exit(1)
PY
else
  echo "[astropy-post] Skip post sanity import during image build (RUN_ASTROPY_POST_SANITY=0)"
fi

echo "===> astropy POST sources installed (commit: ${POST_COMMIT_HASH})"