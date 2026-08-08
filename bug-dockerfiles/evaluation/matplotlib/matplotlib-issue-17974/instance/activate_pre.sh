#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate matplotlib-pre
python -c "import matplotlib, sys; print('matplotlib(pre)=', matplotlib.__version__, 'python=', sys.version.split()[0])"
