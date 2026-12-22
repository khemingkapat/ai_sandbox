"""Dependency-injected kubectl wrapper with guaranteed port-forward teardown."""

from __future__ import annotations

import json
import os
import re
import selectors
import subprocess
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import IO, Any, Protocol

_PORT_FORWARD_RE = re.compile(r"Forwarding from 127\.0\.0\.1:(\d+)\s+->")


class CommandRunner(Protocol):
    """Minimal subprocess protocol so `KubeClient` can be unit-tested cleanly."""

    def run(
        self,
        cmd: Sequence[str],
        *,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Execute a command and return the completed process result.

        Args:
            cmd: Command and arguments to execute.
            env: Optional environment variable mapping for the subprocess.
            timeout: Optional timeout in seconds before aborting the command.

        Returns:
            Completed subprocess result containing exit code, stdout, and stderr.
        """
        ...


class SubprocessRunner:
    """Default production `CommandRunner` backed by `subprocess.run`."""

    def run(
        self,
        cmd: Sequence[str],
        *,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run a subprocess command and capture text output.

        Args:
            cmd: Command and arguments to execute.
            env: Optional environment variable mapping for the subprocess.
            timeout: Optional timeout in seconds before raising `TimeoutExpired`.

        Returns:
            Completed subprocess result with captured stdout and stderr.
        """
        return subprocess.run(
            list(cmd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )


class KubeClient:
    """Thin, typed wrapper around `kubectl`."""

    def __init__(
        self,
        *,
        kubeconfig: str | None = None,
        runner: CommandRunner | None = None,
        kubectl_bin: str = "kubectl",
    ) -> None:
        """Initialize a `KubeClient`.

        Args:
            kubeconfig: Optional path passed via `KUBECONFIG` to subprocesses.
            runner: Optional command runner implementation for dependency injection.
            kubectl_bin: Path or binary name for `kubectl`.
        """
        self._kubeconfig = kubeconfig
        self._runner: CommandRunner = runner or SubprocessRunner()
        self._kubectl = kubectl_bin

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self._kubeconfig:
            env["KUBECONFIG"] = self._kubeconfig
        return env

    def _base_cmd(self) -> list[str]:
        return [self._kubectl]

    def run(
        self,
        args: Sequence[str],
        *,
        timeout: float = 30.0,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        """Run a `kubectl` subcommand.

        Args:
            args: Arguments appended after the `kubectl` binary name.
            timeout: Command timeout in seconds.
            check: If True, raise `RuntimeError` on non-zero exit status.

        Returns:
            Completed subprocess result.

        Raises:
            RuntimeError: If `check` is True and the command exits non-zero.
        """
        cmd = [*self._base_cmd(), *args]
        proc = self._runner.run(cmd, env=self._env(), timeout=timeout)
        if check and proc.returncode != 0:
            raise RuntimeError(
                f"Command failed ({proc.returncode}): {' '.join(cmd)}\n"
                f"stderr: {proc.stderr.strip()}"
            )
        return proc

    def is_reachable(self, *, timeout: float = 5.0) -> bool:
        """Check whether the target Kubernetes API server is reachable.

        Args:
            timeout: Subprocess timeout in seconds.

        Returns:
            True if `kubectl get nodes` succeeds, otherwise False.
        """
        try:
            proc = self.run(["get", "nodes", "--request-timeout=5s"], timeout=timeout, check=False)
            return proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def get_json(
        self,
        resource: str,
        name: str | None = None,
        *,
        namespace: str | None = None,
        label_selector: str | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        """Fetch one or more Kubernetes resources as decoded JSON.

        Args:
            resource: Kubernetes resource type (e.g., `'pod'`, `'nodes'`).
            name: Optional specific resource name.
            namespace: Optional namespace filter.
            label_selector: Optional label selector expression (`-l`).
            timeout: Command timeout in seconds.

        Returns:
            Parsed JSON object returned by `kubectl get -o json`.

        Raises:
            RuntimeError: If the underlying `kubectl` command fails.
        """
        args = ["get", resource]
        if name:
            args.append(name)
        if namespace:
            args.extend(["-n", namespace])
        if label_selector:
            args.extend(["-l", label_selector])
        args.extend(["-o", "json"])
        proc = self.run(args, timeout=timeout, check=True)
        return json.loads(proc.stdout)

    def exec(
        self,
        target: str,
        command: Sequence[str],
        *,
        namespace: str,
        container: str | None = None,
        timeout: float = 30.0,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        """Execute a command inside a running pod container.

        Args:
            target: Target pod or workload reference (e.g., `'pod-name'`).
            command: Command and arguments to run inside the container.
            namespace: Namespace hosting the target pod.
            container: Optional container name when the pod has multiple containers.
            timeout: Command timeout in seconds.
            check: If True, raise `RuntimeError` on non-zero exit status.

        Returns:
            Completed subprocess result from `kubectl exec`.

        Raises:
            RuntimeError: If `check` is True and the command exits non-zero.
        """
        args = ["exec", "-n", namespace, target]
        if container:
            args.extend(["-c", container])
        args.append("--")
        args.extend(command)
        return self.run(args, timeout=timeout, check=check)

    def delete(
        self,
        resource: str,
        name: str,
        *,
        namespace: str,
        ignore_not_found: bool = True,
        wait: bool = False,
        timeout: float = 30.0,
    ) -> None:
        """Delete a namespaced Kubernetes resource.

        Args:
            resource: Kubernetes resource type (e.g., `'pod'`, `'svc'`).
            name: Name of the resource to delete.
            namespace: Namespace containing the resource.
            ignore_not_found: If True, pass `--ignore-not-found=true`.
            wait: If False, pass `--wait=false` to return immediately.
            timeout: Command timeout in seconds.
        """
        args = ["delete", resource, name, "-n", namespace]
        if ignore_not_found:
            args.append("--ignore-not-found=true")
        if not wait:
            args.append("--wait=false")
        self.run(args, timeout=timeout, check=False)

    @staticmethod
    def _drain_stream(stream: IO[str] | None) -> None:
        if stream is None:
            return
        try:
            for _ in stream:
                pass
        except (OSError, ValueError):
            pass

    @contextmanager
    def port_forward(
        self,
        target: str,
        remote_port: int,
        *,
        namespace: str,
        startup_timeout: float = 10.0,
    ) -> Iterator[str]:
        """Forward an ephemeral local port to a cluster resource and tear it down on exit.

        Args:
            target: Target resource reference (e.g., `'deploy/hpc-portal'`).
            remote_port: Port exposed by the remote resource.
            namespace: Namespace hosting `target`.
            startup_timeout: Seconds to wait for `kubectl` to report the bound port.

        Yields:
            Local HTTP base URL (`http://127.0.0.1:<port>`) for the active forward.

        Raises:
            RuntimeError: If `kubectl port-forward` exits before binding a port.
            TimeoutError: If no local port is reported before `startup_timeout`.
        """
        cmd = [
            *self._base_cmd(),
            "port-forward",
            "-n",
            namespace,
            target,
            f"0:{remote_port}",
        ]
        proc = subprocess.Popen(
            cmd,
            env=self._env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        local_port: int | None = None
        deadline = time.monotonic() + startup_timeout
        sel = selectors.DefaultSelector()
        try:
            assert proc.stdout is not None
            sel.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if proc.poll() is not None:
                    stderr_out = proc.stderr.read() if proc.stderr else ""
                    raise RuntimeError(
                        f"kubectl port-forward exited early ({proc.returncode}): {stderr_out}"
                    )
                events = sel.select(timeout=min(remaining, 0.25))
                if not events:
                    continue
                line = proc.stdout.readline()
                if not line:
                    continue
                match = _PORT_FORWARD_RE.search(line)
                if match:
                    local_port = int(match.group(1))
                    break
            sel.close()
            if local_port is None:
                raise TimeoutError(
                    f"Timed out waiting for port-forward to {namespace}/{target}:{remote_port}"
                )
            # Drain pipes in background so kubectl never deadlocks on a full 64 KiB pipe buffer.
            threading.Thread(target=self._drain_stream, args=(proc.stdout,), daemon=True).start()
            threading.Thread(target=self._drain_stream, args=(proc.stderr,), daemon=True).start()
            yield f"http://127.0.0.1:{local_port}"
        finally:
            sel.close()
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

    def namespace_exists(self, namespace: str, *, timeout: float = 15.0) -> bool:
        """Return True when the given namespace exists, raising on API/RBAC errors.

        Args:
            namespace: Kubernetes namespace name to check.
            timeout: Command timeout in seconds.

        Returns:
            True if the namespace is listed by `kubectl get namespaces`, else False.
        """
        items: list[dict[str, Any]] = self.get_json("namespaces", timeout=timeout).get("items", [])
        return any(item.get("metadata", {}).get("name") == namespace for item in items)

    def find_pods(
        self,
        namespace: str,
        name: str,
        *,
        timeout: float = 15.0,
    ) -> list[dict[str, Any]]:
        """Find non-terminating pods matching `app.kubernetes.io/name=<name>` or direct name.

        Args:
            namespace: Target Kubernetes namespace.
            name: Label value (`app.kubernetes.io/name`) or direct pod metadata name.
            timeout: Command timeout in seconds.

        Returns:
            List of matching non-terminating Pod dicts (empty only when not found).

        Raises:
            RuntimeError: If `kubectl` fails with a non-`NotFound` error.
        """
        labeled = self.get_json(
            "pods",
            namespace=namespace,
            label_selector=f"app.kubernetes.io/name={name}",
            timeout=timeout,
        )
        active = [
            pod
            for pod in labeled.get("items", [])
            if not pod.get("metadata", {}).get("deletionTimestamp")
        ]
        if active:
            return active

        proc = self.run(
            ["get", "pod", name, "-n", namespace, "-o", "json"],
            timeout=timeout,
            check=False,
        )
        if proc.returncode == 0:
            pod = json.loads(proc.stdout)
            return [] if pod.get("metadata", {}).get("deletionTimestamp") else [pod]
        if "notfound" in proc.stderr.lower() or "not found" in proc.stderr.lower():
            return []
        raise RuntimeError(
            f"kubectl get pod {name} -n {namespace} failed ({proc.returncode}): "
            f"{proc.stderr.strip()}"
        )


def is_pod_ready(pod: dict[str, Any]) -> bool:
    """Return True when a Pod is `Running` and reports condition `Ready=True`.

    Args:
        pod: Parsed Kubernetes Pod manifest dictionary.

    Returns:
        True if `status.phase == 'Running'` and `Ready` condition status is `'True'`.
    """
    status = pod.get("status", {})
    if status.get("phase") != "Running":
        return False
    conditions = status.get("conditions", [])
    return any(
        cond.get("type") == "Ready" and str(cond.get("status")) == "True"
        for cond in conditions
    )
