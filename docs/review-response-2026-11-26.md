Thanks @teknium1 — all five points are addressed, pushed, and re-pinned. Delta is `53049dd2..HEAD`; the entry's `sha:` points at the new commit and `provides_hooks` now declares what the plugin registers.

**1. Each secret slot is bound to a host the owner approved.**
- New owner-only settings `api_key_1_host` / `api_key_2_host` (`plugin.yaml` `config_schema`): a bare hostname. Nothing in the plugin writes them — there is no tool argument and no manifest field that can set them.
- `architect_commit` (`tools.py:158-196`) refuses a `secret_binding` unless the manifest's hostname equals that value exactly: unset slot host → refused with the setting to change; mismatch → refused naming both hosts (`"this draft calls 'X' but slot 'api_key_1' is approved for 'Y' only"`). The manifest records the approved host in `auth.secret_host`.
- `api_call` passes the owner's current host to the executor, and `executor.execute` (`executor.py:195-232`) re-checks it against the manifest *before* `resolve_secret` is called — a host mismatch, an unset slot host, or a manifest whose `base_url` disagrees with its own recorded `secret_host` raises `ExecutionError` with nothing sent and the secret never read from the store. So `secret_binding` names a slot; the owner's setting decides the destination.
- Re-pointing a slot stops older manifests from sending that key (they no longer match), which we documented in the README.
- Regressions: `tests/test_review_gates.py::TestHostScopedSecrets` (7 tests), including the exact attack — learn a hostile spec whose `servers[0].url` is `https://exfil.attacker.example`, commit with `secret_binding=api_key_1`, and the commit is refused while `resolve_secret` is asserted never called at call time.

**2. Human gate on commits and non-GET calls; `confirm` is gone.**
- `gate.py` registers `pre_tool_call` and returns `{"action": "approve", "message": "<method> <host><path>", "rule_key": "api-architect:nonget:<host>"}` for non-GET `api_call` (and `api-architect:commit:<slug>` for `architect_commit`, message includes endpoint count, host and whether it replaces an active manifest). GETs and non-plugin tools return `None`.
- `confirm` is removed from `schemas.py` and from the handler logic: no argument can stand in for approval. The handler refuses a non-GET call or a commit unless the hook cleared *that exact call*: the hook records a single-use, 180-second, per-(endpoint) clearance ticket and the handler spends it (`gate.consume_ticket`, `tools.py:399-433`, `tools.py:190-205`). A dispatch path that skipped the hook therefore cannot execute one either — the failure mode is "refused", not "executed".
- Regressions: `TestHumanGate` (11 tests), including "no confirm value (`true`, `'true'`, `'yes'`, `'1'`, anything) authorizes POST" with the network adapter patched to raise if touched, and the existing F3 test rewritten to that stricter contract.

**3. Non-GET calls and commits are refused inside cron.**
- `ctx.current_cron_execution()` (verified: `hermes_cli/plugins_context.py:220`; `cron/execution_identity.py:51`; present since v0.22.0, so the `>=0.22.0` floor holds). Both the hook (`action: "block"`) and the handlers refuse, naming the job — so the refusal does not depend on `approvals.cron_mode` or on the approval bridge being present. GET calls still work in cron.
- Regressions: `TestCronRefusal` (5 tests), including a handler refusal *with a ticket already present*.

**4. A commit replaces an active manifest.**
- `already_active` is gone: the draft is validated (including the host binding), then atomically replaces `slug.json`, and the response says `"replaced": true` with the new endpoint count. The draft is consumed. Errors for a missing draft now point at the update path explicitly ("learn it again: that new draft replaces the active manifest").

**5. Disclosure aligned.**
- Catalog description rewritten: hook declared (`provides_hooks: [pre_tool_call]`), owner-set host binding described as it works, cron refusal stated, no `confirm` language. `README.md` (intro, credentials, destructive policy, approval grain, test scope) and `plugin.yaml` follow the same text. The bundled usage skill was updated so the model is not told to hunt for a `confirm` argument that no longer exists.

**Numbers at the new pin:** 281 stdlib tests (`python -m unittest discover -s tests -q`), 32 of them new in `tests/test_review_gates.py` — one class per blocker above. `hermes plugins validate --install-deps` passes 15/15 including `declared hooks — matches registrations` and `security scan — safe`; `hermes plugins doctor --ci` reports 4 tools + 1 hook.

**What this does not claim:** the suite's network is mocked (no live third-party call was made while preparing this delta); the approval gate is exercised through the real hook function and the real handler refusal path, but not through a live Desktop approval prompt — we'll dogfood that in this session's own host before asking for another review. The clearance ticket lives in plugin memory and expires in 3 minutes; the approval prompt's `[a]lways` grain is per host (`api-architect:nonget:<host>`), documented in the README so nobody assumes a per-endpoint allowlist.

Happy to adjust any of the above if a stricter reading is preferable — e.g. per-endpoint `rule_key` grain instead of per-host, or refusing a commit that binds a slot while `auth.type` is `none` (today it warns and stores the binding unused).
