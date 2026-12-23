# MCP Kubecost Development Guide<!-- omit in toc -->

- [AI Coding Agents](#ai-coding-agents)
- [Setup](#setup)
- [Configuration](#configuration)
- [Run](#run)
- [Readme Generation](#readme-generation)
- [Testing and Quality](#testing-and-quality)
- [Docker / Kubernetes](#docker--kubernetes)
- [Telemetry](#telemetry)
  - [On the "beta" version numbers](#on-the-beta-version-numbers)
- [Security](#security)

## AI Coding Agents

See [`AGENTS.md`](../../AGENTS.md) for the project structure and architecture map, response-limit patterns, tool authoring rules, the shared `tools/_common.py` contract, and known gaps. It is the single source of truth for where code lives — this guide covers how to set up, run, and ship.

## Setup

```bash
uv venv .venv && uv sync --extra dev
```

Invoke the venv's interpreter directly (`.venv/bin/python`, `.venv/bin/pytest`); there is no need to activate it.

Tracing lives in a separate `otel` extra — add `--extra otel` (or use `just setup-dev-environment`, which installs all extras) if you are working on telemetry. See [the Telemetry section](#telemetry).

## Configuration

Copy [`.env.example`](../../.env.example) to `.env` and set any variable needed to change defaults. `KUBECOST_BASE_URL` is the only required one. Auth and TLS variables are documented in [`README.md`](../auth/README.md); full environment variable reference and technical detail: [`auth-technical.md`](../auth/auth-technical.md).

## Run

**STDIO** (local/desktop):

```bash
uv run mcp-kubecost
# or
uv run python -m mcp_kubecost.server
# or
uv run fastmcp run fastmcp.json
```

**HTTP** (service deployment, port 3030):

```bash
uv run fastmcp run config/fastmcp-http.json   # or: just serve
```

Both HTTP commands listen on `127.0.0.1` only. To accept other machines on purpose, add `--host 0.0.0.0` to the `fastmcp run` command together with a login (`AUTH_MODE=oidc` or `api_key`).

Install or upgrade the application with the Helm chart:

```bash
helm upgrade --install mcp-kubecost ./charts/mcp-kubecost \
  --namespace mcp-kubecost --create-namespace
```

## Readme Generation

This project uses the vscode extension `Markdown All in One` for formatting and generating the table of contents and in the README.md files.

In addition, there is a script that can be run to regenerate the README tools and prompts tables from the live MCP server.

```bash
just readme-tools
```

> [!WARNING]
> This rewrites **everything** in README.md between `## Tools` and `### Container sizing profiles`, not just the tables. Any hand-written section in that range is deleted. Review the diff before keeping it.

## Testing and Quality

```bash
just test                              # unit suite (integration tests deselected by default)
just test-integration                  # integration only — hits https://demo.kubecost.xyz
just test-all                          # everything (`pytest -m ""`), as the CI `test` job runs it
just test-ci-locally --no-auto-format  # local mirror of the CI `test` job
.venv/bin/ruff format .                # format
.venv/bin/ruff check . --fix           # lint
just pyrefly-check                     # type check
just vulture                           # blocking dead-code scan
just check-consent-branding --check    # served OAuth consent screen (also in the CI `test` job)
just auto-format                       # CI pre-commit config; stage or stash unstaged edits first
```

Run `ruff format`, `ruff check --fix`, and `pyrefly check` after every Python edit. `just auto-format` and `just test-ci-locally` must be run from the repository root. `pre-commit` is in the `dev` extra — use `uv run pre-commit` (or the just recipes), not `uvx pre-commit`, so the version matches `uv.lock`.

**Pyrefly** is the project's type checker, configured under `[tool.pyrefly]` in `pyproject.toml` and enforced in CI at the `basic` preset (0 errors). The `[tool.basedpyright]` block is retained only for IDEs without Pyrefly language-server support; it is not an enforced gate, and Pyrefly wins if the two disagree.

CI runs on Python 3.12 ([`ci.yml`](../../.github/workflows/ci.yml)), matching `requires-python`. The `test` job runs pyrefly, vulture, consent-screen branding, `pytest -m ""` with coverage, and repo safety checks. The `integration` job hits the public demo via `tests/mcp-demo.json`. See [`pre-commit-checks.md`](pre-commit-checks.md) for local vs CI hook tiers. Formatting is a separate workflow ([`auto-fix-formatting.yml`](../../.github/workflows/auto-fix-formatting.yml)), not part of `ci.yml`.

Releases, version labels and patch backports to older lines: see [`release.md`](release.md).

## Docker / Kubernetes

```bash
just docker-build-run       # build the image locally and run it on 127.0.0.1:3030
just docker-build-push      # bump the patch version, build multi-arch, push to ECR,
                            # and update the Helm chart image tag
```

The Docker image's `CMD` is `/app/.venv/bin/mcp-kubecost-http` ([`otel_entrypoint.py`](../../src/mcp_kubecost/otel_entrypoint.py)), which wraps the server with `opentelemetry-instrument` unless `FASTMCP_TELEMETRY_MODE=off`, and listens on `0.0.0.0:3030` inside the container. `just docker-build-run` publishes that port on `127.0.0.1` only and runs the container with the strict Host/Origin guard (`FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=true`).

## Telemetry

OpenTelemetry is an optional extra (`uv sync --extra otel`). The Docker image installs it explicitly, so deployed behaviour is unchanged; plain installs skip ~13 packages. Runtime export is still gated by `FASTMCP_TELEMETRY_MODE` — see [`README.md`](../../README.md#telemetry-experimental) for the variables.

`otel_entrypoint.py` degrades rather than failing: with telemetry enabled but the extra missing, it warns on stderr and starts the server untraced.

### On the "beta" version numbers

`opentelemetry-distro` and the instrumentation packages are versioned `0.66b2` (as locked) and classified beta. That is a versioning policy, not a maturity signal, and there is no non-beta alternative:

- OpenTelemetry Python runs two permanent tracks. Its `RELEASING.md`: _"The version number for unstable components in the `main` branch is always `0.Yb0`."_ Every instrumentation package sits on that track.
- Stable `opentelemetry-sdk` (1.45.2 as locked) itself hard-pins an exact 0.x beta of `opentelemetry-semantic-conventions` (0.66b2 as locked), so no OTel Python setup avoids a 0.x package.
- FastMCP already depends on `opentelemetry-api` (stable 1.x) and emits its own MCP spans through it.

Dropping the distro would forfeit automatic httpx spans on every Kubecost API call — the most useful signal this server produces — without escaping the 0.x track.

## Security

Authentication, OIDC, API keys, and pod hardening: [`README.md`](../auth/README.md). Full environment variable reference, nginx configuration, and troubleshooting: [`auth-technical.md`](../auth/auth-technical.md).

- Never hardcode credentials; use environment variables only.
- CI includes a lightweight secret-pattern scan and large-file safety check.
- The Docker image strips `pip` (and `ensurepip`) from the uv-managed CPython before the distroless copy. The runtime never installs packages, and leaving pip in the image makes Trivy report its vendored `msgpack` 1.1.2 and `setuptools` 70.3.0 (`CVE-2025-47273`, `CVE-2026-59890`). Those are not project dependencies — they are not in `uv.lock`.

## Sizing Guidance Sources

The container request-sizing prose lives in [`sizing_guidance.py`](../../src/mcp_kubecost/domain/kubecost/sizing_guidance.py) — the tool descriptions, the `kubecost_guide_container_sizing` prompt, the `kubecost://guides/container-sizing` reference, and the `kubecost://guides/sizing-mechanics` deep dive. It is derived from:

- Kubernetes documentation on [quality of service classes](https://kubernetes.io/docs/concepts/workloads/pods/pod-qos/), [node-pressure eviction](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/), and [CPU management policies](https://kubernetes.io/docs/tasks/administer-cluster/cpu-management-policies/) — the authority for the eviction-order, out-of-memory, and exclusive-CPU claims.
- Linux cgroup v2 [CPU](https://docs.kernel.org/admin-guide/cgroup-v2.html#cpu) and [memory](https://docs.kernel.org/admin-guide/cgroup-v2.html#memory) controller documentation — for the request-versus-limit distinction and CFS quota throttling.
- [Robusta KRR](https://github.com/robusta-dev/krr) and the [Vertical Pod Autoscaler](https://github.com/kubernetes/autoscaler/tree/master/vertical-pod-autoscaler) recommendation policies, as reference points for our quantile and headroom choices.
- Kubecost's [savings API](https://docs.kubecost.com/apis/apis-overview) documentation, for what `requestSizingV2` actually computes and returns.
- *The Technical Guide to Kubernetes Rightsizing* (LearnKube, 2026), which shaped the framing: recommendation-as-candidate rather than verdict, the request-opportunity versus realizable-savings distinction, CPU throttling hiding behind low averages, and the evidence/policy/authority/rollback review gate now in the `kubecost_review_rightsizing` prompt.

No text from any of these is reproduced verbatim in `src/`. When changing a mechanism claim, check it against the Kubernetes or kernel documentation above rather than against our own prose — those are the authorities, and our summary is the thing that can drift.
