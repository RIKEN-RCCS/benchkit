#!/bin/bash
set -e
set -x
system="$1"

REPO_DIR="genesis"
REPO_URL="${GENESIS_REPO_URL:-https://github.com/genesis-release-r-ccs/${REPO_DIR}.git}"
BRANCH="${GENESIS_BRANCH:-main}"
SOURCE_COMMIT="${GENESIS_SOURCE_COMMIT:-}"

source scripts/bk_build.sh

run_genesis_rikyu_in_container() {
    local image="${GENESIS_RIKYU_SIF:-/shared/software/hpc-dev-container/hpc_dev.sif}"
    local apptainer_bin="${GENESIS_RIKYU_APPTAINER:-apptainer}"
    local binds="${PWD}:${PWD}"
    local expected_image_sha256="${GENESIS_RIKYU_SIF_SHA256:-${BK_GENESIS_RIKYU_SIF_SHA256:-}}"
    local image_sha256=""

    if [ "${GENESIS_RIKYU_IN_CONTAINER:-false}" = "true" ]; then
        return 0
    fi
    if [ ! -f "$image" ]; then
        echo "GENESIS RIKYU container image not found: $image" >&2
        exit 1
    fi
    if ! command -v "$apptainer_bin" >/dev/null 2>&1; then
        echo "Apptainer command not found for GENESIS RIKYU container: $apptainer_bin" >&2
        exit 1
    fi
    if ! image_sha256=$(bk_verify_file_sha256 "$image" "$expected_image_sha256" "GENESIS RIKYU container image"); then
        exit 1
    fi

    if [ -n "${GENESIS_RIKYU_APPTAINER_BINDS:-}" ]; then
        binds="${binds},${GENESIS_RIKYU_APPTAINER_BINDS}"
    fi

    echo "Running GENESIS RIKYU build in Apptainer image: $image"
    "$apptainer_bin" exec --nv --bind "$binds" --pwd "$PWD" \
        --env GENESIS_RIKYU_IN_CONTAINER=true \
        --env "BK_BENCHKIT_ROOT=$PWD" \
        --env "BK_SYSTEM=${BK_SYSTEM:-$system}" \
        --env "BK_SOURCE_CONTAINER_PATH=$image" \
        --env "BK_SOURCE_CONTAINER_SHA256=$image_sha256" \
        "$image" bash -c '
            export PATH="${BK_BENCHKIT_ROOT}/scripts/build_tool_wrappers:${PATH}"
            exec bash "$@"
        ' _ "$0" "$@"
    exit $?
}

if [ "$system" = "RIKYU" ]; then
    run_genesis_rikyu_in_container "$@"
fi

echo "[${REPO_DIR}] Building on system: $system"
mkdir -p artifacts

bk_fetch_source "${REPO_URL}" "${REPO_DIR}" "${BRANCH}" "${SOURCE_COMMIT}"

cd ${REPO_DIR} || {
    echo "Failed to enter ${REPO_DIR}"
	exit 1
}

# Append flags without losing values that a site module or CI variable already
# set before this build script runs.
append_env_flags() {
    local var_name="$1"
    local new_flags="$2"
    local current_flags="${!var_name:-}"

    if [ -n "$new_flags" ]; then
        if [ -n "$current_flags" ]; then
            export "${var_name}=${current_flags} ${new_flags}"
        else
            export "${var_name}=${new_flags}"
        fi
    fi
}

# Resolve the CUDA root for NVIDIA GPU builds. Some compiler stacks put nvcc in
# a compiler bin directory while libcudart lives in a sibling cuda directory, so
# command -v nvcc alone is not enough for GENESIS configure.
detect_cuda_path() {
    local nvcc_path=""
    local nvcc_prefix=""
    local nvhpc_root=""
    local cuda_candidate=""

    if [ -n "${CUDA_HOME:-}" ]; then
        printf '%s\n' "$CUDA_HOME"
        return 0
    fi
    if [ -n "${CUDA_PATH:-}" ]; then
        printf '%s\n' "$CUDA_PATH"
        return 0
    fi
    if ! nvcc_path=$(command -v nvcc 2>/dev/null); then
        return 1
    fi

    nvcc_prefix=$(cd "$(dirname "$(dirname "$nvcc_path")")" && pwd)
    nvhpc_root=$(cd "$(dirname "$nvcc_prefix")" && pwd)
    for cuda_candidate in "${nvhpc_root}"/cuda/* "${nvhpc_root}"/cuda; do
        if [ -f "${cuda_candidate}/lib64/libcudart.so" ] || [ -f "${cuda_candidate}/targets/sbsa-linux/lib/libcudart.so" ]; then
            printf '%s\n' "$cuda_candidate"
            return 0
        fi
    done

    if [ -d "${nvcc_prefix}/include" ]; then
        printf '%s\n' "$nvcc_prefix"
        return 0
    fi

    return 1
}

# Export CUDA include/library flags in the forms GENESIS configure currently
# checks. The sbsa-linux paths are needed by GH200-style NVHPC installations.
configure_cuda_environment() {
    local cuda_prefix="$1"
    local cuda_arch="$2"
    local incflags=""
    local ldflags=""
    local inc_dir=""
    local lib_dir=""
    local cudart_lib=""

    [ -n "$cuda_prefix" ] || return 0

    export CUDA_HOME="$cuda_prefix"
    export CUDA_PATH="$cuda_prefix"

    for inc_dir in \
        "${cuda_prefix}/include" \
        "${cuda_prefix}/targets/sbsa-linux/include" \
        "${cuda_prefix}/targets/sbsa-linux/include/nvtx3"; do
        if [ -d "$inc_dir" ]; then
            incflags="${incflags:+${incflags} }-I${inc_dir}"
        fi
    done

    for lib_dir in \
        "${cuda_prefix}/targets/sbsa-linux/lib" \
        "${cuda_prefix}/lib64"; do
        if [ -d "$lib_dir" ]; then
            ldflags="${ldflags:+${ldflags} }-L${lib_dir}"
        fi
    done

    for cudart_lib in \
        "${cuda_prefix}/targets/sbsa-linux/lib/libcudart.so" \
        "${cuda_prefix}/lib64/libcudart.so"; do
        if [ -f "$cudart_lib" ]; then
            export GENESIS_CUDART_LIB="$cudart_lib"
            break
        fi
    done

    append_env_flags CPPFLAGS "$incflags"
    append_env_flags NVCCFLAG "$incflags"
    append_env_flags LDFLAGS "$ldflags"

    if [ "$cuda_arch" = "90" ] || [ "$cuda_arch" = "sm_90" ]; then
        append_env_flags NVCCFLAG '--generate-code=arch=compute_90,code="sm_90,compute_90"'
    fi
}

# GENESIS still includes the legacy NVTX header. Newer CUDA/NVHPC stacks install
# the compatibility header below nvtx3, so patch the checked-out source locally.
apply_genesis_nvtx_include_patch() {
    local target="src/spdyn/gpu_sp_energy.cu"

    if [ -f "$target" ] && grep -q 'nvToolsExt.h' "$target" && ! grep -q 'nvtx3/nvToolsExt.h' "$target"; then
        sed -i -e 's|nvToolsExt.h|nvtx3/nvToolsExt.h|g' "$target"
    fi
}

# The upstream configure.ac recognizes pgfortran but not nvfortran. Treating
# nvfortran as the same compiler family keeps the rest of GENESIS' PGI/NVHPC
# configuration path active without carrying a fork of the source tree.
apply_genesis_nvfortran_configure_patch() {
    if [ ! -f configure.ac ] || grep -q 'x"${vtok}" = x"nvfortran"' configure.ac; then
        return 0
    fi

    perl -0pi -e 's/(elif test x"\$\{vtok\}" = x"pgfortran"; then\s+FC_ACT="pgf90"\s+break)/elif test x"\${vtok}" = x"nvfortran"; then\nFC_ACT="pgf90"\nbreak\n\1/' configure.ac
    if ! grep -q 'x"${vtok}" = x"nvfortran"' configure.ac; then
        echo "Failed to patch configure.ac for nvfortran detection" >&2
        exit 1
    fi
}

# Replace obsolete PGI CUDA flags with NVHPC flags and remove options that fail
# on aarch64 NVIDIA GPU nodes. This keeps the patch local to the CI checkout.
apply_genesis_nvhpc_configure_flags_patch() {
    if [ ! -f configure.ac ]; then
        return 0
    fi

    GENESIS_NVHPC_GPU_FLAGS="${GENESIS_NVHPC_GPU_FLAGS:--cuda -gpu=cc90}" \
    perl -0pi -e '
        my $cudart_lib = $ENV{"GENESIS_CUDART_LIB"};
        my $gpu_flags = $ENV{"GENESIS_NVHPC_GPU_FLAGS"};
        if ($cudart_lib) {
            s/-L\$\{cuda_lib_path\} -lcudart/$cudart_lib/g;
        }
        s/-Mcuda/$gpu_flags/g;
        s/[[:space:]]+-Msmartalloc=huge//g;
        s/[[:space:]]+-Mipa=fast,inline//g;
        s/[[:space:]]+-fastsse//g;
        s/[[:space:]]+-pc 64//g;
        s/[[:space:]]+-mcmodel=medium//g;
        s/\n[[:space:]]*AC_DEFINE\(PGICUDA, 1, \[defined if pgi and cuda are used\.\]\)//g;
        s/\n[[:space:]]*DEFINED_VARIABLES\+=" -DPGICUDA"//g;
    ' configure.ac
    if grep -q 'PGICUDA' configure.ac; then
        echo "Failed to patch configure.ac for NVHPC PGICUDA handling" >&2
        exit 1
    fi
}

# GENESIS releases vary between shipping bootstrap and relying on autoreconf.
bootstrap_genesis() {
    if [ -x ./bootstrap ]; then
        bash ./bootstrap
    else
        autoreconf -i
    fi
}

# Shared configuration for NVIDIA GPU systems. env_prefix lets each site
# override modules, compilers, CUDA path, GPU arch, and configure args without
# duplicating the whole build block for MiyabiG/RC_GH200/RIKYU.
configure_genesis_nvidia_gpu() {
    local system_name="$1"
    local env_prefix="$2"
    local default_module="$3"
    local module_var="${env_prefix}_MODULE"
    local fc_var="${env_prefix}_FC"
    local cc_var="${env_prefix}_CC"
    local cxx_var="${env_prefix}_CXX"
    local f77_var="${env_prefix}_F77"
    local config_args_var="${env_prefix}_CONFIG_ARGS"
    local gpu_arch_var="${env_prefix}_GPU_ARCH"
    local cuda_path_var="${env_prefix}_CUDA_PATH"
    local lapack_libs_var="${env_prefix}_LAPACK_LIBS"
    local ppflags_var="${env_prefix}_PPFLAGS"
    local compiler_family_var="${env_prefix}_COMPILER_FAMILY"
    local default_ppflags="-traditional-cpp -traditional -D_SINGLE -DHAVE_MPI_GENESIS -DOMP -DFFTE -DUSE_GPU"
    local gpu_arch_value="${!gpu_arch_var:-sm_90}"
    local cuda_arch_number="${gpu_arch_value#sm_}"
    local gpu_arch="sm_${cuda_arch_number}"
    local compiler_family="${!compiler_family_var:-nvhpc}"
    local cuda_prefix=""

    local module_name="${!module_var:-$default_module}"
    if [ "$module_name" != "none" ]; then
        if ! type module >/dev/null 2>&1; then
            source /etc/profile.d/modules.sh
        fi
        read -r -a module_names <<< "$module_name"
        module load "${module_names[@]}"
    fi

    # GENESIS configure probes compiler versions through this variable.
    version="--version"
    FC="${!fc_var:-mpif90}"
    CC="${!cc_var:-mpicc}"
    CXX="${!cxx_var:-mpicxx}"
    F77="${!f77_var:-mpif77}"

    cuda_prefix="${!cuda_path_var:-}"
    if [ -z "$cuda_prefix" ]; then
        cuda_prefix=$(detect_cuda_path || true)
    fi
    configure_cuda_environment "$cuda_prefix" "$cuda_arch_number"
    if [ "$compiler_family" = "nvhpc" ]; then
        export GENESIS_NVHPC_GPU_FLAGS="${GENESIS_NVHPC_GPU_FLAGS:--cuda -gpu=cc${cuda_arch_number}}"
    fi

    # Site-specific CONFIG_ARGS is a full replacement. Otherwise use a portable
    # single-precision MPI/OpenMP GPU configuration and add CUDA/LAPACK only when
    # the corresponding site paths are available.
    if [ -n "${!config_args_var:-}" ]; then
        read -r -a CONFIG_ARGS <<< "${!config_args_var}"
    else
        CONFIG_ARGS=(--enable-single --with-simd=auto --enable-mpi --without-lapack --enable-gpu --enable-openmp "--with-gpuarch=${gpu_arch}")
        if [ -n "$cuda_prefix" ]; then
            CONFIG_ARGS+=("--with-cuda=${cuda_prefix}")
        fi
        if [ -n "${!lapack_libs_var:-}" ]; then
            export LAPACK_LIBS="${!lapack_libs_var}"
            CONFIG_ARGS=("${CONFIG_ARGS[@]/--without-lapack/--with-lapack}")
            CONFIG_ARGS+=("LAPACK_LIBS=${!lapack_libs_var}")
        fi
    fi

    append_env_flags PPFLAGS "${!ppflags_var:-$default_ppflags}"

    apply_genesis_nvtx_include_patch
    if [ "$compiler_family" = "nvhpc" ]; then
        apply_genesis_nvfortran_configure_patch
        apply_genesis_nvhpc_configure_flags_patch
    fi
    echo "Configured ${system_name} as NVIDIA GPU build (${compiler_family}, ${gpu_arch})"
}

make_args=(-j)
case "$system" in
    Flow2_Type2)
        module purge
        module load nvhpc/26.5 nv-hpcx/26.5
        source "$BK_BENCHKIT_ROOT/programs/genesis/flow2_type2_env.sh"
        FC=mpif90
        CC=mpicc
        F77=mpif90
        CXX=mpic++
        apply_genesis_nvfortran_configure_patch
        apply_genesis_nvhpc_configure_flags_patch
        # Some PGI options start immediately after a quote, so the shared
        # whitespace-based patch above does not remove them. Neither belongs
        # in the native ARM CPU configuration.
        perl -0pi -e 's/(?<=[\s"])-fastsse\b//g; s/(?<=[\s"])-m64\b//g; s/(?<=[\s"])-Msmartalloc=huge//g; s/(?<=[\s"])-Mipa=fast,inline//g; s/(?<=[\s"])-pc 64//g; s/(?<=[\s"])-mcmodel=medium//g' configure.ac
        # Upstream configure preserves FFLAGS but replaces FCFLAGS.
        # Match the validated main Fortran compilation options.
        export FFLAGS="-O2 -mp -Mflushz" CFLAGS="-O3"
        export FCFLAGS="$FFLAGS"
        CONFIG_ARGS=(--enable-mixed --enable-mpi --enable-openmp --with-simd=auto --without-lapack)
        make_args=(-j4)
        version="--version"
        ;;
    Grand_C|Flow2_Type1)
        if [[ "$system" == Grand_C ]]; then
            source "$BK_BENCHKIT_ROOT/scripts/site/grand.sh"
            grand_load_modules intel/2025.3.0 impi/2021.17
        else
            module purge
            module load oneapi/2026.1.0 impi/2021.18
        fi
        FC=mpiifx
        CC=mpiicx
        F77=mpiifx
        CXX=mpiicpx
        CONFIG_ARGS=(--enable-mixed --enable-mpi --enable-openmp --with-simd=auto)
        make_args=(-j4)
        version="--version"
        ;;
    GenkaiA|Camphor3)
        if [[ $system == GenkaiA ]]; then
            source "$BK_BENCHKIT_ROOT/scripts/site/genkai/environment.sh"
            genkai_intel
        else
            module switch PrgEnvIntel PrgEnvIntel/2023
        fi
        FC=mpiifort
        CC=mpiicc
        F77=mpiifort
        CXX=mpiicpc
        CONFIG_ARGS=(--enable-mixed --enable-mpi --enable-openmp --with-simd=CORE-AVX512)
        make_args=(-j8)
        version="--version"
        ;;
    Fugaku)
	# Retain the existing configuration value although this entrypoint does not consume it.
	# shellcheck disable=SC2034
	comp=frtpx
	FC=mpifrtpx
	CC=mpifccpx
	CONFIG_ARGS=(--host=Fugaku --enable-mixed)
	version="--version"
	;;

    # FugakuLN retired; previous LN build kept for reference.
    # FugakuLN)
	# . /vol0004/apps/oss/spack/share/spack/setup-env.sh
	# spack load /77gzpid #  gcc@13.2.0 linux-rhel8-skylake_avx512
	# spack load /bnrldb2 # openmpi@4.1.6 linux-rhel8-cascadelake
	# spack load /on6q3ar # openblas@0.3.34 linux-rhel8-cascadelake / gcc@13.2.0
	# version="-v"
	# FC=mpif90
	# CC=mpicc
    # LAPACK_LIBS="-L/vol0004/apps/oss/spack-v0.21/opt/spack/linux-rhel8-cascadelake/gcc-13.2.0/openblas-0.3.24-on6q3arf3iucukiz4tfai26noq3kz4a7/lib/ -lopenblas"
	# CONFIG_ARGS=(--enable-mixed "LAPACK_LIBS=$LAPACK_LIBS")
	# ;;

    MiyabiG)
    configure_genesis_nvidia_gpu "$system" GENESIS_MIYABIG none
	;;

    RC_GH200)
    configure_genesis_nvidia_gpu "$system" GENESIS_GH200 "nvhpc-hpcx/26.9"
	;;

    RIKYU)
    export GENESIS_RIKYU_COMPILER_FAMILY="${GENESIS_RIKYU_COMPILER_FAMILY:-gnu}"
    export GENESIS_RIKYU_GPU_ARCH="${GENESIS_RIKYU_GPU_ARCH:-sm_100}"
    export GENESIS_RIKYU_MODULE="${GENESIS_RIKYU_MODULE:-none}"
    configure_genesis_nvidia_gpu "$system" GENESIS_RIKYU "$GENESIS_RIKYU_MODULE"
	;;

    *)
    echo "Unknown system: $system"
    exit 1
    ;;
esac

echo "FC=$FC"
echo "CC=$CC"
echo "CXX=${CXX:-}"
echo "F77=${F77:-}"
echo "configure args: ${CONFIG_ARGS[*]}"

bootstrap_genesis
configure_env=(CC="$CC" FC="$FC")
if [ -n "${CXX:-}" ]; then
    configure_env+=(CXX="$CXX")
fi
if [ -n "${F77:-}" ]; then
    configure_env+=(F77="$F77")
fi
if [[ "$system" == Flow2_Type2 ]]; then
    configure_env+=(FFLAGS="$FFLAGS" FCFLAGS="$FCFLAGS")
fi
./configure "${configure_env[@]}" "${CONFIG_ARGS[@]}"
if [[ "$system" == Flow2_Type2 ]]; then
    bash "$BK_BENCHKIT_ROOT/programs/genesis/verify_fortran_flags.sh" "$FFLAGS" src/lib/Makefile src/spdyn/Makefile
fi
apply_genesis_nvtx_include_patch
if ! make "${make_args[@]}" > make.log 2>&1; then
    echo "make failed. Error-like lines from make.log:" >&2
    grep -n -i -E 'error|fatal|undefined reference|no such file|cannot|failed|unknown switch|unsupported|stop\.' make.log | tail -n 200 >&2 || true
    echo "make failed. Last 1000 lines of make.log:" >&2
    tail -n 1000 make.log >&2 || true
    exit 1
fi
if [[ "$system" == Flow2_Type2 ]]; then
    bash "$BK_BENCHKIT_ROOT/programs/genesis/verify_fortran_flags.sh" --compile-log "$FFLAGS" make.log
    cp make.log ../results/genesis_fortran_compile.log
fi
make install
cp "bin/spdyn" "../artifacts/"
if [[ "$system" == Grand_C ]]; then
    # Fetch the independent p8 input on the login node, preserving build provenance.
    input_repo=../genesis_benchmark_input
    input_path=npt/genesis2.0beta_3.5fs/apoa1
    if [[ ! -d "$input_repo/.git" ]]; then
        git clone --branch "${GENESIS_INPUT_BRANCH:-main}" \
            https://github.com/genesis-release-r-ccs/genesis_benchmark_input.git "$input_repo"
    fi
    if [[ -n "${GENESIS_INPUT_COMMIT:-}" ]]; then
        [[ "$GENESIS_INPUT_COMMIT" =~ ^[0-9a-f]{40}$ ]] || exit 1
        git -C "$input_repo" checkout --detach "$GENESIS_INPUT_COMMIT"
    fi
    mkdir -p "../artifacts/$input_path" ../artifacts/inputs
    cp "$input_repo/$input_path/p8.inp" "../artifacts/$input_path/"
    cp -a "$input_repo/inputs/apoa1" ../artifacts/inputs/
    git -C "$input_repo" rev-parse HEAD > ../artifacts/input_commit
fi
echo "done."

"${FC}" "${version}"

cd ..
