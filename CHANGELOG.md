# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Package, Helm chart, and git tags currently use **0.17.1** (`v0.17.1`); 0.17.0 is the GA baseline. Later versions belong under `[Unreleased]` until they are tagged.

## [Unreleased]

### Added

- Kubecost filter expressions for workload costs and cost comparison, with a consistent `applied_filter` echo across allocation and container sizing responses
- Custom CA support via `global.updateCaTrust` in the Helm chart, mirroring the Kubecost umbrella chart's keys — an umbrella install that already sets it covers this pod with no MCP-specific value. An init container merges the certificates from a Secret (`caCertsSecret`) or ConfigMap (`caCertsConfig`) with the image's public roots and writes the result to the trust store both outbound clients verify against, so a privately signed OIDC issuer, egress proxy, or Kubecost endpoint is trusted *in addition to* the public roots. Unlike the parent chart, the init container runs as the pod's non-root UID, so `global.updateCaTrust.securityContext` is ignored and the OpenShift restricted-v2 path keeps working.
- `client.set_http_backend()` / `client.reset_http_backend()` let a host application that embeds this package as a library route every Kubecost call through its own transport, with its own base URL, credentials, and tracing.
- Optional `view_id` parameter on the 10 tools that query Kubecost (every tool except `kubecost_list_windows`), sent upstream as `viewId`, for deployments behind a view-scoped API. It is off by default: enable it with `register_kubecost_tools(mcp, enable_view_id_support=True)` when embedding, or `ENABLE_VIEW_ID_SUPPORT=true` standalone. When off, `view_id` is absent from every tool schema and never sent. When on, an omitted `view_id` sends no `viewId`, so the API applies the caller's own default view; there is no server-side default view.
- `extraEnv` in the Helm chart for settings with no dedicated chart value (for example `ENABLE_VIEW_ID_SUPPORT`). Entries are standard Kubernetes `EnvVar` objects, so `valueFrom` works, and they take precedence over the chart's ConfigMap.

### Changed

- **BREAKING: `KUBECOST_BASE_URL`, and `OIDC_ISSUER_URL` under `AUTH_MODE=oidc`, are now refused at startup if they contain `@`.** A user name and password in `KUBECOST_BASE_URL` used to be sent as `Authorization: Basic` next to `X-API-KEY`, for example to an authenticating proxy, and were written to the logs. Basic auth through the URL is no longer possible, and no setting replaces it. Remove the credentials from the URL; a Kubecost API key belongs in `KUBECOST_API_KEY`. A host that embeds this package is affected too if its environment holds a stray `KUBECOST_BASE_URL` containing `@`. The chart schema now refuses `@` in `config.kubecostApiBaseUrl`.
- Per-request URL lines from the HTTP clients are logged only at `DEBUG`. The warning for a failed Kubecost call now includes its HTTP status.
- The server logs a startup warning when `KUBECOST_BASE_URL` is plain `http` to a host other than loopback and a shared key is set or a caller key is required.
- **BREAKING (contract 11.0 → 12.0): all tool and prompt names are now prefixed `kubecost_<verb>_<noun>`.** The surface was using three patterns (`kubecost_list_windows`, `get_kubecost_*`, and bare `get_*`); everything is now consistently self-namespaced so library-embedding hosts (which receive no `Namespace` mount) can assemble a flat tool list without collisions. No response field renames — the snake_case 11.0 wire contract is unchanged.

  Full tool rename mapping:

  | Old name | New name |
  |---|---|
  | `kubecost_list_windows` | `kubecost_list_windows` *(unchanged)* |
  | `get_kubecost_workload_costs` | `kubecost_get_workload_costs` |
  | `get_kubecost_cost_comparison` | `kubecost_get_cost_comparison` |
  | `get_container_savings_recommendations` | `kubecost_get_container_sizing` |
  | `get_abandoned_workloads` | `kubecost_get_abandoned_workloads` |
  | `get_savings_overview` | `kubecost_get_savings_overview` |
  | `get_pv_sizing_recommendations` | `kubecost_get_pv_sizing` |
  | `get_local_disk_savings` | `kubecost_get_local_disk_savings` |
  | `get_cluster_rightsizing_recommendations` | `kubecost_get_cluster_rightsizing` |
  | `get_unclaimed_volumes` | `kubecost_get_unclaimed_volumes` |
  | `get_resource_quota_recommendations` | `kubecost_get_quota_sizing` |

  Full prompt rename mapping. The verb after `kubecost_` names the kind of prompt: `explore` (guided walkthrough), `guide` (methodology), `help` (parameter explainer), `review` (end-to-end workflow), or `skill` (reference guidance). Arguments are unchanged, including `window` and `aggregate` on `kubecost_explore_cost_trend`.

  | Old name | New name |
  |---|---|
  | `container_rightsizing_guide` | `kubecost_guide_container_sizing` |
  | `explore_container_savings` | `kubecost_explore_container_sizing` |
  | `rightsizing_review` | `kubecost_review_rightsizing` |
  | `container_savings_window_help` | `kubecost_help_container_sizing_window` |
  | `container_savings_filter_help` | `kubecost_help_container_sizing_filter` |
  | `explore_costs` | `kubecost_explore_costs` |
  | `explore_cost_comparison` | `kubecost_explore_cost_comparison` |
  | `top_spenders` | `kubecost_explore_top_spenders` |
  | `cost_trend` | `kubecost_explore_cost_trend` |
  | `explore_abandoned_workloads` | `kubecost_explore_abandoned_workloads` |
  | `optimization` | `kubecost_skill_optimization` |
  | `kubecost_cost_allocation` | `kubecost_skill_cost_allocation` |

  The `drill_down_tool` field in `kubecost_get_savings_overview` responses carries tool names as wire data. All seven non-`null` values changed:

  | Category key | Old `drill_down_tool` | New `drill_down_tool` |
  |---|---|---|
  | `containerRequestSizing` | `get_container_savings_recommendations` | `kubecost_get_container_sizing` |
  | `abandonedWorkloads` | `get_abandoned_workloads` | `kubecost_get_abandoned_workloads` |
  | `nodeGroupSizing` | `get_cluster_rightsizing_recommendations` | `kubecost_get_cluster_rightsizing` |
  | `persistentVolumeSizing` | `get_pv_sizing_recommendations` | `kubecost_get_pv_sizing` |
  | `underutilizedLocalDisks` | `get_local_disk_savings` | `kubecost_get_local_disk_savings` |
  | `unclaimedVolumes` | `get_unclaimed_volumes` | `kubecost_get_unclaimed_volumes` |
  | `resourceQuotaSizing` | `get_resource_quota_recommendations` | `kubecost_get_quota_sizing` |

- `KUBECOST_BASE_URL` is now optional, so this package can be embedded as a library. Installing a transport with `client.set_http_backend()` bypasses the base URL, the API-key headers and the retry loop entirely, leaving nothing for the embedding host to point it at — it no longer has to invent a placeholder URL to get past startup. Standalone runs are unchanged: `create_server()` calls the new `client.require_direct_transport_config()`, which still fails at startup, before any tool is reachable, when no backend is installed and the variable is missing or not an `http(s)` URL.
- **BREAKING (response contract 10.0 → 11.0): tool response fields are now snake_case.** Upgrading to FastMCP 4 changed the default Pydantic serialization from `by_alias=True` to `by_alias=False`, so row fields are emitted under their field names instead of the camelCase Kubecost API aliases. Rename the keys you read:
  - `get_kubecost_workload_costs` rows — `totalCost` → `total_cost`, `cpuCost` → `cpu_cost`, `cpuCostIdle` → `cpu_cost_idle`, `ramCost` → `ram_cost`, `ramCostIdle` → `ram_cost_idle`, `networkCost` → `network_cost`, `pvCost` → `pv_cost`, `gpuCost` → `gpu_cost`, `gpuCostIdle` → `gpu_cost_idle`, `loadBalancerCost` → `load_balancer_cost`, `sharedCost` → `shared_cost`, `cpuIdlePct` → `cpu_idle_pct`, `ramIdlePct` → `ram_idle_pct`, `gpuIdlePct` → `gpu_idle_pct`, `totalIdlePct` → `total_idle_pct`
  - `get_container_savings_recommendations` rows — `clusterID` → `cluster_id`, `controllerKind` → `controller_kind`, `controllerName` → `controller_name`, `containerName` → `container_name`, `monthlySavings_total` → `monthly_savings_total`, `monthlySavings_cpu` → `monthly_savings_cpu`, `monthlySavings_memory` → `monthly_savings_memory`, `Recommended_cpuInMilliCores` → `recommended_cpu_in_milli_cores`, `Recommended_memoryInMiB` → `recommended_memory_in_mib`, `current_cpuInMilliCores` → `current_cpu_in_milli_cores`, `current_memoryInMiB` → `current_memory_in_mib`, `currentEfficiency_cpu` → `current_efficiency_cpu`, `currentEfficiency_memory` → `current_efficiency_memory`, `currentEfficiency` → `current_efficiency`, `AvgUsage_cpuInMilliCores` → `avg_usage_cpu_in_milli_cores`, `AvgUsage_memoryInMiB` → `avg_usage_memory_in_mib`, `MaxUsage_cpuInMilliCores` → `max_usage_cpu_in_milli_cores`, `MaxUsage_memoryInMiB` → `max_usage_memory_in_mib`
  - `get_abandoned_workloads` rows — `clusterId` → `cluster_id`, `ingressBytesPerSecond` → `ingress_bytes_per_second`, `egressBytesPerSecond` → `egress_bytes_per_second`, `monthlySavings` → `monthly_savings`
  - `get_resource_quota_recommendations` resource changes — `used` → `current_quota` and `recommended` → `recommended_quota`. This pair also renames *semantically*: the API's `used` is the namespace's existing ResourceQuota cap, not observed pod usage.
- **BREAKING (Helm chart): `config.authMode: none` (the default) is now refused at install and upgrade when `service.type` is `NodePort` or `LoadBalancer`, or when a shared Kubecost key (`config.kubecostApiKey.value` or `config.kubecostApiKey.existingSecret`) is set without `config.requireClientApiKey: true`.** Callers that send no `X-API-KEY` header would use the shared key. `skipSanityChecks` does not turn these checks off. To keep the previous behaviour, set `config.authMode: open`. Otherwise, `oidc` requires a login, and `api_key` makes every caller send its own Kubecost key (the server only checks that one was sent; Kubecost decides whether it is valid). Under the Kubecost parent chart these values are beneath `mcp`.
- Upgraded to FastMCP 4 (`fastmcp>=4.0.9,<5.0`, from `>=3.4.7,<4.0`), which moves the server onto MCP Python SDK 2.x and the sessionless `2026-07-28` protocol with protocol-era negotiation.
- `FASTMCP_TELEMETRY_MODE` is now read by FastMCP itself as well as by this server's entrypoint. Both accept `off` and `native`, so existing values keep working, but `off` now also disables FastMCP's own native MCP spans in addition to skipping the `opentelemetry-instrument` wrapper. `propagation_only` is newly accepted by FastMCP.
- Kubecost API calls now verify TLS against the operating system trust store instead of the certifi bundle `httpx` ships with. This matches how FastMCP verifies OIDC discovery, so one CA installed into the container's trust store covers both. `SSL_CA_BUNDLE` (chart: `config.ssl.caBundle`) is unchanged and still trusts that one bundle *instead of* the public roots, for Kubecost calls only; `KUBECOST_SSL_VERIFY=false` still disables verification. Deployments relying on a CA that is in certifi but not in the image's trust store should move it to `global.updateCaTrust`.
- The local HTTP command (`fastmcp run config/fastmcp-http.json`, `just serve`) now listens on `127.0.0.1` and no longer accepts connections from other machines.
  - To restore that, add `--host 0.0.0.0` to the `fastmcp run` command (`just serve` takes no arguments), together with a login (`AUTH_MODE=oidc` or `api_key`).
  - The container image still listens on all interfaces, with FastMCP's Host/Origin guard now defaulting to `auto`. `just docker-build-run` publishes on `127.0.0.1` only and uses the strict guard (`FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=true`).
  - Without OIDC or the strict guard, only pages from loopback origins get CORS access.
  - With `auto`, a proxy on the same host that rewrites `Host` to localhost makes the server refuse the site's own public origin with 403: forward the public `Host`, or list the origin in `FASTMCP_HTTP_ALLOWED_ORIGINS`.

### Fixed

- The HTTP client shared by all callers no longer stores cookies from Kubecost or a proxy in front of it, so one caller's session cookie cannot be sent with another caller's request. This ends cookie-based session affinity in a proxy in front of Kubecost, and a proxy that expects its cookie back no longer gets it.
- The `DEBUG` settings dump masks `OIDC_ISSUER_URL` and `MCP_EXTERNAL_URL` values that contain `@`.
- The startup line naming `OTEL_EXPORTER_OTLP_ENDPOINT` no longer prints any of a password that contains `/`, `?` or `#`.
- `REQUIRE_CLIENT_API_KEY` is now enforced on a server started from Python (for example `mcp.run(transport="http")`), which previously fell back to the shared key.
- `AUTH_MODE=oidc` now works with Microsoft Entra ID. When `OIDC_ISSUER_URL` points at `login.microsoftonline.com`, `login.microsoftonline.us`, or `login.partner.microsoftonline.cn`, the server uses FastMCP's Entra-aware provider instead of the generic OIDC proxy, so sign-in no longer fails with `AADSTS9010010` (RFC 8707 `resource` parameter) or `AADSTS28003`/`AADSTS28000` (unprefixed scopes), and tokens are validated against Entra's short-form `scp` claim. No new setting is needed. `OIDC_REQUIRED_SCOPES` accepts either short (`mcp-access`) or prefixed (`api://<id>/mcp-access`) scopes, and a custom Application ID URI is kept. Startup now fails with a configuration error when no custom API scope is configured or when scopes mix Application ID URIs. See [Microsoft Entra ID](docs/auth/auth-technical.md#microsoft-entra-id) in the auth docs.
- Container image now carries a populated CA trust store. The runtime rootfs installs `ca-certificates` with rpm scriptlets disabled, so `update-ca-trust extract` never ran and its generated bundles were absent, leaving `/etc/pki/tls/cert.pem` dangling and OpenSSL with zero trusted anchors. This surfaced only after the FastMCP 4 upgrade, because FastMCP 4 verifies TLS against the system trust store (via `truststore`) where FastMCP 3 used certifi's bundled PEM — OIDC discovery against a publicly trusted issuer failed with `CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate` and the server crash-looped. Private CAs mounted into `/etc/pki/ca-trust/source/anchors` are honoured.
- OIDC startup failures now explain the failure that actually occurred. A TLS verification failure points at the trust store and private-CA mounting, and a connection failure points at DNS and pod egress, instead of both claiming the issuer returned an HTML login page.

### Removed

- The `USE_CAC_VIEWS` setting and the chart's `config.useCacViews` value. It could only inject an invisible `viewId=0` on every request, with no way to choose another view; use `ENABLE_VIEW_ID_SUPPORT` and the `view_id` parameter instead. The chart schema still accepts `config.useCacViews` and ignores it, so existing values files keep upgrading.
- The `DEFAULT_VIEW_ID` setting, shipped in the pre-GA v0.18.0–v0.18.2 tags. It pinned one view for every caller and was read at import time; an omitted `view_id` now always means the caller's own default view. A deployment that still sets it starts normally and logs a warning that it is ignored. Set `ENABLE_VIEW_ID_SUPPORT=true` to keep exposing `view_id`.

## [0.17.1] - 2026-09-17

Release plumbing only; no changes to the MCP surface or server behavior.

### Changed

- Default container image tag is now the git/ICR tag with a leading `v` (`icr.io/kubecost/mcp-kubecost:vX.Y.Z`). Helm chart `version` is still unprefixed SemVer. The unprefixed image tag is no longer published on new releases.

## [0.17.0] - 2026-09-16

General availability of the Kubecost FinOps MCP server: a read-only MCP interface over Kubecost cost allocation and optimization APIs.

### Added

- Eleven read-only MCP tools for workload costs, cost comparison, container request-sizing candidates, abandoned workloads, savings overview, PV and local-disk sizing, cluster rightsizing, unclaimed volumes, and resource-quota recommendations
- MCP prompts, skills, and resources for client workflows (including container sizing profiles and the rightsizing review)
- Helm chart for Kubernetes, with OIDC and API-key authentication
- STDIO and Streamable HTTP transports, plus `/health` and `/version` HTTP routes
- Optional OpenTelemetry extra, installed in the container image

[Unreleased]: https://github.com/kubecost/mcp-kubecost/compare/v0.17.1...HEAD
[0.17.1]: https://github.com/kubecost/mcp-kubecost/compare/v0.17.0...v0.17.1
[0.17.0]: https://github.com/kubecost/mcp-kubecost/releases/tag/v0.17.0
