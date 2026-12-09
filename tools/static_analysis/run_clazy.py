#!/usr/bin/env python3
"""Run clazy-standalone in parallel against compile_commands.json and emit reports."""

import argparse
import collections
import concurrent.futures
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

DIAG_RE = re.compile(
    r"^(?P<file>[^:\n]+):(?P<line>\d+):(?P<col>\d+):\s+warning:\s+(?P<msg>.+?)\s+\[-Wclazy-(?P<check>[^\]]+)\]\s*$"
)


def get_supported_checks(clazy_bin: str) -> set[str]:
    proc = subprocess.run([clazy_bin, "--supported-checks-json"], capture_output=True, text=True)
    if proc.returncode != 0:
        return set()
    try:
        data = json.loads(proc.stdout)
        return {c["name"] for c in data.get("checks", []) if isinstance(c, dict) and "name" in c}
    except (json.JSONDecodeError, KeyError, TypeError):
        return set()


def load_checks(config_path: pathlib.Path, clazy_bin: str) -> str:
    supported = get_supported_checks(clazy_bin)
    checks = []
    for raw in config_path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if supported and line.startswith("no-") and line[3:] not in supported:
            print(f"[clazy] Skipping unsupported exclusion '{line}' for this clazy version.")
            continue
        checks.append(line)
    if not checks:
        raise ValueError(f"No clazy checks configured in {config_path}")
    return ",".join(checks)


def is_prod_source(path: pathlib.Path, repo_root: pathlib.Path) -> bool:
    try:
        rel = path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return False
    if rel.startswith(("build/", "tests/", "includes/")) or "_autogen" in rel or "/_deps/" in rel:
        return False
    return rel == "main.cpp" or rel.startswith(("Engine/", "GUI/"))


def load_target_files(compile_db: pathlib.Path, repo_root: pathlib.Path, diff_only: bool) -> list[pathlib.Path]:
    entries = json.loads(compile_db.read_text(encoding="utf-8"))
    seen: set[pathlib.Path] = set()
    files: list[pathlib.Path] = []
    for entry in entries:
        f = pathlib.Path(entry["file"])
        if not f.is_absolute():
            f = (pathlib.Path(entry["directory"]) / f).resolve()
        else:
            f = f.resolve()
        if f in seen or not f.exists():
            continue
        if is_prod_source(f, repo_root):
            seen.add(f)
            files.append(f)

    if diff_only:
        res1 = subprocess.run(
            ["git", "-C", str(repo_root), "diff", "--name-only", "HEAD"],
            capture_output=True, text=True, check=True,
        )
        res2 = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files", "--others", "--exclude-standard"],
            capture_output=True, text=True, check=True,
        )
        changed = {
            (repo_root / line.strip()).resolve()
            for line in (res1.stdout + "\n" + res2.stdout).splitlines()
            if line.strip()
        }
        files = [f for f in files if f in changed]

    return sorted(files)


def analyze_file(
    clazy_bin: str,
    build_dir: pathlib.Path,
    checks: str,
    repo_root: pathlib.Path,
    src_file: pathlib.Path,
) -> tuple[pathlib.Path, int, list[dict], str]:
    cmd = [
        clazy_bin,
        f"-checks={checks}",
        "-ignore-dirs=(_autogen|/includes/|/build/|/_deps/|/Qt/|/usr/)",
        f"-header-filter=^({re.escape(str(repo_root))}/(Engine|GUI)/)",
        "-p",
        str(build_dir),
        str(src_file),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    findings = []
    for line in combined.splitlines():
        m = DIAG_RE.match(line.strip())
        if not m:
            continue
        fpath = pathlib.Path(m.group("file")).resolve()
        if not is_prod_source(fpath, repo_root):
            continue
        findings.append({
            "checker_name": f"clazy-{m.group('check')}",
            "file": {"original_path": str(fpath)},
            "line": int(m.group("line")),
            "column": int(m.group("col")),
            "message": m.group("msg"),
        })
    return src_file, proc.returncode, findings, combined


def main() -> int:
    parser = argparse.ArgumentParser(description="Run clazy-standalone across production sources.")
    parser.add_argument("--config", required=True, help="Path to clazy check list file")
    parser.add_argument("--build-dir", required=True, help="Build directory containing compile_commands.json")
    parser.add_argument("--report-dir", required=True, help="Directory to write report.txt and report.json")
    parser.add_argument("--mode", choices=["probe", "floor"], default="probe")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--diff", action="store_true", help="Analyze only git-modified production files")
    args = parser.parse_args()

    clazy_bin = os.environ.get("CLAZY_BIN") or shutil.which("clazy-standalone")
    if not clazy_bin:
        print("ERROR: clazy-standalone not found on PATH.", file=sys.stderr)
        print("Install it with: sudo apt-get update && sudo apt-get install -y clazy", file=sys.stderr)
        return 1

    repo_root = pathlib.Path(__file__).resolve().parents[2]
    build_dir = pathlib.Path(args.build_dir).resolve()
    compile_db = build_dir / "compile_commands.json"
    if not compile_db.is_file():
        print(f"ERROR: Compilation database not found at {compile_db}", file=sys.stderr)
        return 1

    checks = load_checks(pathlib.Path(args.config), clazy_bin)
    files = load_target_files(compile_db, repo_root, args.diff)
    if not files:
        print("[clazy] No matching production files to analyze — skipping.")
        return 0

    print(f"[clazy] Running clazy-standalone on {len(files)} file(s) (jobs={args.jobs})...")

    all_findings: dict[tuple[str, int, int, str], dict] = {}
    failed_files: list[tuple[pathlib.Path, int, str]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = [
            pool.submit(analyze_file, clazy_bin, build_dir, checks, repo_root, f)
            for f in files
        ]
        done_count = 0
        for fut in concurrent.futures.as_completed(futures):
            src, rc, findings, output = fut.result()
            done_count += 1
            if rc != 0:
                failed_files.append((src, rc, output))
            for item in findings:
                key = (item["file"]["original_path"], item["line"], item["column"], item["checker_name"])
                all_findings[key] = item
            if done_count % 25 == 0 or done_count == len(files):
                print(f"[clazy] Progress: {done_count}/{len(files)} files analyzed...")

    reports = sorted(
        all_findings.values(),
        key=lambda r: (r["checker_name"], r["file"]["original_path"], r["line"], r["column"]),
    )

    report_dir = pathlib.Path(args.report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    json_path = report_dir / "report.json"
    txt_path = report_dir / "report.txt"

    json_path.write_text(json.dumps({"version": 1, "checks": checks, "analyzed_files": len(files), "failed_files": len(failed_files), "reports": reports}, indent=2), encoding="utf-8")

    lines = [
        f"Analyzed files: {len(files)}",
        f"Failed files:   {len(failed_files)}",
        f"Total reports:  {len(reports)}",
        "",
    ]
    by_check = collections.Counter(r["checker_name"] for r in reports)
    if by_check:
        lines.append("Summary by checker:")
        for k, v in by_check.most_common():
            lines.append(f"  {v:4d}  {k}")
        lines.append("")
        lines.append("Details:")
        root_prefix = str(repo_root) + "/"
        for r in reports:
            rel = r["file"]["original_path"].replace(root_prefix, "")
            lines.append(f"[{r['checker_name']}] {rel}:{r['line']}:{r['column']}: {r['message']}")

    if failed_files:
        lines.append("")
        lines.append("Failed translation units:")
        for src, rc, out in failed_files:
            lines.append(f"  {src} (exit {rc})")
            for err_line in out.splitlines()[:10]:
                lines.append(f"    {err_line}")

    txt_content = "\n".join(lines) + "\n"
    txt_path.write_text(txt_content, encoding="utf-8")

    print(f"[clazy] Saved text report: {txt_path}")
    print(f"[clazy] Saved JSON report: {json_path}")

    if args.mode == "probe":
        print("\n".join(lines[:40]))
        if len(lines) > 40:
            print(f"... ({len(lines) - 40} more lines in {txt_path})")
        return 0

    if failed_files or reports:
        print(txt_content)
        print(f"FAIL: [clazy] {len(reports)} warning(s), {len(failed_files)} failed file(s).", file=sys.stderr)
        return 2

    print("PASS: [clazy] 0 warnings.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
