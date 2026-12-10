#!/bin/sh
# Run from a checkout with the package, its test extras and coverage>=7.10 installed.
set -eu

if [ "$#" -ne 1 ]; then
    echo "Usage: $0 NEW_REPORT_DIRECTORY" >&2
    exit 2
fi

# Use a fresh directory so parallel data from different runs cannot mix.
mkdir "$1"
report_dir=$(cd "$1" && pwd)
package_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$package_dir"

git rev-parse HEAD > "$report_dir/commit.txt"
git rev-parse 'HEAD^{tree}' > "$report_dir/tree.txt"
git status --porcelain --untracked-files=no > "$report_dir/working-tree.txt"
cat > "$report_dir/coveragerc" <<'CONFIG'
[run]
branch = true
parallel = true
source = project_board
patch = subprocess
CONFIG

export COVERAGE_RCFILE="$report_dir/coveragerc"
export COVERAGE_FILE="$report_dir/.coverage"
python_bin=${PYTHON:-python3}

test_status=0
"$python_bin" -m coverage run -m pytest -n 4 tests > "$report_dir/pytest.txt" 2>&1 || test_status=$?
printf '%s\n' "$test_status" > "$report_dir/pytest-exit-code.txt"
cat "$report_dir/pytest.txt"
"$python_bin" -m coverage combine
"$python_bin" -m coverage json -o "$report_dir/coverage.json"
"$python_bin" -m coverage report --show-missing > "$report_dir/coverage.txt"
exit "$test_status"
