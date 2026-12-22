# Student Activity Monitoring & Acceptable Use Notice (AI Sandbox)

> **Audience:** Students and course participants using interactive AI Sandbox workspaces (`WP15` onboarding reference).

## Scope of Monitoring

To protect shared university compute infrastructure and support academic security investigations, the AI Sandbox platform records kernel-level and platform audit telemetry strictly for interactive student sessions running in the **`workload`** namespace (JupyterLab, VS Code, and Bash pods on CPU and GPU nodes):

- **Process Execution (`execve`):** Executed binary path, command-line arguments, container/pod identity, user label, and numeric UID (captured at the kernel boundary regardless of shell history settings).
- **Outbound Network Connections (`tcp_connect`):** Destination IP addresses and ports initiated from `workload` pods.
- **Sensitive System File Probes:** Attempts to open sensitive host/system paths (such as `/etc/shadow`, `/etc/sudoers`, or `/proc/1/root`).
- **Platform & API Audit Events:** Portal authentication, workspace launch, and HTTP access metadata (with query-parameter secrets and auth tokens automatically redacted).

## Observe-Only Posture

Kernel telemetry is deployed in **strictly observe-only mode**. The monitoring agent does not terminate, block, or alter student processes; standard Kubernetes RBAC, non-root execution, storage isolation, and NetworkPolicies enforce platform boundaries.

## Retention & Access Control

- **Retention Period:** Forensic and platform logs are retained for **180 days** (covering a full academic semester) before automatic expiration.
- **Admin-Only Forensic Access:** Raw telemetry and the Grafana Student Activity & Security Forensics dashboard are restricted to **admin-only forensic access** by authorized platform administrators. Students and instructors do not have access to other users' forensic logs.
- **Acceptable Use:** By launching an interactive workspace on AI Sandbox, you acknowledge this monitoring scope and agree to use platform resources strictly for authorized coursework and research.
