#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate astropy-pre
python -c "import astropy, sys; print('astropy(pre)=', getattr(astropy, '__version__', 'UNKNOWN'), 'python=', sys.version.split()[0])"
