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
    Flow2_Type1)
        module purge
        module load oneapi/2026.1.0 impi/2021.18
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
    MiyabiG)
	cd src_f90_acc_device
	echo "Compile cods in $(pwd)"
	make
	echo "Executable is ${BIN} and copied to ${artdir}"
	cp ../exe/$BIN ../../${artdir}
	;;
    RIKYU)
	module load nvhpc-hpcx-cuda13/26.5
	# Portability fixes; skipped when already upstream
	grep -q "integer,dimension(8) :: seed" src_f90_omp_host/main.f90 || \
	    patch -p1 < ../programs/${code}/patches/random_seed_put_size.patch
	grep -q "acc_init(acc_device_nvidia)" src_f90_acc_device/main.f90 || \
	    patch -p1 < ../programs/${code}/patches/acc_init_before_mpi.patch
	# ntiles is compile-time: one binary per list.csv rank count
	cd src_f90_acc_device
	for tiles in 1 4 8; do
	    make clean >/dev/null 2>&1 || true
	    sed -i "s/ntiles(3) = \[.*,.*,.*\]/ntiles(3) = [ ${tiles},1,1 ]/" config.f90
	    make > /dev/null
	    echo "Executable is "${BIN}".t"${tiles}" and copied to "${artdir}
	    cp ../exe/$BIN ../../${artdir}/${BIN}.t${tiles}
	done
	;;
    RC_GH200)
	module load system/qc-gh200 nvhpc-hpcx-cuda12/25.7
	# Portability fixes; skipped when already upstream
	grep -q "integer,dimension(8) :: seed" src_f90_omp_host/main.f90 || \
	    patch -p1 < ../programs/${code}/patches/random_seed_put_size.patch
	grep -q "acc_init(acc_device_nvidia)" src_f90_acc_device/main.f90 || \
	    patch -p1 < ../programs/${code}/patches/acc_init_before_mpi.patch
	# Single GPU only; the shipped default ntiles=[1,1,1] already matches,
	# so no config.f90 edit is needed -- just name the binary to match
	# run.sh's ${BIN}.t${NP} convention (NP=1).
	cd src_f90_acc_device
	make
	echo "Executable is "${BIN}".t1 and copied to "${artdir}
	cp ../exe/$BIN ../../${artdir}/${BIN}.t1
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
