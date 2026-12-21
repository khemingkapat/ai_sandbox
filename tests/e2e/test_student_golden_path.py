"""Black-box end-to-end student workflow validation.

Exercises the core student journey:
1. Non-root UID/GID identity and scoped `subPath` VFS isolation.
2. Authenticated central inference via Traefik `:443`.
3. Central MLflow run, metric, and proxied artifact tracking.
4. Collaborative team permissions (`mode 2770`: `user2` allowed, `user3` denied).
5. Slurm `batch-gpu` Apptainer job on dedicated RTX 3060 Ti compute node.
6. Zero-yield invariant: central dual-vLLM services stay Ready on L40.
"""

from __future__ import annotations

import base64
import json
import subprocess
import time
import uuid
from contextlib import suppress

import pytest

from tests.lib.auth import mint_hs256_jwt
from tests.lib.config import ClusterConfig
from tests.lib.kube import KubeClient

pytestmark = [pytest.mark.e2e, pytest.mark.gpu]

PROJECT_DIR = "/mnt/storage/projects/project1"
SLURMD_GPU_POD = "slurm-worker-slurmd-gpu-0"

_STUDENT_PROBE_SCRIPT = """\
import json, os, pwd, ssl, sys, urllib.request

os.umask(0o002)

uid, gid = os.getuid(), os.getgid()
assert uid == 1001 and gid == 2001, f"unexpected uid:gid {uid}:{gid}"
assert pwd.getpwuid(uid).pw_name == "user1", "uid 1001 did not resolve to user1"

assert not os.path.exists("/mnt/storage/mlflow"), "LEAK: /mnt/storage/mlflow visible"
assert not os.path.exists("/mnt/storage/projects/project2"), "LEAK: project2 visible"
assert os.path.exists("/mnt/storage/datasets/nlp/imdb"), "dataset path missing"

try:
    with open("/mnt/storage/datasets/leak_test.txt", "w") as handle:
        handle.write("should fail")
    sys.exit("LEAK: datasets directory was writable")
except OSError as exc:
    assert exc.errno == 30, f"expected EROFS (30), got {exc}"

scratch_probe = f"/mnt/storage/scratch/smoke_{os.environ['RUN_ID']}.txt"
with open(scratch_probe, "w") as handle:
    handle.write("scratch ok")
os.remove(scratch_probe)

with open(os.environ["SMOKE_JSON"], "w") as handle:
    json.dump({"status": "OK", "user": "user1", "uid": uid, "gid": gid}, handle)
with open(os.environ["COLLAB_TXT"], "w") as handle:
    handle.write("initial write by user1\\n")

req = urllib.request.Request(
    "https://portal.slurm.svc.cluster.local:443/v1/chat/completions",
    data=json.dumps({
        "model": "Qwen/Qwen3.5-0.8B",
        "messages": [{"role": "user", "content": "What is 2+2? Answer only with the number."}],
        "max_tokens": 10,
        "temperature": 0.0,
    }).encode("utf-8"),
    headers={
        "Authorization": f"Bearer {os.environ['SANDBOX_INFERENCE_TOKEN']}",
        "Content-Type": "application/json",
    },
)
with urllib.request.urlopen(req, context=ssl._create_unverified_context(), timeout=30) as resp:
    assert resp.status == 200, f"unexpected inference status {resp.status}"
    content = json.loads(resp.read().decode("utf-8"))["choices"][0]["message"]["content"].strip()
    assert content, "empty completion from central inference"

import mlflow
mlflow_uri = os.environ["MLFLOW_TRACKING_URI"]
mlflow.set_tracking_uri(mlflow_uri)
mlflow.set_experiment("default")
with mlflow.start_run(run_name=f"smoke-student-{os.environ['RUN_ID']}") as run:
    run_id = run.info.run_id
    mlflow.log_param("student_user", "user1")
    for step, loss_val in enumerate([0.5, 0.3, 0.1]):
        mlflow.log_metric("loss", loss_val, step=step)
    summary_path = "/tmp/summary.txt"
    with open(summary_path, "w") as handle:
        handle.write("AI Sandbox Student Golden Path Verification Artifact")
    mlflow.log_artifact(summary_path)

try:
    list_url = f"{mlflow_uri}/api/2.0/mlflow/artifacts/list?run_id={run_id}"
    with urllib.request.urlopen(list_url, timeout=10) as resp:
        files = [
            item["path"] for item in json.loads(resp.read().decode("utf-8")).get("files", [])
        ]
        assert "summary.txt" in files, f"summary.txt missing from MLflow artifacts: {files}"
finally:
    mlflow.delete_run(run_id)

print("STUDENT_GOLDEN_PATH_OK")
"""


def _mint_student_token(kube: KubeClient, slurm_ns: str) -> str:
    """Mint an HS256 inference JWT for `user1` using the cluster JWT secret.

    Args:
        kube: Kubernetes CLI client.
        slurm_ns: Namespace containing `secret/slurm-auth-jwt`.

    Returns:
        Signed HS256 JWT token string.
    """
    proc = kube.run(
        ["get", "secret", "slurm-auth-jwt", "-n", slurm_ns, "-o", r"jsonpath={.data.jwt\.key}"],
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        pytest.fail("Could not read jwt.key from secret/slurm-auth-jwt.")
    secret = base64.b64decode(proc.stdout.strip()).decode("utf-8")
    return mint_hs256_jwt(
        "user1",
        "student",
        secret,
        iss="ai-sandbox-portal",
        aud="vllm-api",
        ttl_sec=3600,
        extra_claims={"sun": "user1"},
    )


def _build_probe_manifest(
    pod_name: str,
    workload_ns: str,
    run_id: str,
    token: str,
    smoke_json: str,
    collab_txt: str,
) -> str:
    """Render the YAML manifest for the student golden-path probe pod.

    Args:
        pod_name: Name for the ephemeral probe pod.
        workload_ns: Namespace hosting student workloads.
        run_id: Unique identifier for isolating run artifacts.
        token: Signed inference JWT injected into the container.
        smoke_json: Output path for the smoke verification JSON file.
        collab_txt: Output path for the collaboration permissions test file.

    Returns:
        YAML manifest string ready for `kubectl apply -f -`.
    """
    script_json = json.dumps(_STUDENT_PROBE_SCRIPT)
    return f"""apiVersion: v1
kind: Pod
metadata:
  name: {pod_name}
  namespace: {workload_ns}
  labels:
    app.kubernetes.io/name: student-golden-path-probe
    app.kubernetes.io/component: interactive-session
spec:
  restartPolicy: Never
  securityContext:
    runAsUser: 1001
    runAsGroup: 2001
    supplementalGroups: [1001]
    fsGroup: 2001
  tolerations:
  - key: "slinky.slurm.net/managed-node"
    operator: "Exists"
    effect: "NoExecute"
  volumes:
  - name: storage-volume
    persistentVolumeClaim:
      claimName: slinky-storage-pvc
  containers:
  - name: student-probe
    image: interactive-jupyter:latest
    imagePullPolicy: IfNotPresent
    volumeMounts:
    - name: storage-volume
      mountPath: {PROJECT_DIR}
      subPath: projects/project1
      readOnly: false
    - name: storage-volume
      mountPath: /mnt/storage/scratch
      subPath: scratch
      readOnly: false
    - name: storage-volume
      mountPath: /mnt/storage/datasets
      subPath: datasets
      readOnly: true
    - name: storage-volume
      mountPath: /mnt/storage/models
      subPath: models
      readOnly: true
    - name: storage-volume
      mountPath: /var/lib/extrausers
      subPath: common/etc
      readOnly: true
    env:
    - name: SANDBOX_INFERENCE_TOKEN
      value: {json.dumps(token)}
    - name: MLFLOW_TRACKING_URI
      value: "http://mlflow.services.svc.cluster.local:5000"
    - name: TMPDIR
      value: "/mnt/storage/scratch"
    - name: RUN_ID
      value: {json.dumps(run_id)}
    - name: SMOKE_JSON
      value: {json.dumps(smoke_json)}
    - name: COLLAB_TXT
      value: {json.dumps(collab_txt)}
    command: ["python3", "-c", {script_json}]
"""


def _apply_manifest(kubeconfig: str | None, manifest: str) -> None:
    """Apply a YAML manifest via `kubectl apply -f -`.

    Args:
        kubeconfig: Optional kubeconfig path override.
        manifest: Raw YAML manifest text sent on stdin.

    Raises:
        RuntimeError: If `kubectl apply` exits with a non-zero status code.
    """
    import os

    env = dict(os.environ)
    if kubeconfig:
        env["KUBECONFIG"] = kubeconfig
    proc = subprocess.run(
        ["kubectl", "apply", "-f", "-"],
        input=manifest,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"kubectl apply failed: {proc.stderr.strip()}")


def _wait_for_pod_succeeded(
    kube: KubeClient, namespace: str, pod_name: str, timeout: float = 90.0
) -> None:
    """Poll until a pod reaches Succeeded, failing with logs on Failed or timeout.

    Args:
        kube: Kubernetes CLI client.
        namespace: Target namespace.
        pod_name: Pod metadata name.
        timeout: Maximum wait duration in seconds.
    """
    deadline = time.monotonic() + timeout
    phase = "Unknown"
    while time.monotonic() < deadline:
        pod = kube.get_json("pod", pod_name, namespace=namespace)
        phase = str(pod.get("status", {}).get("phase", "Unknown"))
        if phase == "Succeeded":
            return
        if phase == "Failed":
            logs = kube.run(["logs", pod_name, "-n", namespace], check=False).stdout
            pytest.fail(f"Student probe pod {pod_name} failed.\nLogs:\n{logs}")
        time.sleep(2)
    logs = kube.run(["logs", pod_name, "-n", namespace], check=False).stdout
    pytest.fail(f"Student probe pod {pod_name} timed out (phase={phase}).\nLogs:\n{logs}")


def test_student_golden_path_end_to_end(kube: KubeClient, cluster_cfg: ClusterConfig) -> None:
    """Verify the full student workflow from VFS isolation through inference, MLflow, and GPU.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    if cluster_cfg.gpu_maintenance:
        pytest.skip("CLUSTER_GPU_MAINTENANCE=true — central inference unavailable for golden path.")

    run_id = uuid.uuid4().hex[:8]
    probe_pod = f"student-golden-path-{run_id}"
    smoke_json = f"{PROJECT_DIR}/smoke_output_{run_id}.json"
    collab_txt = f"{PROJECT_DIR}/team_collab_{run_id}.txt"
    gpu_log = f"{PROJECT_DIR}/smoke_gpu_{run_id}.out"
    job_name = f"smoke-gpu-{run_id}"

    try:
        token = _mint_student_token(kube, cluster_cfg.slurm_ns)
        manifest = _build_probe_manifest(
            probe_pod, cluster_cfg.workload_ns, run_id, token, smoke_json, collab_txt
        )
        _apply_manifest(cluster_cfg.kubeconfig, manifest)
        _wait_for_pod_succeeded(kube, cluster_cfg.workload_ns, probe_pod)
        probe_logs = kube.run(["logs", probe_pod, "-n", cluster_cfg.workload_ns]).stdout
        assert "STUDENT_GOLDEN_PATH_OK" in probe_logs

        # Team collaboration permissions (mode 2770): user2 allowed, user3 denied.
        groups_proc = kube.exec(
            SLURMD_GPU_POD,
            ["id", "-G", "user2"],
            namespace=cluster_cfg.slurm_ns,
            container="slurmd",
        )
        assert "2001" in groups_proc.stdout.split(), "user2 must belong to project1 (GID 2001)."

        kube.exec(
            SLURMD_GPU_POD,
            [
                "su",
                "-g",
                "project1",
                "-s",
                "/bin/bash",
                "user2",
                "-c",
                f"echo 'user2 collaborator edit ok' >> {collab_txt}",
            ],
            namespace=cluster_cfg.slurm_ns,
            container="slurmd",
        )
        denied = kube.exec(
            SLURMD_GPU_POD,
            ["su", "-s", "/bin/bash", "user3", "-c", f"cat {collab_txt}"],
            namespace=cluster_cfg.slurm_ns,
            container="slurmd",
            check=False,
        )
        assert denied.returncode != 0, "Unauthorized user3 was able to read project1 file."

        # Batch GPU job via Slurm + Apptainer on RTX 3060 Ti (batch-gpu partition).
        sbatch_cmd = (
            f"sbatch --partition=batch-gpu --gres=gpu:1 --job-name={job_name} "
            f"-o {gpu_log} --wait "
            "--wrap='apptainer exec --nv /mnt/storage/common/software/python.sif nvidia-smi'"
        )
        kube.exec(
            SLURMD_GPU_POD,
            ["su", "-s", "/bin/bash", "user1", "-c", sbatch_cmd],
            namespace=cluster_cfg.slurm_ns,
            container="slurmd",
            timeout=180.0,
        )
        log_out = kube.exec(
            SLURMD_GPU_POD, ["cat", gpu_log], namespace=cluster_cfg.slurm_ns, container="slurmd"
        ).stdout
        assert "NVIDIA GeForce RTX 3060 Ti" in log_out, (
            f"Expected RTX 3060 Ti in batch-gpu job output, got:\n{log_out}"
        )

        # Dual-GPU zero-yield invariant: L40 central inference services stayed Ready.
        for resource in ("deploy/vllm-smart", "deploy/vllm-fast"):
            kube.run(
                ["rollout", "status", resource, "-n", cluster_cfg.services_ns, "--timeout=60s"],
                timeout=70.0,
            )
    finally:
        with suppress(Exception):
            kube.delete("pod", probe_pod, namespace=cluster_cfg.workload_ns, wait=False)
        with suppress(Exception):
            kube.exec(
                SLURMD_GPU_POD,
                ["scancel", f"--name={job_name}"],
                namespace=cluster_cfg.slurm_ns,
                container="slurmd",
                check=False,
            )
        with suppress(Exception):
            kube.exec(
                SLURMD_GPU_POD,
                ["rm", "-f", smoke_json, collab_txt, gpu_log],
                namespace=cluster_cfg.slurm_ns,
                container="slurmd",
                check=False,
            )
