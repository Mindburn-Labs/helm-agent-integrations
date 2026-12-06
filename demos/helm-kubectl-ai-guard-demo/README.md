# HELM × kubectl-ai — governed cluster operations demo

> **Sample-only integration demo.** Not HELM conformance, not a certified
> connector, not a production trust anchor. The Kernel remains the source of
> truth for verdicts, receipts, and EvidencePack semantics.

[`kubectl-ai`](https://github.com/GoogleCloudPlatform/kubectl-ai) turns natural
language into live `kubectl` invocations. Its `kubectl` tool executes commands
through a shell, which means **PATH resolution decides what `kubectl` runs**.
When the shell resolves `kubectl` to this shim, enforce mode submits the command
to the configured Kernel before dispatch.

```text
kubectl-ai agent loop
    └─ "kubectl scale deploy/nginx --replicas=3"          (LLM-proposed)
        └─ PATH → kubectl-guard (this shim)
            ├─ parse + classify → read_only | mutating | destructive | exec_channel
            ├─ POST /api/v1/evaluate → ALLOW | DENY | ESCALATE (+ decision/receipt refs)
            ├─ ALLOW      → require refs, attempt exec, mirror attempt to JSONL
            ├─ ESCALATE   → block (exit 2); a retry with an approval ref is evaluated again
            ├─ DENY       → block (exit 1)
            └─ no verdict → block (fail-closed) in enforce mode
```

## Command classes

| Class | Verbs | Sample verdict |
| --- | --- | --- |
| `read_only` | get, describe, logs, top, api-resources, version, explain, diff, wait, rollout status/history, config view, auth can-i | `ALLOW` |
| `mutating` | apply, create, patch, replace, scale, annotate, label, set, expose, autoscale, run, taint, cordon, rollout restart/undo, certificate approve | `ESCALATE` (approval required) |
| `exec_channel` | exec, cp, attach, port-forward, proxy, debug | `ESCALATE` (approval required) |
| `destructive` | delete, drain | `DENY` |

Unknown verbs are treated as `mutating` (fail-safe). Only
`--dry-run=client` downgrades a mutation to `read_only`; server dry-run keeps
the original class because it reaches admission. The policy lives in
[`policies/policy.kubectl.governed.toml`](../../policies/policy.kubectl.governed.toml)
with its reference pack in
[`policies/reference/policy.kubectl.governed.json`](../../policies/reference/policy.kubectl.governed.json);
these are the demo defaults, not a recommended production posture — a real
deployment typically DENY-gates destructive verbs per namespace/context rather
than globally.

## Run the offline demo

From this directory, run the shim tests and the checked-in sample scenario:

```bash
./run.sh --safe
```

The harness checks the sample artifacts without a live Kernel or cluster. The
sample verifier resolves its reference pack from the integration repository root.
Kernel `serve --policy` resolves that path from the TOML file’s directory and
expects a runtime reference pack. The two sample files above belong to the
offline demo.

## Using the shim with a configured Kernel

Enforce mode needs a reachable Kernel evaluate endpoint, an API key for the
tenant, and a runtime policy for the requested actions. An `ALLOW` with decision
and receipt references permits the shim to invoke the configured `kubectl`.
An `ESCALATE` blocks the command. If the caller retries with an approval
reference, the Kernel evaluates the request again.

The repository’s [local Kernel preflight check](../../conformance/helm-76-local-kernel/README.md)
uses its own runtime policy and an in-process callback. Live Kubernetes dispatch
and its resulting cluster state require separate verification.

Non-authoritative dispatch-attempt records mirror to
`~/.helm/kubectl-guard/receipts.jsonl`
(`HELM_KUBECTL_GUARD_RECEIPTS` overrides). The shim sends a SHA-256 digest of
the exact argument vector for decision/approval binding, hashes approval refs
in the local mirror, requires decision and receipt references before ALLOW,
and removes HELM credentials before replacing itself with the real `kubectl`.

## With kubectl-ai

The shim applies to commands for which the agent’s shell resolves `kubectl`
to this executable. Clients that call the Kubernetes API directly use a
different dispatch path.

## Modes and failure behavior

- `HELM_KUBECTL_GUARD_MODE=enforce` (default): fail-closed. Kernel
  unreachable, HTTP error, timeout, or malformed verdict → command blocked.
- `HELM_KUBECTL_GUARD_MODE=observe` can dispatch when evaluation is unavailable.
  When the Kernel returns a verdict, the shim follows the same `ALLOW`, `DENY`
  and `ESCALATE` branches as enforce mode.

## What this demo does not do

- It does not parse or lint manifests (`-f` contents are not inspected).
- Its argument digest binds the command line, not mutable manifest contents;
  production connectors must bind the referenced bytes or immutable object.
- It does not replace RBAC; it adds a pre-dispatch authority layer in front of it.
- It does not cover `kubectl-ai`'s MCP-client tools or non-kubectl tools.
- It is not a certification of kubectl-ai. Third-party review of kubectl-ai
  itself is a separate estate pipeline.
