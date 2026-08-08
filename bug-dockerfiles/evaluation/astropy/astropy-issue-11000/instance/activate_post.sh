#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate astropy-post
python -c "import astropy, sys; print('astropy(post)=', getattr(astropy, '__version__', 'UNKNOWN'), 'python=', sys.version.split()[0])"
