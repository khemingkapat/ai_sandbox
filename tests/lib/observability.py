"""Shared helpers for live observability integration tests (Grafana, Prometheus, Loki)."""

from __future__ import annotations

import base64
from typing import Any

import pytest

from tests.lib.kube import KubeClient

MONITORING_NS = "monitoring"


def discover_service_port(
    kube: KubeClient,
    *,
    namespace: str,
    label_selector: str,
    default_name: str,
    default_port: int,
) -> tuple[str, int]:
    """Locate a Service by label selector and return `(svc/<name>, port)`.

    Args:
        kube: Reachable Kubernetes CLI client.
        namespace: Namespace containing the Service.
        label_selector: Label selector matching the target Service.
        default_name: Fallback Service name if selector lookup returns empty.
        default_port: Fallback Service port when ports list is empty.

    Returns:
        Tuple of (`'svc/<name>'`, service port integer).
    """
    data = kube.get_json("services", namespace=namespace, label_selector=label_selector)
    items: list[dict[str, Any]] = data.get("items") or []
    if not items:
        return f"svc/{default_name}", default_port
    svc = items[0]
    name = str(svc["metadata"]["name"])
    ports = svc.get("spec", {}).get("ports") or []
    port = int(ports[0]["port"]) if ports else default_port
    return f"svc/{name}", port


def get_grafana_admin_creds(
    kube: KubeClient,
    *,
    namespace: str = MONITORING_NS,
) -> tuple[str, str]:
    """Read and base64-decode Grafana admin credentials from its K8s Secret.

    Args:
        kube: Reachable Kubernetes CLI client.
        namespace: Namespace containing Grafana's admin Secret.

    Returns:
        Tuple of `(username, password)`.
    """
    secrets = kube.get_json(
        "secrets",
        namespace=namespace,
        label_selector="app.kubernetes.io/name=grafana",
    ).get("items") or []
    for secret in secrets:
        data = secret.get("data") or {}
        if "admin-user" in data and "admin-password" in data:
            user = base64.b64decode(data["admin-user"]).decode("utf-8")
            password = base64.b64decode(data["admin-password"]).decode("utf-8")
            return user, password
    pytest.fail("Could not locate Grafana admin Secret with admin-user/admin-password.")
