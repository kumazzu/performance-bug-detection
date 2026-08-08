#!/usr/bin/env bash
set -euo pipefail

CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_POST:-xarray-post}"
SRC_DIR="${SRC_DIR_POST:-/xarray-post}"
REPO_URL="https://github.com/pydata/xarray.git"
POST_COMMIT_HASH="1d0fbe6fe36d5e8a650d416cce85e7994b32e796"  # 占位，后面会被脚本替换成 JSON 里的实际 hash/tag

export PATH="${CONDA_HOME}/bin:$PATH"
source "${CONDA_HOME}/etc/profile.d/conda.sh"
conda activate "${ENV_NAME}"

pin_runtime_stack() {
  local py_mm
  py_mm="$(python - <<'PY'
import sys
print(f"{sys.version_info[0]}.{sys.version_info[1]}")
PY
)"

  local numpy_pin pandas_pin
  case "${py_mm}" in
    3.8|3.9)
      numpy_pin="numpy==1.21.6"
      pandas_pin="pandas==1.3.5"
      ;;
    3.10)
      numpy_pin="numpy==1.23.5"
      pandas_pin="pandas==1.5.3"
      ;;
    *)
      numpy_pin="numpy<2"
      pandas_pin="pandas<2"
      ;;
  esac

  echo "[xarray-post] Pin runtime stack for Python ${py_mm}: ${numpy_pin} ${pandas_pin}"
  python -m pip install --no-cache-dir "${numpy_pin}" "${pandas_pin}"
}

install_pandas_panel_shim() {
  python - <<'PY'
import pathlib
import sysconfig
import textwrap

purelib = pathlib.Path(sysconfig.get_paths()["purelib"])
target = purelib / "sitecustomize.py"

content = textwrap.dedent("""\
try:
    import pandas as _pd
    if not hasattr(_pd, "Panel"):
        _pd.Panel = _pd.DataFrame
except Exception:
    pass
""")

target.write_text(content, encoding="utf-8")
print("[xarray-post] Wrote pandas Panel compatibility shim to", target)
PY
}

mkdir -p "$(dirname "$SRC_DIR")"
if [ ! -d "$SRC_DIR/.git" ]; then
  git clone --no-checkout "$REPO_URL" "$SRC_DIR"
fi

cd "$SRC_DIR"
git fetch --tags origin
git checkout --detach "${POST_COMMIT_HASH}"
git submodule update --init --recursive || true

python -m pip install -U "pip<25" "setuptools<70" "wheel<0.46"

pin_runtime_stack
install_pandas_panel_shim

if ! python -m pip install . --no-build-isolation --no-deps; then
  echo "[xarray-post] First install attempt failed, retrying with editable install ..."
  python -m pip install -e . --no-build-isolation --no-deps
fi

install_pandas_panel_shim

cd /

if [ "${RUN_XARRAY_POST_SANITY:-0}" = "1" ]; then
python - <<'PY'
import sys
import traceback

try:
    import xarray as xr
    import numpy as np
    import pandas as pd

    print("xarray version:", getattr(xr, "__version__", "UNKNOWN"))
    print("numpy version:", np.__version__)
    print("pandas version:", pd.__version__)
    print("has pandas.Panel:", hasattr(pd, "Panel"))

    x = np.arange(10)
    y = np.arange(10)

    arr = xr.DataArray(
        np.random.RandomState(0).rand(10, 10),
        coords={"x": x, "y": y},
        dims=("x", "y"),
    )
    ds = xr.Dataset({"foo": arr})

    out = ds.mean(dim="x")
    print("sanity ds.mean(dim='x') shape:", out["foo"].shape)

    gb = ds.groupby("x")
    gb_mean = gb.mean(dim="y")

    print("sanity groupby mean dims:", gb_mean["foo"].dims)
    print("sanity groupby mean shape:", gb_mean["foo"].shape)

except Exception as e:
    print("POST sanity FAILED (fatal):", e)
    traceback.print_exc()
    sys.exit(1)
PY
else
  echo "[xarray-post] Skip post sanity during image build (RUN_XARRAY_POST_SANITY=0)"
fi

echo "===> xarray POST sources installed (commit: ${POST_COMMIT_HASH})"