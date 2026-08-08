#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate scipy-post
python -c "import scipy, sys; print('scipy(post)=', scipy.__version__, 'python=', sys.version.split()[0])"
