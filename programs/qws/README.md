# QWS Benchkit Integration Notes

This directory owns QWS-specific build, run, and estimation settings. Shared
Benchkit CI, top-level estimation packages, and section packages should not
depend on QWS-local variables or dummy section names.

## Grand Chariot 2

Both routes use Intel MPI and the single-rank CASE0 reference. Grand_C uses
64 OpenMP threads on two CPU sockets. Grand_G runs the same CPU workload
with 16 threads in a one-GPU `sg` allocation. The build ships the
reference and validation script so the run can work offline.

## Flow2

Both Flow2 routes initially run CPU-only CASE0 on one node with one MPI rank.
Thread counts and time limits are application settings in `list.csv`, not
full-node scheduler reservation sizes. Other MPI layouts are rejected because
CASE0 has a single-rank process grid.

| System | Modules | Build location |
| --- | --- | --- |
| `Flow2_Type1` | `oneapi/2026.1.0`, `impi/2021.18` | Login node, separate from the PBS run job |
| `Flow2_Type2` | `nvhpc/26.5`, `nv-hpcx/26.5` | ARM64 compute node, inside the PBS run job |

Type I uses Intel MPI wrappers with an explicit `-march=x86-64-v4` target for
AMD CPUs instead of QWS's Intel-only `-xCORE-AVX512` default. See the
[Intel compiler target documentation](https://www.intel.com/content/www/us/en/docs/dpcpp-cpp-compiler/developer-guide-reference/2024-0/march.html).
Type II uses QWS's Grace CPU implementation, with `mpic++ -mp` for C++/OpenMP;
it does not offload to the GPUs reserved by the single-node queue. Its time
limit includes compilation. Both routes retain QWS's output validation and
solver-time FOM extraction.

Module loading has been checked on both node types. The single-node queues
accept `select` with MPI/OpenMP layout and determine CPU/GPU reservations
without explicit `ncpus` or `ngpus`. Held-job acceptance has been checked, but
QWS compilation and execution still require validation on the actual nodes.

## Camphor3

The default is one node with two MPI ranks, one per socket, and 56 OpenMP
threads per rank. Two ranks use the existing `CASE1` process grid and reference;
a single-rank run uses `CASE0`. Other process grids and thread counts above 56
are rejected on this route.

Slurm binds ranks to sockets using block CPU distribution. The launcher inherits
the site's logical CPU count rather than overriding it with the OpenMP thread
count. Intel MPI uses a socket pinning domain, and OpenMP uses `cores` / `close`.
See [Intel MPI's OpenMP interoperability reference](https://www.intel.com/content/www/us/en/docs/mpi-library/developer-reference-linux/2021-14/interoperability-with-openmp-api.html).

Single-rank comparisons favor keeping this small workload within one socket.
The two-rank default has local wrapper validation; its performance has not yet
been measured on the compute nodes.

## Estimation Sections

`programs/qws/estimate.sh` is a reference lightweight app wrapper. It declares
the section names and the section-package mapping locally. QWS production runs
do not emit section timing metadata until those timings are measured by QWS
itself.
`parse_timing.sh` records the current QWS timing table and optional
`QWS_TIMER_SCHEMA_*` markers as `results/qws_timing_<Exp>.json` artifacts when
they are present, then registers them through Benchkit's common
`timing_observations` manifest. These artifacts are measurement evidence only;
they are not converted into `SECTION:` / `OVERLAP:` records until the QWS-owned
timer IDs and overlap windows are reviewed as reusable section metadata.

Current reference sections are:

```text
prepare_rhs
compute_hopping
compute_solver
halo_exchange
allreduce
write_result
```

The reference overlap is:

```text
compute_hopping,halo_exchange
```

Previous test scaffolding emitted synthetic section timings and dummy artifacts
as fractions of the benchmark FOM. That path is disabled for production because
fake section data is easy to confuse with measured application data.
The `estimate.disabled` marker also prevents CI matrix generation from adding
QWS estimate jobs on estimate-target systems such as MiyabiG and RC_GH200.

## Responsibility Split

QWS-owned code should decide:

- which application sections exist
- how section timings are obtained from QWS output or test fixtures
- which section package each section should use

Common Benchkit code should handle:

- package loading and fallback
- section and overlap composition
- current/future system Estimate JSON construction
- result-server artifact upload and portal rendering

Benchkit-local QWS glue may normalize QWS output into app artifacts, but should
not decide that a nested or inclusive timer is an additive section without a
QWS-side mapping.
