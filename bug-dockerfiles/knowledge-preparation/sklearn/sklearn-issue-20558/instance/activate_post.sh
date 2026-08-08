#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate sklearn-post
python -c "import sklearn, sys; print('sklearn(post)=', sklearn.__version__, 'python=', sys.version.split()[0])"
