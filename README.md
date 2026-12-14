# Repository-Level Performance Bug Detection

255 real-world performance bugs from Python libraries. Each record includes the issue report, the fix PR, and related metadata.

- 141 bugs: `dataset/knowledge-preparation/`
- 114 bugs: `dataset/evaluation/`

## Build Docker images

```bash
cd bug-dockerfiles/evaluation/pandas
python3 build_images.py
```

Use `knowledge-preparation` instead of `evaluation`, and `numpy`, `scipy`, `sklearn`, or another library directory instead of `pandas`. The scikit-learn directory is named `sklearn`.

Regenerate Dockerfiles from the dataset JSON, then build:

```bash
cd bug-dockerfiles/evaluation/pandas
python3 generate_dockerfiles.py
python3 build_images.py
```

## Build prompts

Install `requirements.txt`. Model steps need `OPENAI_API_KEY` and `OPENAI_BASE_URL`.

```bash
python3 prompt-construction/method-level/extract_fse_taxonomy_overlap.py
python3 prompt-construction/method-level/insert_symptom_rootcause_into_auditor.py
```

Other commands are in `prompt-construction/README.md`.
