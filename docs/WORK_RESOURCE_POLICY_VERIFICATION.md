# Resource policy verification — 2026-10-13

## Cause

The installed Codex runtime (`0.162.0-alpha.17.2`) returned four enabled Modore
hooks with `trustStatus: untrusted` from app-server `hooks/list`. Configuration
was present, but Codex skipped these hooks pending user review. The old status
only checked registration and recent receipts; it did not verify Codex trust.

Additional defects: the UI stored prefixed list IDs while lifecycle commands
used raw provider session IDs; UI connections were expiring usage leases;
begin-test did not honor the shared preference; acquire ignored an existing
session assignment; explicit claims could replace a saved target; and the
resource hook matched Bash only and guarded duplicate creation only.

## Evidence

- Python resource, lifecycle, CLI and deployment-tool regression suite:
  **121 passed, 8 subtests passed** after live-host follow-up. Inventories and device executors are fixtures.
- Native Swift request/decoding tests: **2 passed**. The production connection
  request is serialized as a bridge artifact for the Codex probe. Volume
  connections retain their existing usage-lease behavior.
- Actual installed Codex executor, temporary CODEX_HOME, offline Responses
  fixture, fake xcrun and fake MCP server: **passed**. The Swift app request's
  binding appears in the prompt context; only the assigned simulator's shell
  and MCP calls execute. Eight calls are denied before execution: wrong
  simulator, physical-device command, shell wrapper, local Python script,
  physical MCP, wrong-simulator MCP, wrong xcodebuild destination and pipe to sh.
- Native signed release app launched in review-only mode; its diagnosis button
  returned the account's untrusted state. The project picker saved an actual
  binding with the raw provider session ID. That persisted request, including
  its exact simulator ID, also passed the offline installed-Codex probe above.
  The final app also showed the saved-assignment label, and its disconnect
  action restored the original empty binding list.
  Only the temporary project path and fixture inventory fingerprint are mapped
  into the isolated environment. Device operations remain fake.
- No physical-device command or real simulator mutation is used in these tests.
- Changed resource UI localization and all three catalog format signatures pass.
  The repository-wide localization check still fails outside this change:
  HEAD already has 16 missing localization keys and 183 unlocalized UI literals.

Reproduce the native-to-Codex bridge on macOS (each probe output must be new):

```sh
MODORE_PROBE_REQUEST_OUTPUT=/tmp/modore-app-request.json \
  swift test --package-path macos/Modore --filter WorkResourcePolicyTests
python3 tests/run_codex_resource_probe.py /tmp/modore-resource-probe \
  --app-request /tmp/modore-app-request.json
python3 -m pytest -q tests/test_resource_policy.py tests/test_work_resources.py \
  tests/test_tool_reuse.py tests/test_modore_cli.py
```

## Current account boundary

The isolated probe explicitly vets its temporary hooks and uses Codex's
one-invocation trust bypass. It does not write account trust.

After the user reviewed the hooks on 2026-10-13, the installed runtime reported
all 12 enabled hooks as **trusted**: four Modore hooks and eight QuotaPie
lifecycle registrations. A separate legacy long-running-command guard remains
disabled. No hook trust was written by this task.

The current desktop conversation then received the production UserPromptSubmit
context, with a matching session/turn receipt. Normal tool execution (without
any trust bypass) accepted a harmless marker script, and the production
PreToolUse guard rejected both direct and shell-wrapped invocations carrying a
physical-device command token. The marker ran exactly once, on the allowed
control call. The script cannot access devices; neither rejected call invoked
a physical-device utility. This verifies prompt injection and shell enforcement
in the actual desktop host. This turn's Stop event has not yet occurred at the
time of recording; its prior lifecycle verification remains the fixture suite.

Live verification also exposed an overblocking bug: Python heredoc bodies were
parsed as shell tokens, so an apostrophe in harmless text caused a denial.
Heredoc bodies are now handled as input data, with interpreter bodies retained
for bounded device-code inspection. The actual desktop host accepted the same
benign heredoc after the fix and continued to deny the wrapped device-token
probe. Regression tests cover benign bodies, dangerous bodies and quoted
heredoc markers.

This policy inspects supported shell/MCP calls; it cannot prevent arbitrary
encoded or dynamically generated programs, edits to its own policy by an
unrestricted process, unrelated UI automation or a host that skips hooks.
OS-level confinement would be required for that stronger guarantee.
