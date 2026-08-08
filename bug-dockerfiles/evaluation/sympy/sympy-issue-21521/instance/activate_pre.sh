#!/usr/bin/env bash
source /opt/miniconda/etc/profile.d/conda.sh
conda activate sympy-pre
python -c "import sympy, sys; print('sympy(pre)=', getattr(sympy, '__version__', 'UNKNOWN'), 'python=', sys.version.split()[0])"
