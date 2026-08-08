#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate xarray-post
python -c "import xarray, sys; print('xarray(post)=', getattr(xarray, '__version__', 'UNKNOWN'), 'python=', sys.version.split()[0])"
