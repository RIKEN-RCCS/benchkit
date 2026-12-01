# SALMON benchmark

`build.sh` selects the site's existing SALMON source ref and compiler settings.
`SALMON_SOURCE_COMMIT` can require a full commit SHA without changing that ref.
Build artifacts contain the executable; the benchmark input is supplied
separately by the application.
The GH200 build backports the upstream OpenACC Ewald loop-bound fix to v.2.2.2.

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
