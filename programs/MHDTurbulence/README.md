# MHDTurbulence

Camphor3 builds the upstream `src_f90_omp_host` CPU implementation using
`PrgEnvIntel/2023` and `mpiifx`. The upstream compile-time KH configuration
and initial conditions are preserved and recorded under
`artifacts/mhd_cpu_input`. No external input dataset is required.

The current configuration uses a 300 × 300 × 10 grid, a 4 × 12 × 2 MPI
decomposition (96 ranks), and physical end time 3.0. The initial Camphor3
configuration is one node, 96 MPI ranks, one OpenMP thread per rank, and a
thirty-minute limit with site-default memory. This configuration is enabled in `list.csv` after direct Slurm and
Jacamar validation.

The run consumes artifacts independently of the source checkout and saves
its log, diagnostics, and snapshots under `results/mhd_run`. Like the
existing MiyabiC entrypoint, it requires successful command execution and
available simulation-time and time-per-cell values before emitting results.
FOM retains cell updates per second, and the total section retains the
simulation loop time.

The upstream `RealTimeAnalysis` diagnostic output and documented KH growth
comparison are available for application-level review. An automated
numerical pass/fail check is not invoked by this entrypoint.

## Grand_G

The OpenACC build uses `src_f90_acc_device` with NVIDIA HPC SDK and HPC-X
25.11 targeting H100 (cc90). The upstream KH configuration uses a 1 × 1 × 1
MPI decomposition. The job launches one rank on one GPU and records the
compiled-in input files from `artifacts/mhd_gpu_input`. The cell/s metric
uses the same timing fields as the CPU implementation.
