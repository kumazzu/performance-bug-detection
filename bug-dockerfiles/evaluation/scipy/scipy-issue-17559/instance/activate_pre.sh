#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate scipy-pre
python -c "import scipy, sys; print('scipy(pre)=', scipy.__version__, 'python=', sys.version.split()[0])"
