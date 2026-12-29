#!/bin/bash
# Source only for the single-node Genkai rows.
genkai_intel() {
    if [[ ${BK_GENKAI_PRELOADED:-0} != 1 ]]; then
        if ! type module >/dev/null 2>&1; then source /usr/share/Modules/init/bash; fi
        module purge
        module load intel/2023.2 impi/2021.10.0
    fi
    export I_MPI_FABRICS=shm I_MPI_HYDRA_BOOTSTRAP=fork I_MPI_PIN=1 I_MPI_PIN_DOMAIN=omp
    export MKL_NUM_THREADS=1 OMP_STACKSIZE=128M OMP_PLACES=cores OMP_PROC_BIND=close
    ulimit -s unlimited
}
genkai_gpu() {
    [[ $1 == 1 && $2 == 4 ]] || {
        echo 'GenkaiB requires one full node with four ranks' >&2; return 1
    }
    export TMPDIR=/tmp NCCL_IB_DISABLE=1 NCCL_SOCKET_IFNAME=lo MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
    export HF_HUB_OFFLINE=1 PYTHONNOUSERSITE=1
}
# Keep multi-GB CUDA dependencies out of GitLab's artifacts archive.
genkai_runtime() {
    GENKAI_ROOT=${BK_GENKAI_ROOT:-$HOME/.local/share/benchkit/genkai}
    GENKAI_VENV=$GENKAI_ROOT/venv
    if [[ ! -x $GENKAI_VENV/bin/python ]]; then
        echo 'Missing Genkai GPU runtime. See scripts/site/genkai/README.md' >&2
        return 1
    fi
}
