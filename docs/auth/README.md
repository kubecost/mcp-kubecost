# Authentication and Security<!-- omit in toc -->

This server has two independent, optional auth layers. One protects the **MCP HTTP endpoint** (who may call tools). The other authenticates **outbound calls to Kubecost** (which Kubecost tenant/credential the server uses). They are configured separately and can be combined.

- [Authentication options](#authentication-options)
- [Protecting the MCP HTTP endpoint (OIDC)](#protecting-the-mcp-http-endpoint-oidc)
- [Kubecost API keys](#kubecost-api-keys)
- [STDIO vs HTTP](#stdio-vs-http)
- [Related docs](#related-docs)

## Authentication options

`AUTH_MODE` (Helm: `config.authMode`) controls how the MCP HTTP endpoint is protected.

| Mode      | MCP `/mcp`                                                            | Kubecost `X-API-KEY`         |
| --------- | --------------------------------------------------------------------- | ---------------------------- |
| `none`    | No auth — **Helm refuses some setups** (see the warning below)        | Optional env/header fallback |
| `open`    | No auth enforcement; explicitly acknowledged as exposed               | Optional env/header fallback |
| `oidc`    | Valid OIDC token via FastMCP `OIDCProxy`                              | Optional env/header fallback |
| `api_key` | Incoming `X-API-KEY` required (same as `REQUIRE_CLIENT_API_KEY=true`) | Header forwarded to Kubecost |

`oidc` requires `OIDC_ISSUER_URL`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, and
`MCP_EXTERNAL_URL` (the public origin of this server, e.g.
`https://kubecost.example.com`). Durable deployments should also set
`OIDC_JWT_SIGNING_KEY` and `OIDC_STORAGE_ENCRYPTION_KEY` rather than relying
on ephemeral generated keys.

> [!TIP]
> To require **both** OIDC identity and a per-request `X-API-KEY`, set `authMode: oidc` and `requireClientApiKey: true`.
> [!WARNING]
> With Helm, `authMode` must **not** be `"none"` when any of these is true:
>
> - `httpRoute.enabled: true` or `ingress.enabled: true`
> - `service.type` is `NodePort` or `LoadBalancer`
> - a shared key is set (`config.kubecostApiKey.value` or `config.kubecostApiKey.existingSecret`), unless `requireClientApiKey: true`, under which the shared key is never handed to a caller
>
> Set `authMode` to `"oidc"` to require a login, to `"api_key"` to make every caller send its own Kubecost key (only its presence is checked here; Kubecost decides whether it is valid), or to `"open"` to accept the exposure knowingly.
> Helm will fail pre-install/pre-upgrade if this constraint is violated.
> Only the Helm chart refuses these setups. Outside Helm, the server starts with them anyway.
>
> ```yaml
> # values.yaml — minimum required when exposing a route
> config:
>   authMode: "open" # or oidc / api_key
> httpRoute:
>   enabled: true
> ```

## Protecting the MCP HTTP endpoint (OIDC)

When `AUTH_MODE=oidc`, the server builds a FastMCP [`OIDCProxy`](https://gofastmcp.com/servers/auth/oidc-proxy). MCP clients speak the MCP OAuth spec to **this server**. This server then talks to the upstream identity provider.

For full detail — redirect path configuration, Microsoft Entra ID setup, DCR idempotency, shared Kubecost frontend hostname (nginx configuration), the full environment variable table, and Helm install examples — see [auth-technical.md](auth-technical.md#protecting-the-mcp-http-endpoint-oidc).

Sharing an OIDC client with the Kubecost UI is possible but not recommended: see [oidc-client-sharing.md](oidc-client-sharing.md) for the trade-offs.

## Kubecost API keys

By default the server calls Kubecost unauthenticated. That is fine for local port-forwards, or when another layer already authenticates to Kubecost.

When using Kubecost Enterprise with SSO enabled, Kubecost expects an API key. The key is sent as an **`X-API-KEY` request header**.

The MCP supports both per MCP client keys or a shared key assigned to the MCP server.

| Source                                  | Scope                             |
| --------------------------------------- | --------------------------------- |
| `X-API-KEY` on the incoming MCP request | Per request — HTTP transport only |
| `KUBECOST_API_KEY` environment variable | Process-wide fallback             |

Header wins when both are set. Neither is required; with no key the outbound request is unauthenticated.

A shared key is used for every caller who sends no `X-API-KEY` header. Under `none` or `open` nothing checks who the caller is, so unless `requireClientApiKey` is `true`, anyone who can reach `/mcp` can query Kubecost with that key. Under `oidc`, only authenticated callers can, and they all share the one key.

`REQUIRE_CLIENT_API_KEY=true` (Helm: `config.requireClientApiKey`) rejects HTTP requests that arrive without the header. The check runs **before** the environment fallback, so a configured `KUBECOST_API_KEY` does not satisfy it. STDIO is never gated.

Over a plain `http` `KUBECOST_BASE_URL` the key is sent unencrypted. The server warns at startup when the host is not loopback and `KUBECOST_API_KEY` is set or a caller key is required (`REQUIRE_CLIENT_API_KEY=true` or `AUTH_MODE=api_key`). Use an https address where you can. The chart's in-cluster default is http: keeping that traffic inside the cluster and restricting it with a NetworkPolicy is a reasonable trade-off, though a NetworkPolicy does not encrypt.

`KUBECOST_BASE_URL`, and `OIDC_ISSUER_URL` under `AUTH_MODE=oidc`, must not contain a user name or password (or any `@`); the server refuses to start. Basic auth to Kubecost, or to a proxy in front of it, is not supported.

## STDIO vs HTTP

|                     | STDIO                  | HTTP                         |
| ------------------- | ---------------------- | ---------------------------- |
| Typical use         | Local IDE / desktop    | Shared or Kubernetes service |
| MCP OIDC            | Not used               | `AUTH_MODE=oidc`             |
| Inbound `X-API-KEY` | Cannot send headers    | Optional or required         |
| Kubecost key        | `KUBECOST_API_KEY` env | Header, then env             |

Local HTTP: `uv run fastmcp run config/fastmcp-http.json` or `just serve` (port 3030) listens on `127.0.0.1` only. To accept other machines on purpose, add `--host 0.0.0.0` to the `fastmcp run` command, together with a login (`AUTH_MODE=oidc` or `api_key`). FastMCP turns its Host/Origin guard on by itself only for a loopback address, so with `--host 0.0.0.0` it is off unless you set `FASTMCP_HTTP_HOST_ORIGIN_PROTECTION`.

The container image (`mcp-kubecost-http`) listens on `0.0.0.0` inside the container. `just docker-build-run` publishes it on `127.0.0.1` only and runs it with the strict guard (`FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=true`). Without a login, a container published on the network answers anyone who can reach it, and only a login stops direct callers. `api_key` only requires that a key is present; Kubecost decides whether it is valid.

The Host/Origin guard protects against web pages only: it checks the `Host` and `Origin` headers, and a client that is not a browser can send any value. The container's default, `auto`, leaves two browser cases open, including when the port is published on `127.0.0.1` only:

- A foreign page that reaches it by a name or address other than a loopback one (`localhost`, `127.0.0.1`, `::1`) can send requests but cannot read the answers.
- With DNS rebinding, a page can read the answers.

An OIDC login or the strict guard (`FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=true` with allowlists, the chart's default) closes both. With `api_key`, a rebinding page can send any string as the key, so it gets Kubecost data unless Kubecost rejects that key. By default the local command, bound to `127.0.0.1`, refuses both cases.

Without OIDC or the strict guard, only pages from loopback origins get CORS access.

## Related docs

- [auth-technical.md](auth-technical.md) — full technical reference: OIDC setup, nginx configuration, environment variable table, Helm install examples, pod hardening, and troubleshooting
- [oidc-client-sharing.md](oidc-client-sharing.md) — whether to share an OIDC client with the Kubecost UI
- [../clients/README.md](../clients/README.md) — client setup for each auth mode
- [`charts/mcp-kubecost/values.yaml`](../../charts/mcp-kubecost/values.yaml) — full Helm value reference with inline documentation
- [`.env.example`](../../.env.example) — full environment variable template
