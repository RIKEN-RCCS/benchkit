#!/bin/bash
set -euo pipefail

# Report pipeline failures without printing commands or fixture contents.
trap 'printf "SBD NCU profile test failed: line=%s status=%s pipeline_statuses=%s\n" "$LINENO" "$?" "${PIPESTATUS[*]}" >&2' ERR

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO_DIR=$(cd "${SCRIPT_DIR}/../.." && pwd)

if ! command -v jq >/dev/null 2>&1; then
  echo "jq not found; skipping SBD NCU profile test"
  exit 0
fi

source "${REPO_DIR}/scripts/bk_functions.sh"
export SBD_BENCHKIT_ROOT="${REPO_DIR}"
source "${REPO_DIR}/programs/sbd/profile.sh"

TMP_DIR=$(mktemp -d)
trap 'rm -rf "${TMP_DIR}"' EXIT

FAKE_BIN="${TMP_DIR}/bin"
RUN_DIR="${TMP_DIR}/run"
RESULTS_DIR="${TMP_DIR}/results"
FAKE_NCU_LOG="${TMP_DIR}/ncu-kernels.log"
export FAKE_NCU_LOG RESULTS_DIR
# Simulate a site enabling symbol downloads; only NSYS collection may override it.
export DEBUGINFOD_URLS=https://symbols.invalid

mkdir -p "${FAKE_BIN}" "${RUN_DIR}" "${RESULTS_DIR}"

cat > "${FAKE_BIN}/mpirun" <<'EOF'
#!/bin/bash
set -euo pipefail

if [ "${1:-}" = "-np" ]; then
  shift 2
fi

OMPI_COMM_WORLD_RANK=0 OMPI_COMM_WORLD_LOCAL_RANK=0 "$@"
EOF

cat > "${FAKE_BIN}/nsys" <<'EOF'
#!/bin/bash
set -euo pipefail

case "${1:-}" in
  profile)
    test "${DEBUGINFOD_URLS-unset}" = ""
    shift
    output=""
    while [ $# -gt 0 ]; do
      case "$1" in
        -o)
          shift
          output="$1"
          ;;
        --*)
          ;;
        *)
          break
          ;;
      esac
      shift || true
    done
    test -n "$output"
    "$@" >/dev/null
    mkdir -p "$(dirname "$output")"
    printf 'fake nsys report\n' > "${output}.nsys-rep"
    ;;
  stats)
    test "${DEBUGINFOD_URLS:-}" = https://symbols.invalid
    shift
    output=""
    report=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --report)
          shift
          report="$1"
          ;;
        --output)
          shift
          output="$1"
          ;;
      esac
      shift || true
    done
    test -n "$output"
    if [ "$report" = nvtx_kern_sum ]; then
      if [ -n "${FAKE_NVTX_RANGE:-}" ]; then
        printf '"NVTX Range","Style","PID","TID","NVTX Inst","Kern Inst","Total Time (ns)","Kernel Name"\n' > "${output}_nvtx_kern_sum.csv"
        printf '"%s","PushPop",100,101,2,4,400,"void sbd::MultAlphaBeta<double>(double*, double const*)"\n' "$FAKE_NVTX_RANGE" >> "${output}_nvtx_kern_sum.csv"
      fi
      exit 0
    fi
    cat > "${output}_cuda_gpu_kern_sum.csv" <<'CSV'
CUDA Kernel Summary
"Time (%)","Total Time (ns)","Instances","Avg (ns)","Med (ns)","Min (ns)","Max (ns)","StdDev (ns)","Name"
58.5,"5,850,000",50,117000,116000,100000,130000,4000,"void sbd::MultAlphaBeta<double>(double*, double const*)"
19.2,"1,920,000",50,38400,38000,35000,42000,2000,"void sbd::MultUnified<double, (int)0, (int)1>(double*, double const*)"
17.0,"1,700,000",50,34000,33800,30000,39000,1800,"void sbd::MultUnified<double, (int)1, (int)1>(double*, double const*)"
2.7,"270,000",50,5400,5300,5000,6500,400,"void sbd::MultUnified<double, (int)0, (int)0>(double*, double const*)"
2.5,"250,000",50,5000,4900,4500,6000,350,"void sbd::MultUnified<double, (int)1, (int)0>(double*, double const*)"
CSV
    printf 'Name,Time\ncuLaunchKernel,1\n' > "${output}_cuda_api_sum.csv"
    ;;
  *)
    exit 2
    ;;
esac
EOF

cat > "${FAKE_BIN}/ncu" <<'EOF'
#!/bin/bash
set -euo pipefail

test "${DEBUGINFOD_URLS:-}" = https://symbols.invalid

if [ "${1:-}" = "--import" ]; then
  printf 'metric,value\nfake,1\n'
  exit 0
fi

output=""
kernel=""
launch_count=""
nvtx_include=""
nvtx_seen=0
launch_count_seen=0
while [ $# -gt 0 ]; do
  case "$1" in
    -o|--output)
      shift
      output="$1"
      ;;
    --kernel-name)
      shift
      kernel="$1"
      ;;
    --launch-count)
      launch_count_seen=$((launch_count_seen + 1))
      shift
      launch_count="$1"
      ;;
    --launch-count=*)
      launch_count_seen=$((launch_count_seen + 1))
      launch_count="${1#--launch-count=}"
      ;;
    --kernel-name-base|--launch-skip|--target-processes|--set)
      shift
      ;;
    --nvtx-include)
      shift
      nvtx_include="$1"
      ;;
    --nvtx)
      nvtx_seen=$((nvtx_seen + 1))
      if [ "$nvtx_seen" -gt 1 ]; then
        echo 'duplicate --nvtx' >&2
        exit 1
      fi
      ;;
    ./*)
      "$@" >/dev/null
      break
      ;;
  esac
  shift || true
done

test -n "$output"
if [ "${FAKE_NCU_FAIL:-}" = "1" ]; then
  exit 7
fi
mkdir -p "$(dirname "$output")"
printf '%s\tlaunch_count=%s\tlaunch_count_seen=%s\n' "$kernel" "$launch_count" "$launch_count_seen" >> "$FAKE_NCU_LOG"
printf 'fake ncu report\n' > "${output}.ncu-rep"
if [ -n "${FAKE_NVTX_LOG:-}" ]; then printf '%s\n' "$nvtx_include" >> "$FAKE_NVTX_LOG"; fi
EOF

cat > "${RUN_DIR}/diag" <<'EOF'
#!/bin/bash
set -euo pipefail
printf 'fake SBD diag\n'
EOF

chmod +x "${FAKE_BIN}/mpirun" "${FAKE_BIN}/nsys" "${FAKE_BIN}/ncu" "${RUN_DIR}/diag"
export PATH="${FAKE_BIN}:${PATH}"

(
  unset BK_PROFILER BK_PROFILER_LEVEL BK_SBD_NCU_PROFILE BK_SBD_NCU_PROFILER_LEVEL SBD_PROFILER_TOOL
  sbd_configure_ncu_profile_from_run_env RC_FX700
  test -z "${BK_SBD_NCU_PROFILE:-}"
)

(
  unset BK_PROFILER BK_PROFILER_LEVEL BK_SBD_NCU_PROFILE BK_SBD_NCU_PROFILER_LEVEL
  export SBD_PROFILER_TOOL=none
  sbd_configure_ncu_profile_from_run_env RIKYU
  test "${BK_SBD_NCU_PROFILE:-}" = "false"
)

(
  unset BK_PROFILER BK_PROFILER_LEVEL BK_SBD_NCU_PROFILE BK_SBD_NCU_PROFILER_LEVEL
  unset BK_SBD_NCU_PLAN_TOP_K BK_SBD_NCU_PLAN_LAUNCH_COUNT BK_SBD_NCU_PROFILE_TIMEOUT_SECONDS
  unset SBD_PROFILER_TOOL
  sbd_configure_ncu_profile_from_run_env RIKYU
  test "${BK_SBD_NCU_PROFILE}" = "true"
  test "${BK_SBD_NCU_PROFILER_LEVEL}" = "single"
  test "${BK_SBD_NCU_PLAN_TOP_K}" = "1"
  test "${BK_SBD_NCU_PLAN_LAUNCH_COUNT}" = "1"
  case "${BK_SBD_NCU_PROFILE_TIMEOUT_SECONDS}" in
    ''|0|*[!0-9]*) exit 1 ;;
  esac
)


(
  export BK_SBD_NCU_PROFILE=true
  sbd_run_configured_ncu_profiles() { return 7; }
  sbd_run_optional_ncu_profiles RIKYU 4
)

pushd "${RUN_DIR}" >/dev/null
unset BK_PROFILER SBD_PROFILER_TOOL BK_SBD_NCU_PROFILE BK_SBD_NCU_PROFILER_LEVEL BK_SBD_NCU_PLAN_LAUNCH_COUNT
export BK_SBD_NCU_PROFILE_MODE=discovery
export BK_SBD_NCU_PLAN_TOP_K=5
export BK_PROFILER_LEVEL=single
sbd_configure_ncu_profile_from_run_env RIKYU
test "${BK_SBD_NCU_PROFILE}" = "true"
test "${BK_SBD_NCU_PROFILER_LEVEL}" = "single"
bk_run_context --results-dir "${RESULTS_DIR}" --exp timing-test
bk_run -- true
sbd_run_configured_ncu_profiles RIKYU 4 \
  --fcidump fcidump.txt \
  --adetfile h2o-1em7-alpha.txt
popd >/dev/null

mapfile -t plans < <(find "${RESULTS_DIR}" -name plan.json)
test "${#plans[@]}" -eq 1
plan_json="${plans[0]}"
test -f "$(dirname "$plan_json")/discovery.nsys-rep"
test -f "$(dirname "$plan_json")/summary_cuda_gpu_kern_sum.csv"
test -f "$(dirname "$plan_json")/discovery.json"
jq -e '.source.path == "kernel-summary.csv"' "$(dirname "$plan_json")/discovery.json" >/dev/null
jq -e '.source.discovery_path == "discovery.json"' "$plan_json" >/dev/null

jq -e '
  (.profiles | length) == 5 and
  ([.profiles[].launch_count] | unique) == [1] and
  ([.profiles[].kernel_match.pattern] | unique | length) == 5 and
  .profiles[1].kernel_match.pattern == "regex:.*sbd::MultUnified<double,[[:space:]]*\\(int\\)0,[[:space:]]*\\(int\\)1>.*" and
  .profiles[4].kernel_match.pattern == "regex:.*sbd::MultUnified<double,[[:space:]]*\\(int\\)1,[[:space:]]*\\(int\\)0>.*"
' "$plan_json" >/dev/null

mapfile -t profile_archives < <(find "${RESULTS_DIR}" -type f -name 'profile.tgz' | sort)
mapfile -t profile_metadata < <(find "${RESULTS_DIR}" -type f -name 'profile.metadata.json' | sort)
test "${#profile_archives[@]}" -eq 5
test "${#profile_metadata[@]}" -eq 5

artifacts=$(jq -r '.section_artifacts.mult | join(",")' "${RESULTS_DIR}"/workflow_timing_*.json)
artifact_count=$(printf '%s\n' "$artifacts" | tr ',' '\n' | awk 'NF { count += 1 } END { print count + 0 }')
test "$artifact_count" -eq 12
for filename in discovery.json plan.json profile.metadata.json; do
  reference=$(printf '%s\n' "$artifacts" | tr ',' '\n' | awk -F / -v name="$filename" '$NF == name {print; exit}')
  test -n "$reference"
  test -f "${RESULTS_DIR}/${reference#results/}"
done

jq -e '
  .kind == "gpu_kernel_profile_metadata" and
  .profiler == "ncu" and
  .section == "mult" and
  (.nsys_discovery_json | fromjson | .section == "mult" and
    (.kernel_match.pattern | contains("sbd::Mult")))
' "${profile_metadata[1]}" >/dev/null

for archive in "${profile_archives[@]}"; do
  tar -tzf "$archive" | grep -q 'bk_profiler_artifact/meta.json'
  tar -tzf "$archive" | grep -q 'bk_profiler_artifact/raw/rep1/profile_raw.csv'
  if tar -tzf "$archive" | grep -q '.ncu-rep$'; then
    echo "SBD profile archive should omit .ncu-rep by default" >&2
    exit 1
  fi
done

grep -Fq 'regex:.*sbd::MultUnified<double,[[:space:]]*\(int\)0,[[:space:]]*\(int\)1>.*' "$FAKE_NCU_LOG"
awk -F '\t' '$2 != "launch_count=1" || $3 != "launch_count_seen=1" { bad = 1 } END { exit bad }' "$FAKE_NCU_LOG"

# Keep only application integration evidence here; recorder semantics are common.
mapfile -t timing_files < <(find "${RESULTS_DIR}" -maxdepth 1 -name 'workflow_timing_*.json' | sort)
test "${#timing_files[@]}" -eq 1
jq -e '
  .kind == "workflow_stage_timing" and .producer == "benchkit" and
  .exp == "timing-test" and
  any(.stages[]; .stage == "collect" and .tool == "nsys") and
  any(.stages[]; .stage == "export" and .tool == "nsys") and
  any(.stages[]; .stage == "plan" and .tool == "ncu") and
  ([.stages[] | select(.stage == "collect" and .tool == "ncu")] | length) == 5 and
  any(.stages[]; .stage == "export" and .tool == "ncu") and
  all(.stages[]; .status == "completed" and .exit_code == 0)
' "${timing_files[0]}" >/dev/null

while IFS= read -r profile_name; do
  profile_slug=$(bk_profile_slug "$profile_name")
  jq -e --arg profile "$profile_slug" '
    any(.stages[]; .stage == "collect" and .tool == "ncu" and .profile == $profile)
  ' "${timing_files[0]}" >/dev/null
done < <(jq -r '.profiles[].name' "$plan_json")

test ! -e "${RESULTS_DIR}/sbd_stage_timing.json"
test ! -e "${RESULTS_DIR}/timing_observations.json"
# Reuse the actual SBD launcher with a coarse, spaced NVTX label.
export FAKE_NVTX_RANGE='SBD : Davidson'
export BK_NCU_NVTX_RANGE="$FAKE_NVTX_RANGE"
export FAKE_NVTX_LOG="${TMP_DIR}/nvtx-args.log"
pushd "${RUN_DIR}" >/dev/null
sbd_run_configured_ncu_profiles RIKYU 4 --fcidump fcidump.txt --adetfile h2o-1em7-alpha.txt
popd >/dev/null
test "$(cat "$FAKE_NVTX_LOG")" = 'SBD : Davidson/'
mapfile -t scoped_plans < <(find "$RESULTS_DIR" -name plan.json | sort)
test "${#scoped_plans[@]}" -eq 2
scoped_count=0
for scoped_plan in "${scoped_plans[@]}"; do
  if jq -e '.source.report == "nvtx_kern_sum" and .profiles[0].nvtx.range == "SBD : Davidson" and .profiles[0].selection.source_launches == 4' "$scoped_plan" >/dev/null; then
    scoped_count=$((scoped_count + 1))
  fi
done
test "$scoped_count" -eq 1
# A required scope must never silently turn into a whole-application NCU run.
export BK_NCU_NVTX_RANGE=missing
if (cd "$RUN_DIR"; sbd_run_configured_ncu_profiles RIKYU 4 --fcidump fcidump.txt); then
  echo 'missing NVTX range must fail' >&2
  exit 1
fi
test "$(wc -l < "$FAKE_NVTX_LOG")" -eq 1
# The normal SBD entry must forward SQLite evidence, not call the generator directly.
export FAKE_NVTX_RANGE=':sbdiag.h:461 [diag] : Davidson'
export BK_NCU_NVTX_RANGE="$FAKE_NVTX_RANGE"
export BK_NCU_NVTX_SQLITE="${TMP_DIR}/nvtx evidence.sqlite"
"${PYTHON_BIN:-python3}" - "$BK_NCU_NVTX_SQLITE" <<'PYSQL'
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as database:
    database.executescript("CREATE TABLE StringIds(id INTEGER, value TEXT); "
                           "CREATE TABLE NVTX_EVENTS(text TEXT, textId INTEGER, domainId INTEGER); "
                           "INSERT INTO NVTX_EVENTS VALUES('sbdiag.h:461 [diag] : Davidson', NULL, 0);")
PYSQL
pushd "${RUN_DIR}" >/dev/null
sbd_run_configured_ncu_profiles RIKYU 4 --fcidump fcidump.txt --adetfile h2o-1em7-alpha.txt
popd >/dev/null
test "$(tail -1 "$FAKE_NVTX_LOG")" = 'sbdiag.h:461 \[diag\] : Davidson/'
test "$(wc -l < "$FAKE_NVTX_LOG")" -eq 2
resolved_plan=""
for candidate in "$RESULTS_DIR"/*/plan.json; do
  if jq -e '.profiles[0].nvtx.display_range == ":sbdiag.h:461 [diag] : Davidson"' "$candidate" >/dev/null; then
    resolved_plan="$candidate"
  fi
done
test -n "$resolved_plan"
jq -e '.source.nvtx.sqlite_path == "nvtx.sqlite" and
  .profiles[0].nvtx.range == "sbdiag.h:461 [diag] : Davidson" and
  .profiles[0].nvtx.domain == "default" and .profiles[0].section == null and
  .profiles[0].selection.nvtx_associations[0].range == ":sbdiag.h:461 [diag] : Davidson"' "$resolved_plan" >/dev/null
cmp "$BK_NCU_NVTX_SQLITE" "$(dirname "$resolved_plan")/nvtx.sqlite"
resolved_metadata=0
for candidate in "$RESULTS_DIR"/*/profile.metadata.json; do
  if jq -e '.nsys_discovery_json | fromjson | .nvtx.display_range == ":sbdiag.h:461 [diag] : Davidson" and
    .nvtx.range == "sbdiag.h:461 [diag] : Davidson" and .section == ""' "$candidate" >/dev/null; then
    resolved_metadata=$((resolved_metadata + 1))
  fi
done
test "$resolved_metadata" -eq 1
# The CLI override also works with saved CSVs and a path containing spaces.
sqlite_evidence="$BK_NCU_NVTX_SQLITE"
cli_plan=$(BK_NCU_NVTX_SQLITE="${TMP_DIR}/missing.sqlite" bk_discover_ncu_plan \
  --csv "$(dirname "$resolved_plan")/kernel-summary.csv" \
  --nvtx-csv "$(dirname "$resolved_plan")/nvtx-summary.csv" \
  --nvtx-range "$FAKE_NVTX_RANGE" --nvtx-sqlite "$sqlite_evidence" -- true)
jq -e '.profiles[0].nvtx.range == "sbdiag.h:461 [diag] : Davidson"' "$cli_plan" >/dev/null
# Incorrect/missing evidence must stop without invoking NCU.
"${PYTHON_BIN:-python3}" - "$BK_NCU_NVTX_SQLITE" <<'PYSQL'
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as database:
    database.execute("UPDATE NVTX_EVENTS SET domainId = 1")
PYSQL
if (cd "$RUN_DIR"; sbd_run_configured_ncu_profiles RIKYU 4 --fcidump fcidump.txt); then
  echo 'unconfirmed default-domain scope must fail' >&2
  exit 1
fi
export BK_NCU_NVTX_SQLITE="${TMP_DIR}/missing.sqlite"
if (cd "$RUN_DIR"; sbd_run_configured_ncu_profiles RIKYU 4 --fcidump fcidump.txt); then
  echo 'missing SQLite evidence must fail' >&2
  exit 1
fi
test "$(wc -l < "$FAKE_NVTX_LOG")" -eq 2
unset BK_NCU_NVTX_SQLITE

# The caller retains its original setting after the MPI/profile pipeline.
test "$DEBUGINFOD_URLS" = https://symbols.invalid
echo "SBD NCU profile test passed"
