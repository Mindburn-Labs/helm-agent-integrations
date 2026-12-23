# helm-agent-integrations

HELM-compatible integration examples and adapters. Public repository. HELM
conformance, verdict and receipt semantics and EvidencePack verification belong to
`helm-ai-kernel`, not here.

- Keep adapters thin: normalize a framework tool call, submit a HELM preflight,
  dispatch only on `ALLOW`, and return decision and receipt metadata.
- Every demo shows at least one path that does not dispatch: `DENY` or `ESCALATE`.
- Sample receipts and EvidencePacks come from `scripts/generate_samples.py`; never
  edit them by hand.
- Claim no partnership, certification, endorsement or conformance without a
  source-owned artifact that proves it. Write "HELM-compatible example" or
  "optional HELM boundary", not "official integration", unless the upstream project
  accepts it.
- RLM demos are examples only and stay behind HELM wrappers. Claim no
  certification, conformance or production trust from demo artifacts.

`make check` is the gate (`ci / gate`). CI then runs `make workers-conformance`,
which needs Docker: the worker conformance kit (`workers/conformance`) against every
worker image on an isolated network. Run it before a PR that touches `workers/`.
Checks that need no network: `python3 scripts/generate_samples.py --check`,
`python3 scripts/verify_samples.py` and
`python3 -m unittest discover packages/python/helm_tool_wrapper/tests`.

Merge only on a green `ci / gate`. Never bypass a check, force-push or delete `main`, or
move a published tag or package version.
