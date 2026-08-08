#!/usr/bin/env bash
set -euo pipefail
CONDA_HOME="${CONDA_HOME:-/opt/miniconda}"
ENV_NAME="${ENV_NAME_PRE:-scipy-pre}"
SRC_DIR="${SRC_DIR_PRE:-/scipy-pre}"
REPO_URL="https://github.com/scipy/scipy.git"
BUG_COMMIT_HASH="6c1b431ccc341c5d0d5b38690c106116b61ca800"
export PATH="${CONDA_HOME}/bin:$PATH"
source "${CONDA_HOME}/etc/profile.d/conda.sh"
conda activate "${ENV_NAME}"

export SETUPTOOLS_USE_DISTUTILS=stdlib
python -m pip install -U --force-reinstall "setuptools<60" wheel

export CFLAGS="${CFLAGS:-} -Wno-error=array-bounds -Wno-error=maybe-uninitialized"
export CXXFLAGS="${CXXFLAGS:-} -Wno-error=array-bounds -Wno-error=maybe-uninitialized"
mkdir -p "$(dirname "$SRC_DIR")"
if [ ! -d "$SRC_DIR/.git" ]; then
  git clone --no-checkout "$REPO_URL" "$SRC_DIR"
fi
cd "$SRC_DIR"
git fetch --tags origin
git checkout --detach "${BUG_COMMIT_HASH}"

git submodule update --init --recursive

python - <<PY
import pathlib
import numpy

site_root = pathlib.Path(numpy.__file__).resolve().parent
root = site_root / "distutils"

p = root / "mingw32ccompiler.py"
if p.is_file():
    txt = p.read_text(encoding="utf-8")
    needle = "from distutils.msvccompiler import get_build_version as get_build_msvc_version"
    if needle in txt:
        txt = txt.replace(
            needle,
            "try:\n"
            "    from distutils.msvccompiler import get_build_version as get_build_msvc_version\n"
            "except ImportError:\n"
            "    def get_build_msvc_version():\n"
            "        return None\n"
        )
        p.write_text(txt, encoding="utf-8")

p2 = root / "msvccompiler.py"
if p2.is_file():
    txt2 = p2.read_text(encoding="utf-8")
    needle2 = "from distutils.msvccompiler import MSVCCompiler as _MSVCCompiler"
    if needle2 in txt2:
        txt2 = txt2.replace(
            needle2,
            "try:\n"
            "    from distutils.msvccompiler import MSVCCompiler as _MSVCCompiler\n"
            "except ImportError:\n"
            "    class _MSVCCompiler:  # dummy fallback for non-Windows builds\n"
            "        pass\n"
        )
        p2.write_text(txt2, encoding="utf-8")

p3 = root / "command" / "config_compiler.py"
if p3.is_file():
    txt3 = p3.read_text(encoding="utf-8")
    needle3 = "v = getattr(c, a)"
    if needle3 in txt3:
        txt3 = txt3.replace(needle3, "v = getattr(c, a, None)")
        p3.write_text(txt3, encoding="utf-8")

p4 = root / "command" / "build_ext.py"
if p4.is_file():
    txt4 = p4.read_text(encoding="utf-8")

    needle_f = "fcompiler = self._f90_compiler or self._f77_compiler"
    if needle_f in txt4:
        txt4 = txt4.replace(
            needle_f,
            "fcompiler = getattr(self, '_f90_compiler', None) or getattr(self, '_f77_compiler', None)"
        )

    needle_opt_a = "        if not getattr(self, 'disable_optimization', False) and not self.compiler_opt.is_cached():"
    needle_opt_b = "        if not self.disable_optimization and not self.compiler_opt.is_cached():"
    replacement_opt = (
        "        compiler_opt = getattr(self, 'compiler_opt', None)\n"
        "        if (not getattr(self, 'disable_optimization', False)) and compiler_opt is not None and not compiler_opt.is_cached():"
    )
    if needle_opt_a in txt4:
        txt4 = txt4.replace(needle_opt_a, replacement_opt)
    elif needle_opt_b in txt4:
        txt4 = txt4.replace(needle_opt_b, replacement_opt)

    needle_opt_c = "        if not self.disable_optimization:"
    if needle_opt_c in txt4:
        txt4 = txt4.replace(
            needle_opt_c,
            "        if not getattr(self, 'disable_optimization', False):"
        )

    needle_cxx = "        cxx_compiler = self._cxx_compiler"
    if needle_cxx in txt4:
        txt4 = txt4.replace(
            needle_cxx,
            "        cxx_compiler = getattr(self, '_cxx_compiler', self.compiler)"
        )

    needle_baseline = "        copt_baseline_flags = self.compiler_opt.cpu_baseline_flags()"
    if needle_baseline in txt4:
        txt4 = txt4.replace(
            needle_baseline,
            "        copt_baseline_flags = (getattr(getattr(self, 'compiler_opt', None), 'cpu_baseline_flags', lambda: [])())"
        )

    p4.write_text(txt4, encoding="utf-8")
PY

python - <<PY
import pathlib

root = pathlib.Path("${SRC_DIR}") / "numpy" / "distutils"

p = root / "mingw32ccompiler.py"
if p.is_file():
    txt = p.read_text(encoding="utf-8")
    needle = "from distutils.msvccompiler import get_build_version as get_build_msvc_version"
    if needle in txt:
        txt = txt.replace(
            needle,
            "try:\n"
            "    from distutils.msvccompiler import get_build_version as get_build_msvc_version\n"
            "except ImportError:\n"
            "    def get_build_msvc_version():\n"
            "        return None\n"
        )
        p.write_text(txt, encoding="utf-8")

p2 = root / "msvccompiler.py"
if p2.is_file():
    txt2 = p2.read_text(encoding="utf-8")
    needle2 = "from distutils.msvccompiler import MSVCCompiler as _MSVCCompiler"
    if needle2 in txt2:
        txt2 = txt2.replace(
            needle2,
            "try:\n"
            "    from distutils.msvccompiler import MSVCCompiler as _MSVCCompiler\n"
            "except ImportError:\n"
            "    class _MSVCCompiler:  # dummy fallback for non-Windows builds\n"
            "        pass\n"
        )
        p2.write_text(txt2, encoding="utf-8")

p3 = root / "command" / "config_compiler.py"
if p3.is_file():
    txt3 = p3.read_text(encoding="utf-8")
    needle3 = "v = getattr(c, a)"
    if needle3 in txt3:
        txt3 = txt3.replace(needle3, "v = getattr(c, a, None)")
        p3.write_text(txt3, encoding="utf-8")

p4 = root / "command" / "build_ext.py"
if p4.is_file():
    txt4 = p4.read_text(encoding="utf-8")

    needle_f = "fcompiler = self._f90_compiler or self._f77_compiler"
    if needle_f in txt4:
        txt4 = txt4.replace(
            needle_f,
            "fcompiler = getattr(self, '_f90_compiler', None) or getattr(self, '_f77_compiler', None)"
        )

    needle_opt_a = "        if not getattr(self, 'disable_optimization', False) and not self.compiler_opt.is_cached():"
    needle_opt_b = "        if not self.disable_optimization and not self.compiler_opt.is_cached():"
    replacement_opt = (
        "        compiler_opt = getattr(self, 'compiler_opt', None)\n"
        "        if (not getattr(self, 'disable_optimization', False)) and compiler_opt is not None and not compiler_opt.is_cached():"
    )
    if needle_opt_a in txt4:
        txt4 = txt4.replace(needle_opt_a, replacement_opt)
    elif needle_opt_b in txt4:
        txt4 = txt4.replace(needle_opt_b, replacement_opt)

    needle_opt_c = "        if not self.disable_optimization:"
    if needle_opt_c in txt4:
        txt4 = txt4.replace(
            needle_opt_c,
            "        if not getattr(self, 'disable_optimization', False):"
        )

    needle_cxx = "        cxx_compiler = self._cxx_compiler"
    if needle_cxx in txt4:
        txt4 = txt4.replace(
            needle_cxx,
            "        cxx_compiler = getattr(self, '_cxx_compiler', self.compiler)"
        )

    needle_baseline = "        copt_baseline_flags = self.compiler_opt.cpu_baseline_flags()"
    if needle_baseline in txt4:
        txt4 = txt4.replace(
            needle_baseline,
            "        copt_baseline_flags = (getattr(getattr(self, 'compiler_opt', None), 'cpu_baseline_flags', lambda: [])())"
        )

    p4.write_text(txt4, encoding="utf-8")
PY

if [ -d "branding" ]; then
  echo "Removing branding/ to avoid setuptools auto-discovery of multiple top-level packages"
  rm -rf branding
fi

python - <<PY
import pathlib

p = pathlib.Path("${SRC_DIR}") / "numpy" / "random" / "_generator.pyx"
if p.is_file():
    txt = p.read_text(encoding="utf-8")
    needle = "elif isinstance(size, (int, long, np.integer)):"
    if needle in txt:
        txt = txt.replace(needle, "elif isinstance(size, (int, np.integer)):")
        p.write_text(txt, encoding="utf-8")
PY

python - <<PY
import pathlib

p = pathlib.Path("${SRC_DIR}") / "scipy" / "fft" / "_pocketfft" / "setup.py"
if p.is_file():
    txt = p.read_text(encoding="utf-8")
    marker = "PERFBUG_PATCHED_CXX_COMPILER_FALLBACK"
    if marker not in txt:
        needle = "    cc = build_ext._cxx_compiler"
        if needle in txt:
            replacement = (
                "    try:\n"
                "        cc = build_ext._cxx_compiler\n"
                f"    except AttributeError:  # {marker}\n"
                "        from distutils.ccompiler import new_compiler\n"
                "        cc = new_compiler()\n"
                "        if hasattr(cc, 'initialize'):\n"
                "            cc.initialize()\n"
            )
            txt = txt.replace(needle, replacement)
            p.write_text(txt, encoding="utf-8")
PY

python -m pip install -U pip wheel
python -m pip install -U "Cython<3" meson-python

python -m pip install -U "ninja>=1.8.2" pythran
python -m pip install -U "cmake>=3.26" "pybind11>=2.13.1"

if [ -f "setup.py" ]; then
  if ! python -m pip install . --no-build-isolation; then
    echo "pip install . --no-build-isolation failed, falling back to 'python setup.py install'"
    python setup.py install
  fi
else
  echo "[scipy-pre] setup.py not found, using meson-python (pyproject) build"
  if ! python -m pip install . --no-build-isolation; then
    echo "[scipy-pre] meson/pyproject build failed, retrying with Cython>=3.0.6"
    python -m pip install -U "Cython>=3.0.6"
    python -m pip install -U pythran "cmake>=3.26" "pybind11>=2.13.1"
    python -m pip install . --no-build-isolation
  fi
fi

python -m pip install -U pytest-benchmark
cd /
python - <<'PY'
import scipy
import numpy as np
print("PRE scipy version:", scipy.__version__)
print("PRE numpy version:", np.__version__)
import scipy.linalg as la
a = la.norm(np.array([1.0, 2.0, 3.0]))
print("PRE sanity OK, norm:", a)
PY
echo "===> scipy PRE sources installed (commit: ${BUG_COMMIT_HASH})"
