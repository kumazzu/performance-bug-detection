#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate seaborn-post
python -c "import seaborn as sns, sys; print('seaborn(post)=', sns.__version__, 'python=', sys.version.split()[0])"
