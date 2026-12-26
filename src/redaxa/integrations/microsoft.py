"""Microsoft Agent Framework middleware for customer-controlled, buffered agents."""

import asyncio
import json
from copy import copy

from agent_framework import AgentMiddleware, ChatMiddleware, Content, FunctionMiddleware, Message
from pydantic import BaseModel

from ..policy import PrivacyViolation
from ._values import model_arguments, protect


def _value(client, value, target, destination):
    if isinstance(value, Content):
        if value.type == "text":
            return Content("text", text=protect(client, value.text, target, destination))
        if value.type == "function_call":
            args = value.arguments
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    raise PrivacyViolation("invalid_function_call") from None
            args = model_arguments(client, args, value.name, target, destination)
            return Content(
                "function_call",
                name=value.name,
                call_id=value.call_id,
                arguments=json.dumps(args) if isinstance(value.arguments, str) else args,
            )
        if value.type == "function_result" and not value.exception:
            return Content(
                "function_result",
                call_id=value.call_id,
                result=_value(client, value.result, target, destination),
            )
        raise PrivacyViolation("unsupported_content")
    if isinstance(value, list):
        return [_value(client, v, target, destination) for v in value]
    if isinstance(value, BaseModel):
        data = protect(client, value.model_dump(), target, destination)
        try:
            return type(value).model_validate(data)
        except ValueError:
            raise PrivacyViolation("invalid_masked_arguments") from None
    return protect(client, value, target, destination)


def _messages(client, messages, target, destination):
    return [
        Message(m.role, _value(client, m.contents, target, destination), message_id=m.message_id)
        for m in messages
    ]


class _Boundary:
    def __init__(self, client, destination):
        self.client = client
        self.destination = destination

    async def _process(self, context, call_next, kind):
        if context.stream:
            raise PrivacyViolation("streaming_unsupported")
        context.messages = await asyncio.to_thread(
            _messages, self.client, context.messages, kind + ".input", self.destination
        )
        if context.options and context.options.get("instructions"):
            instructions = await self.client.aguard(
                context.options["instructions"],
                target=kind + ".input",
                destination=self.destination,
            )
            context.options = {**context.options, "instructions": instructions.require()}
        await call_next()
        if context.result is not None:
            result = copy(context.result)
            if result.value is not None:
                raise PrivacyViolation("unsupported_structured_response")
            result.messages = await asyncio.to_thread(
                _messages, self.client, result.messages, kind + ".output", self.destination
            )
            result.raw_representation = None
            result.additional_properties = {}
            context.result = result


class _Agent(_Boundary, AgentMiddleware):
    async def process(self, context, call_next):
        await self._process(context, call_next, "agent")


class _Chat(_Boundary, ChatMiddleware):
    async def process(self, context, call_next):
        await self._process(context, call_next, "model")


class _Function(_Boundary, FunctionMiddleware):
    async def process(self, context, call_next):
        name = context.function.name
        context.arguments = await asyncio.to_thread(
            _value, self.client, context.arguments, "tool.input", name
        )
        await call_next()
        context.result = await asyncio.to_thread(
            _value, self.client, context.result, "tool.output", name
        )


def middleware(client, *, destination="azure"):
    """Pass the returned list to Agent(middleware=...)."""
    return [_Agent(client, destination), _Chat(client, destination), _Function(client, destination)]


async def guarded_run(client, send, text: str, *, destination="azure") -> str:
    """Wrap a managed prompt agent's text-in, text-out application boundary."""
    request = await client.aguard(text, target="agent.input", destination=destination)
    response = await send(request.require())
    if not isinstance(response, str):
        raise PrivacyViolation("expected_buffered_text")
    return (await client.aguard(response, target="agent.output", destination=destination)).require()
