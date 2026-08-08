FROM perfbug/matplotlib-env:matplotlibpy310
SHELL ["/bin/bash", "-lc"]
ENV CONDA_HOME=/opt/miniconda
ENV PATH="${CONDA_HOME}/bin:${PATH}"
COPY scripts/build_sources_pre.sh  /opt/tools/build_sources_pre.sh
COPY scripts/build_sources_post.sh /opt/tools/build_sources_post.sh
RUN chmod +x /opt/tools/build_sources_pre.sh /opt/tools/build_sources_post.sh
RUN /opt/tools/build_sources_pre.sh 
RUN /opt/tools/build_sources_post.sh
COPY instance/activate_pre.sh  /usr/local/bin/activate_pre.sh
COPY instance/activate_post.sh /usr/local/bin/activate_post.sh
RUN chmod +x /usr/local/bin/activate_pre.sh
RUN chmod +x /usr/local/bin/activate_post.sh

# 坑壁网速
RUN for i in 1 2 3; do       apt-get update && apt-get install -y --no-install-recommends ffmpeg && break || sleep 5;     done && rm -rf /var/lib/apt/lists/*

WORKDIR /matplotlib-pre
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
