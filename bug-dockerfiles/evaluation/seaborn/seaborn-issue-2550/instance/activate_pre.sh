#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate seaborn-pre
python -c "import seaborn as sns, sys; print('seaborn(pre)=', sns.__version__, 'python=', sys.version.split()[0])"
