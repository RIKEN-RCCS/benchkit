#!/bin/bash
# Load the same compiler and MPI on the login node and in non-interactive PBS jobs.
grand_load_modules() {
    if ! type module >/dev/null 2>&1; then
        # shellcheck disable=SC1091
        source /etc/profile.d/modules.sh || return 1
    fi
    # A non-login PBS shell may lack the root normally set by the site profile.
    if [[ -z ${MOD_GIT_ROOTDIR:-} ]]; then
        local path
        local -a paths
        IFS=: read -r -a paths <<< "${MODULEPATH:-}"
        for path in "${paths[@]}"; do
            if [[ $path == */modulefiles/* && -d ${path%%/modulefiles/*}/modulefiles_master ]]; then
                export MOD_GIT_ROOTDIR="${path%%/modulefiles/*}"
                break
            fi
        done
    fi
    module purge || return 1
    module load "$@" || return 1
}

# Login and compute nodes share HOME. Keep the multi-GB PyTorch installation
# outside the GitLab artifacts, and serialize first use by concurrent builds.
grand_python_env() {
    local app=$1
    GRAND_VENV="${BK_GRAND_VENV_ROOT:-$HOME/.cache/benchkit/grand}/$app-py311-torch2.11"
}

grand_require_gpu() {
    grand_load_modules cuda/13.0.2 || return 1
    grand_python_env "$1"
    if [[ ! -f "$GRAND_VENV/.ready" ]]; then
        echo "Grand: build $1 before running it ($GRAND_VENV is missing)" >&2
        return 1
    fi
    "$GRAND_VENV/bin/python" -c 'import torch; torch.cuda.init()'
}

grand_install_python() (
    set -e
    local app=$1
    shift
    grand_load_modules cuda/13.0.2
    grand_python_env "$app"
    umask 077
    mkdir -p "$(dirname "$GRAND_VENV")"
    exec 9>"$GRAND_VENV.lock"
    flock 9
    if [[ ! -f "$GRAND_VENV/.ready" ]]; then
        python3.11 -m venv "$GRAND_VENV"
        "$GRAND_VENV/bin/python" -m pip install --upgrade pip
        "$GRAND_VENV/bin/python" -m pip install "torch==2.11.0" "$@"
        "$GRAND_VENV/bin/python" -m pip check
        touch "$GRAND_VENV/.ready"
    fi
)
