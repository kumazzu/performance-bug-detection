#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate sympy-post
python -c "import sympy, sys; print('sympy(post)=', getattr(sympy, '__version__', 'UNKNOWN'), 'python=', sys.version.split()[0])"
