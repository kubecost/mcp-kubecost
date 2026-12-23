# AGENTS.md

Development guide for AI coding agents working on this repository.

## Project Overview

FinOps MCP server that exposes read-only Kubecost cost allocation and container rightsizing data to MCP clients. Built with Python 3.12+, FastMCP 4.0+, and httpx.

Entry point: [`src/mcp_kubecost/server.py`](src/mcp_kubecost/server.py) — creates the FastMCP instance, registers tools, skills, and the `/health` and `/version` HTTP routes.

Runtime FinOps guidance for MCP clients lives in tool docstrings, [`src/mcp_kubecost/skills/`](src/mcp_kubecost/skills/), and the README tone section — not here.

## Setup and Commands

The virtual environment lives at `.venv/`. Invoke its interpreter directly — do **not** run `source .venv/bin/activate`, and do not use `uvx pytest` (it resolves in an isolated environment without the project's dependencies, so test collection fails).

```bash
just test                               # unit suite; integration tests are deselected by default
just test-integration                   # integration only — hits https://demo.kubecost.xyz via tests/mcp-demo.json
just test-all                           # everything (`pytest -m ""`), as the CI `test` job runs it
just test-integration-http-3030         # integration against a server already on :3030 (`just serve`)
just test-ci-locally --no-auto-format   # local mirror of the CI `test` job (pyrefly, vulture, consent branding, pytest -m "", repo safety)
.venv/bin/ruff format .
.venv/bin/ruff check . --fix
just pyrefly-check                      # type check
just vulture                            # dead-code scan (configured; do not pass extra paths)
just check-consent-branding             # serves the OAuth consent screen and asserts branding
just auto-format                        # CI pre-commit config; stage or stash unstaged edits first
```

Run `ruff format`, `ruff check --fix`, and `pyrefly check` after every Python edit. If the venv is stale after a dependency change, refresh it with `uv sync --extra dev` (or `just setup-dev-environment`).

`just --list` shows the full task runner surface (`just test`, `just serve`, `just inspect`, `just vulture`, `just call-json <tool> '<json>'`).

`just test-ci-locally` is a convenience wrapper around the **`test` job** in [`.github/workflows/ci.yml`](.github/workflows/ci.yml). It is not a substitute for that workflow: it optionally prompts for `just auto-format` (a separate CI workflow), defaults `KUBECOST_BASE_URL` to `https://demo.kubecost.xyz` when unset, and does not run the dedicated `integration` job. Use `just test-integration` for that job's selector. Pass `--no-auto-format` in non-interactive or already-formatted trees.

## Architecture Map

| Change | Location |
|--------|----------|
| New MCP tool, prompt, or resource | [`src/mcp_kubecost/tools/kubecost_tools.py`](src/mcp_kubecost/tools/kubecost_tools.py) |
| Response envelope, window parsing, API call wrapper, error raising | [`src/mcp_kubecost/tools/_common.py`](src/mcp_kubecost/tools/_common.py) |
| Workflow guidance prompt (skill) | New module under [`src/mcp_kubecost/skills/`](src/mcp_kubecost/skills/), register in [`skills/__init__.py`](src/mcp_kubecost/skills/__init__.py) |
| Sizing profiles, aggregation helpers | [`src/mcp_kubecost/domain/kubecost/`](src/mcp_kubecost/domain/kubecost/) |
| HTTP client / auth | [`src/mcp_kubecost/client.py`](src/mcp_kubecost/client.py) |
| HTTP custom routes (`/health`, `/version`, `/favicon.ico`) | [`server.py`](src/mcp_kubecost/server.py) |
| OAuth consent / error page look and feel | [`src/mcp_kubecost/branding.py`](src/mcp_kubecost/branding.py) |
| Size and rate limits on the OAuth routes | [`src/mcp_kubecost/oauth_limits.py`](src/mcp_kubecost/oauth_limits.py) |
| Clean-up of expired OAuth sign-in state | [`src/mcp_kubecost/oauth_state.py`](src/mcp_kubecost/oauth_state.py) |
| Env-backed settings | [`src/mcp_kubecost/config/settings.py`](src/mcp_kubecost/config/settings.py) |
| FastMCP run configs (stdio / HTTP / public demo client) | [`fastmcp.json`](fastmcp.json) (stdio), [`config/`](config/) (HTTP + public demo) |

**Pattern A for tools:** thin handler → `call_get_api()` → domain helpers → typed Pydantic response. Do not create separate `prompts/`, `resources/`, or `api/` packages unless deliberately refactoring.

Current MCP surface — **11 tools**, **12 prompts** (10 inline in `kubecost_tools.py` + 2 skills), **5 resources**:

| Tools | |
|---|---|
| `kubecost_list_windows` | `kubecost_get_workload_costs` |
| `kubecost_get_cost_comparison` | `kubecost_get_container_sizing` |
| `kubecost_get_abandoned_workloads` | `kubecost_get_savings_overview` |
| `kubecost_get_pv_sizing` | `kubecost_get_local_disk_savings` |
| `kubecost_get_cluster_rightsizing` | `kubecost_get_unclaimed_volumes` |
| `kubecost_get_quota_sizing` | |

Resources: `kubecost://schema/allocation-params`, `kubecost://schema/cost-fields`, `kubecost://schema/sizing-profiles`, `kubecost://guides/container-sizing`, `kubecost://guides/sizing-mechanics`.

`kubecost_review_rightsizing` is the tenth inline prompt: the end-to-end review workflow (candidates → undersized rows → node-group realization → evidence gaps → the four closing questions). `kubecost://guides/sizing-mechanics` is the depth layer behind the FinOps-level prose in tool responses — quality-of-service derivation, eviction order, CPU throttling, exclusive CPUs. Keep mechanism detail there and outcome language in responses.

### `tools/_common.py` — shared contract

Every tool response extends `BaseToolResponse` (`status: QueryStatus`, `message`, `recommended_action`). Reach for these before writing anything new:

- `QueryStatus` (`ok` / `empty` / `partial` / `error`) — never return an empty list with no explanation
- `resolve_window()`, `resolved_window_from_api()`, `to_api_window()`, `ResolvedWindow` — window parsing and display
- `call_get_api()` — the API wrapper all tools go through
- `raise_tool_error(ErrorCode..., ...)` — the LLM-facing failure path (wraps `errors.ToolError`); prefer it over raising bare exceptions
- `extract_list()`, `validate_response()`, `safe_path_segment()`

### `kubecost_get_cost_comparison` — window rules and row contract

- Both windows must be **explicit RFC3339 ranges** ending before today (UTC).
- **All named aliases are rejected** (`lastweek`, `lastmonth`, `7d`, `today`, etc.) — there is no alias for "the period before lastmonth", making aliases a dead end for comparisons.
- RFC3339 ranges of **different lengths are allowed**; a `warnings` entry flags the mismatch and points the caller at the normalized fields.
- Default windows are computed **for each tool call** as a rolling 7-day window: `current_window` = the 7 days ending yesterday UTC, `baseline_window` = the 7 days before that. Callers may still pass explicit windows for reproducible reports.
- Each row carries `row_status` (`new` / `removed` / `unchanged` / `changed`) — there is no `is_new` boolean. A dimension costing zero in **both** windows is `unchanged`, not `new`.
- Each row also carries per-day figures — `current_daily_cost`, `baseline_daily_cost`, `daily_change`, `normalized_pct_change` — so unequal-length periods are comparable. Rows still sort by absolute raw `change`.
- The response `notes` list explains idle handling and, when present, `__unallocated__` rows. `notes` is guidance; `warnings` is "something may be wrong".

### Idle and unallocated cost

`_fetch_allocation` sends `idle=true` + `shareIdle=true`, which distributes idle capacity proportionally across the returned rows — **no `__idle__` row is ever produced**. Do not add `splitIdle`: it only controls how a standalone idle row is broken up, so alongside `shareIdle` it is a verified no-op.

Cost with no value for a requested dimension comes back under `__unallocated__` (e.g. ~$135/week for `aggregate=cluster,controller` on the demo cluster). It is real spend, not an error.

## Response Limits Pattern

All row-returning tools follow a consistent pattern for bounding response size and filtering noise:

```
API call (broad fetch, large limit)
  → Client-side filter (remove trivial/noise rows)
  → Sort by impact (totalCost or monthlySavings descending)
  → Slice to top_n (default 20)
  → Summary metadata covers FULL filtered set (totals, row_count, truncated flag)
```

| Tool | Cap | Client-side filter | Filter default |
|------|-----|-------------------|----------------|
| `kubecost_get_workload_costs` | `top_n=20` | `min_total_cost` | $1.00 |
| `kubecost_get_cost_comparison` | `top_n=20` | (none — diff is already aggregated) | — |
| `kubecost_get_container_sizing` | `top_n=20` (per list) | `min_monthly_savings` (candidates only) | none (suggest $5.00) |
| `kubecost_get_abandoned_workloads` | `limit=20` + `offset` | (API-side threshold) | 500 bytes/s |
| `kubecost_get_pv_sizing` | `top_n=20` | `min_monthly_savings` | $1.00 |
| `kubecost_get_local_disk_savings` | `top_n=20` | `min_monthly_savings` | $1.00 |
| `kubecost_get_unclaimed_volumes` | `top_n=20` | `min_monthly_cost` | $1.00 |
| `kubecost_get_quota_sizing` | `limit=20` | (none) | — |

Design rules:
- Default to **20 rows** in every tool response — enough for an LLM to reason over without token bloat.
- Always expose a `top_n` or `limit` parameter so callers can request more when needed.
- Response metadata (`total_cost`, `row_count`, `truncated`) must describe the full filtered population, not just the sliced rows.
- `kubecost_get_abandoned_workloads` additionally returns `returned_count` / `returned_monthly_savings` for the page and `total_count` / `total_monthly_savings` for the population, plus `next_offset` when `truncated=True`. The Kubecost endpoint has working `limit`/`offset` but no totals in the payload, so the tool pages internally then slices.
- When the Kubecost API has no server-side filter for a field (e.g. `totalCost`), apply the filter client-side after fetch.
- Set `truncated=True` when rows are sliced so the caller knows more data exists.
- Note that `kubecost_get_container_sizing` takes `min_monthly_savings=None` as the default (no filter). Pass `5.0` to cut noise. Profiles do not change this filter.

### `kubecost_get_container_sizing` — two lists, not one

The response splits the population **before** filtering, via `is_undersized(row)` in `sizing_guidance.py` (true when `monthlySavings_cpu < 0` **or** `monthlySavings_memory < 0`):

- `rows` — reduction candidates, ranked by `sort_by`, trimmed by `min_monthly_savings`, capped at `top_n`.
- `undersized_rows` — workloads reserving *less* than observed usage justifies, ranked worst-shortfall-first by `shortfall(row)`, capped at `top_n`. **`min_monthly_savings` must never touch this list.**

`shortfall(row)` sums only the **negative** per-resource savings, and `is_undersized(row)` is defined as `shortfall(row) < 0` so the two cannot drift. Do not rank this list by `monthlySavings_total`: that figure nets CPU against memory, so a container saving $30 on CPU while short $20 on memory has a positive total and sorts *behind* one short only $2 on each — inverting worst-first order. A test pins the case. The same ordering is applied where `build_result_interpretation` names the worst offenders, so the prose and the structured list agree. An under-provisioned workload is a reliability finding; a savings threshold is not allowed to be the reason it went unreported. A test enforces this, including the case where the threshold empties `rows` entirely — the response must still be `ok` with the undersized rows present, not `empty`.

`total_monthly_savings` and `container_count` describe the reduction candidates only. `undersized_count` covers the full API population.

`sort_by` (`SortBy` in `sizing_guidance.py`) is `monthly_savings` (default), `pct_change_cpu`, or `pct_change_memory`. The percent-change options exist because dollar ranking buries small workloads that are drastically oversized beneath large workloads that are barely oversized — both legs of materiality, not just the absolute one. `pct_change_*` is signed (negative = the request shrinks) and `None` when there is no current request, which sorts last.

### Request opportunity is not invoice savings

Reducing requests frees reserved capacity; the bill moves only once pods repack and a node is removed. Kubecost's savings figures are **request opportunity**. Keep this distinction in the prose:

- Container and quota sizing measure the opportunity. `kubecost_get_cluster_rightsizing` is the realization step.
- `kubecost_get_savings_overview`'s `total_savings_per_month` is an arithmetic sum of overlapping categories — `containerRequestSizing` and `nodeGroupSizing` are largely the same dollars at two stages, as are `persistentVolumeSizing` and `unclaimedVolumes`. The description, message, and `recommended_action` all say so. Do not "fix" this by presenting the sum as a target.

### No safety claims

A usage percentile cannot establish that a value is safe for the application — low observed CPU may be the symptom of throttling rather than spare headroom. Response prose offers **candidates**, never verdicts. `tests/test_sizing_guidance.py` guards against "safe to downsize" / "safe to pursue" phrasing returning. The `interpretation` block closes with a "Before applying:" section naming what the data cannot see (throttling, OOM history, quality-of-service class, workload revision) and the concrete check for each; per the project's chosen posture we **name the check** rather than either staying silent or assuming the client has a Prometheus/Kubernetes MCP server available.

## Container Sizing Profiles

`SIZING_PROFILES` in [`sizing_guidance.py`](src/mcp_kubecost/domain/kubecost/sizing_guidance.py) is the single source of truth for the `profile` parameter on `kubecost_get_container_sizing`:

| Profile | Window | Quantiles | Target utilization (CPU / RAM) |
|--------|--------|-----------|--------------------|
| `high-availability` | 30d | P95 CPU / P99 RAM | 0.50 / 0.50 |
| `production` (default) | 15d | P80 CPU / P95 RAM | 0.65 / 0.65 |
| `development` | 15d | P80 CPU / P95 RAM | 0.80 / **0.65** |

Rules to preserve when touching this:

- Kubecost computes `recommended = usage / targetUtilization`, so a **lower** target means a **larger** request and more headroom.
- The **CPU** ladder is strict: `high-availability < production < development`. Each profile must actually deliver the trade its name implies.
- The **RAM** ladder is only non-decreasing. `development` deliberately holds RAM at the production target, so it trades CPU headroom for savings and nothing else. Do not "complete" the ladder by raising its RAM target.
- No profile may set `target_ram_utilization` above `target_cpu_utilization`. CPU is compressible — an under-provisioned CPU request means the workload runs slower under contention and recovers on its own. Memory is not: a memory request below normal usage moves the pod up the node-pressure eviction order and worsens its standing with the kernel's out-of-memory killer. Note the failure is **eviction risk, not a deterministic OOM kill** — a memory *request* creates no ceiling; the *limit* does, and Kubecost does not recommend limits.
- At least one profile must set `target_ram_utilization` **strictly below** `target_cpu_utilization`. The rule above passes vacuously when every profile sets them equal, which is exactly how "memory is not compressible" stayed documented but unimplemented for several releases. Both rules are enforced by tests and by `scripts/show_sizing_profiles.py`.
- Every profile pins every key in `DEFAULT_SIZING_PARAMS` (also enforced by a test) so each dict is readable without cross-referencing the defaults. `production` must stay identical to `DEFAULT_SIZING_PARAMS`.
- `PROFILE_DESCRIPTIONS` and the `kubecost_explore_container_sizing` prompt menu are **generated** from `SIZING_PROFILES`. Change values there only — never restate quantiles or targets in prose.
- Profiles never apply a savings filter; `min_monthly_savings` stays `None` in all three.
- These are the **same three names** `kubecost_get_cluster_rightsizing` and `kubecost_get_quota_sizing` take on their `profile` parameter — one sizing vocabulary across the server, checked by an invariant. Kubecost owns that spelling (the node-group and quota tools send `profile` to the API verbatim), so if the two ever diverge, our side moves back, not theirs. The mechanisms still differ: here a profile expands into individually overridable sizing knobs; there it is an opaque pass-through enum.

Before and after changing a profile, run [`scripts/show_sizing_profiles.py`](scripts/show_sizing_profiles.py). It renders the parameters, the request multiplier each target implies (`0.50` → `2.00x` usage), a worked example, and the exact Kubecost query params — then checks every rule above. `--check` exits non-zero on a violation; `--json` for scripting.

```bash
uv run scripts/show_sizing_profiles.py          # full report
uv run scripts/show_sizing_profiles.py --check  # invariants only, exit 1 on failure
```

## Tool Response Shape

FastMCP serializes each returned Pydantic model **twice** — once as a JSON `TextContent` block and once as `structuredContent`. This is deliberate: the MCP specification (2025-11-25) says a tool returning structured content SHOULD also return the serialized JSON in a text block, for clients that do not read `structuredContent`. Do not "optimize" it away with `ToolResult` or middleware. To shrink a response, shrink the payload — fewer fields, lower `top_n`.

`_VERSION` in `kubecost_tools.py` is a single module constant applied to **every** tool's `version=`, so bumping it relabels all 11. Bump on a breaking response-shape change and update the "Contract version" line in the module docstring to match. Currently **12.0**.

### Rows serialize by field name, not by alias

Four row models — `AllocationRow`, `ContainerSavingsRow`, `QuotaResourceChange`, `AbandonedWorkloadRow` — carry camelCase `Field(alias=...)` values. Those are **input** aliases: they match the raw Kubecost API keys the rows are validated from, and they must stay. They are *not* the names clients see.

FastMCP 3 defaulted Pydantic serialization to `by_alias=True`, so the aliases doubled as the wire format. FastMCP 4 defaults to `by_alias=False` (`fastmcp/tools/function_parsing.py`), which made every response field snake_case — the breaking change behind contract **11.0**. 12.0 renamed all tool and prompt names to `kubecost_<verb>_<noun>`; no field names changed. We accepted the new default rather than pinning `serialize_by_alias=True`, so:

- **Do not add `serialize_by_alias=True`** to these models to "restore" camelCase. That would silently revert the 11.0 contract.
- Response prose, tool docstrings, and `Field(description=...)` text name the **snake_case** field. Raw-API-key references in the domain layer (`sizing_guidance.py`'s `monthlySavings_cpu`, the flatteners' `Recommended_cpuInMilliCores`, every `tests/conftest.py` fixture) stay camelCase — the two roles are unrelated and only one changed.
- `TestWireContractFieldNames` in `tests/test_tool_handlers.py` pins the emitted key set for all four models and asserts no camelCase key survives. If it fails after a dependency bump, the framework default moved again — fix the framework pin, not the field names.
- `QuotaResourceChange` renames *semantically* as well: the API's `used` / `recommended` are exposed as `current_quota` / `recommended_quota`, because `used` is the existing quota cap, never observed pod usage.

## Code Conventions

- Python 3.12+, `from __future__ import annotations`
- Ruff (line-length 120, rules E/F/I/UP/B) — `ruff check --fix` handles import sorting (rule I)
- Pyrefly (`preset = "basic"`) must stay at 0 errors
- Import order: stdlib → third-party → `mcp_kubecost.*`
- Structured errors via `raise_tool_error()` in [`tools/_common.py`](src/mcp_kubecost/tools/_common.py), backed by `ToolError` / `ErrorCode` in [`errors.py`](src/mcp_kubecost/errors.py)
- Keep tool handlers thin; push parsing and aggregation into the domain layer
- Minimize scope — focused diffs, no drive-by refactors
- Prefer up-to-date dependencies (libraries and GitHub Actions alike) to avoid known CVEs

## Environment Variables

All configuration flows through `get_settings()` in [`config/settings.py`](src/mcp_kubecost/config/settings.py) — `client.py` reads no environment variables directly. [`.env.example`](.env.example) is the complete, accurate template; copy it to `.env`.

`KUBECOST_BASE_URL` is the only universally required variable. OIDC additionally requires `OIDC_ISSUER_URL`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, and `MCP_EXTERNAL_URL` (the public origin of this server, e.g. `https://kubecost.example.com`, with no path). The MCP endpoint (`/mcp`), the OAuth authorization-server prefix (`/oauth/mcp`), and the OAuth callback (`/oauth/mcp/callback`) are fixed and not configurable. The rest have defaults: `KUBECOST_API_BASE_PATH`, `KUBECOST_API_KEY`, `REQUIRE_CLIENT_API_KEY`, `KUBECOST_SSL_VERIFY`, `SSL_CA_BUNDLE`, `REQUEST_TIMEOUT_SECONDS`, `REQUEST_RETRY_COUNT`, `DEFAULT_WINDOW`, `ENABLE_VIEW_ID_SUPPORT`, `FASTMCP_LOG_LEVEL`, `FASTMCP_ENABLE_RICH_LOGGING` (forced off in HTTP mode), `FASTMCP_TELEMETRY_MODE`, `OTEL_*`, and `OIDC_STORAGE_PATH` (`/var/lib/mcp-kubecost/oauth`). Opaque OIDC access tokens are detected from the token response — there is no `OIDC_VERIFY_ID_TOKEN` setting. `MCP_SERVER_NAME` is read in `server.py` and is not in `.env.example`.

Outside `get_settings()`, [`otel_entrypoint.py`](src/mcp_kubecost/otel_entrypoint.py) reads `FASTMCP_TELEMETRY_MODE`, because it shapes the `fastmcp run` argv before the server process exists, and defaults FastMCP's `FASTMCP_HTTP_HOST_ORIGIN_PROTECTION` to `auto` when unset. The entrypoint always launches `fastmcp run` with `--host 0.0.0.0` (the config file binds `127.0.0.1` for local use) and `--path /mcp` — the MCP endpoint route is fixed, not configurable via environment. The entrypoint calls `load_dotenv()` itself so `.env` still works. Running `fastmcp run config/fastmcp-http.json` directly bypasses the entrypoint and defaults to FastMCP's own `/mcp` path anyway.

Add new settings to `Settings` and `.env.example` together; do not read `os.getenv` from a tool or client module.

### TLS trust — two clients, one trust store

There are two independent outbound TLS paths, and both now anchor on the **operating system** trust store:

| Path | Client | Resolution |
|---|---|---|
| Kubecost API | `httpx` in [`client.py`](src/mcp_kubecost/client.py) | `SSL_CA_BUNDLE` path > `KUBECOST_SSL_VERIFY=false` > `_resolve_verify(True)` → `truststore.SSLContext` |
| OIDC discovery | `httpx2` inside FastMCP 4 | `SSL_CERT_FILE` > `SSL_CERT_DIR` > `truststore.SSLContext` |

`_resolve_verify()` exists so that `verify=True` means the OS store rather than httpx's bundled **certifi** PEM, which is what FastMCP's `httpx2` already does. One private CA installed into the container's trust store therefore covers both. `truststore` is a direct dependency for this reason, not just a transitive one — do not drop it back to transitive, and do not "simplify" `_resolve_verify()` back to passing `settings.ssl_verify` through.

`SSL_CA_BUNDLE` stays a narrow override that trusts one bundle *instead of* the public roots, and reaches Kubecost calls only. In the chart that is `config.ssl.caBundle`; `global.updateCaTrust` is the additive, both-paths mechanism, whose keys mirror the Kubecost parent chart. Its init container runs `trust extract` as the pod's non-root UID and writes the merged bundle into an emptyDir over `/etc/pki/ca-trust/extracted/pem`. The parent's `update-ca-trust extract` needs root (p11-kit chmods `extracted/pem/directory-hash` to 0555 mid-run, then fails to symlink into it), which is why `global.updateCaTrust.securityContext` is deliberately ignored here — honouring its `runAsUser: 0` default would contradict `podSecurityContext.runAsNonRoot` and the OpenShift restricted-v2 SCC. Note the parent ships a **non-empty** `caCertsSecret` default, so rendering gates on `enabled` alone.

## Kubecost Authentication

OPTIONAL
The key is sent to Kubecost as an **`X-API-KEY` request header**. There is no Basic auth — it was tried, does not work against Kubecost, and was removed. Do not reintroduce an `auth=` tuple in `client.py`.

[`auth.py`](src/mcp_kubecost/auth.py) resolves the key per request, header first:

1. An `X-API-KEY` header on the incoming MCP request (HTTP transport only)
2. `KUBECOST_API_KEY` from the environment
3. Neither — the request goes out unauthenticated, which is a supported default

The per-request read uses FastMCP's `get_http_headers()`, which returns `{}` when there is no active HTTP request. That is why this works unchanged on STDIO and why no tool handler needs a `Context` — resolution lives at the client boundary, not in the tool layer. Do not thread a key parameter through `call_get_api()` or the `_fetch_*` helpers.

`REQUIRE_CLIENT_API_KEY=true` rejects HTTP requests with no header, raising `MissingClientApiKeyError` → `ErrorCode.AUTHENTICATION_FAILED`. The check sits *between* steps 1 and 2, so a configured `KUBECOST_API_KEY` does not satisfy it. It is skipped entirely on STDIO, where a client cannot send headers.

### None of this applies to an embedding host

A host that consumes this package as a **library** and installs its own transport with
`client.set_http_backend()` uses neither the `X-API-KEY` header nor `KUBECOST_API_KEY`.
A backend owns the entire transport, so everything `client.py` would otherwise supply is
bypassed — base URL, auth headers, retry loop, shared `httpx` client, and the POST
authentication guard. `auth.py` is never reached.

Cloudability (CAC) is that case today: it reaches Kubecost through its own API proxy and
authenticates with an OpenToken, and **will never send `X-API-KEY`**. Do not "fix" a report
of a missing API key there by threading a key through the tool layer; there is no key.

Settings still apply to an embedding host, and one of them is read at **import time**.
`DEFAULT_WINDOW` becomes a default argument value in the tool signatures, so `tools/_common.py`
resolves it via `get_settings()` when it is first imported. A host must set it in the
environment *before* importing `mcp_kubecost.tools`; setting it afterwards changes nothing,
because `get_settings()` is cached.

This has one consequence for maintainers of this file's error mapping.
`KubecostClientError.to_tool_error()` writes its **401, 403 and 404** remediation for a
standalone install — verify `X-API-KEY`, set `KUBECOST_API_KEY`, read
[docs/auth](docs/auth/README.md), and `redacted_url`'s `https://YOUR_KUBECOST_URL...`
placeholder. Correct standalone; actively misleading when embedded, where an expired host
credential lands on the 401 branch and the advice cannot fix anything. An embedding host is
therefore expected to subclass `KubecostClientError` and override those three statuses;
Cloudability does exactly that. Keep 402, 429 and 5xx generic to Kubecost — they describe
the product and the upstream's health rather than any host's configuration, so hosts
inherit them unchanged. If you add a new status branch, decide which of those two groups it
belongs to and say so in a comment.

### View IDs

`register_kubecost_tools(mcp, enable_view_id_support=...)` is the only view switch. Pass `True`
from a host behind a view-scoped API (Cloudability's proxy). The standalone `server.py` passes
`ENABLE_VIEW_ID_SUPPORT`; nothing else reads the environment for views.

- **On:** the ten tools in `VIEW_SCOPED_TOOLS` take an optional `view_id`, default `None`.
  Omitted means no `viewId` is sent, so the API applies the caller's own default view. There is
  no server-side default view — `DEFAULT_VIEW_ID` was removed because one pinned view for every
  caller diverges from how the API scopes each user. Keep the description free of any specific
  view: a host (Cloudability) forbids steering the model toward view `0`, and tests in both
  repos check the text.
- **Off (default):** a `ToolTransform` keyed on `VIEW_SCOPED_TOOLS` hides `view_id`. It is gone
  from the schema, and a call that passes it is rejected, so `viewId` is never sent. The
  transform is keyed by name so it never touches a host's own tools. A test pins
  `VIEW_SCOPED_TOOLS` to the signatures; add new view-scoped tools there.

## OAuth Page Branding

FastMCP renders the browser-facing OAuth pages (consent, OAuth errors, unregistered client) and styles them with **its own** logo and palette. [`branding.py`](src/mcp_kubecost/branding.py) makes them read as Kubecost, using two seams:

1. `server.py` passes `icons=server_icons()` and `website_url=` to `FastMCP()`. FastMCP reads both off the server instance when rendering, which sets the page logo and hyperlinks the server name. This is supported API — no patching.
2. `install_oauth_page_branding()`, called from `create_oidc_provider()`, rebinds FastMCP's three page builders to wrappers that append a Kubecost stylesheet plus an inline `<link rel="icon">` to the returned HTML, and rewrite the handful of strings that name FastMCP to the reader.

There is no theming hook in FastMCP 4.0.9 — `fastmcp.utilities.ui` composes its palette into a `<style>` block at render time, and `require_authorization_consent="external"` means "host consent yourself", not "restyle it". Rebinding the builders is the only option short of reimplementing FastMCP's CSRF and cookie handling, so keep the overlay **purely presentational**: never touch the consent form, its CSRF token, or the transaction fields.

Rules to preserve:

- The palette and font stack come from the **Kubecost UI's own design tokens** (`demo.kubecost.xyz` stylesheet). Change the constants in `branding.py`, not individual CSS rules.
- The pages must fetch nothing external — otherwise they need new reverse-proxy rules (see [docs/auth/auth-technical.md](docs/auth/auth-technical.md)) and break in air-gapped clusters.
- Do not set `consent_csp_policy`. `style-src 'unsafe-inline'` and `img-src data:` are already in FastMCP's default consent CSP, so the overlay needs no CSP relaxation. Adding a webfont would, which is why Space Grotesk is declared but never fetched.
- Copy substitutions in `_COPY_SUBSTITUTIONS` must each be a **single-line** substring of FastMCP's template; nothing may span a line break, or reindentation upstream silently breaks it.
- Branding is installed only under `AUTH_MODE=oidc`; the other modes serve no browser pages. `install_oauth_page_branding()` is idempotent and warns rather than raises when a builder has been renamed — un-branded pages are cosmetic, not a startup failure.
- `tests/test_branding.py` is the FastMCP-upgrade tripwire. If it fails after a dependency bump, re-check the builder names and markup in `fastmcp/server/auth/oauth_proxy/ui.py` before relaxing an assertion.

### Icons: two audiences, two mechanisms

`server_icons()` feeds both, and they are unrelated transports for the same mark. Do not conflate them:

| Audience | Mechanism | Notes |
|---|---|---|
| **MCP clients** | `serverInfo.icons` (`FastMCP(icons=...)`) | The *only* icon mechanism MCP has. Advertised on **every** transport, STDIO included. Verify with the Kiro power. |
| **Browsers** | inline `<link rel="icon">` + `GET /favicon.ico` | Browser convention, invisible to MCP clients. |

- `sizes=["any"]` is the spec's spelling for a scalable format — not a pixel size. `theme` (`"light"` / `"dark"`) rides on `Icon`'s `extra="allow"`; it is not a declared field in the installed SDK, so a test pins that it survives serialization.
- **Keep the light variant at `icons[0]`.** FastMCP renders `icons[0]` on its OAuth pages, which are light-background, and mint `#63e892` washes out there. `ACCENT` (`#31c46c`) is the light-background variant; `ACCENT_BRIGHT` is for dark client chrome.
- **`_svg_data_uri()` must percent-encode quotes.** The SVG uses `"` for its own attributes; leaving those raw terminates the enclosing `href`/`src` attribute and leaks the rest of the URI onto the page as visible text. FastMCP escapes its own `<img src>`, so this only bit the `<link rel="icon">` we add. A test asserts no raw quote survives.
- Declaring the icon inline **suppresses** the `/favicon.ico` request rather than serving it, which is what makes it work on a shared Kubecost hostname where root `/favicon.ico` belongs to the Kubecost frontend. The route exists for what the overlay cannot reach: FastMCP's bare HTML fragments (no `<head>` to inject into), plus browsers pointed at `/mcp` or any 404.

### Verifying the consent screen

`tests/test_branding.py` covers the HTML **builders**. To check the page as actually **served**, run:

```bash
just check-consent-branding                          # 16 checks, human-readable report
just check-consent-branding --check                  # quiet, exit 1 on any failure
just check-consent-branding --save /tmp/consent.html # dump the served HTML to eyeball
```

[`scripts/check_consent_branding.py`](scripts/check_consent_branding.py) starts a stub OIDC discovery endpoint, boots the real server with `AUTH_MODE=oidc`, performs DCR, walks `/authorize` to the consent page, and asserts the palette, font, logo, and copy applied **and** that the flow still works — approve redirects upstream, deny returns `access_denied`, a forged CSRF token is rejected. The stub IdP serves only discovery metadata and an empty JWKS; consent never exchanges a token, so no signing keys are needed.

The script separates the two seams by design. Disable `install_oauth_page_branding()` and the palette/copy checks fail while the logo and website-link checks still pass, because those come from `FastMCP(icons=..., website_url=...)` instead. A failure therefore tells you *which* seam broke.

**This is the only local path that reaches the consent screen.** Nothing else renders it:

| Path | Reaches consent screen? | Why |
|------|------------------------|-----|
| `just check-consent-branding` | **yes** | HTTP + `AUTH_MODE=oidc` + a stub IdP |
| `.venv/bin/pytest` | no — builders only | calls `create_consent_html()` directly, no server |
| STDIO (`.venv/bin/mcp-kubecost`) | no | serves no HTTP routes at all |
| `just serve` / `config/fastmcp-http.json` | no | HTTP, but `AUTH_MODE` is unset so `auth=None` |
| `mcp-kubecost` Kiro power | no | STDIO, and sets no `AUTH_MODE` |

One caveat if you test favicon behaviour by hand: over plain **http** the consent CSP's `img-src https: data:` blocks the browser's implicit `/favicon.ico` fetch, so a local http server shows no request either way and the check looks like a false pass. Reproduce over **https**, where `img-src https:` matches the page's own origin. Chrome's `--screenshot` mode also skips favicon fetching entirely; use `--dump-dom`.

Do not try to verify consent branding through the Kiro power or `just inspect` — see [Kiro power](#kiro-power-local-mcp-client-check) for what those *can* check.

## Transport / Local Verification

- **STDIO:** `.venv/bin/mcp-kubecost`, `.venv/bin/python -m mcp_kubecost.server`, or `uv run fastmcp run fastmcp.json`
- **HTTP:** `uv run fastmcp run config/fastmcp-http.json` (port 3030, `127.0.0.1` only)
- **Docker:** `CMD` is `/app/.venv/bin/mcp-kubecost-http` ([`otel_entrypoint.py`](src/mcp_kubecost/otel_entrypoint.py)), which wraps the server with `opentelemetry-instrument` unless `FASTMCP_TELEMETRY_MODE=off`

OpenTelemetry lives in an optional `otel` extra; the Dockerfile installs it with `--extra otel`, plain `uv sync --extra dev` does not. Nothing under `src/` imports `opentelemetry` — `otel_entrypoint.py` only names the binary in an `execvp` argv, and falls back to starting untraced if it is missing. `FASTMCP_TELEMETRY_MODE` is **shared** as of FastMCP 4: it is this server's switch for wrapping the process with `opentelemetry-instrument`, and FastMCP 4 also reads it itself (`fastmcp/settings.py:155`, `Literal["native", "propagation_only", "off"]`) to gate its own native MCP spans. Our two values are both valid there, so nothing breaks — but the Dockerfile's `off` now disables FastMCP's native spans as well as the wrapper. The `0.Yb*` instrumentation versions are OpenTelemetry's permanent prerelease track for instrumentation, not a maturity signal; see [docs/development/README.md](docs/development/README.md#telemetry) before "upgrading" away from them.

There is no `run_http()` helper — use the FastMCP config files above.

Call a live tool against the public demo:

```bash
just call-json kubecost_get_cost_comparison '{"aggregate": "namespace"}'
```

### Kiro power (local MCP client check)

A Kiro power may be installed at `.kiro/powers/mcp-kubecost/`, wrapping this repo as an MCP server for the IDE. **`.kiro/` is gitignored** — the power is a developer's local config, not part of the repo, so never treat its presence or its `mcp.json` contents as guaranteed. It runs the STDIO entry point (`uv run --project . mcp-kubecost`) and typically points `KUBECOST_BASE_URL` at a local instance, which will fail without a port-forward; repoint it at `https://demo.kubecost.xyz` to exercise it.

The power is a genuine end-to-end client check and the only path that shows what a **real MCP client** sees. Use it to confirm:

- the server starts under a real client handshake and `tools/list` returns **11 tools**, **12 prompts**, **5 resources**
- tool calls round-trip and return `status: ok`
- `serverInfo` advertises what `FastMCP()` was given — two themed Kubecost SVG `data:` URIs in `icons`, and `websiteUrl` of `https://www.kubecost.com`

That last one matters: `icons=` and `website_url=` were added for the consent screen, but they are also sent to every MCP client, so the power is the only way to verify the icon actually reaches clients. Client-side rendering is still uneven — Claude Code has an open issue to read `serverInfo.icons` — so a client showing no icon is not necessarily a bug here.

The power **cannot** test anything HTTP-only — consent screen, OAuth error pages, `/health`, `/version`, `/favicon.ico`, `X-API-KEY` header resolution, or `REQUIRE_CLIENT_API_KEY`. STDIO serves no HTTP routes, and `get_http_headers()` returns `{}` there by design. Reach for `just check-consent-branding` or `config/fastmcp-http.json` instead.

A newly added power is not visible to an in-flight agent session — the client wires powers up at session start, so start a new session before expecting to call it.

## Boundaries

- Never commit `.env`, tokens, or secrets
- Do not reintroduce removed tools (`kubecost_get_cluster_cost_by_workload`, `kubecost_get_infra_costs`, `list_container_clusters`, `kubecost_get_request_sizing`)
- Only create git commits when explicitly asked
- **`just readme-tools` is destructive.** `scripts/generate_tools_readme.py` rewrites *everything* in README.md between `## Tools` and `### Container sizing profiles`, not just the tables — it will delete hand-written sections in that range. Review its diff before keeping it, or edit the tables by hand.

## Related Docs

- [docs/development/README.md](docs/development/README.md) — human setup, run, Docker/Kubernetes workflow
- [README.md](README.md) — overview and client configuration
- [CHANGELOG.md](CHANGELOG.md) — user-facing changes (Keep a Changelog)
- [docs/auth/README.md](docs/auth/README.md) — MCP OIDC, Kubecost API keys, and pod hardening
- [docs/development/pre-commit-checks.md](docs/development/pre-commit-checks.md) — hook tiers and CI auto-fix workflow
- [docs/development/release.md](docs/development/release.md) — releasing, `vX.Y` labels, and backporting to `release/X.Y`

## Changelog

The file is [`CHANGELOG.md`](CHANGELOG.md) at the repository root (Keep a Changelog).

- Every commit that changes user-facing behavior MUST add an entry under `## [Unreleased]`, in Added / Changed / Fixed / Removed.
- Use Conventional Commits (`feat:`, `fix:`, `refactor:`) so entries can be generated from commit messages.
- Skip for: ci-only changes, docs-only changes, test-only changes, formatting/lint fixes.
- At release, move `[Unreleased]` into a new `## [X.Y.Z] - YYYY-MM-DD` section and retarget the compare links at the bottom of the file.
