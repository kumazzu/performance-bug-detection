FROM perfbug/base:ubuntu22.04
SHELL ["/bin/bash", "-lc"]
ENV CONDA_HOME=/opt/miniconda
ENV PATH="${CONDA_HOME}/bin:${PATH}"
ARG PYTHON_VER=3.10
ARG ENV_NAME_PRE=sklearn-pre
ARG ENV_NAME_POST=sklearn-post
COPY env/setup_envs.sh /opt/tools/setup_envs.sh
RUN chmod +x /opt/tools/setup_envs.sh && \
    /opt/tools/setup_envs.sh
WORKDIR /
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
