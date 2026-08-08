#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate matplotlib-post
python -c "import matplotlib, sys; print('matplotlib(post)=', matplotlib.__version__, 'python=', sys.version.split()[0])"
