#!/bin/bash
set -euo pipefail

if [ "$#" -ne 3 ]; then
  echo "Usage: $0 <code> <system> <program_path>" >&2
  exit 2
fi

code="$1"
system="$2"
program_path="$3"

repo_root="${BK_BENCHKIT_ROOT:-$(pwd)}"
cache_project_slug="${CUSTOM_RUNNER_PROJECT_SLUG:-${CI_PROJECT_PATH_SLUG:-unknown}}"
case "$cache_project_slug" in
  ""|.|..|*/*|*../*|*..*) cache_project_slug="unknown" ;;
esac
if [ -n "${BK_BUILD_CACHE_DIR:-}" ]; then
  cache_root="$BK_BUILD_CACHE_DIR"
elif [ -n "${CUSTOM_DIR:-}" ]; then
  cache_root="${CUSTOM_DIR%/}/build_cache/${cache_project_slug}"
else
  cache_root=""
fi
cache_dir=""
cache_manifest=""
if [ -n "$cache_root" ]; then
  cache_dir="${cache_root}/${code}/${system}"
  cache_manifest="${cache_dir}/manifest.env"
fi
status_file="${repo_root}/results/build_cache.env"
late_restore_exit_code=86
late_restore_status_file="${repo_root}/results/build_cache_late_restore.env"

source "${repo_root}/scripts/bk_build.sh"

validate_path_component() {
  local value="$1"
  local label="$2"

  case "$value" in
    ""|.|..|*/*|*../*|*..*)
      echo "build cache: invalid ${label}: ${value}" >&2
      return 1
      ;;
  esac
}

decode_base64_value() {
  if base64 --decode >/dev/null 2>&1 </dev/null; then
    base64 --decode
    return 0
  fi
  if base64 -d >/dev/null 2>&1 </dev/null; then
    base64 -d
    return 0
  fi
  if base64 -D >/dev/null 2>&1 </dev/null; then
    base64 -D
    return 0
  fi
  if command -v openssl >/dev/null 2>&1; then
    openssl base64 -d -A
    return 0
  fi
  return 1
}

env_file_value() {
  local file="$1"
  local key="$2"
  local line=""

  line=$(awk -F= -v k="${key}_B64" '$1 == k {print substr($0, length(k) + 2); exit}' "$file")
  if [ -n "$line" ]; then
    printf '%s' "$line" | decode_base64_value 2>/dev/null || true
    return 0
  fi

  awk -F= -v k="$key" '
    $1 == k {
      value = substr($0, length(k) + 2)
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", value)
      gsub(/^"|"$/, "", value)
      print value
      exit
    }
  ' "$file"
}

manifest_value() {
  local key="$1"

  awk -F= -v k="$key" '$1 == k {print substr($0, length(k) + 2); exit}' "$cache_manifest"
}

cache_dir_available() {
  if [ -z "$cache_root" ]; then
    return 1
  fi
  case "$cache_root" in
    /*) return 0 ;;
    *) return 1 ;;
  esac
}

cache_dir_unavailable_reason() {
  if [ -z "$cache_root" ]; then
    printf '%s\n' "BK_BUILD_CACHE_DIR is not set and CUSTOM_DIR is unavailable"
    return 0
  fi
  case "$cache_root" in
    /*) printf '%s\n' "" ;;
    *) printf '%s\n' "BK_BUILD_CACHE_DIR must be an absolute persistent path" ;;
  esac
}

write_status() {
  local status="$1"
  local reason="${2:-}"
  local stored="${3:-false}"
  local include_manifest="${4:-false}"

  mkdir -p "${repo_root}/results"
  {
    printf 'BK_BUILD_CACHE_STATUS=%s\n' "$status"
    printf 'BK_BUILD_CACHE_REASON_B64=%s\n' "$(bk_base64_encode_value "$reason")"
    printf 'BK_BUILD_CACHE_DIR_B64=%s\n' "$(bk_base64_encode_value "$cache_dir")"
    printf 'BK_BUILD_CACHE_STORED=%s\n' "$stored"
    if [ "$include_manifest" = "true" ] && [ -f "$cache_manifest" ]; then
      write_status_manifest_summary
    fi
  } > "$status_file"
}

write_status_value() {
  local key="$1"
  local value="$2"

  if [ -n "$value" ]; then
    printf '%s=%s\n' "$key" "$value"
  fi
}

write_status_b64_value() {
  local key="$1"
  local value="$2"

  if [ -n "$value" ]; then
    printf '%s_B64=%s\n' "$key" "$(bk_base64_encode_value "$value")"
  fi
}

write_status_manifest_summary() {
  local value
  local source_info_file="${cache_dir}/results/source_info.env"
  local source_type=""
  local source_ref_name=""
  local source_ref_kind=""
  local source_resolved_commit=""
  local source_sha256=""
  local container_sha256=""
  local env_key=""

  value=$(manifest_value BK_CACHE_CREATED_AT)
  write_status_value BK_BUILD_CACHE_CREATED_AT "$value"
  value=$(manifest_value BK_CACHE_BUILD_INPUTS_SHA256)
  write_status_value BK_BUILD_CACHE_BUILD_INPUTS_SHA256 "$value"
  value=$(manifest_value BK_CACHE_SOURCE_INFO_SHA256)
  write_status_value BK_BUILD_CACHE_SOURCE_INFO_SHA256 "$value"
  value=$(manifest_value BK_CACHE_ARTIFACTS_SHA256)
  write_status_value BK_BUILD_CACHE_ARTIFACTS_SHA256 "$value"
  value=$(manifest_value BK_CACHE_HOST_ENV_FINGERPRINT)
  write_status_value BK_BUILD_CACHE_HOST_ENV_FINGERPRINT "$value"

  env_key=$(manifest_value BK_CACHE_ENV_KEY_B64 | decode_base64_value 2>/dev/null || true)
  if [ -n "$env_key" ]; then
    printf 'BK_BUILD_CACHE_ENV_KEY_PRESENT=true\n'
  else
    printf 'BK_BUILD_CACHE_ENV_KEY_PRESENT=false\n'
  fi

  if [ -f "$source_info_file" ]; then
    source_type=$(env_file_value "$source_info_file" BK_SOURCE_TYPE)
    source_ref_name=$(env_file_value "$source_info_file" BK_SOURCE_REF_NAME)
    source_ref_kind=$(env_file_value "$source_info_file" BK_SOURCE_REF_KIND)
    source_resolved_commit=$(env_file_value "$source_info_file" BK_SOURCE_RESOLVED_COMMIT)
    source_sha256=$(env_file_value "$source_info_file" BK_SHA256SUM)
    container_sha256=$(env_file_value "$source_info_file" BK_CONTAINER_IMAGE_SHA256SUM)

    write_status_value BK_BUILD_CACHE_SOURCE_TYPE "$source_type"
    write_status_b64_value BK_BUILD_CACHE_SOURCE_REF_NAME "$source_ref_name"
    write_status_value BK_BUILD_CACHE_SOURCE_REF_KIND "$source_ref_kind"
    write_status_value BK_BUILD_CACHE_SOURCE_RESOLVED_COMMIT "$source_resolved_commit"
    write_status_value BK_BUILD_CACHE_SOURCE_SHA256 "$source_sha256"
    write_status_value BK_BUILD_CACHE_CONTAINER_IMAGE_SHA256SUM "$container_sha256"
  fi
}

append_rejected_status_summary() {
  local previous_status_file="$1"
  local value

  value=$(env_file_value "$previous_status_file" BK_BUILD_CACHE_REASON)
  write_status_b64_value BK_BUILD_CACHE_RESTORE_REASON "$value"
  value=$(env_file_value "$previous_status_file" BK_BUILD_CACHE_CREATED_AT)
  write_status_value BK_BUILD_CACHE_REJECTED_CREATED_AT "$value"
  value=$(env_file_value "$previous_status_file" BK_BUILD_CACHE_BUILD_INPUTS_SHA256)
  write_status_value BK_BUILD_CACHE_REJECTED_BUILD_INPUTS_SHA256 "$value"
  value=$(env_file_value "$previous_status_file" BK_BUILD_CACHE_SOURCE_INFO_SHA256)
  write_status_value BK_BUILD_CACHE_REJECTED_SOURCE_INFO_SHA256 "$value"
  value=$(env_file_value "$previous_status_file" BK_BUILD_CACHE_ARTIFACTS_SHA256)
  write_status_value BK_BUILD_CACHE_REJECTED_ARTIFACTS_SHA256 "$value"
  value=$(env_file_value "$previous_status_file" BK_BUILD_CACHE_HOST_ENV_FINGERPRINT)
  write_status_value BK_BUILD_CACHE_REJECTED_HOST_ENV_FINGERPRINT "$value"
  value=$(env_file_value "$previous_status_file" BK_BUILD_CACHE_ENV_KEY_PRESENT)
  write_status_value BK_BUILD_CACHE_REJECTED_ENV_KEY_PRESENT "$value"
  value=$(env_file_value "$previous_status_file" BK_BUILD_CACHE_SOURCE_TYPE)
  write_status_value BK_BUILD_CACHE_REJECTED_SOURCE_TYPE "$value"
  value=$(env_file_value "$previous_status_file" BK_BUILD_CACHE_SOURCE_REF_NAME)
  write_status_b64_value BK_BUILD_CACHE_REJECTED_SOURCE_REF_NAME "$value"
  value=$(env_file_value "$previous_status_file" BK_BUILD_CACHE_SOURCE_REF_KIND)
  write_status_value BK_BUILD_CACHE_REJECTED_SOURCE_REF_KIND "$value"
  value=$(env_file_value "$previous_status_file" BK_BUILD_CACHE_SOURCE_RESOLVED_COMMIT)
  write_status_value BK_BUILD_CACHE_REJECTED_SOURCE_RESOLVED_COMMIT "$value"
  value=$(env_file_value "$previous_status_file" BK_BUILD_CACHE_SOURCE_SHA256)
  write_status_value BK_BUILD_CACHE_REJECTED_SOURCE_SHA256 "$value"
  value=$(env_file_value "$previous_status_file" BK_BUILD_CACHE_CONTAINER_IMAGE_SHA256SUM)
  write_status_value BK_BUILD_CACHE_REJECTED_CONTAINER_IMAGE_SHA256SUM "$value"
}

append_restore_summary_to_status() {
  local previous_status_file="$1"

  [ -n "$previous_status_file" ] || return 0
  [ -f "$previous_status_file" ] || return 0
  {
    printf 'BK_BUILD_CACHE_RESTORE_STATUS=miss\n'
    append_rejected_status_summary "$previous_status_file"
  } >> "$status_file"
  rm -f "$previous_status_file"
}

build_inputs_hash() {
  local file_list
  local hash_list
  local file

  file_list=$(mktemp)
  hash_list=$(mktemp)
  if git -C "$repo_root" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    git -C "$repo_root" ls-files \
      "programs/${code}" \
      "scripts/bk_functions.sh" \
      "scripts/bk_build.sh" \
      "scripts/common/bootstrap.sh" \
      "scripts/common/source.sh" \
      "scripts/common/source_bundle.sh" \
      "scripts/json_output.sh" \
      "scripts/common/profile_config.sh" \
      "scripts/common/observation.sh" \
      "scripts/common/build_tools.sh" \
      "scripts/site/grand.sh" \
      "scripts/estimation/declaration_helpers.sh" \
      "scripts/build_tool_wrappers" \
      "scripts/build_with_cache.sh" \
      "scripts/collect_environment_snapshot.sh" \
      "scripts/matrix_generate.sh" \
      > "$file_list"
  else
    find "${repo_root}/scripts/build_tool_wrappers" \
      -type f -print > "$file_list" 2>/dev/null || true
    if [ -d "${repo_root}/programs/${code}" ]; then
      find "${repo_root}/programs/${code}" \
        -type f -print >> "$file_list" 2>/dev/null || true
    fi
    printf '%s\n' \
      "scripts/bk_functions.sh" \
      "scripts/bk_build.sh" \
      "scripts/common/bootstrap.sh" \
      "scripts/common/source.sh" \
      "scripts/common/source_bundle.sh" \
      "scripts/json_output.sh" \
      "scripts/common/profile_config.sh" \
      "scripts/common/observation.sh" \
      "scripts/common/build_tools.sh" \
      "scripts/site/grand.sh" \
      "scripts/estimation/declaration_helpers.sh" \
      "scripts/build_with_cache.sh" \
      "scripts/collect_environment_snapshot.sh" \
      "scripts/matrix_generate.sh" \
      >> "$file_list"
  fi

  for file in ${BK_BUILD_CACHE_EXTRA_INPUTS:-}; do
    printf '%s\n' "$file" >> "$file_list"
  done

  LC_ALL=C sort -u "$file_list" | while IFS= read -r file; do
    label="$file"
    [ -n "$file" ] || continue
    case "$file" in
      /*)
        case "$file" in
          "${repo_root}/"*) label="${file#"${repo_root}/"}" ;;
        esac
        ;;
      *) file="${repo_root}/${file}" ;;
    esac
    if [ -f "$file" ]; then
      printf '%s  %s\n' "$(bk_sha256_file "$file")" "$label" >> "$hash_list"
    fi
  done

  # Opt-in source declarations make URL/ref/commit overrides part of the cache key.
  if [ -f "${program_path}/source.env" ]; then
    bk_source_request "${program_path}/source.env" || return 1
    printf 'source-request %s %s %s\n' \
      "$(bk_base64_encode_value "$BK_SOURCE_REPO")" \
      "$(bk_base64_encode_value "$BK_SOURCE_REF")" \
      "$(bk_base64_encode_value "$BK_SOURCE_COMMIT")" >> "$hash_list"
  fi

  bk_sha256_file "$hash_list"
  rm -f "$file_list" "$hash_list"
}

artifact_tree_hash() {
  local artifact_root="$1"
  local file_list
  local hash_input
  local rel
  local path
  local mode
  local target

  [ -d "$artifact_root" ] || return 1
  file_list=$(mktemp)
  hash_input=$(mktemp)

  if ! (cd "$artifact_root" && find . -mindepth 1 -print | LC_ALL=C sort) > "$file_list"; then
    rm -f "$file_list" "$hash_input"
    return 1
  fi

  while IFS= read -r rel; do
    [ -n "$rel" ] || continue
    path="${artifact_root}/${rel#./}"
    if [ -d "$path" ] && [ ! -L "$path" ]; then
      if ! mode=$(stat -c '%a' "$path"); then
        rm -f "$file_list" "$hash_input"
        return 1
      fi
      printf 'D %s %s\n' "$mode" "$(bk_base64_encode_value "$rel")" >> "$hash_input"
    elif [ -f "$path" ] && [ ! -L "$path" ]; then
      if ! mode=$(stat -c '%a' "$path"); then
        rm -f "$file_list" "$hash_input"
        return 1
      fi
      printf 'F %s %s %s\n' "$mode" "$(bk_sha256_file "$path")" "$(bk_base64_encode_value "$rel")" >> "$hash_input"
    elif [ -L "$path" ]; then
      if ! target=$(readlink "$path"); then
        rm -f "$file_list" "$hash_input"
        return 1
      fi
      printf 'L %s %s\n' "$(bk_base64_encode_value "$target")" "$(bk_base64_encode_value "$rel")" >> "$hash_input"
    else
      echo "unsupported artifact entry type: ${rel}" >&2
      rm -f "$file_list" "$hash_input"
      return 1
    fi
  done < "$file_list"

  bk_sha256_file "$hash_input"
  rm -f "$file_list" "$hash_input"
}

validate_payload_integrity() {
  local artifacts_dir="$1"
  local source_info_file="$2"
  local label="$3"
  local expected_source_info_sha256
  local current_source_info_sha256
  local expected_artifacts_sha256
  local current_artifacts_sha256

  expected_source_info_sha256=$(manifest_value BK_CACHE_SOURCE_INFO_SHA256)
  if [ -z "$expected_source_info_sha256" ]; then
    echo "cache manifest is missing source_info.env digest"
    return 1
  fi
  if [ ! -f "$source_info_file" ]; then
    echo "${label} source_info.env is missing"
    return 1
  fi
  if ! current_source_info_sha256=$(bk_sha256_file "$source_info_file"); then
    echo "cannot hash ${label} source_info.env"
    return 1
  fi
  if [ "$current_source_info_sha256" != "$expected_source_info_sha256" ]; then
    echo "${label} source_info.env digest changed"
    return 1
  fi

  expected_artifacts_sha256=$(manifest_value BK_CACHE_ARTIFACTS_SHA256)
  if [ -z "$expected_artifacts_sha256" ]; then
    echo "cache manifest is missing artifact digest"
    return 1
  fi
  if [ ! -d "$artifacts_dir" ]; then
    echo "${label} artifacts are missing"
    return 1
  fi
  if ! current_artifacts_sha256=$(artifact_tree_hash "$artifacts_dir"); then
    echo "cannot hash ${label} artifacts"
    return 1
  fi
  if [ "$current_artifacts_sha256" != "$expected_artifacts_sha256" ]; then
    echo "${label} artifact digest changed"
    return 1
  fi
}

host_environment_fingerprint() {
  local snapshot_file="${repo_root}/results/environment_snapshot_build_actual.json"
  local fingerprint_input
  local fingerprint_hash

  if [ ! -f "$snapshot_file" ]; then
    return 1
  fi
  if ! command -v jq >/dev/null 2>&1; then
    return 1
  fi

  fingerprint_input=$(mktemp)
  if ! jq -S -c \
    --arg code "$code" \
    --arg system "$system" \
    '{
      schema: "benchkit-host-build-env-v1",
      code: $code,
      system: $system,
      toolchain: {
        modules: (.toolchain.modules // []),
        commands: (
          .toolchain.commands // {}
          | with_entries(
              .value |= {
                real_path: (.real_path // ""),
                version: (.version // ""),
                sha256: (.sha256 // "")
              }
            )
        ),
        environment: (.toolchain.environment // {})
      }
    }' "$snapshot_file" > "$fingerprint_input"; then
    rm -f "$fingerprint_input"
    return 1
  fi
  fingerprint_hash=$(bk_sha256_file "$fingerprint_input")
  rm -f "$fingerprint_input"
  [ -n "$fingerprint_hash" ] || return 1
  printf '%s\n' "$fingerprint_hash"
}

resolve_git_ref_commit() {
  local repo_url="$1"
  local ref="$2"
  local refs=""
  local refname=""
  local commit=""

  if [ -z "$repo_url" ] || [ -z "$ref" ] || [ "$ref" = "HEAD" ] || [ "$ref" = "detached" ]; then
    return 1
  fi

  refs=$(git ls-remote "$repo_url" \
    "refs/heads/${ref}" \
    "refs/tags/${ref}" \
    "refs/tags/${ref}^{}" \
    "$ref" 2>/dev/null || true)

  refname="refs/heads/${ref}"
  commit=$(printf '%s\n' "$refs" | awk -v ref="$refname" '$2 == ref {print $1; exit}')
  if [ -z "$commit" ]; then
    refname="refs/tags/${ref}^{}"
    commit=$(printf '%s\n' "$refs" | awk -v ref="$refname" '$2 == ref {print $1; exit}')
  fi
  if [ -z "$commit" ]; then
    refname="refs/tags/${ref}"
    commit=$(printf '%s\n' "$refs" | awk -v ref="$refname" '$2 == ref {print $1; exit}')
  fi
  if [ -z "$commit" ]; then
    commit=$(printf '%s\n' "$refs" | awk '$2 ~ /\^\{\}$/ {print $1; exit}')
  fi
  if [ -z "$commit" ]; then
    commit=$(printf '%s\n' "$refs" | awk 'NF >= 2 {print $1; exit}')
  fi

  [ -n "$commit" ] || return 1
  printf '%s\n' "$commit"
}

validate_cached_source() {
  local source_info_file="$1"
  local source_type
  local repo_url
  local ref_name
  local cached_commit
  local current_commit
  local file_path
  local cached_sha256
  local current_sha256
  local container_path
  local cached_container_sha256
  local current_container_sha256
  local cached_host_fingerprint
  local current_host_fingerprint

  source_type=$(env_file_value "$source_info_file" BK_SOURCE_TYPE)
  case "$source_type" in
    git)
      repo_url=$(env_file_value "$source_info_file" BK_REPO_URL)
      ref_name=$(env_file_value "$source_info_file" BK_SOURCE_REF_NAME)
      cached_commit=$(env_file_value "$source_info_file" BK_SOURCE_RESOLVED_COMMIT)
      if [ -z "$repo_url" ] || [ -z "$ref_name" ] || [ -z "$cached_commit" ]; then
        echo "cached git source metadata is incomplete"
        return 1
      fi
      if [ "$(env_file_value "$source_info_file" BK_SOURCE_REF_KIND)" = commit ] &&
          [ "$ref_name" = "$cached_commit" ] && bk_validate_hex_length "$cached_commit" 40 'cached source commit'; then
        current_commit="$cached_commit"
      elif ! current_commit=$(resolve_git_ref_commit "$repo_url" "$ref_name"); then
        echo "cannot verify current git ref for ${repo_url} ${ref_name}"
        return 1
      fi
      if [ "$current_commit" != "$cached_commit" ]; then
        echo "source commit changed: cached ${cached_commit}, current ${current_commit}"
        return 1
      fi
      ;;
    file)
      file_path=$(env_file_value "$source_info_file" BK_FILE_PATH)
      cached_sha256=$(env_file_value "$source_info_file" BK_SHA256SUM)
      if [ -z "$file_path" ] || [ -z "$cached_sha256" ] || [ ! -f "$file_path" ]; then
        echo "cannot verify cached source archive"
        return 1
      fi
      current_sha256=$(bk_sha256_file "$file_path")
      if [ "$current_sha256" != "$cached_sha256" ]; then
        echo "source archive sha256 changed: cached ${cached_sha256}, current ${current_sha256}"
        return 1
      fi
      ;;
    *)
      echo "unsupported cached source type: ${source_type:-empty}"
      return 1
      ;;
  esac

  container_path=$(env_file_value "$source_info_file" BK_CONTAINER_IMAGE_PATH)
  cached_container_sha256=$(env_file_value "$source_info_file" BK_CONTAINER_IMAGE_SHA256SUM)
  if [ -n "$cached_container_sha256" ]; then
    if [ -z "$container_path" ] || [ ! -f "$container_path" ]; then
      echo "cannot verify cached container image"
      return 1
    fi
    current_container_sha256=$(bk_sha256_file "$container_path")
    if [ "$current_container_sha256" != "$cached_container_sha256" ]; then
      echo "container image sha256 changed: cached ${cached_container_sha256}, current ${current_container_sha256}"
      return 1
    fi
    return 0
  fi

  cached_host_fingerprint=$(manifest_value BK_CACHE_HOST_ENV_FINGERPRINT)
  if [ -n "$cached_host_fingerprint" ]; then
    if ! current_host_fingerprint=$(host_environment_fingerprint); then
      echo "host build cache restore requires actual environment fingerprint"
      return 1
    fi
    if [ "$current_host_fingerprint" != "$cached_host_fingerprint" ]; then
      echo "host build environment fingerprint changed: cached ${cached_host_fingerprint}, current ${current_host_fingerprint}"
      return 1
    fi
    if [ -n "$(manifest_value BK_CACHE_ENV_KEY_B64)" ] || [ -n "${BK_BUILD_CACHE_ENV_KEY:-}" ]; then
      if [ "$(manifest_value BK_CACHE_ENV_KEY_B64 | decode_base64_value 2>/dev/null || true)" != "${BK_BUILD_CACHE_ENV_KEY:-}" ]; then
        echo "host build cache environment key changed"
        return 1
      fi
    fi
    return 0
  fi

  if [ "${BK_BUILD_CACHE_ALLOW_HOST_ENV_CACHE:-false}" != "true" ]; then
    echo "host build cache restore requires BK_BUILD_CACHE_ALLOW_HOST_ENV_CACHE=true"
    return 1
  fi
  if [ -z "${BK_BUILD_CACHE_ENV_KEY:-}" ]; then
    echo "host build cache restore requires non-empty BK_BUILD_CACHE_ENV_KEY"
    return 1
  fi
  if [ "$(manifest_value BK_CACHE_ENV_KEY_B64 | decode_base64_value 2>/dev/null || true)" != "$BK_BUILD_CACHE_ENV_KEY" ]; then
    echo "host build cache environment key changed"
    return 1
  fi
}

restore_cache() {
  local current_inputs_hash
  local cached_inputs_hash
  local cached_source_info="${cache_dir}/results/source_info.env"
  local reason

  if [ "${BK_BUILD_CACHE_ENABLED:-true}" != "true" ]; then
    write_status disabled "BK_BUILD_CACHE_ENABLED is not true"
    return 1
  fi
  if ! cache_dir_available; then
    write_status disabled "$(cache_dir_unavailable_reason)"
    return 1
  fi
  if [[ "$system" == Grand_G && ( "$code" == fsdp-llm || "$code" == omnilearned ) ]]; then
    # The Python installation is shared by jobs and is outside the artifact tree.
    # shellcheck source=scripts/site/grand.sh
    source "$repo_root/scripts/site/grand.sh"
    grand_python_env "$code"
    if [[ ! -f "$GRAND_VENV/.ready" || ! -x "$GRAND_VENV/bin/python" ]]; then
      write_status miss "Grand Python environment is missing"
      return 1
    fi
  fi
  if [ ! -f "$cache_manifest" ]; then
    write_status miss "cache manifest is missing"
    return 1
  fi
  if [ ! -d "${cache_dir}/artifacts" ] || [ ! -f "$cached_source_info" ]; then
    write_status miss "cached artifacts or source_info.env are missing" false true
    return 1
  fi

  current_inputs_hash=$(build_inputs_hash)
  cached_inputs_hash=$(manifest_value BK_CACHE_BUILD_INPUTS_SHA256)
  if [ "$current_inputs_hash" != "$cached_inputs_hash" ]; then
    write_status miss "build inputs changed: cached ${cached_inputs_hash}, current ${current_inputs_hash}" false true
    return 1
  fi

  if ! reason=$(validate_payload_integrity "${cache_dir}/artifacts" "$cached_source_info" "cached"); then
    write_status miss "$reason" false true
    return 1
  fi

  if ! reason=$(validate_cached_source "$cached_source_info"); then
    write_status miss "$reason" false true
    return 1
  fi

  rm -rf "${repo_root}/artifacts"
  mkdir -p "${repo_root}/artifacts" "${repo_root}/results"
  cp -a "${cache_dir}/artifacts/." "${repo_root}/artifacts/"
  if [ -d "${cache_dir}/results" ]; then
    cp -a "${cache_dir}/results/." "${repo_root}/results/"
  fi
  if ! reason=$(validate_payload_integrity "${repo_root}/artifacts" "${repo_root}/results/source_info.env" "restored"); then
    rm -rf "${repo_root}/artifacts"
    rm -f "${repo_root}/results/source_info.env"
    write_status miss "$reason" false true
    return 1
  fi
  write_status hit "restored cached build artifacts" false true
  echo "build cache: hit for ${code}/${system}"
}

store_cache() {
  local tmp_dir
  local previous_status_file=""
  local previous_cache_status=""
  local inputs_hash
  local source_info_sha256=""
  local source_info_file="${repo_root}/results/source_info.env"
  local artifacts_sha256=""
  local container_sha256=""
  local host_fingerprint=""

  if [ "${BK_BUILD_CACHE_ENABLED:-true}" != "true" ]; then
    write_status disabled "BK_BUILD_CACHE_ENABLED is not true"
    return 0
  fi
  if ! cache_dir_available; then
    write_status disabled "$(cache_dir_unavailable_reason)"
    return 0
  fi
  if [ ! -d "${repo_root}/artifacts" ] || [ ! -f "$source_info_file" ]; then
    write_status miss "build completed but artifacts or source_info.env are missing"
    return 0
  fi
  if [ -f "$status_file" ]; then
    previous_cache_status=$(env_file_value "$status_file" BK_BUILD_CACHE_STATUS)
    if [ "$previous_cache_status" = "miss" ]; then
      previous_status_file=$(mktemp)
      cp "$status_file" "$previous_status_file"
    fi
  fi
  container_sha256=$(env_file_value "$source_info_file" BK_CONTAINER_IMAGE_SHA256SUM)
  if [ -z "$container_sha256" ]; then
    host_fingerprint=$(host_environment_fingerprint || true)
    if [ -z "$host_fingerprint" ] && [ -z "${BK_BUILD_CACHE_ENV_KEY:-}" ]; then
      write_status miss "host build cache store requires environment fingerprint or non-empty BK_BUILD_CACHE_ENV_KEY"
      append_restore_summary_to_status "$previous_status_file"
      return 0
    fi
  fi

  inputs_hash=$(build_inputs_hash)
  tmp_dir="${cache_dir}.tmp.$$"
  rm -rf "$tmp_dir"
  mkdir -p "${tmp_dir}/artifacts" "${tmp_dir}/results"
  cp -a "${repo_root}/artifacts/." "${tmp_dir}/artifacts/"
  cp "$source_info_file" "${tmp_dir}/results/source_info.env"
  if [ -f "${repo_root}/results/environment_snapshot_build_actual.json" ]; then
    cp "${repo_root}/results/environment_snapshot_build_actual.json" \
      "${tmp_dir}/results/environment_snapshot_build_actual.json"
  fi
  if ! source_info_sha256=$(bk_sha256_file "${tmp_dir}/results/source_info.env"); then
    rm -rf "$tmp_dir"
    write_status miss "build completed but source_info.env cannot be hashed"
    append_restore_summary_to_status "$previous_status_file"
    return 0
  fi
  if ! artifacts_sha256=$(artifact_tree_hash "${tmp_dir}/artifacts"); then
    rm -rf "$tmp_dir"
    write_status miss "build completed but artifacts cannot be hashed"
    append_restore_summary_to_status "$previous_status_file"
    return 0
  fi
  {
    printf 'BK_BUILD_CACHE_FORMAT=base64-v1\n'
    printf 'BK_CACHE_CODE_B64=%s\n' "$(bk_base64_encode_value "$code")"
    printf 'BK_CACHE_SYSTEM_B64=%s\n' "$(bk_base64_encode_value "$system")"
    printf 'BK_CACHE_BUILD_INPUTS_SHA256=%s\n' "$inputs_hash"
    printf 'BK_CACHE_SOURCE_INFO_SHA256=%s\n' "$source_info_sha256"
    printf 'BK_CACHE_ARTIFACTS_SHA256=%s\n' "$artifacts_sha256"
    printf 'BK_CACHE_HOST_ENV_FINGERPRINT=%s\n' "$host_fingerprint"
    printf 'BK_CACHE_ENV_KEY_B64=%s\n' "$(bk_base64_encode_value "${BK_BUILD_CACHE_ENV_KEY:-}")"
    printf 'BK_CACHE_CREATED_AT=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  } > "${tmp_dir}/manifest.env"

  rm -rf "$cache_dir"
  mkdir -p "$(dirname "$cache_dir")"
  mv "$tmp_dir" "$cache_dir"
  write_status miss "stored cache after build" true true
  append_restore_summary_to_status "$previous_status_file"
  echo "build cache: stored ${code}/${system}"
}

should_attempt_late_host_restore() {
  if [ "${BK_BUILD_CACHE_LATE_HOST_RESTORE:-true}" != "true" ]; then
    return 1
  fi
  if [ "${BK_BUILD_CACHE_ENABLED:-true}" != "true" ]; then
    return 1
  fi
  cache_dir_available || return 1
  [ -f "$cache_manifest" ] || return 1
  [ -d "${cache_dir}/artifacts" ] || return 1
  [ -f "${cache_dir}/results/source_info.env" ] || return 1
  [ -n "$(manifest_value BK_CACHE_HOST_ENV_FINGERPRINT)" ] || return 1
}

late_restore_hit=false
run_build_with_optional_late_host_restore() {
  local build_status=0

  if ! should_attempt_late_host_restore; then
    bash "${program_path}/build.sh" "$system"
    return $?
  fi

  echo "build cache: probing host build environment for ${code}/${system}"
  rm -f "$late_restore_status_file"
  set +e
  BK_BUILD_CACHE_LATE_RESTORE_PROBE=true \
    BK_BUILD_CACHE_LATE_RESTORE_EXIT_CODE="$late_restore_exit_code" \
    BK_BUILD_CACHE_LATE_RESTORE_STATUS_FILE="$late_restore_status_file" \
    bash "${program_path}/build.sh" "$system"
  build_status=$?
  set -e

  if [ -f "$late_restore_status_file" ]; then
    if restore_cache; then
      late_restore_hit=true
      return 0
    fi
    echo "build cache: late host restore miss for ${code}/${system}; running build.sh"
    rm -f "$late_restore_status_file"
    bash "${program_path}/build.sh" "$system"
    return $?
  fi

  if [ "$build_status" -ne 0 ]; then
    return "$build_status"
  fi
  return 0
}

validate_path_component "$code" code
validate_path_component "$system" system

case "$program_path" in
  /*) ;;
  *) program_path="${repo_root}/${program_path}" ;;
esac
if [ ! -f "${program_path}/build.sh" ]; then
  echo "build cache: build script not found: ${program_path}/build.sh" >&2
  exit 2
fi

mkdir -p "${repo_root}/results"
export BK_SYSTEM="${BK_SYSTEM:-$system}"
export BK_BENCHKIT_ROOT="$repo_root"
export PATH="${repo_root}/scripts/build_tool_wrappers:${PATH:-}"
# shellcheck source=scripts/common/build_tools.sh
source "${repo_root}/scripts/common/build_tools.sh"

if restore_cache; then
  exit 0
fi

echo "build cache: miss for ${code}/${system}; running build.sh"
run_build_with_optional_late_host_restore
if [ "$late_restore_hit" = true ]; then
  exit 0
fi
store_cache
