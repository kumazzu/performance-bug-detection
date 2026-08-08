#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate pandas-post
python -c "import pandas as pd, sys; print('pandas(post)=', pd.__version__, 'python=', sys.version.split()[0])"
