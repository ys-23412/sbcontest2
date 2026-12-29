"""
Shared GitHub Actions job summary ($GITHUB_STEP_SUMMARY) formatting and CLI helper.

Used across scrapers, data processors, validators, test runners, and workflow
finalizer steps (Ubuntu, macOS, and Windows) to render structured Markdown scan
and upload reports on the GitHub Actions run summary page.
"""
from __future__ import annotations

import argparse
import csv
import fnmatch
import json
import os
import platform
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo

DEFAULT_ARTIFACT_DIRS = (
    "screenshots",
    "screenshots_rdn",
    "screenshots_porthardy",
    "screenshots_canadabuys",
    "screenshots_scr",
    "screenshots_srd",
    "data",
)

DIAGNOSTIC_PATTERNS = (
    "*browser_check_blocked*",
    "*_validation_error*",
    "*listing_failure*",
    "*final_timeout*",
    "*action_error*",
)

STATUS_LABELS = {
    "success": "✅ Success",
    "ok": "✅ Success",
    "passed": "✅ Passed",
    "failure": "❌ Failure",
    "failed": "❌ Failed",
    "error": "❌ Error",
    "blocked": "🚫 Blocked",
    "cancelled": "⚪ Cancelled",
    "canceled": "⚪ Cancelled",
    "skipped": "⏭️ Skipped",
    "warning": "⚠️ Warning",
    "partial": "⚠️ Partial",
    "empty": "💤 Zero Tenders",
}


def status_badge(status: str | None) -> str:
    """Return a consistent emoji + label badge for a status string."""
    if not status:
        return "ℹ️ Completed"
    raw = str(status).strip()
    return STATUS_LABELS.get(raw.lower(), raw)


def escape_md_cell(value: Any, max_len: int = 240) -> str:
    """Format an arbitrary value safely for a GitHub Flavored Markdown table cell."""
    if value is None:
        return "—"
    text = str(value).replace("\r\n", " ").replace("\n", " ").replace("\r", " ").strip()
    if not text:
        return "—"
    text = text.replace("|", "\\|")
    if max_len and len(text) > max_len:
        text = text[: max_len - 3].rstrip() + "..."
    return text


def format_markdown_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """Render a GitHub Flavored Markdown table."""
    if not headers:
        return ""
    header_cells = [escape_md_cell(h, max_len=120) for h in headers]
    sep_cells = ["---"] * len(header_cells)
    lines = [
        "| " + " | ".join(header_cells) + " |",
        "| " + " | ".join(sep_cells) + " |",
    ]
    for row in rows:
        padded = list(row) + [""] * max(0, len(header_cells) - len(row))
        cells = [escape_md_cell(cell) for cell in padded[: len(header_cells)]]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def format_kv_bullets(items: Sequence[tuple[str, Any]]) -> str:
    """Render `- **Key:** Value` Markdown bullet items."""
    lines = []
    for key, val in items:
        if val is None or val == "":
            continue
        lines.append(f"- **{key}:** {val}")
    return "\n".join(lines)


def build_summary_section(
    title: str,
    *,
    bullets: Sequence[tuple[str, Any]] = (),
    table_headers: Sequence[str] = (),
    table_rows: Sequence[Sequence[Any]] = (),
    extra_markdown: str = "",
    level: int = 3,
) -> str:
    """Build a complete Markdown summary section without writing to disk."""
    heading_prefix = "#" * max(1, min(6, level))
    parts = [f"{heading_prefix} {title}"]

    bullet_block = format_kv_bullets(bullets)
    if bullet_block:
        parts.append(bullet_block)

    if table_headers and table_rows:
        parts.append(format_markdown_table(table_headers, table_rows))

    if extra_markdown and extra_markdown.strip():
        parts.append(extra_markdown.strip())

    return "\n\n".join(parts) + "\n\n"


def write_step_summary(markdown: str) -> bool:
    """Append Markdown text to $GITHUB_STEP_SUMMARY when running in GitHub Actions."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path or not markdown:
        return False
    try:
        text = markdown if markdown.endswith("\n") else markdown + "\n"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)
        return True
    except OSError:
        return False


def append_summary_section(
    title: str,
    *,
    bullets: Sequence[tuple[str, Any]] = (),
    table_headers: Sequence[str] = (),
    table_rows: Sequence[Sequence[Any]] = (),
    extra_markdown: str = "",
    level: int = 3,
) -> str:
    """Build a Markdown summary section, append it to $GITHUB_STEP_SUMMARY, and return it."""
    section = build_summary_section(
        title,
        bullets=bullets,
        table_headers=table_headers,
        table_rows=table_rows,
        extra_markdown=extra_markdown,
        level=level,
    )
    write_step_summary(section)
    return section


def _count_csv_rows(path: Path) -> int | str:
    try:
        with path.open("r", encoding="utf-8", errors="ignore", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            if header is None:
                return 0
            return sum(1 for row in reader if any(cell.strip() for cell in row))
    except OSError:
        return "?"


def _describe_json_file(path: Path) -> str:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except (OSError, ValueError):
        return "JSON file"

    if path.name == "bonfire_state.json" and isinstance(data, dict):
        urls = data.get("urls")
        if isinstance(urls, dict):
            return f"{len(urls)} tracked URLs"
    if isinstance(data, list):
        if len(data) == 1 and isinstance(data[0], dict) and isinstance(data[0].get("data"), list):
            return f"{len(data[0]['data'])} payload records"
        return f"{len(data)} records"
    if isinstance(data, dict):
        if "inserted_entries" in data or "failed_entries" in data:
            ins = len(data.get("inserted_entries") or [])
            fail = len(data.get("failed_entries") or [])
            return f"{ins} inserted, {fail} failed"
        return f"{len(data)} keys"
    return "JSON value"


def collect_artifact_inventory(
    base_path: str | Path = ".",
    dirs: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Scan output directories for generated CSVs, JSON payloads, screenshots, and error evidence."""
    root = Path(base_path)
    search_dirs = tuple(dirs) if dirs is not None else DEFAULT_ARTIFACT_DIRS

    csv_files: list[tuple[str, int | str]] = []
    json_files: list[tuple[str, str]] = []
    diagnostic_files: list[str] = []
    screenshot_count = 0

    seen: set[Path] = set()

    # Check top-level CSV/HTML artifacts sometimes downloaded directly into workspace root
    for top_name in ("bid_recent.csv", "bcbid.html"):
        candidate = root / top_name
        if candidate.is_file():
            seen.add(candidate.resolve())
            if candidate.suffix.lower() == ".csv":
                csv_files.append((top_name, _count_csv_rows(candidate)))

    for dir_name in search_dirs:
        folder = root / dir_name
        if not folder.is_dir():
            continue
        for item in sorted(folder.rglob("*")):
            if not item.is_file():
                continue
            resolved = item.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)

            rel = item.relative_to(root).as_posix()
            lower_name = item.name.lower()

            if any(fnmatch.fnmatch(lower_name, pat) for pat in DIAGNOSTIC_PATTERNS):
                diagnostic_files.append(rel)

            if lower_name.endswith(".png"):
                screenshot_count += 1
            elif lower_name.endswith(".csv"):
                if rel == "data/city.csv":
                    continue
                csv_files.append((rel, _count_csv_rows(item)))
            elif lower_name.endswith(".json"):
                json_files.append((rel, _describe_json_file(item)))

    return {
        "csv_files": csv_files,
        "json_files": json_files,
        "diagnostic_files": diagnostic_files,
        "screenshot_count": screenshot_count,
    }


def finalize_job_summary(
    job_name: str,
    job_status: str = "",
    base_path: str | Path = ".",
    dirs: Iterable[str] | None = None,
) -> str:
    """
    Append a job-level execution overview and artifact inventory to $GITHUB_STEP_SUMMARY.

    When a prior step timed out or exited before emitting any Markdown headings,
    surfaces any recovered CSV/JSON/diagnostic files directly so partial scan
    progress is still visible on the GitHub Actions summary page.
    """
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    existing = ""
    if summary_path and os.path.exists(summary_path):
        try:
            with open(summary_path, "r", encoding="utf-8", errors="ignore") as fh:
                existing = fh.read()
        except OSError:
            existing = ""

    has_structured_sections = any(
        line.lstrip().startswith("##")
        for line in existing.splitlines()
    )

    now_utc = datetime.now(timezone.utc)
    try:
        now_van = now_utc.astimezone(ZoneInfo("America/Vancouver"))
    except Exception:  # tzdata missing (e.g. Windows runners) -> fall back to UTC
        now_van = now_utc
    workflow = os.environ.get("GH_WORKFLOW_NAME") or os.environ.get("GITHUB_WORKFLOW") or ""
    runner = os.environ.get("RUNNER_OS") or platform.system()

    inventory = collect_artifact_inventory(base_path=base_path, dirs=dirs)
    csv_files = inventory["csv_files"]
    json_files = inventory["json_files"]
    diag_files = inventory["diagnostic_files"]
    screenshot_count = inventory["screenshot_count"]

    bullets: list[tuple[str, Any]] = [
        ("Job Status", status_badge(job_status)),
    ]
    if workflow:
        bullets.append(("Workflow", f"`{workflow}`"))
    bullets.append(("Runner", f"`{runner}`"))
    bullets.append((
        "Completed",
        f"`{now_van.strftime('%Y-%m-%d %H:%M:%S %Z')}` (`{now_utc.strftime('%H:%M:%SZ')}`)",
    ))
    if screenshot_count:
        bullets.append(("Screenshots Captured", screenshot_count))
    if diag_files:
        bullets.append((
            "Diagnostic Evidence",
            ", ".join(f"⚠️ `{p}`" for p in diag_files),
        ))

    artifact_rows: list[list[Any]] = []
    for rel, row_count in csv_files:
        artifact_rows.append([f"`{rel}`", "CSV", f"{row_count} rows"])
    for rel, desc in json_files:
        artifact_rows.append([f"`{rel}`", "JSON", desc])
    for rel in diag_files:
        artifact_rows.append([f"`{rel}`", "Diagnostic", "⚠️ Error / block capture"])

    extra_parts: list[str] = []
    if not has_structured_sections:
        if existing.strip():
            # Keep context clear when only a single plain line (e.g. browser_fallback) was written
            pass
        elif str(job_status).lower() in ("failure", "failed", "cancelled", "canceled"):
            extra_parts.append(
                "> ⚠️ **Note:** The main job step exited before writing an inline scan report "
                "(for example due to a timeout or early crash). Recovered files on disk are listed below."
            )
        if artifact_rows:
            extra_parts.append(
                format_markdown_table(["File", "Type", "Details"], artifact_rows)
            )
        else:
            extra_parts.append("_No generated CSV, JSON, or diagnostic files were found on disk._")
        section = append_summary_section(
            f"Job Summary: {job_name}",
            bullets=bullets,
            extra_markdown="\n\n".join(extra_parts),
            level=3,
        )
    else:
        if artifact_rows:
            table_md = format_markdown_table(["File", "Type", "Details"], artifact_rows)
            extra_parts.append(
                f"<details>\n<summary>Generated CSV, JSON & Diagnostic Files ({len(artifact_rows)})</summary>\n\n"
                f"{table_md}\n\n</details>"
            )
        section = append_summary_section(
            f"Job Overview: {job_name}",
            bullets=bullets,
            extra_markdown="\n\n".join(extra_parts),
            level=4,
        )

    return section


def _cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GitHub Actions step summary helper")
    sub = parser.add_subparsers(dest="command", required=True)

    fin = sub.add_parser("finalize", help="Append job-level execution overview and artifact summary")
    fin.add_argument("--job", required=True, help="Human-readable job name")
    fin.add_argument("--status", default="", help="GitHub Actions job.status value")
    fin.add_argument("--base-path", default=".", help="Workspace root directory")
    fin.add_argument("--dir", dest="dirs", action="append", help="Specific directories to scan")

    args = parser.parse_args(argv)
    if args.command == "finalize":
        rendered = finalize_job_summary(
            job_name=args.job,
            job_status=args.status,
            base_path=args.base_path,
            dirs=args.dirs,
        )
        try:
            print(rendered)
        except UnicodeEncodeError:
            print(rendered.encode("ascii", errors="replace").decode("ascii"))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
