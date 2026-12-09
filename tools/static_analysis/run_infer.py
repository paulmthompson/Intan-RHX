#!/usr/bin/env python3
"""Run Meta Infer (capture + whole-program analyze) and convert reports for CodeChecker."""

import argparse
import collections
import json
import os
import pathlib
import shutil
import subprocess
import sys


def load_extra_args(config_path: pathlib.Path) -> list[str]:
    args: list[str] = []
    if not config_path.is_file():
        return args
    for raw in config_path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            args.extend(line.split())
    return args


def is_prod_source(path: pathlib.Path, repo_root: pathlib.Path) -> bool:
    try:
        rel = path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return False
    if rel.startswith(("build/", "tests/", "includes/")) or "_autogen" in rel or "/_deps/" in rel:
        return False
    return rel == "main.cpp" or rel.startswith(("Engine/", "GUI/"))


def filter_compile_db(compile_db: pathlib.Path, repo_root: pathlib.Path, out_path: pathlib.Path, scope: str) -> int:
    entries = json.loads(compile_db.read_text(encoding="utf-8"))
    filtered = []
    seen: set[str] = set()
    for entry in entries:
        f = pathlib.Path(entry["file"])
        if not f.is_absolute():
            f = (pathlib.Path(entry["directory"]) / f).resolve()
        else:
            f = f.resolve()
        if not f.exists() or str(f) in seen:
            continue
        if not is_prod_source(f, repo_root):
            continue
        rel = f.relative_to(repo_root.resolve()).as_posix()
        if scope == "engine" and not rel.startswith("Engine/"):
            continue
        if scope == "gui" and not (rel.startswith("GUI/") or rel == "main.cpp"):
            continue
        seen.add(str(f))
        filtered.append(entry)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(filtered, indent=2), encoding="utf-8")
    return len(filtered)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Infer capture + analyze and emit CodeChecker-compatible reports.")
    parser.add_argument("--config", required=True, help="Path to infer extra-args config file")
    parser.add_argument("--build-dir", required=True, help="Build directory containing compile_commands.json")
    parser.add_argument("--report-dir", required=True, help="Output directory for infer-out, plist, report.txt, report.json")
    parser.add_argument("--mode", choices=["probe", "floor"], default="probe")
    parser.add_argument("--scope", choices=["prod", "engine", "gui"], default="prod")
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()

    infer_bin = os.environ.get("INFER_BIN") or shutil.which("infer")
    if not infer_bin:
        print("ERROR: infer not found on PATH.", file=sys.stderr)
        return 1

    repo_root = pathlib.Path(__file__).resolve().parents[2]
    build_dir = pathlib.Path(args.build_dir).resolve()
    compile_db = build_dir / "compile_commands.json"
    if not compile_db.is_file():
        print(f"ERROR: Compilation database not found at {compile_db}", file=sys.stderr)
        return 1

    report_dir = pathlib.Path(args.report_dir).resolve()
    infer_out = report_dir / "infer-out"
    plist_dir = report_dir / "plist"
    filtered_cdb = report_dir / "compile_commands.filtered.json"

    shutil.rmtree(infer_out, ignore_errors=True)
    shutil.rmtree(plist_dir, ignore_errors=True)
    report_dir.mkdir(parents=True, exist_ok=True)

    count = filter_compile_db(compile_db, repo_root, filtered_cdb, args.scope)
    if count == 0:
        print("[infer] No matching production files to analyze.")
        return 0

    extra_args = load_extra_args(pathlib.Path(args.config))

    capture_cmd = [
        infer_bin, "capture",
        "--results-dir", str(infer_out),
        "--project-root", str(repo_root),
        "--compilation-database", str(filtered_cdb),
        "--jobs", str(args.jobs),
        "--keep-going",
    ]
    print(f"[infer] Capturing {count} file(s) (scope={args.scope}, jobs={args.jobs})...")
    cap = subprocess.run(capture_cmd, cwd=str(repo_root))
    if cap.returncode != 0:
        print(f"[infer] WARNING: infer capture exited with code {cap.returncode} (continuing with captured files).", file=sys.stderr)

    analyze_cmd = [
        infer_bin, "analyze",
        "--results-dir", str(infer_out),
        "--project-root", str(repo_root),
        "--jobs", str(args.jobs),
        *extra_args,
    ]
    print(f"[infer] Running whole-program infer analyze (jobs={args.jobs})...")
    ana = subprocess.run(analyze_cmd, cwd=str(repo_root))
    if ana.returncode != 0:
        print(f"ERROR: infer analyze failed with exit code {ana.returncode}", file=sys.stderr)
        return ana.returncode

    infer_report_json = infer_out / "report.json"
    if not infer_report_json.is_file():
        print(f"ERROR: Expected Infer report not found at {infer_report_json}", file=sys.stderr)
        return 1

    # Convert to CodeChecker plist format if report-converter is available
    rc_bin = shutil.which("report-converter") or str(pathlib.Path.home() / ".local/bin/report-converter")
    if pathlib.Path(rc_bin).is_file():
        subprocess.run(
            [rc_bin, "-t", "fbinfer", "-o", str(plist_dir), str(infer_out)],
            cwd=str(repo_root),
            check=False,
        )

    raw_bugs = json.loads(infer_report_json.read_text(encoding="utf-8"))
    reports = []
    for bug in raw_bugs:
        rel_file = bug.get("file", "")
        abs_file = pathlib.Path(rel_file)
        if not abs_file.is_absolute():
            abs_file = (repo_root / rel_file).resolve()
        if not is_prod_source(abs_file, repo_root):
            continue
        reports.append({
            "checker_name": f"infer-{bug['bug_type'].lower().replace('_', '-')}",
            "bug_type": bug["bug_type"],
            "severity": bug.get("severity", ""),
            "file": {"original_path": str(abs_file)},
            "line": int(bug.get("line", 0)),
            "column": int(bug.get("column", 0)),
            "procedure": bug.get("procedure", ""),
            "message": bug.get("qualifier", ""),
            "bug_trace": bug.get("bug_trace", []),
        })

    reports.sort(key=lambda r: (r["checker_name"], r["file"]["original_path"], r["line"], r["column"]))

    json_path = report_dir / "report.json"
    txt_path = report_dir / "report.txt"
    json_path.write_text(
        json.dumps({"version": 1, "scope": args.scope, "captured_files": count, "reports": reports}, indent=2),
        encoding="utf-8",
    )

    lines = [
        f"Scope:          {args.scope}",
        f"Target files:   {count}",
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
            lines.append(f"[{r['severity']}] [{r['checker_name']}] {rel}:{r['line']}:{r['column']} ({r['procedure']})")
            lines.append(f"    {r['message']}")

    txt_content = "\n".join(lines) + "\n"
    txt_path.write_text(txt_content, encoding="utf-8")

    print(f"[infer] Saved text report: {txt_path}")
    print(f"[infer] Saved JSON report: {json_path}")

    if args.mode == "probe":
        print("\n".join(lines[:45]))
        if len(lines) > 45:
            print(f"... ({len(lines) - 45} more lines in {txt_path})")
        return 0

    if reports:
        print(txt_content)
        print(f"FAIL: [infer] {len(reports)} warning(s) found.", file=sys.stderr)
        return 2

    print("PASS: [infer] 0 warnings.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
