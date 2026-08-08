#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_POST:-astropy-post}"
SRC_DIR="${SRC_DIR_POST:-/astropy-post}"
REPO_URL="https://github.com/astropy/astropy.git"
POST_COMMIT_HASH="954300c11198c46c5f364b1947534294bca88ca3"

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
git checkout --detach "$POST_COMMIT_HASH"

git submodule update --init --recursive || true

python -m pip install -U pip "setuptools<69" wheel extension-helpers
python -m pip install -U "Cython<3" "jinja2>=2.7"

python -m pip install -U "numpy>=1.17,<1.23" "pyerfa>=2.0.1.1" "PyYAML>=6" "packaging>=22"  "matplotlib>=3.3,<3.8"

if ! python -m pip install . --no-build-isolation; then
  echo "[astropy-post] First build attempt failed, retrying with newer toolchain (still setuptools<69) ..."
  python -m pip install -U "Cython>=3.0.6" "setuptools>=65,<69" "wheel>=0.41" "pip>=23" extension-helpers
  python -m pip install -U "numpy>=1.25,<2" "pyerfa>=2.0.1.1" "PyYAML>=6" "packaging>=22"
  if ! python -m pip install . --no-build-isolation; then
    echo "[astropy-post] Second build attempt failed, falling back to isolated PEP 517 build ..."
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
import subprocess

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
    try:
        sanity_check_coords()
    except Exception as inner:
        if isinstance(inner, AttributeError) and "asscalar" in str(inner):
            print("[astropy-post] Detected missing np.asscalar, downgrading numpy to <1.22 and retrying sanity ...")
            try:
                subprocess.check_call(
                    [sys.executable, "-m", "pip", "install", "numpy>=1.17,<1.22"]
                )
                import numpy as _np2
                importlib.reload(_np2)
                print("POST numpy version after downgrade:", _np2.__version__)

                sanity_check_coords()
            except Exception as inner2:
                print("POST sanity (coords) FAILED after numpy downgrade (fatal):", inner2)
                traceback.print_exc()
                sys.exit(1)
        else:
            print("POST sanity (coords) FAILED (fatal):", inner)
            traceback.print_exc()
            sys.exit(1)
except Exception as e:
    print("POST sanity import FAILED (fatal):", e)
    traceback.print_exc()
    sys.exit(1)
PY
echo "===> astropy POST sources installed (commit: ${POST_COMMIT_HASH})"
