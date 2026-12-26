import asyncio

import pytest
from agent_framework import Agent, BaseChatClient, ChatContext, ChatResponse, Content, Message
from deepagents import create_deep_agent
from langchain.agents.middleware import ToolCallRequest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, ToolMessage

from redaxa import Policy, PrivacyViolation, Rule
from redaxa.integrations.langchain import RedaxaMiddleware
from redaxa.integrations.microsoft import middleware

EMAIL = "user@example.nl"


@pytest.mark.parametrize("asynchronous", [False, True])
def test_deep_agent(client, asynchronous):
    seen = []

    class Model(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, *args, **kwargs):
            seen.extend(m.content for m in messages)
            return super()._generate(messages, *args, **kwargs)

    model = Model(responses=[AIMessage(content=EMAIL)])
    agent = create_deep_agent(model=model, middleware=[RedaxaMiddleware(client)])
    state = {"messages": [("user", EMAIL)]}
    result = asyncio.run(agent.ainvoke(state)) if asynchronous else agent.invoke(state)
    assert seen and EMAIL not in str(seen) and "[EMAIL]" in str(seen)
    assert result["messages"][-1].content == "[EMAIL]"


def test_tool(client):
    guard = RedaxaMiddleware(client)
    request = ToolCallRequest(
        tool_call={"name": "send", "args": {"nested": [EMAIL, 1]}, "id": "x", "type": "tool_call"},
        tool=None,
        state={},
        runtime=None,
    )

    def run(req):
        assert req.tool_call["args"] == {"nested": ["[EMAIL]", 1]}
        return ToolMessage(content=EMAIL, tool_call_id="x", artifact=EMAIL)

    result = guard.wrap_tool_call(request, run)
    assert result.content == "[EMAIL]" and result.artifact is None
    client.policy = Policy(policies=[Rule(name="deny", targets=["tool.input"], action="block")])
    with pytest.raises(PrivacyViolation):
        guard.wrap_tool_call(request, lambda req: pytest.fail("executed"))


def test_microsoft_agent(client):
    seen = []

    class Model(BaseChatClient):
        async def _inner_get_response(self, *, messages, stream, options, **kwargs):
            seen.extend(m.text for m in messages)
            return ChatResponse(messages=Message("assistant", [EMAIL]))

    agent = Agent(client=Model(), middleware=middleware(client))
    result = asyncio.run(agent.run(EMAIL))
    assert seen and EMAIL not in str(seen) and "[EMAIL]" in str(seen)
    assert result.text == "[EMAIL]"


def test_microsoft_stream_rejected(client):
    _, chat, _ = middleware(client)
    context = ChatContext(
        client=None,
        messages=[Message("user", [Content("text", text=EMAIL)])],
        options={},
        stream=True,
    )
    with pytest.raises(PrivacyViolation):
        asyncio.run(chat.process(context, lambda: pytest.fail("called")))


def test_managed_prompt(client):
    from redaxa.integrations.microsoft import guarded_run

    async def send(value):
        assert value == "[EMAIL]"
        return EMAIL

    assert asyncio.run(guarded_run(client, send, EMAIL)) == "[EMAIL]"


def test_microsoft_function(client):
    from agent_framework import FunctionInvocationContext, tool

    @tool
    def send(email: str) -> str:
        """Send an email."""
        return email

    ctx = FunctionInvocationContext(function=send, arguments={"email": EMAIL})

    async def handler():
        assert ctx.arguments == {"email": "[EMAIL]"}
        ctx.result = [Content("text", text=EMAIL)]

    asyncio.run(middleware(client)[2].process(ctx, handler))
    assert ctx.result[0].text == "[EMAIL]"


def test_explicit_input_boundary(client):
    client.policy = Policy(policies=[Rule(name="deny", targets=["agent.input"], action="block")])
    model = FakeMessagesListChatModel(responses=[AIMessage(content="should not execute")])
    agent = create_deep_agent(model=model, middleware=[RedaxaMiddleware(client)])
    with pytest.raises(PrivacyViolation):
        agent.invoke({"messages": [("user", EMAIL)]})


def test_model_mask_does_not_hide_tool_denial(client):
    from langchain.agents.middleware import ModelResponse

    client.policy = Policy(policies=[Rule(name="deny", targets=["tool.input"], action="block")])
    call = {"id": "one", "name": "send", "args": {"email": EMAIL}}
    response = ModelResponse(result=[AIMessage(content="", tool_calls=[call])])
    with pytest.raises(PrivacyViolation):
        RedaxaMiddleware(client)._response(response)
