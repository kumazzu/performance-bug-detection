# Repository-Level Performance Bug Detection

This repository currently releases **255 real-world performance bugs** from Python libraries:

- **141** performance bugs for knowledge preparation (`dataset/knowledge-preparation/`)
- **114** performance bugs for evaluation (`dataset/evaluation/`)

Each performance bug includes the issue report, fix commit, and related metadata. Dockerfiles for reproducing each performance bug are under `bug-dockerfiles/`, with the same layout.

## Build Docker images

Dockerfiles are already generated. To build images for a library (e.g. pandas performance bugs for evaluation):

```bash
cd bug-dockerfiles/evaluation/pandas
python3 build_images.py
```

Replace `evaluation` with `knowledge-preparation`, and `pandas` with another library directory (`numpy`, `scipy`, `sklearn`, etc.) as needed.

To regenerate Dockerfiles from the dataset JSON before building:

```bash
cd bug-dockerfiles/evaluation/pandas
python3 generate_dockerfiles.py
python3 build_images.py
```
