"""Buffered LangChain and Deep Agents text middleware."""

import asyncio
from dataclasses import replace

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage

from ..policy import PrivacyViolation
from ._values import model_arguments, protect


class RedaxaMiddleware(AgentMiddleware):
    def __init__(self, client, *, destination=None):
        self.client = client
        self.destination = destination

    def _message(self, msg, target, destination):
        def clean(value):
            return protect(self.client, value, target, destination)

        if isinstance(msg.content, list) and any(
            not isinstance(b, str) and (not isinstance(b, dict) or b.get("type") != "text")
            for b in msg.content
        ):
            raise PrivacyViolation("unsupported_content")
        updates = {"content": clean(msg.content), "additional_kwargs": {}, "response_metadata": {}}
        if isinstance(msg, AIMessage):
            if msg.invalid_tool_calls:
                raise PrivacyViolation("invalid_tool_call")
            updates["tool_calls"] = [
                {
                    **call,
                    "args": model_arguments(
                        self.client, call["args"], call["name"], target, destination
                    ),
                }
                for call in msg.tool_calls
            ]
        if isinstance(msg, ToolMessage):
            updates["artifact"] = None
        return msg.model_copy(update=updates)

    def _request(self, request):
        def clean(msg):
            return self._message(msg, "model.input", self.destination)

        return request.override(
            messages=[clean(m) for m in request.messages],
            system_message=clean(request.system_message)
            if request.system_message is not None
            else None,
        )

    def _response(self, response):
        if response.structured_response is not None:
            raise PrivacyViolation("unsupported_structured_response")
        return replace(
            response,
            result=[self._message(m, "model.output", self.destination) for m in response.result],
        )

    def _tool(self, request):
        call = request.tool_call
        args = protect(self.client, call["args"], "tool.input", call["name"])
        return request.override(tool_call={**call, "args": args})

    def _result(self, result, name):
        if not isinstance(result, ToolMessage):
            raise PrivacyViolation("unsupported_tool_command")
        return self._message(result, "tool.output", name)

    def wrap_model_call(self, request, handler):
        return self._response(handler(self._request(request)))

    async def awrap_model_call(self, request, handler):
        response = await handler(await asyncio.to_thread(self._request, request))
        return await asyncio.to_thread(self._response, response)

    def wrap_tool_call(self, request, handler):
        return self._result(handler(self._tool(request)), request.tool_call["name"])

    async def awrap_tool_call(self, request, handler):
        result = await handler(await asyncio.to_thread(self._tool, request))
        return await asyncio.to_thread(self._result, result, request.tool_call["name"])

    def _boundary(self, state, target):
        # Opt in separately so an early mask cannot hide a later model block.
        if not any(
            target in rule.targets
            and (rule.destinations == "*" or self.destination in rule.destinations)
            for rule in self.client.policy.policies
        ):
            return None
        messages = state.get("messages", [])
        if target == "agent.output":
            messages = messages[-1:]
        if any(m.id is None for m in messages):
            raise PrivacyViolation("missing_message_id")
        return {"messages": [self._message(m, target, self.destination) for m in messages]}

    def before_agent(self, state, runtime):
        return self._boundary(state, "agent.input")

    async def abefore_agent(self, state, runtime):
        return await asyncio.to_thread(self.before_agent, state, runtime)

    def after_agent(self, state, runtime):
        return self._boundary(state, "agent.output")

    async def aafter_agent(self, state, runtime):
        return await asyncio.to_thread(self.after_agent, state, runtime)
