FROM perfbug/base:ubuntu22.04

# SymPy 源码构建几乎全 Python，只需要少量 C 库支撑 gmpy2 / graphviz 等
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgmp-dev \
    libmpfr-dev \
    libmpc-dev \
    graphviz \
 && rm -rf /var/lib/apt/lists/*

SHELL ["/bin/bash", "-lc"]
ENV CONDA_HOME=/opt/miniconda
ENV PATH="${CONDA_HOME}/bin:${PATH}"
ARG PYTHON_VER=3.10
ARG ENV_NAME_PRE=sympy-pre
ARG ENV_NAME_POST=sympy-post
COPY env/setup_envs.sh /opt/tools/setup_envs.sh
RUN chmod +x /opt/tools/setup_envs.sh && \
    /opt/tools/setup_envs.sh

# 预先 clone 两份 SymPy 源码
RUN git clone https://github.com/sympy/sympy.git /sympy-pre && \
    git clone https://github.com/sympy/sympy.git /sympy-post

WORKDIR /
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
