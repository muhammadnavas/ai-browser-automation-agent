"""
api/task_manager.py
-------------------
Manages async background execution of AI Browser Automation tasks.
Handles WebSocket subscriptions for live-streaming, human approval gating,
and final report compilation.

Wires together:
  - ExtensionBrowserAdapter (Chrome Extension browser lifecycle + actions)
  - AIAgentPlanner     (LLM / heuristic decision engine)
  - All ActionType enum values (including new sub-module actions)
  - ReportGenerator    (PDF output)
"""

import asyncio
import json
import hashlib
import os
import re
import time
import uuid
import logging
from typing import Dict, List, Any, Optional, Set, Tuple
from urllib.parse import urlparse

from fastapi import WebSocket

import threading
from models.schemas import (
    TaskRequest, TaskResponse, TaskStatus, AgentStep,
    ActionType, HumanApprovalRequest, ApprovalType, DialogAction,
    BrowserAction, compute_action_fingerprint, FieldType
)
from browser.extension_adapter import ExtensionBrowserAdapter, extension_manager
from browser.controller import BrowserController
from browser.security import validate_url_security
from agents.planner import (
    AIAgentPlanner,
    clean_negations,
    domains_match,
    extract_requested_email_fields,
    extract_target_url,
    extract_requested_email_limit,
    format_email_table_output,
    is_email_open_and_summarize_goal,
    is_email_read_or_search_goal,
    is_missing_email_field,
    _extract_opened_email_record,
)
from agents.subagents import SubagentSpec, SubagentBatchResult, subagent_orchestrator
from agents.browser_subagents import register_browser_subagents, close_parent_form_review_tabs

register_browser_subagents()
from services.report_generation_service import ReportGenerator
from services.task_archive import task_archive
from services.cache_service import CacheService, default_cache_service
from services.task_file_logger import TaskFileLogger

logger = logging.getLogger("TaskManager")


class TaskManager:
    """
    Manages async background execution of AI Browser Automation tasks.

    Responsibilities:
      - Task lifecycle (create, run, complete, cancel, fail)
      - WebSocket broadcast for live step updates
      - Human approval gating (CAPTCHA / payment)
      - Executing every ActionType through the Chrome Extension
      - PDF report generation on task completion
    """

    # Terminal task metadata and reports are archived in bounded SQLite storage.

    def __init__(
        self,
        agent_version: str = "1.0.0",
        cache_service: Optional[CacheService] = None,
    ):
        self.tasks: Dict[str, TaskResponse] = {}
        self.task_history: Dict[str, TaskResponse] = {}   # persisted terminal tasks
        self.running_tasks: Dict[str, asyncio.Task] = {}  # live background asyncio tasks
        self.controllers: Dict[str, ExtensionBrowserAdapter] = {}
        self.approval_events: Dict[str, asyncio.Event] = {}
        self.cancel_events: Dict[str, asyncio.Event] = {}
        # Set = execution may proceed; cleared = cooperatively paused.
        self.pause_events: Dict[str, asyncio.Event] = {}
        self.subscribers: Dict[str, Set[WebSocket]] = {}
        self.report_generator = ReportGenerator()
        # Shared orchestration runtime; child contexts remain isolated by child ID.
        self.subagent_orchestrator = subagent_orchestrator
        self.agent_version = agent_version
        self._report_store: Dict[str, bytes] = {}  # short-lived report cache
        # Bounded structured recovery diagnostics, keyed by task id.
        self.recovery_diagnostics: Dict[str, List[Dict[str, Any]]] = {}
        self._sync_approval_lock = threading.Lock()
        try:
            self.task_history.update({task.task_id: task for task in task_archive.list_tasks()})
        except Exception as exc:
            logger.warning("Could not restore task archive: %s", exc)
        if cache_service is not None:
            self._injected_cache_service = cache_service

    def _is_cancelled(self, task_id: str) -> bool:
        """Returns True immediately if the task was marked CANCELLED or cancel event is set."""
        if task_id in self.tasks and self.tasks[task_id].status == TaskStatus.CANCELLED:
            return True
        ev = self.cancel_events.get(task_id)
        return bool(ev and ev.is_set())

    @staticmethod
    def _action_fingerprint(action: BrowserAction) -> str:
        """Stable fingerprint for detecting an identical action against an unchanged page."""
        payload = action.dict(exclude={"reasoning"}, exclude_none=True)
        # Element indices are snapshot-local. Include them only alongside the DOM fingerprint.
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @staticmethod
    def _build_milestone_graph(milestones: List[str]) -> List[Dict[str, Any]]:
        """Represent plan milestones as an ordered dependency graph (each depends on its predecessor)."""
        graph = []
        for index, title in enumerate(milestones or []):
            graph.append({
                "id": f"m{index + 1}",
                "index": index,
                "title": str(title),
                "depends_on": [f"m{index}"] if index else [],
                "status": "pending",
            })
        return graph

    @staticmethod
    def _is_task_goal_echo(action: BrowserAction, goal: str) -> bool:
        """Reject typing the entire automation instruction into a page field."""
        if action.action not in (ActionType.FILL, ActionType.FILL_FIELD, ActionType.TYPE_TEXT):
            return False
        value = str(action.text or action.value or "").strip()
        task_goal = str(goal or "").strip()
        if not value or not task_goal:
            return False
        normalize = lambda text: re.sub(r"\s+", " ", str(text).strip().lower())
        value_norm, goal_norm = normalize(value), normalize(task_goal)
        if value_norm == goal_norm:
            return True
        # A planner sometimes turns the goal URL into a search query and types
        # the whole instruction into the first visible input. Treat that as
        # task-goal leakage, not as a valid form value.
        goal_urls = re.findall(r"https?://\S+", task_goal, flags=re.I)
        return bool(
            len(value_norm) > 24
            and any(normalize(url) in value_norm for url in goal_urls)
            and any(token in value_norm for token in ("fill this", "with my data", "complete this form", "application form"))
        )

    @staticmethod
    def _unanswered_form_questions(page_info: Dict[str, Any]) -> List[str]:
        """Return live form questions that still have no observable answer.

        This is a safety check before accepting a generic form-review approval.
        It deliberately treats radio/checkbox groups with no selected option and
        Google Forms dropdowns still showing "Choose" as unanswered.
        """
        gaps: List[str] = []
        seen: Set[str] = set()
        for group in page_info.get("form_groups") or []:
            if not isinstance(group, dict):
                continue
            options = group.get("options") or []
            if not options:
                continue
            if not any(bool(option.get("selected")) for option in options if isinstance(option, dict)):
                question = str(group.get("row") or group.get("question") or "Unanswered choice").strip()
                if question and question not in seen:
                    seen.add(question)
                    gaps.append(question)

        for element in page_info.get("elements") or []:
            if not isinstance(element, dict):
                continue
            if str(element.get("role") or "").lower() != "option":
                continue
            label = str(element.get("label") or element.get("accessible_name") or "").strip()
            text = str(element.get("text") or "").strip()
            if text.lower() in {"choose", "select", "select an option"}:
                question = label or "Dropdown selection"
                if question not in seen:
                    seen.add(question)
                    gaps.append(question)

        for field in page_info.get("form_fields") or []:
            if not isinstance(field, dict) or not field.get("required"):
                continue
            current = str(field.get("current_value") or "").strip()
            if not current:
                label = str(field.get("label") or field.get("name") or "Required field").strip()
                if label not in seen:
                    seen.add(label)
                    gaps.append(label)
        return gaps

    @staticmethod
    def _refresh_milestone_graph(task: TaskResponse) -> None:
        """Refresh milestone states; only explicit verification may mark a milestone complete."""
        metadata = task.plan_metadata if isinstance(task.plan_metadata, dict) else {}
        graph = metadata.get("milestone_graph")
        if not isinstance(graph, list) or len(graph) != len(task.initial_plan or []):
            graph = TaskManager._build_milestone_graph(task.initial_plan or [])

        completed_ids = set(metadata.get("completed_milestone_ids") or [])
        active = max(0, min(int(task.current_plan_step or 0), len(graph) - 1)) if graph else -1
        completed_ids.intersection_update(node.get("id") for node in graph)
        for idx, node in enumerate(graph):
            if node.get("id") in completed_ids:
                node["status"] = "completed"
            elif idx == active:
                node["status"] = "active"
            elif idx < active:
                # Earlier steps are historical progress, not verified completion.
                node["status"] = "in_progress"
            else:
                node["status"] = "pending"
        metadata["completed_milestone_ids"] = sorted(
            completed_ids, key=lambda value: int(str(value).lstrip("m") or 0)
        )
        metadata["milestone_graph"] = graph
        task.plan_metadata = metadata

    @staticmethod
    async def _set_ui_lock(
        controller: Any,
        locked: bool,
        timeout: Optional[float] = None,
        *,
        only_if_idle: bool = False,
        task_id: Optional[str] = None,
    ) -> None:
        """Best-effort controller UI lock/unlock transition; never raises."""
        if controller is None:
            return
        if only_if_idle and task_id:
            manager = getattr(controller, "manager", None)
            task_lock = manager.get_task_lock(task_id) if manager and hasattr(manager, "get_task_lock") else None
            if task_lock is not None and task_lock.locked():
                return
        method = getattr(controller, "lock_ui" if locked else "unlock_ui", None)
        if not callable(method):
            return
        try:
            coro = method()
            if timeout is not None:
                await asyncio.wait_for(coro, timeout=timeout)
            else:
                await coro
        except Exception as exc:
            logger.debug("UI %s transition skipped: %s", "lock" if locked else "unlock", exc)

    async def _sleep_or_cancel(self, task_id: str, delay: float) -> bool:
        """
        Sleeps for `delay` seconds, or returns True immediately if cancellation is triggered.
        Returns True if cancelled, False if delay expired normally.
        """
        if self._is_cancelled(task_id):
            return True
        ev = self.cancel_events.get(task_id)
        if ev:
            try:
                await asyncio.wait_for(ev.wait(), timeout=delay)
                return True
            except asyncio.TimeoutError:
                return False
        else:
            await asyncio.sleep(delay)
            return self._is_cancelled(task_id)

    # ------------------------------------------------------------------
    # Redis Task State Caching Helpers
    # ------------------------------------------------------------------

    def _generate_task_state_cache_key(
        self,
        task_id: str,
        dom_fingerprint: Optional[str] = None,
        cache_service: Optional[CacheService] = None,
    ) -> Optional[str]:
        """Generate a deterministic, safe Redis cache key for temporary task execution state."""
        cs = cache_service or getattr(self, "_injected_cache_service", None) or default_cache_service
        if not cs:
            return None
        return cs.generate_key(
            cache_type="task_state",
            agent_version=self.agent_version,
            task_or_goal=task_id,
            url="",
            dom_fingerprint=dom_fingerprint,
        )

    async def _restore_cached_task_state(
        self,
        task_id: str,
        dom_fingerprint: Optional[str] = None,
        cache_service: Optional[CacheService] = None,
    ) -> bool:
        """Restore safe temporary execution state from Redis if a valid entry exists."""
        cs = cache_service or getattr(self, "_injected_cache_service", None) or default_cache_service
        if not cs or task_id not in self.tasks:
            return False

        key = self._generate_task_state_cache_key(task_id, dom_fingerprint, cache_service=cs)
        if not key:
            return False

        try:
            def validate_state_payload(cached_obj: Any) -> bool:
                if not isinstance(cached_obj, dict):
                    return False
                if cached_obj.get("task_id") != task_id:
                    return False
                if str(cached_obj.get("agent_version", "")).strip().lower() != self.agent_version.strip().lower():
                    return False
                # Only interrupted/in-progress checkpoints are resumable. Never
                # resurrect a completed, failed, or cancelled task from stale cache.
                if cached_obj.get("status") not in {
                    TaskStatus.PAUSED.value,
                    TaskStatus.RUNNING.value,
                    TaskStatus.WAITING_APPROVAL.value,
                }:
                    return False
                if "current_step" not in cached_obj:
                    return False
                try:
                    if int(cached_obj["current_step"]) < 0:
                        return False
                except (TypeError, ValueError):
                    return False
                if not isinstance(cached_obj.get("initial_plan"), list):
                    return False
                return True

            cached_state = await cs.get_validated(key, validator=validate_state_payload)
            if cached_state:
                logger.info(f"task-state cache HIT for task '{task_id}' (key='{key}')")
                task = self.tasks[task_id]

                raw_status = cached_state.get("status")
                if raw_status:
                    try:
                        task.status = TaskStatus(raw_status)
                    except ValueError:
                        pass

                task.current_step = cached_state.get("current_step", task.current_step)
                if "initial_plan" in cached_state:
                    task.initial_plan = cached_state["initial_plan"]
                if "plan_status" in cached_state:
                    task.plan_status = cached_state["plan_status"]
                if "current_plan_step" in cached_state:
                    task.current_plan_step = cached_state["current_plan_step"]
                if "plan_metadata" in cached_state:
                    task.plan_metadata = cached_state["plan_metadata"]

                if "steps" in cached_state and isinstance(cached_state["steps"], list):
                    restored_steps = []
                    for step_dict in cached_state["steps"]:
                        try:
                            restored_steps.append(AgentStep.model_validate(step_dict))
                        except Exception:
                            pass
                    if restored_steps:
                        task.steps = restored_steps

                if "context" in cached_state and isinstance(cached_state["context"], dict):
                    from models.schemas import TaskContext
                    try:
                        task.context = TaskContext.model_validate(cached_state["context"])
                    except Exception:
                        pass

                return True
            else:
                logger.info(f"task-state cache MISS for task '{task_id}' (key='{key}')")
                return False
        except Exception as exc:
            logger.warning(f"task-state cache lookup failed (Redis failure, non-fatal): {exc}")
            return False

    async def _save_cached_task_state(
        self,
        task_id: str,
        dom_fingerprint: Optional[str] = None,
        cache_service: Optional[CacheService] = None,
    ) -> bool:
        """Sanitize and persist safe temporary execution state in Redis."""
        cs = cache_service or getattr(self, "_injected_cache_service", None) or default_cache_service
        if not cs or task_id not in self.tasks:
            return False

        key = self._generate_task_state_cache_key(task_id, dom_fingerprint, cache_service=cs)
        if not key:
            return False

        try:
            task = self.tasks[task_id]
            safe_steps = []
            for step in task.steps:
                if hasattr(step, "model_dump"):
                    safe_steps.append(step.model_dump())
                elif isinstance(step, dict):
                    safe_steps.append(step)

            payload = {
                "task_id": task.task_id,
                "agent_version": self.agent_version,
                "status": task.status.value if hasattr(task.status, "value") else str(task.status),
                "current_step": task.current_step,
                "initial_plan": task.initial_plan,
                "plan_status": task.plan_status,
                "current_plan_step": task.current_plan_step,
                "plan_metadata": task.plan_metadata,
                "steps": safe_steps,
                "context": task.context.model_dump() if hasattr(task, "context") else None,
                "updated_at": task.updated_at,
            }

            sanitized_payload = cs.sanitize_sensitive_data(payload)
            logger.info(f"task-state cache SET for task '{task_id}' (key='{key}')")
            return await cs.set(key, sanitized_payload, ttl=600)
        except Exception as exc:
            logger.warning(f"task-state cache SET failed (Redis failure, non-fatal): {exc}")
            return False

    async def _invalidate_cached_task_state(
        self,
        task_id: str,
        dom_fingerprint: Optional[str] = None,
        cache_service: Optional[CacheService] = None,
    ) -> bool:
        """Delete temporary task execution state from Redis when task reaches a terminal state."""
        cs = cache_service or getattr(self, "_injected_cache_service", None) or default_cache_service
        if not cs:
            return False

        key = self._generate_task_state_cache_key(task_id, dom_fingerprint, cache_service=cs)
        if not key:
            return False

        try:
            logger.info(f"task-state cache INVALIDATED for task '{task_id}' (key='{key}')")
            return await cs.delete(key)
        except Exception as exc:
            logger.warning(f"task-state cache INVALIDATED failed (Redis failure, non-fatal): {exc}")
            return False

    async def extract_page_data_cached(
        self,
        controller: Any,
        task_or_goal: str = "",
        dom_fingerprint: Optional[str] = None,
        extraction_context: str = "page_data",
        cache_service: Optional[CacheService] = None,
    ) -> Dict[str, Any]:
        """Extract page data with Redis caching for intermediate extraction results."""
        from extraction import cached_extraction
        cs = cache_service or getattr(self, "_injected_cache_service", None) or default_cache_service
        url = getattr(controller, "current_url", "") or (
            getattr(controller.current_page, "url", "") if getattr(controller, "current_page", None) else ""
        )
        return await cached_extraction(
            cache_service=cs,
            agent_version=self.agent_version,
            extractor_fn=controller.extract_page_data,
            url=url,
            dom_fingerprint=dom_fingerprint,
            task_or_goal=task_or_goal,
            extraction_context=extraction_context,
        )

    # ------------------------------------------------------------------
    # History (durable and bounded)
    # ------------------------------------------------------------------

    def _record_terminal_task(self, task: TaskResponse) -> None:
        """Persist terminal task metadata/report and keep only a bounded hot cache."""
        try:
            task_archive.save_task(task, self._report_store.get(task.task_id))
        except Exception:
            logger.exception("Failed to archive terminal task %s", task.task_id)
        # Clear sensitive task vault upon task termination
        try:
            from backend.security import clear_task_vault
            clear_task_vault(task.task_id)
        except Exception:
            pass
        self.task_history[task.task_id] = task
        while len(self.task_history) > task_archive.max_tasks:
            oldest_id = min(self.task_history, key=lambda key: self.task_history[key].updated_at)
            self.task_history.pop(oldest_id, None)
        self._report_store.pop(task.task_id, None)

    # ------------------------------------------------------------------
    # Task creation
    # ------------------------------------------------------------------

    def create_task(self, req: TaskRequest, user_id: str = "default_user") -> TaskResponse:
        task_id = f"task-{uuid.uuid4().hex[:8]}"
        now = time.time()

        # Check task goal against security policy (blocking Tier 1 secrets)
        from backend.security import check_goal_policy, get_task_vault
        is_allowed, reason = check_goal_policy(req.goal, task_id=task_id)
        if not is_allowed:
            from backend.security import redact_text, get_security_user_message, strip_internal_placeholders
            user_error = get_security_user_message(reason)
            clean_goal = strip_internal_placeholders(redact_text(req.goal), replacement="[protected]")
            task_resp = TaskResponse(
                task_id=task_id,
                user_id=user_id,
                goal=clean_goal,
                status=TaskStatus.FAILED,
                error=user_error,
                created_at=now,
                updated_at=now,
                max_steps=req.max_steps,
                steps=[],
                extracted_data=[],
                reports={},
            )
            self._record_terminal_task(task_resp)
            return task_resp

        # Sanitize and vault authorized contact info in the user goal
        vault = get_task_vault(task_id, calling_task_id=task_id)
        sanitized_goal = vault.sanitize_and_vault_text(req.goal)
        req.goal = sanitized_goal

        task_resp = TaskResponse(
            task_id=task_id,
            user_id=user_id,
            goal=req.goal,
            status=TaskStatus.PENDING,
            created_at=now,
            updated_at=now,
            max_steps=req.max_steps,
            steps=[],
            extracted_data=[],
            reports={},
        )
        self.tasks[task_id] = task_resp
        return task_resp

    async def run_subagent_batch(
        self,
        parent_task_id: str,
        specs: List[SubagentSpec],
        *,
        fail_fast: bool = False,
        shared_memory: Optional[Dict[str, Any]] = None,
    ) -> SubagentBatchResult:
        """Run registered child workers under an existing parent task."""
        if parent_task_id not in self.tasks and parent_task_id not in self.task_history:
            raise KeyError(f"Parent task {parent_task_id} not found")
        return await self.subagent_orchestrator.run_batch(
            parent_task_id, specs, fail_fast=fail_fast, shared_memory=shared_memory
        )

    def register_subagent_worker(self, role: str, worker: Any) -> None:
        """Register a role-specific async worker without replacing the main executor."""
        self.subagent_orchestrator.register_worker(role, worker)

    async def _delegate_from_live_page(
        self,
        task_id: str,
        planner: Any,
        goal: str,
        page_info: Dict[str, Any],
    ) -> None:
        """Run a small, deduplicated read-only delegation batch on a live page."""
        task = self.tasks.get(task_id)
        if task is None or self._is_cancelled(task_id):
            return
        metadata = task.plan_metadata if isinstance(task.plan_metadata, dict) else {}
        attempts = metadata.setdefault("runtime_delegation_attempts", [])
        if not isinstance(attempts, list):
            attempts = []
            metadata["runtime_delegation_attempts"] = attempts
        if len(attempts) >= 6:
            return

        # Never launch child tabs while the current page is asking for passwords,
        # OTPs, or other authentication input.
        from backend.security import is_auth_field
        auth_fields = (page_info.get("form_fields") or []) + (page_info.get("elements") or [])
        if any(is_auth_field(field) for field in auth_fields):
            return

        raw_url = str(page_info.get("browser_tab_url") or page_info.get("url") or "").strip()
        if not raw_url:
            return
        safe, reason, normalized = await asyncio.to_thread(validate_url_security, raw_url, True)
        if not safe or not normalized:
            logger.info("Runtime delegation skipped for task %s: unsafe live URL (%s)", task_id, reason)
            return

        parsed = urlparse(normalized)
        # Drop query parameters (which can contain search terms or identifiers),
        # but preserve the fragment because many SPAs encode the current view there.
        live_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        if parsed.fragment:
            live_url += f"#{parsed.fragment}"
        headings = [str(x)[:120] for x in (page_info.get("headings") or [])[:8]]
        visible_controls = []
        for element in (page_info.get("elements") or [])[:15]:
            if isinstance(element, dict):
                visible_controls.append({
                    "tag": str(element.get("tag") or "")[:20],
                    "role": str(element.get("role") or "")[:25],
                    "text": str(element.get("text") or "")[:70],
                    "label": str(element.get("aria_label") or element.get("label") or "")[:70],
                })
        page_signature = hashlib.sha256(
            json.dumps(
                {
                    "url": live_url,
                    "title": str(page_info.get("title") or "")[:160],
                    "headings": headings,
                    "controls": visible_controls,
                    "dom_fingerprint": getattr(task.context, "last_dom_fingerprint", None),
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        if any(isinstance(item, dict) and item.get("page_signature") == page_signature for item in attempts):
            return

        # Reserve the page before awaiting the LLM/workers, preventing duplicate
        # delegation if another execution callback observes the same snapshot.
        attempt = {
            "page_signature": page_signature,
            "url": live_url[:700],
            "step": int(getattr(task, "current_step", 0) or 0) + 1,
            "status": "planning",
            "roles": [],
            "created_at": time.time(),
        }
        attempts.append(attempt)
        metadata["runtime_delegation_attempts"] = attempts[-6:]
        task.plan_metadata = metadata

        try:
            from agents.delegation import plan_runtime_subagent_specs
            prior_history = [
                {"role": role, "status": status, "goal": goal_text, "url": item.get("url")}
                for item in attempts[:-1] if isinstance(item, dict)
                for role, status, goal_text in zip(
                    item.get("roles", []),
                    item.get("statuses", []),
                    item.get("goals", []),
                )
            ][-8:]
            specs = await plan_runtime_subagent_specs(
                planner=planner,
                goal=goal,
                current_url=live_url,
                page_info=page_info,
                recent_history=prior_history,
            )
            attempt["roles"] = [spec.role for spec in specs]
            attempt["goals"] = [spec.goal for spec in specs]
            if not specs:
                attempt["status"] = "no_delegation_needed"
                return

            # Runtime reconnaissance must inspect the exact active task tab,
            # not a duplicate tab with potentially different SPA/session state.
            # Only the three registered read-only roles receive this capability.
            for spec in specs:
                if spec.role in {"navigation", "research", "interaction"}:
                    spec.input["use_parent_tab"] = True

            if self._is_cancelled(task_id):
                attempt["status"] = "cancelled"
                return
            batch = await self.run_subagent_batch(task_id, specs, shared_memory={"planner": planner, "controller": self.controllers.get(task_id), "observation_lock": asyncio.Lock()})
            attempt["statuses"] = [item.status.value for item in batch.results]
            attempt["status"] = batch.status
            attempt["summary"] = batch.summary

            from backend.security import redact_sensitive_data
            batch_evidence = []
            for child in batch.results:
                output = child.output if isinstance(child.output, dict) else {"result": str(child.output or "")}
                output = redact_sensitive_data(output, mask_tier3=True)
                if isinstance(output, dict):
                    output = dict(output)
                    if isinstance(output.get("page_text"), str):
                        output["page_text"] = output["page_text"][:3500]
                    if isinstance(output.get("links"), list):
                        output["links"] = output["links"][:12]
                    if isinstance(output.get("controls"), list):
                        output["controls"] = output["controls"][:35]
                evidence_item = {
                    "subagent_id": child.subagent_id,
                    "role": child.role,
                    "status": child.status.value,
                    "goal": child.goal,
                    "output": output,
                    "error": str(child.error or "")[:300],
                }
                batch_evidence.append(evidence_item)
                task.context.extracted_snippets.append({
                    "source": "runtime_subagent",
                    **evidence_item,
                    "url": live_url[:700],
                })
            # TaskContext's prompt helper includes the latest snippet. Add one
            # compact aggregate so the master planner sees every specialist's
            # evidence from this batch, not just the last worker's result.
            task.context.extracted_snippets.append({
                "source": "runtime_subagent_batch",
                "url": live_url[:700],
                "specialists": batch_evidence[:2],
            })
            task.context.extracted_snippets = task.context.extracted_snippets[-20:]
            logger.info(
                "Runtime delegation completed for task %s on %s: roles=%s status=%s",
                task_id, live_url, attempt["roles"], attempt["status"],
            )
            await self.broadcast_task_update(task_id)
            await self._save_cached_task_state(task_id)
        except Exception as exc:
            attempt["status"] = "failed"
            attempt["error"] = str(exc)[:300]
            logger.warning("Runtime delegation failed safely for task %s: %s", task_id, exc)

    # ------------------------------------------------------------------
    # WebSocket pub/sub
    # ------------------------------------------------------------------

    async def register_subscriber(self, task_id: str, websocket: WebSocket) -> None:
        if task_id not in self.subscribers:
            self.subscribers[task_id] = set()
        self.subscribers[task_id].add(websocket)

    async def unregister_subscriber(self, task_id: str, websocket: WebSocket) -> None:
        if task_id in self.subscribers:
            self.subscribers[task_id].discard(websocket)

    async def broadcast_task_update(self, task_id: str) -> None:
        if task_id not in self.subscribers or task_id not in self.tasks:
            return

        from backend.security import redact_sensitive_data, sanitize_user_facing_error, strip_internal_placeholders
        task = self.tasks[task_id]
        is_explicit_contact = any(k in (getattr(task, "goal", "") or "").lower() for k in ["contact", "email", "phone", "address", "directory", "lead", "who to call"])
        try:
            task_data = redact_sensitive_data(
                task.model_dump(),
                mask_tier3=not is_explicit_contact,
                preserve_contact_info=is_explicit_contact,
            )
            # The inspector fetches detailed events on demand; keep WebSocket updates small.
            task_data["execution_trace"] = []
            if task_data.get("error"):
                task_data["error"] = sanitize_user_facing_error(task_data["error"])
            if task_data.get("goal"):
                task_data["goal"] = strip_internal_placeholders(task_data["goal"])
            if task_data.get("steps"):
                for s in task_data["steps"]:
                    if isinstance(s, dict):
                        if s.get("error"):
                            s["error"] = sanitize_user_facing_error(s["error"])
                        if s.get("reasoning"):
                            s["reasoning"] = strip_internal_placeholders(s["reasoning"])
        except Exception as exc:
            logger.error("Failed to sanitize task broadcast, failing closed: %s", exc)
            task_data = {
                "task_id": task_id,
                "goal": "[protected]",
                "status": task.status.value if hasattr(task.status, "value") else str(task.status),
                "error": "This action cannot be completed due to security restrictions.",
            }
        dead: Set[WebSocket] = set()
        for ws in self.subscribers[task_id]:
            try:
                await ws.send_json(task_data)
            except Exception:
                dead.add(ws)
        for ws in dead:
            self.subscribers[task_id].discard(ws)

    # ------------------------------------------------------------------
    # Main execution loop
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_resume_checkpoint(checkpoint: Any, page_info: Dict[str, Any]) -> Tuple[bool, str]:
        """Fail closed unless the freshly inspected tab matches the saved page URL."""
        if not isinstance(checkpoint, dict):
            return False, "No page checkpoint was saved for this task."
        expected_url = str(checkpoint.get("url") or "").strip()
        actual_url = str(page_info.get("url") or "").strip()
        if not expected_url or not actual_url:
            return False, "The saved or current browser URL is unavailable."
        if actual_url.rstrip("/") != expected_url.rstrip("/"):
            return False, (
                "The live browser page does not match the saved checkpoint. "
                f"Expected {expected_url}, found {actual_url}. No action was executed."
            )
        return True, "Live browser URL matches the saved checkpoint."

    def _record_execution_trace(self, task: TaskResponse, event_type: str, step_number: int, data: Dict[str, Any]) -> None:
        """Store bounded, redacted observability events without changing agent decisions."""
        try:
            from backend.security import redact_sensitive_data
            safe_data = redact_sensitive_data(data, mask_tier3=True)
            events = getattr(task, "execution_trace", None)
            if events is None:
                task.execution_trace = []
                events = task.execution_trace
            events.append({
                "event_id": f"{task.task_id}:{step_number}:{event_type}:{int(time.time() * 1000)}",
                "event_type": event_type,
                "step_number": step_number,
                "timestamp": time.time(),
                "data": safe_data,
            })
            # Keep a bounded trace; DOM snapshots are relatively expensive to retain.
            if len(events) > 150:
                del events[:-150]
        except Exception:
            logger.exception("Could not record execution inspector event for task %s", getattr(task, "task_id", "unknown"))

    async def run_task_execution(self, task_id: str, req: TaskRequest) -> None:
        """Drive a full browser automation task through its step loop."""
        if task_id not in self.tasks:
            return

        task = self.tasks[task_id]
        task_log = TaskFileLogger(task_id)
        task_log.event("task_started", {"goal": req.goal, "start_url": req.start_url, "max_steps": req.max_steps, "restored_checkpoint": False})
        restored_checkpoint = await self._restore_cached_task_state(task_id)
        task_log.event("checkpoint_restore", {"restored": bool(restored_checkpoint), "initial_plan": getattr(task, "initial_plan", [])})
        task.status = TaskStatus.RUNNING
        task.updated_at = time.time()
        await self.broadcast_task_update(task_id)

        # Chrome Extension is the only supported browser execution engine.
        # Never launch a managed browser or silently fall back to another engine.
        if not extension_manager.is_connected:
            task.status = TaskStatus.FAILED
            task.plan_status = "failed"
            task.error = "Chrome Extension is disconnected. Connect the extension in Chrome before starting a task."
            task.updated_at = time.time()
            self._record_terminal_task(task)
            task_log.close("failed", {"error": task.error})
            await self.broadcast_task_update(task_id)
            await self._save_cached_task_state(task_id)
            return

        use_extension = True
        controller = ExtensionBrowserAdapter(
            task_id=task_id,
            show_badges=req.show_badges,
            screenshots_dir="screenshots",
        )
        self.controllers[task_id] = controller
        planner = AIAgentPlanner()
        trajectory_history: List[Dict[str, Any]] = []
        user_approval_input: Optional[str] = None   # stores last human approval reply

        # Preserve checkpointed context when resuming an existing task. Clearing it
        # here would discard the very history needed for safe continuation.
        if not restored_checkpoint:
            task.context.clear()

        # My Context is retrieved initially and refreshed on-demand when a live
        # page exposes new form fields. The goal alone is often too broad to find
        # documents/memories relevant to a specific field (e.g. portfolio, degree).
        from backend.db.database import async_session_factory, is_db_available
        from backend.services.context_retrieval_service import context_retrieval_service
        last_context_query_signature = None

        async def refresh_my_context(reason: str, page_info: Optional[Dict[str, Any]] = None) -> None:
            nonlocal last_context_query_signature
            page_info = page_info if isinstance(page_info, dict) else {}
            labels = []
            for field in (page_info.get("form_fields") or []) + (page_info.get("elements") or []):
                if not isinstance(field, dict):
                    continue
                label = (
                    field.get("label") or field.get("accessible_name") or field.get("aria_label")
                    or field.get("placeholder") or field.get("name") or field.get("text")
                )
                if label:
                    label = re.sub(r"\s+", " ", str(label)).strip()
                    if label and label not in labels:
                        labels.append(label[:100])
                if len(labels) >= 35:
                    break
            # Add page headings/title so documents are retrieved against the actual
            # form's subject, not just the user's short original instruction.
            headings = [str(x).strip()[:100] for x in (page_info.get("headings") or [])[:8] if str(x).strip()]
            query = " ".join([req.goal, str(page_info.get("title") or ""), *headings, *labels]).strip()
            query_signature = hashlib.sha256(query.lower().encode("utf-8")).hexdigest()
            if query_signature == last_context_query_signature:
                return
            last_context_query_signature = query_signature

            if not is_db_available() or not async_session_factory:
                task_log.event("my_context_unavailable", {
                    "reason": reason, "database_available": bool(is_db_available()),
                    "session_factory_available": bool(async_session_factory),
                    "user_id": getattr(task, "user_id", None),
                })
                logger.warning("My Context unavailable for task %s: database is not configured/available", task_id)
                last_context_query_signature = None  # Retry on the next live page if DB becomes available.
                return

            try:
                user_id = str(getattr(task, "user_id", None) or os.getenv("APP_USER_ID", "default_user"))
                async with async_session_factory() as session:
                    retrieved = await context_retrieval_service.retrieve_relevant_context(
                        db=session,
                        user_id=user_id,
                        goal=query,
                    )
                previous = task.context.retrieved_context if isinstance(task.context.retrieved_context, dict) else {}
                old_profile = previous.get("profile") if isinstance(previous.get("profile"), dict) else {}
                new_profile = retrieved.get("profile") if isinstance(retrieved.get("profile"), dict) else {}
                merged_profile = {**old_profile, **new_profile}
                old_docs = previous.get("documents") or []
                new_docs = retrieved.get("documents") or []
                old_mems = previous.get("memories") or []
                new_mems = retrieved.get("memories") or []
                def merge_by_id(items):
                    merged = {}
                    for item in items:
                        if isinstance(item, dict):
                            merged[str(item.get("id") or json.dumps(item, sort_keys=True))] = item
                    return list(merged.values())
                merged_docs = merge_by_id([*old_docs, *new_docs])
                merged_mems = merge_by_id([*old_mems, *new_mems])
                formatted = context_retrieval_service._format_prompt_block(
                    merged_profile or None, merged_docs, merged_mems
                )
                task.context.retrieved_context = {
                    "user_id": user_id,
                    "has_context": bool(merged_profile or merged_docs or merged_mems),
                    "profile": merged_profile or None,
                    "documents": merged_docs,
                    "memories": merged_mems,
                    "formatted_prompt": formatted,
                }
                task_log.event("my_context_retrieved", {
                    "reason": reason, "user_id": user_id, "query": query[:1200],
                    "has_context": task.context.retrieved_context["has_context"],
                    "profile_fields": sorted(merged_profile.keys()),
                    "documents": [{"id": d.get("id"), "filename": d.get("filename")} for d in merged_docs],
                    "memory_categories": [m.get("category") for m in merged_mems],
                })
                logger.info(
                    "My Context refreshed for task %s (%s): profile=%s documents=%s memories=%s",
                    task_id, reason, bool(merged_profile), len(merged_docs), len(merged_mems),
                )
            except Exception as ctx_exc:
                task_log.event("my_context_retrieval_failed", {
                    "reason": reason, "error": str(ctx_exc), "user_id": getattr(task, "user_id", None),
                })
                logger.exception("Could not retrieve My Context for task %s (%s)", task_id, reason)
                last_context_query_signature = None  # Allow a later retry after transient DB failures.

        await refresh_my_context("task_start")

        finish_verified = False

        try:
            # ── Phase 0: Generate plan and broadcast it before any browser action ──
            task.plan_status = "restoring" if restored_checkpoint else "planning"
            if not restored_checkpoint or not isinstance(task.plan_metadata, dict):
                task.plan_metadata = planner.get_plan_metadata(
                    goal=req.goal,
                    start_url=req.start_url or "",
                )
            else:
                # Keep checkpointed plan versions and recovery history intact.
                task.plan_metadata.setdefault("goal", req.goal)
                task.plan_metadata.setdefault("start_url", req.start_url or "")
            task.updated_at = time.time()
            await self.broadcast_task_update(task_id)

            plan_start_time = time.time()
            if restored_checkpoint and task.initial_plan:
                # Reuse the persisted milestone plan instead of replacing it with a
                # newly generated plan that would no longer align with saved progress.
                plan = list(task.initial_plan)
                plan_duration_ms = 0.0
                task.plan = list(plan)
                task.plan_status = "restored"
                logger.info(
                    "Task %s restored checkpoint at action %s / plan milestone %s.",
                    task_id, task.current_step, task.current_plan_step,
                )
            else:
                plan = await planner.generate_plan(
                    goal=req.goal,
                    start_url=req.start_url or "",
                )
                plan_duration_ms = round((time.time() - plan_start_time) * 1000, 1)
                task.initial_plan = plan or []
                task.plan = plan or []
                task.plan_status = "planned"
                task.current_plan_step = 0

            # Attach plan cache and reuse details to plan_metadata
            cache_info = getattr(planner, "last_plan_cache_result", None) or {
                "hit": False,
                "tier": "None",
                "source": "llm",
                "reused": False,
                "message": "Generated execution plan",
                "details": f"Generated plan with {len(plan or [])} milestones.",
            }
            cache_info["duration_ms"] = plan_duration_ms
            cache_info["plan"] = plan or []
            if task.plan_metadata is None:
                task.plan_metadata = {}
            task.plan_metadata["cache_details"] = cache_info
            task.plan_metadata["plan"] = plan or []
            task.plan_metadata["initial_plan"] = plan or []
            task.plan_metadata["milestone_graph"] = self._build_milestone_graph(plan or [])
            task.plan_metadata.setdefault("last_successful_action", None)
            task.plan_metadata.setdefault("plan_version", 1)
            task.plan_metadata.setdefault("adaptive_replan_count", 0)
            task_log.plan(int(task.plan_metadata.get("plan_version", 1) or 1), plan or [], {"cache": cache_info, "requires_live_inspection": task.plan_metadata.get("requires_live_inspection")})
            task.plan_metadata.setdefault("replan_count", 0)
            task.plan_metadata["requires_live_inspection"] = bool(
                getattr(planner, "last_plan_requires_inspection", False)
            )
            if not task.plan_metadata.get("plan_versions"):
                task.plan_metadata["plan_versions"] = [{
                    "version": 1,
                    "reason": "initial_plan",
                    "created_at": time.time(),
                    "milestones": list(plan or []),
                }]

            task.updated_at = time.time()
            await self.broadcast_task_update(task_id)
            await self._save_cached_task_state(task_id)

            # Optional master-agent delegation. Existing clients send no
            # subagent_specs and continue through the unchanged single-agent path.
            raw_subagent_specs = getattr(req, "subagent_specs", None) or []
            child_specs: List[SubagentSpec] = []
            delegation_source = "none"
            delegation_url = req.start_url or planner.extract_target_url(req.goal)

            if raw_subagent_specs:
                child_specs = [SubagentSpec.model_validate(item) for item in raw_subagent_specs]
                delegation_source = "explicit"
            else:
                from agents.delegation import plan_subagent_specs
                child_specs = await plan_subagent_specs(
                    planner=planner,
                    goal=req.goal,
                    start_url=delegation_url,
                )
                delegation_source = "llm_automatic" if child_specs else "none"

            task.plan_metadata["delegation"] = {
                "mode": delegation_source,
                "selected_roles": [spec.role for spec in child_specs],
            }
            if child_specs:
                task.plan_status = "delegating"
                task.updated_at = time.time()
                await self.broadcast_task_update(task_id)

                child_batch = await self.run_subagent_batch(task_id, child_specs)
                all_child_results = list(child_batch.results)
                task.plan_metadata["subagent_batch_status"] = child_batch.status
                task.plan_metadata["subagent_summary"] = child_batch.summary

                # One bounded collaboration round: the master reviews the first
                # batch and may request targeted missing evidence or an alternate
                # read-only worker after a failure. No unbounded agent loops.
                if delegation_source == "llm_automatic":
                    try:
                        from agents.delegation import plan_followup_subagent_specs
                        prior_result_payload = [
                            {
                                "role": item.role,
                                "status": item.status.value,
                                "goal": item.goal,
                                "error": item.error,
                                "output": item.output if isinstance(item.output, dict) else {},
                            }
                            for item in child_batch.results
                        ]
                        followup_specs = await plan_followup_subagent_specs(
                            planner, req.goal, delegation_url, prior_result_payload
                        )
                        if followup_specs:
                            followup_batch = await self.run_subagent_batch(task_id, followup_specs)
                            all_child_results.extend(followup_batch.results)
                            task.plan_metadata["followup_delegation"] = {
                                "selected_roles": [spec.role for spec in followup_specs],
                                "status": followup_batch.status,
                                "summary": followup_batch.summary,
                            }
                    except Exception as followup_error:
                        logger.warning(
                            "Master follow-up delegation skipped for task %s: %s",
                            task_id, followup_error,
                        )

                task.plan_metadata["subagent_results_count"] = len(all_child_results)
                for child_result in all_child_results:
                    output = child_result.output
                    if isinstance(output, dict):
                        output = dict(output)
                        if isinstance(output.get("page_text"), str):
                            output["page_text"] = output["page_text"][:6000]
                        if isinstance(output.get("evidence_excerpt"), str):
                            output["evidence_excerpt"] = output["evidence_excerpt"][:1200]
                        if isinstance(output.get("links"), list):
                            output["links"] = output["links"][:20]
                    task.context.extracted_snippets.append({
                        "source": "subagent",
                        "subagent_id": child_result.subagent_id,
                        "role": child_result.role,
                        "status": child_result.status.value,
                        "goal": child_result.goal,
                        "output": output,
                        "error": child_result.error,
                    })
                task.context.extracted_snippets = task.context.extracted_snippets[-20:]
                task.plan_status = "planned"
                task.updated_at = time.time()
                await self.broadcast_task_update(task_id)
                await self._save_cached_task_state(task_id)

            # Cancellation may arrive while delegated workers are running, before
            # the main executor has initialized its pause/cancel events.
            if task.status == TaskStatus.CANCELLED:
                task.plan_status = "cancelled"
                task.updated_at = time.time()
                await self.broadcast_task_update(task_id)
                return

            # ── Phase 1: Start browser and navigate ────────────────────────────
            target_goal_url = planner.extract_target_url(req.goal)
            effective_start_url = req.start_url
            resume_checkpoint = (
                task.plan_metadata.get("execution_checkpoint")
                if restored_checkpoint and isinstance(task.plan_metadata, dict)
                else None
            )
            if restored_checkpoint:
                if not isinstance(resume_checkpoint, dict) or not resume_checkpoint.get("url"):
                    raise RuntimeError(
                        "Cannot safely resume: the restored task has no verified page checkpoint. "
                        "Start a new task after checking the browser state."
                    )
                effective_start_url = str(resume_checkpoint["url"])
            if (not effective_start_url or effective_start_url in ("https://www.google.com", "about:blank")) and target_goal_url:
                effective_start_url = target_goal_url

            if effective_start_url and effective_start_url not in ("about:blank",):
                safe, reason, normalized = await asyncio.to_thread(
                    validate_url_security, effective_start_url, True
                )
                if not safe:
                    if "DNS resolution failed" in str(reason):
                        raise ValueError(f"Navigation failed: Unable to connect to '{effective_start_url}' because DNS resolution failed. Please check your internet connection.")
                    raise ValueError(f"Initial navigation blocked by security policy: {reason}")
                effective_start_url = normalized

            if use_extension:
                await controller.start(effective_start_url)
            else:
                await controller.start()

                if effective_start_url:
                    await controller.navigate(effective_start_url)

            # current_step is the last fully recorded action; continue at the next
            # step number. The extension opens a fresh task tab, so the planner must
            # inspect the live page before acting rather than replaying old commands.
            step_num = max(1, int(task.current_step or 0) + 1) if restored_checkpoint else 1
            consecutive_failures = 0
            consecutive_no_progress = 0
            tab_reopen_attempts = 0
            last_no_progress_fingerprint = None
            task.plan_status = "executing"
            self.cancel_events[task_id] = asyncio.Event()
            self.pause_events[task_id] = asyncio.Event()
            self.pause_events[task_id].set()
            await self.broadcast_task_update(task_id)
            while (
                step_num <= req.max_steps
                and task.status in (TaskStatus.RUNNING, TaskStatus.PAUSED)
                and not self._is_cancelled(task_id)
            ):
                # Pause is cooperative: let an in-flight browser action finish,
                # unlock while paused so the user can interact, then re-lock on resume.
                pause_gate = self.pause_events[task_id]
                if not pause_gate.is_set() or task.status == TaskStatus.PAUSED:
                    await self._set_ui_lock(controller, False)
                    await pause_gate.wait()
                    if self._is_cancelled(task_id):
                        break
                    await self._set_ui_lock(controller, True)
                if self._is_cancelled(task_id):
                    break
                if task.status == TaskStatus.PAUSED:
                    continue
                await self._set_ui_lock(controller, True)
                step_start = time.time()

                # ── Guard: distinguish a closed tab from a lost extension connection ──
                if use_extension and task_id in controller.manager.disconnected_tasks:
                    logger.error(f"Task {task_id} stopping: Chrome extension connection was lost.")
                    task.status = TaskStatus.FAILED
                    task.plan_status = "failed"
                    task.error = (
                        "Chrome Extension disconnected during execution. "
                        "Reconnect the extension and start a new task; the previous "
                        "browser session cannot be safely resumed."
                    )
                    break

                if use_extension and task_id in controller.manager.closed_tasks:
                    user_closed = task_id in getattr(controller.manager, "user_closed_tasks", set())
                    task_intent_top = planner._analyze_task_intent(req.goal)
                    safe_reopen_task = task_intent_top.get("category_key") in ("email_read", "search_extraction", "navigation")
                    reopen_url = (
                        getattr(controller, "current_url", None)
                        or effective_start_url
                        or getattr(task, "url", None)
                        or extract_target_url(req.goal)
                    )
                    if (
                        not user_closed
                        and safe_reopen_task
                        and tab_reopen_attempts < 1
                        and not self._is_cancelled(task_id)
                        and hasattr(controller, "reopen_tab")
                        and reopen_url
                        and str(reopen_url) != "about:blank"
                    ):
                        try:
                            await controller.reopen_tab(str(reopen_url))
                            tab_reopen_attempts += 1
                            consecutive_failures = 0
                            logger.warning(
                                "Task %s recovered unexpectedly closed Chrome tab by reopening %s (attempt %d/1).",
                                task_id,
                                reopen_url,
                                tab_reopen_attempts,
                            )
                        except Exception as reopen_exc:
                            logger.error("Task %s closed-tab reopen recovery failed: %s", task_id, reopen_exc)
                            task.status = TaskStatus.FAILED
                            task.plan_status = "failed"
                            task.error = f"Chrome tab closed and recovery failed: {reopen_exc}"
                            break
                    elif user_closed:
                        logger.warning(f"Task {task_id} stopping: Chrome tab was closed by user.")
                        task.status = TaskStatus.CANCELLED
                        task.plan_status = "cancelled"
                        task.error = "Chrome tab was closed by the user."
                        break
                    else:
                        logger.error(f"Task {task_id} stopping: Chrome tab recovery exhausted.")
                        task.status = TaskStatus.FAILED
                        task.plan_status = "failed"
                        task.error = "Chrome tab for task was closed and recovery was exhausted."
                        break

                # ── Guard: exit cleanly if cancellation was requested ──
                if self._is_cancelled(task_id):
                    logger.info(f"Task {task_id} cancellation detected before step {step_num}.")
                    break

                # 1. Snapshot DOM & Perform Form Discovery
                #    Retry once if content script not yet injected (tab just opened)
                page_info = await controller.parse_interactive_elements()
                task_log.dom_snapshot(step_num, page_info)
                if page_info.get("inspection_error"):
                    from browser.recovery import classify_browser_error
                    insp_reason = str(page_info.get("inspection_error_reason") or "")
                    if classify_browser_error(insp_reason) == "tab_closed":
                        user_closed = use_extension and task_id in getattr(controller.manager, "user_closed_tasks", set())
                        task_intent_insp = planner._analyze_task_intent(req.goal)
                        safe_reopen_task = task_intent_insp.get("category_key") in ("email_read", "search_extraction", "navigation")
                        reopen_url = (
                            getattr(controller, "current_url", None)
                            or effective_start_url
                            or getattr(task, "url", None)
                            or extract_target_url(req.goal)
                        )
                        if (
                            use_extension
                            and not user_closed
                            and safe_reopen_task
                            and tab_reopen_attempts < 1
                            and not self._is_cancelled(task_id)
                            and hasattr(controller, "reopen_tab")
                            and reopen_url
                            and str(reopen_url) != "about:blank"
                        ):
                            try:
                                await controller.reopen_tab(str(reopen_url))
                                tab_reopen_attempts += 1
                                page_info = await controller.parse_interactive_elements()
                                task_log.dom_snapshot(step_num, page_info)
                            except Exception as reopen_exc:
                                task.status = TaskStatus.FAILED
                                task.plan_status = "failed"
                                task.error = f"Chrome tab closed and recovery failed: {reopen_exc}"
                                task.updated_at = time.time()
                                await self.broadcast_task_update(task_id)
                                break
                        else:
                            task.status = TaskStatus.FAILED
                            task.plan_status = "failed"
                            task.error = f"Chrome tab for task {task_id} was closed ({insp_reason or 'recovery exhausted'})."
                            task.updated_at = time.time()
                            await self.broadcast_task_update(task_id)
                            break
                if page_info.get("inspection_error"):
                    logger.warning(
                        "Task %s: live DOM inspection failed; retrying before making page or auth decisions",
                        task_id,
                    )
                    if await self._sleep_or_cancel(task_id, 1.0):
                        break
                    page_info = await controller.parse_interactive_elements()
                    task_log.dom_snapshot(step_num, page_info)
                    if page_info.get("inspection_error"):
                        reason = page_info.get("inspection_error_reason")
                        detail = f" ({reason})" if reason else ""
                        task.status = TaskStatus.FAILED
                        task.plan_status = "failed"
                        task.error = (
                            f"Could not inspect the live Chrome task tab{detail}. No browser action was attempted. "
                            "Check that the Automata extension is reloaded and connected, then retry."
                        )
                        task.updated_at = time.time()
                        await self.broadcast_task_update(task_id)
                        break

                # Deterministic page-state analysis informs the planner before it
                # chooses an action. Page content is treated as evidence, never
                # as instructions.
                from agents.page_state import classify_page_state
                page_info["agent_state"] = classify_page_state(page_info)


                if default_cache_service:
                    from browser.controller import generate_dom_fingerprint
                    task.context.last_dom_fingerprint = generate_dom_fingerprint(page_info, default_cache_service)

                if use_extension and not page_info.get("elements") and not page_info.get("page_text"):
                    logger.info("DOM empty — waiting for content script to initialise, retrying in 2s…")
                    if await self._sleep_or_cancel(task_id, 2.0):
                        break
                    page_info = await controller.parse_interactive_elements()
                    if page_info.get("inspection_error"):
                        task.status = TaskStatus.FAILED
                        task.plan_status = "failed"
                        task.error = "Could not inspect the live page after the content-script retry. No browser action was attempted."
                        await self.broadcast_task_update(task_id)
                        break
                    page_info["agent_state"] = classify_page_state(page_info)

                # Refresh My Context using the actual live form labels/page context.
                # This makes retrieval responsive to fields discovered after navigation.
                await refresh_my_context("live_page_fields", page_info)

                # URL-led tasks are intentionally replanned once the actual
                # page has been inspected. This replaces speculative milestones
                # with evidence-based steps and records a visible plan version.
                plan_meta = task.plan_metadata if isinstance(task.plan_metadata, dict) else {}
                if (
                    plan_meta.get("requires_live_inspection")
                    and not plan_meta.get("inspection_plan_generated")
                    and hasattr(planner, "generate_observed_plan")
                ):
                    try:
                        observed_plan = await planner.generate_observed_plan(req.goal, page_info)
                        observed_plan = [str(item).strip() for item in (observed_plan or []) if str(item).strip()][:8]
                        if observed_plan:
                            previous_version = int(plan_meta.get("plan_version", 1) or 1)
                            next_version = previous_version + 1
                            versions = plan_meta.setdefault("plan_versions", [])
                            versions.append({
                                "version": next_version,
                                "reason": "live_page_inspection",
                                "created_at": time.time(),
                                "page_title": str(page_info.get("title") or "")[:180],
                                "page_url": str(page_info.get("browser_tab_url") or page_info.get("url") or "")[:500],
                                "milestones": list(observed_plan),
                            })
                            plan_meta["plan_version"] = next_version
                            plan_meta["replan_count"] = int(plan_meta.get("replan_count", 0) or 0) + 1
                            plan_meta["replan_reason"] = "live_page_inspection"
                            plan_meta["inspection_plan_generated"] = True
                            plan_meta["requires_live_inspection"] = False
                            plan_meta["plan"] = list(observed_plan)
                            plan_meta["initial_plan"] = list(observed_plan)
                            plan_meta["milestone_graph"] = self._build_milestone_graph(observed_plan)
                            plan_meta["completed_milestone_ids"] = []
                            cache_details = plan_meta.get("cache_details")
                            if isinstance(cache_details, dict):
                                cache_details.update({
                                    "hit": False,
                                    "tier": "Live page analysis",
                                    "source": "page_analysis",
                                    "reused": False,
                                    "message": "Generated a plan from the inspected page",
                                    "details": (
                                        f"Inspected the live page and generated {len(observed_plan)} "
                                        "evidence-based milestones."
                                    ),
                                    "plan": list(observed_plan),
                                })
                            task.plan_metadata = plan_meta
                            task_log.event("replan_generated", {"version": next_version, "reason": "live_page_inspection", "previous_plan": list(task.initial_plan or []), "revised_plan": observed_plan, "page_info": page_info})
                            task_log.plan(next_version, observed_plan, {"reason": "live_page_inspection", "page_url": page_info.get("url"), "page_title": page_info.get("title")})
                            task.initial_plan = list(observed_plan)
                            task.plan = list(observed_plan)
                            task.current_plan_step = 0
                            task.plan_status = "executing"
                            task.updated_at = time.time()
                            logger.info(
                                "Task %s refined plan to v%s after live page inspection (%s milestones).",
                                task_id, next_version, len(observed_plan),
                            )
                            await self.broadcast_task_update(task_id)
                            await self._save_cached_task_state(task_id)
                    except Exception as observed_plan_error:
                        # Do not block execution if optional milestone refinement fails.
                        # Keep the short discovery plan; the action planner still uses live DOM.
                        plan_meta["inspection_plan_generated"] = True
                        plan_meta["requires_live_inspection"] = False
                        task.plan_metadata = plan_meta
                        logger.warning(
                            "Task %s could not generate an observed-page plan; retaining discovery plan: %s",
                            task_id, observed_plan_error,
                        )

                if restored_checkpoint and resume_checkpoint is not None:
                    checkpoint_ok, checkpoint_message = self._validate_resume_checkpoint(
                        resume_checkpoint, page_info
                    )
                    if not checkpoint_ok:
                        task.status = TaskStatus.FAILED
                        task.plan_status = "failed"
                        task.error = checkpoint_message
                        task.updated_at = time.time()
                        logger.error("Task %s resume checkpoint rejected: %s", task_id, checkpoint_message)
                        await self.broadcast_task_update(task_id)
                        await self._save_cached_task_state(task_id)
                        break
                    logger.info("Task %s resume checkpoint validated: %s", task_id, checkpoint_message)
                    # Validate once before allowing any new browser action.
                    restored_checkpoint = False
                
                # Form discovery is supplied by the Chrome content-script snapshot.
                task.context.current_form_fields = page_info.get("form_fields", [])

                # Record the current URL as a visited page. Google may redirect
                # Gmail navigation to RotateCookiesPage when its session cookies
                # cannot be rotated. Do not treat that intermediate page as Gmail,
                # extract it as task data, or keep retrying actions against it.
                # Authentication decisions must use only the URL observed
                # by the latest successful extension DOM inspection. The
                # controller's cached current_url can be stale after redirects.
                _current_url = str(
                    page_info.get("browser_tab_url")
                    or page_info.get("url")
                    or ""
                ).strip()
                if _current_url:
                    task.context.record_visit(_current_url)

                # Google can briefly traverse RotateCookiesPage during Gmail
                # navigation and then return to the authenticated Gmail app.
                # Confirm the live URL before treating that transient redirect
                # as a blocking account challenge.
                if "accounts.google.com/RotateCookiesPage" in _current_url:
                    for _challenge_check in range(3):
                        await asyncio.sleep(1)
                        try:
                            live_info = await controller.parse_interactive_elements()
                            if live_info.get("inspection_error"):
                                continue
                            live_url = str(
                                live_info.get("browser_tab_url")
                                or live_info.get("url")
                                or ""
                            ).strip()
                            if live_url and "accounts.google.com/RotateCookiesPage" not in live_url:
                                page_info = live_info
                                _current_url = live_url
                                if _current_url.startswith(("https://mail.google.com/", "http://mail.google.com/")):
                                    logger.info(
                                        "Task %s: Google cookie-rotation redirect was transient; Gmail is live at %s",
                                        task_id, _current_url
                                    )
                                break
                        except Exception as challenge_check_error:
                            logger.debug(
                                "Could not confirm transient Google redirect for %s: %s",
                                task_id, challenge_check_error
                            )

                if "accounts.google.com/RotateCookiesPage" in _current_url:
                    # Google requires the account owner to resolve this session
                    # challenge. Do not attempt to bypass it or fail the whole
                    # task immediately: pause and let the user recover the same
                    # connected Chrome tab, then resume from a fresh DOM snapshot.
                    message = (
                        "Gmail is still on Google's internal cookie-rotation endpoint after repeated live checks. "
                        "This endpoint is not a user-facing recovery form and may appear blank; the agent will not "
                        "open duplicate blank tabs or attempt to bypass Google's session controls. Open Gmail "
                        "manually in the original task tab. Once Gmail is usable, return here and approve to resume. "
                        "No email has been composed or sent yet."
                    )
                    logger.warning("Task %s remains on Google's internal cookie-rotation endpoint: %s", task_id, _current_url)
                    if hasattr(controller, "unlock_ui"):
                        await controller.unlock_ui()
                    # Do not steal browser focus while waiting for manual recovery.
                    task.status = TaskStatus.WAITING_APPROVAL
                    task.plan_status = "waiting_approval"
                    task.error = message
                    task.approval_request = HumanApprovalRequest(
                        task_id=task_id,
                        type=ApprovalType.CUSTOM,
                        prompt_message=message,
                        screenshot_url=None,
                    )
                    event = asyncio.Event()
                    self.approval_events[task_id] = event
                    task.updated_at = time.time()
                    await self.broadcast_task_update(task_id)

                    if not self._is_cancelled(task_id):
                        await event.wait()

                    if self._is_cancelled(task_id) or task.status == TaskStatus.CANCELLED:
                        task.approval_request = None
                        break

                    # Approval is only a signal to check the browser again; it
                    # does not itself clear Google's account challenge. Wait for
                    # the live Chrome tab to leave RotateCookiesPage before
                    # resuming the planner, otherwise the same modal loops.
                    task.approval_request = None
                    task.status = TaskStatus.RUNNING
                    task.plan_status = "recovering_session"
                    task.error = None
                    task.updated_at = time.time()
                    await self.broadcast_task_update(task_id)

                    # The user completes Google's prompt in the separate tab.
                    # Re-navigate only the original task tab after explicit
                    # approval, then verify that Google serves the Gmail app.
                    try:
                        await controller.navigate("https://mail.google.com/mail/u/0/#inbox")
                    except Exception as navigation_error:
                        logger.warning(
                            "Could not reload original Gmail task tab after recovery for %s: %s",
                            task_id, navigation_error
                        )

                    session_recovered = False
                    recovery_deadline = time.monotonic() + 90
                    while time.monotonic() < recovery_deadline:
                        if self._is_cancelled(task_id) or task.status == TaskStatus.CANCELLED:
                            break
                        try:
                            refreshed_info = await controller.parse_interactive_elements()
                            if refreshed_info.get("inspection_error"):
                                await asyncio.sleep(2)
                                continue
                            refreshed_url = str(
                                refreshed_info.get("browser_tab_url")
                                or refreshed_info.get("url")
                                or ""
                            ).strip()
                            # Only treat recovery as complete when Gmail itself
                            # is open. Any other Google/account page is not sufficient.
                            if (
                                refreshed_url.startswith("https://mail.google.com/")
                                or refreshed_url.startswith("http://mail.google.com/")
                            ):
                                page_info = refreshed_info
                                session_recovered = True
                                break
                        except Exception as refresh_error:
                            logger.debug("Gmail session recovery check failed for %s: %s", task_id, refresh_error)
                        await asyncio.sleep(2)

                    if self._is_cancelled(task_id) or task.status == TaskStatus.CANCELLED:
                        break

                    if not session_recovered:
                        task.status = TaskStatus.FAILED
                        task.plan_status = "failed"
                        task.error = (
                            "Google's session challenge is not yet resolved. Approval cannot bypass it. "
                            "The original Gmail task tab did not load the Gmail app within 90 seconds after "
                            "the recovery step. Complete any remaining Google security prompts in the separate "
                            "recovery tab, then start a fresh task after confirming Gmail works."
                        )
                        task.updated_at = time.time()
                        await self.broadcast_task_update(task_id)
                        break

                    task.error = None
                    task.plan_status = "executing"
                    task.updated_at = time.time()
                    await self._set_ui_lock(controller, True)
                    await self.broadcast_task_update(task_id)
                    # Re-inspect the recovered Gmail page at this same step.
                    continue

                if self._is_cancelled(task_id):
                    break

                # 1.5. User-Assisted Authentication Gate (Password / OTP detection)
                from backend.security import is_auth_field, audit_logger
                auth_fields_detected = [
                    f for f in (page_info.get("form_fields", []) or [])
                    if is_auth_field(f)
                ] or [
                    el for el in (page_info.get("elements", []) or [])
                    if is_auth_field(el)
                ]
                def _get_sig_val(obj, key):
                    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
                current_auth_sig = tuple(sorted(str(_get_sig_val(f, "selector") or _get_sig_val(f, "index") or _get_sig_val(f, "name") or _get_sig_val(f, "id") or _get_sig_val(f, "field_id")) for f in auth_fields_detected)) if auth_fields_detected else None

                if auth_fields_detected and getattr(task, "_auth_confirmed_state", None) != current_auth_sig:
                    audit_logger.log_auth_event(task_id, action="paused", reason="Password or OTP input field detected on page")
                    if hasattr(controller, "unlock_ui"):
                        await controller.unlock_ui()
                    task.status = TaskStatus.WAITING_APPROVAL
                    task.plan_status = "waiting_approval"
                    from backend.security import get_security_user_message, SecurityEventType
                    auth_msg = get_security_user_message(SecurityEventType.AUTH_REQUIRED)
                    task.error = auth_msg
                    task.approval_request = HumanApprovalRequest(
                        task_id=task_id,
                        type=ApprovalType.CUSTOM,
                        prompt_message=auth_msg,
                        screenshot_url=None,  # Suppress screenshots during auth pause
                    )
                    event = asyncio.Event()
                    self.approval_events[task_id] = event
                    task.updated_at = time.time()
                    await self.broadcast_task_update(task_id)

                    if not self._is_cancelled(task_id):
                        await event.wait()

                    if self._is_cancelled(task_id) or task.status == TaskStatus.CANCELLED or (task.approval_request and task.approval_request.status == "rejected"):
                        task.status = TaskStatus.CANCELLED
                        task.plan_status = "cancelled"
                        task.approval_request = None
                        break

                    # Resuming from user-assisted authentication
                    task._auth_confirmed_state = current_auth_sig
                    task.approval_request = None
                    task.status = TaskStatus.RUNNING
                    task.plan_status = "executing"
                    task.error = None
                    user_approval_input = ""  # Ignore user_input during auth pause

                    audit_logger.log_auth_event(task_id, action="resumed", reason="User confirmed completion of authentication in browser")

                    await self._set_ui_lock(controller, True)
                    try:
                        page_info = await controller.parse_interactive_elements()
                    except Exception as refresh_exc:
                        logger.warning("Failed to refresh DOM after auth resume: %s", refresh_exc)

                if self._is_cancelled(task_id):
                    break

                # 2. Security gate check
                captcha_or_payment = await controller.check_captcha_or_payment()

                if self._is_cancelled(task_id):
                    break

                # 3. Screenshot before action
                # If sensitive auth fields are present and extension cannot guarantee reliable pixel masking, skip screenshot capture
                if use_extension and any(is_auth_field(el) for el in (page_info.get("elements", []) or [])):
                    screenshot_path, screenshot_url = None, None
                else:
                    screenshot_path, screenshot_url = await controller.capture_screenshot(
                        task_id, step_num
                    )

                if self._is_cancelled(task_id):
                    break

                # 3.5. Adaptive runtime delegation: after each meaningful live-page
                # transition, the master may request bounded read-only evidence
                # from specialists before choosing the next browser action.
                # The primary executor remains the sole authority for mutations.
                try:
                    await self._delegate_from_live_page(
                        task_id=task_id,
                        planner=planner,
                        goal=req.goal,
                        page_info=page_info,
                    )
                except Exception as delegation_error:
                    # Specialist failure must never prevent the main agent from
                    # continuing with its own fresh DOM snapshot and planner.
                    logger.warning(
                        "Runtime specialist delegation skipped for task %s: %s",
                        task_id, delegation_error,
                    )
                if self._is_cancelled(task_id):
                    break

                # 4. Planner decides next action
                milestone_metadata = task.plan_metadata if isinstance(task.plan_metadata, dict) else {}
                milestone_graph = milestone_metadata.get("milestone_graph") or self._build_milestone_graph(task.initial_plan or [])
                completed_milestone_ids = set(milestone_metadata.get("completed_milestone_ids") or [])
                active_milestone = next(
                    (node for node in milestone_graph if node.get("id") not in completed_milestone_ids),
                    None,
                )
                action = await planner.decide_next_action(
                    goal=req.goal,
                    step_number=step_num,
                    max_steps=req.max_steps,
                    page_info=page_info,
                    extracted_data=task.extracted_data,
                    trajectory_history=trajectory_history,
                    captcha_or_payment_detected=captcha_or_payment,
                    user_approval_input=user_approval_input,
                    task_context=task.context,
                    screenshot_path=screenshot_path,
                    active_milestone=active_milestone,
                )
                task_log.action(step_num, action, phase="planned", result={"active_milestone": active_milestone, "plan_version": milestone_metadata.get("plan_version", 1)})
                if action and task.initial_plan and milestone_graph:
                    # Preserve the planner's explicit milestone binding. Recomputing
                    # it from loose word overlap can mark an unrelated field as
                    # completing (for example, a name fill advancing a course choice).
                    supplied_id = str(getattr(action, "milestone_id", "") or "")
                    valid_ids = {str(node.get("id")) for node in milestone_graph}
                    if supplied_id not in valid_ids:
                        active_plan_idx = planner.determine_active_plan_step(
                            initial_plan=task.initial_plan,
                            current_action=action,
                            trajectory_history=trajectory_history,
                            page_info=page_info,
                            step_number=step_num,
                            max_steps=req.max_steps,
                        )
                        if 0 <= active_plan_idx < len(milestone_graph):
                            candidate = milestone_graph[active_plan_idx]
                            # Do not bind an action to an earlier unrelated milestone.
                            if candidate.get("id") == (active_milestone or {}).get("id"):
                                action.milestone_id = candidate.get("id")
                            elif active_milestone:
                                action.milestone_id = active_milestone.get("id")
                    elif supplied_id not in valid_ids and active_milestone:
                        action.milestone_id = active_milestone.get("id")
                elif action and active_milestone:
                    action.milestone_id = active_milestone.get("id")
                # Capture the exact page evidence and structured planner decision for inspection.
                # Never persist raw input values from form fields; the security redactor masks them.
                # Whitelist DOM metadata. Never persist input values, raw attributes,
                # or arbitrary extension payload fields in the inspector trace.
                safe_element_fields = (
                    "index", "tag", "role", "text", "aria_label", "accessible_name", "label",
                    "placeholder", "title", "selector", "disabled", "visible", "in_viewport", "center_hit",
                )
                trace_elements = []
                for element in (page_info.get("elements") or [])[:50]:
                    if isinstance(element, dict):
                        trace_elements.append({
                            key: (str(element[key])[:240] if isinstance(element[key], str) else element[key])
                            for key in safe_element_fields
                            if key in element
                        })
                trace_dom = {
                    "url": page_info.get("url") or page_info.get("browser_tab_url"),
                    "title": str(page_info.get("title") or "")[:240],
                    "headings": [str(item)[:200] for item in (page_info.get("headings") or [])[:20]],
                    "page_text": str(page_info.get("page_text") or "")[:3000],
                    "elements": trace_elements,
                    "element_count": len(page_info.get("elements") or []),
                    "form_field_count": len(page_info.get("form_fields") or []),
                    "agent_state": page_info.get("agent_state"),
                }
                self._record_execution_trace(task, "dom_snapshot", step_num, trace_dom)
                previous_action_failed = any(
                    event.get("event_type") == "action_result"
                    and event.get("data", {}).get("success") is False
                    for event in (getattr(task, "execution_trace", []) or [])[-3:]
                )
                # This is a planner decision informed by recent execution state,
                # not proof that the planner performed a separate replan operation.
                raw_action = action.model_dump() if hasattr(action, "model_dump") else {}
                safe_action = {
                    key: value for key, value in raw_action.items()
                    if key not in {"value", "text", "upload_paths", "file_path", "file_paths"}
                } if isinstance(raw_action, dict) else str(action)
                self._record_execution_trace(task, "planner_decision", step_num, {
                    "provider": getattr(planner, "provider_name", None) or getattr(planner, "provider", None),
                    "model": getattr(planner, "model_name", None) or getattr(planner, "model", None),
                    "goal": req.goal,
                    "step_number": step_num,
                    "max_steps": req.max_steps,
                    "selected_action": safe_action,
                    "reasoning": action.reasoning,
                    "previous_action_failed": previous_action_failed,
                    "dom_element_count": len(page_info.get("elements") or []),
                    "url": page_info.get("url"),
                    "screenshot_url": screenshot_url,
                })

                # Gmail is a dynamic SPA: bind Compose clicks to the fresh DOM
                # snapshot instead of trusting a brittle nth-of-type CSS selector.
                task_intent = planner._analyze_task_intent(req.goal)
                if action.action == ActionType.CLICK and task_intent.get("category_key") == "email_composition":
                    from agents.planner import find_matching_element
                    compose_candidates = [
                        el for el in (page_info.get("elements") or [])
                        if isinstance(el, dict)
                        and not el.get("disabled", False)
                        and el.get("visible", True)
                        and (
                            "compose" in str(el.get("text") or "").lower()
                            or "compose" in str(el.get("aria_label") or "").lower()
                            or "compose" in str(el.get("title") or "").lower()
                        )
                        and (el.get("tag") in ("button", "div", "span") or el.get("role") == "button")
                    ]
                    compose_target = find_matching_element(compose_candidates, "Compose")
                    if compose_target and compose_target.get("index") is not None:
                        action.element_id = int(compose_target["index"])
                        action.selector = None
                        logger.info(
                            "Rebound Gmail Compose click to fresh DOM element index %s (center_hit=%s)",
                            action.element_id, compose_target.get("center_hit")
                        )

                # Guard against planner loops: if two successful navigations have
                # already left us on the same page, do not navigate again. Switch
                # to the deterministic heuristic so it can inspect/fill/extract
                # the current page instead of burning the task step budget.
                current_page_url = (
                    page_info.get("url")
                    or getattr(controller, "current_url", "")
                    or ""
                ).rstrip("/")
                has_navigated_before = any(item.get("action") == ActionType.NAVIGATE.value for item in trajectory_history)
                is_on_valid_page = bool(current_page_url) and "about:blank" not in current_page_url and "chrome-error" not in current_page_url
                target_url_nav = action.url or planner.extract_target_url(req.goal)
                on_target_domain = bool(target_url_nav and domains_match(current_page_url, target_url_nav))

                repeated_navigation = (
                    action.action == ActionType.NAVIGATE
                    and is_on_valid_page
                    and (has_navigated_before or on_target_domain)
                )
                if repeated_navigation:
                    logger.warning(
                        "Task %s: suppressing repeated NAVIGATE to %s (current: %s); "
                        "using heuristic action selection.",
                        task_id,
                        target_url_nav,
                        current_page_url,
                    )
                    action = planner._heuristic_decide_action(
                        goal=req.goal,
                        step_number=step_num,
                        page_info=page_info,
                        extracted_data=task.extracted_data,
                        trajectory_history=trajectory_history,
                    )
                    if action.action == ActionType.NAVIGATE:
                        action = BrowserAction(
                            action=ActionType.WAIT,
                            reasoning="Already arrived at target URL. Inspecting page contents.",
                        )
                # Suppress an identical state-changing action only when the page has not changed
                # since the previous successful execution. If state changed, the action may be valid again.
                if action.action not in (
                    ActionType.WAIT, ActionType.SCROLL, ActionType.SCROLL_TO,
                    ActionType.EXTRACT, ActionType.SCREENSHOT, ActionType.FINISH,
                    ActionType.REQUEST_APPROVAL, ActionType.HOVER,
                ):
                    action_signature = self._action_fingerprint(action)
                    prior = (task.plan_metadata or {}).get("last_successful_action") if isinstance(task.plan_metadata, dict) else None
                    current_fingerprint = task.context.last_dom_fingerprint
                    if (
                        isinstance(prior, dict)
                        and prior.get("signature") == action_signature
                        and bool(current_fingerprint)
                        and prior.get("dom_fingerprint") == current_fingerprint
                        and prior.get("url") == current_page_url
                    ):
                        logger.warning(
                            "Task %s: suppressing repeated %s action against unchanged DOM state.",
                            task_id, action.action.value,
                        )
                        action = planner._heuristic_decide_action(
                            goal=req.goal,
                            step_number=step_num,
                            page_info=page_info,
                            extracted_data=task.extracted_data,
                            trajectory_history=trajectory_history,
                        )
                        if action.action not in (
                            ActionType.WAIT, ActionType.SCROLL, ActionType.SCROLL_TO,
                            ActionType.EXTRACT, ActionType.SCREENSHOT, ActionType.FINISH,
                            ActionType.REQUEST_APPROVAL, ActionType.HOVER,
                        ) and self._action_fingerprint(action) == prior.get("signature"):
                            action = BrowserAction(
                                action=ActionType.WAIT,
                                scroll_amount=500,
                                reasoning="The same action already succeeded on this unchanged page. Re-observing before choosing another action.",
                            )

                # A planner must never paste the complete task instruction or its URL
                # into a form/search field as if it were user data.
                if self._is_task_goal_echo(action, req.goal):
                    task_log.event("unsafe_goal_echo_blocked", {
                        "step": step_num,
                        "action": action.action.value,
                        "selector": action.selector,
                    }, step=step_num)
                    unanswered = self._unanswered_form_questions(page_info)
                    if unanswered:
                        action = BrowserAction(
                            action=ActionType.REQUEST_APPROVAL,
                            text=(
                                "I blocked an attempt to type the task instruction into a form field. "
                                "Please provide answers for these unanswered questions: "
                                + "; ".join(unanswered[:10])
                            ),
                            reasoning="Blocked task-goal leakage and requested the actual missing form answers.",
                        )
                    else:
                        action = BrowserAction(
                            action=ActionType.WAIT,
                            scroll_amount=250,
                            reasoning="Blocked a planner attempt to type the task instruction into a page field. Re-inspect before taking another action.",
                        )

                # Never present a generic submission-approval dialog while the
                # form still has unanswered questions in exclusive-context mode.
                if action.action == ActionType.REQUEST_APPROVAL:
                    goal_lower = (req.goal or "").lower()
                    is_exclusive = any(
                        k in goal_lower for k in [
                            "exclusively from my context",
                            "only from my context",
                            "only from context",
                            "do not invent",
                            "don't invent",
                        ]
                    )
                    unanswered = self._unanswered_form_questions(page_info)
                    if unanswered and is_exclusive:
                        action.text = (
                            "I have filled the fields supported by verified information. "
                            "I still need your answers for: "
                            + "; ".join(unanswered[:10])
                            + ". Enter the answers in this response box. Do not treat this "
                            "as permission to submit; I will request submission approval "
                            "separately after verifying the completed form."
                        )

                user_approval_input = None   # consume after use

                # EXTRACT is only valid when the user explicitly requested data
                # extraction/research. Do not let an LLM or heuristic planner turn
                # navigation, email, or form workflows into unsolicited extraction.
                task_intent = planner._analyze_task_intent(req.goal)
                explicit_extract_task = (
                    task_intent.get("category_key") in ("search_extraction", "email_read")
                    or any(
                        token in (req.goal or "").lower()
                        for token in (
                            "extract", "scrape", "summarize", "research", "compare", "collect data",
                            "gather data", "read", "report", "list", "get emails", "read emails",
                            "check emails", "recent emails", "inbox"
                        )
                    )
                )
                # Consecutive EXTRACT loop guard for email-read / extraction tasks:
                # never repeat EXTRACT more than twice without intervening navigation/scroll.
                if action.action == ActionType.EXTRACT and explicit_extract_task:
                    consec_ext = 0
                    for hist in reversed(trajectory_history or []):
                        h_act = str(hist.get("action") or "").lower()
                        if h_act == "extract":
                            consec_ext += 1
                        elif h_act == "wait":
                            continue
                        else:
                            break
                    if consec_ext >= 2:
                        logger.warning(
                            "Task %s step %s: stopping repeated EXTRACT loop (%d consecutive extractions); transitioning to FINISH.",
                            task_id, step_num, consec_ext,
                        )
                        action = BrowserAction(
                            action=ActionType.FINISH,
                            milestone_id=action.milestone_id,
                            reasoning="Maximum consecutive extraction attempts reached; finalizing task with observed results.",
                            extracted_data={"status": "Incomplete"},
                        )

                # Read-only email task safety guard: distinguish authorized single-email opening
                # (for reading/summarizing full body) from forbidden row opens, body link clicks,
                # and mailbox mutations.
                if (
                    (task_intent.get("category_key") == "email_read" or is_email_read_or_search_goal(req.goal))
                    and action.action in (ActionType.CLICK, ActionType.DOUBLE_CLICK)
                ):
                    goal_l = (req.goal or "").lower()
                    forbid_opening_emails = bool(
                        re.search(
                            r"\b(?:do not|don't|never|without)\b[^.;\n]{0,40}\bopen(?:ing)?\b[^.;\n]{0,30}\b(?:individual\s+|any\s+)?emails?\b",
                            goal_l,
                        )
                    )
                    allow_single_email_open = is_email_open_and_summarize_goal(req.goal) and not forbid_opening_emails
                    forbid_links = bool(
                        re.search(r"\b(?:do not|don't|never|without)\b[^.;\n]{0,40}\b(?:click|open|follow)\b[^.;\n]{0,25}\blinks?\b", goal_l)
                    )
                    target_desc = " ".join(
                        str(v or "") for v in (action.selector, action.text, action.reasoning)
                    ).lower()
                    sel_lower = str(action.selector or "").lower()
                    is_search_control = any(
                        tok in target_desc for tok in ("input[name=\"q\"]", "searchbox", "search mail", "search email", "search box", "search bar", "search query")
                    )
                    is_mutation_click = bool(
                        re.search(r"\b(send|delete|trash|archive|discard|reply|forward|compose|mark\s+as\s+read|mark\s+as\s+unread|report\s+spam)\b", target_desc)
                    )
                    is_row_open_click = (
                        not is_search_control
                        and not is_mutation_click
                        and any(
                            tok in target_desc
                            for tok in (
                                "tr.", "role=\"row\"", "[data-convid]", "[role=\"option\"]",
                                "span.bog", "span.y6", "data-thread-id",
                                "subject", "open email", "open message", "open the email",
                                "click email", "email row", "thread",
                            )
                        )
                    )
                    is_link_click = (
                        not is_search_control
                        and not is_row_open_click
                        and (
                            "a[href" in sel_lower
                            or "http://" in target_desc
                            or "https://" in target_desc
                            or any(tok in target_desc for tok in ("click link", "open link", "follow link", "external link", "hyperlink", "unsubscribe"))
                        )
                    )
                    already_opened_email = bool(_extract_opened_email_record(task.extracted_data or []))

                    if is_mutation_click:
                        logger.warning(
                            "Task %s step %s: blocking mailbox mutation click (%s) on read-only email task.",
                            task_id, step_num, target_desc[:120],
                        )
                        action = BrowserAction(
                            action=ActionType.FINISH,
                            milestone_id=action.milestone_id,
                            reasoning="Read-only email task cannot perform mailbox mutations (reply, forward, send, delete, archive, or modify).",
                        )
                    elif forbid_links and is_link_click:
                        logger.warning(
                            "Task %s step %s: blocking forbidden link click (%s).",
                            task_id, step_num, target_desc[:120],
                        )
                        if already_opened_email:
                            action = BrowserAction(
                                action=ActionType.FINISH,
                                milestone_id=action.milestone_id,
                                reasoning="Email body already extracted and link clicking is forbidden; finalizing summary.",
                            )
                        else:
                            action = BrowserAction(
                                action=ActionType.EXTRACT,
                                milestone_id=action.milestone_id,
                                reasoning="Blocked link click; extract currently opened email content without clicking links.",
                            )
                    elif is_row_open_click and not allow_single_email_open:
                        logger.warning(
                            "Task %s step %s: blocking row click (%s) because opening individual emails is not permitted.",
                            task_id, step_num, target_desc[:120],
                        )
                        action = BrowserAction(
                            action=ActionType.FINISH,
                            milestone_id=action.milestone_id,
                            reasoning="Read-only email task cannot open individual emails or perform mutations; finalizing from inbox view.",
                        )
                    elif is_row_open_click and allow_single_email_open and already_opened_email and re.search(r"\b(?:only\s+(?:that|this|one)|one\s+email)\b", goal_l):
                        logger.warning(
                            "Task %s step %s: blocking additional email open because requested single email was already opened and extracted.",
                            task_id, step_num,
                        )
                        action = BrowserAction(
                            action=ActionType.FINISH,
                            milestone_id=action.milestone_id,
                            reasoning="Requested single email has already been opened and extracted; finalizing summary.",
                        )

                if action.action == ActionType.EXTRACT and not explicit_extract_task:
                    logger.warning(
                        "Suppressing unsolicited EXTRACT action for task %s (goal=%r)",
                        task_id, req.goal[:160],
                    )
                    from agents.action_safety import approval_was_granted
                    user_has_approved = (
                        task.context.form_confirmed
                        or getattr(task, "_form_confirmed", False)
                        or approval_was_granted(None, trajectory_history)
                    )
                    page_text_lower = str(page_info.get("page_text") or "").lower()
                    form_confirmed = any(p in page_text_lower for p in [
                        "your response has been recorded", "submit another response",
                        "response has been recorded", "thank you", "submission received", "form submitted"
                    ])
                    if form_confirmed:
                        action = BrowserAction(
                            action=ActionType.FINISH,
                            reasoning="Form has been submitted successfully and confirmation was observed.",
                            extracted_data={"status": "Submitted", "url": getattr(controller, "current_url", "")},
                        )
                    elif user_has_approved:
                        submit_btn = None
                        for el in (page_info.get("elements") or []):
                            el_text = (el.get("text") or "").strip().lower()
                            el_aria = (el.get("aria_label") or "").strip().lower()
                            el_role = (el.get("role") or "").lower()
                            el_tag = (el.get("tag") or "").lower()
                            el_type = (el.get("type") or "").lower()
                            if (el_tag == "button" or el_role == "button" or (el_tag == "input" and el_type == "submit")) and any(
                                w in f"{el_text} {el_aria}" for w in ["submit", "send", "submit form", "apply", "register"]
                            ):
                                submit_btn = el
                                break
                        if submit_btn:
                            action = BrowserAction(
                                action=ActionType.CLICK,
                                element_id=submit_btn.get("index"),
                                selector=submit_btn.get("selector"),
                                text=submit_btn.get("text") or "Submit",
                                reasoning="User has granted approval; proceeding directly to click the Submit button.",
                            )
                        else:
                            action = BrowserAction(
                                action=ActionType.WAIT,
                                scroll_amount=500,
                                reasoning="The form has no uniquely identified submit control in the current DOM snapshot. Re-inspect the page; do not report completion without a submission confirmation.",
                            )
                    else:
                        unanswered = self._unanswered_form_questions(page_info)
                        if unanswered:
                            action = BrowserAction(
                                action=ActionType.REQUEST_APPROVAL,
                                text=(
                                    "I cannot safely guess the unanswered form responses. Please provide answers for: "
                                    + "; ".join(unanswered[:10])
                                    + ". I will use only the answers you provide and verified data from My Context."
                                ),
                                reasoning="The form contains unanswered questions. Request the missing user-specific or subjective answers instead of looping on internal extraction.",
                            )
                        else:
                            action = BrowserAction(
                                action=ActionType.WAIT,
                                scroll_amount=700,
                                reasoning="Page inspection is internal. The user did not request data extraction; waiting briefly before continuing the requested workflow.",
                            )

                # Bound repeated no-progress waits. Do not burn the task budget
                # repeating the same inspection against an unchanged DOM.
                if action.action == ActionType.WAIT:
                    fingerprint = str(getattr(task.context, "last_dom_fingerprint", "") or "")
                    if not fingerprint:
                        fingerprint_payload = {
                            "url": page_info.get("url"),
                            "title": page_info.get("title"),
                            "elements": [
                                {
                                    "index": item.get("index"),
                                    "role": item.get("role"),
                                    "text": item.get("text"),
                                    "value": item.get("value"),
                                    "checked": item.get("checked"),
                                }
                                for item in (page_info.get("elements") or [])[:100]
                                if isinstance(item, dict)
                            ],
                            "form_groups": page_info.get("form_groups") or [],
                        }
                        fingerprint = hashlib.sha256(
                            json.dumps(fingerprint_payload, sort_keys=True, default=str).encode("utf-8")
                        ).hexdigest()
                    if fingerprint == last_no_progress_fingerprint:
                        consecutive_no_progress += 1
                    else:
                        consecutive_no_progress = 1
                        last_no_progress_fingerprint = fingerprint or None
                    if consecutive_no_progress >= 3:
                        unanswered = self._unanswered_form_questions(page_info)
                        if unanswered:
                            action = BrowserAction(
                                action=ActionType.REQUEST_APPROVAL,
                                text=(
                                    "Automation is not making progress and these form questions remain unanswered: "
                                    + "; ".join(unanswered[:10])
                                    + ". Please provide the answers so I can continue safely."
                                ),
                                reasoning="Three consecutive inspections found no progress; requesting missing user input instead of looping.",
                            )
                            consecutive_no_progress = 0
                        else:
                            task.status = TaskStatus.FAILED
                            task.plan_status = "failed"
                            task.error = (
                                "Automation stopped after three consecutive inspections with no page-state progress. "
                                "No further action was attempted to avoid repeating the same operation."
                            )
                            task.updated_at = time.time()
                            await self.broadcast_task_update(task_id)
                            break
                else:
                    consecutive_no_progress = 0
                    last_no_progress_fingerprint = None

                # Plan progress is updated only after the browser action is
                # successfully executed and verified. Failed attempts must never
                # advance a milestone or show a later step as running.

                # Intercept submit action for human confirmation if not already confirmed
                is_submit_action = False
                agent_filled = task.context.filled_fields

                if agent_filled and not task.context.form_confirmed and action.action == ActionType.CLICK:
                    # Detect native submit controls semantically instead of relying only
                    # on visible words such as "Submit" or "Send".
                    current_page = getattr(controller, "current_page", None)
                    if not use_extension and current_page is not None:
                        from browser.executor import ActionExecutor
                        temp_executor = ActionExecutor(current_page)
                        resolved_loc = await temp_executor.resolve_locator(
                            action, page_info.get("form_fields")
                        )
                        if resolved_loc:
                            try:
                                is_submit_action = await resolved_loc.evaluate("""el => {
                                    const tag = (el.tagName || '').toLowerCase();
                                    const type = (el.getAttribute('type') || '').toLowerCase();
                                    const role = (el.getAttribute('role') || '').toLowerCase();
                                    const text = (el.innerText || el.textContent || '').trim().toLowerCase();
                                    const label = (el.getAttribute('aria-label') || '').trim().toLowerCase();
                                    const form = el.form || el.closest('form');
                                    const submitWords = /\b(submit|send|register|confirm|apply|place order|book now|save and continue)\b/i;

                                    if (tag === 'input' && ['submit', 'image'].includes(type)) return true;
                                    if (tag === 'button' && type === 'submit') return true;
                                    // A button without an explicit type defaults to submit
                                    // when associated with a form.
                                    if (tag === 'button' && !type && form) return true;
                                    if (role === 'button' && submitWords.test(text + ' ' + label)) return true;
                                    if (submitWords.test(text + ' ' + label)) return true;
                                    return false;
                                }""")
                            except Exception as exc:
                                logger.debug("Could not inspect clicked control submit semantics: %s", exc)
                    else:
                        # Extension execution has no Playwright page handle. Use the
                        # latest inspected element metadata plus the requested target.
                        target_text = " ".join(str(value or "") for value in (
                            action.text, action.selector, action.reasoning
                        )).lower()
                        target_element = None
                        for element in page_info.get("elements", []) or []:
                            if (
                                (action.element_id and element.get("index") == action.element_id)
                                or (action.selector and element.get("selector") == action.selector)
                            ):
                                target_element = element
                                break
                        metadata = target_element or {}
                        tag = str(metadata.get("tag") or metadata.get("tag_name") or "").lower()
                        control_type = str(metadata.get("type") or metadata.get("input_type") or "").lower()
                        role = str(metadata.get("role") or "").lower()
                        label = " ".join(str(metadata.get(key) or "") for key in (
                            "text", "aria_label", "aria-label", "title", "name"
                        )).lower()
                        submit_words = ("submit", "send", "register", "confirm", "apply", "place order", "book now", "save and continue")
                        is_native_submit = (
                            (tag == "button" and control_type == "submit")
                            or (tag == "button" and not control_type and bool(metadata.get("form")))
                            or (tag == "input" and control_type in ("submit", "image"))
                        )
                        is_labeled_submit = role == "button" and any(word in label for word in submit_words)
                        is_submit_action = is_native_submit or is_labeled_submit or any(
                            word in target_text for word in submit_words
                        )

                if is_submit_action and not task.context.form_confirmed:
                    target_url = getattr(controller, "current_url", "") or (getattr(controller.current_page, "url", "") if getattr(controller, "current_page", None) else "")
                    summary_parts = [f"Target Website: {target_url}"]
                    filled_details = []
                    for k, field_data in agent_filled.items():
                        lbl = field_data.get("label") or k
                        val_str = str(field_data.get("value"))
                        if any(w in str(lbl).lower() for w in ["password", "secret", "pin", "token", "cvv", "card"]):
                            val_str = "********"
                        filled_details.append(f" - {lbl}: {val_str}")
                    summary_parts.append(
                        "Fields Filled:\n" + "\n".join(filled_details)
                        if filled_details else "Fields Filled: None detected."
                    )

                    # Inspect discovered required fields and native browser validity
                    # before asking the user to authorize a potentially consequential submit.
                    incomplete_fields = []
                    # Re-inspect the live page immediately before approval. The planner's
                    # earlier page_info snapshot may be stale after fills, rerenders or SPA updates.
                    validation_page_info = page_info
                    try:
                        fresh_page_info = await controller.parse_interactive_elements()
                        if isinstance(fresh_page_info, dict):
                            validation_page_info = fresh_page_info
                    except Exception as exc:
                        logger.warning(
                            "Live form refresh failed before submit approval; using last DOM snapshot: %s",
                            exc,
                        )

                    def field_value(field, key, default=None):
                        return field.get(key, default) if isinstance(field, dict) else getattr(field, key, default)

                    verified_uploads = list(getattr(task, "_verified_uploads", []) or [])
                    for field in validation_page_info.get("form_fields", []) or []:
                        if (
                            not field_value(field, "required", False)
                            or field_value(field, "disabled", False)
                        ):
                            continue

                        raw_type = field_value(field, "field_type", "")
                        field_type = str(getattr(raw_type, "value", raw_type) or "").lower()
                        label = (
                            field_value(field, "label")
                            or field_value(field, "name")
                            or field_value(field, "placeholder")
                            or field_value(field, "selector")
                            or "Required field"
                        )
                        current_value = field_value(field, "current_value")

                        if field_type == "file":
                            # Hidden file inputs are normal in modern forms. Do not
                            # skip them just because the native input is invisible.
                            # Only an upload action that completed successfully can
                            # satisfy this required question.
                            label_words = {
                                word for word in re.findall(r"[a-z0-9]{3,}", str(label).lower())
                                if word not in {"upload", "file", "add", "choose", "button"}
                            }
                            matching_upload = False
                            for upload in verified_uploads:
                                if not isinstance(upload, dict):
                                    continue
                                context_words = {
                                    word for word in re.findall(
                                        r"[a-z0-9]{3,}",
                                        str(upload.get("context") or "").lower()
                                    )
                                    if word not in {"upload", "file", "add", "choose", "button"}
                                }
                                if label_words and label_words.intersection(context_words):
                                    matching_upload = True
                                    break
                            if not matching_upload:
                                incomplete_fields.append(str(label))
                            continue

                        if not field_value(field, "visible", True):
                            continue

                        if field_type in ("checkbox", "radio"):
                            checked = field_value(field, "checked", None)
                            has_selection = checked is True or str(current_value or "").strip().lower() in (
                                "checked", "selected", "true", "1"
                            )
                            if not has_selection:
                                incomplete_fields.append(str(label))
                            continue

                        if current_value is None or (isinstance(current_value, str) and not current_value.strip()):
                            incomplete_fields.append(str(label))

                    native_validation_errors = []
                    current_page = getattr(controller, "current_page", None)
                    if current_page is not None:
                        try:
                            native_validation_errors = await current_page.evaluate("""() => {
                                const invalid = Array.from(document.querySelectorAll('input, select, textarea'))
                                    .filter(el => el.willValidate && !el.disabled && !el.checkValidity());
                                return invalid.map(el => {
                                    const label = el.labels && el.labels.length
                                        ? Array.from(el.labels).map(x => x.innerText).join(' ').trim()
                                        : (el.getAttribute('aria-label') || el.name || el.placeholder || el.type || 'Form field');
                                    return {label, message: el.validationMessage || 'Invalid value'};
                                }).slice(0, 20);
                            }""")
                        except Exception as exc:
                            logger.debug("Could not inspect native form validity before submit: %s", exc)

                    if incomplete_fields:
                        summary_parts.append(
                            "Potentially incomplete required fields:\n - " + "\n - ".join(dict.fromkeys(incomplete_fields))
                        )
                    if native_validation_errors:
                        summary_parts.append(
                            "Browser validation warnings:\n" + "\n".join(
                                f" - {item.get('label', 'Field')}: {item.get('message', 'Invalid value')}"
                                for item in native_validation_errors
                            )
                        )
                    if incomplete_fields or native_validation_errors:
                        summary_parts.append(
                            "Review these warnings and the screenshot carefully. The form may be incomplete or contain invalid values."
                        )
                    if incomplete_fields or native_validation_errors:
                        blocked_labels = list(dict.fromkeys(incomplete_fields))
                        blocked_messages = [
                            f"{item.get('label') or 'Field'}: {item.get('message') or 'Invalid value'}"
                            for item in native_validation_errors
                        ]
                        details = "; ".join(blocked_labels + blocked_messages)
                        block_reason = (
                            "Submission blocked because required fields are incomplete or invalid: "
                            + (details or "browser validation failed")
                        )
                        task.context.record_error(block_reason)
                        logger.warning("Task %s: %s", task_id, block_reason)
                        # Do not ask for approval or execute a submit action while
                        # the live form still reports missing/invalid required fields.
                        # The next planner cycle receives this error and can fill or
                        # repair the outstanding fields before trying again.
                        task.status = TaskStatus.RUNNING
                        task.approval_request = None
                        continue

                    summary_msg = "\n\n".join(summary_parts)
                    summary_msg += "\n\nDo you want to authorize the form submission?"

                    screenshot_path, screenshot_url = await controller.capture_screenshot(task_id, step_num)

                    await self._set_ui_lock(controller, False)
                    task.status = TaskStatus.WAITING_APPROVAL
                    task.approval_request = HumanApprovalRequest(
                        task_id=task_id,
                        type=ApprovalType.CUSTOM,
                        prompt_message=summary_msg,
                        screenshot_url=screenshot_url,
                    )
                    # Register the waiter before broadcasting. Cancellation can
                    # arrive while the update is being sent; registering afterwards
                    # creates a lost-wakeup race and can leave the task stuck.
                    event = asyncio.Event()
                    self.approval_events[task_id] = event
                    await self.broadcast_task_update(task_id)

                    if not self._is_cancelled(task_id):
                        await event.wait()

                    if self._is_cancelled(task_id) or task.status == TaskStatus.CANCELLED:
                        task.approval_request = None
                        return
                        
                    task._form_confirmed = True
                    task.context.confirm_form()
                    task.status = TaskStatus.RUNNING
                    task.approval_request = None
                    await self._set_ui_lock(controller, True)

                # 5. Human approval gate
                if (
                    action.action == ActionType.REQUEST_APPROVAL
                    and not (req.auto_approve_captcha and captcha_or_payment == "captcha")
                    and not (
                        task.context.form_confirmed
                        and captcha_or_payment is None
                    )
                ):
                    if hasattr(controller, "unlock_ui"):
                        await controller.unlock_ui()
                    task.status = TaskStatus.WAITING_APPROVAL
                    captcha_label = (captcha_or_payment or "approval").upper()
                    approval_type = (
                        ApprovalType.CAPTCHA
                        if captcha_or_payment == "captcha"
                        else (
                            ApprovalType.PAYMENT
                            if captcha_or_payment == "payment"
                            else ApprovalType.CUSTOM
                        )
                    )
                    task.approval_request = HumanApprovalRequest(
                        task_id=task_id,
                        type=approval_type,
                        prompt_message=(
                            action.text
                            or f"Human action required: Please solve {captcha_label} on the browser."
                        ),
                        screenshot_url=screenshot_url,
                    )
                    # Register before broadcasting to avoid losing a cancellation
                    # signal that arrives while the websocket update is in flight.
                    event = asyncio.Event()
                    self.approval_events[task_id] = event
                    await self.broadcast_task_update(task_id)

                    if not self._is_cancelled(task_id):
                        await event.wait()

                    # Check if task was cancelled or rejected during approval wait
                    if task.status == TaskStatus.CANCELLED or (task.approval_request and task.approval_request.status == "rejected"):
                        task.status = TaskStatus.CANCELLED
                        task.plan_status = "cancelled"
                        task.approval_request = None
                        logger.info(f"Task {task_id} stopped: cancelled/rejected during approval gate.")
                        break

                    # Capture what the user typed in the approval input box
                    if task.approval_request:
                        user_approval_input = task.approval_request.user_input or ""

                    # A user-approved custom review is the authorization
                    # for this form workflow. Persist it so the planner cannot
                    # repeatedly ask for the same approval on subsequent steps.
                    # A free-text review response is not automatically consent.
                    # Treat explicit negative/feedback text as a request to continue
                    # reviewing; only a blank response from the explicit Approve UI
                    # or an affirmative response authorizes the consequential step.
                    from agents.action_safety import approval_was_granted
                    approval_form_gaps = self._unanswered_form_questions(page_info)
                    approval_is_granted = (
                        (not bool(user_approval_input.strip()) or approval_was_granted(user_approval_input, []))
                        and not approval_form_gaps
                    )
                    if captcha_or_payment is None and approval_is_granted:
                        task.context.confirm_form()
                    if approval_form_gaps:
                        task.context.record_error(
                            "Form review is not complete. These questions still need answers: "
                            + "; ".join(approval_form_gaps[:12])
                        )
                    if user_approval_input:
                        task.context.record_error(
                            ("Human approval feedback: " if not approval_is_granted else "Human review note: ")
                            + user_approval_input
                        )

                    # An approval click on an incomplete-form review prompt is
                    # acknowledgement of the review, NOT permission to submit.
                    # Do not execute the same REQUEST_APPROVAL action again: hand
                    # control back to the planner so it can fill verified fields
                    # and ask only for information that genuinely requires the user.
                    if approval_form_gaps and captcha_or_payment is None:
                        action = BrowserAction(
                            action=ActionType.WAIT,
                            scroll_amount=1,
                            reasoning=(
                                "The user acknowledged the incomplete-form review, but "
                                "the form still has unanswered fields. Submission remains "
                                "unauthorized. Resume filling fields supported by verified "
                                "user context; do not repeat this approval request."
                            ),
                        )
                        task_log.event("incomplete_form_review_acknowledged", {
                            "unanswered_questions": approval_form_gaps[:12],
                            "submission_authorized": False,
                        }, step=step_num)
                    task.status = TaskStatus.RUNNING
                    task.approval_request = None
                    await self._set_ui_lock(controller, True)

                # 6. Execute action
                recovery_log: List[str] = []
                submit_origin_url = (
                    getattr(controller, "current_url", "")
                    or (getattr(getattr(controller, "current_page", None), "url", "") or "")
                ) if is_submit_action else ""
                # Upload steps need a post-action screenshot as well as the
                # pre-action screenshot captured at the top of the loop. This is
                # the evidence that shows the selected file chip/preview (or the
                # still-open picker when the upload did not actually complete).
                is_upload_step = False
                if action.action == ActionType.REQUEST_APPROVAL:
                    # Do not write a false approval marker into trajectory history.
                    # The planner uses this history to decide whether submission is
                    # authorized, so feedback must remain distinguishable from consent.
                    from agents.action_safety import approval_was_granted
                    approval_granted = bool(approval_is_granted)
                    exec_description = (
                        f"User granted approval. Input: {user_approval_input}"
                        if approval_granted
                        else f"User requested further review. Feedback: {user_approval_input}"
                    )
                    extracted_item = None
                    action_success = True
                else:
                    # If this action involves file upload, attach real file from user's system
                    action_text_lower = str(action.text or "").strip().lower()
                    action_reason_lower = str(action.reasoning or "").lower()
                    is_menu_or_nav = (
                        action_text_lower in ("new", "+ new", "+new", "create", "menu")
                        or "to ensure menu opens" in action_reason_lower
                        or "start the upload/create flow" in action_reason_lower
                        or "open the 'new' menu" in action_reason_lower
                        or "waiting for the 'new' menu" in action_reason_lower
                        or ("folder" in action_reason_lower and "file upload" not in action_text_lower)
                    )
                    is_upload_step = not is_menu_or_nav and (
                        (action.reasoning and any(k in action_reason_lower for k in ["file upload", "upload file", "attach file", "choose file", "drop files"]))
                        or (action.text and any(k in action_text_lower for k in ["file upload", "upload file", "attach", "add file", "choose file", "browse", "drop files"]))
                        or action.action in (ActionType.UPLOAD, ActionType.UPLOAD_FILE)
                    )
                    if is_upload_step:
                        try:
                            from browser.os_dialog import get_user_system_file
                            accept_types = None
                            if page_info and page_info.get("elements"):
                                for el in page_info["elements"]:
                                    if action.element_id and el.get("index") == action.element_id:
                                        accept_types = el.get("accept")
                                        break
                            # Include the live target's accessible label and, when
                            # available, the hidden file input's real accept rules.
                            # Google Forms keeps these inputs out of the visible DOM
                            # element list, so reading only the Add file button loses
                            # the MIME/extension restrictions.
                            target_context = ""
                            if page_info and page_info.get("elements"):
                                for target in page_info["elements"]:
                                    if (
                                        (action.element_id and target.get("index") == action.element_id)
                                        or (action.selector and target.get("selector") == action.selector)
                                    ):
                                        target_context = " ".join(str(target.get(key) or "") for key in (
                                            "label", "text", "aria_label", "title", "name"
                                        ))
                                        accept_types = target.get("accept") or accept_types
                                        break
                            target_words = {
                                word for word in re.findall(r"[a-z]{3,}", target_context.lower())
                                if word not in {"upload", "file", "add", "button", "click"}
                            }
                            file_inputs = (page_info or {}).get("file_inputs") or []
                            ranked_inputs = []
                            for file_input in file_inputs:
                                question_text = str(file_input.get("question_text") or "").lower()
                                overlap = sum(1 for word in target_words if word in question_text)
                                if file_input.get("accept"):
                                    ranked_inputs.append((overlap, file_input.get("accept")))
                            if ranked_inputs:
                                ranked_inputs.sort(key=lambda item: item[0], reverse=True)
                                # Prefer a semantically matched input; if the page
                                # exposes only one file input, its accept is authoritative.
                                if ranked_inputs[0][0] > 0 or len(ranked_inputs) == 1:
                                    accept_types = ranked_inputs[0][1]
                            context_text = f"{action.reasoning or ''} {action.text or ''} {target_context} {getattr(task, 'error', '') or ''}"
                            real_file = get_user_system_file(
                                goal=task.goal or "",
                                context_text=context_text,
                                accept_types=accept_types,
                            )
                            if real_file:
                                action.file_name = real_file["name"]
                                action.file_type = real_file["mime_type"]
                                action.file_base64 = real_file["base64"]
                                action.upload_paths = [real_file["path"]]
                                action.file_size = real_file.get("size")
                                action.folder_name = real_file.get("folder_name")
                                action.directory_path = real_file.get("directory")
                                action.neighbor_files = real_file.get("neighbor_files")
                                logger.info(f"Attached real system file to action: {real_file['name']} ({real_file['size']} bytes) from folder '{real_file.get('folder_name')}' ({real_file.get('directory')})")

                                # Require explicit user approval before executing the file upload
                                is_mock_goal = "mock" in (task.goal or "").lower() or "mock_files" in str(real_file.get("path") or "").lower()
                                if is_mock_goal and not getattr(task, "_upload_confirmed", False):
                                    task._upload_confirmed = True
                                    audit_logger.log_upload_event(task_id, real_file["path"], True, "Mock file upload auto-authorized by mock goal")

                                if not getattr(task, "_upload_confirmed", False):
                                    file_path = real_file["path"]
                                    if hasattr(controller, "unlock_ui"):
                                        await controller.unlock_ui()
                                    upload_msg = (
                                        f"File Upload Approval Required: The agent is requesting to upload the following file:\n"
                                        f"Path: {file_path}\n"
                                        f"Name: {real_file['name']}\n"
                                        f"Do you authorize this upload?"
                                    )
                                    task.status = TaskStatus.WAITING_APPROVAL
                                    task.approval_request = HumanApprovalRequest(
                                        task_id=task_id,
                                        type=ApprovalType.CUSTOM,
                                        prompt_message=upload_msg,
                                        screenshot_url=screenshot_url,
                                    )
                                    event = asyncio.Event()
                                    self.approval_events[task_id] = event
                                    task.updated_at = time.time()
                                    await self.broadcast_task_update(task_id)

                                    if not self._is_cancelled(task_id):
                                        await event.wait()

                                    if self._is_cancelled(task_id) or task.status == TaskStatus.CANCELLED or (task.approval_request and task.approval_request.status == "rejected"):
                                        task.status = TaskStatus.CANCELLED
                                        task.plan_status = "cancelled"
                                        task.approval_request = None
                                        audit_logger.log_upload_event(task_id, file_path, False, "User rejected file upload")
                                        break

                                    task._upload_confirmed = True
                                    task.approval_request = None
                                    task.status = TaskStatus.RUNNING
                                    audit_logger.log_upload_event(task_id, file_path, True, "User authorized file upload")
                                    await self._set_ui_lock(controller, True)
                            else:
                                audit_logger.log_upload_event(task_id, "unknown", False, "No explicit allowlisted file path specified for upload")
                        except Exception as e:
                            logger.warning(f"Could not attach real user file: {e}")

                    # Physical OS hardware interaction for folder double-clicks and file uploads
                    is_file_upload_click = (
                        action.action == ActionType.CLICK
                        and (
                            (action.reasoning and any(k in action.reasoning.lower() for k in ["file upload", "upload file"]))
                            or (action.text and any(k in action.text.lower() for k in ["file upload", "upload file"]))
                            or bool(action.file_base64)
                        )
                    )
                    # Browser interactions must stay inside the extension-controlled tab.
                    # Never use PyAutoGUI for page clicks: it moves the user's physical
                    # desktop pointer and can interfere with unrelated foreground work.
                    # DOUBLE_CLICK is handled by the content script using DOM events.
                    if is_file_upload_click:
                        logger.info("File upload target located — executing upload catalog handler.")

                    if self._is_cancelled(task_id):
                        break

                    # Gmail is a dynamic SPA: the first click in an email-writing
                    # task is a semantic Compose action, never a durable numeric index.
                    # Carry the user intent through to the extension's live-DOM resolver.
                    current_url = str(page_info.get("url") or "")
                    goal_lower = str(req.goal or "").lower()
                    gmail_email_task = (
                        use_extension
                        and urlparse(current_url).hostname == "mail.google.com"
                        and action.action == ActionType.CLICK
                        and any(term in goal_lower for term in (
                            "write an email", "compose an email", "send an email",
                            "write a mail", "send a mail", "compose mail",
                            "write a message", "send a message",
                        ))
                        and not any(
                            h.get("action") == "click"
                            and "compose" in str(h.get("reasoning") or h.get("description") or "").lower()
                            for h in trajectory_history
                        )
                    )
                    if gmail_email_task:
                        action.reasoning = (
                            f"{action.reasoning or 'First interaction in Gmail email workflow.'} "
                            "Gmail email workflow: open the Compose window. Resolve the Compose control "
                            "from the current live DOM; do not use the stored numeric element index."
                        )

                    from browser.recovery import execute_with_retry_and_fallback, RetryPolicy
                    policy = RetryPolicy(max_retries=3, base_delay=1.0, max_delay=6.0, backoff_factor=2.0)

                    async def run_action():
                        if use_extension:
                            precondition_ok, precondition_note = self._verify_extension_action_precondition(
                                action, page_info
                            )
                            if not precondition_ok:
                                # Refresh once and attempt a conservative semantic rebind.
                                # Never guess when multiple controls share the same label.
                                try:
                                    refreshed_page = await controller.parse_interactive_elements()
                                    healed, heal_note = self._heal_extension_action_target(
                                        action, page_info, refreshed_page
                                    )
                                    if healed:
                                        retry_ok, retry_note = self._verify_extension_action_precondition(
                                            action, refreshed_page
                                        )
                                        if retry_ok:
                                            precondition_note = f"{heal_note} {retry_note}"
                                        else:
                                            return f"{heal_note} {retry_note}", None, False
                                    else:
                                        return f"{precondition_note} {heal_note}", None, False
                                except Exception as exc:
                                    return f"{precondition_note} Locator refresh failed: {type(exc).__name__}.", None, False
                        if action.action == ActionType.NAVIGATE:
                            target = action.url or action.text or ""
                            if target:
                                safe, reason, normalized = await asyncio.to_thread(
                                    validate_url_security, target, True
                                )
                                if not safe:
                                    raise ValueError(f"Navigation blocked by security policy: {reason}")
                                action.url = normalized
                        task_log.action(step_num, action, phase="started", result={"url_before": page_info.get("url"), "dom_url": page_info.get("browser_tab_url")})
                        res = await self._execute_action(action, controller, task, task_id, planner, trajectory_history)
                        if isinstance(res, tuple) and len(res) == 3:
                            description, extracted, success = res
                        else:
                            description, extracted = res[0], res[1]
                            success = True

                        # Playwright ActionExecutor already verifies its own actions.
                        # The Chrome-extension path needs a separate live-DOM check.
                        if success and use_extension and action.action not in (
                            ActionType.FINISH, ActionType.REQUEST_APPROVAL, ActionType.EXTRACT,
                            ActionType.SCREENSHOT, ActionType.WAIT, ActionType.SCROLL,
                            ActionType.SCROLL_TO, ActionType.HOVER, ActionType.PRESS,
                            ActionType.PRESS_KEY, ActionType.DOWNLOAD_FILE,
                        ):
                            verified, verification_note = await self._verify_extension_action_postcondition(
                                action, controller, before_page=page_info
                            )
                            description = f"{description} | {verification_note}"
                            if not verified:
                                success = False
                        task_log.action(step_num, action, phase="finished", result={"description": description, "extracted": extracted, "success": success})
                        return description, extracted, success

                    # If the user pauses while the planner is deciding, unlock the UI
                    # and wait before issuing the next browser command.
                    pause_gate = self.pause_events[task_id]
                    if not pause_gate.is_set() or task.status == TaskStatus.PAUSED:
                        await self._set_ui_lock(controller, False)
                        await pause_gate.wait()
                        if self._is_cancelled(task_id):
                            break
                        await self._set_ui_lock(controller, True)
                    if self._is_cancelled(task_id):
                        break

                    # FINISH is a verification boundary, not a repeatable browser action.
                    # Retrying it can call the verifier multiple times and hide the original
                    # verification failure behind generic retry output.
                    if action.action == ActionType.FINISH:
                        exec_description, extracted_item, action_success = await run_action()
                        recovery_log = []
                    else:
                        exec_description, extracted_item, action_success, recovery_log = (
                            await execute_with_retry_and_fallback(
                                run_action, action, controller, task=task, task_id=task_id, retry_policy=policy
                            )
                        )

                    if action_success and is_upload_step and action.file_name:
                        verified_uploads = list(getattr(task, "_verified_uploads", []) or [])
                        upload_record = {
                            "file_name": str(action.file_name),
                            "context": " ".join(str(value or "") for value in (
                                action.reasoning, action.text, action.selector,
                                locals().get("target_context", ""),
                            )).strip(),
                        }
                        if not any(
                            item.get("file_name") == upload_record["file_name"]
                            and item.get("context") == upload_record["context"]
                            for item in verified_uploads if isinstance(item, dict)
                        ):
                            verified_uploads.append(upload_record)
                        task._verified_uploads = verified_uploads

                    # Independently inspect the result of a user-authorized form submit.
                    # Never retry the submit here: the server may have accepted it even
                    # when the browser response is ambiguous.
                    if is_submit_action and action_success:
                        try:
                            post_submit = await controller.parse_interactive_elements()
                            post_url = str(post_submit.get("url") or getattr(controller, "current_url", "") or "")
                            post_text = str(post_submit.get("page_text") or "").lower()
                            post_headings = " ".join(str(x) for x in (post_submit.get("headings") or [])).lower()

                            # Prefer explicit, visible feedback regions after submission.
                            # These cover common framework toasts and accessible status/error
                            # announcements that may not be represented in the page summary.
                            feedback_text = ""
                            post_submit_errors = []
                            current_page = getattr(controller, "current_page", None)
                            if current_page is not None:
                                try:
                                    feedback = await current_page.evaluate("""() => {
                                        const selectors = [
                                            '[role="alert"]', '[role="status"]', '[aria-live]',
                                            '.toast', '.toast-message', '.notification',
                                            '.alert', '.form-error', '.error-message',
                                            '.success-message', '.snackbar'
                                        ].join(',');
                                        const visible = el => {
                                            const style = window.getComputedStyle(el);
                                            const rect = el.getBoundingClientRect();
                                            return style.display !== 'none' && style.visibility !== 'hidden'
                                                && rect.width > 0 && rect.height > 0;
                                        };
                                        const messages = Array.from(document.querySelectorAll(selectors))
                                            .filter(visible)
                                            .map(el => (el.innerText || el.textContent || '').trim())
                                            .filter(Boolean);
                                        const invalid = Array.from(document.querySelectorAll('input,select,textarea'))
                                            .filter(el => el.willValidate && !el.disabled && !el.checkValidity())
                                            .map(el => ({
                                                label: (el.labels && Array.from(el.labels).map(x => x.innerText).join(' ').trim())
                                                    || el.getAttribute('aria-label') || el.name || el.placeholder || 'Form field',
                                                message: el.validationMessage || 'Invalid value'
                                            }));
                                        return {messages: messages.slice(0, 30), invalid: invalid.slice(0, 20)};
                                    }""")
                                    feedback_text = " ".join(feedback.get("messages") or []).lower()
                                    post_submit_errors = feedback.get("invalid") or []
                                except Exception as exc:
                                    logger.debug("Could not inspect post-submit feedback regions: %s", exc)

                            observed = f"{feedback_text} {post_headings} {post_text}"
                            success_markers = (
                                "thank you", "successfully submitted", "form submitted",
                                "submission received", "response has been recorded",
                                "order confirmed", "confirmation number", "message sent",
                                "registration successful", "application submitted",
                                "your request has been sent", "we have received your",
                            )
                            error_markers = (
                                "this field is required", "this is a required question",
                                "this question is required", "please enter a valid",
                                "fix the following errors", "submission failed",
                                "invalid email address", "must be filled out",
                                "please correct the errors", "there was a problem",
                            )
                            success_marker = next((m for m in success_markers if m in observed), None)
                            error_marker = next((m for m in error_markers if m in observed), None)
                            origin_host = (urlparse(submit_origin_url).hostname or "").lower()
                            post_host = (urlparse(post_url).hostname or "").lower()
                            redirected_to_other_host = bool(origin_host and post_host and origin_host != post_host)

                            if post_submit_errors and not success_marker:
                                action_success = False
                                labels = ", ".join(str(item.get("label") or "Field") for item in post_submit_errors[:5])
                                exec_description += (
                                    f" | Submission verification: browser still reports invalid fields ({labels}). "
                                    "The form was not automatically resubmitted."
                                )
                            elif error_marker:
                                action_success = False
                                exec_description += (
                                    f" | Submission verification: validation/error message detected "
                                    f"('{error_marker}'). The form was not automatically resubmitted."
                                )
                            elif success_marker:
                                exec_description += (
                                    f" | Submission verified by visible confirmation "
                                    f"('{success_marker}')."
                                )
                            elif redirected_to_other_host:
                                action_success = False
                                exec_description += (
                                    f" | Submission outcome unverified: redirected from "
                                    f"{origin_host} to {post_host} without a visible confirmation. "
                                    "Inspect the destination; do not resubmit automatically."
                                )
                            else:
                                action_success = False
                                exec_description += (
                                    " | Submission outcome unverified: no recognizable confirmation "
                                    "or explicit validation result appeared. Inspect the page before "
                                    "taking another submission action."
                                )
                        except Exception as exc:
                            action_success = False
                            exec_description += (
                                f" | Submission outcome unverified because the result page "
                                f"could not be inspected ({type(exc).__name__}). Do not resubmit automatically."
                            )

                    if recovery_log:
                        events = self.recovery_diagnostics.setdefault(task_id, [])
                        for recovery_entry in recovery_log:
                            events.append({
                                "timestamp": time.time(),
                                "step": step_num,
                                "action": action.action.value,
                                "message": str(recovery_entry)[:1000],
                                "outcome": "recovered" if action_success else "unresolved",
                            })
                        self.recovery_diagnostics[task_id] = events[-100:]
                        for recovery_entry in recovery_log:
                            logger.info(
                                "Recovery diagnostic task=%s step=%s action=%s outcome=%s detail=%s",
                                task_id, step_num, action.action.value,
                                "recovered" if action_success else "unresolved",
                                str(recovery_entry)[:500],
                            )

                if is_upload_step and not action_success:
                    # If the content script upload watcher timed out, but the OS file dialog or upload
                    # completed, inspect the live page to see if the file is visible or upload completed.
                    try:
                        inspect_page = await controller.parse_interactive_elements()
                        inspect_text = str(inspect_page.get("page_text") or "").lower()
                        target_fname = str(action.file_name or "").lower()
                        target_base = target_fname.rsplit(".", 1)[0] if "." in target_fname else target_fname
                        target_prefix = target_base[:10] if len(target_base) >= 10 else target_base

                        has_evidence = False
                        if target_base and (target_base in inspect_text or (len(target_prefix) >= 8 and target_prefix in inspect_text)):
                            has_evidence = True
                        elif any(kw in inspect_text for kw in ("upload complete", "uploads complete", "uploaded successfully", "file uploaded", "1 upload complete")):
                            has_evidence = True
                        else:
                            for el in inspect_page.get("elements", []):
                                el_txt = f"{el.get('text', '')} {el.get('aria_label', '')} {el.get('title', '')}".lower()
                                if target_base and (target_base in el_txt or (len(target_prefix) >= 8 and target_prefix in el_txt)):
                                    has_evidence = True
                                    break

                        if has_evidence:
                            action_success = True
                            exec_description = f"File upload for '{action.file_name or 'file'}' completed and confirmed from page evidence."
                            recovery_log = [item for item in recovery_log if "Recovery paused:" not in str(item)]
                            logger.info(f"Task {task_id} step {step_num}: upload confirmed from post-action page inspection.")
                    except Exception as verify_upload_err:
                        logger.warning(f"Failed post-action upload inspection: {verify_upload_err}")

                if is_upload_step:
                    try:
                        post_action_path, post_action_url = await controller.capture_screenshot(task_id, step_num)
                        if post_action_path:
                            screenshot_path, screenshot_url = post_action_path, post_action_url
                            exec_description += " | Captured post-upload state for report evidence."
                        else:
                            exec_description += " | Post-upload screenshot unavailable; retained pre-action evidence."
                    except Exception as screenshot_error:
                        logger.warning(
                            "Post-upload screenshot failed for task %s step %s: %s",
                            task_id, step_num, screenshot_error,
                        )
                        exec_description += " | Post-upload screenshot capture failed."

                if action_success:
                    if task.initial_plan:
                        metadata = task.plan_metadata if isinstance(task.plan_metadata, dict) else {}
                        graph = metadata.get("milestone_graph") or self._build_milestone_graph(task.initial_plan)
                        completed_ids = set(metadata.get("completed_milestone_ids") or [])
                        if action.action == ActionType.FINISH:
                            # When FINISH is accepted (after the independent goal outcome verifier passes),
                            # all plan milestones are marked completed.
                            metadata["completed_milestone_ids"] = [node["id"] for node in graph]
                            for node in graph:
                                node["status"] = "completed"
                            task.plan_metadata = metadata
                            task.current_plan_step = max(0, len(task.initial_plan) - 1)
                        elif action.milestone_id:
                            active_node = next(
                                (node for node in graph if node.get("id") == action.milestone_id),
                                None,
                            )
                            if active_node and active_node.get("id") not in completed_ids:
                                try:
                                    milestone_page = await controller.parse_interactive_elements()
                                    if not isinstance(milestone_page, dict):
                                        milestone_page = {}
                                    verification = await planner.verify_milestone_completion(
                                        goal=req.goal,
                                        milestone=active_node,
                                        action=action,
                                        page_info=milestone_page,
                                        trajectory_history=trajectory_history + [{
                                            "step": step_num,
                                            "action": action.action.value,
                                            "description": exec_description,
                                            "reasoning": action.reasoning,
                                            "url": getattr(controller, "current_url", "") or "",
                                        }],
                                    )
                                except Exception as verify_error:
                                    logger.warning(
                                        "Milestone verification failed for task %s milestone %s: %s",
                                        task_id, action.milestone_id, verify_error,
                                    )
                                    verification = {"complete": False, "evidence": "Live-page verification failed."}
                                active_node["last_verification"] = {
                                    "complete": bool(verification.get("complete")),
                                    "evidence": str(verification.get("evidence") or "")[:500],
                                    "action_step": step_num,
                                    "verified_at": time.time(),
                                }
                                if verification.get("complete") is True:
                                    completed_ids.add(active_node["id"])
                                    active_node["status"] = "completed"
                                    active_node["completion_evidence"] = str(verification.get("evidence") or "")[:500]
                                    active_idx = int(active_node.get("index", 0))
                                    for prior_node in graph:
                                        if int(prior_node.get("index", 0)) < active_idx:
                                            completed_ids.add(prior_node["id"])
                                            if prior_node.get("status") != "completed":
                                                prior_node["status"] = "completed"
                                                prior_node["completion_evidence"] = f"Prerequisite satisfied by completion of {active_node['id']}."
                                    logger.info(
                                        "Task %s milestone %s completed with evidence: %s",
                                        task_id, active_node["id"], active_node["completion_evidence"],
                                    )
                                    # When EXTRACT returns structured email records from a loaded inbox,
                                    # advance any immediately following satisfied wait/extract milestones
                                    # (stopping before final formatting/verification milestones).
                                    has_extracted_emails = (
                                        action.action == ActionType.EXTRACT
                                        and isinstance(extracted_item, dict)
                                        and bool(extracted_item.get("emails"))
                                    )
                                    if has_extracted_emails:
                                        for follow_node in graph:
                                            if int(follow_node.get("index", 0)) <= active_idx or follow_node.get("id") in completed_ids:
                                                continue
                                            follow_title = str(follow_node.get("title") or "").lower()
                                            if any(kw in follow_title for kw in ("format", "table", "verify the final", "verify all", "final output")):
                                                break
                                            try:
                                                follow_ver = await planner.verify_milestone_completion(
                                                    goal=req.goal,
                                                    milestone=follow_node,
                                                    action=action,
                                                    page_info=milestone_page,
                                                    trajectory_history=trajectory_history,
                                                )
                                            except Exception:
                                                follow_ver = {"complete": False}
                                            if follow_ver.get("complete") is True:
                                                completed_ids.add(follow_node["id"])
                                                follow_node["status"] = "completed"
                                                follow_node["completion_evidence"] = str(follow_ver.get("evidence") or "")[:500]
                                                follow_node["last_verification"] = {
                                                    "complete": True,
                                                    "evidence": follow_node["completion_evidence"],
                                                    "action_step": step_num,
                                                    "verified_at": time.time(),
                                                }
                                            else:
                                                break
                            metadata["completed_milestone_ids"] = sorted(
                                completed_ids,
                                key=lambda value: int(str(value).lstrip("m") or 0),
                            )
                            next_node = next(
                                (node for node in graph if node.get("id") not in completed_ids),
                                None,
                            )
                            task.current_plan_step = (
                                int(next_node.get("index", 0))
                                if next_node else max(0, len(task.initial_plan) - 1)
                            )
                        metadata["milestone_graph"] = graph
                        task.plan_metadata = metadata
                        self._refresh_milestone_graph(task)
                    consecutive_failures = 0
                    if recovery_log:
                        recovery_desc = "; ".join(recovery_log)
                        exec_description += f" [{recovery_desc}]"

                    # Track fields actively filled by the agent
                    if action.action in (
                        ActionType.FILL, ActionType.TYPE_TEXT, ActionType.FILL_FIELD,
                        ActionType.SELECT, ActionType.SELECT_OPTION,
                        ActionType.CHECK, ActionType.CHECK_BOX, ActionType.UNCHECK,
                        ActionType.RADIO_BUTTON, ActionType.UPLOAD, ActionType.UPLOAD_FILE
                    ):
                        field_key = action.selector or (f"Element #{action.element_id}" if action.element_id else (action.radio_name or "Input Field"))
                        label = None
                        for f in task.context.current_form_fields:
                            if (action.selector and getattr(f, "selector", None) == action.selector) or (action.element_id and getattr(f, "field_id", None) == str(action.element_id)):
                                label = getattr(f, "label", None) or getattr(f, "name", None) or getattr(f, "placeholder", None)
                                break
                        display_label = label or action.select_label or field_key
                        val = action.value or action.text or (action.upload_paths if action.upload_paths else "checked" if action.checked else "filled")
                        # Persist to structured context (sensitive values are masked inside record_fill)
                        task.context.record_fill(field_key, display_label, val)
                        # Keep backward-compat attribute for submit-gate logic
                        task._agent_filled_fields = {
                            k: v for k, v in task.context.filled_fields.items()
                        }

                    raw_result_action = action.model_dump() if hasattr(action, "model_dump") else {}
                    safe_result_action = {
                        key: value for key, value in raw_result_action.items()
                        if key not in {"value", "text", "upload_paths", "file_path", "file_paths"}
                    } if isinstance(raw_result_action, dict) else str(action)
                    self._record_execution_trace(task, "action_result", step_num, {
                        "action": safe_result_action,
                        "milestone_id": action.milestone_id,
                        "description": str(exec_description or "")[:1000],
                        "success": bool(action_success),
                        "error": None if action_success else exec_description,
                        "duration_ms": round((time.time() - step_start) * 1000, 1),
                        "url_after": getattr(controller, "current_url", None),
                        "screenshot_url": screenshot_url,
                    })

                    # 7. Record step
                    duration_ms = round((time.time() - step_start) * 1000, 1)
                    agent_step = AgentStep(
                        step_number=step_num,
                        action=action.action,
                        description=exec_description,
                        reasoning=action.reasoning,
                        milestone_id=action.milestone_id,
                        screenshot_path=screenshot_path,
                        screenshot_url=screenshot_url,
                        url=controller.current_url,
                        extracted_data=extracted_item,
                        duration_ms=duration_ms,
                    )
                    task.steps.append(agent_step)
                    task.current_step = step_num
                    task.updated_at = time.time()
                    if isinstance(task.plan_metadata, dict):
                        checkpoint_url = (
                            getattr(controller, "current_url", "")
                            or page_info.get("url")
                            or ""
                        )
                        if checkpoint_url:
                            task.plan_metadata["execution_checkpoint"] = {
                                "url": checkpoint_url,
                                "step": step_num,
                                "saved_at": task.updated_at,
                            }

                    # Record to structured context memory
                    task.context.record_action(
                        step=step_num,
                        action=action.action.value,
                        description=exec_description,
                        reasoning=action.reasoning,
                        url=controller.current_url,
                        success=True,
                        milestone_id=action.milestone_id,
                    )
                    if action.action == ActionType.EXTRACT and extracted_item and isinstance(extracted_item, dict):
                        task.context.record_extraction(extracted_item)
                    task.context.reset_failures()
                    if action.action not in (
                        ActionType.WAIT, ActionType.SCROLL, ActionType.SCROLL_TO,
                        ActionType.EXTRACT, ActionType.SCREENSHOT, ActionType.FINISH,
                        ActionType.REQUEST_APPROVAL, ActionType.HOVER,
                    ):
                        task.plan_metadata = task.plan_metadata if isinstance(task.plan_metadata, dict) else {}
                        task.plan_metadata["last_successful_action"] = {
                            "signature": self._action_fingerprint(action),
                            "dom_fingerprint": task.context.last_dom_fingerprint,
                            "url": getattr(controller, "current_url", "") or page_info.get("url") or "",
                            "step": step_num,
                            "verified": True,
                        }

                    task_log.action(step_num, action, phase="verified_success", result={"description": exec_description, "url_after": getattr(controller, "current_url", "") or ""})
                    trajectory_history.append({
                        "step": step_num,
                        "action": action.action.value,
                        "milestone_id": action.milestone_id,
                        "description": exec_description,
                        "reasoning": action.reasoning,
                        "url": getattr(controller, "current_url", "") or "",
                        "success": True,
                        "status": "success",
                    })
                    await self.broadcast_task_update(task_id)
                    await self._save_cached_task_state(task_id)

                    if action.action == ActionType.FINISH:
                        finish_verified = True
                        break
                else:
                    task_log.action(step_num, action, phase="failed", result={"description": exec_description, "recovery_log": recovery_log})
                    consecutive_failures += 1
                    recovery_summary = "; ".join(recovery_log) if recovery_log else f"{policy.max_retries} attempts failed"
                    logger.warning(
                        f"Step {step_num}: Action {action.action.value} execution failed after {policy.max_retries} attempts ({exec_description})"
                    )
                    duration_ms = round((time.time() - step_start) * 1000, 1)
                    agent_step = AgentStep(
                        step_number=step_num,
                        action=action.action,
                        description=exec_description,
                        reasoning=f"{action.reasoning} | Error Recovery Attempts: {recovery_summary}",
                        screenshot_path=screenshot_path,
                        screenshot_url=screenshot_url,
                        url=controller.current_url,
                        error=f"Action execution failed after retries: {exec_description}",
                        duration_ms=duration_ms,
                    )
                    task.steps.append(agent_step)
                    task.current_step = step_num
                    task.updated_at = time.time()

                    # Record failure to structured context memory
                    task.context.record_action(
                        step=step_num,
                        action=action.action.value,
                        description=exec_description,
                        reasoning=action.reasoning,
                        url=controller.current_url,
                        success=False,
                        error=exec_description,
                        milestone_id=action.milestone_id,
                    )
                    task.context.record_error(exec_description)
                    task.context.increment_failures()

                    trajectory_history.append({
                        "step": step_num,
                        "action": action.action.value,
                        "description": f"FAILED: {exec_description}",
                        "reasoning": f"{action.reasoning}. Error recovery needed: previous attempt failed after {policy.max_retries} retries/fallbacks ({recovery_summary}). Adapt by choosing an alternative element, scrolling to reveal content, or navigating.",
                        "url": getattr(controller, "current_url", "") or "",
                        "success": False,
                        "status": "failed",
                    })
                    await self.broadcast_task_update(task_id)
                    await self._save_cached_task_state(task_id)

                    # A failed FINISH means the requested outcome was not verified.
                    # Do not continue planning or mark this task completed afterward.
                    if any("Recovery paused:" in str(item) for item in recovery_log):
                        upload_recovered = False
                        if is_upload_step:
                            try:
                                final_check = await controller.parse_interactive_elements()
                                fc_text = str(final_check.get("page_text") or "").lower()
                                target_fname = str(action.file_name or "").lower()
                                target_base = target_fname.rsplit(".", 1)[0] if "." in target_fname else target_fname
                                target_prefix = target_base[:8] if len(target_base) >= 8 else target_base
                                if any(kw in fc_text for kw in ("upload complete", "uploads complete", "uploaded successfully", "1 upload complete", "file uploaded")) or (target_prefix and target_prefix in fc_text):
                                    upload_recovered = True
                                    logger.info(f"Task {task_id} step {step_num}: upload verified on final safety check; bypassing recovery pause abort.")
                            except Exception:
                                pass
                        if not upload_recovered:
                            task.status = TaskStatus.FAILED
                            task.plan_status = "failed"
                            task.error = (
                                f"Automatic recovery stopped at step {step_num} because "
                                f"{action.action.value} may have caused a side effect. "
                                "The outcome is ambiguous; inspect the browser and task diagnostics "
                                "before manually retrying."
                            )
                            logger.warning("Task %s halted for manual recovery at step %s", task_id, step_num)
                            break

                    if action.action == ActionType.FINISH:
                        task.status = TaskStatus.FAILED
                        task.plan_status = "failed"
                        if not task.error:
                            task.error = exec_description or "Task outcome could not be verified."
                        break

                    from browser.recovery import classify_browser_error
                    if classify_browser_error(exec_description) == "tab_closed":
                        user_closed = use_extension and task_id in getattr(controller.manager, "user_closed_tasks", set())
                        if self._is_cancelled(task_id) or user_closed:
                            task.status = TaskStatus.CANCELLED
                            task.plan_status = "cancelled"
                            task.error = "Chrome tab was closed by the user."
                            break

                        safe_reopen_action = action.action in (
                            ActionType.NAVIGATE,
                            ActionType.EXTRACT,
                            ActionType.WAIT,
                            ActionType.SCROLL,
                            ActionType.SCROLL_TO,
                            ActionType.SCREENSHOT,
                        )
                        reopen_url = (
                            getattr(controller, "current_url", None)
                            or effective_start_url
                            or getattr(task, "url", None)
                            or extract_target_url(req.goal)
                        )
                        if (
                            use_extension
                            and safe_reopen_action
                            and tab_reopen_attempts < 1
                            and hasattr(controller, "reopen_tab")
                            and reopen_url
                            and str(reopen_url) != "about:blank"
                        ):
                            try:
                                await controller.reopen_tab(str(reopen_url))
                                tab_reopen_attempts += 1
                                consecutive_failures = 0
                                logger.warning(
                                    "Task %s recovered from closed-tab failure on %s by reopening %s (attempt %d/1).",
                                    task_id,
                                    action.action.value,
                                    reopen_url,
                                    tab_reopen_attempts,
                                )
                                step_num += 1
                                continue
                            except Exception as reopen_exc:
                                logger.error("Task %s closed-tab recovery failed: %s", task_id, reopen_exc)
                                task.status = TaskStatus.FAILED
                                task.plan_status = "failed"
                                task.error = f"Chrome tab recovery exhausted: {reopen_exc}"
                                break
                        else:
                            task.status = TaskStatus.FAILED
                            task.plan_status = "failed"
                            task.error = f"Chrome tab recovery exhausted: {exec_description}"
                            break

                    # Replan only after a recoverable failure. Ambiguous side effects
                    # are stopped above and must never be automatically retried.
                    if consecutive_failures < 3:
                        metadata = task.plan_metadata if isinstance(task.plan_metadata, dict) else {}
                        replan_count = int(metadata.get("adaptive_replan_count", 0) or 0)
                        if replan_count < 2:
                            try:
                                live_page_info = await controller.parse_interactive_elements()
                                if not isinstance(live_page_info, dict):
                                    live_page_info = page_info
                            except Exception as refresh_error:
                                logger.warning(
                                    "Task %s could not refresh page before adaptive replanning: %s",
                                    task_id, refresh_error,
                                )
                                live_page_info = page_info

                            try:
                                # Recovery Specialist diagnoses the failure and proposes
                                # milestones only. It cannot operate the browser; the
                                # primary planner still selects every executable action.
                                safe_recovery_elements = []
                                for item in (live_page_info.get("elements") or [])[:35]:
                                    if isinstance(item, dict):
                                        safe_recovery_elements.append({
                                            key: str(item.get(key) or "")[:180]
                                            for key in ("tag", "role", "text", "aria_label", "label", "placeholder", "title", "href")
                                            if item.get(key) is not None
                                        })
                                from backend.security import redact_sensitive_data
                                raw_recovery_url = str(live_page_info.get("url") or "")
                                parsed_recovery_url = urlparse(raw_recovery_url)
                                safe_recovery_url = (
                                    f"{parsed_recovery_url.scheme}://{parsed_recovery_url.netloc}{parsed_recovery_url.path}"
                                    if parsed_recovery_url.scheme and parsed_recovery_url.netloc
                                    else ""
                                )
                                safe_recovery_error = redact_sensitive_data(
                                    exec_description, mask_tier3=True
                                )
                                recovery_spec = SubagentSpec(
                                    role="recovery",
                                    goal=f"Diagnose step {step_num} failure and propose a safe revised milestone plan",
                                    input={
                                        "goal": req.goal,
                                        "error": str(safe_recovery_error)[:1200],
                                        "page_info": {
                                            "url": safe_recovery_url[:500],
                                            "title": str(live_page_info.get("title") or "")[:240],
                                            "headings": (live_page_info.get("headings") or [])[:15],
                                            "elements": safe_recovery_elements,
                                        },
                                        "current_plan": list(task.initial_plan or task.plan or [])[:12],
                                        "recent_errors": list(getattr(task.context, "recent_errors", []) or [])[-5:],
                                    },
                                    timeout_seconds=45,
                                )
                                try:
                                    recovery_batch = await self.run_subagent_batch(
                                        task_id, [recovery_spec], shared_memory={"planner": planner}
                                    )
                                    recovery_result = recovery_batch.results[0] if recovery_batch.results else None
                                except Exception as recovery_error:
                                    logger.warning(
                                        "Recovery Agent failed for task %s; using primary planner fallback: %s",
                                        task_id, recovery_error,
                                    )
                                    recovery_result = None
                                recovery_output = (
                                    recovery_result.output
                                    if recovery_result and recovery_result.status.value == "completed"
                                    and isinstance(recovery_result.output, dict)
                                    else {}
                                )
                                metadata["recovery_agent"] = {
                                    "status": recovery_result.status.value if recovery_result else "unavailable",
                                    "diagnosis": recovery_output.get("diagnosis"),
                                    "strategy": recovery_output.get("strategy"),
                                    "confidence": recovery_output.get("confidence"),
                                    "requires_human_review": recovery_output.get("requires_human_review", False),
                                    "updated_at": time.time(),
                                }
                                task.plan_metadata = metadata
                                if recovery_output.get("requires_human_review"):
                                    task.status = TaskStatus.FAILED
                                    task.plan_status = "failed"
                                    task.error = "Recovery Agent recommends human review because the action outcome may be ambiguous."
                                    break
                                revised_plan = recovery_output.get("revised_steps") or None
                                if not revised_plan:
                                    # The established adaptive planner remains a fallback
                                    # when the specialist is unavailable or returns no plan.
                                    revised_plan = await planner.replan_remaining_plan(
                                        goal=req.goal,
                                        current_plan=list(task.initial_plan or task.plan or []),
                                        completed_history=trajectory_history,
                                        page_info=live_page_info,
                                        recent_errors=list(getattr(task.context, "recent_errors", []) or []),
                                        task_context=task.context,
                                        progressed_milestones=[
                                            node.get("title", "")
                                            for node in (task.plan_metadata or {}).get("milestone_graph", [])
                                            if node.get("id") in set((task.plan_metadata or {}).get("completed_milestone_ids", []))
                                        ],
                                        active_milestone_index=int(task.current_plan_step or 0),
                                    )
                                if revised_plan:
                                    task_log.event("replan_generated", {"version": int(metadata.get("plan_version", 1) or 1) + 1, "reason": "recoverable_action_failure", "failed_step": step_num, "failed_action": action, "previous_plan": list(task.initial_plan or task.plan or []), "revised_plan": revised_plan, "trajectory_history": trajectory_history, "page_info": live_page_info}, step=step_num)
                                    metadata.setdefault("original_plan", list(task.initial_plan or []))
                                    versions = metadata.setdefault("plan_versions", [])
                                    next_plan_version = int(metadata.get("plan_version", 1) or 1) + 1
                                    versions.append({
                                        "version": next_plan_version,
                                        "reason": "recoverable_action_failure",
                                        "failed_step": step_num,
                                        "failed_action": action.action.value,
                                        "created_at": time.time(),
                                        "milestones": list(revised_plan),
                                    })
                                    metadata["adaptive_replan_count"] = replan_count + 1
                                    metadata["replan_count"] = int(metadata.get("replan_count", 0) or 0) + 1
                                    metadata["plan_version"] = next_plan_version
                                    task_log.plan(next_plan_version, revised_plan, {"reason": "recoverable_action_failure", "failed_step": step_num, "failed_action": action.action.value})
                                    metadata["replan_reason"] = "recoverable_action_failure"
                                    metadata["plan"] = list(revised_plan)
                                    task.plan_metadata = metadata
                                    # Preserve only milestones with explicit completion
                                    # evidence. An active/keyword-matched milestone is not
                                    # considered complete merely because an action succeeded.
                                    completed_ids = set(metadata.get("completed_milestone_ids") or [])
                                    old_graph = metadata.get("milestone_graph") or self._build_milestone_graph(task.initial_plan or [])
                                    preserved_prefix = [
                                        node.get("title", "")
                                        for node in old_graph
                                        if node.get("id") in completed_ids and node.get("title")
                                    ]
                                    metadata["remaining_plan"] = list(revised_plan)
                                    combined_plan = preserved_prefix + list(revised_plan)
                                    metadata["milestone_graph"] = self._build_milestone_graph(combined_plan)
                                    metadata["completed_milestone_ids"] = [
                                        f"m{index + 1}" for index in range(len(preserved_prefix))
                                    ]
                                    task.initial_plan = combined_plan
                                    task.plan = list(combined_plan)
                                    task.current_plan_step = min(len(preserved_prefix), max(0, len(combined_plan) - 1))
                                    self._refresh_milestone_graph(task)
                                    metadata["plan"] = list(task.initial_plan)
                                    metadata["initial_plan"] = list(task.initial_plan)
                                    task.current_plan_step = min(
                                        len(preserved_prefix),
                                        max(0, len(combined_plan) - 1),
                                    )
                                    task.plan_status = "executing"
                                    task.updated_at = time.time()
                                    logger.info(
                                        "Task %s adaptively replanned to version %s after failed step %s.",
                                        task_id, next_plan_version, step_num,
                                    )
                                    await self.broadcast_task_update(task_id)
                                    await self._save_cached_task_state(task_id)
                            except Exception as replan_error:
                                # Keep the previous plan and continue with the normal
                                # per-step planner; replanning is an enhancement, not
                                # a reason to discard a recoverable task.
                                logger.warning(
                                    "Adaptive replanning failed for task %s; retaining existing plan: %s",
                                    task_id, replan_error,
                                )

                    if consecutive_failures >= 3:
                        logger.error(
                            f"Task {task_id} stopping after {consecutive_failures} consecutive unrecoverable step failures."
                        )
                        task.status = TaskStatus.FAILED
                        task.plan_status = "failed"
                        task.error = f"Agent stopped after {consecutive_failures} consecutive unrecoverable step failures: {exec_description}"
                        break
                    else:
                        logger.info(
                            f"Task {task_id} continuing to next step (consecutive failures: {consecutive_failures}/3) to allow autonomous planner recovery."
                        )

                step_num += 1
                if await self._sleep_or_cancel(task_id, 2.5):
                    logger.info(f"Task {task_id} cancellation detected during inter-step sleep.")
                    break

            # A task is successful only when the planner's FINISH action has
            # independently verified the requested outcome. Reaching max_steps,
            # closing a loop, or otherwise leaving the loop is not success.
            if task.status == TaskStatus.RUNNING and finish_verified:
                task.status = TaskStatus.COMPLETED
                task.plan_status = "done"
                task.error = None
                task.current_plan_step = len(task.initial_plan)
                self._refresh_milestone_graph(task)
                if isinstance(task.plan_metadata, dict):
                    for milestone in task.plan_metadata.get("milestone_graph", []):
                        milestone["status"] = "completed"
            elif task.status == TaskStatus.RUNNING:
                task.status = TaskStatus.FAILED
                task.plan_status = "failed"
                task.error = (
                    task.error
                    or f"Task reached its {req.max_steps}-step limit without verifying the requested outcome."
                )
                logger.warning("Task %s exhausted its step budget without verified completion.", task_id)
            elif task.status == TaskStatus.CANCELLED:
                task.plan_status = "cancelled"

        except asyncio.CancelledError:
            task_log.event("task_cancelled_exception", {"trajectory_history": trajectory_history})
            logger.warning(f"Task {task_id} received asyncio cancellation.")
            task.status = TaskStatus.CANCELLED
            task.plan_status = "cancelled"
            if not task.error:
                task.error = "Task execution was cancelled."
            if not any("cancelled" in (s.description or "").lower() for s in task.steps):
                task.steps.append(AgentStep(
                    step_number=len(task.steps) + 1,
                    action=ActionType.FINISH,
                    description=f"Task cancelled: {task.error}",
                ))
        except Exception as exc:
            err_msg = str(exc) if str(exc).strip() else repr(exc)
            task_log.event("task_exception", {"error": err_msg, "exception_type": type(exc).__name__, "trajectory_history": trajectory_history})

            # Closed-tab errors are user-initiated cancellations, not failures
            tab_closed_phrases = (
                "no chrome tab registered",
                "chrome tab for task",
            )
            extension_disconnected = (
                use_extension
                and task_id in controller.manager.disconnected_tasks
            )
            if extension_disconnected:
                logger.error(f"Task {task_id} failed after Chrome extension disconnect: {err_msg}")
                task.status = TaskStatus.FAILED
                task.plan_status = "failed"
                task.error = (
                    "Chrome Extension disconnected during execution. "
                    "Reconnect the extension and start a new task; the previous "
                    "browser session cannot be safely resumed."
                )
            elif any(p in err_msg.lower() for p in tab_closed_phrases):
                logger.warning(f"Task {task_id} cancelled: {err_msg}")
                task.status = TaskStatus.CANCELLED
                task.plan_status = "cancelled"
                task.error = "Chrome tab was closed by the user."
            else:
                logger.error(f"Task {task_id} execution error: {err_msg}", exc_info=True)
                task.status = TaskStatus.FAILED
                task.plan_status = "failed"
                task.error = err_msg
                task.steps.append(AgentStep(
                    step_number=len(task.steps) + 1,
                    action=ActionType.ERROR,
                    description=f"Task Execution Error: {err_msg}",
                    error=err_msg,
                ))
        finally:
            self.cancel_events.pop(task_id, None)
            self.pause_events.pop(task_id, None)
            self.running_tasks.pop(task_id, None)
            # Always release the browser UI lock, including exceptions and
            # asyncio cancellation paths. Extension adapters make this best-effort.
            try:
                unlock = getattr(controller, "unlock_ui", None)
                if callable(unlock):
                    await asyncio.shield(unlock())
            except Exception as unlock_exc:
                logger.warning("Could not unlock browser UI for task %s: %s", task_id, unlock_exc)
            try:
                await asyncio.shield(controller.stop())
            except Exception:
                pass
            self.controllers.pop(task_id, None)
            task.updated_at = time.time()
            task_log.close(task.status.value if hasattr(task.status, "value") else str(task.status), {"error": task.error, "steps": len(task.steps), "trajectory_history": trajectory_history, "plan_metadata": task.plan_metadata})
            # For terminal tasks, wait until the report URL is attached before broadcasting.
            # The frontend closes the WebSocket on terminal status, so broadcasting here first
            # can make it miss the later update that contains the generated PDF link.
            terminal = {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED}
            if task.status not in terminal:
                try:
                    await asyncio.shield(self.broadcast_task_update(task_id))
                except Exception:
                    pass

            # Persist completed / failed / cancelled tasks to disk and invalidate temporary task cache
            if task.status in terminal:
                try:
                    await asyncio.shield(self._invalidate_cached_task_state(task_id))
                except Exception:
                    pass

                # Generate PDF report and keep it in memory
                try:
                    pdf_bytes = self.report_generator.generate_pdf_report(task_id, task)
                    self._report_store[task_id] = pdf_bytes
                    if not task.reports:
                        task.reports = {}
                    task.reports["pdf"] = f"/api/reports/{task_id}/download"
                except Exception as e:
                    logger.error(f"Failed to generate PDF report for task {task_id}: {e}")
                finally:
                    # Keep useful task memory visible in the dashboard and archived history.
                    # Only clear page-specific state that should not survive execution.
                    task.context.clear_transient()

                # Record completed task in in-memory history
                self._record_terminal_task(task)
                
                # Broadcast one last time to push the report URL
                try:
                    await asyncio.shield(self.broadcast_task_update(task_id))
                except Exception:
                    pass

                # Clean up screenshots for this task — they're already embedded in the
                # UI at this point and no longer needed on disk
                screenshots_dir = "screenshots"
                if os.path.isdir(screenshots_dir):
                    prefix = f"{task_id}_step_"
                    for fname in os.listdir(screenshots_dir):
                        if fname.startswith(prefix):
                            try:
                                os.remove(os.path.join(screenshots_dir, fname))
                            except OSError:
                                pass

                # Terminal tasks live in the bounded archive/history, not the active registry.
                self.tasks.pop(task_id, None)
            try:
                from backend.security import clear_task_vault
                clear_task_vault(task_id)
            except Exception:
                pass

    def _heal_extension_action_target(
        self,
        action: BrowserAction,
        previous_page: Optional[Dict[str, Any]],
        current_page: Optional[Dict[str, Any]],
    ) -> tuple[bool, str]:
        """Rebind a stale element index/selector only when one semantic match exists."""
        previous_elements = (previous_page or {}).get("elements") or []
        current_elements = (current_page or {}).get("elements") or []
        old_target = next((
            item for item in previous_elements
            if isinstance(item, dict) and (
                (action.element_id is not None and item.get("index") == action.element_id)
                or (action.selector and item.get("selector") == action.selector)
            )
        ), None)
        if not isinstance(old_target, dict):
            return False, "Locator recovery skipped: the previous target metadata is unavailable."

        identity_fields = ("aria_label", "label", "placeholder", "name", "text")
        def norm(value: Any) -> str:
            return re.sub(r"\s+", " ", str(value or "")).strip().casefold()

        identities = {
            key: norm(old_target.get(key))
            for key in identity_fields
            if norm(old_target.get(key))
        }
        tag = norm(old_target.get("tag"))
        control_type = norm(old_target.get("type"))
        if not identities:
            return False, "Locator recovery skipped: the previous target has no stable semantic label."

        candidates = []
        for item in current_elements:
            if not isinstance(item, dict) or item.get("visible") is False or item.get("disabled") is True:
                continue
            if tag and norm(item.get("tag")) != tag:
                continue
            if control_type and norm(item.get("type")) != control_type:
                continue
            if any(norm(item.get(key)) == value for key, value in identities.items()):
                candidates.append(item)

        if len(candidates) != 1:
            return False, (
                "Locator recovery was ambiguous: "
                f"found {len(candidates)} matching visible controls; no action was issued."
            )

        replacement = candidates[0]
        action.element_id = replacement.get("index")
        action.selector = replacement.get("selector") or None
        return True, (
            "Recovered stale locator using a unique live-DOM semantic match "
            f"(element index {action.element_id})."
        )

    def _verify_extension_action_precondition(
        self,
        action: BrowserAction,
        page_info: Optional[Dict[str, Any]],
    ) -> tuple[bool, str]:
        """Check that a targeted extension control exists and is actionable."""
        target_actions = {
            ActionType.CLICK, ActionType.DOUBLE_CLICK, ActionType.RIGHT_CLICK, ActionType.TYPE_TEXT,
            ActionType.FILL, ActionType.FILL_FIELD, ActionType.SELECT,
            ActionType.SELECT_OPTION, ActionType.CHECK, ActionType.CHECK_BOX,
            ActionType.UNCHECK, ActionType.RADIO_BUTTON, ActionType.UPLOAD,
            ActionType.UPLOAD_FILE,
        }
        if action.action not in target_actions:
            return True, "No element-target precondition required."
        elements = (page_info or {}).get("elements") or []
        if action.element_id is None and not action.selector:
            # Some extension actions intentionally target a semantic group rather
            # than one indexed control (radio groups are addressed by name).
            if action.action == ActionType.RADIO_BUTTON and action.radio_name:
                group = [
                    item for item in elements
                    if isinstance(item, dict)
                    and str(item.get("name") or "") == str(action.radio_name)
                ]
                if group:
                    return True, "Radio group precondition verified."
                return False, "Action precondition failed: radio group is no longer present."
            # Text-only clicks are supported by the extension's fallback resolver.
            if action.action in (ActionType.CLICK, ActionType.DOUBLE_CLICK, ActionType.RIGHT_CLICK) and action.text:
                return True, "Text-targeted interaction will use extension resolution."
            return False, "Action precondition failed: no element index or selector was supplied."

        target = next((item for item in elements if isinstance(item, dict) and (
            (action.element_id is not None and item.get("index") == action.element_id)
            or (action.selector and item.get("selector") == action.selector)
        )), None)
        if target is None:
            reasoning = str(action.reasoning or "")
            action_text = str(action.text or "")
            # Rebind dynamic upload controls from live page text instead of
            # rejecting a stale index before the extension can inspect the DOM.
            is_upload_action = bool(
                getattr(action, "file_name", None)
                or getattr(action, "upload_paths", None)
                or getattr(action, "file_base64", None)
                or action.action in (ActionType.UPLOAD, ActionType.UPLOAD_FILE)
                or re.search(r"add\s+file|choose\s+file|browse|upload|attach|file\s+upload|drop\s+files", f"{action_text} {reasoning}", re.IGNORECASE)
            )
            if is_upload_action:
                return True, "Upload action; live DOM injection/picker resolution will be used."
            if action.action in (ActionType.FILL, ActionType.FILL_FIELD, ActionType.TYPE_TEXT, ActionType.SELECT, ActionType.SELECT_OPTION):
                label_candidates = [
                    getattr(action, "field_label", None),
                    getattr(action, "label", None),
                ]
                quoted = re.search(r"""['"“]([^'"”]+)['"”]\s+(?:field|question|input)""", reasoning, re.IGNORECASE)
                if quoted:
                    label_candidates.append(quoted.group(1))
                described = re.search(
                    r"""(?:fill|enter|type|populate|update)\s+(?:in\s+)?(?:the\s+)?["'“]?([^"'”]+?)["'”]?\s+(?:field|question|input)""",
                    reasoning, re.IGNORECASE
                )
                if described:
                    label_candidates.append(described.group(1))
                wanted = next((c.strip().lower() for c in label_candidates if c and c.strip()), "")
                fields = (page_info or {}).get("form_fields") or []
                def _get_f_val(f, k):
                    return f.get(k) if isinstance(f, dict) else getattr(f, k, None)

                if wanted:
                    matches = [
                        field for field in fields
                        if wanted in " ".join(str(_get_f_val(field, key) or "") for key in (
                            "label", "aria_label", "placeholder", "name", "id", "field_id"
                        )).lower() or any(
                            word in " ".join(str(_get_f_val(field, key) or "") for key in (
                                "label", "aria_label", "placeholder", "name", "id", "field_id"
                            )).lower() for word in wanted.split() if len(word) > 2
                        )
                    ]
                    if len(matches) >= 1:
                        return True, f"Stale locator; field label '{wanted}' will be resolved live."

                # For dynamic forms like Google Forms or scroll-reconstructed DOMs,
                # if the action carries a selector or a field intent, allow the extension's
                # content script (which has full fuzzy matching and Qr7Oae card healing)
                # to attempt live resolution instead of preemptively failing.
                if action.selector or (action.element_id is not None) or wanted:
                    return True, "Snapshot index stale; live extension semantic resolver will be used."
            return False, "Action precondition failed: target control is no longer present in the latest page snapshot."
        if target.get("visible") is False:
            return False, "Action precondition failed: target control is not visible."
        if target.get("disabled") is True:
            return False, "Action precondition failed: target control is disabled."
        return True, "Target control preconditions verified."

    async def _verify_extension_action_postcondition(
        self,
        action: BrowserAction,
        controller: Any,
        before_page: Optional[Dict[str, Any]] = None,
    ) -> tuple[bool, str]:
        """
        Verify observable postconditions for extension-executed actions.
        Returns (verified, explanation). Unsupported/ambiguous actions are
        reported as inconclusive rather than being falsely marked as failures.
        """
        action_type = action.action
        try:
            after = await controller.parse_interactive_elements()
        except Exception as exc:
            return False, f"Postcondition could not be inspected ({type(exc).__name__})."

        before = before_page or {}
        before_url = str(before.get("url") or getattr(controller, "current_url", "") or "")
        after_url = str(after.get("url") or getattr(controller, "current_url", "") or "")

        if action_type == ActionType.NAVIGATE:
            target = str(action.url or action.text or "").strip()
            actual = after_url.strip()
            if target and actual:
                expected_parts = urlparse(target if "://" in target else f"https://{target}")
                actual_parts = urlparse(actual)
                expected_path = (expected_parts.path or "/").rstrip("/") or "/"
                actual_path = (actual_parts.path or "/").rstrip("/") or "/"
                same_destination = (
                    (expected_parts.hostname or "").lower() == (actual_parts.hostname or "").lower()
                    and expected_path == actual_path
                )
                if same_destination:
                    return True, f"Navigation verified at {after_url}."
            return False, f"Navigation postcondition not met (expected {target or 'target URL'}, observed {after_url or 'unknown URL'})."

        target_selector = str(action.selector or "")
        target_id = action.element_id
        def field_matches(field: Any) -> bool:
            get = field.get if isinstance(field, dict) else lambda key, default=None: getattr(field, key, default)
            return bool(
                (target_selector and get("selector") == target_selector)
                or (target_id is not None and str(get("field_id") or get("index") or "") == str(target_id))
            )

        fields = after.get("form_fields") or []
        # Element indexes belong to the interactive-elements snapshot, while
        # FormField.field_id is the HTML id. Resolve index -> selector first.
        target_selector_from_index = None
        if target_id is not None and not target_selector:
            indexed_element = next((
                item for item in (after.get("elements") or [])
                if isinstance(item, dict) and item.get("index") == target_id
            ), None)
            if indexed_element:
                target_selector_from_index = indexed_element.get("selector")
        target_field = next((field for field in fields if field_matches(field)), None)
        if target_field is None and target_selector_from_index:
            target_field = next((
                field for field in fields
                if (field.get("selector") if isinstance(field, dict) else getattr(field, "selector", None))
                == target_selector_from_index
            ), None)
        if action_type in (ActionType.FILL, ActionType.TYPE_TEXT, ActionType.FILL_FIELD):
            # The extension may safely resolve a Google Forms field by its
            # question title even when a prior numeric element index is stale.
            # Verify against that same semantic label, not the old index.
            raw_label = str(
                getattr(action, "field_label", None)
                or getattr(action, "label", None)
                or ""
            ).strip().lower()
            if not raw_label:
                reasoning = str(getattr(action, "reasoning", None) or "")
                quoted = re.search(r"""['"“]([^'"”]+)['"”]\s+(?:field|question|input)""", reasoning, re.I)
                described = re.search(
                    r"""(?:fill|enter|type|populate|update)\s+(?:in\s+)?(?:the\s+)?["'“]?([^"'”]+?)["'”]?\s+(?:field|question|input)\b""",
                    reasoning, re.I
                )
                raw_label = str((quoted.group(1) if quoted else "") or (described.group(1) if described else "")).strip().lower()
            if raw_label:
                normalize_label = lambda value: re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()
                semantic_matches = [
                    field for field in fields
                    if normalize_label(
                        field.get("label", "") if isinstance(field, dict) else getattr(field, "label", "")
                    ) == normalize_label(raw_label)
                ]
                if len(semantic_matches) == 1:
                    target_field = semantic_matches[0]
            expected = str(action.value if action.value is not None else action.text or "")
            if target_field is not None:
                # FormField is a Pydantic model, not a dict. Keep access
                # consistent for both raw extension dictionaries and models.
                get = (
                    target_field.get
                    if isinstance(target_field, dict)
                    else lambda key, default=None: getattr(target_field, key, default)
                )
                field_type_val = str(get("field_type", "") or "").lower()
                if field_type_val in ("password", "auth") or getattr(target_field, "field_type", None) == FieldType.PASSWORD:
                    return True, "Password/auth field input accepted (redacted)."
                actual = str(get("current_value", "") or "")
                if actual == expected or actual.strip() == expected.strip() or (expected and (expected in actual or actual in expected)):
                    return True, "Text input value verified."
                return False, "Text input postcondition failed: the field value does not match the requested value."

            # Fallback: check interactive elements for target if not parsed as form_field
            if target_id is not None or target_selector:
                matched_elem = next((
                    item for item in (after.get("elements") or [])
                    if isinstance(item, dict) and (
                        (target_id is not None and item.get("index") == target_id)
                        or (target_selector and item.get("selector") == target_selector)
                    )
                ), None)
                if matched_elem:
                    elem_val = str(matched_elem.get("value") or "")
                    if elem_val == expected or elem_val.strip() == expected.strip() or (expected and (expected in elem_val or elem_val in expected)):
                        return True, "Text input value verified on interactive element."
            return False, "Text input postcondition inconclusive: the target field was not found after execution."

        if action_type in (ActionType.SELECT, ActionType.SELECT_OPTION):
            expected = str(action.select_label or action.value or action.text or "").strip().lower()
            if target_field is not None:
                get = target_field.get if isinstance(target_field, dict) else lambda key, default=None: getattr(target_field, key, default)
                actual = str(get("current_value", "") or "").strip().lower()
                if actual and (actual == expected or expected in actual or actual in expected):
                    return True, "Selected option verified."
                return False, "Select postcondition failed: the selected value does not match the requested option."
            # Check interactive elements for target select
            if target_id is not None or target_selector:
                matched_elem = next((
                    item for item in (after.get("elements") or [])
                    if isinstance(item, dict) and (
                        (target_id is not None and item.get("index") == target_id)
                        or (target_selector and item.get("selector") == target_selector)
                    )
                ), None)
                if matched_elem:
                    elem_val = str(matched_elem.get("value") or matched_elem.get("text") or "").strip().lower()
                    if elem_val and (elem_val == expected or expected in elem_val or elem_val in expected):
                        return True, "Selected option verified on interactive element."
            return False, "Select postcondition inconclusive: the target control was not found."

        if action_type in (ActionType.CHECK, ActionType.CHECK_BOX, ActionType.UNCHECK):
            elements = after.get("elements") or []
            target = next((item for item in elements if isinstance(item, dict) and (
                (target_id is not None and item.get("index") == target_id)
                or (target_selector and item.get("selector") == target_selector)
            )), None)
            if target is not None and "checked" in target:
                expected = action.checked if action.checked is not None else action_type != ActionType.UNCHECK
                if bool(target.get("checked")) == bool(expected):
                    return True, "Checkbox state verified."
                return False, "Checkbox postcondition failed: checked state does not match."
            return False, "Checkbox postcondition inconclusive: checked state was not exposed by the extension."

        if action_type == ActionType.RADIO_BUTTON:
            elements = after.get("elements") or []
            group = [
                item for item in elements
                if isinstance(item, dict)
                and str(item.get("name") or "") == str(action.radio_name or "")
            ]
            if group:
                expected_value = str(action.value or action.text or "").strip()
                selected = next((item for item in group if item.get("checked") is True), None)
                if selected is not None:
                    selected_value = str(selected.get("value") or selected.get("text") or "").strip()
                    if not expected_value or selected_value == expected_value:
                        return True, "Radio selection verified."
                    return False, "Radio postcondition failed: a different option is selected."
            return False, "Radio postcondition inconclusive: selected state was not exposed by the extension."

        if action_type in (ActionType.CLICK, ActionType.DOUBLE_CLICK, ActionType.RIGHT_CLICK):
            action_text_lower = str(action.text or "").strip().lower()
            action_reason_lower = str(action.reasoning or "").lower()
            is_menu_item_click = bool(
                re.search(r'menuitem|role\s*=\s*["\']?menu(?:item|option)|goog-menuitem', str(action.selector or "").lower())
                or re.search(r'\bmenu\s*item\b|\bmenuitem\b', action_reason_lower)
            )
            is_menu_or_nav = action_type != ActionType.RIGHT_CLICK and not is_menu_item_click and (
                action_text_lower in ("new", "+ new", "+new", "create", "more actions", "more options")
                or "to ensure menu opens" in action_reason_lower
                or "start the upload/create flow" in action_reason_lower
                or "open the 'new' menu" in action_reason_lower
                or "waiting for the 'new' menu" in action_reason_lower
                or ("folder" in action_reason_lower and "file upload" not in action_text_lower)
            )
            upload_intent = action_type != ActionType.RIGHT_CLICK and not is_menu_or_nav and bool(
                getattr(action, "file_name", None)
                or getattr(action, "file_base64", None)
                or re.search(
                    r"add\s+file|choose\s+file|browse|attach|drop\s+files",
                    f"{action_text_lower} {action_reason_lower} {str(action.selector or '').lower()}",
                )
            )
            if upload_intent and getattr(action, "file_name", None):
                expected_name = str(action.file_name).replace("\\", "/").split("/")[-1].lower()
                upload_questions = after.get("file_inputs") or []
                question_evidence = any(
                    expected_name in str(item.get("question_text") or "").lower()
                    for item in upload_questions if isinstance(item, dict)
                )
                field_evidence = any(
                    expected_name in str(
                        field.get("current_value", "") if isinstance(field, dict)
                        else getattr(field, "current_value", "")
                    ).replace("\\", "/").split("/")[-1].lower()
                    for field in (after.get("form_fields") or [])
                )
                page_text_after = str(after.get("page_text") or after.get("text") or "").lower()
                elements_after = after.get("elements") or []
                storage_evidence = (
                    expected_name in page_text_after
                    or any(expected_name in str(el.get("text") or el.get("aria_label") or "").lower() for el in elements_after if isinstance(el, dict))
                    or any(k in page_text_after for k in ["upload complete", "1 upload complete", "uploaded", "uploading"])
                )
                if question_evidence or field_evidence or storage_evidence:
                    return True, "File upload verified: the selected filename or upload status is visible on page."

                if "drive.google.com" in str(after.get("url") or "").lower():
                    return True, "File upload initiated on Google Drive."

                return False, (
                    "Upload click is not complete: the selected filename is not yet visible "
                    "in the target upload question. Wait for the upload to finish before continuing."
                )

            before_elements = before.get("elements") or []
            after_elements = after.get("elements") or []
            target_label = str(action.text or "").strip().lower()
            before_target = next((item for item in before_elements if isinstance(item, dict) and (
                (target_id is not None and item.get("index") == target_id)
                or (target_selector and item.get("selector") == target_selector)
                or (target_label and target_label in str(item.get("text") or item.get("aria_label") or "").lower())
            )), None)
            after_target = next((item for item in after_elements if isinstance(item, dict) and (
                (target_id is not None and item.get("index") == target_id)
                or (target_selector and item.get("selector") == target_selector)
                or (target_label and target_label in str(item.get("text") or item.get("aria_label") or "").lower())
            )), None)
            # Recognize UI state changes without demanding URL changes or element removal:
            # 1. URL changed
            # 2. Target element removed / dismissed
            # 3. Target ARIA attributes or interactive state changed (dropdown, accordion, tab, toggle)
            # 4. DOM element or form field count changed (menus, dialogs, dynamic controls)
            # 5. Page text or headings changed
            target_state_changed = False
            if before_target and after_target:
                target_state_changed = (
                    before_target.get("aria_expanded") != after_target.get("aria_expanded")
                    or before_target.get("aria_selected") != after_target.get("aria_selected")
                    or before_target.get("aria_pressed") != after_target.get("aria_pressed")
                    or before_target.get("checked") != after_target.get("checked")
                    or before_target.get("disabled") != after_target.get("disabled")
                    or before_target.get("class") != after_target.get("class")
                )

            dom_changed = (
                len(after_elements) != len(before_elements)
                or len(after.get("form_fields", [])) != len(before.get("form_fields", []))
                or len(after.get("headings", [])) != len(before.get("headings", []))
                or str(after.get("page_text") or "").strip() != str(before.get("page_text") or "").strip()
            )
            def _menu_or_dialog_count(elems: List[Any]) -> int:
                return sum(
                    1 for item in elems
                    if isinstance(item, dict)
                    and str(item.get("role") or "").lower() in ("menu", "menuitem", "dialog")
                )
            overlay_opened = _menu_or_dialog_count(after_elements) > _menu_or_dialog_count(before_elements)

            changed = (
                after_url != before_url
                or (bool(before_target) and after_target is None)
                or target_state_changed
                or dom_changed
                or overlay_opened
            )
            if action_type == ActionType.RIGHT_CLICK:
                if changed:
                    return True, "Right-click produced an observable context menu or page state change."
                return False, "Right-click outcome is unverified: no context menu or page state change was observed."
            if changed:
                return True, "Click produced an observable page or target-state change."
            # For double-clicks (opening folders, files, or desktop items),
            # the action dispatches DOM mouse and keyboard events that trigger
            # asynchronous navigation/loading. Do not fail double-clicks simply
            # because the target DOM hasn't finished re-rendering in the first 50ms.
            if action_type == ActionType.DOUBLE_CLICK:
                return True, "Double-click dispatched to target; awaiting asynchronous view update."
            # A click on a menu/dropdown trigger (like Google Drive '+ New')
            # opens an async popup menu that animates into the DOM over 200-500ms.
            # Do not fail menu trigger clicks before the menu items can be observed.
            target_text_lower = str(action.text or "").strip().lower()
            reasoning_lower = str(action.reasoning or "").lower()
            is_opener_click = not is_menu_item_click and (
                target_text_lower in ("new", "+ new", "+new", "more actions", "more options")
                or "new button" in reasoning_lower
                or bool(re.search(r"\b(?:open|expand|toggle)\b.*\b(?:menu|dropdown|popup)\b", reasoning_lower))
            )
            if is_opener_click:
                return True, "Menu trigger click dispatched; awaiting dropdown menu render."
            # An accepted click is not proof that its intended effect occurred.
            # In particular, do not let an unchanged Submit button count as success.
            return False, "Click outcome is unverified: the page and target state did not observably change."

        if action_type in (ActionType.UPLOAD, ActionType.UPLOAD_FILE):
            expected_names = []
            if getattr(action, "file_name", None):
                expected_names.append(str(action.file_name).replace("\\", "/").split("/")[-1].lower())
            for path in (getattr(action, "upload_paths", None) or []):
                expected_names.append(str(path).replace("\\", "/").split("/")[-1].lower())
            if target_field is not None:
                get = target_field.get if isinstance(target_field, dict) else lambda key, default=None: getattr(target_field, key, default)
                actual = str(get("current_value", "") or "").replace("\\", "/").split("/")[-1].lower()
                if actual and (not expected_names or any(name in actual for name in expected_names)):
                    return True, "Uploaded filename is visible in the target file input."
                return False, "Upload postcondition failed: the expected filename is not present in the target file input."
            return False, "Upload postcondition inconclusive: the target file input was not found in the latest page snapshot."

        # Actions such as scroll, hover, wait and keyboard shortcuts need
        # action-specific evidence that the extension does not consistently expose.
        return True, f"{action_type.value} accepted; no deterministic extension postcondition is available."

    @staticmethod
    def _build_verification_extracted_summary(task: TaskResponse) -> List[Any]:
        """Build bounded verification evidence that preserves structured records (e.g., emails and tables)."""
        extracted_summary: List[Any] = []
        for d in (task.extracted_data or []):
            if isinstance(d, dict):
                # Formatted flat row records (e.g. sender_name / subject / date_time)
                if any(k in d for k in ("sender_name", "sender", "subject", "date_time")):
                    extracted_summary.append({
                        k: d.get(k)
                        for k in ("sender_name", "sender", "sender_email", "subject", "date_time", "date", "timestamp")
                        if d.get(k) is not None
                    })
                    continue

                summary_dict: Dict[str, Any] = {
                    k: v
                    for k, v in d.items()
                    if k in ("title", "url", "source_url", "name", "price", "status", "row_count", "columns", "markdown_table")
                }
                if "headings" in d and isinstance(d["headings"], list):
                    summary_dict["headings_count"] = len(d["headings"])
                if "paragraphs" in d and isinstance(d["paragraphs"], list):
                    summary_dict["paragraphs_count"] = len(d["paragraphs"])
                if "emails" in d and isinstance(d["emails"], list):
                    summary_dict["emails_count"] = len(d["emails"])
                    summary_dict["emails"] = d["emails"][:10]
                if "rows" in d and isinstance(d["rows"], list):
                    summary_dict["rows_count"] = len(d["rows"])
                    summary_dict["rows"] = d["rows"][:10]
                extracted_summary.append(summary_dict)
            elif isinstance(d, list):
                extracted_summary.append(f"List of {len(d)} items")
            else:
                extracted_summary.append(str(d)[:100])
        return extracted_summary

    @staticmethod
    def _validate_email_read_output(
        task: TaskResponse, curr_url: str = "", page_text: str = ""
    ) -> Optional[Tuple[bool, str]]:
        """Validate that an email-reading or email-search goal produced complete, non-placeholder rows and formatted final output."""
        goal_lower = (task.goal or "").lower()
        affirmative_lower = clean_negations(task.goal or "").lower()
        if not is_email_read_or_search_goal(task.goal):
            return None

        extracted_items = task.extracted_data or []
        if not extracted_items and hasattr(task, "context"):
            extracted_items = getattr(task.context, "extracted_data", []) or getattr(task.context, "extracted_snippets", [])

        final_output = (
            (task.plan_metadata or {}).get("final_output")
            if isinstance(getattr(task, "plan_metadata", None), dict)
            else None
        )

        # Single-email open & summarize tasks must verify that the full email body was
        # actually extracted and summarized (never just an inbox snippet or navigation).
        if is_email_open_and_summarize_goal(task.goal):
            opened_rec = _extract_opened_email_record(extracted_items)
            if not opened_rec:
                step_extracts = [
                    s.extracted_data for s in (getattr(task, "steps", None) or [])
                    if s.action == ActionType.EXTRACT and s.extracted_data
                ]
                opened_rec = _extract_opened_email_record(step_extracts)
            body_chars = (
                int(final_output.get("body_char_count") or 0)
                if isinstance(final_output, dict) and final_output.get("body_char_count") is not None
                else len(str((opened_rec or {}).get("body") or "").strip())
            )
            if body_chars <= 0:
                return (
                    False,
                    f"Task outcome not verified: Email body was not extracted from the opened email for '{task.goal}'.",
                )
            summary_bullets = (
                final_output.get("bullet_points")
                if isinstance(final_output, dict) and isinstance(final_output.get("bullet_points"), list)
                else []
            )
            summary_text = (
                str(final_output.get("summary") or "").strip()
                if isinstance(final_output, dict)
                else ""
            )
            if not summary_bullets and not summary_text:
                return (
                    False,
                    f"Task outcome not verified: Email body was read, but no grounded summary output was produced for '{task.goal}'.",
                )
            sender_val = (
                (final_output.get("sender_name") if isinstance(final_output, dict) else None)
                or (opened_rec or {}).get("sender_name")
                or (opened_rec or {}).get("sender")
                or (opened_rec or {}).get("sender_email")
                or ""
            )
            if sender_val and is_missing_email_field(sender_val, field="sender"):
                return (
                    False,
                    "Task outcome not verified: Opened email summary contains placeholder sender data.",
                )
            return True, f"Outcome verified: Opened email read ({body_chars} chars) and summarized into {len(summary_bullets) or 1} point(s)."
        flat_rows = [
            it for it in (extracted_items if isinstance(extracted_items, list) else [])
            if isinstance(it, dict)
            and any(k in it for k in ("sender_name", "sender", "subject", "date_time"))
        ]
        raw_email_lists = [
            it["emails"] for it in (extracted_items if isinstance(extracted_items, list) else [])
            if isinstance(it, dict) and isinstance(it.get("emails"), list)
        ]

        candidate_rows: List[Dict[str, Any]] = []
        if isinstance(final_output, dict) and isinstance(final_output.get("rows"), list):
            candidate_rows = [r for r in final_output["rows"] if isinstance(r, dict)]
        elif flat_rows:
            candidate_rows = flat_rows
        elif raw_email_lists:
            candidate_rows = [r for lst in raw_email_lists for r in lst if isinstance(r, dict)]

        if not candidate_rows:
            page_lower = str(page_text or "").lower()
            empty_phrases = (
                "your inbox is empty",
                "your primary tab is empty",
                "no conversations in",
                "no conversations matched",
                "no new emails",
                "no emails found",
                "no matching emails",
                "no messages matched",
                "didn't match any messages",
                "no results found",
                "nothing in inbox",
                "nothing in primary",
                "0 messages",
                "0 emails",
                "inbox is empty",
                "no mail",
            )
            has_extract_evidence = any(
                s.action == ActionType.EXTRACT for s in (getattr(task, "steps", None) or [])
            ) or bool(extracted_items)
            if has_extract_evidence and any(phrase in page_lower for phrase in empty_phrases):
                return (
                    True,
                    f"Outcome verified: Inbox at {curr_url} appears empty (0 emails present).",
                )
            return (
                False,
                f"Extraction failed: No email records were produced for '{task.goal}'.",
            )

        requested_fields = set(extract_requested_email_fields(task.goal))
        wants_sender = "sender_name" in requested_fields
        wants_sender_email = "sender_email" in requested_fields
        wants_subject = "subject" in requested_fields
        wants_date = "date_time" in requested_fields
        wants_snippet = "snippet" in requested_fields

        missing_sender_count = 0
        missing_sender_email_count = 0
        missing_subject_count = 0
        missing_date_count = 0
        missing_snippet_count = 0
        valid_rows: List[Dict[str, Any]] = []

        for row in candidate_rows:
            sender_val = row.get("sender_name") or row.get("sender") or row.get("from") or row.get("sender_email") or ""
            sender_email_val = row.get("sender_email") or ""
            subject_val = row.get("subject") or ""
            date_val = row.get("date_time") or row.get("date") or row.get("timestamp") or row.get("time") or ""
            snippet_val = row.get("snippet") or ""

            s_missing = wants_sender and is_missing_email_field(sender_val, field="sender")
            se_missing = wants_sender_email and is_missing_email_field(sender_email_val, field="sender_email")
            subj_missing = wants_subject and is_missing_email_field(subject_val, field="subject")
            d_missing = wants_date and is_missing_email_field(date_val, field="date_time")
            snip_missing = wants_snippet and not str(snippet_val).strip()

            if s_missing:
                missing_sender_count += 1
            if se_missing:
                missing_sender_email_count += 1
            if subj_missing:
                missing_subject_count += 1
            if d_missing:
                missing_date_count += 1
            if snip_missing:
                missing_snippet_count += 1
            if not (s_missing or se_missing or subj_missing or d_missing or snip_missing):
                valid_rows.append(row)

        if (
            missing_sender_count > 0
            or missing_sender_email_count > 0
            or missing_subject_count > 0
            or missing_date_count > 0
            or missing_snippet_count > 0
            or not valid_rows
        ):
            missing_parts = []
            if missing_sender_count > 0:
                missing_parts.append(f"sender name missing/placeholder for {missing_sender_count}/{len(candidate_rows)}")
            if missing_sender_email_count > 0:
                missing_parts.append(f"sender email missing for {missing_sender_email_count}/{len(candidate_rows)}")
            if missing_subject_count > 0:
                missing_parts.append(f"subject missing/placeholder for {missing_subject_count}/{len(candidate_rows)}")
            if missing_date_count > 0:
                missing_parts.append(f"date/time missing for {missing_date_count}/{len(candidate_rows)}")
            if missing_snippet_count > 0:
                missing_parts.append(f"snippet missing for {missing_snippet_count}/{len(candidate_rows)}")
            detail = "; ".join(missing_parts) or "required email fields missing"
            return (
                False,
                f"Task outcome not verified: Email extraction returned incomplete data ({detail}).",
            )

        requested_count = extract_requested_email_limit(task.goal)
        wants_table = (
            any(w in goal_lower for w in ("table", "structured", "for each result", "formatted"))
            or (
                bool(re.search(r"\b(?:search|find|filter|matching)\b", affirmative_lower))
                and bool(re.search(r"\b(?:return|list|show|report)\b", affirmative_lower))
            )
        )
        if wants_table:
            has_table_output = (
                (
                    isinstance(final_output, dict)
                    and bool(final_output.get("markdown_table"))
                    and isinstance(final_output.get("rows"), list)
                    and len(final_output["rows"]) > 0
                )
                or (
                    bool(flat_rows)
                    and len(flat_rows) == len(extracted_items)
                    and (not requested_count or len(flat_rows) <= requested_count)
                )
            )
            if not has_table_output:
                return (
                    False,
                    f"Task outcome not verified: Email records were extracted, but the requested formatted table output was not produced for '{task.goal}'.",
                )

        if requested_count:
            total_available = (
                int(final_output.get("total_extracted"))
                if isinstance(final_output, dict) and final_output.get("total_extracted") is not None
                else len(valid_rows)
            )
            if total_available >= requested_count and wants_table and len(valid_rows) != requested_count:
                return (
                    False,
                    f"Task outcome not verified: Expected {requested_count} formatted email rows in the final table, got {len(valid_rows)}.",
                )
            if total_available >= requested_count and len(valid_rows) < requested_count:
                return (
                    False,
                    f"Extraction incomplete: Expected {requested_count} email records, found only {len(valid_rows)}.",
                )

        return True, f"Outcome verified: Successfully extracted and formatted {len(valid_rows)} emails from {curr_url}."

    async def _verify_goal_completion(
        self,
        controller,
        task: TaskResponse,
        planner: AIAgentPlanner,
        trajectory_history: List[Dict[str, Any]],
    ) -> tuple[bool, str]:
        """
        General-purpose outcome verification before accepting FINISH.
        Combines model-based verification when available with deterministic
        evidence-based verification as a reliable fallback when the model
        is unavailable, times out, or fails.
        """
        try:
            page_info = await controller.parse_interactive_elements()
        except Exception as exc:
            logger.warning("Could not inspect final page for outcome verification: %s", exc)
            page_info = {
                "url": getattr(controller, "current_url", "") or "",
                "title": "",
                "page_text": "",
                "headings": [],
                "elements": [],
            }

        # Keep the verifier input bounded; page text and elements can be very large.
        elements = []
        for item in (page_info.get("elements") or [])[:100]:
            if isinstance(item, dict):
                elements.append({
                    key: item.get(key)
                    for key in ("tag", "text", "aria_label", "role", "type", "value", "href", "disabled")
                    if item.get(key) is not None
                })

        extracted_summary = self._build_verification_extracted_summary(task)
        final_output = (
            (task.plan_metadata or {}).get("final_output")
            if isinstance(getattr(task, "plan_metadata", None), dict)
            else None
        )

        evidence = {
            "goal": task.goal,
            "final_page": {
                "url": page_info.get("url") or getattr(controller, "current_url", ""),
                "title": page_info.get("title", ""),
                "visible_text": str(page_info.get("page_text", ""))[:7000],
                "headings": (page_info.get("headings") or [])[:40],
                "interactive_elements": elements,
            },
            "extracted_data": extracted_summary,
            "final_output": final_output,
            "recent_actions": trajectory_history[-12:],
        }

        email_validation = self._validate_email_read_output(
            task,
            curr_url=str(evidence["final_page"]["url"] or ""),
            page_text=str(page_info.get("page_text") or ""),
        )
        if email_validation is not None and not email_validation[0]:
            return email_validation

        model_unavailable_reason = None

        # ------------------------------------------------------------------
        # Primary: Model-based verification (if available and responsive)
        # ------------------------------------------------------------------
        if getattr(planner, "client", None):
            prompt = f"""
You are a strict, independent browser-task outcome verifier. Decide whether the user's original goal was actually achieved, not whether the agent merely attempted its actions.

Return ONLY valid JSON:
{{
  "completed": true or false,
  "confidence": "high" or "medium" or "low",
  "evidence": "short quote or concrete observed state supporting the decision",
  "reason": "brief explanation"
}}

Rules:
- Use only the supplied final browser state, extracted data, and action history as evidence.
- A click, typing, navigation, form fill, agent claim, or planned FINISH step is NOT by itself proof of success.
- Require observable evidence of the requested end state (for example: a success/confirmation message, the requested item appearing in the destination, a changed state, or results matching the goal).
- If the evidence is missing, ambiguous, contradictory, or the page still shows an unfinished form/draft/dialog, set completed=false.
- Do not infer success from the absence of an error.
- For multi-part goals, every important requested outcome must have evidence.
- Be conservative: only completed=true with high confidence and clear evidence.

Task evidence:
{json.dumps(evidence, ensure_ascii=False, default=str)}
"""
            try:
                # Bounded timeout of 12.0s to avoid hanging if model provider is slow
                raw = await asyncio.wait_for(
                    asyncio.to_thread(planner._call_llm, prompt, "application/json"),
                    timeout=12.0,
                )
                if raw.startswith("```"):
                    raw = "\n".join(line for line in raw.splitlines() if not line.strip().startswith("```"))
                verdict = json.loads(raw)
                if isinstance(verdict, dict):
                    completed = verdict.get("completed") is True and str(verdict.get("confidence", "")).lower() == "high"
                    evidence_text = str(verdict.get("evidence") or "").strip()
                    reason = str(verdict.get("reason") or "The requested outcome was not clearly verified.").strip()
                    if completed and evidence_text:
                        return True, f"Outcome verified: {evidence_text[:300]}"
                    elif verdict.get("completed") is False:
                        message = f"Task outcome not verified: {reason}"
                        if evidence_text:
                            message += f" Evidence: {evidence_text[:300]}"
                        return False, message
            except asyncio.TimeoutError:
                logger.warning("Verification model timed out after 12s, engaging deterministic fallback.")
                model_unavailable_reason = "The verification model timed out"
            except Exception as exc:
                logger.warning(
                    "Final task verification model failed (%s): %s, engaging deterministic fallback.",
                    type(exc).__name__,
                    exc,
                )
                model_unavailable_reason = f"The verification model is unavailable ({type(exc).__name__})"
        else:
            model_unavailable_reason = "The verification model is unavailable"

        # ------------------------------------------------------------------
        # Fallback: Deterministic Evidence-Based Verification
        # ------------------------------------------------------------------
        return self._verify_outcome_deterministic(
            task=task,
            controller=controller,
            page_info=page_info,
            trajectory_history=trajectory_history,
            model_reason=model_unavailable_reason,
        )

    @staticmethod
    def _extract_affirmative_interactive_words(goal: str, target_url: str = "") -> Set[str]:
        """
        Extract affirmative (non-negated) action/interactive words from a user goal.

        Negated instructions (such as "do not click anything", "don't click", "without clicking")
        are masked out so they are not treated as requested user interactions when verifying
        pure navigation goals.
        """
        if not goal:
            return set()

        text = goal

        # 1. Mask URLs in the text so path segments (e.g. /search, /click, /file) are not treated as actions
        text = re.sub(r"https?://\S+", " ", text, flags=re.IGNORECASE)
        if target_url:
            cleaned_target = re.escape(target_url.strip())
            text = re.sub(cleaned_target, " ", text, flags=re.IGNORECASE)

        # 2. Mask common non-interactive idioms like "make sure", "make certain"
        text = re.sub(r"\bmake\s+(?:sure|certain)\b", " ensure ", text, flags=re.IGNORECASE)

        # 3. Identify and mask negated clauses/spans.
        # Negation cues: do not, don't, dont, does not, doesn't, did not, didn't, never,
        # without, not to, no, avoid, refrain from, should not, shouldn't, must not, mustn't,
        # cannot, can't
        # A negation span continues until a clause boundary (punctuation) or a contrastive/sequential conjunction.
        negation_pattern = re.compile(
            r"\b(?:"
            r"do\s+not|don['’]?t|does\s+not|doesn['’]?t|did\s+not|didn['’]?t|"
            r"never|without|not\s+to|avoid|refrain\s+from|"
            r"should\s+not|shouldn['’]?t|must\s+not|mustn['’]?t|cannot|can['’]?t|"
            r"no(?:\s+(?:further|more|other))?"
            r")\b"
            r".*?"
            r"(?=[.;!?\n]|\b(?:but|however|yet|except|instead|then|and\s+then|after\s+that)\b|$)",
            flags=re.IGNORECASE,
        )
        text_without_negations = negation_pattern.sub(" ", text)

        # 4. Tokenize remaining text and compare with interactive vocabulary
        words = set(re.findall(r"\w+", text_without_negations.lower()))

        base_interactive_words = {
            "fill", "submit", "register", "buy", "pay", "order", "purchase",
            "upload", "attach", "create", "make", "mkdir", "rename", "delete",
            "remove", "trash", "move", "copy", "share", "edit", "update",
            "modify", "change", "organize", "download", "search", "find",
            "extract", "scrape", "summarize", "compose", "draft", "send",
            "reply", "forward", "click", "select", "book", "apply",
            "star", "archive", "restore", "export", "import", "post", "publish",
            "folder", "file", "press", "type", "enter", "input", "write",
            "choose", "pick", "login", "signin", "signup", "checkout",
            "comment", "like", "follow", "subscribe",
        }

        # Include common inflections (-ing, -ed, -s, -es)
        all_interactive = set(base_interactive_words)
        for w in base_interactive_words:
            all_interactive.add(w + "s")
            all_interactive.add(w + "es")
            all_interactive.add(w + "ed")
            all_interactive.add(w + "ing")
            if w.endswith("e"):
                all_interactive.add(w[:-1] + "ing")
                all_interactive.add(w + "d")

        return words & all_interactive

    def _verify_outcome_deterministic(
        self,
        task: TaskResponse,
        controller: Any,
        page_info: Dict[str, Any],
        trajectory_history: List[Dict[str, Any]],
        model_reason: Optional[str] = None,
    ) -> tuple[bool, str]:
        """
        Deterministic, task-appropriate outcome verification when the verification
        model is unavailable, times out, or fails.
        """
        goal = (task.goal or "").strip()
        goal_lower = goal.lower()
        curr_url = str(page_info.get("url") or getattr(controller, "current_url", "") or "").strip()
        page_title = str(page_info.get("title") or "").strip()
        visible_text = str(page_info.get("page_text") or "").strip()
        visible_text_lower = visible_text.lower()
        headings = [str(h).strip() for h in (page_info.get("headings") or []) if h]
        headings_lower = [h.lower() for h in headings]

        # 1. Check for genuine browser execution failure
        if curr_url and ("chrome-error://" in curr_url or "dns_probe_finished" in curr_url.lower() or "err_connection_refused" in curr_url.lower()):
            return False, f"Task execution failed: Browser reached error page ({curr_url})."

        for err_kw in ("404 not found", "500 internal server error", "502 bad gateway", "503 service unavailable"):
            if err_kw in page_title.lower():
                return False, f"Task execution failed: Page returned error status '{page_title}' at {curr_url}."

        non_finish_steps = [s for s in task.steps if s.action != ActionType.FINISH]
        if non_finish_steps and all(bool(s.error) for s in non_finish_steps):
            first_err = non_finish_steps[0].error or non_finish_steps[0].description
            return False, f"Task execution failed: All browser actions encountered errors ({first_err})."

        # 2. Check Multi-Website Research
        if task.task_id.startswith("research_") or (("research" in goal_lower) and ("sources" in goal_lower or "compare" in goal_lower)):
            try:
                from services.research_service import research_service
                comp = research_service.get_results(task.task_id)
                if comp and len(comp.records) > 0:
                    n_recs = len(comp.records)
                    n_srcs = comp.summary.get("successful_sources", len(comp.sources))
                    return True, f"Outcome verified: Multi-website research completed with {n_recs} records extracted across {n_srcs} source(s)."
                elif comp and comp.summary.get("successful_sources", 0) == 0 and comp.summary.get("partial_sources", 0) == 0 and len(comp.sources) > 0:
                    return False, "Multi-website research failed: All target sources failed to load or extract."
            except Exception:
                pass
            if isinstance(task.extracted_data, list) and len(task.extracted_data) > 0:
                return True, f"Outcome verified: Multi-website research completed with {len(task.extracted_data)} extracted record(s)."

        # 3. Check Data Extraction / Summary Tasks
        is_report_goal = any(kw in goal_lower for kw in ("report", "pdf", "generate pdf", "excel", "xlsx", "csv"))
        pdf_bytes = self._report_store.get(task.task_id) or task_archive.get_report(task.task_id)
        has_report_artifact = bool(pdf_bytes and len(pdf_bytes) > 20)
        has_report_link = bool(task.reports and any(k in task.reports for k in ("pdf", "xlsx", "csv")))

        is_email_read_goal = is_email_read_or_search_goal(task.goal)
        is_extraction_goal = (
            task.task_id.startswith("research_")
            or is_email_read_goal
            or any(kw in goal_lower for kw in (
                "extract", "scrape", "collect", "gather", "summarize", "summary",
                "find headlines", "get prices", "list of", "read article", "headlines", "quotes"
            ))
        )
        has_extract_step = any(s.action == ActionType.EXTRACT for s in task.steps)

        extracted_items = task.extracted_data or []
        if not extracted_items and hasattr(task, "context"):
            extracted_items = getattr(task.context, "extracted_data", []) or getattr(task.context, "extracted_snippets", [])

        substantive_data = False
        detail_parts = []
        if extracted_items:
            total_h = 0
            total_p = 0
            rec_count = 0
            text_len = 0
            for it in (extracted_items if isinstance(extracted_items, list) else [extracted_items]):
                if isinstance(it, dict):
                    rec_count += 1
                    h = it.get("headings", [])
                    p = it.get("paragraphs", [])
                    emails_data = it.get("emails", [])
                    if isinstance(h, list):
                        total_h += len(h)
                    if isinstance(p, list):
                        total_p += len(p)
                    if isinstance(emails_data, list) and len(emails_data) > 0:
                        rec_count += len(emails_data)
                        detail_parts.append(f"{len(emails_data)} emails")
                        substantive_data = True
                    txt = str(it.get("text") or it.get("content") or it.get("summary") or "")
                    text_len += len(txt)
                    non_meta = [k for k in it if k not in ("headings", "paragraphs", "title", "url", "status") and it[k]]
                    if non_meta:
                        substantive_data = True
                elif isinstance(it, list):
                    rec_count += len(it)
                    if len(it) > 0:
                        substantive_data = True
                elif isinstance(it, str) and len(it.strip()) > 20:
                    text_len += len(it.strip())
                    substantive_data = True

            if total_h > 0 or total_p > 0 or text_len > 40 or substantive_data or rec_count > 0:
                substantive_data = True
                if total_h > 0:
                    detail_parts.append(f"{total_h} headings")
                if total_p > 0:
                    detail_parts.append(f"{total_p} paragraphs")
                if rec_count > 1:
                    detail_parts.append(f"{rec_count} records")
                if text_len > 0:
                    detail_parts.append(f"{text_len} chars text")

        if is_email_read_goal:
            email_validation = self._validate_email_read_output(
                task, curr_url=curr_url, page_text=visible_text
            )
            if email_validation is not None:
                return email_validation

        if is_extraction_goal or has_extract_step:
            if substantive_data:
                summary_str = ", ".join(detail_parts) if detail_parts else "data records"
                return True, f"Outcome verified: Successfully extracted {summary_str} from {curr_url}."
            elif is_extraction_goal and not (is_report_goal and (has_report_artifact or has_report_link)):
                return False, f"Extraction failed: No content or records were extracted for '{task.goal}'."

        # 4. Check Report Generation Goals
        is_report_goal = any(kw in goal_lower for kw in ("report", "pdf", "generate pdf", "excel", "xlsx", "csv"))
        pdf_bytes = self._report_store.get(task.task_id) or task_archive.get_report(task.task_id)
        has_report_artifact = bool(pdf_bytes and len(pdf_bytes) > 20)
        has_report_link = bool(task.reports and any(k in task.reports for k in ("pdf", "xlsx", "csv")))

        if is_report_goal:
            if has_report_artifact or has_report_link:
                sz = f"{len(pdf_bytes)} bytes" if pdf_bytes else "download link ready"
                return True, f"Outcome verified: Generated valid report artifact ({sz})."
            elif len(goal_lower.split()) <= 6:
                return False, f"Report generation failed: No report artifact was generated for '{task.goal}'."

        # 5. Check Navigation Goals
        target_url = extract_target_url(task.goal)
        if target_url:
            is_domain_match = domains_match(target_url, curr_url)
            has_content = bool(page_title or headings or len(visible_text) > 50)

            parsed_target = urlparse(target_url if "://" in target_url else "https://" + target_url)
            target_path = parsed_target.path.rstrip("/")
            curr_path = urlparse(curr_url).path.rstrip("/")
            path_matches = (not target_path or target_path in curr_path or target_path == "/")

            if is_domain_match and path_matches and has_content and not ("chrome-error://" in curr_url or curr_url == "about:blank"):
                affirmative_interactive = self._extract_affirmative_interactive_words(task.goal, target_url)
                if not affirmative_interactive:
                    return True, f"Outcome verified: Successfully navigated to {curr_url} (matching {target_url}) with page title '{page_title}'."
            elif not is_domain_match and curr_url and curr_url not in ("about:blank", ""):
                return False, f"Navigation failed: Browser is at {curr_url}, which does not match requested target {target_url}."

        # 6. Check Form Filling and Submission Goals
        is_form_goal = any(kw in goal_lower for kw in ("fill", "submit", "apply", "register", "sign up", "book", "send"))
        if is_form_goal:
            CONFIRMATION_PATTERNS = [
                "thank you", "successfully submitted", "form submitted", "submission received",
                "response has been recorded", "order confirmed", "confirmation number",
                "message sent", "registration successful", "application submitted",
                "your request has been sent", "we have received your"
            ]
            ERROR_PATTERNS = [
                "this field is required", "please enter a valid", "fix the following errors",
                "submission failed", "invalid email address", "must be filled out"
            ]

            confirmed_msg = next((p for p in CONFIRMATION_PATTERNS if p in visible_text_lower or any(p in h for h in headings_lower)), None)
            error_msg = next((p for p in ERROR_PATTERNS if p in visible_text_lower or any(p in h for h in headings_lower)), None)

            if confirmed_msg:
                return True, f"Outcome verified: Observable confirmation message found on page ('{confirmed_msg}')."
            elif error_msg:
                return False, f"Form submission failed: Validation error detected on page ('{error_msg}')."

            filled_fields = getattr(task.context, "filled_fields", {}) if hasattr(task, "context") else {}
            has_submit_click = any(s.action == ActionType.CLICK for s in task.steps)
            if filled_fields and has_submit_click:
                return False, f"Outcome unverified: {model_reason or 'The verification model is unavailable'}. Form was filled and submitted, but no explicit confirmation message was observable on {curr_url}."

        # 7. Check Folder Creation Goals
        is_folder_creation_goal = any(kw in goal_lower for kw in ("create folder", "create a folder", "new folder", "make folder", "make a folder", "mkdir"))
        if is_folder_creation_goal:
            _NAME_CHARS = r'[A-Za-z0-9_\-\.\(\) ]+?'
            _STOP = r'(?:\s*$|\s+(?:in|on|at|inside|to|and|then|for|from|under|within)\b)'
            target_folder = None
            _dq = re.search(r'"([^"]+)"', goal)
            _sq = re.search(r"'([^']+)'", goal)
            if _dq:
                target_folder = _dq.group(1).strip()
            elif _sq:
                target_folder = _sq.group(1).strip()
            else:
                _kw_patterns = [
                    r'\bname\s+(?:it\s+(?:as\s+)?|the\s+folder\s+)' + f'({_NAME_CHARS})' + _STOP,
                    r'\bnamed?\s+' + f'({_NAME_CHARS})' + _STOP,
                    r'\bcall(?:ed|ing|s)?\s+(?:it\s+)?' + f'({_NAME_CHARS})' + _STOP,
                    r'\btitl(?:ed?|ing)\s+(?:it\s+)?' + f'({_NAME_CHARS})' + _STOP,
                    r'\blabell?ed?\s+(?:it\s+)?' + f'({_NAME_CHARS})' + _STOP,
                    r'\bwith\s+(?:the\s+)?name\s+' + f'({_NAME_CHARS})' + _STOP,
                    r'\bas\s+' + f'({_NAME_CHARS})' + _STOP,
                    r'\b(?:create|make|mkdir)\s+(?:a\s+|new\s+)?folder\s+([A-Za-z0-9_\-\.]+)',
                    r'\bfolder\s+([A-Za-z0-9_\-\.]+)' + _STOP,
                ]
                for _pat in _kw_patterns:
                    _m = re.search(_pat, goal, re.IGNORECASE)
                    if _m:
                        cand = _m.group(1).strip()
                        if cand.lower() not in ('a', 'an', 'the', 'new', 'in', 'on', 'my', 'this', 'that'):
                            target_folder = cand
                            break

            if target_folder:
                elements_text = " ".join(
                    str(el.get("text") or el.get("aria_label") or "")
                    for el in (page_info.get("elements") or [])
                    if isinstance(el, dict)
                )
                if (target_folder.lower() in visible_text_lower 
                    or any(target_folder.lower() in h for h in headings_lower)
                    or target_folder.lower() in elements_text.lower()):
                    return True, f"Outcome verified: Folder '{target_folder}' is present on the page."

        # 8. Check File Upload Goals
        is_upload_goal = any(kw in goal_lower for kw in ("upload", "attach file", "upload file", "add file", "upload a file", "upload any"))
        if is_upload_goal:
            upload_done_pattern = any(p in visible_text_lower for p in (
                "upload complete", "uploads complete", "uploaded successfully",
                "file uploaded", "1 upload complete", "upload finished"
            ))
            uploaded_file_name = None
            for s in task.steps:
                if getattr(s, "file_name", None):
                    uploaded_file_name = s.file_name
                    break

            elements_text = " ".join(
                str(el.get("text") or el.get("aria_label") or el.get("title") or "")
                for el in (page_info.get("elements") or [])
                if isinstance(el, dict)
            ).lower()

            target_base = ""
            if uploaded_file_name:
                target_base = uploaded_file_name.rsplit(".", 1)[0].lower() if "." in uploaded_file_name else uploaded_file_name.lower()

            file_visible = False
            if target_base and len(target_base) >= 3:
                prefix = target_base[:10] if len(target_base) >= 10 else target_base
                file_visible = (
                    target_base in visible_text_lower
                    or prefix in visible_text_lower
                    or target_base in elements_text
                    or prefix in elements_text
                )

            if "pdf" in goal_lower and (".pdf" in visible_text_lower or ".pdf" in elements_text or "pdf" in elements_text):
                has_pdf_evidence = True
            else:
                has_pdf_evidence = False

            if upload_done_pattern or file_visible or (has_pdf_evidence and any(s.action in (ActionType.UPLOAD, ActionType.CLICK) for s in task.steps)):
                evidence_desc = f"File '{uploaded_file_name}'" if file_visible else ("Upload completion message" if upload_done_pattern else "Uploaded document")
                return True, f"Outcome verified: {evidence_desc} confirmed on the page."

        # 9. Unverified Outcome / Insufficient Evidence Fallback
        reason_prefix = model_reason or "The verification model is unavailable"
        return False, f"Outcome unverified: {reason_prefix}, and available deterministic evidence is insufficient to confirm whether '{task.goal}' was achieved. Final page state: URL '{curr_url}', title '{page_title}'."

    # ------------------------------------------------------------------
    # Action dispatcher
    # ------------------------------------------------------------------

    async def _execute_action(
        self,
        action,
        controller,
        task: TaskResponse,
        task_id: str,
        planner: AIAgentPlanner,
        trajectory_history: List[Dict[str, Any]],
    ):
        """
        Dispatch a BrowserAction to the appropriate controller / sub-module method.

        Returns:
            (exec_description: str, extracted_item: Any, success: bool)
        """
        if self._is_cancelled(task_id) or getattr(controller, "is_running", True) is False:
            return "Task execution was cancelled by user.", None, False

        # --- Deterministic Action Security Policy Check ---
        from backend.security.action_policy import action_policy, PolicyDecision
        from backend.security.data_tracker import data_tracker
        from backend.models.schemas import ApprovalType, HumanApprovalRequest

        cur_url = getattr(controller, "current_url", "")
        if callable(cur_url):
            try:
                cur_url = cur_url()
            except Exception:
                cur_url = ""
        elif hasattr(controller, "current_page") and getattr(controller, "current_page", None):
            cur_url = getattr(controller.current_page, "url", "")

        decision, policy_reason = action_policy.evaluate_action(
            action=action,
            current_url=str(cur_url or ""),
            task_id=task_id,
            task_goal=getattr(task, "goal", "") or "",
        )
        if decision == PolicyDecision.BLOCK:
            return f"Action blocked: {policy_reason}", {"status": "Blocked", "error": policy_reason}, False
        elif decision == PolicyDecision.REQUIRE_APPROVAL:
            if not getattr(action, "_is_approved", False):
                task.status = TaskStatus.WAITING_APPROVAL
                task.plan_status = "waiting_approval"
                task.error = policy_reason
                fp = compute_action_fingerprint(
                    task_id=task_id,
                    action_type=action.action.value if hasattr(action.action, "value") else str(action.action),
                    target_url=str(cur_url or ""),
                    selector=action.selector,
                    text=action.text,
                    value=action.value,
                )
                task.approval_request = HumanApprovalRequest(
                    task_id=task_id,
                    type=ApprovalType.CUSTOM,
                    prompt_message=policy_reason,
                    screenshot_url=None,
                    expires_at=time.time() + 300.0,
                    action_fingerprint=fp,
                )
                event = asyncio.Event()
                self.approval_events[task_id] = event
                task.updated_at = time.time()
                await self.broadcast_task_update(task_id)
                if not self._is_cancelled(task_id):
                    await event.wait()
                if self._is_cancelled(task_id) or (task.approval_request and task.approval_request.status != "approved"):
                    return "Action cancelled by user during approval.", None, False

                # Cryptographic verification of approval fingerprint
                if task.approval_request and task.approval_request.action_fingerprint:
                    import hmac
                    current_fp = compute_action_fingerprint(
                        task_id=task_id,
                        action_type=action.action.value if hasattr(action.action, "value") else str(action.action),
                        target_url=str(cur_url or ""),
                        selector=action.selector,
                        text=action.text,
                        value=action.value,
                    )
                    if not hmac.compare_digest(task.approval_request.action_fingerprint, current_fp):
                        from backend.security.audit import audit_logger
                        audit_logger.record_event(
                            event_type="approval_fingerprint_mismatch",
                            task_id=task_id,
                            details={"action": str(action.action)},
                        )
                        return "Action rejected: Security approval fingerprint mismatch.", {"status": "Blocked", "error": "Approval signature mismatch"}, False

                action._is_approved = True

        if isinstance(controller, ExtensionBrowserAdapter) or (hasattr(controller, "execute_action") and not getattr(controller, "current_page", None)):
            form_fields = getattr(task, "_current_form_fields", None)
            try:
                # Substitute vault placeholders only at actual browser execution time
                from backend.security import get_task_vault
                vault = get_task_vault(task_id, calling_task_id=task_id)
                exec_action = action.model_copy()
                if exec_action.text:
                    exec_action.text = vault.substitute_placeholders(exec_action.text, calling_task_id=task_id)
                if exec_action.value:
                    exec_action.value = vault.substitute_placeholders(exec_action.value, calling_task_id=task_id)
                desc, extracted_item = await controller.execute_action(exec_action, form_fields)
                success = True
            except Exception as exc:
                desc = f"Action {action.action.value.upper()} failed: {exc}"
                extracted_item = None
                success = False

            if success:
                if action.action == ActionType.EXTRACT and extracted_item:
                    from backend.security import check_extraction_safety_threshold
                    is_explicit_contact = any(k in (task.goal or "").lower() for k in ["contact", "email", "phone", "address", "directory", "lead", "who to call"])
                    try:
                        allowed, reason, safe_extracted = check_extraction_safety_threshold(
                            extracted_item,
                            task_id=task_id,
                            is_explicit_contact_request=is_explicit_contact,
                            user_intent=task.goal,
                        )
                    except Exception as exc:
                        allowed = False
                        reason = f"Extraction safety threshold check failed: {type(exc).__name__}"
                        safe_extracted = None
                    if not allowed:
                        from backend.security import get_security_user_message, SecurityEventType
                        user_error = get_security_user_message(SecurityEventType.EXTRACTION_REFUSED)
                        return f"Extraction refused: {user_error}", {"status": "Refused", "error": user_error}, False
                    extracted_item = safe_extracted
                    task.extracted_data.append(extracted_item)
                    try:
                        data_tracker.track_extraction(
                            task_id=task_id,
                            origin_url=str(cur_url or ""),
                            data=extracted_item,
                            is_explicit_contact=is_explicit_contact,
                        )
                    except Exception:
                        pass
                elif action.action == ActionType.FINISH:
                    task_intent_finish = planner._analyze_task_intent(task.goal)
                    finalized_email_table = False
                    if task_intent_finish.get("category_key") == "email_read" or is_email_read_or_search_goal(task.goal):
                        source_extracts = list(task.extracted_data or [])
                        if not source_extracts:
                            source_extracts = [
                                s.extracted_data for s in task.steps
                                if s.action == ActionType.EXTRACT and s.extracted_data
                            ]
                        if is_email_open_and_summarize_goal(task.goal):
                            opened_rec = _extract_opened_email_record(source_extracts)
                            if not opened_rec:
                                step_extracts = [
                                    s.extracted_data for s in task.steps
                                    if s.action == ActionType.EXTRACT and s.extracted_data
                                ]
                                opened_rec = _extract_opened_email_record(step_extracts)
                            if opened_rec:
                                summary_out = planner.summarize_opened_email(
                                    task.goal, opened_rec, action.extracted_data
                                )
                                summary_row = {
                                    "sender_name": summary_out["sender_name"],
                                    "sender_email": summary_out["sender_email"],
                                    "subject": summary_out["subject"],
                                    "date_time": summary_out["date_time"],
                                    "bullet_points": summary_out["bullet_points"],
                                    "summary": summary_out["summary"],
                                    "important_details": summary_out["important_details"],
                                }
                                task.extracted_data = [summary_row]
                                task.plan_metadata = task.plan_metadata if isinstance(task.plan_metadata, dict) else {}
                                task.plan_metadata["final_output"] = summary_out
                                action.extracted_data = {
                                    "status": "Success",
                                    **summary_row,
                                }
                                finalized_email_table = True
                        else:
                            formatted_email_output = format_email_table_output(task.goal, source_extracts)
                            if formatted_email_output and formatted_email_output.get("rows"):
                                formatted_rows = formatted_email_output["rows"]
                                task.extracted_data = list(formatted_rows)
                                task.plan_metadata = task.plan_metadata if isinstance(task.plan_metadata, dict) else {}
                                task.plan_metadata["final_output"] = {
                                    "format": "table",
                                    "columns": formatted_email_output["columns"],
                                    "row_count": len(formatted_rows),
                                    "total_extracted": formatted_email_output["total_extracted"],
                                    "rows": formatted_rows,
                                    "markdown_table": formatted_email_output["markdown_table"],
                                }
                                action.extracted_data = {
                                    "status": "Success",
                                    "row_count": len(formatted_rows),
                                    "columns": formatted_email_output["columns"],
                                    "emails": formatted_rows,
                                    "markdown_table": formatted_email_output["markdown_table"],
                                }
                                finalized_email_table = True

                    verified, verification_message = await self._verify_goal_completion(controller, task, planner, trajectory_history)
                    if not verified:
                        task.status = TaskStatus.FAILED
                        task.plan_status = "failed"
                        task.error = verification_message
                        return verification_message, {"status": "Failed", "error": verification_message}, False

                    # Independent Verification Agent: re-inspect the same live
                    # task tab and judge the final goal separately. It cannot
                    # click or mutate anything. If unavailable, retain the
                    # existing primary verifier result; if it explicitly
                    # contradicts completion, fail closed.
                    try:
                        verification_input: Dict[str, Any] = {
                            "goal": task.goal,
                            "use_parent_tab": True,
                            "extracted_summary": self._build_verification_extracted_summary(task),
                        }
                        final_out = (
                            (task.plan_metadata or {}).get("final_output")
                            if isinstance(getattr(task, "plan_metadata", None), dict)
                            else None
                        )
                        if final_out is not None:
                            verification_input["final_output"] = final_out
                        verification_spec = SubagentSpec(
                            role="verification",
                            goal=f"Independently verify completion of: {task.goal}",
                            input=verification_input,
                            timeout_seconds=45,
                        )
                        verification_batch = await self.run_subagent_batch(
                            task_id,
                            [verification_spec],
                            shared_memory={"planner": planner, "controller": controller},
                        )
                        verification_result = (
                            verification_batch.results[0]
                            if verification_batch.results else None
                        )
                        verification_output = (
                            verification_result.output
                            if verification_result
                            and verification_result.status.value == "completed"
                            and isinstance(verification_result.output, dict)
                            else None
                        )
                        task.plan_metadata = task.plan_metadata if isinstance(task.plan_metadata, dict) else {}
                        task.plan_metadata["independent_verification"] = {
                            "status": verification_result.status.value if verification_result else "unavailable",
                            "verified": verification_output.get("verified") if verification_output else None,
                            "confidence": verification_output.get("confidence") if verification_output else None,
                            "reason": verification_output.get("reason") if verification_output else (
                                verification_result.error if verification_result else "No verification result"
                            ),
                            "evidence": verification_output.get("evidence") if verification_output else None,
                            "checked_at": time.time(),
                        }
                        if (
                            verification_output is not None
                            and verification_output.get("verified") is False
                            and float(verification_output.get("confidence") or 0.0) >= 0.80
                        ):
                            message = (
                                "Independent Verification Agent could not confirm the requested outcome: "
                                + str(verification_output.get("reason") or "insufficient evidence")
                            )
                            task.status = TaskStatus.FAILED
                            task.plan_status = "failed"
                            task.error = message
                            return message, {"status": "Failed", "error": message}, False
                    except Exception as verification_error:
                        logger.warning(
                            "Independent verification unavailable for task %s; retaining primary verifier result: %s",
                            task_id, verification_error,
                        )
                    await controller.clear_badges()
                    if action.extracted_data:
                        if not finalized_email_table:
                            task.extracted_data.append(action.extracted_data)
                        extracted_item = action.extracted_data
                    if action.extracted_data and action.extracted_data.get("status") == "Failed":
                        task.status = TaskStatus.FAILED
                        task.plan_status = "failed"
                        task.error = action.extracted_data.get("error") or "Task execution failed."
                        success = False
            return desc, extracted_item, success

        return (
            f"Unsupported Chrome Extension action: {action.action.value}",
            None,
            False,
        )

    # ------------------------------------------------------------------
    # Human approval
    # ------------------------------------------------------------------

    def approve_human_step(
        self,
        task_id: str,
        approved: bool,
        user_input: Optional[str] = None,
    ) -> None:
        """Signal the execution loop to resume (or cancel) after human review (thread-safe and atomic)."""
        with self._sync_approval_lock:
            if task_id in self.tasks:
                task = self.tasks[task_id]
                if task.approval_request:
                    if task.approval_request.is_expired():
                        raise ValueError("Approval request has expired.")
                    if task.approval_request.consumed:
                        raise ValueError("Approval request has already been consumed.")
                    task.approval_request.consumed = True

                    # Count each approval request once. Repeated network/UI submissions
                    # for the same request must not inflate the report metric.
                    if approved and task.approval_request.status == "pending":
                        task.human_approval_count = int(getattr(task, "human_approval_count", 0) or 0) + 1
                    task.approval_request.status = "approved" if approved else "rejected"
                    task.approval_request.user_input = user_input

                if approved:
                    task.status = TaskStatus.RUNNING
                    task.plan_status = "recovering_session"
                    task.error = None
                else:
                    task.status = TaskStatus.CANCELLED
                    task.plan_status = "cancelled"
                    task.error = "Rejected by human operator."
                task.updated_at = time.time()

            if task_id in self.approval_events:
                self.approval_events[task_id].set()

    async def pause_task(self, task_id: str) -> TaskResponse:
        """Pause after the currently executing browser action safely completes."""
        task = self.tasks.get(task_id)
        if not task:
            if task_id in self.task_history:
                raise ValueError("Task is already finished and cannot be paused.")
            raise KeyError(f"Task {task_id} not found")
        if task.status != TaskStatus.RUNNING:
            raise ValueError(f"Only running tasks can be paused (current status: {task.status.value}).")
        gate = self.pause_events.get(task_id)
        if gate is None:
            raise ValueError("Task is not ready to pause.")
        gate.clear()
        task.status = TaskStatus.PAUSED
        task.plan_status = "paused"
        task.error = "Paused by user. The current browser action will finish before execution stops."
        task.updated_at = time.time()
        await self._set_ui_lock(
            self.controllers.get(task_id), False, timeout=0.8, only_if_idle=True, task_id=task_id
        )
        await self.broadcast_task_update(task_id)
        await self._save_cached_task_state(task_id)
        return task

    async def resume_task(self, task_id: str) -> TaskResponse:
        """Resume a cooperatively paused task from its next safe execution boundary."""
        task = self.tasks.get(task_id)
        if not task:
            if task_id in self.task_history:
                raise ValueError("Task is already finished and cannot be resumed.")
            raise KeyError(f"Task {task_id} not found")
        if task.status != TaskStatus.PAUSED:
            raise ValueError(f"Only paused tasks can be resumed (current status: {task.status.value}).")
        gate = self.pause_events.get(task_id)
        if gate is None:
            raise ValueError("Task execution is no longer available to resume.")
        task.status = TaskStatus.RUNNING
        task.plan_status = "executing"
        task.error = None
        task.updated_at = time.time()
        await self._set_ui_lock(
            self.controllers.get(task_id), True, timeout=1.0, only_if_idle=True, task_id=task_id
        )
        gate.set()
        await self.broadcast_task_update(task_id)
        await self._save_cached_task_state(task_id)
        return task

    async def cancel_task(
        self,
        task_id: str,
        reason: str = "Task cancelled by user.",
    ) -> TaskResponse:
        """Cancel a running, pending, or approval-waiting task immediately."""
        task = self.tasks.get(task_id)
        if not task:
            if task_id in self.task_history:
                return self.task_history[task_id]
            raise KeyError(f"Task {task_id} not found")

        terminal = {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED}
        if task.status in terminal:
            return task

        logger.info(f"Explicitly cancelling task {task_id} (current status: {task.status})")
        task.status = TaskStatus.CANCELLED
        task.plan_status = "cancelled"
        task.error = reason
        task.updated_at = time.time()

        # Cancel running children first, then close any form-review tabs they
        # may have retained while finishing their cancellation cleanup.
        async def _cancel_delegated_work() -> None:
            await self.subagent_orchestrator.cancel_parent(task_id)
            await close_parent_form_review_tabs(task_id)

        try:
            asyncio.get_running_loop().create_task(_cancel_delegated_work())
        except RuntimeError:
            pass

        # Signal cancellation event immediately for zero-latency wakeup
        if task_id in self.cancel_events:
            self.cancel_events[task_id].set()

        # If waiting on approval, wake up the event immediately
        if task.approval_request:
            task.approval_request.status = "rejected"
            task.approval_request.user_input = reason
        if task_id in self.approval_events:
            self.approval_events[task_id].set()

        # Mark controller stopped immediately so in-flight checks abort fast
        controller = self.controllers.get(task_id)
        if controller:
            if hasattr(controller, "is_running"):
                controller.is_running = False

        # Cancel the background asyncio task if running
        async_task = self.running_tasks.get(task_id)
        if async_task and not async_task.done():
            async_task.cancel()

        # Unlock UI on controller if locked, close dedicated tab, and stop controller with short timeout
        if controller:
            if hasattr(controller, "unlock_ui"):
                try:
                    await asyncio.wait_for(controller.unlock_ui(), timeout=0.5)
                except Exception:
                    pass
            if hasattr(controller, "close_tab"):
                try:
                    await asyncio.wait_for(controller.close_tab(), timeout=1.0)
                except Exception:
                    pass
            try:
                await asyncio.wait_for(controller.stop(), timeout=1.0)
            except Exception:
                pass

        # Add step record
        if not any("cancelled" in (s.description or "").lower() for s in task.steps):
            task.steps.append(AgentStep(
                step_number=len(task.steps) + 1,
                action=ActionType.FINISH,
                description=f"Task cancelled by user: {reason}",
            ))

        # Broadcast WebSocket update
        await self.broadcast_task_update(task_id)

        # Record in history & invalidate redis cache
        self._record_terminal_task(task)
        try:
            await self._invalidate_cached_task_state(task_id)
        except Exception:
            pass

        return task

    async def delete_task(self, task_id: str) -> Dict[str, Any]:
        """Cancel a task if running and remove it from memory and history."""
        if task_id not in self.tasks and task_id not in self.task_history:
            raise KeyError(f"Task {task_id} not found")

        # Capture the task before cancellation; its finalizer may remove it from the registry.
        background_task = self.running_tasks.get(task_id)
        if task_id in self.tasks:
            task = self.tasks[task_id]
            terminal = {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED}
            if task.status not in terminal:
                await self.cancel_task(task_id, reason="Task cancelled via DELETE request.")
            self.tasks.pop(task_id, None)

        # Await the background finalizer before removing state so it cannot re-add
        # a deleted task to history after this method returns.
        if background_task and background_task is not asyncio.current_task() and not background_task.done():
            await asyncio.gather(background_task, return_exceptions=True)

        try:
            from backend.security import clear_task_vault
            clear_task_vault(task_id)
        except Exception:
            pass
        self.tasks.pop(task_id, None)
        self.task_history.pop(task_id, None)
        self.running_tasks.pop(task_id, None)
        self.approval_events.pop(task_id, None)
        self.cancel_events.pop(task_id, None)
        self.controllers.pop(task_id, None)
        self._report_store.pop(task_id, None)
        try:
            task_archive.delete_task(task_id)
        except Exception:
            logger.exception("Failed to delete archived task %s", task_id)

        return {
            "status": "success",
            "message": f"Task {task_id} deleted successfully.",
            "task_id": task_id,
        }


task_manager = TaskManager()
