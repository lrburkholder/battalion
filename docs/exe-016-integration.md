# EXE-016 integration evidence

Observed on 2026-12-17 for [ExecIt issue 16](https://github.com/lrburkholder/ExecIt/issues/16).
The Battalion base is [c2a2a0ac03bf0fcd4c15d3c7e51f55e5cd86d699](https://github.com/lrburkholder/battalion/tree/c2a2a0ac03bf0fcd4c15d3c7e51f55e5cd86d699).
The integration runs in Battalion. No changes to the ExecIt checkout or published
package are required.

## Inspected boundaries

| Caller | Contract |
| --- | --- |
| `battalion/nodes/architect.py` and `driver.py` | Shared `call_llm` returns completion text for existing handoff and file parsers. Prompts, structural checks and scoped writes stay in the nodes. |
| `battalion/nodes/reviewer.py` and `refactorer.py` | Preserve review and no-change parsing, test authority and graph transitions. |
| `battalion/nodes/recon.py` | Same text and stream boundary. Recon keeps its own interpretation. |
| `battalion/tactician.py` via `application.py` | Pre-admission advice uses the same dispatcher. Requested and reported identity, missing usage and cost remain separate. |
| `battalion/setup.py` and `cli.py` | Explicit per-role transport, offline preflight, environment reference and one-token probe. LiteLLM retains provider detection and the FreeLLMAPI catalog path. |
| `battalion/graph.py`, `execution.py` and `state/models.py` | Keep role diversity, interrupt 5, budgeting, durable capture and recovery. Existing workers supervise Runs. |

## Deliberate differences

- LiteLLM remains the default. The pinned development wheel requires Python
  3.14 and cannot replace arbitrary routers or provider-specific parameters.
  The [operator guide](getting-started.md#execit-development-wheel) lists exact
  routes and the only native Ollama URL translation. Configuration selects
  the transport before dispatch. There is no fallback after a failure.
- ExecIt owns its deadline and retries. Setup requests one token with zero
  retries. Runtime allows at most `max_retries` additional attempts after
  verified pre-send failure. The former broad retry loop, injected completion
  callable and custom backoff apply only to the LiteLLM path.
- [ADR-0024](adrs/adr0024.md#exe-016-branch-amendment) retains application
  policy. Even sourced classification cannot make dev0 enforce locality or
  zero spend. Both mandatory policies reject ExecIt before graph execution.
- [ADR-0017](adrs/adr0017.md#exe-016-branch-amendment) covers schema 1.10.
  A started logical request produces one observation with its attempt count.
  Failed calls can contribute partial usage. ExecIt exposes no monetary or
  router evidence. No price lookup, fabricated zero or inferred route is used.
  Only text enters parsers. Reasoning and text remain ordered observations.

## Installed environment

Windows 11 x64, CPython 3.14.6. Local wheel `execit-0.1.0.dev0-py3-none-any.whl`,
SHA-256 `894dc4b00973bb7f03648a874d0cb531429b24b456e43edd34fd8802261fe6f7`.
The release metadata was local to the ExecIt checkout based on `88e275e`.
The wheel hash identifies the tested build. The committed version at that
revision alone is older.

Installed versions were Pydantic AI Slim 2.79.0, OpenAI 3.65.0, HTTPX2 and
HTTPCore2 2.18.0, LiteLLM 1.114.0, Pydantic 2.14.4, LangGraph 1.3.4 and
pytest 9.2.0. LiteLLM 1.98.0 required OpenAI below 3 in the original
environment. The extra raises the LiteLLM minimum for this combination.

To reproduce from a clean Python 3.14 environment with the candidate wheel
available in the adjacent checkout, run the following from Battalion.

```powershell
python -m pip install -e ".[dev,execit]" ../ExecIt/dist/execit-0.1.0.dev0-py3-none-any.whl
python -m pip check
$env:LITELLM_LOCAL_MODEL_COST_MAP = "True"
python -m pytest tests/test_execit_client.py -q
python -m pytest tests/ -q -rs
```

## Results

- **Installed and synthetic.** `pip check` passed. The SDK and ExecIt adapter
  ran against scripted HTTPX2 responses with synthetic credentials. Both
  modes covered OpenAI, Groq `openai/gpt-oss-20b` and Ollama `qwen2.5:0.5b`,
  `qwen3.5:4b` and `qwen3.5:9b`. Cases included keyless headers, credential
  rotation, ordered reasoning and content, usage, interrupted and failed
  requests, pre-send retry and a real Architect infrastructure pause. The
  retry test uses dev0's internal before-send marker. The HTTP double depends
  on the pinned adapter's HTTPX2 transport construction.
- **Local inference.** Ollama 0.40.23 served the installed `qwen2.5:0.5b`
  digest `a8b0c51577010a279d933d14c2a8ab4b268079d44c5c8830c0a93900f1827c67`.
  The native `ollama_chat/` mapping passed the one-token connectivity check.
  For a synthetic request to reply with the word blue, ordinary and streamed
  calls each returned five characters and reported 36 input and 3 output
  tokens with unknown cost. Two stream events reconstructed the answer.
  The other two tags were absent locally.
- **Hosted authentication.** No live hosted requests or paid inference.
  Groq authentication remains tracked by [EXE-032](https://github.com/lrburkholder/ExecIt/issues/32).
  These checks do not establish hosted availability, billing or role quality.
- **Compatibility.** The original environment with LiteLLM 1.98.0 and no
  ExecIt passed 115 focused tests. The optional installed-adapter module
  skipped. The standard CI matrix does not install the unpublished wheel.
- **Regression.** 1,431 passed, 21 skipped and 13 Pydantic warnings about
  `ReadOnly` TypedDict fields, in 227.92 seconds. All 23 installed ExecIt
  cases passed, also on a separate rerun after installing the final extra.
  Thirteen skips require Windows symlink privileges. The remaining skips
  were PySide6 imports. Rerunning the affected modules and recovery cases
  offscreen with PySide6 6.10.1 in the original environment passed 28 tests.
- **Documentation.** GitHub status validation passed. Pages staging produced
  76 files. The guide example passed offline diversity and target checks.
