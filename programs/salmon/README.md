# SALMON benchmark

Every system builds the same pinned commit from SALMON's `FugakuNEXT-CUDA`
branch. Set `SALMON_SOURCE_COMMIT` to test a different commit across systems.
GH200, DGX Spark, and RIKYU enable the CUDA kernels for their GPU architecture.
Fugaku and Genoa build the CPU path from the same source. The source provenance
records the resolved commit. Build artifacts contain the executable and the
application supplies the benchmark input separately.

All enabled systems run TDDFT from a pre-staged, folded ground-state restart.
GH200, DGX Spark, and Genoa share the 2×2×2 R-CCS Cloud case. Fugaku and
RIKYU use their site-staged 3×3×3 cases. Set `BK_SALMON_RESTART_DIR` to
override the site default. The directory contains `restart/`, the TDDFT
namelist, and its pseudopotentials. The run links the restart and copies the
namelist and pseudopotentials locally. Layout edits apply to the copy.

RIKYU's four-process-per-node case runs both orbital and mixed decompositions.
For each run, the FOM is the maximum across MPI ranks of SALMON's
`rt iterations` timer in seconds. It excludes the restart read and uses FOM
version `rt_iterations_max_s_folded_restart`. Missing, nonnumeric or
nonpositive timer values fail the run. The completion marker and timer validate
execution. Numerical accuracy requires separate checks.
