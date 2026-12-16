"""One synchronous judgment immediately after a completed patch."""
from dataclasses import asdict
import hashlib
import os
import time
from . import providers
from .contracts import (
    MATERIAL_MAX_CHARS, SessionRef, ToolCompleted, ToolFault, patch_operations,
)
from .evidence import build_packet, review_workspace
from .prompting import load_system_prompt
from .provider_contract import parse_feedback
from .runtime import RuntimeSettings, PROVIDER_TIMEOUT_SEC
from .storage import Journal


def record_read_status(details, trace, *, recovered=False):
    # Keep categories only. No paths, queries, source text or error messages.
    for entry in trace:
        if entry.get("fault") or entry.get("incomplete"):
            tool = entry.get("name")
            code = entry.get("code") or ("partial" if entry.get("incomplete") else "unknown")
            details.update(tool=tool if tool in ("read_file", "search_repo") else "other",
                           code=code if code in ("missing", "mcp_input", "mcp_path", "mcp_git",
                                                 "io", "partial") else "unknown",
                           recovered=recovered and not entry.get("incomplete"))
            if entry.get("fault"):
                break


class ReviewCancellation:
    def __init__(self, journal, attempt, event):
        self.journal, self.attempt, self.event = journal, attempt, event

    def is_set(self):
        return bool(self.event is not None and self.event.is_set()) or self.journal.cancelled(self.attempt)


class NudgeCore:
    def __init__(self, settings: RuntimeSettings, *, dispatch=None, log_error=None):
        self.settings = settings
        self.dispatch = dispatch or providers.call_codex_result
        self.log_error = log_error or (lambda message: None)
        self.journal = Journal(settings.paths.data_dir, model=settings.model)

    def start_round(self, session: SessionRef, request: str, goal: str = ""):
        return self.journal.start_round(session, request, goal)

    def process_event(self, session: SessionRef, event: ToolCompleted, *, cancel_event=None):
        events = (event,)
        response = event.tool_response
        succeeded = (isinstance(response, str) and
                     (response.startswith("Success") or
                      response.startswith("Exit code: 0") and
                      any(line.startswith("Success.") for line in response.splitlines()))
                     or isinstance(response, dict) and
                     (response.get("success") is True
                      or type(response.get("exit_code")) is int and response["exit_code"] == 0
                      or isinstance(response.get("output"), str)
                      and response["output"].startswith("Success")))
        # Some desktop FileChange completions have an empty response object.
        if not succeeded and response != {}:
            return None
        operations = patch_operations(event.modification, session.cwd, allow_external=True)
        if not operations and isinstance(event.tool_input, dict):
            name = event.tool_input.get("path") or event.tool_input.get("file_path")
            if isinstance(name, str) and name.strip() and event.modification and event.modification.startswith("path: "):
                operations = (("Update File", name, False),)
        test_only = bool(operations) and all(is_test for _, _, is_test in operations)
        reserved = self.journal.begin(session, skip_provider=test_only, cancel_event=cancel_event,
                                      patch_id=event.tool_use_id)
        if reserved is None:
            return None
        attempt, task = reserved
        started = time.monotonic()
        details = task["diagnostics"] = {"route": "unresolved"}
        dispatched = None
        cancel_event = ReviewCancellation(self.journal, attempt, cancel_event)
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise ToolFault("interrupted", "Provider review cancelled")
            workspace, route = review_workspace(session.cwd, operations)
            details["route"] = route
            if workspace is None:
                details["prepare_ms"] = round((time.monotonic() - started) * 1000)
                self.journal.finish(session, attempt, task, "skipped", reason=route)
                return None
            scope = hashlib.sha256((task["assignment"] + "\0" + os.path.normcase(workspace)).encode()).hexdigest()
            task["scope"] = scope
            task["previous_nudges"] = [
                prior for prior in task["previous_nudges"] if prior.pop("_scope", None) == scope
            ]
            if self.settings.configuration_error or self.settings.provider not in ("openai", "codex"):
                raise ToolFault("configuration", self.settings.configuration_error or "僅支援 OpenAI／Codex")
            packet = build_packet(session, task, events, workspace=workspace)
            model = self.settings.resolve_model()
            if self.settings.codex_config and not self.journal.bind_model(attempt, model):
                return None
            dispatched = time.monotonic()
            details["prepare_ms"] = round((dispatched - started) * 1000)
            run = self.dispatch(
                system_prompt=load_system_prompt(prompt_file=self.settings.paths.runtime_dir / "buddy-prompt.txt"),
                nudge_input=packet.render(), model=model,
                reasoning_effort=self.settings.reasoning_effort,
                schema_path=self.settings.paths.runtime_dir / "nudge-schema.json",
                timeout_sec=task.get("provider_timeout_sec", PROVIDER_TIMEOUT_SEC),
                workspace_root=packet.workspace,
                remaining_chars=max(0, MATERIAL_MAX_CHARS - packet.material_chars),
                log_error=self.log_error,
                cancel_event=cancel_event,
            )
            if cancel_event is not None and cancel_event.is_set():
                raise ToolFault("interrupted", "Provider review cancelled")
            details["provider_ms"] = round((time.monotonic() - dispatched) * 1000)
            record_read_status(details, run.trace, recovered=True)
            feedback = parse_feedback(run.raw_output)
            current = self.journal.finish(
                session, attempt, task, "feedback" if feedback else "silence",
                feedback=asdict(feedback) if feedback else None,
            )
            if current and feedback:
                return attempt, feedback
            return None
        except (KeyboardInterrupt, SystemExit):
            self.journal.finish(session, attempt, task, "fault", reason="interrupted")
            raise
        except Exception as exc:
            fault = exc if isinstance(exc, ToolFault) else ToolFault("internal", str(exc))
            if dispatched is not None:
                details["provider_ms"] = round((time.monotonic() - dispatched) * 1000)
            record_read_status(details, fault.evidence.get("trace", ()))
            outcome = "insufficient" if fault.kind == "insufficient" else "fault"
            self.journal.finish(session, attempt, task, outcome, reason=fault.kind)
            if not self.journal.is_current_round(session, task["round_id"]):
                return None
            raise fault
