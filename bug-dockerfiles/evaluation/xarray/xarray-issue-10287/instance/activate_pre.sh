#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate xarray-pre
python -c "import xarray, sys; print('xarray(pre)=', getattr(xarray, '__version__', 'UNKNOWN'), 'python=', sys.version.split()[0])"
