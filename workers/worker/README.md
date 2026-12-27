# HELM worker

One small loop that runs any organization. It speaks Anthropic Messages, OpenAI Responses and
OpenAI Chat Completions, and its only tools are the ones the HELM gateway lists and the episode allows. It holds no provider key.
How to run an organization is not in this image: the control plane sends it as the `instructions` of the seat. Each
session except an evaluation writes the SHA-256 of that text into the task stream, so a result can be traced to the exact
words. Do not send that text to the seat of an evaluator: the worker does not filter it.

| File | What |
| --- | --- |
| `helm_worker/engine.py` | The loop, the hard stops and the retries. |
| `helm_worker/tools.py` | The client of the HELM tool server. |
| `helm_worker/models.py` | The three APIs: the request, the stream, the turn that goes back. |

## What it guarantees

- Calls go out one at a time and in order. When the contract says stop, the rest of the batch is not sent.
- Only a whole answer is acted on. No call of a refused or cut-off answer leaves the worker, and none with
  malformed arguments.
- Over Chat Completions the worker sends the output limit as `max_tokens`, so a model that takes only
  `max_completion_tokens` refuses the call. It never sends reasoning text back, because the gateway refuses
  that member. A model that needs its reasoning back must use another API.
- When the answer to a tool call is lost, the worker sends the same request again, because the gateway
  answers a repeat inside one episode with the original attempt. If that fails too, the outcome is open
  (`EFFECT_OUTCOME_PENDING`), never "nothing happened", and no later failure, refusal or deadline hides it.
  Do not point this worker at another tool server.
- Only a tool that the gateway lists as both read-only and idempotent is no act. A tool that waits for events
  must give the same event until it is acknowledged, or carry no such hint.
- The tool answers of one turn bring the model 60,000 characters. After that each answer still brings 2,000, so 50 calls,
  the most in one answer of the model, bring about 160,000. The model is told how many were cut and what the status
  was. The outcome rules read the whole answer first. When a request is larger than 200,000 bytes, the session gets
  five more turns.
- An answer of the tool server over 8 MiB is not read. For an act that means an open outcome. One try of a call has 330 seconds.
- The state of an act comes from the structured answer. Without one, an act is open when any part of the text
  names an open state.
  The text of a read is what somebody wrote, so no word in it is a state.
- A session has at most 60 turns. The control plane sets its deadline, and the gateway enforces its money.
  With five turns or two minutes left, the model is told once to write down what the next session needs.
- A provider that is down or busy is asked five more times in about a minute. One that asks for a longer
  pause gets it, for at most 30 seconds at a time. An answer that is lost on its way, that does
  not begin within 60 seconds, or that goes quiet for 2 minutes, is asked for once more only and at once, because
  the gateway holds its price. A ping or a comment is no part of an answer, so an answer of pings alone is left
  after 70 seconds. Once an answer has begun, they are a sign of life: a thought can come without its text. The
  second request waits through pings from its start, because a model can think for minutes before its first word. A whole answer has 10 minutes, a second request for it included. After that the episode ends with `MODEL_ERROR`
  and the control plane chooses the next route.
- The gateway reserves the price of the longest answer. When the money that is left does not cover it, the worker
  tells the model to report now and asks for half the length, down to 2,000 tokens. A call that is refused even
  then ends the episode with `BUDGET_EXCEEDED`.

It does not decide what is allowed. The gateway does. It has no memory either: a worker that dies leaves nothing,
and only the gateway's ledger says what left. With `open_outcomes: "settle"` a completed episode names an open act
only in its proposal mirror, so whoever sets it must read the ledger for open acts.

## Settings

`HELM_WORKER_EFFORT` in the worker's environment says how hard the model thinks: one lower-case word that the model
knows, such as `low` or `high`. The worker sends it as `output_config.effort` (Anthropic Messages), `reasoning.effort`
(OpenAI Responses) or `reasoning_effort` (Chat Completions). Without it the request has no such field, and the
provider's default applies. A value of another form, an empty one too, stops the worker at its start. A word that the
model does not know makes the provider refuse each call.

`HELM_WORKER_UNANSWERED_LEFT` is one digit: how many more model calls of this work may be sent and bring no answer.
The next one ends the episode with `MODEL_ERROR`, because the provider may charge for each. Without it there is no bound
beyond the one second try of each answer.

## Checks

```bash
PYTHONPATH=../contract/python:../runtime:. python3 -m unittest discover -s tests
make workers-conformance-helm-worker    # from the repository root, needs Docker
```
