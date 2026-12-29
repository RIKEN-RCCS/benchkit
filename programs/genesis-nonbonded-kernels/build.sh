#!/bin/bash
set -e
system="$1"

REPO_DIR="genesis-nonbonded-kernels"
REPO_URL="https://github.com/genesis-release-r-ccs/${REPO_DIR}.git"
BRANCH="${GENESIS_NONBONDED_KERNELS_BRANCH:-main}"
SOURCE_COMMIT="${GENESIS_NONBONDED_KERNELS_SOURCE_COMMIT:-}"
name_list=(Generic Oct Oct_mod1)
dir_list=(Generic Intel Intel_mod1)

echo "[${REPO_DIR}] Building on system: $system"
mkdir -p artifacts

source scripts/bk_build.sh
bk_fetch_source "${REPO_URL}" "${REPO_DIR}" "${BRANCH}" "${SOURCE_COMMIT}"

cd ${REPO_DIR} || {
    echo "Failed to enter ${REPO_DIR}"
	exit 1
}

case "$system" in
    RIKYU)
        comp=gfortran
        dir="normal_${comp}_omp_dir"
        version="--version"
        archopt="MARCH=armv9-a+sve2"
        ;;
    Flow2_Type2)
    module purge
    comp=gfortran
    dir="normal_${comp}_omp_dir"
    version="--version"
    archopt="MARCH=armv8.2-a+sve"
    ;;
    GenkaiA)
        if [[ ${BK_GENKAI_PRELOADED:-0} != 1 ]]; then
            module purge
            module load gcc-toolset/13
        fi
        comp=gfortran
        dir="normal_${comp}_omp_dir"
        version="--version"
        archopt="MARCH=sapphirerapids"
        ;;
    Grand_C|Flow2_Type1)
        if [[ "$system" == Grand_C ]]; then
            source "$BK_BENCHKIT_ROOT/scripts/site/grand.sh"
            grand_load_modules gcc/11
        else
            module purge
            module load gcc/11
        fi
        comp=gfortran
        dir="normal_${comp}_omp_dir"
        version="--version"
        archopt="MARCH=x86-64-v4"
        ;;
    Camphor3)
        module switch PrgEnvIntel PrgEnvGCC/2023
        module load gcc/12.2.0
        comp=gfortran
        dir="normal_${comp}_omp_dir"
        version="--version"
        archopt="MARCH=sapphirerapids"
        ;;
    Fugaku)
	comp=frtpx
	dir="normal_${comp}_omp_dir"
	version="--version"
	# Retain the existing configuration value although this entrypoint does not consume it.
	# shellcheck disable=SC2034
	MARCH=native
	archopt=""
	;;

    FugakuCN)
	comp=frt
	dir="normal_${comp}_omp_dir"
	version="--version"
	archopt=""
	;;

    *)
        echo "Unknown system: $system" >&2
        exit 1
        ;;

    # FugakuLN retired; previous LN build kept for reference.
    # FugakuLN)
	# . /vol0004/apps/oss/spack/share/spack/setup-env.sh
	# spack load /77gzpid #  gcc@13.2.0 linux-rhel8-skylake_avx512
	# comp=gfortran
	# dir="normal_${comp}_omp_dir"
	# version="-v"
	# archopt="MARCH=native"
    # ;;
esac

for i in "${!name_list[@]}"; do
    name=${name_list[i]}
	dir_path=${dir_list[i]}
	# Retain the existing configuration value although this entrypoint does not consume it.
	# shellcheck disable=SC2034
	index=$((i + 1))
	echo "Looping over name='$name', dir='$dir_path'"
	cd "$dir_path" || { echo "cd failed to '$dir_path'"; exit 1; }
    # An existing checkout may contain objects built with a different target.
    if [[ "$system" == RIKYU || "$system" == Grand_C ]]; then make clean; fi
    make FC="${comp}" OMP=omp SIMD=dir KIND="${name}" ${archopt}
    cp "$dir/kernel" "../../artifacts/kernel_${name}"
	cd - > /dev/null
done
	
if [[ "$system" == Grand_C ]]; then
    mkdir -p ../artifacts/data
    cp data/data_kernel_{generic,Oct}.bz2 ../artifacts/data/
    git rev-parse HEAD > ../artifacts/input_commit
fi
"${comp}" "${version}"

cd ..
