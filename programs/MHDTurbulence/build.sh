#!/bin/bash
# usage: bash programs/MHDTurbulence/build.sh system

set -e
system="$1"

code=MHDTurbulence
REPO=https://github.com/cfcanaoj/MHDTurbulence.git
BRANCH="${MHDTURBULENCE_BRANCH:-main}"
SOURCE_COMMIT="${MHDTURBULENCE_SOURCE_COMMIT:-}"
artdir=artifacts

echo "[${code}] Building on system: $system"

mkdir -p ${artdir}

source scripts/bk_build.sh
bk_fetch_source "$REPO" "$code" "$BRANCH" "$SOURCE_COMMIT"

DIR=$code

cd $DIR
BIN=Simulation.x
case "$system" in
    Camphor3)
        module switch PrgEnvIntel PrgEnvIntel/2023
        mkdir -p exe
        cd src_f90_omp_host
        make -j8 fc=mpiifx
        mkdir -p ../../artifacts/mhd_cpu_input
        cp ../exe/$BIN ../../${artdir}/
        cp config.f90 main.f90 ../../artifacts/mhd_cpu_input/
        ;;
    GenkaiA|Flow2_Type1)
        if [[ $system == GenkaiA ]]; then
            source "$BK_BENCHKIT_ROOT/scripts/site/genkai/environment.sh"
            genkai_intel
        else
            module purge
            module load oneapi/2026.1.0 impi/2021.18
        fi
        cd src_f90_omp_host
        make -j4 fc=mpiifx
        cp ../exe/"$BIN" ../../"${artdir}"
        mkdir -p ../../"${artdir}"/mhd_cpu_input
        cp config.f90 main.f90 ../../"${artdir}"/mhd_cpu_input/
        ;;
    MiyabiC)
	cd src_f90_omp_host
	echo "Compile cods in $(pwd)"
	make
	echo "Executable is ${BIN} and copied to ${artdir}"
	cp ../exe/$BIN ../../${artdir}
	;;
    Grand_G)
        source "$BK_BENCHKIT_ROOT/scripts/site/grand.sh"
        grand_load_modules nvidia/25.11 nv-hpcx/25.11
        mkdir -p exe
        cd src_f90_acc_device
        make -j4 fc=mpifort foptopenacc="-acc -gpu=cc90 -mcmodel=medium"
        mkdir -p ../../artifacts/mhd_gpu_input
        cp ../exe/"$BIN" ../../artifacts/
        cp config.f90 main.f90 ../../artifacts/mhd_gpu_input/
        ;;
    MiyabiG)
	cd src_f90_acc_device
	echo "Compile cods in $(pwd)"
	make
	echo "Executable is ${BIN} and copied to ${artdir}"
	cp ../exe/$BIN ../../${artdir}
	;;
# in the future, we may add this
#    MiyabiG/OpenMP)
#	cd src_f90_omp_device
#	echo "Compile cods in $(pwd)"
#	make
#	echo "Executable is ${BIN} and copied to ${artdir}"
#	cp ../exe/$BIN ../../${artdir}
#	;;
    *)
	echo "Unknown system: $system"
	exit 1
	;;
esac

echo "Storing executables and related artifacts for subsequent CI/CD jobs."
