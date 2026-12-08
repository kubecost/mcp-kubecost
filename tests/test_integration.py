"""Integration tests — require a live kubecost api endpoint.

These tests are NOT run by default. To run them:

    uv run pytest -m integration

They call the real MCP server tools via the fastmcp CLI, matching commands like:

    fastmcp call tests/mcp-demo.json kubecost_get_workload_costs --input-json '{"window": "15d"}'
    fastmcp call http://localhost:3030/mcp kubecost_get_local_disk_savings

``MCP_KUBECOST_TARGET`` selects what to test, and takes either form the fastmcp
CLI accepts:

  - **An MCPConfig file.** fastmcp starts the server itself from local source,
    using the env block declared in the file — so this exercises your working
    tree. Against the public demo, the same target CI uses::

        MCP_KUBECOST_TARGET=tests/mcp-demo.json uv run pytest -m integration

  - **A URL of an already-running server.** No config file needed. Note this
    tests whatever code that server is running, which for a deployed pod is the
    shipped image, not your local changes::

        MCP_KUBECOST_TARGET=http://localhost:3030/mcp uv run pytest -m integration

The default target is the developer's own ``.agents/mcp.json`` (gitignored), and
``MCP_KUBECOST_CONFIG`` is still honoured as the old name for this setting.
Tests skip when a file target is missing, so a checkout without one is not a
failure; a URL target is not probed in advance, so an unreachable one fails.

Prerequisites:
  - The target's KUBECOST_BASE_URL must point to a live instance.
  - Optionally set KUBECOST_API_KEY there for authenticated endpoints.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import pytest

DEFAULT_MCP_TARGET = os.path.join(os.path.dirname(__file__), "..", ".agents", "mcp.json")
MCP_TARGET = os.environ.get("MCP_KUBECOST_TARGET") or os.environ.get("MCP_KUBECOST_CONFIG") or DEFAULT_MCP_TARGET

pytestmark = pytest.mark.integration


def _fastmcp(*args: str) -> subprocess.CompletedProcess:
    """Run `fastmcp <args>` via uv and return the result."""
    return subprocess.run(
        ["uv", "run", "fastmcp", *args],
        capture_output=True,
        text=True,
        timeout=120,
    )


def _call_tool(target: str, tool: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Call a tool and return its parsed structured response.

    The CLI writes its logging to stderr, so stdout is the response body alone.
    """
    result = _fastmcp("call", target, tool, "--input-json", json.dumps(payload))
    assert result.returncode == 0, f"fastmcp exited {result.returncode} for {tool} {payload}:\n{result.stderr}"
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        pytest.fail(f"Could not parse {tool} output as JSON ({exc}).\nstdout was:\n{result.stdout[:500]}")


@pytest.fixture(scope="module")
def mcp_target() -> str:
    """The fastmcp target: a URL of a running server, or a local MCPConfig file.

    A URL is passed through untouched — fastmcp connects to it directly, so no
    config file has to exist. A file target is resolved and must be present.
    """
    if urlsplit(MCP_TARGET).scheme in ("http", "https"):
        return MCP_TARGET
    path = os.path.abspath(MCP_TARGET)
    if not os.path.isfile(path):
        pytest.skip(f"MCP target not found at {path} (set MCP_KUBECOST_TARGET to a config file or a server URL)")
    return path


class TestIntegrationGetKubecostWorkloadCosts:
    def test_returns_status_ok_or_empty(self, mcp_target):
        result = _fastmcp("call", mcp_target, "kubecost_get_workload_costs", "--input-json", '{"window": "15d"}')
        assert result.returncode == 0, f"fastmcp exited {result.returncode}:\n{result.stderr}"
        output = result.stdout
        assert '"status"' in output or "status" in output
        # Must not return an error status for a live cluster
        assert '"error"' not in output or '"ok"' in output or '"empty"' in output

    def test_response_includes_rows_or_empty(self, mcp_target):
        result = _fastmcp(
            "call",
            mcp_target,
            "kubecost_get_workload_costs",
            "--input-json",
            '{"window": "15d", "aggregate": "namespace"}',
        )
        assert result.returncode == 0, f"fastmcp exited {result.returncode}:\n{result.stderr}"


# ── allocation row counts per window ─────────────────────────────────────────

# A label no workload carries, so Kubecost emits exactly one '__unallocated__'
# entry per bucket. Row count then depends only on the window — not on how many
# namespaces, clusters or workloads this particular cluster happens to have.
# This test is critical
_NONEXISTENT_LABEL_AGGREGATE = "label:fake"

# Window lengths, in days, to check.
_WINDOW_CASES = [3, 7]


def _complete_days_window(days: int) -> str:
    """Return an RFC3339 range of *days* whole days ending at today's 00:00 UTC.

    Relative expressions such as '3d' include the in-progress UTC day. Just after
    midnight Kubecost has no daily bucket for that day yet, so the daily call
    returns one row fewer than the accumulated call reports days. Ending the
    window at the last completed midnight keeps both calls on the same days
    whenever CI runs.
    """
    end = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=days)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return f"{start.strftime(fmt)},{end.strftime(fmt)}"


@pytest.fixture(scope="module")
def allocation_call(mcp_target):
    """Return a memoized caller for kubecost_get_workload_costs.

    Each (days, accumulate) pair costs a subprocess round-trip, so results are
    cached for the module rather than re-fetched per assertion.
    """
    cache: dict[tuple[int, bool], dict[str, Any]] = {}
    # One window per length for the whole module, so a run that crosses UTC
    # midnight still compares the two modes over the same range.
    windows: dict[int, str] = {}

    def _call(days: int, *, accumulate: bool) -> dict[str, Any]:
        key = (days, accumulate)
        if key not in cache:
            window = windows.setdefault(days, _complete_days_window(days))
            response = _call_tool(
                mcp_target,
                "kubecost_get_workload_costs",
                {
                    "window": window,
                    "accumulate": accumulate,
                    "aggregate": _NONEXISTENT_LABEL_AGGREGATE,
                    # Keep the row set complete: nothing filtered as trivial, nothing truncated.
                    "min_total_cost": 0.0,
                    "top_n": 100,
                },
            )
            status = response.get("status")
            if status == "empty":
                pytest.skip(f"No allocation data on this cluster for {window}.")
            assert status == "ok", f"Expected ok for window={window} accumulate={accumulate}: {response.get('message')}"
            cache[key] = response
        return cache[key]

    return _call


class TestIntegrationAllocationRowCounts:
    """Row counts must track the queried window against a live Kubecost api.

    Regression cover for the bug where accumulate=false collapsed every daily
    bucket into a single row and reported the window as one day.

    Every daily assertion is anchored to the *accumulated* response rather than
    to the daily one's own resolved window. That matters: the bug corrupted both
    halves of the daily response together (1 row, 1 day), so comparing it only
    against itself would have passed vacuously. The accumulated response was
    correct throughout, which makes it the trustworthy reference.
    """

    @pytest.mark.parametrize("expected_days", _WINDOW_CASES)
    def test_accumulated_returns_exactly_one_row(self, allocation_call, expected_days):
        response = allocation_call(expected_days, accumulate=True)
        assert response["row_count"] == 1, (
            f"Expected 1 accumulated row for the nonexistent label {_NONEXISTENT_LABEL_AGGREGATE!r}; got "
            f"{response['row_count']}. A real 'fake' label on this cluster would produce more — change "
            f"_NONEXISTENT_LABEL_AGGREGATE."
        )
        assert len(response["rows"]) == 1
        assert response["truncated"] is False

    @pytest.mark.parametrize("expected_days", _WINDOW_CASES)
    def test_daily_returns_one_row_per_day_of_the_window(self, allocation_call, expected_days):
        """The core invariant: N days of window produce N daily rows for a single key."""
        days = allocation_call(expected_days, accumulate=True)["resolved_window"]["days"]
        response = allocation_call(expected_days, accumulate=False)
        assert response["row_count"] == days, (
            f"Expected one row per day for {expected_days}d: the accumulated call resolved to {days} day(s) "
            f"but the daily call returned {response['row_count']} row(s)."
        )
        assert len(response["rows"]) == response["row_count"]
        assert response["truncated"] is False

    @pytest.mark.parametrize("expected_days", _WINDOW_CASES)
    def test_both_modes_resolve_the_same_window(self, allocation_call, expected_days):
        """Bucketing changes the row shape, never the range the server queried."""
        accumulated = allocation_call(expected_days, accumulate=True)["resolved_window"]
        daily = allocation_call(expected_days, accumulate=False)["resolved_window"]
        assert (daily["display_start"], daily["display_end"], daily["days"]) == (
            accumulated["display_start"],
            accumulated["display_end"],
            accumulated["days"],
        ), f"accumulate=false reported {daily['display']} but accumulate=true reported {accumulated['display']}"

    @pytest.mark.parametrize("expected_days", _WINDOW_CASES)
    def test_resolved_window_matches_requested_days(self, allocation_call, expected_days):
        days = allocation_call(expected_days, accumulate=True)["resolved_window"]["days"]
        if days < expected_days:
            pytest.skip(f"Cluster holds only {days} day(s) of history for {expected_days}d.")
        assert days == expected_days

    @pytest.mark.parametrize("expected_days", _WINDOW_CASES)
    def test_daily_rows_are_consecutive_single_days(self, allocation_call, expected_days):
        accumulated = allocation_call(expected_days, accumulate=True)["resolved_window"]
        rows = allocation_call(expected_days, accumulate=False)["rows"]

        assert all(r["window_start"] == r["window_end"] for r in rows), (
            f"Every daily row should cover a single day: {[(r['window_start'], r['window_end']) for r in rows]}"
        )

        starts = [r["window_start"] for r in rows]
        assert len(set(starts)) == len(starts), f"Daily rows must not repeat a date: {starts}"
        assert starts == sorted(starts), f"Daily rows should be in date order: {starts}"

        parsed = [date.fromisoformat(s) for s in starts]
        assert all(b - a == timedelta(days=1) for a, b in zip(parsed, parsed[1:], strict=False)), (
            f"Daily rows should cover consecutive days: {starts}"
        )
        # The series must cover the accumulated window end to end.
        assert starts[0] == accumulated["display_start"]
        assert rows[-1]["window_end"] == accumulated["display_end"]

    @pytest.mark.parametrize("expected_days", _WINDOW_CASES)
    def test_accumulated_row_spans_the_whole_window(self, allocation_call, expected_days):
        """The single accumulated row carries the full window, window_end included."""
        response = allocation_call(expected_days, accumulate=True)
        resolved = response["resolved_window"]
        row = response["rows"][0]
        assert row["window_start"] == resolved["display_start"]
        assert row["window_end"] == resolved["display_end"]

    @pytest.mark.parametrize("expected_days", _WINDOW_CASES)
    def test_totals_agree_across_accumulate_modes(self, allocation_call, expected_days):
        """Splitting the window into daily buckets must not change the money."""
        accumulated = allocation_call(expected_days, accumulate=True)["total_cost"]
        daily_response = allocation_call(expected_days, accumulate=False)
        daily = daily_response["total_cost"]

        assert daily == pytest.approx(sum(r["total_cost"] for r in daily_response["rows"]), abs=0.05)
        # The window holds only completed days, but Kubecost can still revise
        # recent data between the two calls, so compare within a tolerance.
        assert daily == pytest.approx(accumulated, rel=0.01)


_PROFILES = ("high-availability", "production", "development")
_EXPECTED_CPU_TARGETS = {
    "high-availability": 0.50,
    "production": 0.65,
    "development": 0.80,
}
# Kubecost floors tiny CPU recommendations (~10m). Below this, equal recs are expected.
_CPU_FLOOR_M = 15.0
# monthlySavings_cpu is reported in USD cents. A 1¢ "inversion" is rounding, not the formula.
_SAVINGS_TOLERANCE_USD = 0.01


def _row_get(row: dict[str, Any], *keys: str, default: Any = "") -> Any:
    for key in keys:
        if key in row and row[key] is not None:
            return row[key]
    return default


def _container_key(row: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(_row_get(row, "cluster_id", "clusterID")),
        str(_row_get(row, "namespace")),
        str(_row_get(row, "controller_name", "controllerName")),
        str(_row_get(row, "container_name", "containerName")),
    )


def _recommended_cpu(row: dict[str, Any]) -> float:
    return float(_row_get(row, "recommended_cpu_in_milli_cores", "Recommended_cpuInMilliCores", default=0) or 0)


def _cpu_savings(row: dict[str, Any]) -> float:
    return float(_row_get(row, "monthly_savings_cpu", "monthlySavings_cpu", default=0) or 0)


@pytest.fixture(scope="module")
def savings_by_profile(mcp_target) -> dict[str, dict[str, Any]]:
    """Fetch all three profiles with window/quantiles/filters pinned.

    Only target utilization differs, so recommendation and savings order can be
    attributed to the Kubecost formula ``recommended = usage / target``.
    """
    results: dict[str, dict[str, Any]] = {}
    for profile in _PROFILES:
        response = _call_tool(
            mcp_target,
            "kubecost_get_container_sizing",
            {
                "profile": profile,
                "window": "15d",
                "q_cpu": 0.80,
                "q_ram": 0.95,
                "top_n": 100,
            },
        )
        status = response.get("status")
        if status == "empty":
            pytest.skip(f"No container savings data on this cluster for profile={profile}.")
        assert status == "ok", f"Expected ok for profile={profile}: {response.get('message')}"
        results[profile] = response
    return results


class TestIntegrationGetContainerSavingsRecommendations:
    def test_returns_status_ok_or_empty(self, mcp_target):
        result = _fastmcp("call", mcp_target, "kubecost_get_container_sizing", "--input-json", '{"window": "15d"}')
        assert result.returncode == 0, f"fastmcp exited {result.returncode}:\n{result.stderr}"
        output = result.stdout
        assert '"status"' in output or "status" in output

    def test_high_availability_profile(self, mcp_target):
        result = _fastmcp(
            "call",
            mcp_target,
            "kubecost_get_container_sizing",
            "--input-json",
            '{"profile": "high-availability"}',
        )
        assert result.returncode == 0, f"fastmcp exited {result.returncode}:\n{result.stderr}"

    def test_development_profile(self, mcp_target):
        result = _fastmcp(
            "call",
            mcp_target,
            "kubecost_get_container_sizing",
            "--input-json",
            '{"profile": "development"}',
        )
        assert result.returncode == 0, f"fastmcp exited {result.returncode}:\n{result.stderr}"

    def test_profiles_echo_increasing_cpu_target_utilization(self, savings_by_profile):
        """HA 0.50 < production 0.65 < development 0.80 on CPU.

        RAM does not follow the same ladder: `development` holds memory at the production
        target rather than squeezing it, because an under-provisioned memory request invites
        eviction instead of merely slowing the workload down.
        """
        for profile, expected in _EXPECTED_CPU_TARGETS.items():
            params = savings_by_profile[profile].get("parameters") or {}
            assert params.get("target_cpu_utilization") == expected, (
                f"{profile} should send target_cpu_utilization={expected}, got {params.get('target_cpu_utilization')}"
            )
            ram = params.get("target_ram_utilization")
            assert ram is not None and ram <= expected, (
                f"{profile} target_ram_utilization must never exceed the CPU target, got {ram} vs {expected}"
            )

    def test_profile_recommendations_are_directionally_correct(self, savings_by_profile):
        """Lower target utilization must produce a larger request and less CPU savings.

        Shared containers only. Tiny recs sit on Kubecost's ~10m floor and may
        tie; anything above the floor must never invert, and at least one
        container must show the strict HA > production > development order.
        Dollar savings are compared within a cent so API rounding cannot fail
        the ladder when the millicores themselves are ordered correctly.
        """
        indexed = {
            profile: {_container_key(row): row for row in (response.get("rows") or [])}
            for profile, response in savings_by_profile.items()
        }
        common = set.intersection(*(set(rows) for rows in indexed.values()))
        if not common:
            pytest.skip("No overlapping containers across the three profile responses.")

        inverted_cpu: list[str] = []
        inverted_savings: list[str] = []
        strict_cpu = 0
        above_floor = 0
        for key in common:
            ha, prod, dev = (indexed[p][key] for p in _PROFILES)
            ha_cpu, prod_cpu, dev_cpu = _recommended_cpu(ha), _recommended_cpu(prod), _recommended_cpu(dev)
            ha_sav, prod_sav, dev_sav = _cpu_savings(ha), _cpu_savings(prod), _cpu_savings(dev)
            label = "/".join(key)
            if ha_cpu < prod_cpu or prod_cpu < dev_cpu:
                inverted_cpu.append(f"{label}: HA={ha_cpu} prod={prod_cpu} dev={dev_cpu}")
            if ha_sav > prod_sav + _SAVINGS_TOLERANCE_USD or prod_sav > dev_sav + _SAVINGS_TOLERANCE_USD:
                inverted_savings.append(f"{label}: HA=${ha_sav:.2f} prod=${prod_sav:.2f} dev=${dev_sav:.2f}")
            if prod_cpu >= _CPU_FLOOR_M:
                above_floor += 1
                if ha_cpu > prod_cpu > dev_cpu:
                    strict_cpu += 1

        assert not inverted_cpu, (
            "Recommended CPU must be HA >= production >= development "
            "(lower target = more headroom). Inversions:\n  " + "\n  ".join(inverted_cpu[:10])
        )
        assert not inverted_savings, (
            "CPU savings must be HA <= production <= development "
            "(lower target = less savings). Inversions:\n  " + "\n  ".join(inverted_savings[:10])
        )
        if above_floor == 0:
            pytest.skip(f"No shared containers with production recommended CPU >= {_CPU_FLOOR_M}m.")
        assert strict_cpu >= 1, (
            f"Expected at least one above-floor container with HA > production > development "
            f"recommended CPU; checked {above_floor} container(s) across {len(common)} shared rows."
        )


class TestIntegrationGetAbandonedWorkloads:
    def test_returns_status_ok_or_empty(self, mcp_target):
        result = _fastmcp("call", mcp_target, "kubecost_get_abandoned_workloads", "--input-json", "{}")
        assert result.returncode == 0, f"fastmcp exited {result.returncode}:\n{result.stderr}"
        output = result.stdout
        assert '"status"' in output or "status" in output
        assert '"error"' not in output or '"ok"' in output or '"empty"' in output

    def test_default_limit_returns_20(self, mcp_target):
        result = _fastmcp("call", mcp_target, "kubecost_get_abandoned_workloads", "--input-json", "{}")
        assert result.returncode == 0, f"fastmcp exited {result.returncode}:\n{result.stderr}"
        output = result.stdout
        # Default limit is 20 — message should reflect a bounded workload count.
        # "low-traffic" rather than "abandoned": network silence is the only evidence, and
        # scheduled work is silent between runs.
        if '"ok"' in output:
            assert re.search(r"Found \d+ low-traffic workload", output), f"Expected workload count in output:\n{output}"


_RFC3339_RANGE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T00:00:00Z,\d{4}-\d{2}-\d{2}T00:00:00Z$")


class TestIntegrationGetKubecostCostComparison:
    def test_defaults_to_week_over_week(self, mcp_target):
        """Calling with no args should compute RFC3339 week-over-week defaults and return ok or empty."""
        result = _fastmcp("call", mcp_target, "kubecost_get_cost_comparison", "--input-json", "{}")
        assert result.returncode == 0, f"fastmcp exited {result.returncode}:\n{result.stderr}"
        response = json.loads(result.stdout)
        assert response.get("status") in {"ok", "empty"}, f"Unexpected status: {response.get('status')}"
        # Defaults must be concrete RFC3339 date ranges, not a named alias
        assert _RFC3339_RANGE_RE.match(response.get("current_window", "")), (
            f"current_window should be an RFC3339 range, got: {response.get('current_window')}"
        )
        assert _RFC3339_RANGE_RE.match(response.get("baseline_window", "")), (
            f"baseline_window should be an RFC3339 range, got: {response.get('baseline_window')}"
        )
        # The two windows must be exactly 7 days each and contiguous
        cur_start, cur_end = response["current_window"].split(",")
        base_start, base_end = response["baseline_window"].split(",")
        assert base_end == cur_start, "baseline_window must end where current_window begins (contiguous weeks)"
        cur_days = (date.fromisoformat(cur_end[:10]) - date.fromisoformat(cur_start[:10])).days
        base_days = (date.fromisoformat(base_end[:10]) - date.fromisoformat(base_start[:10])).days
        assert cur_days == 7, f"current_window should span 7 days, got {cur_days}"
        assert base_days == 7, f"baseline_window should span 7 days, got {base_days}"

    def test_response_shape(self, mcp_target):
        """Response must include rows, row_count, and window echo fields."""
        result = _fastmcp("call", mcp_target, "kubecost_get_cost_comparison", "--input-json", "{}")
        assert result.returncode == 0, f"fastmcp exited {result.returncode}:\n{result.stderr}"
        response = json.loads(result.stdout)
        if response.get("status") == "empty":
            pytest.skip("No comparison data available on this cluster.")
        assert "rows" in response
        assert "row_count" in response
        assert response["row_count"] >= len(response["rows"])
        assert len(response["rows"]) <= 20
        assert response["truncated"] is (response["row_count"] > len(response["rows"]))


# ---------------------------------------------------------------------------
# Derived-field consistency
#
# Unit tests cannot catch a scaling or formula error in a field the server
# derives from an upstream API value: the fixture gets authored from the same
# wrong assumption as the code, and then agrees with it. A 100x error in
# utilization_percent shipped exactly that way.
#
# These tests instead cross-check each derived field against the other fields
# in the same live response, so the data itself is the oracle.
# ---------------------------------------------------------------------------

# utilization_percent is rounded to 6 decimals, which is lossy for near-empty
# disks (a 4 KiB disk on 80 GiB is ~0.0000048%), hence the absolute floor.
_PERCENT_TOLERANCE = {"rel": 1e-3, "abs": 1e-6}


def _rows_or_skip(response: dict[str, Any], tool: str) -> list[dict[str, Any]]:
    status = response.get("status")
    if status == "empty":
        pytest.skip(f"No {tool} data on this cluster.")
    assert status == "ok", f"Expected ok from {tool}: {response.get('message')}"
    rows = response.get("rows") or []
    if not rows:
        pytest.skip(f"{tool} returned ok with no rows.")
    return rows


@pytest.fixture(scope="module")
def local_disks(mcp_target) -> list[dict[str, Any]]:
    response = _call_tool(mcp_target, "kubecost_get_local_disk_savings", {"window": "15d", "top_n": 100})
    return _rows_or_skip(response, "kubecost_get_local_disk_savings")


class TestIntegrationGetLocalDiskSavings:
    def test_utilization_percent_matches_byte_ratio(self, local_disks):
        """utilization_percent must equal usage/capacity as a percentage.

        Kubecost already returns this field on a 0-100 scale; multiplying it by
        100 again reported disks at 1031% that were at 10.3%.
        """
        mismatched = []
        for row in local_disks:
            capacity = row.get("current_capacity_bytes") or 0
            if not capacity:
                continue
            reported = float(row.get("utilization_percent") or 0.0)
            expected = float(row.get("current_usage_bytes") or 0) / capacity * 100
            if reported != pytest.approx(expected, **_PERCENT_TOLERANCE):
                ratio = f"{reported / expected:.1f}x" if expected else "n/a"
                mismatched.append(f"{row.get('disk_name')}: reported={reported:g} expected={expected:g} ({ratio})")
        assert not mismatched, (
            "utilization_percent disagrees with current_usage_bytes/current_capacity_bytes:\n  "
            + "\n  ".join(mismatched[:10])
        )

    def test_disk_using_less_than_capacity_is_never_over_100_percent(self, local_disks):
        """Scale check that holds even if the byte fields are absent or zero.

        Deliberately independent of the arithmetic above: a disk whose usage is
        below its capacity cannot be over 100% utilized, whatever the rounding.
        """
        impossible = [
            f"{row.get('disk_name')}: {row.get('utilization_percent')}% "
            f"({row.get('current_usage_bytes')} of {row.get('current_capacity_bytes')} bytes)"
            for row in local_disks
            if (row.get("current_usage_bytes") or 0) < (row.get("current_capacity_bytes") or 0)
            and float(row.get("utilization_percent") or 0.0) > 100.0
        ]
        assert not impossible, (
            "Disks reported above 100% utilization while using less than capacity:\n  " + "\n  ".join(impossible[:10])
        )

    def test_recommended_capacity_never_exceeds_current(self, local_disks):
        """This tool only ever recommends shrinking or decommissioning a disk."""
        grown = [
            f"{row.get('disk_name')}: {row.get('current_capacity_bytes')} -> {row.get('recommended_capacity_bytes')}"
            for row in local_disks
            if (row.get("recommended_capacity_bytes") or 0) > (row.get("current_capacity_bytes") or 0)
        ]
        assert not grown, "Recommended capacity exceeds current capacity:\n  " + "\n  ".join(grown[:10])


@pytest.fixture(scope="module")
def pv_rows(mcp_target) -> list[dict[str, Any]]:
    response = _call_tool(mcp_target, "kubecost_get_pv_sizing", {"window": "15d", "top_n": 100})
    return _rows_or_skip(response, "kubecost_get_pv_sizing")


class TestIntegrationGetPvSizingRecommendations:
    def test_savings_equals_current_minus_recommended_cost(self, pv_rows):
        """savings_monthly is derived from the two cost fields and must agree with them."""
        mismatched = []
        for row in pv_rows:
            current = float(row.get("current_cost_monthly") or 0.0)
            recommended = float(row.get("recommended_cost_monthly") or 0.0)
            savings = float(row.get("savings_monthly") or 0.0)
            if savings != pytest.approx(current - recommended, rel=1e-3, abs=0.01):
                mismatched.append(
                    f"{row.get('volume_name')}: savings={savings:.4f} "
                    f"but current={current:.4f} - recommended={recommended:.4f} = {current - recommended:.4f}"
                )
        assert not mismatched, "savings_monthly disagrees with the cost fields:\n  " + "\n  ".join(mismatched[:10])

    def test_recommended_capacity_covers_observed_max_usage(self, pv_rows):
        """Shrinking a PV below its observed peak would guarantee it fills up."""
        undersized = [
            f"{row.get('volume_name')}: recommended={row.get('recommended_capacity_bytes')} "
            f"< max_usage={row.get('max_usage_bytes')}"
            for row in pv_rows
            if 0 < (row.get("recommended_capacity_bytes") or 0) < (row.get("max_usage_bytes") or 0)
        ]
        assert not undersized, "Recommended PV capacity is below observed max usage:\n  " + "\n  ".join(undersized[:10])
