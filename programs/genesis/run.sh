#!/bin/bash
set -e
set -o pipefail
system="$1"
nodes="$2"
numproc_node="$3"
nthreads="$4"
numproc=$(( numproc_node * nodes ))

source "${PWD}/scripts/bk_functions.sh"
source "${PWD}/programs/genesis/section.sh"

genesis_declare_observation

SCRIPT_DIR="${PWD}"
export GENESIS_BENCHKIT_ROOT="$SCRIPT_DIR"
REPO_DIR="genesis_benchmark_input"
REPO_URL="https://github.com/genesis-release-r-ccs/${REPO_DIR}.git"
BRANCH="${GENESIS_INPUT_BRANCH:-main}"
INPUT_COMMIT="${GENESIS_INPUT_COMMIT:-}"
dir_path="npt/genesis2.0beta_3.5fs/apoa1"
header=p8
exp="${BK_GENESIS_EXP:-$header}"
input=${header}.inp
resultsdir=${SCRIPT_DIR}/results
artifactsdir=${SCRIPT_DIR}/artifacts
mkdir -p ${resultsdir}
#tmpdir="/vol0003/share/rccs-sdt/TMP_FugakuNEXT_CICD_LOG/${system}"
#mkdir -p ${tmpdir}
output="${resultsdir}/log_${header}.txt"
binary="spdyn"
inputdir="../../../inputs/apoa1/"

echo "[${REPO_DIR}] Running on system: $system"

echo "System=$system Nodes=$nodes numproc=$numproc nthreads=$nthreads"
# Input checkout must not overwrite the build source_info.env.
if [[ "$system" == Grand_C ]]; then
    input_source_commit=$(cat "$artifactsdir/input_commit")
    [[ -z "$INPUT_COMMIT" || "$INPUT_COMMIT" == "$input_source_commit" ]] || exit 1
    mkdir -p "$REPO_DIR/$dir_path"
    cp "$artifactsdir/$dir_path/$input" "$REPO_DIR/$dir_path/"
    cp -a "$artifactsdir/inputs" "$REPO_DIR/"
else
    if [[ ! -d "$REPO_DIR/.git" ]]; then
        if [[ -e "$REPO_DIR" ]]; then
            echo "Input directory is not a Git checkout: $REPO_DIR" >&2
            exit 1
        fi
        if [[ $system == GenkaiA ]]; then
            git clone --filter=blob:none --sparse --branch "$BRANCH" "$REPO_URL" "$REPO_DIR"
            git -C "$REPO_DIR" sparse-checkout set inputs/apoa1 "$dir_path"
        else
            git clone --branch "$BRANCH" "$REPO_URL" "$REPO_DIR"
        fi
    fi
    if [[ -n "$INPUT_COMMIT" ]]; then
        [[ "$INPUT_COMMIT" =~ ^[0-9a-f]{40}$ ]] || { echo "Invalid GENESIS input commit" >&2; exit 1; }
        git -C "$REPO_DIR" checkout --detach "$INPUT_COMMIT"
    fi

    input_source_commit=$(git -C "${REPO_DIR}" rev-parse HEAD)
fi
bk_record_input \
    --dataset-id apoa1-p8 \
    --result-exp "$exp" \
    --repo-url "$REPO_URL" \
    --ref "$BRANCH" \
    --commit "$input_source_commit" \
    --path "$dir_path" \
    --recipe "${input}.sub generated from ${input}"

if [[ ! -f "${artifactsdir}/spdyn" ]]; then
    echo "Error: spdyn does not exist."
	exit 1
fi
[[ -f ${artifactsdir}/${binary} ]] && cp ${artifactsdir}/${binary}  "${REPO_DIR}/${dir_path}/${binary}"
if [[ ! -f "${REPO_DIR}/${dir_path}/${binary}" ]]; then
    echo "Error: spdyn is not copied correctly."
	exit 1
fi

cd ${REPO_DIR} || { echo "Failed to enter ${REPO_DIR}"; exit 1; }
cd "$dir_path" || { echo "cd failed to '$dir_path'"; exit 1; }

if [[ ! -f "./${input}" ]]; then
    echo "No inputfile: ${input}"
	exit 1
fi
sed "s#${inputdir}#./#g" ${input} > ${input}.sub

if [[ ! -f "./${binary}" ]]; then
    echo "No binary: ${binary}"
	exit 1
fi

if [[ ! -f ${inputdir}/top_all27_prot_lipid.rtf ]]; then
    echo "No topfile: ${inputdir}/top_all27_prot_lipid.rtf "
	exit 1
fi
cp ${inputdir}/top_all27_prot_lipid.rtf  .

if [[ ! -f ${inputdir}/par_all27_prot_lipid.prm ]]; then
    echo "No topfile: ${inputdir}/par_all27_prot_lipid.prm "
	exit 1
fi
cp ${inputdir}/par_all27_prot_lipid.prm  .

if [[ ! -f ${inputdir}/apoa1.psf ]]; then
    echo "No topfile: ${inputdir}/apoa1.psf "
	exit 1
fi
cp ${inputdir}/apoa1.psf  .

if [[ ! -f ${inputdir}/apoa1.pdb ]]; then
    echo "No topfile: ${inputdir}/apoa1.pdb "
	exit 1
fi
cp ${inputdir}/apoa1.pdb  .

if [[ ! -f ${inputdir}/apoa1.rst ]]; then
    echo "No topfile: ${inputdir}/apoa1.rst "
	exit 1
fi
cp ${inputdir}/apoa1.rst  .

# Observe the staged files consumed by spdyn, including the rewritten namelist.
for staged_input in "${input}.sub" top_all27_prot_lipid.rtf par_all27_prot_lipid.prm apoa1.psf apoa1.pdb apoa1.rst; do
    bk_record_input --file "$staged_input" \
        --dataset-id "apoa1-p8-${staged_input}" --result-exp "$exp" \
        --repo-url "$REPO_URL" --ref "$BRANCH" --commit "$input_source_commit" \
        --path "${dir_path}/${staged_input}" \
        --recipe "Staged p8 input; namelist paths rewritten from ${input}, referenced files copied from inputs/apoa1."
done

# Shared NVIDIA GPU run path. The env_prefix pattern mirrors build.sh so each
# site can override modules, MPI launcher, GPU visibility, and profiler policy
# independently while keeping the benchmark invocation identical.
run_genesis_nvidia_gpu() {
    local system_name="$1"
    local env_prefix="$2"
    local default_module="$3"
    local default_profile_mode="${4:-discovery}"
    local module_var="${env_prefix}_MODULE"
    local mpi_cmd_var="${env_prefix}_MPI_CMD"
    local mpi_args_var="${env_prefix}_MPI_ARGS"
    local cuda_visible_devices_var="${env_prefix}_CUDA_VISIBLE_DEVICES"
    local profiler_tool_var="${env_prefix}_PROFILER_TOOL"
    local profiler_level_var="${env_prefix}_PROFILER_LEVEL"
    local -a nvidia_mpi_cmd
    local -a nvidia_mpi_args

    local module_name="${!module_var:-$default_module}"
    if [ "$module_name" != "none" ]; then
        if ! type module >/dev/null 2>&1; then
            source /etc/profile.d/modules.sh
        fi
        read -r -a module_names <<< "$module_name"
        module load "${module_names[@]}"
    fi

    read -r -a nvidia_mpi_cmd <<< "${!mpi_cmd_var:-mpirun -np ${numproc}}"
    if [ -n "${!mpi_args_var:-}" ]; then
        read -r -a nvidia_mpi_args <<< "${!mpi_args_var}"
        nvidia_mpi_cmd+=("${nvidia_mpi_args[@]}")
    fi

    export OMP_NUM_THREADS=${nthreads}
    if [ -n "${!cuda_visible_devices_var:-}" ]; then
        export CUDA_VISIBLE_DEVICES="${!cuda_visible_devices_var}"
    fi
    export GENESIS_NCU_PROFILE_MODE_DEFAULT="$default_profile_mode"

    genesis_configure_ncu_profile "$system_name" "$profiler_tool_var" "$profiler_level_var" "$module_var" || return 1

    echo "Running ${system_name} as NVIDIA GPU benchmark run without profiler"
    bk_run --log "$output" -- "${nvidia_mpi_cmd[@]}" ./${binary} ${input}.sub
    bk_profile --from-log "$output" -- genesis_run_configured_ncu_profiles "$system_name" "${nvidia_mpi_cmd[@]}" ./${binary} ${input}.sub || return 1
}

genesis_rikyu_apptainer_run_prefix() {
    local image="${GENESIS_RIKYU_SIF:-/shared/software/hpc-dev-container/hpc_dev.sif}"
    local apptainer_bin="${GENESIS_RIKYU_APPTAINER:-apptainer}"
    local binds="${SCRIPT_DIR}:${SCRIPT_DIR}"
    local bind_path=""

    if [ ! -f "$image" ]; then
        echo "GENESIS RIKYU container image not found: $image" >&2
        return 1
    fi
    if ! command -v "$apptainer_bin" >/dev/null 2>&1; then
        echo "Apptainer command not found for GENESIS RIKYU container: $apptainer_bin" >&2
        return 1
    fi

    for bind_path in \
        /var/spool/slurmd \
        /etc/passwd \
        /etc/group; do
        if [ -e "$bind_path" ]; then
            binds="${binds},${bind_path}:${bind_path}"
        fi
    done

    if [ -n "${GENESIS_RIKYU_APPTAINER_BINDS:-}" ]; then
        binds="${binds},${GENESIS_RIKYU_APPTAINER_BINDS}"
    fi

    printf '%s\n' "$apptainer_bin exec --nv --bind $binds --pwd $PWD $image"
}

case "$system" in
  Flow2_Type2)
    [[ "$nodes" = 1 && "$numproc" = 8 ]] || { echo "GENESIS p8 requires eight MPI ranks on one node" >&2; exit 1; }
    module purge
    module load nvhpc/26.5 nv-hpcx/26.5
    source "$BK_BENCHKIT_ROOT/programs/genesis/flow2_type2_env.sh"
    export OMP_NUM_THREADS="$nthreads" OMP_PLACES=cores OMP_PROC_BIND=close
    bk_run --log "$output" -- mpirun -n "$numproc" --bind-to core --map-by "ppr:${numproc_node}:node:PE=${nthreads}" ./"$binary" "$input.sub"
    bash "$SCRIPT_DIR/programs/genesis/validate_cpu_run.sh" "$output" "$input.sub"
    ;;
  GenkaiA|Grand_C|Flow2_Type1)
    [[ "$nodes" = 1 && "$numproc" = 8 ]] || { echo "GENESIS p8 requires eight MPI ranks on one node" >&2; exit 1; }
    if [[ "$system" == GenkaiA ]]; then
        source "$BK_BENCHKIT_ROOT/scripts/site/genkai/environment.sh"
        genkai_intel
    elif [[ "$system" == Grand_C ]]; then
        source "$BK_BENCHKIT_ROOT/scripts/site/grand.sh"
        grand_load_modules intel/2025.3.0 impi/2021.17
    else
        module purge
        module load oneapi/2026.1.0 impi/2021.18
    fi
    export OMP_NUM_THREADS="$nthreads" OMP_PLACES=cores OMP_PROC_BIND=close
    export MKL_NUM_THREADS=1 I_MPI_PIN_DOMAIN=omp
    bk_run --log "$output" -- mpirun -n "$numproc" ./"$binary" "$input.sub"
    bash "$SCRIPT_DIR/programs/genesis/validate_cpu_run.sh" "$output" "$input.sub"
    ;;
  Camphor3)
    if [ "$numproc" != 8 ]; then
        echo "GENESIS p8 input requires eight MPI ranks" >&2
        exit 1
    fi
    module switch PrgEnvIntel PrgEnvIntel/2023
    export OMP_NUM_THREADS="$nthreads" OMP_PLACES=cores OMP_PROC_BIND=close
    export MKL_NUM_THREADS=1
    bk_run --log "$output" -- srun -n "$numproc" --ntasks-per-node="$numproc_node" --cpus-per-task="$nthreads" ./"$binary" "$input.sub"
    bash "$SCRIPT_DIR/programs/genesis/validate_cpu_run.sh" "$output" "$input.sub"
    ;;
  Fugaku)
    mpi_cmd="mpiexec -n ${numproc} -stderr-proc stderr -stdout-proc stdout "
    export PARALLEL=${nthreads}
    export OMP_NUM_THREADS=${nthreads}
	echo "${mpi_cmd} ./${binary} ${input}.sub"
	# Intentional word splitting: mpi_cmd contains the launcher and its arguments.
	# shellcheck disable=SC2086
	bk_run --log "$output" -- ${mpi_cmd} ./${binary} ${input}.sub
    ;;
  # FugakuLN retired; previous LN run kept for reference.
  # FugakuLN)
	# . /vol0004/apps/oss/spack/share/spack/setup-env.sh
    # export LD_LIBRARY_PATH=/vol0004/apps/oss/spack-v0.21/opt/spack/linux-rhel8-cascadelake/gcc-13.2.0/openblas-0.3.24-on6q3arf3iucukiz4tfai26noq3kz4a7/lib/:${LD_LIBRARY_PATH}
	# spack load /77gzpid #  gcc@13.2.0 linux-rhel8-skylake_avx512
	# spack load /bnrldb2 # openmpi@4.1.6 linux-rhel8-cascadelake
	# spack load /on6q3ar # openblas@0.3.34 linux-rhel8-cascadelake / gcc@13.2.0
    # mpi_cmd="mpirun -n ${numproc}"
    # export OMP_NUM_THREADS=${nthreads}
	# ${mpi_cmd} ./${binary} ${input}.sub 2>&1 | tee ${output}
    # ;;
  MiyabiG)
    run_genesis_nvidia_gpu "$system" GENESIS_MIYABIG none manual
    ;;
  RC_GH200)
    run_genesis_nvidia_gpu "$system" GENESIS_GH200 "nvhpc-hpcx/26.9" manual
    ;;
  RIKYU)
    export GENESIS_RIKYU_MODULE="${GENESIS_RIKYU_MODULE:-none}"
    export PMIX_MCA_gds="${PMIX_MCA_gds:-hash}"
    GENESIS_RIKYU_APPTAINER_PREFIX=$(genesis_rikyu_apptainer_run_prefix)
    export GENESIS_RIKYU_MPI_CMD="${GENESIS_RIKYU_MPI_CMD:-srun --mpi=pmix -n ${numproc} --ntasks-per-node=${numproc_node} ${GENESIS_RIKYU_APPTAINER_PREFIX}}"
    export GENESIS_RIKYU_MPI_ARGS="${GENESIS_RIKYU_MPI_ARGS:-}"
    run_genesis_nvidia_gpu "$system" GENESIS_RIKYU "$GENESIS_RIKYU_MODULE" discovery
    ;;
  *)
    echo "Unknown Running system: $system"
    exit 1
    ;;
esac

if [[ ! -f "${output}" ]]; then
    echo "No outputfile: ${output}"
	exit 1
fi

fom_val=$(awk -F'=' '/^[[:space:]]*dynamics[[:space:]]*=/ {
			gsub(/^[ \t]+|[ \t]+$/, "", $2);
			print $2;
			exit
			}' ${output})
cd "$SCRIPT_DIR" > /dev/null

if [[ -z "$fom_val" ]]; then
    echo "Warning: FOM value not found in ${output}" >&2
    fom_val="nan"   # or 0.0
fi

{
    bk_emit_result --from-log "$output" --fom "$fom_val" --fom-unit s --exp "$exp" --nodes "$nodes" --numproc-node "$numproc_node" --nthreads "$nthreads"
    genesis_emit_section_metadata_from_log "$output" "$fom_val"
} >> ${resultsdir}/result
# if information is requierd
#printf "%-10s nodes=%2d numproc=%3d  FOM: %.3f\n" \
#    "$system" "$nodes" "$numproc" "$fom_val" >> ../results/result
