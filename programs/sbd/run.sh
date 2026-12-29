#!/bin/bash
set -euo pipefail

system="$1"
nodes="$2"
numproc_node="$3"
nthreads="$4"
n_ranks=$((nodes * numproc_node))

source scripts/bk_functions.sh
source "${PWD}/programs/sbd/profile.sh"
sbd_configure_ncu_profile_from_run_env "${system}"

RESULTS_DIR="${PWD}/results"
RUN_DIR="${PWD}/sbd_run"
INPUT_DIR="${BK_SBD_INPUT_DIR:-${PWD}/artifacts}"

mkdir -p "${RESULTS_DIR}"
: > "${RESULTS_DIR}/result"

case "${system}" in
  GenkaiA|Grand_C|Camphor3|Flow2_Type1|Flow2_Type2)
    [[ "$nodes" = 1 && "$n_ranks" = 4 ]] || { echo "$system H2O validation requires four ranks on one node" >&2; exit 1; }
    if [[ "$system" == GenkaiA ]]; then
      source "$BK_BENCHKIT_ROOT/scripts/site/genkai/environment.sh"
      genkai_intel
    elif [[ "$system" == Grand_C ]]; then
      source "$BK_BENCHKIT_ROOT/scripts/site/grand.sh"
      grand_load_modules intel/2023.2.0 impi/2021.10.0
      export I_MPI_PIN_DOMAIN=omp OMP_PLACES=cores OMP_PROC_BIND=close
    elif [[ "$system" == "Camphor3" ]]; then
      module switch PrgEnvIntel PrgEnvIntel/2023
    elif [[ "$system" == "Flow2_Type2" ]]; then
      module purge
      module load nvhpc/26.5 nv-hpcx/26.5
      source "$BK_BENCHKIT_ROOT/programs/sbd/flow2_type2_env.sh"
    else
      module purge
      module load oneapi/2026.1.0 impi/2021.18
    fi
    determinant_file=h2o-1em4-alpha.txt
    experiment=H2O-1em4
    reference_energy=-76.2429584823075
    energy_abs_tolerance=1.0e-12
    task_comm_size=1
    adet_comm_size=2
    bdet_comm_size=2
    ;;
  RIKYU)
    module purge
    module load nvhpc/26.3
    energy_abs_tolerance=1.0e-12
    task_comm_size=1
    if [[ "$n_ranks" = 1 ]]; then
      determinant_file=h2o-1em4-alpha.txt
      experiment=H2O-1em4
      reference_energy=-76.2429584823075
      adet_comm_size=1
      bdet_comm_size=1
    else
      determinant_file=h2o-1em7-alpha.txt
      experiment=H2O-1em7
      reference_energy=-76.243776776861
      adet_comm_size=2
      bdet_comm_size=2
    fi
    ;;
  RC_DGXSP)
    if ! type module >/dev/null 2>&1; then
      source /etc/profile.d/modules.sh
    fi
    module purge
    module load nvhpc-hpcx/26.3
    determinant_file=h2o-1em5-alpha.txt
    experiment=H2O-1em5
    reference_energy=-76.24373504205295
    energy_abs_tolerance=1.0e-12
    task_comm_size=1
    adet_comm_size=1
    bdet_comm_size=1
    ;;
  RC_GH200)
    if ! type module >/dev/null 2>&1; then
      source /etc/profile.d/modules.sh
    fi
    module purge
    module load nvhpc-hpcx/26.9
    determinant_file=h2o-1em6-alpha.txt
    experiment=H2O-1em6
    reference_energy=-76.2437759348979
    energy_abs_tolerance=1.0e-12
    task_comm_size=1
    adet_comm_size=1
    bdet_comm_size=1
    ;;
  RC_FX700)
    if ! type module >/dev/null 2>&1; then
      source /etc/profile.d/modules.sh
    fi
    module purge
    module load mpi/mpich-aarch64
    determinant_file=h2o-1em4-alpha.txt
    experiment=H2O-1em4
    reference_energy=-76.2429584823075
    energy_abs_tolerance=1.0e-12
    task_comm_size=1
    adet_comm_size=2
    bdet_comm_size=2
    ;;
  *)
    echo "Unknown system: ${system}" >&2
    exit 1
    ;;
esac


for input_file in fcidump.txt "${determinant_file}"; do
  if [[ ! -f "${INPUT_DIR}/${input_file}" ]]; then
    echo "SBD input not found: ${INPUT_DIR}/${input_file}" >&2
    exit 1
  fi
done
if [[ ! -x artifacts/diag ]]; then
  echo "Required artifact not found or not executable: artifacts/diag" >&2
  exit 1
fi

rm -rf "${RUN_DIR}"
mkdir -p "${RUN_DIR}"
cp artifacts/diag "${RUN_DIR}/diag"
cp "${INPUT_DIR}/fcidump.txt" "${INPUT_DIR}/${determinant_file}" "${RUN_DIR}/"
cd "${RUN_DIR}"
export OMP_NUM_THREADS="${nthreads}"

# These are the actual files read by diag, including an input-dir override.
bk_record_input --file fcidump.txt --dataset-id sbd-h2o-fcidump \
  --type file --result-exp "${experiment}"
bk_record_input --file "${determinant_file}" --dataset-id "sbd-${experiment}-determinants" \
  --type file --result-exp "${experiment}"

diag_args=(
  --fcidump fcidump.txt
  --adetfile "${determinant_file}"
  --method 0
  --block 10
  --iteration 4
  --tolerance 1.0e-8
  --init 0
  --shuffle 0
  --carryover_type 0
  --rdm 0
  --task_comm_size "${task_comm_size}"
  --adet_comm_size "${adet_comm_size}"
  --bdet_comm_size "${bdet_comm_size}"
)

if [[ "${system}" == "Camphor3" ]]; then
  export MKL_NUM_THREADS=1 OMP_PLACES=cores OMP_PROC_BIND=close
  bk_run --log diag.log -- srun -n "$n_ranks" --ntasks-per-node="$numproc_node" --cpus-per-task="$nthreads" ./diag "${diag_args[@]}"
elif [[ "$system" == GenkaiA || "${system}" == "Flow2_Type1" || "${system}" == Grand_C ]]; then
  export MKL_NUM_THREADS=1
  bk_run --log diag.log -- mpirun -np "${n_ranks}" ./diag "${diag_args[@]}"
elif [[ "${system}" == "Flow2_Type2" ]]; then
  export OMP_DYNAMIC=false OMP_PLACES=cores OMP_PROC_BIND=close
  bk_run --log diag.log -- mpirun -n "$n_ranks" --bind-to core \
    --map-by "ppr:${numproc_node}:node:PE=${nthreads}" ./diag "${diag_args[@]}"
elif [[ "${system}" == "RC_FX700" ]]; then
  bk_run --log diag.log -- \
    mpirun -np "${n_ranks}" -bind-to numa ./diag "${diag_args[@]}"
else
  bk_run --log diag.log -- mpirun -np "${n_ranks}" bash -lc \
    'export CUDA_VISIBLE_DEVICES=$OMPI_COMM_WORLD_LOCAL_RANK; exec "$@"' \
    bash ./diag "${diag_args[@]}"
fi

davidson_time=$(grep -E 'Elapsed time for davidson ' diag.log | tail -n 1 | awk '{print $(NF-1)}')
energy=$(grep -E '^ Energy = ' diag.log | tail -n 1 | awk '{print $3}')
mult_time=$(grep -E 'Elapsed time for mult ' diag.log | tail -n 1 | awk '{print $(NF-1)}')

if [[ -z "${davidson_time}" || -z "${energy}" ]]; then
  echo "SBD completion markers not found" >&2
  bk_diagnose_log diag.log
  exit 1
fi
if ! awk -v actual="${energy}" -v reference="${reference_energy}" \
  -v abs_tolerance="${energy_abs_tolerance}" \
  'BEGIN {
    diff = actual - reference
    if (diff < 0) diff = -diff
    scale = reference
    if (scale < 0) scale = -scale
    exit !(diff <= abs_tolerance + 1.0e-11 * scale)
  }'; then
  echo "SBD energy mismatch: got ${energy}, expected ${reference_energy}" >&2
  exit 1
fi

cp diag.log "${RESULTS_DIR}/"
bk_emit_result --from-log diag.log --fom "${davidson_time}" --fom-unit s \
  --fom-version "davidson_internal_s" --exp "${experiment}" \
  --nodes "${nodes}" --numproc-node "${numproc_node}" \
  --nthreads "${nthreads}" >> "${RESULTS_DIR}/result"
bk_profile --from-log diag.log -- sbd_run_optional_ncu_profiles "${system}" "${n_ranks}" "${diag_args[@]}"
if [[ -n "${mult_time}" ]]; then
  bk_emit_section mult "${mult_time}" >> "${RESULTS_DIR}/result"
fi
printf 'SBD energy: %s\n' "${energy}" >&2
