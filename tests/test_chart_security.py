"""Render the chart's security boundary and exercise its FastMCP allowlists."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from mcp_kubecost.server import KubecostMCP, health_endpoint

_CHART = Path(__file__).resolve().parents[1] / "charts" / "mcp-kubecost"
pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="Helm is required for chart rendering")


def _helm_template(tmp_path, values, chart, *, check):
    values_path = tmp_path / "values.yaml"
    values_path.write_text(yaml.safe_dump(values))
    return subprocess.run(
        ["helm", "template", "security", str(chart), "--namespace", "finops", "-f", str(values_path)],
        check=check,
        capture_output=True,
        text=True,
    )


def _render(tmp_path, values, chart=_CHART):
    result = _helm_template(tmp_path, values, chart, check=True)
    return {doc["kind"]: doc for doc in yaml.safe_load_all(result.stdout) if doc}


def test_policy_opt_in_and_default_deny(tmp_path):
    assert "NetworkPolicy" not in _render(tmp_path, {})
    docs = _render(tmp_path, {"networkPolicy": {"enabled": True}})
    policy = docs["NetworkPolicy"]["spec"]
    assert policy["policyTypes"] == ["Ingress", "Egress"]
    assert policy["ingress"] == []
    assert policy["egress"] == []
    labels = docs["Deployment"]["spec"]["template"]["metadata"]["labels"]
    assert policy["podSelector"]["matchLabels"].items() <= labels.items()


def test_policy_preserves_scoped_rules(tmp_path):
    rules = {
        "enabled": True,
        "ingress": [
            {
                "from": [
                    {
                        "namespaceSelector": {"matchLabels": {"team": "gateway"}},
                        "podSelector": {"matchLabels": {"app": "proxy"}},
                    }
                ],
                "ports": [{"port": 3030, "protocol": "TCP"}],
            }
        ],
        "egress": [{"to": [{"ipBlock": {"cidr": "203.0.113.10/32"}}], "ports": [{"port": 443, "protocol": "TCP"}]}],
    }
    policy = _render(tmp_path, {"networkPolicy": rules})["NetworkPolicy"]["spec"]
    assert policy["ingress"] == rules["ingress"]
    assert policy["egress"] == rules["egress"]


@pytest.mark.parametrize("route", ["external", "ingress", "httpRoute"])
async def test_chart_guard_allows_public_requests_and_rejects_browser_attacks(tmp_path, route):
    values: dict[str, Any] = {"config": {"authMode": "open", "fastmcpHttpAllowedOrigins": '["http://127.0.0.1:6274"]'}}
    if route == "external":
        values["config"]["externalUrl"] = "https://mcp.example.com"
    elif route == "ingress":
        values["ingress"] = {"enabled": True, "hosts": [{"host": "mcp.example.com"}]}
    else:
        values["httpRoute"] = {"enabled": True, "hostnames": ["mcp.example.com"], "parentRefs": [{"name": "gateway"}]}
    docs = _render(tmp_path, values)
    env = docs["ConfigMap"]["data"]
    assert env["MCP_TOOL_CALL_TIMEOUT_SECONDS"] == "600"
    assert env["FASTMCP_HTTP_HOST_ORIGIN_PROTECTION"] == "true"
    assert env["FORWARDED_ALLOW_IPS"] == ""
    hosts = json.loads(env["FASTMCP_HTTP_ALLOWED_HOSTS"])
    origins = json.loads(env["FASTMCP_HTTP_ALLOWED_ORIGINS"])
    assert "mcp.example.com" in hosts
    assert "https://mcp.example.com" in origins
    server = KubecostMCP("guard-test")
    server.custom_route("/health", methods=["GET"])(health_endpoint)
    app = server.http_app(host_origin_protection=True, allowed_hosts=hosts, allowed_origins=origins)
    # Plain HTTP models TLS termination without trusting X-Forwarded-Proto.
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mcp.example.com") as client:
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/health", headers={"Origin": "https://mcp.example.com"})).status_code == 200
        assert (await client.get("/health", headers={"Origin": "http://127.0.0.1:6274"})).status_code == 200
        assert (await client.get("/health", headers={"Origin": "https://evil.example"})).status_code == 403
        assert (await client.post("/mcp", headers={"Origin": "https://evil.example"})).status_code == 403
        assert (await client.get("/health", headers={"Host": "evil.example"})).status_code == 421
        container = docs["Deployment"]["spec"]["template"]["spec"]["containers"][0]
        for name in ("startupProbe", "readinessProbe", "livenessProbe"):
            probe = container[name]["httpGet"]
            headers = {item["name"]: item["value"] for item in probe["httpHeaders"]}
            assert (await client.get(probe["path"], headers=headers)).status_code == 200


def test_update_ca_trust_is_off_by_default(tmp_path):
    """``global.updateCaTrust.caCertsSecret`` has a non-empty parent-chart default, so
    rendering must gate on ``enabled`` alone or every install would mount a Secret."""
    spec = _render(tmp_path, {})["Deployment"]["spec"]["template"]["spec"]
    assert "initContainers" not in spec
    volumes = {volume["name"] for volume in spec["volumes"]}
    assert "ssl-path" not in volumes
    assert "ca-certs" not in volumes


def test_update_ca_trust_extracts_as_non_root(tmp_path):
    """The parent chart runs this init container as ``runAsUser: 0``. ``trust extract``
    does not need it, and root here would contradict ``podSecurityContext.runAsNonRoot``
    and the OpenShift restricted-v2 SCC that ``global.platforms.openshift`` supports."""
    docs = _render(
        tmp_path,
        {
            "global": {
                "updateCaTrust": {"enabled": True, "caCertsSecret": "corporate-ca"},
                "platforms": {"cicd": {"enabled": True, "skipSanityChecks": True}},
            }
        },
    )
    spec = docs["Deployment"]["spec"]["template"]["spec"]

    # The app image has no shell or p11-kit, so the init container runs ubi-minimal.
    init = next(container for container in spec["initContainers"] if container["name"] == "update-ca-trust")
    assert init["image"] == "registry.access.redhat.com/ubi9/ubi-minimal:latest"
    assert "trust extract" in init["args"][0]
    assert "/etc/mcp-kubecost/ca-trust/tls-ca-bundle.pem" in init["args"][0]
    assert docs["ConfigMap"]["data"]["SSL_CERT_FILE"] == "/etc/mcp-kubecost/ca-trust/tls-ca-bundle.pem"
    security = init["securityContext"]
    assert security["allowPrivilegeEscalation"] is False
    assert security["readOnlyRootFilesystem"] is True
    assert "runAsUser" not in security
    assert "runAsNonRoot" not in security

    # Both containers read the extracted bundle; only the init container writes it.
    init_mounts = {mount["name"]: mount for mount in init["volumeMounts"]}
    assert init_mounts["ca-certs"]["mountPath"] == "/etc/pki/ca-trust/source/anchors"
    assert init_mounts["ssl-path"]["mountPath"] == "/etc/mcp-kubecost/ca-trust"
    assert not init_mounts["ssl-path"].get("readOnly", False)
    main_mounts = {mount["name"]: mount for mount in spec["containers"][0]["volumeMounts"]}
    assert main_mounts["ssl-path"]["mountPath"] == "/etc/mcp-kubecost/ca-trust"
    assert main_mounts["ssl-path"]["readOnly"] is True

    volumes = {volume["name"]: volume for volume in spec["volumes"]}
    assert volumes["ca-certs"]["secret"]["secretName"] == "corporate-ca"
    # An emptyDir keeps readOnlyRootFilesystem intact and cannot go stale against
    # the public anchors, which are re-extracted on every pod start.
    assert volumes["ssl-path"]["emptyDir"] == {}


def test_update_ca_trust_accepts_a_configmap(tmp_path):
    spec = _render(
        tmp_path,
        {
            "global": {
                "updateCaTrust": {"enabled": True, "caCertsSecret": "", "caCertsConfig": "corporate-ca-cm"},
                "platforms": {"cicd": {"enabled": True, "skipSanityChecks": True}},
            }
        },
    )["Deployment"]["spec"]["template"]["spec"]
    volumes = {volume["name"]: volume for volume in spec["volumes"]}
    assert volumes["ca-certs"]["configMap"]["name"] == "corporate-ca-cm"


@pytest.mark.parametrize(
    ("update_ca_trust", "expected"),
    [
        ({"enabled": True, "caCertsSecret": "a", "caCertsConfig": "b"}, "cannot both be set"),
        ({"enabled": True, "caCertsSecret": "", "caCertsConfig": ""}, "neither global.updateCaTrust.caCertsSecret"),
    ],
)
def test_update_ca_trust_rejects_ambiguous_sources(tmp_path, update_ca_trust, expected):
    values = {
        "global": {"updateCaTrust": update_ca_trust, "platforms": {"cicd": {"enabled": True, "skipSanityChecks": True}}}
    }
    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        _render(tmp_path, values)
    assert expected in excinfo.value.stderr


_SERVICE_REFUSAL = 'config.authMode "none" with a NodePort or LoadBalancer service is not permitted'
_KEY_REFUSAL = 'config.authMode "none" with a shared config.kubecostApiKey is not permitted'
_SHARED_KEYS = [{"value": "test-key"}, {"existingSecret": "kubecost-api-key"}]
_SKIP_SANITY = {"platforms": {"cicd": {"enabled": True, "skipSanityChecks": True}}}


def _refusal(tmp_path, values, chart=_CHART):
    """Return the error of a render that Helm must refuse."""
    result = _helm_template(tmp_path, values, chart, check=False)
    assert result.returncode != 0, "expected helm template to refuse these values"
    return result.stderr


def _assert_refused(tmp_path, values, *expected, chart=_CHART):
    """Assert that Helm refuses ``values``, gives each expected text and names the ways out."""
    stderr = _refusal(tmp_path, values, chart)
    for text in (*expected, '"oidc"', '"api_key"', '"open"'):
        assert text in stderr
    return stderr


def test_default_values_render(tmp_path):
    docs = _render(tmp_path, {})
    assert docs["Service"]["spec"]["type"] == "ClusterIP"
    assert "AUTH_MODE" not in docs["ConfigMap"]["data"]


@pytest.mark.parametrize("key", _SHARED_KEYS, ids=["value", "existingSecret"])
def test_none_with_shared_key_is_refused(tmp_path, key):
    _assert_refused(
        tmp_path,
        {"config": {"authMode": "none", "kubecostApiKey": key}},
        _KEY_REFUSAL,
        # What "open" leaves exposed, and when requireClientApiKey alone is enough.
        "can still use the shared key",
        "with a ClusterIP service and no route, set config.requireClientApiKey: true",
    )


@pytest.mark.parametrize("key", _SHARED_KEYS, ids=["value", "existingSecret"])
def test_none_with_shared_key_renders_when_client_key_is_required(tmp_path, key):
    values = {"config": {"authMode": "none", "kubecostApiKey": key, "requireClientApiKey": True}}
    assert _render(tmp_path, values)["ConfigMap"]["data"]["REQUIRE_CLIENT_API_KEY"] == "true"


@pytest.mark.parametrize("service_type", ["NodePort", "LoadBalancer"])
def test_none_with_externally_reachable_service_is_refused(tmp_path, service_type):
    _assert_refused(tmp_path, {"service": {"type": service_type}}, _SERVICE_REFUSAL)


@pytest.mark.parametrize("service_type", ["ClusterIP", "LoadBalancer"])
def test_open_with_shared_key_renders_without_external_url(tmp_path, service_type):
    values = {
        "config": {"authMode": "open", "kubecostApiKey": {"value": "test-key"}},
        "service": {"type": service_type},
    }
    docs = _render(tmp_path, values)
    assert docs["Service"]["spec"]["type"] == service_type
    assert docs["ConfigMap"]["data"]["AUTH_MODE"] == "open"


def test_api_key_with_node_port_renders(tmp_path):
    docs = _render(tmp_path, {"config": {"authMode": "api_key"}, "service": {"type": "NodePort"}})
    assert docs["Service"]["spec"]["type"] == "NodePort"


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({"config": {"kubecostApiKey": {"value": "test-key"}}}, _KEY_REFUSAL),
        ({"service": {"type": "LoadBalancer"}}, _SERVICE_REFUSAL),
    ],
    ids=["shared-key", "load-balancer"],
)
def test_skip_sanity_checks_does_not_skip_refusals(tmp_path, values, expected):
    _assert_refused(tmp_path, {**values, "global": _SKIP_SANITY}, expected)


def _parent_chart(tmp_path):
    """A minimal umbrella chart that includes this one under the ``mcp`` alias."""
    parent = tmp_path / "parent"
    shutil.copytree(_CHART, parent / "charts" / "mcp-kubecost")
    version = yaml.safe_load((_CHART / "Chart.yaml").read_text())["version"]
    chart = {
        "apiVersion": "v2",
        "name": "parent",
        "version": "0.0.1",
        "dependencies": [{"name": "mcp-kubecost", "alias": "mcp", "version": version}],
    }
    (parent / "Chart.yaml").write_text(yaml.safe_dump(chart))
    return parent


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (
            {"config": {"kubecostApiKey": {"value": "test-key"}}},
            ['mcp.config.authMode "none" with a shared mcp.config.kubecostApiKey is not permitted'],
        ),
        (
            {"service": {"type": "NodePort"}},
            ['mcp.config.authMode "none" with a NodePort or LoadBalancer service', 'mcp.service.type "NodePort"'],
        ),
        (
            {"ingress": {"enabled": True}},
            ['mcp.config.authMode "none" with an exposed route', "enabling mcp.httpRoute or mcp.ingress"],
        ),
    ],
    ids=["shared-key", "node-port", "ingress"],
)
def test_subchart_refusals_name_the_aliased_values(tmp_path, values, expected):
    message = _assert_refused(tmp_path, {"mcp": values}, *expected, chart=_parent_chart(tmp_path))
    # A path without the alias would send the operator to a key their values file does not have.
    assert re.findall(r"(?<!mcp\.)\b(?:config|service)\.\w+", message) == []


def test_subchart_renders_with_open_and_shared_key(tmp_path):
    values = {"mcp": {"config": {"authMode": "open", "kubecostApiKey": {"value": "test-key"}}}}
    docs = _render(tmp_path, values, chart=_parent_chart(tmp_path))
    assert docs["ConfigMap"]["data"]["AUTH_MODE"] == "open"


def test_required_client_key_does_not_allow_node_port(tmp_path):
    values = {"config": {"requireClientApiKey": True}, "service": {"type": "NodePort"}}
    _assert_refused(tmp_path, values, _SERVICE_REFUSAL)


@pytest.mark.parametrize(
    "config",
    [
        {"authMode": "api_key"},
        {
            "authMode": "oidc",
            "externalUrl": "https://mcp.example.com",
            "oidc": {
                "issuerUrl": "https://idp.example.com/.well-known/openid-configuration",
                "clientID": "test-client",
                "clientSecret": "test-secret",
            },
        },
    ],
    ids=["api_key", "oidc"],
)
def test_shared_key_renders_when_the_mode_is_not_none(tmp_path, config):
    values = {"config": {**config, "kubecostApiKey": {"value": "test-key"}, "requireClientApiKey": False}}
    assert _render(tmp_path, values)["ConfigMap"]["data"]["AUTH_MODE"] == config["authMode"]


@pytest.mark.parametrize(
    "exposure",
    [
        {"service": {"type": "LoadBalancer"}},
        {"ingress": {"enabled": True, "hosts": [{"host": "mcp.example.com"}]}},
    ],
    ids=["load-balancer", "ingress"],
)
def test_shared_key_refusal_is_reported_before_the_exposure(tmp_path, exposure):
    _assert_refused(tmp_path, {**exposure, "config": {"kubecostApiKey": {"value": "test-key"}}}, _KEY_REFUSAL)


_EXTRA_ENV_SOURCES: list[dict[str, Any]] = [
    {"value": "none"},
    {"valueFrom": {"secretKeyRef": {"name": "other", "key": "value"}}},
]
_EXTRA_ENV_IDS = ["value", "valueFrom"]
_EXTRA_KEY_REFUSAL = 'config.authMode "none" with a shared extraEnv KUBECOST_API_KEY is not permitted'
# The variable, its dedicated value, and values under which the chart's other checks pass.
_RESERVED = [
    ("AUTH_MODE", "config.authMode", {"config": {"authMode": "api_key"}, "service": {"type": "NodePort"}}),
    (
        "REQUIRE_CLIENT_API_KEY",
        "config.requireClientApiKey",
        {"config": {"requireClientApiKey": True, "kubecostApiKey": {"value": "test-key"}}},
    ),
]
_RESERVED_IDS = ["AUTH_MODE", "REQUIRE_CLIENT_API_KEY"]


def _among_others(entry):
    """``entry`` between two harmless ones, so its position cannot decide the outcome."""
    return [{"name": "FIRST", "value": "1"}, entry, {"name": "LAST", "value": "1"}]


@pytest.mark.parametrize("source", _EXTRA_ENV_SOURCES, ids=_EXTRA_ENV_IDS)
def test_none_with_shared_key_in_extra_env_is_refused(tmp_path, source):
    extra_env = _among_others({"name": "KUBECOST_API_KEY", **source})
    _assert_refused(tmp_path, {"extraEnv": extra_env}, _EXTRA_KEY_REFUSAL)


@pytest.mark.parametrize("source", _EXTRA_ENV_SOURCES, ids=_EXTRA_ENV_IDS)
@pytest.mark.parametrize(("name", "target", "values"), _RESERVED, ids=_RESERVED_IDS)
def test_login_settings_in_extra_env_are_refused(tmp_path, name, target, values, source):
    stderr = _refusal(tmp_path, {**values, "extraEnv": _among_others({"name": name, **source})})
    assert f"extraEnv must not set {name}." in stderr
    assert f"set {target} instead" in stderr


@pytest.mark.parametrize(("name", "values"), [(name, values) for name, _, values in _RESERVED], ids=_RESERVED_IDS)
def test_login_settings_in_extra_env_are_refused_despite_skip_sanity_checks(tmp_path, name, values):
    stderr = _refusal(tmp_path, {**values, "global": _SKIP_SANITY, "extraEnv": [{"name": name, "value": "x"}]})
    assert f"extraEnv must not set {name}." in stderr


def test_shared_key_in_extra_env_is_refused_despite_skip_sanity_checks(tmp_path):
    values = {"global": _SKIP_SANITY, "extraEnv": [{"name": "KUBECOST_API_KEY", "value": "test-key"}]}
    _assert_refused(tmp_path, values, _EXTRA_KEY_REFUSAL)


@pytest.mark.parametrize(("name", "target", "values"), _RESERVED, ids=_RESERVED_IDS)
def test_subchart_extra_env_refusal_names_the_aliased_values(tmp_path, name, target, values):
    aliased = {"mcp": {**values, "extraEnv": [{"name": name, "value": "x"}]}}
    stderr = _refusal(tmp_path, aliased, chart=_parent_chart(tmp_path))
    assert f"mcp.extraEnv must not set {name}." in stderr
    assert f"set mcp.{target} instead" in stderr
    assert re.findall(r"(?<!mcp\.)\b(?:config\.\w+|extraEnv must)", stderr) == []


def test_subchart_shared_key_in_extra_env_names_the_aliased_values(tmp_path):
    values = {"mcp": {"extraEnv": [{"name": "KUBECOST_API_KEY", "value": "test-key"}]}}
    expected = 'mcp.config.authMode "none" with a shared mcp.extraEnv KUBECOST_API_KEY is not permitted'
    _assert_refused(tmp_path, values, expected, chart=_parent_chart(tmp_path))


def test_reserved_extra_env_name_is_reported_first(tmp_path):
    values = {"config": {"kubecostApiKey": {"value": "test-key"}}, "extraEnv": [{"name": "AUTH_MODE", "value": "open"}]}
    assert "extraEnv must not set AUTH_MODE." in _refusal(tmp_path, values)


@pytest.mark.parametrize(
    "config",
    [{"authMode": "open"}, {"authMode": "api_key"}, {"authMode": "none", "requireClientApiKey": True}],
    ids=["open", "api_key", "none-client-key-required"],
)
def test_shared_key_in_extra_env_renders_when_allowed(tmp_path, config):
    entry = {"name": "KUBECOST_API_KEY", "value": "test-key"}
    docs = _render(tmp_path, {"config": config, "extraEnv": [entry]})
    assert entry in docs["Deployment"]["spec"]["template"]["spec"]["containers"][0]["env"]


def test_unrelated_extra_env_renders(tmp_path):
    entry = {"name": "ENABLE_VIEW_ID_SUPPORT", "value": "true"}
    docs = _render(tmp_path, {"extraEnv": [entry]})
    assert entry in docs["Deployment"]["spec"]["template"]["spec"]["containers"][0]["env"]
