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
    """Minimal subprocess protocol so KubeClient can be unit-tested cleanly."""

    def run(
        self,
        cmd: Sequence[str],
        *,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]: ...


class SubprocessRunner:
    """Default production CommandRunner backed by subprocess.run."""

    def run(
        self,
        cmd: Sequence[str],
        *,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            list(cmd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )


class KubeClient:
    """Thin, typed wrapper around kubectl."""

    def __init__(
        self,
        *,
        kubeconfig: str | None = None,
        runner: CommandRunner | None = None,
        kubectl_bin: str = "kubectl",
    ) -> None:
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
        cmd = [*self._base_cmd(), *args]
        proc = self._runner.run(cmd, env=self._env(), timeout=timeout)
        if check and proc.returncode != 0:
            raise RuntimeError(
                f"Command failed ({proc.returncode}): {' '.join(cmd)}\n"
                f"stderr: {proc.stderr.strip()}"
            )
        return proc

    def is_reachable(self, *, timeout: float = 5.0) -> bool:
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
        """Forward an ephemeral local port to a cluster resource and tear it down on exit."""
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
