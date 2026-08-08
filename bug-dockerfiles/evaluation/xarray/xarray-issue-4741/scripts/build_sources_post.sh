#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_POST:-xarray-post}"
SRC_DIR="${SRC_DIR_POST:-/xarray-post}"
REPO_URL="https://github.com/pydata/xarray.git"
POST_COMMIT_HASH="7298df0c05168896a9813249b54a2d11f35cfa8f"  # 占位，后面会被脚本替换成 JSON 里的实际 hash/tag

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

if ! python -m pip install . --no-build-isolation; then
  echo "[xarray-post] First build attempt failed, retrying with isolated PEP 517 build ..."
  python -m pip install .
fi

cd /
python - <<'PY'
import sys
import traceback
import subprocess

if sys.version_info[:2] == (3, 9):
    target = ["pandas==1.3.5", "numpy==1.21.4", "flox>=0.4,<0.7"]
    print("[POST] Python 3.9 detected, pinning:", " ".join(target))
    subprocess.check_call([sys.executable, "-m", "pip", "install", *target])

try:
    import xarray as xr
    import numpy as np
    import pandas as pd

    print("xarray version:", getattr(xr, "__version__", "UNKNOWN"))
    print("numpy version:", np.__version__)
    print("pandas version:", pd.__version__)

    x = np.arange(10)
    y = np.arange(10)

    arr = xr.DataArray(
        np.random.rand(10, 10),
        coords={"x": x, "y": y},
        dims=("x", "y"),
    )
    ds = xr.Dataset({"foo": arr})

    out = ds.mean(dim="x")
    print("sanity ds.mean(dim='x') shape:", out["foo"].shape)

    gb = ds.groupby("x")          # 注意：按 coordinate 分组
    gb_mean = gb.mean(dim="y")    # 显式说明沿哪个维度约简

    print("sanity groupby mean dims:", gb_mean["foo"].dims)
    print("sanity groupby mean shape:", gb_mean["foo"].shape)

except Exception as e:
    print("POST sanity FAILED (fatal):", e)
    traceback.print_exc()
    sys.exit(1)
PY

echo "===> xarray POST sources installed (commit: ${POST_COMMIT_HASH})"
