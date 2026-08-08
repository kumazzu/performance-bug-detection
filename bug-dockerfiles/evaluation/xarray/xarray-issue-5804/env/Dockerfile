FROM perfbug/base:ubuntu22.04

# Xarray 源码构建本身纯 Python，但 IO/性能依赖会用到一些 C 库
RUN apt-get update && apt-get install -y --no-install-recommends \
    libhdf5-dev \
    libnetcdf-dev \
    libgmp-dev \
    libmpfr-dev \
    libmpc-dev \
    graphviz \
 && rm -rf /var/lib/apt/lists/*

SHELL ["/bin/bash", "-lc"]
ENV CONDA_HOME=/opt/miniconda
ENV PATH="${CONDA_HOME}/bin:${PATH}"
ARG PYTHON_VER=3.10
ARG ENV_NAME_PRE=xarray-pre
ARG ENV_NAME_POST=xarray-post
COPY env/setup_envs.sh /opt/tools/setup_envs.sh
RUN chmod +x /opt/tools/setup_envs.sh && \
    /opt/tools/setup_envs.sh

# 预先 clone 两份 Xarray 源码
RUN git clone https://github.com/pydata/xarray.git /xarray-pre && \
    git clone https://github.com/pydata/xarray.git /xarray-post

WORKDIR /
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
