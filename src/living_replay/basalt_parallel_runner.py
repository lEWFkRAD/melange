"""Pillar 2 — Melange + Basalt 12-Slot Parallel Counterfactual Runner & GSPO Exporter.

Fans out `k` concurrent counterfactual ghost forks from a `(parent_branch, checkpoint)`
in a hash-chained `TimelineStore`, dispatching each branch to an isolated Basalt TIR
session (`X-Basalt-TIR: kernel`, `X-Basalt-Scope: <scope>`, distinct `X-Basalt-Session`).

Invariants enforced:
  - Zero silent disk mutation: the target `repo` is NEVER mutated on disk; candidate
    patches are produced & verified strictly inside Basalt's shadow sandbox (or injected
    offline `caller_fn` in tests).
  - House rules (pins): every ghost branch inherits `house_rules.pins_on(store, parent_branch)`
    and is audited post-run via `edits.check_pins()`; pin-violating candidates can NEVER win.
  - Counterexample preservation: failed and pin-violating attempts are durably recorded in
    `TimelineStore` so they pair with verified winners into R3 counterfactual GSPO data.
  - Zero PII contamination: encrypted timelines (`store.crypto is not None`) and branches
    tagged `no_rsi_export=True` or `scope in ("accounting", "personal")` are never exported
    into training JSONL.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import edits, house_rules, runner
from .redaction import redact_text
from .store import TimelineStore

DEFAULT_STRATEGIES: tuple[str, ...] = (
    "minimal targeted fix — smallest surgical diff preserving all invariants",
    "root-cause analysis — trace upstream inputs and boundary conditions",
    "defensive guard — handle edge cases cleanly and verify with unit tests",
    "alternative control flow — simplify branching logic without side effects",
    "assertion-driven trace — inspect failing test assertions backwards to origin",
    "invariant-first — preserve all pinned house rules while resolving the failure",
    "state-isolation — check shared mutable state, ordering, and caching assumptions",
    "type-and-boundary check — audit numeric, None, empty, and off-by-one boundaries",
    "error-path hardening — verify exception handling and failure return values",
    "data-flow audit — trace input parsing through transformation to output",
    "interface-contract — verify caller/callee signatures and return invariants",
    "clean decomposition — isolate buggy helper and validate via deterministic tests",
)

NO_EXPORT_SCOPES = frozenset({"accounting", "personal"})

_DIFF_FENCE_RE = re.compile(r"```(?:diff|patch)\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)


@dataclass(frozen=True)
class GhostCandidate:
    branch: str
    temperature: float
    note: str
    verified: bool
    house_rule_violations: list[str] = field(default_factory=list)
    unified_diff: str = ""
    diff_lines: int = 0
    tir_hops: int = 0
    elapsed_s: float = 0.0
    fork_event_id: int = 0
    counterexample: str | None = None


def _count_diff_lines(unified_diff: str) -> int:
    """Count added/removed content lines in a unified diff (excluding +++ / --- headers)."""
    if not unified_diff or not unified_diff.strip():
        return 0
    count = 0
    for line in unified_diff.splitlines():
        if line.startswith(("+++", "---", "@@", "diff --git", "index ")):
            continue
        if line.startswith(("+", "-")):
            count += 1
    return count


def _extract_unified_diff(text: str) -> str:
    """Extract a unified diff block from model output or sandbox_diff output."""
    if not text:
        return ""
    m = _DIFF_FENCE_RE.search(text)
    if m:
        return m.group(1).strip()
    lines = text.splitlines()
    start: int | None = None
    for idx, line in enumerate(lines):
        if line.startswith("--- ") and idx + 1 < len(lines) and lines[idx + 1].startswith("+++ "):
            start = idx
            break
    if start is None:
        return ""
    collected: list[str] = []
    for line in lines[start:]:
        if line.startswith("```"):
            break
        if line.startswith(("diff ", "--- ", "+++ ", "@@ ", "+", "-", " ", "\\ ")):
            collected.append(line)
        elif collected and line.strip() == "":
            collected.append(line)
        elif collected:
            break
    return "\n".join(collected).strip()


def _diff_touched_files(unified_diff: str) -> set[str]:
    """Return normalized file paths touched by a unified diff."""
    touched: set[str] = set()
    for line in (unified_diff or "").splitlines():
        if line.startswith(("+++ ", "--- ")):
            raw = line[4:].strip().split("\t", 1)[0]
            if raw in ("/dev/null", ""):
                continue
            if raw.startswith(("a/", "b/")):
                raw = raw[2:]
            touched.add(raw)
    return touched


def _load_basalt_kernel_token() -> str:
    env_tok = os.environ.get("BASALT_KERNEL_TOKEN", "").strip()
    if env_tok:
        return env_tok
    for cand in (
        Path.home() / ".basalt" / "tir_kernel_token",
        Path.home() / ".modesty" / "basalt_kernel_token",
    ):
        try:
            if cand.is_file():
                tok = cand.read_text(encoding="utf-8").strip()
                if tok:
                    return tok
        except OSError:
            continue
    return ""


def _existing_branch_names(store: TimelineStore) -> set[str]:
    rows = store.db.execute("SELECT DISTINCT branch FROM events").fetchall()
    return {str(r[0]) for r in rows}


def _allocate_branch_names(
    store: TimelineStore,
    parent_branch: str,
    checkpoint: int,
    k: int,
) -> list[str]:
    existing = _existing_branch_names(store)
    allocated: list[str] = []
    for slot in range(k):
        base = f"{parent_branch}-ghost-cp{checkpoint}-s{slot}"
        name = base
        suffix = 2
        while name in existing or name in allocated:
            name = f"{base}-{suffix}"
            suffix += 1
        allocated.append(name)
    return allocated


def _slot_temperatures(k: int, temperatures: tuple[float, ...]) -> list[float]:
    if not temperatures:
        temperatures = (0.0, 0.35, 0.65, 0.85)
    out: list[float] = []
    for i in range(k):
        if i < len(temperatures):
            out.append(float(temperatures[i]))
        else:
            # Spread extra slots smoothly across [0.1, 0.9]
            extra_idx = i - len(temperatures) + 1
            extra_total = max(1, k - len(temperatures) + 1)
            out.append(round(min(0.95, 0.15 + 0.75 * (extra_idx / extra_total)), 3))
    return out


def _slot_notes(k: int) -> list[str]:
    return [DEFAULT_STRATEGIES[i % len(DEFAULT_STRATEGIES)] for i in range(k)]


def _check_branch_pins(
    fork_pins: dict[str, Any],
    resp: dict[str, Any],
    unified_diff: str,
) -> list[str]:
    """Audit inherited house rules (pins) post-run against candidate outputs & diff."""
    violations: list[str] = []
    if fork_pins:
        observed = resp.get("values")
        if isinstance(observed, dict):
            violations.extend(edits.check_pins(observed, fork_pins))
        else:
            # Check file-immutability pins against unified_diff and require explicit values
            # for value pins that cannot be verified from the diff alone.
            touched = _diff_touched_files(unified_diff)
            for target, expected in fork_pins.items():
                if expected in ("unchanged", "frozen", "readonly"):
                    norm = target.removeprefix("file:").strip("/")
                    if norm in touched or any(t.endswith("/" + norm) for t in touched):
                        violations.append(target)
                elif target not in (observed or {}):
                    violations.append(target)

    for extra in resp.get("house_rule_violations") or ():
        s = str(extra)
        if s and s not in violations:
            violations.append(s)
    return violations


def _call_basalt_slot(
    *,
    branch: str,
    slot: int,
    temperature: float,
    note: str,
    prompt: str,
    repo: str,
    test_runner: str,
    test_target: str,
    headers: dict[str, str],
    base_url: str,
    model: str,
    scope: str,
    session_id: str,
    context: list[dict[str, Any]],
    pins: dict[str, Any],
    use_firecracker: bool,
    timeout_s: float = 90.0,
) -> dict[str, Any]:
    """Dispatch one counterfactual ghost branch to Basalt's OpenAI-compatible TIR endpoint."""
    pin_lines = (
        "\n".join(f"- {k} == {v!r}" for k, v in sorted(pins.items()))
        if pins
        else "(none)"
    )
    ctx_tail = context[-8:] if context else []
    ctx_summary = "\n".join(
        f"[{c['kind']}] {json.dumps(c['payload'], ensure_ascii=False)[:240]}"
        for c in ctx_tail
    )
    system_prompt = (
        "You are a Melange counterfactual ghost branch running inside Basalt TIR.\n"
        "NEVER mutate real files on disk. Use `sandbox_patch`, `sandbox_test`, and `sandbox_diff` "
        "to propose and deterministically verify a minimal patch inside the ephemeral shadow workspace.\n"
        f"Strategy focus: {note}\n"
        f"Inherited house rules (MUST hold):\n{pin_lines}\n"
        "Finish by outputting the verified unified diff inside a ```diff fenced block."
    )
    user_parts = [
        f"Repository: {repo}",
        f"Verifier: {test_runner}" + (f" {test_target}" if test_target else ""),
        f"Task: {prompt}",
    ]
    if ctx_summary:
        user_parts.append(f"Inherited timeline prefix:\n{ctx_summary}")

    payload = {
        "model": model,
        "temperature": temperature,
        "max_tokens": 2048,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": "\n\n".join(user_parts)},
        ],
    }
    url = base_url.rstrip("/") + "/v1/chat/completions"
    req_headers = {"Content-Type": "application/json", **headers}
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=req_headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")[:400]
        return {
            "verified": False,
            "unified_diff": "",
            "tir_hops": 0,
            "tokens": "",
            "tool_calls": [],
            "counterexample": f"Basalt HTTP {err.code}: {detail}",
        }
    except Exception as exc:
        return {
            "verified": False,
            "unified_diff": "",
            "tir_hops": 0,
            "tokens": "",
            "tool_calls": [],
            "counterexample": f"{type(exc).__name__}: {exc}",
        }

    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = str(msg.get("content") or "")
    reasoning = str(msg.get("reasoning_content") or "")
    combined = reasoning + "\n" + content
    tir_hops = len(re.findall(r"\[tir:[^\]]+\]", reasoning))
    unified_diff = _extract_unified_diff(content) or _extract_unified_diff(reasoning)
    verified = (
        ("VERIFIED PASS" in combined or "PASS (exit=0" in combined)
        and "UNVERIFIED" not in combined
        and bool(unified_diff)
    )
    counterexample = None
    if not verified:
        fail_lines = [
            ln.strip()
            for ln in combined.splitlines()
            if any(tok in ln for tok in ("FAIL", "ERROR", "POLICY_DENIED", "UNVERIFIED", "AssertionError"))
        ]
        counterexample = "; ".join(fail_lines[:3])[:400] or "Candidate did not pass deterministic verification"

    tool_calls: list[dict[str, Any]] = []
    if tir_hops > 0:
        for m in re.finditer(r"\[tir:([^\]]+)\]\s*([^\n]+)", reasoning):
            tool_calls.append({
                "name": m.group(1).strip(),
                "input": "",
                "output": m.group(2).strip()[:500],
            })

    return {
        "verified": verified,
        "unified_diff": unified_diff,
        "tir_hops": tir_hops,
        "tokens": content,
        "tool_calls": tool_calls,
        "counterexample": counterexample,
    }


def run_parallel_explain(
    store: TimelineStore,
    parent_branch: str,
    checkpoint: int,
    *,
    repo: str | Path,
    prompt: str,
    test_runner: str = "unittest",
    test_target: str = "",
    k: int = 4,
    temperatures: tuple[float, ...] = (0.0, 0.35, 0.65, 0.85),
    use_firecracker: bool = False,
    base_url: str = "http://127.0.0.1:8010",
    model: str = "inkling2-mini",
    scope: str = "code",
    caller_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fan out `k` concurrent counterfactual ghost forks across Basalt `:8010`.

    Each ghost branch forks at `(parent_branch, checkpoint)` with an injected strategy note,
    inherits all parent house rules (pins), records model/tool events into `TimelineStore`,
    audits pins post-run, preserves failed counterexamples in `TimelineStore`, and selects
    the best `verified=True` & `house_rule_violations=[]` candidate (shortest clean diff,
    fewest TIR hops) without mutating `repo`.
    """
    k = max(1, int(k))
    repo_str = str(Path(repo))
    scope_norm = (scope or "code").strip().lower()
    no_rsi_export = scope_norm in NO_EXPORT_SCOPES

    # Validate checkpoint exists before spawning workers
    store.event(checkpoint)
    parent_pins = house_rules.pins_on(store, parent_branch)
    inherited_context = runner.context_at(store, parent_branch, checkpoint)
    branch_names = _allocate_branch_names(store, parent_branch, checkpoint, k)
    temps = _slot_temperatures(k, temperatures)
    notes = _slot_notes(k)
    kernel_token = _load_basalt_kernel_token() if caller_fn is None else ""
    # TimelineStore shares one sqlite3.Connection across threads and only locks
    # append(), not read paths (fork/events/replay_events/pins_on). Serialize
    # store DB access while running all k Basalt slot calls fully concurrently.
    store_lock = threading.Lock()

    def _run_slot(slot_idx: int) -> GhostCandidate:
        t0 = time.monotonic()
        branch_name = branch_names[slot_idx]
        temp = temps[slot_idx]
        note = notes[slot_idx]
        session_id = f"melange-{branch_name}"

        with store_lock:
            fork_event_id = store.fork(
                parent_branch,
                checkpoint,
                branch_name,
                edit={
                    "kind": "parallel_explain",
                    "slot": slot_idx,
                    "temperature": temp,
                    "note": redact_text(note),
                    "scope": scope_norm,
                    "no_rsi_export": no_rsi_export,
                    "use_firecracker": bool(use_firecracker),
                },
            )
            store.append(
                branch_name,
                "context_note",
                {
                    "text": redact_text(note),
                    "pinned": True,
                    "slot": slot_idx,
                    "temperature": temp,
                    "scope": scope_norm,
                    "no_rsi_export": no_rsi_export,
                },
                parent_event=fork_event_id,
            )

        headers: dict[str, str] = {
            "X-Basalt-TIR": "kernel",
            "X-Basalt-Scope": scope_norm,
            "X-Basalt-Session": session_id,
            "X-Basalt-Cwd": repo_str,
        }
        if kernel_token:
            headers["X-Basalt-Kernel-Token"] = kernel_token

        fn = caller_fn if caller_fn is not None else _call_basalt_slot
        try:
            resp = fn(
                branch=branch_name,
                slot=slot_idx,
                temperature=temp,
                note=note,
                prompt=prompt,
                repo=repo_str,
                test_runner=test_runner,
                test_target=test_target,
                headers=headers,
                base_url=base_url,
                model=model,
                scope=scope_norm,
                session_id=session_id,
                context=inherited_context,
                pins=dict(parent_pins),
                use_firecracker=bool(use_firecracker),
            )
            if not isinstance(resp, dict):
                resp = {
                    "verified": False,
                    "unified_diff": "",
                    "tir_hops": 0,
                    "tokens": "",
                    "counterexample": f"invalid caller response type: {type(resp).__name__}",
                }
        except Exception as exc:
            resp = {
                "verified": False,
                "unified_diff": "",
                "tir_hops": 0,
                "tokens": "",
                "tool_calls": [],
                "counterexample": f"{type(exc).__name__}: {exc}",
            }

        unified_diff = str(resp.get("unified_diff") or "")
        diff_lines = int(resp.get("diff_lines")) if resp.get("diff_lines") is not None else _count_diff_lines(unified_diff)
        tir_hops = max(0, int(resp.get("tir_hops") or 0))
        tokens = str(resp.get("tokens") or unified_diff)
        raw_verified = bool(resp.get("verified", False))

        with store_lock:
            # Record tool calls on this ghost branch
            for tc in resp.get("tool_calls") or ():
                if isinstance(tc, dict):
                    store.append(
                        branch_name,
                        "tool_call",
                        {
                            "name": redact_text(str(tc.get("name") or "tool")),
                            "input": redact_text(str(tc.get("input") or "")),
                            "output": redact_text(str(tc.get("output") or "")),
                        },
                        parent_event=fork_event_id,
                    )

            # Audit inherited pins post-run on the fork's own replay_events
            fork_pins = house_rules.pins_on(store, branch_name)
            violations = _check_branch_pins(fork_pins, resp, unified_diff)

            counterexample: str | None = None
            if not raw_verified:
                counterexample = str(resp.get("counterexample") or "verification failed")
            elif violations:
                counterexample = (
                    str(resp.get("counterexample"))
                    if resp.get("counterexample")
                    else "house rule violations: " + ", ".join(violations)
                )

            # Record model decision on this ghost branch
            store.append(
                branch_name,
                "model_call",
                {
                    "prompt": redact_text(prompt),
                    "tokens": redact_text(tokens),
                    "temperature": temp,
                    "note": redact_text(note),
                    "scope": scope_norm,
                    "no_rsi_export": no_rsi_export,
                    "tir_hops": tir_hops,
                    "verified": raw_verified,
                    "unified_diff": redact_text(unified_diff),
                    "diff_lines": diff_lines,
                    "house_rule_violations": list(violations),
                    "replayed": False,
                },
                parent_event=fork_event_id,
            )

            # Record durable verification summary
            store.append(
                branch_name,
                "verification",
                {
                    "parent_branch": parent_branch,
                    "checkpoint": checkpoint,
                    "prompt": redact_text(prompt),
                    "note": redact_text(note),
                    "temperature": temp,
                    "scope": scope_norm,
                    "no_rsi_export": no_rsi_export,
                    "verified": raw_verified,
                    "house_rule_violations": list(violations),
                    "unified_diff": redact_text(unified_diff),
                    "diff_lines": diff_lines,
                    "tir_hops": tir_hops,
                    "counterexample": redact_text(counterexample) if counterexample else None,
                },
                parent_event=fork_event_id,
            )

            # Preserve failed or pin-violating counterexamples explicitly in TimelineStore
            if not raw_verified or violations:
                store.append(
                    branch_name,
                    "counterexample",
                    {
                        "parent_branch": parent_branch,
                        "checkpoint": checkpoint,
                        "reason": redact_text(counterexample or "failed verification"),
                        "house_rule_violations": list(violations),
                        "unified_diff": redact_text(unified_diff),
                        "temperature": temp,
                        "note": redact_text(note),
                        "scope": scope_norm,
                        "no_rsi_export": no_rsi_export,
                    },
                    parent_event=fork_event_id,
                )

        elapsed_s = round(time.monotonic() - t0, 4)
        return GhostCandidate(
            branch=branch_name,
            temperature=temp,
            note=note,
            verified=raw_verified,
            house_rule_violations=violations,
            unified_diff=unified_diff,
            diff_lines=diff_lines,
            tir_hops=tir_hops,
            elapsed_s=elapsed_s,
            fork_event_id=fork_event_id,
            counterexample=counterexample,
        )

    candidates_by_slot: dict[int, GhostCandidate] = {}
    with ThreadPoolExecutor(max_workers=k) as pool:
        futures = {pool.submit(_run_slot, idx): idx for idx in range(k)}
        for fut in as_completed(futures):
            idx = futures[fut]
            candidates_by_slot[idx] = fut.result()

    candidates = [candidates_by_slot[i] for i in range(k)]
    eligible = [c for c in candidates if c.verified and not c.house_rule_violations]
    winner: GhostCandidate | None = (
        min(eligible, key=lambda c: (c.diff_lines, c.tir_hops, c.elapsed_s, c.temperature))
        if eligible
        else None
    )

    counterexamples = [
        {
            "branch": c.branch,
            "temperature": c.temperature,
            "note": c.note,
            "counterexample": c.counterexample,
            "house_rule_violations": list(c.house_rule_violations),
            "fork_event_id": c.fork_event_id,
        }
        for c in candidates
        if (not c.verified or c.house_rule_violations)
    ]

    return {
        "parent_branch": parent_branch,
        "checkpoint": checkpoint,
        "repo": repo_str,
        "scope": scope_norm,
        "no_rsi_export": no_rsi_export,
        "k": k,
        "use_firecracker": bool(use_firecracker),
        "pins_inherited": parent_pins,
        "winner": winner,
        "winner_branch": winner.branch if winner is not None else None,
        "winner_diff": winner.unified_diff if winner is not None else "",
        "candidates": candidates,
        "counterexamples": counterexamples,
        "verified_count": len(eligible),
        "unresolved": winner is None,
    }


def _branch_marked_no_export(events: list[dict[str, Any]]) -> bool:
    for ev in events:
        p = ev.get("payload") or {}
        if not isinstance(p, dict):
            continue
        if p.get("no_rsi_export") is True:
            return True
        sc = str(p.get("scope") or "").strip().lower()
        if sc in NO_EXPORT_SCOPES:
            return True
        edit = p.get("edit")
        if isinstance(edit, dict):
            if edit.get("no_rsi_export") is True:
                return True
            esc = str(edit.get("scope") or "").strip().lower()
            if esc in NO_EXPORT_SCOPES:
                return True
    return False


def _prefix_signature(store: TimelineStore, branch: str, checkpoint: int) -> tuple[list[tuple[int, str]], str]:
    prefix = store.replay_events(branch, checkpoint)
    pairs = [(int(e["id"]), str(e["hash"])) for e in prefix]
    digest = hashlib.sha256(json.dumps(pairs, separators=(",", ":")).encode("utf-8")).hexdigest()
    return pairs, digest


def _summarize_branch_outcome(local_events: list[dict[str, Any]]) -> dict[str, Any]:
    """Extract verification status, prompt, note, diff, response, and counterexample from a branch."""
    ver_ev = next((e for e in reversed(local_events) if e["kind"] == "verification"), None)
    mc_ev = next((e for e in reversed(local_events) if e["kind"] == "model_call"), None)
    ce_ev = next((e for e in reversed(local_events) if e["kind"] == "counterexample"), None)
    note_ev = next((e for e in local_events if e["kind"] == "context_note"), None)

    verified: bool | None = None
    violations: list[str] = []
    unified_diff = ""
    tir_hops = 0
    prompt = ""
    response = ""
    note = str((note_ev or {}).get("payload", {}).get("text") or "")
    counterexample: str | None = None

    if ver_ev is not None:
        vp = ver_ev["payload"]
        verified = bool(vp.get("verified", False))
        violations = list(vp.get("house_rule_violations") or [])
        unified_diff = str(vp.get("unified_diff") or "")
        tir_hops = int(vp.get("tir_hops") or 0)
        prompt = str(vp.get("prompt") or "")
        note = str(vp.get("note") or note)
        counterexample = vp.get("counterexample")
    if mc_ev is not None:
        mp = mc_ev["payload"]
        if verified is None and "verified" in mp:
            verified = bool(mp["verified"])
        if not violations and mp.get("house_rule_violations"):
            violations = list(mp["house_rule_violations"])
        if not unified_diff:
            unified_diff = str(mp.get("unified_diff") or "")
        if not tir_hops:
            tir_hops = int(mp.get("tir_hops") or 0)
        if not prompt:
            prompt = str(mp.get("prompt") or "")
        response = str(mp.get("tokens") or "")
    if ce_ev is not None:
        cp = ce_ev["payload"]
        counterexample = str(cp.get("reason") or counterexample or "failed attempt")
        if not violations and cp.get("house_rule_violations"):
            violations = list(cp["house_rule_violations"])
        if verified is None:
            verified = False

    is_clean_winner = bool(verified is True and not violations)
    is_failed = bool(verified is False or violations or ce_ev is not None)
    return {
        "verified": bool(verified),
        "is_clean_winner": is_clean_winner,
        "is_failed": is_failed,
        "house_rule_violations": violations,
        "unified_diff": unified_diff,
        "tir_hops": tir_hops,
        "prompt": prompt,
        "response": response,
        "note": note,
        "counterexample": counterexample,
    }


def export_counterfactual_gspo(
    store: TimelineStore,
    out_jsonl: str | Path,
    *,
    skip_encrypted: bool = True,
) -> dict[str, Any]:
    """Export counterfactual (rejected, chosen) pairs from `TimelineStore` to R3 GSPO JSONL.

    Pairs failed parent/sibling branches with `verified=True` (and pin-clean) ghost branches
    sharing `(parent_branch, checkpoint)` and an identical inherited prefix.
    Skips encrypted timelines (when `skip_encrypted=True`) and any `no_rsi_export=True`
    or accounting/personal scoped timelines to enforce zero PII contamination.
    """
    out_path = Path(out_jsonl)

    if skip_encrypted and store.crypto is not None:
        return {
            "exported": 0,
            "out_jsonl": str(out_path),
            "groups": 0,
            "skipped_encrypted": True,
            "skipped_no_export": 0,
            "skipped_reason": "encrypted_timeline",
        }

    branch_names = sorted(_existing_branch_names(store))
    # Group forks by (parent_branch, checkpoint)
    groups: dict[tuple[str, int], list[tuple[str, list[dict[str, Any]]]]] = {}
    branch_events_cache: dict[str, list[dict[str, Any]]] = {}
    skipped_no_export = 0

    for b in branch_names:
        evs = store.events(b)
        branch_events_cache[b] = evs
        fork_ev = next((e for e in evs if e["kind"] == "fork"), None)
        if fork_ev is None:
            continue
        p = fork_ev["payload"]
        key = (str(p["parent_branch"]), int(p["checkpoint"]))
        groups.setdefault(key, []).append((b, evs))

    rows: list[dict[str, Any]] = []
    groups_with_pairs = 0

    for (parent_branch, checkpoint), members in sorted(groups.items()):
        parent_all = branch_events_cache.get(parent_branch, [])
        if _branch_marked_no_export(store.replay_events(parent_branch, checkpoint)) or _branch_marked_no_export(parent_all):
            skipped_no_export += len(members)
            continue

        expected_pairs, prefix_hash = _prefix_signature(store, parent_branch, checkpoint)
        winners: list[tuple[str, dict[str, Any]]] = []
        failures: list[tuple[str, dict[str, Any]]] = []

        # Check if parent branch itself failed after `checkpoint`
        parent_tail = [e for e in parent_all if int(e["id"]) > checkpoint]
        if parent_tail:
            parent_outcome = _summarize_branch_outcome(parent_tail)
            if parent_outcome["is_failed"]:
                failures.append((parent_branch, parent_outcome))

        for branch_name, local_evs in members:
            if _branch_marked_no_export(local_evs):
                skipped_no_export += 1
                continue
            member_pairs, _ = _prefix_signature(store, branch_name, checkpoint)
            if member_pairs != expected_pairs:
                # Never pair branches whose inherited prefix does not match identically
                continue
            outcome = _summarize_branch_outcome(local_evs)
            if outcome["is_clean_winner"]:
                winners.append((branch_name, outcome))
            elif outcome["is_failed"]:
                failures.append((branch_name, outcome))

        if not winners or not failures:
            continue

        groups_with_pairs += 1
        for chosen_branch, chosen in winners:
            for rejected_branch, rejected in failures:
                prompt_text = chosen["prompt"] or rejected["prompt"]
                rows.append({
                    "regime": "R3",
                    "domain": "melange_counterfactual",
                    "parent_branch": parent_branch,
                    "checkpoint": checkpoint,
                    "prefix_hash": prefix_hash,
                    "prompt": prompt_text,
                    "chosen_branch": chosen_branch,
                    "chosen_note": chosen["note"],
                    "chosen_diff": chosen["unified_diff"],
                    "chosen_response": chosen["response"],
                    "chosen_tir_hops": chosen["tir_hops"],
                    "rejected_branch": rejected_branch,
                    "rejected_note": rejected["note"],
                    "rejected_diff": rejected["unified_diff"],
                    "rejected_response": rejected["response"],
                    "counterexample": rejected["counterexample"] or "verification failed",
                    "house_rule_violations": list(rejected["house_rule_violations"]),
                    "reward_chosen": 1.0,
                    "reward_rejected": 0.0,
                })

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")

    return {
        "exported": len(rows),
        "out_jsonl": str(out_path),
        "groups": groups_with_pairs,
        "skipped_encrypted": False,
        "skipped_no_export": skipped_no_export,
    }
