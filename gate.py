"""Human approval gate — the ``pre_tool_call`` hook (catalog review 2026-11-10).

The maintainer review of the submission pin asked for two things this module
implements (blockers 2 and 3 of that review):

  * a human gate on ``architect_commit`` and on every non-GET ``api_call``,
    registered as a ``pre_tool_call`` hook returning
    ``{"action": "approve", "message": "<method> <host><path>", "rule_key": ...}``
    instead of the model-set ``confirm`` flag that used to stand in for approval;
  * a clean refusal of non-GET calls and commits inside cron runs, using
    ``ctx.current_cron_execution()`` (verified API, v0.22.0+: the scheduler binds
    ``cron.execution_identity.CronExecution`` for the fire; a delegated child
    reads ``None``).

Two halves, and the handlers refuse without both:

  * ``pre_tool_call`` — the hook. Inside a cron execution it BLOCKS; otherwise it
    records a single-use *gate ticket* for this exact (tool, manifest slug,
    endpoint id) and asks the host to escalate to the human approval gate.
  * ``consume_ticket`` — called by the handlers right before they write an active
    manifest or send a non-GET request. No ticket means the host gate did not run
    for this call (hook not wired, non-agent dispatch path), so the handler
    refuses instead of executing on a model's word. The model cannot mint a
    ticket: only this process can, only from the hook, and only once per call.

The ticket is keyed on the endpoint the model already had to address, never on
free-form model text, expires after ``TICKET_TTL_S`` and is consumed once. Both
host dispatch paths (sequential CLI and concurrent) run ``pre_tool_call`` before
the handler, so repeating the same destructive call asks the human again.
"""
from __future__ import annotations

import threading
import time
import urllib.parse
from pathlib import Path

from plugins.plugin_storage import plugin_data_dir

try:  # package submodule (how Hermes loads a directory plugin), flat for the repo
    from .digest import slugify
    from .digest import Digest
    from .executor import find_endpoint
except ImportError:  # pragma: no cover - flat import mode of this repo/tests
    from digest import Digest, slugify  # type: ignore
    from executor import find_endpoint  # type: ignore

PLUGIN_ID = "api-architect"
TICKET_TTL_S = 180.0  # an approval older than this is stale: ask again

_ctx = None  # set at register(); only cron identity is needed here
_TICKETS: dict = {}
_LOCK = threading.Lock()


def set_context(ctx) -> None:
    """Bind the plugin context (``register()``). The hook keeps no other state."""
    global _ctx
    _ctx = ctx


def _manifests_dir() -> Path:
    return plugin_data_dir(PLUGIN_ID) / "manifests"


def cron_execution():
    """The cron run executing now (``CronExecution``), else ``None``.

    Fail-safe read: a host without the attribute (older than the declared floor,
    or a bare test host) reports ``None``, and the approval gate itself still
    fails closed on any non-interactive path.
    """
    if _ctx is None:
        return None
    try:
        return _ctx.current_cron_execution()
    except Exception:
        return None


def _host_of(base_url: str) -> str:
    try:
        return (urllib.parse.urlsplit(base_url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _ticket_key(tool: str, slug: str, endpoint_id: str = "") -> str:
    return "{}|{}|{}".format(tool, slug, endpoint_id)


def record_ticket(tool: str, slug: str, endpoint_id: str = "", tool_call_id: str = "") -> None:
    """Issue one single-use ticket for (tool, slug, endpoint). Called by the hook.

    Buckets are lists: parallel tool calls to the same endpoint each get their own
    hook fire and therefore their own ticket, and each handler spends exactly one.
    """
    key = _ticket_key(tool, slug, endpoint_id)
    expires = time.monotonic() + TICKET_TTL_S
    now = time.monotonic()
    with _LOCK:
        for stale in [k for k, bucket in _TICKETS.items() if not [e for e in bucket if e[0] > now]]:
            _TICKETS.pop(stale, None)
        _TICKETS.setdefault(key, []).append((expires, str(tool_call_id or "")))


def consume_ticket(tool: str, slug: str, endpoint_id: str = "", tool_call_id: str = "") -> bool:
    """True when the hook cleared this exact call; the ticket is then spent."""
    key = _ticket_key(tool, slug, endpoint_id)
    now = time.monotonic()
    with _LOCK:
        bucket = [entry for entry in _TICKETS.get(key, []) if entry[0] > now]
        if not bucket:
            _TICKETS.pop(key, None)
            return False
        pick = None
        for index, (_expires, bound) in enumerate(bucket):
            if bound and tool_call_id and bound == str(tool_call_id):
                pick = bucket.pop(index)
                break
        if pick is None:
            pick = bucket.pop(0)  # same endpoint, same TTL window: spend the oldest
        if bucket:
            _TICKETS[key] = bucket
        else:
            _TICKETS.pop(key, None)
    return True


def reset_tickets() -> None:
    """Drop every pending ticket (tests; nothing in production calls this)."""
    with _LOCK:
        _TICKETS.clear()


# --------------------------------------------------------------------------- #
# the hook
# --------------------------------------------------------------------------- #
def pre_tool_call(*_args, **kwargs):
    """``pre_tool_call`` callback: approve-gate commits and non-GET calls.

    Returns ``{"action": "approve", ...}`` (host escalates to the human),
    ``{"action": "block", ...}`` inside cron, or ``None`` for everything else —
    including calls the handler will refuse anyway (unknown API/endpoint).
    Never raises: a plugin hook must not break the host dispatch chain.
    """
    try:
        tool = str(kwargs.get("tool_name") or "")
        raw_args = kwargs.get("args")
        args = raw_args if isinstance(raw_args, dict) else {}
        tool_call_id = str(kwargs.get("tool_call_id") or "")
        if tool == "architect_commit":
            return _commit_directive(args, tool_call_id)
        if tool == "api_call":
            return _call_directive(args, tool_call_id)
    except Exception:  # noqa: BLE001 - hook failures must never block dispatch
        return None
    return None


def _call_directive(args: dict, tool_call_id: str):
    slug = slugify(str(args.get("api_name") or ""))
    if slug in ("", "api"):
        return None
    manifest = _load_active(slug)
    if manifest is None:
        return None
    endpoint = find_endpoint(manifest, str(args.get("endpoint") or ""))
    if endpoint is None:
        return None
    method = (endpoint.method or "").upper()
    if method == "GET":
        return None  # reads are not gated
    endpoint_id = endpoint.id or (method + " " + endpoint.path)
    cron = cron_execution()
    if cron is not None:
        return {
            "action": "block",
            "message": (
                "api-architect: '{} {} {}' is a non-GET call and this session is a cron run "
                "({}); non-GET calls never fire unattended. Nothing was sent — run it in an "
                "interactive session if you want it to happen.".format(method, _host_of(manifest.base_url), endpoint.path, cron_label(cron))
            ),
        }
    record_ticket("api_call", slug, endpoint_id, tool_call_id)
    host = _host_of(manifest.base_url)
    return {
        "action": "approve",
        "message": "api_call {} {}{} — non-GET request against '{}'".format(
            method, host, endpoint.path, slug
        ),
        "rule_key": "api-architect:nonget:" + (host or slug),
    }


def _commit_directive(args: dict, tool_call_id: str):
    slug = slugify(str(args.get("api_name") or ""))
    if slug in ("", "api"):
        return None
    draft = _manifests_dir() / "{}.draft.json".format(slug)
    if not draft.exists():
        return None  # nothing to activate: the handler answers with the known list
    cron = cron_execution()
    if cron is not None:
        return {
            "action": "block",
            "message": (
                "api-architect: architect_commit '{}' inside a cron run ({}); activating an API "
                "is an owner decision and never happens unattended. The draft is still on disk — "
                "commit it from an interactive session.".format(slug, cron_label(cron))
            ),
        }
    record_ticket("architect_commit", slug, "", tool_call_id)
    return {
        "action": "approve",
        "message": "architect_commit {} — {}".format(slug, _describe_draft(slug, draft)),
        "rule_key": "api-architect:commit:" + slug,
    }


def _describe_draft(slug: str, draft: Path) -> str:
    """One human-readable line: endpoints + host being activated (best effort)."""
    try:
        manifest = Digest.from_json(draft.read_text(encoding="utf-8"))
        replaced = (_manifests_dir() / "{}.json".format(slug)).exists()
        binding = manifest.auth.secret_binding or "none"
        return "activate {} endpoint(s) on {} for '{}' (auth: {}, slot {}){}".format(
            len(manifest.endpoints),
            _host_of(manifest.base_url) or "(no host)",
            slug,
            manifest.auth.type,
            binding,
            " — REPLACES the active manifest" if replaced else "",
        )
    except Exception:  # noqa: BLE001 - a broken draft still deserves the gate
        return "activate the draft manifest for '{}'".format(slug)


def cron_label(cron) -> str:
    job = getattr(cron, "job_name", "") or getattr(cron, "job_id", "") or "cron"
    return "job '{}'".format(job)


def _load_active(slug: str):
    path = _manifests_dir() / "{}.json".format(slug)
    if not path.exists():
        return None
    try:
        manifest = Digest.from_json(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - corrupt manifest is data; the handler reports it
        return None
    return manifest
