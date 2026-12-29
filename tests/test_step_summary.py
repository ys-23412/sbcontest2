"""Unit tests for lib/step_summary.py."""
from pathlib import Path

from lib.step_summary import (
    _cli,
    append_summary_section,
    collect_artifact_inventory,
    escape_md_cell,
    finalize_job_summary,
    format_markdown_table,
    status_badge,
)


def test_escape_and_markdown_table():
    assert escape_md_cell("A | B\nC") == "A \\| B C"
    assert escape_md_cell("") == "—"
    assert escape_md_cell(None) == "—"

    md = format_markdown_table(
        ["Scan", "Rows", "Notes"],
        [
            ["Region Scan", 12, "OK | clean"],
            ["Organization Scan Part 1", 0, "No\ntables"],
        ],
    )
    lines = md.splitlines()
    assert lines[0] == "| Scan | Rows | Notes |"
    assert lines[1] == "| --- | --- | --- |"
    assert lines[2] == "| Region Scan | 12 | OK \\| clean |"
    assert lines[3] == "| Organization Scan Part 1 | 0 | No tables |"


def test_append_summary_section_writes_to_env_path(monkeypatch, tmp_path: Path):
    summary_file = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    rendered = append_summary_section(
        "BC Bid Scraper Summary",
        bullets=[("Attempt", "`squid`"), ("Unique Rows", 14)],
        table_headers=["Scan", "Status", "Rows"],
        table_rows=[["Region Scan", status_badge("success"), 14]],
    )
    assert summary_file.read_text(encoding="utf-8") == rendered
    assert "### BC Bid Scraper Summary" in rendered
    assert "- **Attempt:** `squid`" in rendered
    assert "| Region Scan | ✅ Success | 14 |" in rendered


def test_append_summary_section_noop_without_env(monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    rendered = append_summary_section("Offline Run", bullets=[("Rows", 3)])
    assert "### Offline Run" in rendered


def test_finalize_job_summary_recovers_artifacts_on_early_exit(monkeypatch, tmp_path: Path):
    summary_file = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    monkeypatch.setenv("GH_WORKFLOW_NAME", "BC BID")

    shots = tmp_path / "screenshots"
    shots.mkdir()
    (shots / "Region_Scan.csv").write_text("col1,col2\na,1\nb,2\n", encoding="utf-8")
    (shots / "browser_check_blocked.png").write_bytes(b"png")

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "city.csv").write_text("city\nvictoria\n", encoding="utf-8")
    (data_dir / "bonfire_state.json").write_text(
        '{"version": 2, "urls": {"https://a": {}, "https://b": {}}}',
        encoding="utf-8",
    )

    inventory = collect_artifact_inventory(base_path=tmp_path)
    assert ("screenshots/Region_Scan.csv", 2) in inventory["csv_files"]
    assert all(p != "data/city.csv" for p, _ in inventory["csv_files"])
    assert ("data/bonfire_state.json", "2 tracked URLs") in inventory["json_files"]
    assert "screenshots/browser_check_blocked.png" in inventory["diagnostic_files"]

    _cli(["finalize", "--job", "BC Bid Scraper", "--status", "failure", "--base-path", str(tmp_path)])
    content = summary_file.read_text(encoding="utf-8")
    assert "### Job Summary: BC Bid Scraper" in content
    assert "❌ Failure" in content
    assert "screenshots/Region_Scan.csv" in content
    assert "2 rows" in content
    assert "screenshots/browser_check_blocked.png" in content
    assert "<details>" not in content  # Expanded automatically when no prior ## section exists


def test_finalize_job_summary_collapses_artifacts_when_sections_exist(monkeypatch, tmp_path: Path):
    summary_file = tmp_path / "step_summary.md"
    summary_file.write_text("### BC Bid Scraper Summary\n\nAll scans ok.\n\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    shots = tmp_path / "screenshots"
    shots.mkdir()
    (shots / "bid_recent.csv").write_text("id\n1\n2\n3\n", encoding="utf-8")

    finalize_job_summary("BC Bid Scraper", job_status="success", base_path=tmp_path)
    content = summary_file.read_text(encoding="utf-8")
    assert "#### Job Overview: BC Bid Scraper" in content
    assert "✅ Success" in content
    assert "<details>" in content
    assert "3 rows" in content
