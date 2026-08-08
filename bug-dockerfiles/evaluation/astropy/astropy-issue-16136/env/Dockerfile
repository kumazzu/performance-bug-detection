FROM perfbug/base:ubuntu22.04

# Astropy 源码构建常见系统 C 库
RUN apt-get update && apt-get install -y --no-install-recommends \
    libcfitsio-dev \
    wcslib-dev \
    libexpat1-dev \
    graphviz \
 && rm -rf /var/lib/apt/lists/*

SHELL ["/bin/bash", "-lc"]
ENV CONDA_HOME=/opt/miniconda
ENV PATH="${CONDA_HOME}/bin:${PATH}"
ARG PYTHON_VER=3.11
ARG ENV_NAME_PRE=astropy-pre
ARG ENV_NAME_POST=astropy-post
COPY env/setup_envs.sh /opt/tools/setup_envs.sh
RUN chmod +x /opt/tools/setup_envs.sh && \
    /opt/tools/setup_envs.sh
# 预先 clone 两份 Astropy 源码
RUN git clone https://github.com/astropy/astropy.git /astropy-pre && \
    git clone https://github.com/astropy/astropy.git /astropy-post
WORKDIR /
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
