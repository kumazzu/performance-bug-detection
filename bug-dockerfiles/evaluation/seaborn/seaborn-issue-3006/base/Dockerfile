FROM ubuntu:22.04
ENV DEBIAN_FRONTEND=noninteractive TZ=Etc/UTC
RUN apt-get update && apt-get install -y --no-install-recommends \
    bash ca-certificates curl wget git git-lfs \
    build-essential gcc g++ make pkg-config \
    libfreetype6-dev libpng-dev \
    tzdata locales sudo tini \
 && rm -rf /var/lib/apt/lists/*
RUN locale-gen en_US.UTF-8
ENV LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8
ARG CONDA_PREFIX=/opt/miniconda
ARG MINICONDA_SH=Miniconda3-latest-Linux-x86_64.sh
RUN curl -fsSL https://repo.anaconda.com/miniconda/${MINICONDA_SH} -o /tmp/${MINICONDA_SH} \
 && bash /tmp/${MINICONDA_SH} -b -p ${CONDA_PREFIX} \
 && rm -f /tmp/${MINICONDA_SH}
ENV PATH="${CONDA_PREFIX}/bin:${PATH}"
RUN conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/main && \
    conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/r  && \
    conda config --system --add channels defaults && \
    conda config --system --set channel_priority strict && \
    conda update -y conda && conda clean -afy
RUN printf '%s\n' \
 'eval "$('"${CONDA_PREFIX}"'/bin/conda shell.bash hook)"' \
 'conda activate base' \
 > /etc/profile.d/conda-hook.sh
RUN printf '\n' >> /etc/bash.bashrc \
 && printf 'eval "$(%s/bin/conda shell.bash hook)"\n' "${CONDA_PREFIX}" >> /etc/bash.bashrc \
 && printf 'conda activate base\n' >> /etc/bash.bashrc
ENV BASH_ENV=/etc/profile.d/conda-hook.sh
WORKDIR /
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
