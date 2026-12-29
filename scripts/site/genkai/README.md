# Single-node benchmarks on Genkai

The existing cross-build route builds on the login node and runs each job under PJM. Generate the matrix with `bash scripts/matrix_generate.sh system=GenkaiA` or `system=GenkaiB`. Include `scripts/site/genkai/environment.sh` in `BK_BUILD_CACHE_EXTRA_INPUTS` when using the build cache.

## GenkaiA

QWS CASE0, GENESIS APOA1, SBD, LQCD DW and MHDTurbulence use Intel 2023.2 and Intel MPI 2021.10.0 with shared memory. GENESIS nonbonded kernels use GCC Toolset 13. QWS and the kernels restore public source files on the compute node. GENESIS checks out the APOA1 inputs there. These jobs need outbound HTTPS access to GitHub.

The LQCD AVX-512 solver requires the Chiral representation. The run script adjusts the working copy of the input. The MHDTurbulence CPU case uses a fixed grid of 4 × 12 × 2 MPI ranks.

## GenkaiB

FSDP-LLM and OmniLearned use one node with four H100 GPUs, one process per GPU and local NCCL communication. FSDP-LLM runs the BF16 1B model with a micro-batch of four. OmniLearned uses the medium top configuration with a batch size of 64 per GPU.

Set `BK_GENKAI_ROOT` to a directory visible to both build and run jobs. It defaults to `$HOME/.local/share/benchkit/genkai`. Prepare a Python 3.11 environment under `venv/` with PyTorch 2.11.0 (CUDA 12.6), NumPy, Transformers 4.57.6 and the dependencies of the OmniLearned revision in `programs/omnilearned/source.env`. Both builds run `pip check` and record installed packages. The environment stays outside the artifacts.

Stage the OmniLearned `top/` dataset, including training and validation manifests, under `data/`. Set `BK_OMNILEARNED_DATA` to override the parent directory of `top/`. Jobs can use a read-only environment and dataset.

If a launcher loads the required modules before starting a job, preserve their environment and set `BK_GENKAI_PRELOADED=1`. Otherwise leave it unset so the scripts load the modules.
