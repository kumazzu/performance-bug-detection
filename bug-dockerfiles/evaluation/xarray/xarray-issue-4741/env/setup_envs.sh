#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
PYTHON_VER="${PYTHON_VER:-3.8}"
ENV_NAME_PRE="${ENV_NAME_PRE:-xarray-pre}"
ENV_NAME_POST="${ENV_NAME_POST:-xarray-post}"

if [ ! -x "${CONDA_HOME}/bin/conda" ]; then
  for CAND in /opt/miniconda /opt/miniconda3 /opt/conda; do
    if [ -x "${CAND}/bin/conda" ]; then
      CONDA_HOME="$CAND"
      break
    fi
  done
fi
if [ ! -x "${CONDA_HOME}/bin/conda" ]; then
  echo "conda not found under /opt/conda or /opt/miniconda*"; exit 127
fi

export PATH="${CONDA_HOME}/bin:$PATH"
source "${CONDA_HOME}/etc/profile.d/conda.sh"

for ENV_NAME in "${ENV_NAME_PRE}" "${ENV_NAME_POST}"; do
  if ! "${CONDA_HOME}/bin/conda" env list | awk '{print $1}' | grep -q "^${ENV_NAME}$"; then
    "${CONDA_HOME}/bin/conda" create -y -n "${ENV_NAME}" "python=${PYTHON_VER}"
  fi
  conda activate "${ENV_NAME}"

  python -m pip install -U pip "setuptools<70" wheel

  python -m pip install -U "numpy<2" pandas packaging

  python -m pip install -U "dask[array]>=2022.1.0,<2024.0.0" "distributed>=2022.1.0,<2024.0.0" bottleneck numpy-groupies flox

  python -m pip install -U netCDF4 h5netcdf h5py zarr cftime fsspec pooch

  python -m pip install -U pytest pytest-benchmark pytest-memray memray pytest-xdist

  python -m pip install -U ipython jupyter matplotlib memory-profiler

  conda deactivate
done

echo "===> Conda envs [${ENV_NAME_PRE}] & [${ENV_NAME_POST}] prepared (python=${PYTHON_VER})"
