# Prompt construction

Install `requirements.txt`. Model steps need `OPENAI_API_KEY` and `OPENAI_BASE_URL`.

From the repository root:

```bash
python3 prompt-construction/method-level/extract_fse_taxonomy_overlap.py
python3 prompt-construction/method-level/insert_symptom_rootcause_into_auditor.py
python3 prompt-construction/method-level/insert_bug_pattern_samples_into_auditor.py

python3 prompt-construction/file-level/mine_file_level_keywords.py
python3 prompt-construction/file-level/build_file_auditor_step1_system.py
python3 prompt-construction/file-level/insert_astropy_sympy_xarray_into_auditor.py

python3 prompt-construction/class-level/mine_class_level_keywords.py
python3 prompt-construction/class-level/build_file_auditor_step2_system.py
python3 prompt-construction/class-level/insert_astropy_sympy_xarray_into_auditor.py

python3 prompt-construction/ranker/build_ranker_system_prompt.py
python3 prompt-construction/tester/build_tester_intents_and_tests.py
python3 prompt-construction/verify/build_verify_priors.py
python3 prompt-construction/verify/render_verify_prompt_from_cache.py
python3 prompt-construction/verify-ranker/build_verify_ranker_system_prompt.py
```

Buggy-method labels are in `labels/`. Buggy method types are in `prompt-construction/buggy-method-types/`. Other optional inputs go under `prompt-construction/local-inputs/`: `repos/`, `artifacts/`, `bug-reports/`.
