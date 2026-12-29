"""
Run the scraper test suite and post a summary to Discord.

Usage:  python -m tests.run_and_report [extra pytest args]
Env:    DISCORD_WEBHOOK_URL - where to post (skipped if unset)
        SCRAPER_TEST_NAME   - what the report is called (default "Scraper tests")
        SCRAPER_TEST_SITES  - the sites it covered (default: the Single Day Schedule ones)
Exits with pytest's exit code so the GitHub Action fails when tests fail.
"""
import os
import sys

import pytest

from lib.discord import send_discord_embed
from lib.step_summary import append_summary_section, escape_md_cell, status_badge

GREEN, RED = 3066993, 15158332


class _Collector:
    def __init__(self):
        self.passed, self.failed, self.skipped = [], [], []

    def pytest_runtest_logreport(self, report):
        name = report.nodeid.split("::", 1)[-1]
        if report.failed:
            # Errors in fixtures (e.g. site down) surface in setup, so count every phase
            message = str(report.longrepr.reprcrash.message) if hasattr(report.longrepr, "reprcrash") else str(report.longrepr)
            self.failed.append((name, message.splitlines()[0][:300]))
        elif report.when == "call" and report.passed:
            self.passed.append(name)
        elif report.skipped:
            self.skipped.append(name)


def main(args):
    collector = _Collector()
    exit_code = pytest.main(["-v", *args], plugins=[collector])

    run_url = ""
    if os.getenv("GITHUB_RUN_ID"):
        run_url = f"{os.getenv('GITHUB_SERVER_URL', 'https://github.com')}/{os.getenv('GITHUB_REPOSITORY')}/actions/runs/{os.getenv('GITHUB_RUN_ID')}"

    # The Bonfire job of the weekly workflow sets these two; everything else uses the defaults
    name = os.getenv("SCRAPER_TEST_NAME") or "Scraper tests"
    sites = os.getenv("SCRAPER_TEST_SITES") or "RDN, Port Hardy, SRD (scr) and CanadaBuys"

    total = len(collector.passed) + len(collector.failed)
    if exit_code == 0:
        title = f"✅ {name}: all tests passed"
        description = f"All {len(collector.passed)} tests passed for {sites}."
        fields = {}
        color = GREEN
    else:
        title = f"❌ {name}: failures detected"
        description = (f"{len(collector.failed)} of {total} tests failed. "
                       "A site's page structure/styling may have changed - check the matching scraper.")
        failures = "\n".join(f"• **{t_name}**: {msg}" for t_name, msg in collector.failed) or f"pytest exit code {exit_code}"
        fields = {"Failures": failures[:1000]}
        color = RED

    if collector.skipped:
        fields["Skipped"] = ", ".join(collector.skipped)[:1000]
    if run_url:
        fields["Run"] = run_url

    failure_rows = [[f"`{t_name}`", "❌ Failed", msg] for t_name, msg in collector.failed]
    extra_parts = []
    if collector.passed:
        passed_list = "\n".join(f"- ✅ `{escape_md_cell(p)}`" for p in collector.passed)
        extra_parts.append(
            f"<details>\n<summary>Passed Tests ({len(collector.passed)})</summary>\n\n{passed_list}\n\n</details>"
        )
    if collector.skipped:
        skipped_list = "\n".join(f"- ⏭️ `{escape_md_cell(s)}`" for s in collector.skipped)
        extra_parts.append(
            f"<details>\n<summary>Skipped Tests ({len(collector.skipped)})</summary>\n\n{skipped_list}\n\n</details>"
        )

    append_summary_section(
        f"{name} Summary",
        bullets=[
            ("Status", status_badge("passed" if exit_code == 0 else "failed")),
            ("Sites Covered", sites),
            ("Passed", len(collector.passed)),
            ("Failed", len(collector.failed)),
            ("Skipped", len(collector.skipped)),
            ("Pytest Exit Code", exit_code),
        ],
        table_headers=["Test", "Result", "Failure Reason"] if failure_rows else (),
        table_rows=failure_rows,
        extra_markdown="\n\n".join(extra_parts),
    )

    print(f"\n{title}\n{description}")
    send_discord_embed(os.getenv("DISCORD_WEBHOOK_URL"), title, description, fields, color=color)
    return int(exit_code)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
