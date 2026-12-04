"""Lease-based worker for durable, restartable Agent Runs."""

from __future__ import annotations

import asyncio
import logging
from uuid import uuid4
from typing import Any, Callable, Protocol

from agent_core import AgentRequest, AgentRuntime, AgentToolCall
from agent_core.conversations import DEFAULT_CONVERSATION_TITLE, ConversationRepository
from agent_core.runs import AgentRun, RunLeaseLost, RunRepository
from agent_core.tools import ToolExecutionContext, ToolResult
from agent_protocol import redact_secrets
from .conversation_titles import (
    ConversationTitleGenerator,
    MAX_CONVERSATION_TITLE_LENGTH,
    MAX_CONVERSATION_TITLE_WORDS,
)

logger = logging.getLogger(__name__)


class ToolExecutor(Protocol):
    async def execute(
        self, *, name: str, version: str, arguments: dict[str, Any], context: ToolExecutionContext
    ) -> ToolResult: ...


class AgentRunWorker:
    """Claims persisted runs from PostgreSQL and resumes expired leases."""

    def __init__(
        self,
        *,
        runtime: AgentRuntime,
        conversations: ConversationRepository,
        runs: RunRepository,
        worker_id: str | None = None,
        lease_seconds: int = 60,
        poll_interval: float = 0.5,
        max_concurrency: int = 4,
        tool_executor: ToolExecutor | None = None,
        conversation_title_generator: ConversationTitleGenerator | None = None,
        max_tool_rounds: int = 20,
        tool_scopes_for_user: Callable[[str], frozenset[str]] = lambda _user_id: frozenset(),
    ) -> None:
        if lease_seconds < 3 or poll_interval <= 0 or max_concurrency < 1 or max_tool_rounds < 1:
            raise ValueError("invalid Agent Run worker limits")
        self.runtime = runtime
        self.conversations = conversations
        self.runs = runs
        self.worker_id = worker_id or uuid4().hex
        self.lease_seconds = lease_seconds
        self.poll_interval = poll_interval
        self.max_concurrency = max_concurrency
        self.tool_executor = tool_executor
        self.conversation_title_generator = conversation_title_generator
        self.max_tool_rounds = max_tool_rounds
        self.tool_scopes_for_user = tool_scopes_for_user
        self._active: set[asyncio.Task] = set()
        self._run_tasks: dict[str, asyncio.Task] = {}

    async def run_once(self) -> bool:
        run = await self.runs.claim_next_run(self.worker_id, self.lease_seconds)
        if run is None:
            return False
        await self._execute_tracked(run)
        return True

    def cancel(self, run_id: str) -> bool:
        task = self._run_tasks.get(run_id)
        if task is None or task.done():
            return False
        task.cancel()
        return True

    async def run_forever(self, stopping: asyncio.Event) -> None:
        while not stopping.is_set():
            self._active = {task for task in self._active if not task.done()}
            if len(self._active) >= self.max_concurrency:
                await asyncio.sleep(self.poll_interval)
                continue
            try:
                run = await self.runs.claim_next_run(self.worker_id, self.lease_seconds)
            except Exception:
                logger.exception("Unable to claim an Agent Run")
                await asyncio.sleep(self.poll_interval)
                continue
            if run is None:
                try:
                    await asyncio.wait_for(stopping.wait(), timeout=self.poll_interval)
                except TimeoutError:
                    pass
                continue
            task = asyncio.create_task(self._execute_tracked(run))
            self._active.add(task)

        if self._active:
            await asyncio.gather(*self._active, return_exceptions=True)

    async def _execute_tracked(self, run: AgentRun) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._run_tasks[run.id] = task
        try:
            await self._execute(run)
        finally:
            if task is not None and self._run_tasks.get(run.id) is task:
                self._run_tasks.pop(run.id, None)

    async def _execute(self, run: AgentRun) -> None:
        heartbeat = asyncio.create_task(self._renew_lease(run.id))
        try:
            all_messages = await self.conversations.list_messages(
                run.user_id, run.conversation_id
            )
            history = _history_before_message(all_messages, run.message_id)
            if not history:
                await self._generate_initial_conversation_title(run)
            persisted_history = tuple(
                {"role": item.role, "content": item.content} for item in history
            )
            available_tools = ()
            list_tools = getattr(self.tool_executor, "list_tools", None)
            if list_tools is not None:
                scopes = self.tool_scopes_for_user(run.user_id)
                catalog_context = ToolExecutionContext(
                    user_id=run.user_id,
                    run_id=run.id,
                    call_id="tool-catalog",
                    scopes=scopes,
                    correlation_id=run.correlation_id or run.id,
                    traceparent=run.traceparent,
                )
                available_tools = await list_tools(context=catalog_context)
            tool_results: list[dict[str, Any]] = []
            tool_calls: list[dict[str, Any]] = []
            for _round in range(self.max_tool_rounds + 1):
                request = AgentRequest(
                        user_id=run.user_id,
                        conversation_id=run.conversation_id,
                        run_id=run.id,
                        attempt=run.attempt,
                        message=run.input_message,
                        history=persisted_history,
                        tool_results=tuple(tool_results),
                        available_tools=available_tools,
                        correlation_id=run.correlation_id,
                        traceparent=run.traceparent,
                    )
                run_stream = getattr(self.runtime, "run_stream", None)
                if run_stream is None:
                    result = await self.runtime.run(request)
                else:
                    async def stream_event(event: dict[str, Any]) -> None:
                        event_type = event.get("type")
                        if event_type not in {
                            "agent_delta",
                            "graph_step",
                            "subagent_started",
                            "subagent_update",
                            "subagent_completed",
                        }:
                            return
                        payload = {
                            key: value
                            for key, value in event.items()
                            if key != "type"
                        }
                        if event_type == "agent_delta":
                            text = payload.get("text")
                            if not isinstance(text, str) or not text:
                                return
                        await self.runs.append_run_event(
                            run.user_id,
                            run.id,
                            self.worker_id,
                            event_type,
                            redact_secrets(payload),
                        )

                    result = await run_stream(request, on_event=stream_event)
                if not result.tool_calls:
                    await self.runs.complete_run(
                        run.user_id, run.id, self.worker_id, result.message, tool_calls
                    )
                    return
                if _round == self.max_tool_rounds:
                    raise RuntimeError("Agent exceeded the configured Tool Call round limit")
                if self.tool_executor is None:
                    raise RuntimeError("Local Tool Service helper is not connected")
                for call in result.tool_calls:
                    await self.runs.append_run_event(
                        run.user_id,
                        run.id,
                        self.worker_id,
                        "tool_call_started",
                        {
                            "call_id": call.call_id,
                            "name": call.name,
                            "version": call.version,
                            "arguments": redact_secrets(dict(call.arguments)),
                        },
                    )
                    tool_result = await self.tool_executor.execute(
                        name=call.name,
                        version=call.version,
                        arguments=dict(call.arguments),
                        context=_tool_context(
                            run, call, self.tool_scopes_for_user(run.user_id)
                        ),
                    )
                    serialized_result = redact_secrets({
                        "call_id": tool_result.call_id,
                        "name": tool_result.name,
                        "status": tool_result.status,
                        "output": dict(tool_result.output),
                        "error": tool_result.error,
                    })
                    await self.runs.append_run_event(
                        run.user_id,
                        run.id,
                        self.worker_id,
                        "tool_call_completed",
                        {
                            "call_id": call.call_id,
                            "name": call.name,
                            "status": tool_result.status,
                            "result": serialized_result,
                        },
                    )
                    tool_calls.append(
                        {
                            "call_id": call.call_id,
                            "name": call.name,
                            "version": call.version,
                            "arguments": redact_secrets(dict(call.arguments)),
                            "result": serialized_result,
                        }
                    )
                    tool_results.append(serialized_result)
        except RunLeaseLost:
            # The lease expired and another worker owns the retry.
            return
        except Exception as exc:
            # Keep the client-facing run error generic, but preserve a sanitized
            # diagnostic in API logs so provider/configuration failures can be
            # distinguished from persistence and local-helper failures.
            logger.error(
                "Agent Run %s failed (%s): %s",
                run.id,
                type(exc).__name__,
                redact_secrets(str(exc)),
            )
            try:
                await self.runs.fail_run(
                    run.user_id, run.id, self.worker_id, "Agent runtime failed"
                )
            except (LookupError, RunLeaseLost):
                return
            except Exception:
                logger.exception("Unable to record Agent Run failure for %s", run.id)
        finally:
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                pass

    async def _generate_initial_conversation_title(self, run: AgentRun) -> None:
        generator = self.conversation_title_generator
        if generator is None:
            return
        try:
            conversation = await self.conversations.get(run.user_id, run.conversation_id)
            if conversation is None or conversation.title != DEFAULT_CONVERSATION_TITLE:
                return
            title = (await generator.generate_title(run.input_message)).strip()
            if not title or len(title.split()) > MAX_CONVERSATION_TITLE_WORDS:
                logger.warning("Conversation title generator returned an invalid title for run %s", run.id)
                return
            # Check again after generation so a concurrent user rename wins.
            current = await self.conversations.get(run.user_id, run.conversation_id)
            if current is None or current.title != DEFAULT_CONVERSATION_TITLE:
                return
            await self.conversations.rename(
                run.user_id,
                run.conversation_id,
                title[:MAX_CONVERSATION_TITLE_LENGTH],
            )
        except Exception as exc:
            # Title generation is an enhancement; it must not fail the user's run.
            logger.warning(
                "Unable to generate a title for conversation run %s (%s)",
                run.id,
                type(exc).__name__,
            )

    async def _renew_lease(self, run_id: str) -> None:
        interval = max(1, self.lease_seconds // 3)
        while True:
            await asyncio.sleep(interval)
            try:
                if not await self.runs.renew_run_lease(
                    self.worker_id, run_id, self.lease_seconds
                ):
                    return
            except Exception:
                logger.exception("Unable to renew Agent Run lease %s", run_id)


def _history_before_message(messages, message_id: str):
    history = []
    for item in messages:
        if item.id == message_id:
            return history
        history.append(item)
    raise LookupError("current run message is missing from conversation history")


def _tool_context(
    run: AgentRun, call: AgentToolCall, scopes: frozenset[str]
) -> ToolExecutionContext:
    return ToolExecutionContext(
        user_id=run.user_id,
        run_id=run.id,
        call_id=call.call_id,
        scopes=scopes,
        correlation_id=run.correlation_id or run.id,
        idempotency_key=f"{run.id}:{call.call_id}",
        traceparent=run.traceparent,
    )


__all__ = ["AgentRunWorker", "ToolExecutor"]
