#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
PYTHON_VER="${PYTHON_VER:-3.8}"
ENV_NAME_PRE="${ENV_NAME_PRE:-astropy-pre}"
ENV_NAME_POST="${ENV_NAME_POST:-astropy-post}"

if [ ! -x "${CONDA_HOME}/bin/conda" ]; then
  for CAND in /opt/miniconda /opt/miniconda3 /opt/conda; do
    if [ -x "${CAND}/bin/conda" ]; then
      CONDA_HOME="$CAND"
      break
    fi
  done
fi
if [ ! -x "${CONDA_HOME}/bin/conda" ]; then
  echo "conda not found under /opt/conda or /opt/miniconda*"; exit 127
fi

export PATH="${CONDA_HOME}/bin:$PATH"
source "${CONDA_HOME}/etc/profile.d/conda.sh"

for ENV_NAME in "${ENV_NAME_PRE}" "${ENV_NAME_POST}"; do
  if ! "${CONDA_HOME}/bin/conda" env list | awk '{print $1}' | grep -q "^${ENV_NAME}$"; then
    "${CONDA_HOME}/bin/conda" create -y -n "${ENV_NAME}" "python=${PYTHON_VER}"
  fi
  conda activate "${ENV_NAME}"

  python -m pip install -U pip "setuptools<69" wheel

  python -m pip install -U "Cython<3" "jinja2>=2.7"
  python -m pip install -U pytest pytest-benchmark pytest-memray
  python -m pip install -U memray

  NUMPY_SPEC="numpy<2"
  case "${PYTHON_VER}" in
    3.8) NUMPY_SPEC="numpy>=1.17,<2" ;;
    3.9) NUMPY_SPEC="numpy>=1.19,<2" ;;
    3.10) NUMPY_SPEC="numpy>=1.21,<2" ;;
    3.11) NUMPY_SPEC="numpy>=1.24,<2" ;;
  esac

  python -m pip install -U \
    "${NUMPY_SPEC}" \
    pyerfa PyYAML packaging \
    scipy \
    matplotlib \
    pandas \
    h5py \
    bottleneck \
    jplephem \
    pytz \
    beautifulsoup4 html5lib bleach \
    asdf-astropy \
    pytest-astropy pytest-xdist \
    extension-helpers

  conda deactivate
done

echo "===> Conda envs [${ENV_NAME_PRE}] & [${ENV_NAME_POST}] prepared (python=${PYTHON_VER})"
