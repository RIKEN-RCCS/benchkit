# CI Execution Control / CI実行制御

この文書は、Benchkit における GitHub Actions と GitLab CI の発火条件・運用方針を説明します。

This document describes how Benchkit controls GitHub Actions and GitLab CI execution.

Benchkit では、GitHub を公開開発リポジトリとして使い、GitLab CI を重いベンチマーク実行に使います。基本方針は、pull request では重いCIを自動発火させず、必要な場合にmaintainerが明示的にGitLab CIを起動することです。

Benchkit uses GitHub as the public development repository and GitLab CI for benchmark execution. The default policy is to keep pull requests lightweight and run heavy benchmark CI only when a maintainer explicitly starts it.

## GitHub Workflows / GitHubワークフロー

| Workflow | Trigger / 発火条件 | Purpose / 目的 |
|---|---|---|
| `GitLab Manual CI` | Manual `workflow_dispatch` / 手動実行 | Runs GitLab benchmark CI for a selected repository ref / 指定したrefに対してGitLabベンチマークCIを実行する |
| `Sync protected branches to GitLab` | Pushes to `develop` or `main` / `develop`または`main`へのpush | Mirrors protected branches to GitLab without starting GitLab CI / GitLab CIを発火させずに保護ブランチをGitLabへ同期する |
| `Guard main PR source` | Pull requests to `main` / `main`宛PR | Allows only upstream `develop` to target `main` / upstreamの`develop`から`main`へのPRだけを許可する |
| `Result Server Tests` | All pull requests and pushes to `develop` or `main` / 全pull requestと`develop`または`main`へのpush | Runs site config preflight, result server tests, and profiler/profile-data/estimation shell tests / site config preflight、result server test、profiler/profile-data/estimation shell testを実行する |
| `Shellcheck` | Shell script changes under `scripts/`, `programs/`, or `benchpark-bridge/scripts/` / `scripts/`、`programs/`、または`benchpark-bridge/scripts/`配下のshell script変更 | Gates `bash -n` syntax failures and shellcheck error-level issues; pull requests also run warning-level shellcheck for changed app scripts / `bash -n`構文エラーとshellcheckのerror級をgateする。pull requestでは変更されたapp scriptをwarning級でも確認する |
| `Repository Policy` | All pull requests and pushes to `develop` or `main` / 全pull requestと`develop`または`main`へのpush | Validates tracked text files, commit-message metadata, and current PR base / 管理下text file、commit message metadata、PR baseが最新であることを検証する |

## Test Scope and Runner Updates

`Result Server Tests` starts on every pull request and protected-branch push.
A lightweight selector skips its runtime suites only for modifications to
existing regular, non-executable Markdown documentation (repository root,
`docs/`, or `programs/<app>/README.md`), the root `LICENSE`, or initial C/C++
`//` comment headers with an unchanged body and line count. Source line
continuations, unsupported encodings, additions, deletions, renames, file-mode
changes, mixed code changes, and unavailable history select the full suite.
Preserving line count matters because source locations can affect `__LINE__`.
This is intentionally narrower than accepting a contributor's "comments only"
label. Python runs here on the GitHub-hosted CI runner, not on HPC build/run nodes.

The selector compares the tested PR merge against its base, or the entire push
against its previous SHA. Manual runs always select the full suite. Repository
Policy and DCO remain independent; skipped tests are not reported as executed.
The shell aggregate rejects failed scope selection or an unexpected skip.
New revisions cancel older Result Server Tests runs for the same PR; protected
branch push runs are not cancelled. Push verification and GitLab sync are retained.

GitHub jobs retain `ubuntu-latest` and follow GitHub-hosted image updates.
Review announced image transitions and investigate any compatibility failures;
an older OS label is not the default workaround. The Node24 Actions are
fixed to the upstream release commits for
[checkout v7.0.1](https://github.com/actions/checkout/releases/tag/v7.0.1) and
[setup-python v7.0.0](https://github.com/actions/setup-python/releases/tag/v7.0.0).
When updating them, review upstream release notes and runner requirements,
resolve release tags to commits, update all workflow references, and verify
pull-request checks. Push-only synchronization must also be verified after
merge; do not start benchmark workflows merely to test an Action upgrade.

## Result Server Test Parallelism / Result Serverテストの並列化

Collector TLS regression tests generate short-lived synthetic certificates with
the OpenSSL executable and perform handshakes through Python `ssl.MemoryBIO`,
without opening network listeners or using deployed credentials. These tests
skip explicitly if the executable is unavailable; transport/configuration tests
still run. This is a test-only prerequisite, not a Collector runtime dependency.

The full pytest suite runs in two file shards for each Python version. Files are
assigned deterministically by size to balance work, and each job retains two
workers with `--dist loadfile`. New test files enter the partition automatically;
no timing catalog or per-test allowlist is maintained. The local entrypoint
without `--shard` still runs the entire suite:

```bash
python result_server/tests/run_result_server_tests.py -q
python result_server/tests/run_result_server_tests.py --shard 0 -q -n 2 --dist loadfile
python result_server/tests/run_result_server_tests.py --shard 1 -q -n 2 --dist loadfile
```

The shell matrix runs observation-profiler, observation-other, execution-run,
execution-other, result-sender, and estimation groups independently. `common-execution-run` runs the execution
wrapper tests; `common-execution-other` runs the remaining execution tests.
`common-observation-profiler` runs the profiler tests; `common-observation-other`
runs the remaining observation tests. `common-observation`, `common-execution`,
`common`, and `all` remain local aliases with no duplicate execution. Failures stop the selected shell group, and the aggregate rejects
failed, cancelled, or unexpectedly skipped groups. SQLCipher test coverage and the
Python versions remain unchanged.

pytestはPython各版でファイルを2群へ分け、各job内では従来どおり2 workerで実行します。
分割指定なしの入口は全件実行を維持します。shellの実行群もwrapper単独と残りへ分け、
観測群もprofiler単独と残り4本へ分けます。
`common-observation`・`common-execution`・`common`・`all`は漏れ・重複なく従来範囲を実行します。
検査範囲の省略やSQLCipher検査の削減は行いません。

The dedicated SQLCipher selection also runs in two shards per Python version:
budget route suites in shard 0, and storage, migration, observation, and remaining
integration suites in shard 1. The file selection lives once in
`result_server/tests/run_encrypted_db_tests.py`; without `--shard` it runs both
groups. The runner requires SQLCipher rather than accepting a skipped suite.
Each job retains two workers, wheel hash verification, the installation report,
and runtime version recording. Its pip download cache uses both requirements
files; installations and verification still run on every job.

```bash
python result_server/tests/run_encrypted_db_tests.py -q -n 2 --dist loadfile
python result_server/tests/run_encrypted_db_tests.py --shard 0 -q -n 2 --dist loadfile
python result_server/tests/run_encrypted_db_tests.py --shard 1 -q -n 2 --dist loadfile
```

暗号DBの専用検査もPython各版で2分割します。SQLCipher実体とwheel hash・導入report・
runtime確認は各jobで維持します。pip cacheは取得済み配布物の再利用に限り、
DB・鍵・venvを保存しません。cacheによる時間短縮は実CIで確認します。

## Display Checks

Normal Python tests check template rendering, chart data serialization, escaping,
data-table fallback markup and Version Check states without a browser. These
checks do not execute JavaScript or validate layout and actual plotting.
Benchkit does not select, download or maintain a dedicated test browser.

After changing chart JavaScript, templates or related styles, manually check the
affected views in an up-to-date browser maintained by the tester:

- Result detail: plotted values and logarithmic X spacing, legend toggles and
  pointer/keyboard value display; check empty, single-point and missing-value
  cases without turning missing values into zero or connecting gaps.
- Result comparison: multiple series and FOM timeline agree with the source data.
- Desktop and narrow/mobile widths: charts resize, and labels, tables and long
  Version Check names stay readable. Check the panel collapsed and expanded.
- JavaScript disabled or the chart asset blocked: the result data table remains
  available. Check the browser console for unexpected errors during normal use.

Use synthetic or authorized development data. Record the browser version, checked
views and outcome with the change. Do not use production data or alter production
services merely for a display check. Manual display checks are not a new
benchmark-CI job or a prerequisite for unrelated changes.

## GitLab Secrets / GitLab secret

GitHub ActionsからGitLabへpushまたはpipeline triggerを行うworkflowでは、以下のsecretを使います。

Workflows that push to GitLab or trigger GitLab pipelines use these secrets:

| Secret | Format / 形式 | Purpose / 目的 |
|---|---|---|
| `GITLAB_COM_DEPLOY_KEY` | SSH private deploy key with repository write access / repositoryへの書込みを許可したSSH deploy key | Synchronizes protected refs to GitLab.com / GitLab.comへの保護ref同期に使用する |
| `GITLAB_TOKEN` | GitLab token with push and pipeline API access / pushとpipeline APIに使えるGitLab token | Used only by `GitLab Manual CI` when `gitlab_target=swc` / `gitlab_target=swc`の手動CIにのみ使用する |
| `GITLAB_REPO` | Scheme-less `host/path` such as `gitlab.example.com/group/project.git` / schemeなしの`host/path` | Selects the SWC project for manual CI, not automatic synchronization / 手動CIのSWC projectを指定する。自動同期には使用しない |
| `GITLAB_COM_TOKEN` | GitLab.com token with push and pipeline API access / GitLab.comへのpushとpipeline APIに使えるtoken | Used only by `GitLab Manual CI` when `gitlab_target=gitlab_com` / `gitlab_target=gitlab_com`の手動CIにのみ使用する |

`GITLAB_REPO` に `https://` や `http://` は付けません。この設定を使うのはSWC向けの手動CIで、自動同期とは別経路です。

Do not include `https://` or `http://` in `GITLAB_REPO`. This setting is used by manual CI targeting SWC, separately from automatic synchronization.

この検証は `.github/actions/prepare-gitlab-repo` に集約しています。

This validation is centralized in `.github/actions/prepare-gitlab-repo`.

## Pull Request Policy / Pull Request方針

`develop` 宛のpull requestはGitHub上でレビューします。

Pull requests to `develop` are reviewed on GitHub.

通常、pull requestは重いGitLabベンチマークCIを自動起動しません。これは、広範な変更や探索的な変更ごとにHPC資源・site固有runner資源を消費しないためです。

By default, pull requests do not automatically start heavy GitLab benchmark CI. This avoids burning HPC or site-specific runner resources for every contribution, especially broad or exploratory changes.

ベンチマーク検証が必要な場合は、maintainerが手動でGitLab benchmark CIを起動します。

Maintainers may run GitLab benchmark CI manually when a pull request needs benchmark validation.

## Manual GitLab CI / 手動GitLab CI

`GitLab Manual CI` はGitHub Actions UIから手動で起動します。

`GitLab Manual CI` is started from the GitHub Actions UI:

```text
Actions -> GitLab Manual CI -> Run workflow
```

入力項目は以下です。

The workflow accepts these inputs:

| Input / 入力 | Description / 説明 | Example / 例 |
|---|---|---|
| `target_ref` | Branch, tag, or SHA in the upstream repository to test / upstreamリポジトリ内でテストするbranch、tag、SHA | `feature/my-change`, `ci/pr-123`, `develop` |
| `gitlab_target` | GitLab project to receive the temporary test branch and pipeline trigger / 一時テストbranchのpush先およびpipeline trigger先のGitLab project | `swc`, `gitlab_com` |
| `result_server_target` | Result server target selected through GitLab CI/CD variable environment scope. `dev2` uses the default scope; `dev` sets `BK_GITLAB_ENVIRONMENT=develop`. / GitLab CI/CD変数のenvironment scopeで選ぶ結果返送先。`dev2`はdefault scopeを使い、`dev`は`BK_GITLAB_ENVIRONMENT=develop`を渡します | `dev2`, `dev` |
| `code` | Benchkit program filter / Benchkitプログラムのフィルタ | `qws,genesis` |
| `system` | Benchkit system filter. Legacy Benchpark bridge jobs in this repo do not honor this as a general system selector. / Benchkit systemフィルタ。このrepo内のlegacy Benchpark bridge jobは汎用system selectorとしては扱いません | `Fugaku,MiyabiG` |
| `nodes` | Optional `programs/<code>/list.csv` nodes filter. Use this with `code` and `system` to run only selected matrix rows. / 任意の `programs/<code>/list.csv` nodesフィルタ。`code`、`system`と併用して特定matrix行だけを実行します | `1`, `1,2` |
| `numproc_node` | Optional `list.csv` processes-per-node filter / 任意の `list.csv` processes-per-nodeフィルタ | `4` |
| `nthreads` | Optional `list.csv` threads-per-process filter / 任意の `list.csv` threads-per-processフィルタ | `32` |
| `activity` | Optional public activity or budget label recorded as `BK_EXECUTION_ACTIVITY` and copied into Result environment metadata / `BK_EXECUTION_ACTIVITY`として記録しResult環境metadataへコピーする任意の公開activityまたはbudget label | `SBDProfile` |
| `allocation_project_id` | Optional semantic project/allocation ID passed to GitLab as `BK_ALLOCATION_PROJECT_ID`. Benchkit translates it to scheduler syntax only for systems that require it, for example Slurm `--account=<id>` on RIKYU and PJM `-g <id>` on Fugaku. The workflow log records only whether the value was set. / GitLab へ `BK_ALLOCATION_PROJECT_ID` として渡す任意の意味的な project/allocation ID。Benchkit は必要な system に限って scheduler 書式へ変換します。例: RIKYU の Slurm `--account=<id>`、Fugaku の PJM `-g <id>`。workflow logには値ではなく設定有無だけを記録します | `rkp00010` |
| `app` | Legacy Benchpark bridge app filter. Active Benchpark CI/CD/CB result handling is maintained in a separate project. / legacy Benchpark bridge appフィルタ。現行Benchpark CI/CD/CB結果受け取りは別プロジェクト側で管理します | `osu-micro-benchmarks` |
| `benchpark` | Enable the legacy Benchpark bridge path together with Benchkit / legacy Benchpark bridge pathも有効化 | `true` |
| `park_only` | Run only the legacy Benchpark bridge path / legacy Benchpark bridgeのみ実行 | `true` |
| `park_send` | Run the legacy Benchpark bridge send-only path / legacy Benchpark bridge送信系のみ実行 | `true` |

`GitLab Manual CI` is for development and release-candidate validation, not for producing production `main` branch results. The workflow rejects `target_ref` values that name the production `main` branch. Public `main` measurements should be produced by Portal-managed triggers with an explicit `code` / `system` scope and an explicit `RESULT_SERVER` pipeline variable.

`GitLab Manual CI` は開発・release candidate検証用であり、本番 `main` branch結果を作る入口ではありません。このworkflowは本番 `main` branchを指す `target_ref` を拒否します。公開用の `main` 計測は、Portal管理のtriggerから、明示的な `code` / `system` scope と明示的な `RESULT_SERVER` pipeline variable を渡して作成します。

GitHub Actions also shows a branch selector for the workflow file itself. If `main` appears there, it only selects which checked-in workflow definition to run. This workflow rejects the production `main` workflow branch and also rejects `target_ref=main` as a manual benchmark target.

GitHub Actions UIにはworkflow file自体のbranch selectorも表示されます。そこに`main`が出る場合でも、それはどのworkflow定義を実行するかの選択に過ぎません。このworkflowは本番`main`のworkflow branchからの実行と、manual benchmark targetとしての`target_ref=main`の両方を拒否します。

このworkflowは以下を行います。

The workflow:

- `target_ref`をupstream GitHubリポジトリからcheckoutします。
- Checks out `target_ref` from the upstream GitHub repository.
- その内容を`github/manual-<run-id>`という一時GitLabブランチへpushします。
- Pushes it to a temporary GitLab branch named `github/manual-<run-id>`.
- push時には`ci.skip`を使い、pushそのものではGitLab pipelineを起動しません。
- Uses `ci.skip` for that push so the push itself does not start a full GitLab pipeline.
- GitLab Pipeline APIを使ってpipelineを明示的に起動します。
- Starts a GitLab pipeline through the GitLab Pipeline API.
- `result_server_target`から決まる`BK_GITLAB_ENVIRONMENT`、および`code`, `system`, `nodes`, `numproc_node`, `nthreads`, `activity`, `allocation_project_id`, `app`, `park_only`, `park_send`などの指定変数を渡します。
- Passes `BK_GITLAB_ENVIRONMENT` derived from `result_server_target`, plus selected scope variables such as `code`, `system`, `nodes`, `numproc_node`, `nthreads`, `activity`, `allocation_project_id`, `app`, `park_only`, and `park_send`.
- GitLab pipelineの完了を待ちます。
- Waits for the GitLab pipeline to finish.
- 実行後、一時GitLabブランチを削除します。
- Removes the temporary GitLab branch after the run.

この経路は、`qws` / `MiyabiG` の最小実行で GitLab pipeline 起動まで動作確認済みです。QWS の合成推定 scaffold は本番向けに無効化されているため、現在この組み合わせは推定ジョブを生成しません。

This path has been smoke-tested with a minimal `qws` / `MiyabiG` run through GitLab pipeline execution. QWS synthetic estimation scaffolding is disabled for production, so this combination no longer generates estimate jobs.

`target_ref`はupstreamリポジトリ内のbranch、tag、SHAを指定する想定です。forkからのpull requestをGitLab CIで試す場合は、maintainerがまずupstreamリポジトリ側に`ci/pr-123`のような信頼済み一時ブランチを作り、そのブランチに対して`GitLab Manual CI`を実行します。

`target_ref` is intended to refer to a branch, tag, or SHA in the upstream repository. For fork pull requests, a maintainer should first create a trusted temporary branch in the upstream repository, such as `ci/pr-123`, and then run `GitLab Manual CI` against that branch.

## Protected Branch Synchronization / 保護ブランチ同期

`Sync protected branches to GitLab` は手動起動、または以下へのpushで動作します。

`Sync protected branches to GitLab` supports manual dispatch and runs on pushes to:

- `develop`
- `main`

feature branchへのpushではGitLab同期は行いません。

Feature branch pushes do not trigger GitLab synchronization.

この同期workflowは、`GITLAB_COM_DEPLOY_KEY`を使い、`develop`、`main`、tagを`ci.skip`付きでGitLab.comへ同期します。SWCへの自動同期は廃止済みです。残存するSWC向けmanual CI経路とは別であり、同期には`GITLAB_TOKEN`、`GITLAB_REPO`、`GITLAB_COM_TOKEN`を使用しません。

The sync workflow uses `GITLAB_COM_DEPLOY_KEY` to mirror `develop`, `main`, and tags to GitLab.com with `ci.skip`, without automatically starting GitLab CI. Automatic SWC synchronization has been retired; the remaining manual CI path to SWC is separate. Synchronization does not use `GITLAB_TOKEN`, `GITLAB_REPO`, or `GITLAB_COM_TOKEN`.

`ci.skip` により GitLab CI が自動起動しないことは、保護ブランチ同期の運用で確認済みです。

The protected-branch synchronization path has been confirmed to update the GitLab mirror without automatically starting GitLab CI because it uses `ci.skip`.

通常の運用では、pull requestが`develop`へmergeされた後、または`develop`が`main`へmergeされた後に同期が行われます。

In the normal workflow, synchronization happens after a pull request is merged into `develop`, or after `develop` is merged into `main`.

## Main Branch Pull Requests / mainブランチへのPull Request

`main` は `develop` からの昇格先として使います。

`main` is intended to receive changes from `develop`.

`Guard main PR source` は、`main` 宛のpull requestについて、source branchがupstreamリポジトリの`develop`である場合だけ許可します。それ以外の`main`宛pull requestはこのcheckで失敗します。

`Guard main PR source` allows pull requests to `main` only when the source branch is the upstream repository's `develop` branch. Other pull requests targeting `main` fail this guard check.

## GitLab CI Scope Controls / GitLab CIの実行範囲制御

GitLab CIは、pipeline variablesとcommit message tagによる明示的な実行範囲制御をサポートします。

GitLab CI supports explicit scope controls through pipeline variables and commit message tags.

現在の推奨はpipeline variablesです。`GitLab Manual CI`はpipeline variablesを使います。commit message tagによる制御は互換性のため当面残しますが、将来的には廃止または縮小する可能性があります。

The recommended mechanism is pipeline variables. `GitLab Manual CI` uses pipeline variables. Commit-message based controls are kept for compatibility for now, but may be removed or reduced in the future.

### Pipeline Variables / Pipeline変数

For fixed project / runner / allocation combinations, use
[execution route presets](guides/execution-routes.md). A project-level file
variable groups the runner tags and budget without duplicating system or app
definitions. / 接続先・runner・課金先を固定する場合は、project単位の実行経路設定を利用できます。

| Variable / 変数 | Description / 説明 | Example / 例 |
|---|---|---|
| `system` | Benchkit system filter. Legacy Benchpark bridge jobs in this repo are not a general multi-system Benchpark runner. / Benchkit systemフィルタ。このrepo内のlegacy Benchpark bridge jobは汎用multi-system Benchpark runnerではありません | `MiyabiG,MiyabiC,RC_GENOA` |
| `code` | Benchkit program filter / Benchkit programフィルタ | `qws,genesis` |
| `nodes` | Optional `list.csv` nodes filter for selecting specific Benchkit matrix rows / 特定のBenchkit matrix行を選ぶ任意の`list.csv` nodesフィルタ | `1` |
| `numproc_node` | Optional `list.csv` processes-per-node filter / 任意の`list.csv` processes-per-nodeフィルタ | `4` |
| `nthreads` | Optional `list.csv` threads-per-process filter / 任意の`list.csv` threads-per-processフィルタ | `32` |
| `BK_GITLAB_ENVIRONMENT` | Optional GitLab job environment name used for GitLab CI/CD variable environment scope resolution. When unset, jobs use `$CI_COMMIT_BRANCH`. / GitLab CI/CD変数のenvironment scope解決に使う任意のGitLab job environment名。未指定時は`$CI_COMMIT_BRANCH`を使います | `develop` |
| `BK_EXECUTION_ACTIVITY` | Optional public activity or budget label stored in environment snapshot metadata / environment snapshot metadataに保存する任意の公開activityまたはbudget label | `SBDProfile` |
| `BK_ALLOCATION_PROJECT_ID` | Optional semantic project/allocation ID. Benchkit validates the value and derives scheduler arguments only for systems that support it: `--account=<id>` on RIKYU and `-g <id>` on Fugaku/FugakuCN. Manual workflow logs should not print the raw value. / 任意の意味的な project/allocation ID。Benchkit は値を検証し、対応 system に限って scheduler 引数へ変換します。RIKYU では `--account=<id>`、Fugaku/FugakuCN では `-g <id>` になります。manual workflow logでは生値を出しません | `rkp00010` |
| `app` | Legacy Benchpark bridge app filter. Active Benchpark CI/CD/CB result handling has moved to a separate project. / legacy Benchpark bridge appフィルタ。現行Benchpark CI/CD/CB結果受け取りは別プロジェクト側へ移行済み | `osu-micro-benchmarks` |
| `benchpark` | Enable the legacy Benchpark bridge path / legacy Benchpark bridge pathを有効化 | `true` |
| `park_only` | Run the legacy Benchpark bridge and skip the normal Benchkit matrix / legacy Benchpark bridgeのみ実行し通常Benchkit matrixをスキップ | `true` |
| `park_send` | Run the legacy Benchpark bridge result sending path and skip the normal Benchkit matrix / legacy Benchpark bridge送信系を実行し通常Benchkit matrixをスキップ | `true` |

### Branching Behavior / 分岐パターン

| Variables / 変数 | Benchkit | Legacy Benchpark bridge | Description / 説明 |
|---|---|---|---|
| `code=scale-letkf` | `scale-letkf` only / `scale-letkf`のみ | Skip / スキップ | Run a selected Benchkit code / 指定Benchkit codeのみ実行 |
| `park_only=true` | Skip / スキップ | Legacy bridge apps / legacy bridge app | Run the legacy bridge only / legacy bridgeのみ実行 |
| `park_only=true app=osu-micro-benchmarks` | Skip / スキップ | OSU only / OSUのみ | Run one legacy bridge app / legacy bridgeの特定appのみ実行 |
| `park_send=true` | Skip / スキップ | Legacy bridge send-only / legacy bridge送信のみ | Re-send legacy bridge results / legacy bridge結果を再送信 |
| `park_send=true app=osu-micro-benchmarks` | Skip / スキップ | OSU send-only / OSU送信のみ | Re-send one legacy bridge app / legacy bridgeの特定app結果を再送信 |
| `benchpark=true` | All / 全実行 | Legacy bridge apps / legacy bridge app | Run Benchkit and the legacy bridge / Benchkitとlegacy bridgeを実行 |
| `benchpark=true code=qws app=osu-micro-benchmarks` | `qws` only / `qws`のみ | OSU only / OSUのみ | Run both paths with filters / 両方をフィルタ付きで実行 |
| No variables / 変数なし | All / 全実行 | Skip / スキップ | Normal Benchkit CI / 通常のBenchkit CI |

`code`はBenchkit用のフィルタです。`code`だけを指定してもBenchpark jobは有効化されません。このrepo内のBenchpark bridgeはlegacyで、実行側はQC-GH200系の固定workspaceに依存します。現行のBenchpark CI/CD/CB結果受け取りは別プロジェクト側で管理します。

`code` is a Benchkit filter. Setting only `code` does not enable Benchpark jobs. The Benchpark bridge in this repository is legacy and its execution side depends on a QC-GH200-style fixed workspace. Active Benchpark CI/CD/CB result handling is maintained in a separate project.

### Legacy Commit Message Tags / 旧コミットメッセージタグ

commit message tagによる制御はlegacy扱いです。新しい運用では、GitHub Actions UIの`GitLab Manual CI`入力、またはGitLab Pipeline APIのvariablesを使ってください。

Commit-message based controls are legacy. For new operation, use `GitLab Manual CI` inputs in the GitHub Actions UI or GitLab Pipeline API variables.

| Tag / タグ | Benchkit | Legacy Benchpark bridge | Purpose / 用途 |
|---|---|---|---|
| No tag / タグなし | Run / 実行 | Skip / スキップ | Normal Benchkit benchmark execution / 通常のBenchkitベンチマーク実行 |
| `[code:<code>]` | Run selected code / 指定codeのみ実行 | Skip / スキップ | Limit Benchkit jobs to one or more programs / Benchkit jobを特定programに限定 |
| `[system:<system>]` | Run selected system / 指定systemのみ実行 | Skip / スキップ | Limit Benchkit jobs to one or more systems / Benchkit jobを特定systemに限定 |
| `[park-only]` | Skip / スキップ | Run / 実行 | Legacy bridge development or testing / legacy bridge開発・テスト |
| `[park-send]` | Skip / スキップ | Send only / 送信のみ | Legacy bridge result conversion and sending / legacy bridge結果変換・送信 |
| `[benchpark]` | Run / 実行 | Run / 実行 | Run Benchkit and legacy bridge paths / Benchkitとlegacy bridgeの両方を実行 |
| `[skip ci]` or `[ci skip]` | Skip / スキップ | Skip / スキップ | Skip CI when supported by the CI service / CIサービスが対応する場合にCIをスキップ |

Examples / 例:

```bash
# Run selected systems only / 指定systemのみ実行
git commit -m "Fix run settings [system:MiyabiG,MiyabiC,RC_GENOA]"

# Run selected programs only / 指定programのみ実行
git commit -m "Update qws [code:qws,genesis]"

# Combine system and code filters / systemとcodeを組み合わせる
git commit -m "Test qws on MiyabiG [system:MiyabiG] [code:qws]"

# Run the legacy Benchpark bridge only / legacy Benchpark bridgeのみ実行
git commit -m "Fix Benchpark runner [park-only]"

# Run legacy Benchpark bridge result conversion and sending only / legacy Benchpark bridge結果変換・送信のみ実行
git commit -m "Fix result converter [park-send]"

# Skip CI when supported by the CI service / CIサービスが対応する場合にCIをスキップ
git commit -m "Update docs [skip ci]"
```

## Automatic Skip Rules / 自動スキップルール

GitLab pipelineは、変更がドキュメントやresult server関連ファイルに限定される場合、`.gitlab-ci.yml`のrulesに従ってベンチマーク実行を避けます。

The GitLab pipeline avoids benchmark execution when changes are limited to documentation or result server files, according to the active rules in `.gitlab-ci.yml`.

保護ブランチ同期は`ci.skip`付きでGitLabへpushするため、これらのskip rulesは主にGitLab上で直接pipelineを起動した場合、または`GitLab Manual CI`がPipeline APIで明示起動した場合の保険として効きます。

Protected-branch synchronization pushes to GitLab with `ci.skip`, so these skip rules mainly matter when a GitLab pipeline is started directly on GitLab or explicitly through the Pipeline API by `GitLab Manual CI`.

現在のskip寄りのpatternには以下があります。

Current skip-oriented patterns include:

- `.github/**/*`
- `*.md`
- `docs/**/*`
- `result_server/**/*`
- `requirements-result-server.txt`
- `config/system_info.csv`

> Synchronization note: this list mirrors the `paths:` entries in
> `.gitlab-ci.yml`. Update this document in the same PR when those rules
> change.

`system_info.csv` is the public portal catalog. Every system listed there must also be registered in `system.csv` and reference a queue defined in `queue.csv`. The reverse is intentionally not required: private or development-only systems may exist in `system.csv` / `queue.csv` without being exposed in `system_info.csv`.

`system_info.csv` はportalでユーザーに見える公開catalogです。そこに載せたsystemは必ず `system.csv` に登録され、`queue.csv` に定義されたqueueを参照する必要があります。逆方向は必須ではありません。開発用・非公開用のsystemやqueueは、`system_info.csv` に公開せず `system.csv` / `queue.csv` にだけ存在してよいです。

The app support matrix, partial support, missing app entrypoints, and unknown systems in `list.csv` are shown in `/results/usage` for operational visibility, but they are not CI-failing checks at this stage because application readiness varies by app and rollout phase.

app support matrix、partial support、app entrypoint不足、`list.csv` 内の未知systemは、運用 visibility のため `/results/usage` に表示します。ただしアプリごとの準備状況や導入段階がばらばらなため、現時点では CI failure にはしません。

## GitLab Build Cache / GitLab build cache

Generated GitLab CI uses `scripts/build_with_cache.sh` for `cross` build jobs
and for the build phase of `native` `build_run` jobs. If `BK_BUILD_CACHE_DIR`
is set, it is used as the cache root. Otherwise, custom runners that expose
`CUSTOM_DIR` use `$CUSTOM_DIR/build_cache/$CUSTOM_RUNNER_PROJECT_SLUG`. If
neither is available, build cache is disabled. The script decides whether the
restored cache is safe to use by comparing the current build input hash and the
cached `results/source_info.env`.

生成された GitLab CI の `cross` build job と `native` `build_run` job の build phase は `scripts/build_with_cache.sh` を使います。
`BK_BUILD_CACHE_DIR` が設定されていればそれを cache root として使います。未設定の場合、custom runner が `CUSTOM_DIR` を渡していれば `$CUSTOM_DIR/build_cache/$CUSTOM_RUNNER_PROJECT_SLUG` を使います。どちらもなければ build cache は無効です。
復元してよいかは script 側が現在の build input hash と cache 内の `results/source_info.env` を比較して判断します。

Git sources are rechecked with `git ls-remote` using the recorded `ref_name`
and `resolved_commit`; file/archive sources are rechecked by SHA-256. If a
container image hash is recorded, that image hash is
also verified. Host builds that go through the common `make` / `cmake` /
`ninja` wrappers are matched by a build-environment fingerprint collected just
before the build tool runs. The fingerprint includes loaded modules, selected
build environment variables, tool real paths, versions, and binary SHA-256
hashes. The app-owned build recipe portion of the build input hash is limited
to Git-tracked files under `programs/<code>/`. This is intentionally
conservative: a changed app-side file may cause an extra rebuild, but it should
not accidentally restore an old binary after app-local source or build recipe
changes. `profile.sh` and `estimate.sh` still must not select build options or
rebuild app artifacts. Cache misses fall back to the normal
`programs/<code>/build.sh` path and store a fresh cache after a successful build.
The generated child pipeline
does not declare a GitLab `cache:` stanza; the cache directory must be a
site-managed persistent path such as the custom runner's `CUSTOM_DIR`, not a
per-job cleanup directory.

Git source は記録済みの `ref_name` と `resolved_commit` を使って `git ls-remote` で再確認し、file/archive source は SHA-256 を再計算します。
container image hash が記録されている場合は image hash も確認します。
common の `make` / `cmake` / `ninja` wrapper を通る host build は、build tool 実行直前に収集した build environment fingerprint で照合します。この fingerprint には loaded modules、選択された build 環境変数、tool の real path、version、binary SHA-256 hash が含まれます。
build input hash の app 側 build recipe は `programs/<code>/` 配下の Git 管理ファイルを保守的に対象にします。app 側ファイルの変更で余分な rebuild が起きることはありますが、app-local source や build recipe の変更後に古い binary を誤って restore しないことを優先します。
`profile.sh` と `estimate.sh` では build option の選択や app artifact の再buildを行わないでください。
cache miss の場合は通常の `programs/<code>/build.sh` 経路に戻り、成功後に新しい cache を保存します。
生成された child pipeline は GitLab の `cache:` stanza を出しません。cache directory は job ごとの cleanup 対象ではなく、custom runner の `CUSTOM_DIR` など site 側で管理する永続パスにしてください。

`scripts/result.sh` copies safe build cache metadata into the Result JSON as
`build_cache`: status, reason, cache-entry creation time, aggregate digests,
hit/store basis, and rejected-entry reason for cache misses. It does not copy
the cache directory path. The internal result detail page renders this block so
operators can tell when a cached binary was created and why the cache entry was
accepted or rejected.

`scripts/result.sh` は安全な build cache metadata を Result JSON の `build_cache` に写します。
含めるのは status、reason、cache entry作成時刻、aggregate digest、hit/store根拠、cache miss時の rejected entry reason です。
cache directory path は写しません。
internal の result detail page ではこのblockを表示し、cached binaryがいつ作られ、なぜcache entryが採用または拒否されたかを確認できます。

## Lightweight Repository Policy / 軽量repository policy

`Repository Policy` runs on every pull request and on pushes to `develop` or `main`. It runs `scripts/tests/check_text_integrity.py` to ensure tracked text-like files decode as UTF-8 and do not contain the U+FFFD replacement character. It also runs `scripts/tests/check_commit_messages.py` to reject known Claude session metadata (`Claude-Session:` trailers and `claude.ai/code/session...` URLs) in newly introduced commit messages. On pull requests, `scripts/tests/check_pr_base_current.py` confirms that the CI run used the current base branch SHA. When benchmark app files change, `scripts/tests/check_app_contracts.py` emits warning-only diagnostics for the app contract: required entrypoints, listed systems, visible build/run support, and optional source/input/profile/estimate hooks.

`Repository Policy` は全pull requestと `develop` / `main` へのpushで動きます。`scripts/tests/check_text_integrity.py` を実行し、管理下のtext系fileがUTF-8としてdecodeでき、U+FFFD replacement characterを含まないことを確認します。さらに `scripts/tests/check_commit_messages.py` で、新規に入るcommit messageに既知のClaude session metadata（`Claude-Session:` trailerと `claude.ai/code/session...` URL）が含まれないことを確認します。pull requestでは `scripts/tests/check_pr_base_current.py` により、CI runが最新のbase branch SHAを使っていることも確認します。benchmark app file が変わる場合は `scripts/tests/check_app_contracts.py` が app contract の warning-only diagnostics を出します。対象は必須entrypoint、list.csv上のsystem、build/run supportの見え方、任意のsource/input/profile/estimate hookです。

Input-hook diagnostics also follow statically resolvable app-local helpers referenced
by `source`, `.`, `bash`, or `sh` from `run.sh`, including nested references. Paths
can be repository-relative, use `PWD` / `BK_BENCHKIT_ROOT`, or use a directory
variable assigned with `"$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"`.
No shell code is executed. Unreferenced files, references outside
the app directory (including external symlink targets), and unresolved dynamic
paths are not scanned. This is a visibility heuristic, not proof that a helper
is called or input recording succeeds; unresolved hooks remain nonblocking
notices. Source-hook diagnostics are unchanged.

The periodic review should therefore focus on semantic checks that are hard to encode in CI: stale documentation, implementation/design mismatches, workflow review, unused-code candidates, ownership-boundary drift, and research-snapshot consistency. It should not need to repeat the lightweight executable checks unless a CI result itself looks suspicious.

定期チェックは、CIへ寄せにくい意味的な監査に集中します。例として、古い説明、実装と設計の不一致、workflow review、未使用コード候補、責務境界のずれ、research snapshot整合性などです。CI結果そのものが怪しい場合を除き、軽量な実行可能チェックを定期チェックで再実行する必要はありません。

## Expected CI Behavior by Change Type / 変更種別ごとの期待CI動作

| Change type / 変更種別 | GitHub Actions | GitLab benchmark CI | Notes / 補足 |
|---|---|---|---|
| Root Markdown or `docs/**/*` only / root Markdownまたは`docs/**/*`のみ | `Result Server Tests` and `Repository Policy` / `Result Server Tests`と`Repository Policy` | Skipped by `.gitlab-ci.yml` rules / `.gitlab-ci.yml` rulesでskip | Keep docs-only changes separate from benchmark logic changes / docsのみの変更はbenchmark logic変更と分ける |
| `result_server/**/*` / `result_server/**/*` | `Result Server Tests` | Skipped by `.gitlab-ci.yml` rules / `.gitlab-ci.yml` rulesでskip | Portal regressions should be caught by lightweight Python tests / portal回帰はlightweight Python testで捕捉する |
| Public site config or portal metadata `config/system.csv`, `config/queue.csv`, `config/system_info.csv` / 公開site configまたはportal表示メタデータ`config/system.csv`、`config/queue.csv`、`config/system_info.csv` | `Result Server Tests`, including site config preflight / site config preflightを含む`Result Server Tests` | `config/system.csv` and `config/queue.csv` run by `.gitlab-ci.yml`; `config/system_info.csv` is skipped / `config/system.csv`と`config/queue.csv`は`.gitlab-ci.yml`で実行、`config/system_info.csv`はskip | Public systems listed in `system_info.csv` must also exist in `system.csv` and reference a queue defined in `queue.csv` / `system_info.csv`に載せる公開systemは`system.csv`にも存在し、`queue.csv`定義済みqueueを参照する必要がある |
| Portal upload or profile-data helper `scripts/bk_functions.sh`, `scripts/result.sh`, `scripts/result_server/**` / portal uploadまたはprofile-data helper `scripts/bk_functions.sh`、`scripts/result.sh`、`scripts/result_server/**` | `Result Server Tests`; `Shellcheck` for `.sh` changes / `Result Server Tests`; `.sh`変更は`Shellcheck` | GitHub pull requests do not start GitLab by default; if a direct/manual GitLab pipeline is started, `scripts/**/*` is treated as benchmark-affecting and runs / GitHub pull requestでは既定でGitLabは起動しない。直接/手動GitLab pipelineを起動した場合、`scripts/**/*` はbenchmark影響ありとして実行される | These helpers shape result JSON / upload behavior. Use lightweight tests first, then start `GitLab Manual CI` when benchmark-side behavior needs validation / これらのhelperはResult JSONやupload挙動へ影響する。まずlightweight testで確認し、benchmark側挙動の検証が必要な場合は`GitLab Manual CI`を起動する |
| Benchmark app entrypoints `programs/**/build.sh`, `programs/**/estimate.sh`, `programs/**/run.sh`, or app matrix `programs/**/list.csv` / benchmark app entrypoint `programs/**/build.sh`、`programs/**/estimate.sh`、`programs/**/run.sh`、またはapp matrix `programs/**/list.csv` | `Result Server Tests` for portal app-support visibility and diagnostics; `Shellcheck` for `.sh` changes, with PR app-script changes checked at warning level / portal app-support表示とdiagnostics向けに`Result Server Tests`; `.sh`変更は`Shellcheck`、PRのapp script変更はwarning級でも確認 | Run through `GitLab Manual CI` when maintainer starts it / maintainerが`GitLab Manual CI`を起動した場合に実行 | App support and diagnostics read list/build/estimate/run for `/results/usage`; these checks provide visibility, not a readiness gate / app supportとdiagnosticsは`/results/usage`用にlist/build/estimate/runを読む。これはvisibilityでありreadiness gateではない |
| Other benchmark app files, legacy Benchpark bridge, or shared scripts / その他のbenchmark appファイル、legacy Benchpark bridge、または共通script | `Shellcheck` for `.sh` changes when covered; otherwise normal GitHub review checks / 対象`.sh`変更は`Shellcheck`; それ以外は通常のGitHub review check | Run through `GitLab Manual CI` when maintainer starts it / maintainerが`GitLab Manual CI`を起動した場合に実行 | Use `code` and `system` for Benchkit validation. Use `benchpark` or `park_only` only for the legacy bridge path when needed / Benchkit検証には`code`と`system`を使う。legacy bridge pathが必要な場合だけ`benchpark`または`park_only`を使う |
| GitHub workflow/action `.github/**/*` / GitHub workflow/action `.github/**/*` | `Repository Policy`; workflow-specific checks when applicable / `Repository Policy`; 必要に応じてworkflow固有check | Skipped by `.gitlab-ci.yml` rules / `.gitlab-ci.yml` rulesでskip | GitHub workflow/action changes affect API-calling or sync control logic. Review workflow semantics carefully; protected-branch sync pushes them to GitLab with `ci.skip` / GitHub workflow/action変更はAPI呼び出しやsync制御に影響する。workflowの意味を慎重にreviewする。protected-branch syncでは`ci.skip`付きでGitLabへpushされる |
| `.gitlab-ci.yml` / `.gitlab-ci.yml` | Normal GitHub review checks only / 通常のGitHub review checkのみ | Run through `GitLab Manual CI` when a maintainer needs to validate GitLab pipeline behavior / GitLab pipeline挙動の検証が必要な場合にmaintainerが`GitLab Manual CI`で実行 | This file defines GitLab benchmark pipeline behavior / このファイルはGitLab benchmark pipeline挙動を定義する |

## Representative Change Sets / 代表的な変更セット

以下は、pull requestを分けるか、GitLab benchmark CIを手動実行するかを判断するための代表例です。

Use these examples when deciding whether to split a pull request or start GitLab benchmark CI manually.

| Example change set / 変更例 | Expected checks / 期待される確認 | GitLab benchmark expectation / GitLab benchmark期待値 |
|---|---|---|
| `docs/ci.md` only / `docs/ci.md`のみ | `Result Server Tests`, `Repository Policy`, and documentation review / `Result Server Tests`、`Repository Policy`、docs差分review | No benchmark run. Direct/manual GitLab pipelines should skip by rules / benchmark不要。直接/手動GitLab pipelineではrulesでskipされる想定 |
| `result_server/routes/results_usage_routes.py` and `result_server/templates/*.html` / `result_server/routes/results_usage_routes.py`と`result_server/templates/*.html` | `Result Server Tests` should run / `Result Server Tests`が動く | No benchmark run unless a maintainer intentionally starts one / maintainerが意図して起動しない限りbenchmark不要 |
| `config/system_info.csv` only / `config/system_info.csv`のみ | `Result Server Tests` should verify public site config consistency / 公開site config整合性を`Result Server Tests`で確認 | No benchmark run because this file is portal display metadata / portal表示metadataなのでbenchmark不要 |
| `config/system.csv` or `config/queue.csv` for a public system / 公開system向けの`config/system.csv`または`config/queue.csv` | `Result Server Tests` should run the site config preflight / `Result Server Tests`でsite config preflightを実行 | Start `GitLab Manual CI` too when benchmark execution behavior needs validation / benchmark実行挙動の検証が必要なら`GitLab Manual CI`も起動 |
| `scripts/bk_functions.sh`, `scripts/result.sh`, or `scripts/result_server/**` only / `scripts/bk_functions.sh`、`scripts/result.sh`、または`scripts/result_server/**`のみ | `Result Server Tests` should run; `Shellcheck` should run for `.sh` changes / `Result Server Tests`が動く; `.sh`変更では`Shellcheck`が動く | Protected-branch sync uses `ci.skip`; direct/manual GitLab pipelines run because `.gitlab-ci.yml` treats `scripts/**/*` as benchmark-affecting / protected branch syncは`ci.skip`を使う。直接/手動GitLab pipelineでは`.gitlab-ci.yml`が`scripts/**/*`をbenchmark影響ありとして扱うため実行される |
| `programs/**/build.sh`, `programs/**/estimate.sh`, `programs/**/run.sh`, or `programs/**/list.csv` / `programs/**/build.sh`、`programs/**/estimate.sh`、`programs/**/run.sh`、または`programs/**/list.csv` | `Result Server Tests` should run for app-support/diagnostics visibility; `Shellcheck` should run for `.sh` changes, including warning-level checks for changed app scripts on PRs / app-support/diagnostics visibility向けに`Result Server Tests`が動く; `.sh`変更では`Shellcheck`が動き、PRのapp script変更はwarning級でも確認する | Start `GitLab Manual CI` when benchmark validation is needed, preferably with explicit `code` and `system` filters / benchmark検証が必要なら`code`と`system`を明示して`GitLab Manual CI`を起動 |
| `scripts/job_functions.sh` or `scripts/test_submit.sh` / `scripts/job_functions.sh`または`scripts/test_submit.sh` | `Shellcheck` should run for `.sh` changes / `.sh`変更では`Shellcheck`が動く | Start `GitLab Manual CI` when scheduler generation or submission behavior needs validation / scheduler生成や投入挙動の検証が必要なら`GitLab Manual CI`を起動 |
| `benchpark-bridge/scripts/**/*.sh` / `benchpark-bridge/scripts/**/*.sh` | `Shellcheck` should run / `Shellcheck`が動く | Start `GitLab Manual CI` with `benchpark=true` or `park_only=true` only when the legacy bridge behavior needs validation / legacy bridge挙動の検証が必要な場合だけ`benchpark=true`または`park_only=true`で`GitLab Manual CI`を起動 |
| `.github/workflows/sync-to-gitlab.yml` or `.github/actions/prepare-gitlab-repo/action.yml` / `.github/workflows/sync-to-gitlab.yml`または`.github/actions/prepare-gitlab-repo/action.yml` | `Repository Policy` and GitHub Actions-side validation / `Repository Policy`とGitHub Actions側の確認 | Skipped by `.gitlab-ci.yml` rules when changed alone; protected-branch sync pushes it with `ci.skip` / 単独変更なら`.gitlab-ci.yml` rulesでskip。protected-branch syncでは`ci.skip`付きでpushされる |
| `.gitlab-ci.yml` / `.gitlab-ci.yml` | Review the GitLab rule diff carefully / GitLab rule差分を慎重にreview | Start `GitLab Manual CI` if rule behavior itself needs validation / rule挙動そのものの検証が必要なら`GitLab Manual CI`を起動 |

## Contributor Guidance / コントリビュータ向け注意

不要な重いCI実行を避けるため、以下を推奨します。

To avoid unnecessary heavy CI runs:

- ドキュメントのみの変更は、ベンチマークアプリ変更と分けてください。
- Keep documentation-only changes separate from benchmark application changes.
- 関係のない複数programの変更は、可能なら別々のpull requestに分けてください。
- Keep unrelated benchmark program changes in separate pull requests when possible.
- ベンチマーク検証が必要な場合だけ`GitLab Manual CI`を使ってください。
- Use `GitLab Manual CI` only when benchmark validation is needed.
- 広範な検証が不要な場合は、`code`や`system`フィルタを明示してください。
- Use explicit `code` and `system` filters for manual GitLab runs when broad validation is not needed.

pull request、issue、commit message、CI設定には、secretやprivate credentialを書かないでください。

Do not include secrets or private credentials in pull requests, issues, commit messages, or CI configuration.

`Claude-Session:` trailerや `claude.ai/code/session...` URLを、commit message、pull request、issue、CI logに含めないでください。commit attributionが必要な場合は、公開してよい一般的な署名や `Co-authored-by` trailer に留めます。

Do not include `Claude-Session:` trailers or `claude.ai/code/session...` URLs in commit messages, pull requests, issues, or CI logs. If attribution is needed, use public-safe signing or a `Co-authored-by` trailer instead.

このcheckは新規に入るcommitを対象とし、既存履歴を遡及的に書き換えるためのpolicyではありません。

This check applies to newly introduced commits and is not a retroactive history-rewrite policy.


ShellCheck error checks run across six independent shards, each with at most two
checker processes. Every discovered shell file still receives `bash -n` and
`ShellCheck -x -S error`; changed application scripts also retain warning-level
source analysis. Error and warning jobs install the version pinned in
`requirements-shellcheck.txt` and use a pip download cache keyed by that file.
A cache miss still installs and runs the same checker. The aggregate rejects
failed, cancelled, or unexpectedly skipped checks.

Ordinary pytest runs in four file shards per Python version, with two workers
per job. The local runner keeps the unsharded entrypoint and the default two-way
`--shard` selection; use `--shard-count 4 --shard N` for the CI partition.

Shell CI keeps its six job groups and uses `--jobs 2` within each job. Profiler,
execution-wrapper, input, and build-cache tests expose independent fixture parts;
`list-tests` still lists each shell entrypoint once, while `list-cases` lists the
parts selected for parallel execution. Running an entrypoint or group without
parallel options executes all of its parts sequentially. Every parallel child is
waited on, output remains grouped by case, and any nonzero exit fails the job.

Each test job selects scope immediately after its own full-history checkout,
without waiting for the scope self-test job. Uncertain scope still runs all tests;
missing or invalid decisions fail validation. The final check requires the scope
self-test, pytest, SQLCipher, and shell jobs to succeed. Non-executable changes
skip test steps, rather than skipping these jobs. Dependency caching, site
preflight, SQLCipher hash validation, and runtime evidence remain in place.
