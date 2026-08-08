FROM perfbug/base:ubuntu22.04
SHELL ["/bin/bash", "-lc"]
ENV CONDA_HOME=/opt/miniconda
ENV PATH="${CONDA_HOME}/bin:${PATH}"
ARG PYTHON_VER=3.10
ARG ENV_NAME_PRE=numpy-pre
ARG ENV_NAME_POST=numpy-post
COPY env/setup_envs.sh /opt/tools/setup_envs.sh
RUN chmod +x /opt/tools/setup_envs.sh && \
    /opt/tools/setup_envs.sh
# 预先 clone 两份 NumPy 源码，instance 层只负责 git fetch + checkout + install
RUN git clone https://github.com/numpy/numpy.git /numpy-pre && \
    git clone https://github.com/numpy/numpy.git /numpy-post
WORKDIR /
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
