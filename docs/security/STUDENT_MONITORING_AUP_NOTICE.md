# Student Activity Monitoring & Acceptable Use Notice (AI Sandbox)

> **Audience:** Students and course participants using interactive AI Sandbox workspaces (`WP15` onboarding reference).

## Scope of Monitoring

To protect shared university compute infrastructure and support academic security investigations, the AI Sandbox platform records kernel-level and platform audit telemetry strictly for interactive student sessions running in the **`workload`** namespace (JupyterLab, VS Code, and Bash pods on CPU and GPU nodes):

- **Process Execution (`execve`):** Executed binary path, command-line arguments, container/pod identity, user label, and numeric UID (captured at the kernel boundary regardless of shell history settings).
- **Outbound Network Connections (`tcp_connect`):** Destination IP addresses and ports initiated from `workload` pods.
- **Sensitive System File Probes:** Attempts to open sensitive host/system paths (such as `/etc/shadow`, `/etc/sudoers`, or `/proc/1/root`).
- **Platform & API Audit Events:** Portal authentication, workspace launch, and HTTP access metadata (with query-parameter secrets and auth tokens automatically redacted).
- **Shared LLM Gateway Interaction Telemetry (LiteLLM):** Requests sent through the shared university LLM gateway (`/v1` via LiteLLM) are logged asynchronously in **observe-only mode** (prompts, responses, model metadata, latency, and automated rule-based safety/error flags) to support platform reliability, quota troubleshooting, and academic security investigations. Before storage, an automated regex scrubber redacts common secret and PII patterns (API keys, Bearer/JWT tokens, email addresses, phone numbers, and 13-digit Thai National IDs) on a copy of the payload without altering live inference.

## Observe-Only Posture

Kernel telemetry and shared LLM gateway logging are deployed in **strictly observe-only mode**. Monitoring agents do not terminate, block, or alter student processes or LLM responses; standard Kubernetes RBAC, non-root execution, storage isolation, and NetworkPolicies enforce platform boundaries.

## Data Hygiene Guidance for Shared LLM Use

Automated regex redaction is a best-effort safeguard and cannot detect every domain-specific or unstructured personal identifier. Students and researchers **should not submit sensitive real personal, medical, financial, or confidential data** to the shared LLM gateway. When working with datasets that contain sensitive fields, apply your own **data masking or Named Entity Recognition (NER)** preprocessing pipeline before calling the shared LLM API.

## Retention & Access Control

- **Retention Period:** Forensic logs, platform audit logs, and shared LLM interaction traces are retained for up to **180 days** (covering a full academic semester) or until automated storage-cap pruning triggers, whichever comes first.
- **Admin-Only Forensic Access:** Raw kernel telemetry, the Grafana Student Activity & Security Forensics dashboard, and the Arize Phoenix LLM analytics interface are restricted to **admin-only access** by authorized platform administrators. Students and instructors do not have access to other users' forensic logs or LLM prompt traces.
- **Acceptable Use:** By launching an interactive workspace or calling the shared LLM gateway on AI Sandbox, you acknowledge this monitoring scope and agree to use platform resources strictly for authorized coursework and research.
