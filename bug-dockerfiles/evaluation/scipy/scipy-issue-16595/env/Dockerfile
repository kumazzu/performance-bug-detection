FROM perfbug/base:ubuntu22.04

# SciPy 构建需要 Fortran + BLAS/LAPACK，这里在 env 层补上
RUN apt-get update && apt-get install -y --no-install-recommends \
    gfortran \
    libopenblas-dev \
    liblapack-dev \
 && rm -rf /var/lib/apt/lists/*

SHELL ["/bin/bash", "-lc"]
ENV CONDA_HOME=/opt/miniconda
ENV PATH="${CONDA_HOME}/bin:${PATH}"
ARG PYTHON_VER=3.10
ARG ENV_NAME_PRE=scipy-pre
ARG ENV_NAME_POST=scipy-post
COPY env/setup_envs.sh /opt/tools/setup_envs.sh
RUN chmod +x /opt/tools/setup_envs.sh && \
    /opt/tools/setup_envs.sh
# 预先 clone 两份 SciPy 源码，instance 层只负责 git fetch + checkout + install
RUN git clone https://github.com/scipy/scipy.git /scipy-pre && \
    git clone https://github.com/scipy/scipy.git /scipy-post
WORKDIR /
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
