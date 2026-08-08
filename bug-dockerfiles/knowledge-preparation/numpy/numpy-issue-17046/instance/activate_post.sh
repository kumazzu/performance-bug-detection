#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate numpy-post
python -c "import numpy as np, sys; print('numpy(post)=', np.__version__, 'python=', sys.version.split()[0])"
