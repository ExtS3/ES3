from __future__ import annotations

import logging
import os
import threading
import time
import asyncio

from .action_schema import get_allowed_actions, validate_agent_action
from .config import DEFAULT_MAX_DYNAMIC_ROUNDS
from .llm_client import LLMCallError, call_llm
from .observation_schema import normalize_action_observation
from .prompt_builder import (
    build_agent_system_prompt,
    build_next_action_prompt_compact,
    build_repair_prompt_for_invalid_json,
)

logger = logging.getLogger(__name__)


def _default_final_assessment() -> dict:
    return {
        "scenario_matched": False,
        "confidence_score": 0.0,
        "matched_evidence": [],
        "missing_evidence": [],
        "safety_notes": [],
    }


def _bootstrap_actions(preferred_target_url: str) -> list[dict]:
    return [
        {"action": "load_extension", "target": "mock_or_localhost_only", "input": {}},
        {"action": "verify_extension_loaded", "target": "mock_or_localhost_only", "input": {}},
        {"action": "wait_for_extension_service_worker", "target": "mock_or_localhost_only", "input": {"timeout_ms": 5000}},
        {"action": "prepare_target_routes", "target": "mock_or_localhost_only", "input": {}},
        {"action": "seed_target_local_storage_before_goto", "target": "mock_or_localhost_only", "input": {}},
        {"action": "open_mock_page", "target": preferred_target_url, "input": {"url": preferred_target_url}},
        {"action": "wait_for_page_load", "target": preferred_target_url, "input": {"timeout_ms": 10000}},
        {"action": "probe_content_script_execution", "target": preferred_target_url, "input": {}},
        {"action": "simulate_dom_input_events", "target": preferred_target_url, "input": {}},
        {"action": "wait", "target": preferred_target_url, "input": {"ms": 3000}},
        {"action": "collect_runtime_messages", "target": preferred_target_url, "input": {}},
        {"action": "collect_storage_events", "target": preferred_target_url, "input": {}},
        {"action": "collect_timer_events", "target": preferred_target_url, "input": {}},
        {"action": "collect_network_requests", "target": preferred_target_url, "input": {}},
        # cleanup_harness used to be the last bootstrap step. It closed the browser before the
        # LLM loop could act, so it now runs once at the end of run_llm_dynamic_analysis_agent.
    ]


_TRUTHY = {"1", "true", "yes", "y", "on"}
_CLEANUP_ACTION = {"action": "cleanup_harness", "target": "mock_or_localhost_only", "input": {}}


def _llm_loop_enabled(enable_llm: bool | None) -> bool:
    """Decide whether the scenario-driven LLM loop runs after the fixed bootstrap.

    Explicit argument wins. Otherwise DYNAMIC_AGENT_LLM_AFTER_BOOTSTRAP, and if that is unset,
    ENABLE_REAL_LLM_CALL (documented in .env.example but previously never read).
    """
    if enable_llm is not None:
        return bool(enable_llm)
    explicit = os.getenv("DYNAMIC_AGENT_LLM_AFTER_BOOTSTRAP")
    if explicit is not None and explicit.strip():
        return explicit.strip().lower() in _TRUTHY
    return str(os.getenv("ENABLE_REAL_LLM_CALL", "false")).strip().lower() in _TRUTHY


_MAX_INVALID_ROUNDS = 2
# Below this many seconds an LLM round cannot finish usefully, so stop instead of starting one.
_MIN_LLM_CALL_SEC = 5


_NO_ACTION_YET_HINT = (
    "\n\nYou have not run any scenario-specific action yet; the observations so far come only "
    "from the fixed bootstrap. Before finishing, choose ONE action (not finish_analysis) that "
    "triggers the behaviour described in the scenario's expected_flows, e.g. submit_mock_form, "
    "click_extension_action, seed_dummy_local_storage or wait, then collect the evidence."
)


_FINAL_ASSESSMENT_HINT = (
    "\n\nYou chose finish_analysis but omitted final_assessment. Reply again with exactly this JSON "
    "shape, judging only from the observations above: {\"action\": \"finish_analysis\", \"reason\": "
    "\"...\", \"final_assessment\": {\"scenario_matched\": true|false, \"confidence_score\": 0.0-1.0, "
    "\"matched_evidence\": [...], \"missing_evidence\": [...], \"safety_notes\": []}}"
)


_MAX_ROUNDS_ASSESSMENT_HINT = (
    "\n\nNo more actions are allowed. Reply with finish_analysis only, judging from the observations "
    "above: {\"action\": \"finish_analysis\", \"reason\": \"...\", \"final_assessment\": "
    "{\"scenario_matched\": true|false, \"confidence_score\": 0.0-1.0, \"matched_evidence\": [...], "
    "\"missing_evidence\": [...], \"safety_notes\": []}}"
)


def _assessment_from(fa: dict) -> dict:
    """Normalize a model-written final_assessment without crashing on sloppy values
    (e.g. a copied placeholder like "<number ...>" or "true" as a string)."""
    try:
        conf = float(fa.get("confidence_score", 0.0) or 0.0)
    except (TypeError, ValueError):
        conf = 0.0
    matched = fa.get("scenario_matched", False)
    if isinstance(matched, str):
        matched = matched.strip().lower() in _TRUTHY
    return {
        "scenario_matched": bool(matched),
        "confidence_score": min(max(conf, 0.0), 1.0),
        "matched_evidence": fa.get("matched_evidence", []) if isinstance(fa.get("matched_evidence", []), list) else [],
        "missing_evidence": fa.get("missing_evidence", []) if isinstance(fa.get("missing_evidence", []), list) else [],
        "safety_notes": fa.get("safety_notes", []) if isinstance(fa.get("safety_notes", []), list) else [],
    }


class _LLMDeadline(Exception):
    """Raised when the dynamic-analysis deadline leaves no time for another LLM call."""


def _ask_llm(system_prompt: str, user_prompt: str, deadline: float, enable_llm: bool | None) -> dict:
    # LLM_TIMEOUT (300s on the server) used to be larger than the whole
    # DYNAMIC_ANALYSIS_TIMEOUT_SEC budget (60s default), so one slow call could
    # overrun the deadline. Cap each call at the time actually left.
    remaining = deadline - time.monotonic()
    if remaining < _MIN_LLM_CALL_SEC:
        raise _LLMDeadline()
    return call_llm(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        enable_real_call=enable_llm,
        timeout_sec=int(remaining),
    )


def _ask_optional(system_prompt: str, user_prompt: str, deadline: float, enable_llm: bool | None):
    """A follow-up LLM request that is nice to have. Returns None instead of raising when
    there is no time left or the call fails, so the caller keeps the answer it already has."""
    try:
        return _ask_llm(system_prompt, user_prompt, deadline, enable_llm)
    except (_LLMDeadline, LLMCallError):
        return None


def _loop_timeout_result(selected_match: dict, history: list[dict], final_assessment: dict,
                         notes: list[str], round_idx: int) -> dict:
    # status "ok" on purpose: pipeline treats error/partial_error scenarios as failed and drops
    # their observations, which made a timeout (the common ending on CPU) discard the scenario.
    # error_type still marks the timeout for risk_classifier (dynamic_analysis_timeout).
    return {
        "status": "ok",
        "selected_match": selected_match,
        "actions_executed": history,
        "final_assessment": final_assessment,
        "error_type": "DynamicAnalysisTimeout",
        "llm_loop_error": "dynamic analysis timeout",
        "notes": notes + [f"dynamic analysis timeout at llm round {round_idx}; kept observations"],
    }


def _invalid_action_hint(llm_action, reason: str) -> str:
    bad = llm_action.get("action") if isinstance(llm_action, dict) else None
    allowed = ", ".join(a for a in get_allowed_actions() if a != "cleanup_harness")
    return (
        f"\n\nYour previous answer was rejected ({reason}; action={bad!r}). "
        f"Reply with exactly one JSON object whose \"action\" is one of: {allowed}."
    )


def run_llm_dynamic_analysis_agent(
    vector_fingerprint: dict,
    selected_match: dict,
    scenario_doc: str,
    execute_action,
    max_rounds: int = DEFAULT_MAX_DYNAMIC_ROUNDS,
    enable_llm: bool | None = None,
    preferred_target_url: str | None = None,
) -> dict:
    history: list[dict] = []
    try:
        result = _run_agent(
            history=history,
            vector_fingerprint=vector_fingerprint,
            selected_match=selected_match,
            scenario_doc=scenario_doc,
            execute_action=execute_action,
            max_rounds=max_rounds,
            enable_llm=enable_llm,
            preferred_target_url=preferred_target_url,
        )
    finally:
        # Always release the browser once per scenario, whichever path returned (or raised).
        if isinstance(preferred_target_url, str) and preferred_target_url:
            try:
                obs = execute_action(dict(_CLEANUP_ACTION))
                history.append(normalize_action_observation(dict(_CLEANUP_ACTION), obs))
            except Exception as exc:  # cleanup must never mask the real result
                print(f"[dynamic_agent] cleanup_harness failed: {exc}", flush=True)
    return result


def _run_agent(
    history: list[dict],
    vector_fingerprint: dict,
    selected_match: dict,
    scenario_doc: str,
    execute_action,
    max_rounds: int = DEFAULT_MAX_DYNAMIC_ROUNDS,
    enable_llm: bool | None = None,
    preferred_target_url: str | None = None,
) -> dict:
    try:
        loop = asyncio.get_running_loop()
        diag = {"running_loop": True, "loop_id": id(loop), "loop_type": type(loop).__name__}
    except RuntimeError:
        diag = {"running_loop": False, "loop_id": None, "loop_type": None}
    print(
        f"[thread_diag] location=agent_start thread={threading.current_thread().name} "
        f"running_loop={diag['running_loop']} loop_id={diag['loop_id']}",
        flush=True,
    )
    final_assessment = _default_final_assessment()
    notes: list[str] = []
    dynamic_timeout_sec = int(os.getenv("DYNAMIC_ANALYSIS_TIMEOUT_SEC", "60"))
    deadline = time.monotonic() + max(dynamic_timeout_sec, 1)
    max_rounds = max(1, min(int(max_rounds), 12))
    if isinstance(preferred_target_url, str) and preferred_target_url:
        for action in _bootstrap_actions(preferred_target_url):
            if time.monotonic() > deadline:
                return {
                    "status": "partial_error",
                    "selected_match": selected_match,
                    "actions_executed": history,
                    "final_assessment": final_assessment,
                    "error_type": "DynamicAnalysisTimeout",
                    "error": "Dynamic analysis exceeded timeout",
                    "notes": notes + ["dynamic analysis timeout during bootstrap"],
                }
            obs = execute_action(action)
            if isinstance(obs, dict):
                ex = obs.get("execution", {}) if isinstance(obs.get("execution", {}), dict) else {}
                ex["thread_diag_agent_start"] = {"thread": threading.current_thread().name, **diag}
                obs["execution"] = ex
                resolved = str(ex.get("expected_target_url") or ex.get("mock_server_url") or "")
                if resolved and action.get("action") in {
                    "open_mock_page",
                    "wait_for_page_load",
                    "probe_content_script_execution",
                    "simulate_dom_input_events",
                    "collect_runtime_messages",
                    "collect_network_requests",
                    "collect_storage_events",
                    "collect_timer_events",
                    "collect_dom_events",
                    "wait",
                }:
                    action = {**action, "target": resolved}
                    action_input = action.get("input", {})
                    if isinstance(action_input, dict):
                        action["input"] = {**action_input, "url": resolved} if "url" in action_input else dict(action_input)
            history.append(normalize_action_observation(action, obs))
        if history:
            last_exec = history[-1].get("observation", {}).get("execution", {}) if isinstance(history[-1], dict) else {}
            extension_attempted = bool(
                isinstance(last_exec, dict)
                and (
                    last_exec.get("extension_manifest_path")
                    or last_exec.get("extension_load_path")
                    or last_exec.get("extension_context_launched")
                )
            )
            if extension_attempted and isinstance(last_exec, dict) and not bool(last_exec.get("extension_loaded", False)):
                notes.extend(["extension_not_loaded", "service_worker_not_ready", "content_script_not_executed"])
                load_error = str(last_exec.get("extension_load_error", "extension_not_loaded"))
                if load_error == "manifest_not_found":
                    err_type = "ManifestNotFound"
                elif load_error == "headed_mode_requires_display_or_xvfb":
                    err_type = "HeadedModeUnavailable"
                elif load_error in {"service_worker_not_ready", "extension_service_worker_not_started_headless_mode_possible"}:
                    err_type = "ServiceWorkerNotReady"
                else:
                    err_type = "ExtensionLoadError"
                return {
                    "status": "partial_error",
                    "selected_match": selected_match,
                    "actions_executed": history,
                    "final_assessment": final_assessment,
                    "error_type": err_type,
                    "error": f"extension_not_loaded: {load_error}",
                    "notes": notes,
                }
        if not _llm_loop_enabled(enable_llm):
            return {
                "status": "ok",
                "selected_match": selected_match,
                "actions_executed": history,
                "final_assessment": final_assessment,
                "notes": notes + ["deterministic bootstrap completed; llm action loop skipped"],
            }

    invalid_rounds = 0
    llm_actions_run = 0
    for round_idx in range(1, int(max_rounds) + 1):
        if time.monotonic() > deadline:
            return _loop_timeout_result(selected_match, history, final_assessment, notes, round_idx)
        system_prompt = build_agent_system_prompt()
        prompt = build_next_action_prompt_compact(
            vector_fingerprint=vector_fingerprint,
            selected_match=selected_match,
            scenario_doc=scenario_doc,
            observation_history=history,
            round_index=round_idx,
            max_rounds=max_rounds,
        )
        print("[prompt_mode] mode=ollama_compact", flush=True)

        try:
            llm_action = _ask_llm(system_prompt, prompt, deadline, enable_llm)

            if isinstance(llm_action, dict) and llm_action.get("parse_error"):
                repair_prompt = build_repair_prompt_for_invalid_json(
                    raw_text=str(llm_action.get("raw_text", "")),
                    parse_error=str(llm_action.get("parse_error", "")),
                )
                llm_action = _ask_llm(system_prompt, repair_prompt, deadline, enable_llm)

            # Validate a copy: validate_agent_action fills a default final_assessment
            # (confidence 0) in place, which would hide that the model omitted it.
            valid, reason = validate_agent_action(dict(llm_action) if isinstance(llm_action, dict) else llm_action)
            # The re-asks below are optional: if the deadline leaves no room for one, keep the
            # answer we already have instead of discarding the scenario (_ask_optional -> None).
            if not valid:
                # Small models often copy an action name the harness does not support.
                # Tell it which ones are valid and ask once more instead of failing the scenario.
                retry = _ask_optional(system_prompt, prompt + _invalid_action_hint(llm_action, reason), deadline, enable_llm)
                if retry is not None:
                    llm_action = retry
            elif (
                isinstance(llm_action, dict)
                and llm_action.get("action") == "finish_analysis"
                and llm_actions_run == 0
                and round_idx < max_rounds
            ):
                # Measured with qwen2.5:1.5b: it answered finish_analysis in round 1 for every
                # scenario ("no evidence collected") without trying a single trigger, so the
                # scenario doc never influenced the run. Ask once to try the expected flow first.
                retry = _ask_optional(system_prompt, prompt + _NO_ACTION_YET_HINT, deadline, enable_llm)
                if retry is not None and validate_agent_action(dict(retry) if isinstance(retry, dict) else retry)[0]:
                    llm_action = retry

            if (
                isinstance(llm_action, dict)
                and llm_action.get("action") == "finish_analysis"
                and not isinstance(llm_action.get("final_assessment"), dict)
            ):
                # Measured: qwen2.5:1.5b finished without final_assessment, which validation
                # silently turns into confidence 0, so the LLM's 15% scoring weight was always 0.
                retry = _ask_optional(system_prompt, prompt + _FINAL_ASSESSMENT_HINT, deadline, enable_llm)
                if (
                    isinstance(retry, dict)
                    and retry.get("action") == "finish_analysis"
                    and isinstance(retry.get("final_assessment"), dict)
                ):
                    llm_action = retry
        except _LLMDeadline:
            # No time for the round's main call (or its JSON repair). Stop the loop but keep
            # the observations: pipeline drops error/partial_error scenarios entirely.
            return _loop_timeout_result(selected_match, history, final_assessment, notes, round_idx)
        except LLMCallError as exc:
            # Ollama unreachable / timeout / HTTP error. The observations gathered so far are as
            # valid as a run with the LLM loop disabled, so report "ok" and record why it stopped.
            logger.warning("dynamic agent LLM call failed at round %s; llm loop stopped: %s", round_idx, exc)
            return {
                "status": "ok",
                "selected_match": selected_match,
                "actions_executed": history,
                "final_assessment": final_assessment,
                "error_type": "LLMUnavailable",
                "llm_loop_error": str(exc),
                "notes": notes + [f"llm call failed at round {round_idx}; kept observations, llm loop stopped"],
            }

        valid, reason = validate_agent_action(llm_action)
        if not valid:
            # Skip this round but keep what was observed so far. Only give up after
            # repeated invalid rounds, so one bad answer no longer discards the scenario.
            invalid_rounds += 1
            notes.append(f"round {round_idx}: invalid llm action skipped ({reason})")
            if invalid_rounds >= _MAX_INVALID_ROUNDS:
                # Same reasoning as LLMUnavailable: stop the loop, keep the observations.
                return {
                    "status": "ok",
                    "selected_match": selected_match,
                    "actions_executed": history,
                    "final_assessment": final_assessment,
                    "error_type": "InvalidLLMAction",
                    "llm_loop_error": f"llm returned invalid actions {invalid_rounds} times",
                    "notes": notes + ["llm loop stopped after repeated invalid actions; kept observations"],
                }
            continue

        action_name = llm_action.get("action")
        if action_name == "open_mock_page" and isinstance(preferred_target_url, str) and preferred_target_url:
            llm_action.setdefault("input", {})
            if isinstance(llm_action.get("input"), dict):
                llm_action["input"]["url"] = preferred_target_url
            llm_action["target"] = preferred_target_url

        if action_name == "finish_analysis":
            fa = llm_action.get("final_assessment")
            if isinstance(fa, dict):
                final_assessment = _assessment_from(fa)
            return {
                "status": "ok",
                "selected_match": selected_match,
                "actions_executed": history,
                "final_assessment": final_assessment,
                "notes": notes,
            }

        observation = execute_action(llm_action)
        llm_actions_run += 1
        row = normalize_action_observation(llm_action, observation)
        history.append(row)

        exec_info = row["observation"].get("execution", {})
        if (
            exec_info.get("real_service_used")
            or exec_info.get("real_secret_observed")
            or (
                exec_info.get("non_localhost_sensitive_transmission")
                and not (
                    exec_info.get("target_url_emulation_used")
                    and not exec_info.get("target_url_emulation_failed")
                    and not exec_info.get("real_service_used")
                )
            )
        ):
            notes.append("safety violation observed; stopping execution")
            final_assessment["safety_notes"].append("execution stopped due to safety violation")
            return {
                "status": "error",
                "selected_match": selected_match,
                "actions_executed": history,
                "final_assessment": final_assessment,
                "notes": notes,
            }

    # Measured: 3b-7b models kept collecting until max_rounds and never finished, so their
    # verdict was always the default 0. Ask once for a verdict on everything observed.
    notes.append("maximum dynamic rounds reached before finish_analysis")
    try:
        closing_prompt = build_next_action_prompt_compact(
            vector_fingerprint=vector_fingerprint,
            selected_match=selected_match,
            scenario_doc=scenario_doc,
            observation_history=history,
            round_index=max_rounds,
            max_rounds=max_rounds,
        )
        closing = _ask_llm(build_agent_system_prompt(), closing_prompt + _MAX_ROUNDS_ASSESSMENT_HINT, deadline, enable_llm)
        fa = closing.get("final_assessment") if isinstance(closing, dict) else None
        if isinstance(fa, dict):
            final_assessment = _assessment_from(fa)
            notes.append("final_assessment requested after max rounds")
    except (_LLMDeadline, LLMCallError):
        pass
    return {
        "status": "max_rounds_reached",
        "selected_match": selected_match,
        "actions_executed": history,
        "final_assessment": final_assessment,
        "notes": notes,
    }
