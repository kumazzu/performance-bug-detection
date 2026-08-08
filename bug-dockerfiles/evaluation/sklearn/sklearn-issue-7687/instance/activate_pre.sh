#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate sklearn-pre
python -c "import sklearn, sys; print('sklearn(pre)=', sklearn.__version__, 'python=', sys.version.split()[0])"
