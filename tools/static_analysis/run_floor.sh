#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

BUILD_DIR="${BUILD_DIR:-${REPO_ROOT}/build/clang-relwithdebinfo}"
COMPILE_DB="${COMPILE_DB:-${BUILD_DIR}/compile_commands.json}"
JOBS="${JOBS:-4}"
REPORT_ROOT="${REPORT_ROOT:-${REPO_ROOT}/build/codechecker}"

find_codechecker() {
    if [[ -n "${CODECHECKER_BIN:-}" && -x "${CODECHECKER_BIN}" ]]; then
        echo "${CODECHECKER_BIN}"
        return 0
    fi
    if command -v CodeChecker >/dev/null 2>&1; then
        command -v CodeChecker
        return 0
    fi
    if [[ -x "${HOME}/.local/bin/CodeChecker" ]]; then
        echo "${HOME}/.local/bin/CodeChecker"
        return 0
    fi
    echo "ERROR: CodeChecker not found on PATH or in ~/.local/bin/CodeChecker." >&2
    echo "Install it with: uv tool install --python 3.12 codechecker" >&2
    return 1
}

require_compile_db() {
    if [[ ! -f "${COMPILE_DB}" ]]; then
        echo "ERROR: Compilation database not found at: ${COMPILE_DB}" >&2
        echo "Configure/build with Clang + Ninja + CMAKE_EXPORT_COMPILE_COMMANDS=ON first, or set BUILD_DIR=..." >&2
        return 1
    fi
}

collect_diff_files() {
    local files=()
    while IFS= read -r rel; do
        [[ -z "${rel}" ]] && continue
        case "${rel}" in
            Engine/*.cpp|Engine/*.cc|Engine/*.cxx|GUI/*.cpp|GUI/*.cc|GUI/*.cxx|main.cpp)
                if [[ -f "${REPO_ROOT}/${rel}" ]]; then
                    files+=("${REPO_ROOT}/${rel}")
                fi
                ;;
        esac
    done < <(git -C "${REPO_ROOT}" diff --name-only HEAD; git -C "${REPO_ROOT}" ls-files --others --exclude-standard)

    if (( ${#files[@]} > 0 )); then
        printf '%s\n' "${files[@]}" | sort -u
    fi
}

run_analysis() {
    local name="$1"
    local config="$2"
    local skipfile="$3"
    local mode="$4" # "floor" or "probe"
    local diff_only="${5:-false}"

    local cc
    cc="$(find_codechecker)"
    require_compile_db

    if [[ ! -f "${config}" ]]; then
        echo "ERROR: Config file not found: ${config}" >&2
        return 1
    fi
    if [[ ! -f "${skipfile}" ]]; then
        echo "ERROR: Skipfile not found: ${skipfile}" >&2
        return 1
    fi

    local out_dir="${REPORT_ROOT}/${name}/plist"
    local txt_report="${REPORT_ROOT}/${name}/report.txt"
    local json_report="${REPORT_ROOT}/${name}/report.json"

    rm -rf "${out_dir}"
    mkdir -p "${out_dir}"

    local analyze_cmd=(
        "${cc}" analyze "${COMPILE_DB}"
        --config "${config}"
        --ignore "${skipfile}"
        --jobs "${JOBS}"
        --output "${out_dir}"
    )

    if grep -q '"clang-tidy"' "${config}"; then
        analyze_cmd+=(--analyzer-config "clang-tidy:cc-verbatim-args-file=${SCRIPT_DIR}/tidyargs.txt")
    fi
    if grep -q '"clangsa"' "${config}"; then
        analyze_cmd+=(--analyzer-config "clangsa:cc-verbatim-args-file=${SCRIPT_DIR}/saargs.txt")
    fi

    if [[ "${diff_only}" == "true" ]]; then
        local changed_files=()
        while IFS= read -r f; do
            [[ -n "${f}" ]] && changed_files+=("${f}")
        done < <(collect_diff_files)

        if (( ${#changed_files[@]} == 0 )); then
            echo "[${name}] No modified production .cpp files detected — skipping."
            return 0
        fi
        for f in "${changed_files[@]}"; do
            analyze_cmd+=(--file "${f}")
        done
        echo "[${name}] Analyzing ${#changed_files[@]} modified file(s)..."
    else
        echo "[${name}] Running CodeChecker analyze (jobs=${JOBS})..."
    fi

    "${analyze_cmd[@]}"

    local parse_rc=0
    "${cc}" parse "${out_dir}" > "${txt_report}" 2>&1 || parse_rc=$?
    "${cc}" parse "${out_dir}" -e json > "${json_report}" 2>/dev/null || true

    echo "[${name}] Saved text report: ${txt_report}"
    echo "[${name}] Saved JSON report: ${json_report}"

    if [[ "${mode}" == "probe" ]]; then
        cat "${txt_report}"
        echo ""
        echo "[${name}] Probe complete (CodeChecker parse exit code: ${parse_rc})."
        return 0
    fi

    if (( parse_rc != 0 )); then
        cat "${txt_report}"
        echo "FAIL: [${name}] Floor violation detected (exit code ${parse_rc})." >&2
        return "${parse_rc}"
    fi

    echo "PASS: [${name}] 0 warnings."
    return 0
}

usage() {
    cat <<EOF
Usage: $(basename "$0") <command> [options]

Commands:
  probe <config.json> [skipfile]   Run an exploratory CodeChecker audit under build/codechecker/
  probe-clazy [config.txt]         Run an exploratory clazy-standalone audit under build/codechecker/
  probe-infer [config.txt] [scope] Run an exploratory Infer audit (scope: prod|engine|gui, default: prod)
  tidy [--diff]                    Enforce floor_clang_tidy.json across production code
  clangsa-engine [--diff]          Enforce floor_clangsa_engine.json across Engine/
  clangsa-gui [--diff]             Enforce floor_clangsa_gui.json across GUI/ and main.cpp
  cppcheck [--diff]                Enforce floor_cppcheck.json across production code
  clazy [--diff]                   Enforce floor_clazy.txt across production code
  infer                            Enforce floor_infer.txt across production code
  all                              Enforce all active floor configurations

Environment overrides:
  BUILD_DIR       CMake build directory containing compile_commands.json (default: build/clang-relwithdebinfo)
  COMPILE_DB      Explicit path to compile_commands.json
  JOBS            Parallel analyzer jobs (default: 4)
  REPORT_ROOT     Output directory for reports (default: build/codechecker)
  CODECHECKER_BIN Explicit path to CodeChecker executable
EOF
}

cmd="${1:-}"
shift || true

case "${cmd}" in
    probe)
        cfg="${1:-}"
        skip="${2:-${SCRIPT_DIR}/skipfile_prod.txt}"
        if [[ -z "${cfg}" ]]; then
            echo "ERROR: probe requires a config JSON path." >&2
            usage
            exit 2
        fi
        [[ -f "${cfg}" ]] || cfg="${SCRIPT_DIR}/${cfg}"
        [[ -f "${skip}" ]] || skip="${SCRIPT_DIR}/${skip}"
        name="$(basename "${cfg}" .json)"
        run_analysis "${name}" "${cfg}" "${skip}" "probe" "false"
        ;;
    probe-clazy)
        cfg="${1:-${SCRIPT_DIR}/probe_clazy.txt}"
        [[ -f "${cfg}" ]] || cfg="${SCRIPT_DIR}/${cfg}"
        name="$(basename "${cfg}" .txt)"
        python3 "${SCRIPT_DIR}/run_clazy.py" \
            --config "${cfg}" \
            --build-dir "${BUILD_DIR}" \
            --report-dir "${REPORT_ROOT}/${name}" \
            --jobs "${JOBS}" \
            --mode probe
        ;;
    probe-infer)
        cfg="${1:-${SCRIPT_DIR}/probe_infer.txt}"
        scope="${2:-prod}"
        [[ -f "${cfg}" ]] || cfg="${SCRIPT_DIR}/${cfg}"
        name="$(basename "${cfg}" .txt)"
        python3 "${SCRIPT_DIR}/run_infer.py" \
            --config "${cfg}" \
            --build-dir "${BUILD_DIR}" \
            --report-dir "${REPORT_ROOT}/${name}" \
            --jobs "${JOBS}" \
            --scope "${scope}" \
            --mode probe
        ;;
    clazy)
        diff_args=()
        if [[ "${1:-}" == "--diff" ]]; then
            diff_args=(--diff)
        fi
        python3 "${SCRIPT_DIR}/run_clazy.py" \
            --config "${SCRIPT_DIR}/floor_clazy.txt" \
            --build-dir "${BUILD_DIR}" \
            --report-dir "${REPORT_ROOT}/floor_clazy" \
            --jobs "${JOBS}" \
            --mode floor \
            "${diff_args[@]}"
        ;;
    tidy)
        diff_flag="false"
        if [[ "${1:-}" == "--diff" ]]; then
            diff_flag="true"
        fi
        run_analysis "floor_clang_tidy" "${SCRIPT_DIR}/floor_clang_tidy.json" "${SCRIPT_DIR}/skipfile_prod.txt" "floor" "${diff_flag}"
        ;;
    clangsa-engine)
        diff_flag="false"
        if [[ "${1:-}" == "--diff" ]]; then
            diff_flag="true"
        fi
        run_analysis "floor_clangsa_engine" "${SCRIPT_DIR}/floor_clangsa_engine.json" "${SCRIPT_DIR}/skipfile_engine.txt" "floor" "${diff_flag}"
        ;;
    clangsa-gui)
        diff_flag="false"
        if [[ "${1:-}" == "--diff" ]]; then
            diff_flag="true"
        fi
        run_analysis "floor_clangsa_gui" "${SCRIPT_DIR}/floor_clangsa_gui.json" "${SCRIPT_DIR}/skipfile_gui.txt" "floor" "${diff_flag}"
        ;;
    cppcheck)
        diff_flag="false"
        if [[ "${1:-}" == "--diff" ]]; then
            diff_flag="true"
        fi
        run_analysis "floor_cppcheck" "${SCRIPT_DIR}/floor_cppcheck.json" "${SCRIPT_DIR}/skipfile_prod.txt" "floor" "${diff_flag}"
        ;;
    infer)
        python3 "${SCRIPT_DIR}/run_infer.py" \
            --config "${SCRIPT_DIR}/floor_infer.txt" \
            --build-dir "${BUILD_DIR}" \
            --report-dir "${REPORT_ROOT}/floor_infer" \
            --jobs "${JOBS}" \
            --scope prod \
            --mode floor
        ;;
    all)
        ran_any=false
        if [[ -f "${SCRIPT_DIR}/floor_clang_tidy.json" ]]; then
            run_analysis "floor_clang_tidy" "${SCRIPT_DIR}/floor_clang_tidy.json" "${SCRIPT_DIR}/skipfile_prod.txt" "floor" "false"
            ran_any=true
        fi
        if [[ -f "${SCRIPT_DIR}/floor_clangsa_engine.json" ]]; then
            run_analysis "floor_clangsa_engine" "${SCRIPT_DIR}/floor_clangsa_engine.json" "${SCRIPT_DIR}/skipfile_engine.txt" "floor" "false"
            ran_any=true
        fi
        if [[ -f "${SCRIPT_DIR}/floor_clangsa_gui.json" ]]; then
            run_analysis "floor_clangsa_gui" "${SCRIPT_DIR}/floor_clangsa_gui.json" "${SCRIPT_DIR}/skipfile_gui.txt" "floor" "false"
            ran_any=true
        fi
        if [[ -f "${SCRIPT_DIR}/floor_cppcheck.json" ]]; then
            run_analysis "floor_cppcheck" "${SCRIPT_DIR}/floor_cppcheck.json" "${SCRIPT_DIR}/skipfile_prod.txt" "floor" "false"
            ran_any=true
        fi
        if [[ -f "${SCRIPT_DIR}/floor_clazy.txt" ]]; then
            python3 "${SCRIPT_DIR}/run_clazy.py" \
                --config "${SCRIPT_DIR}/floor_clazy.txt" \
                --build-dir "${BUILD_DIR}" \
                --report-dir "${REPORT_ROOT}/floor_clazy" \
                --jobs "${JOBS}" \
                --mode floor
            ran_any=true
        fi
        if [[ -f "${SCRIPT_DIR}/floor_infer.txt" ]]; then
            python3 "${SCRIPT_DIR}/run_infer.py" \
                --config "${SCRIPT_DIR}/floor_infer.txt" \
                --build-dir "${BUILD_DIR}" \
                --report-dir "${REPORT_ROOT}/floor_infer" \
                --jobs "${JOBS}" \
                --scope prod \
                --mode floor
            ran_any=true
        fi
        if [[ "${ran_any}" == "false" ]]; then
            echo "No floor configs promoted yet under ${SCRIPT_DIR}."
            exit 1
        fi
        ;;
    -h|--help|"")
        usage
        ;;
    *)
        echo "Unknown command: ${cmd}" >&2
        usage
        exit 2
        ;;
esac
