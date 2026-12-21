#!/usr/bin/env bash
# Run the C and Python suites on Debian without installing system packages.
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
for mount in /tmp /dev/shm; do
    if [[ $(findmnt -no FSTYPE -T "$mount") != tmpfs ]]; then
        echo "Expected tmpfs at $mount. Refusing to run on disk." >&2
        exit 1
    fi
done
if findmnt -no OPTIONS -T /tmp | grep -qw noexec; then
    echo "The test binaries require an executable /tmp." >&2
    exit 1
fi

work=$(mktemp -d /tmp/bb-tests.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
export HOME="$work" TMPDIR="$work" TMUX_TMPDIR="$work"
export PYTHONNOUSERSITE=1 MPLBACKEND=Agg BB_REQUIRE_PLOTTING=1
unset BB_EXT4_DIR PYTHONPATH PYTEST_ADDOPTS
python3 -c 'import pytest'

# Keep build outputs and pytest discovery separate from downloaded packages.
mkdir -p "$work/src/results"
cp -R .github Makefile README.md include src tests scripts chaos analysis docs fuzz "$work/src/"
cp results/{eval_summary.csv,eval_summary_v2.csv,plot_data.json} "$work/src/results/"
cd "$work"

# Debian minimal images can include pytest without pip or venv.
# Keep unrelated system packages out of pip's dependency checks.
if python3 -m pip --version >/dev/null 2>&1; then
    pip_cmd=(python3 -m pip)
else
    pip_cmd=(python3 -S -m pip)
    apt-get download python3-pip-whl
    dpkg-deb -x python3-pip-whl*.deb bootstrap
    wheels=("$work"/bootstrap/usr/share/python-wheels/pip-*.whl)
    export PYTHONPATH="${wheels[0]}"
fi
"${pip_cmd[@]}" install --disable-pip-version-check --no-cache-dir --only-binary=:all: \
    --target "$work/packages" -r src/analysis/requirements.txt --quiet
export PYTHONPATH="$work/packages"
python3 -c 'import matplotlib, numpy; print("Matplotlib", matplotlib.__version__, "NumPy", numpy.__version__)'

cd src
make -B -j3
make test
python3 -m pytest -q -rs --junitxml="$work/report.xml"
python3 - "$work/report.xml" <<'PY'
import sys
import xml.etree.ElementTree as ET

skips = ET.parse(sys.argv[1]).findall(".//skipped")
if skips:
    sys.exit(f"Incomplete test run with {len(skips)} skipped tests")
print("Verified zero skips.")
PY
