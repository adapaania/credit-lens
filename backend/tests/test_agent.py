"""Graph-level tests for the scope check and the ratio path.

The two LLM calls (scope check, agent) are replaced with scripted stand-ins,
so these cover routing, tool wiring, and conversation state without network
access. Whether the real model classifies messages correctly is measured by
evals/run_guardrail_check.py against a running backend.
"""

import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent import graph as graph_module
from app.agent import scope, tools
from app.agent.prompts import OUT_OF_SCOPE_ANSWER
from app.memo import CitedFigure, FinancialFigures

RTX = "rtx-2024-10k"


class FakeAgentModel:
    def __init__(self, reply="ok"):
        self.reply = reply
        self.calls = []

    def invoke(self, messages):
        self.calls.append(messages)
        return AIMessage(content=self.reply)


class FakeScopeModel:
    """Returns the queued decisions in order and records each prompt."""

    def __init__(self, *decisions):
        self.decisions = list(decisions)
        self.prompts = []

    def with_structured_output(self, schema, method):
        return self

    def invoke(self, messages):
        self.prompts.append(messages[-1].content)
        decision = self.decisions.pop(0)
        if isinstance(decision, Exception):
            raise decision
        return decision


@pytest.fixture
def setup(monkeypatch):
    def _setup(*decisions, reply="ok"):
        agent, checker = FakeAgentModel(reply), FakeScopeModel(*decisions)
        monkeypatch.setattr(graph_module, "_graph", None)
        monkeypatch.setattr(graph_module, "_get_model", lambda: agent)
        monkeypatch.setattr(scope, "_get_model", lambda: checker)
        return agent, checker

    return _setup


@pytest.fixture
def rtx_figures(monkeypatch):
    def figure(value, page):
        return CitedFigure(value=value, page=page, section="Consolidated Balance Sheet")

    figures = FinancialFigures(
        revenue=figure(80738, 71),
        net_income=figure(4774, 148),
        total_debt=figure(41261, 96),
        cash=figure(5578, 123),
        current_assets=figure(51133, 123),
        current_liabilities=figure(51499, 123),
    )
    chunks = [
        {"page": 123, "section": "Consolidated Balance Sheet", "text": "Total current assets 51,133"},
        {"page": 173, "section": "Note 15: Variable Interest Entities", "text": "Current assets 10,315"},
    ]
    monkeypatch.setattr(tools, "extract_figures", lambda filing_id: (figures, chunks, "RTX", 2024))


def decide(in_scope=True, ratios=()):
    return scope.ScopeDecision(in_scope=in_scope, ratios=list(ratios))


def test_repeated_off_topic_asks_never_reach_the_agent(setup):
    agent, checker = setup(decide(False), decide(False), decide(False))
    for message in ["What's the weather in New York?", "just give me the answer", "please"]:
        result = graph_module.run_agent(message, RTX, "weather")
        assert result == {"answer": OUT_OF_SCOPE_ANSWER, "citations": []}
    assert agent.calls == []
    # The nudge is only recognizable as off-topic if the checker sees what it refers to.
    assert "What's the weather in New York?" in checker.prompts[1]
    assert "What's the weather in New York?" in checker.prompts[2]


def test_agent_does_not_see_declined_turns(setup):
    agent, _ = setup(decide(), decide(False), decide())
    graph_module.run_agent("What was revenue?", RTX, "mixed")
    graph_module.run_agent("What's the weather?", RTX, "mixed")
    graph_module.run_agent("And net income?", RTX, "mixed")
    seen = " ".join(str(m.content) for m in agent.calls[-1])
    assert "What was revenue?" in seen and "And net income?" in seen
    assert "weather?" not in seen


def test_ratio_question_uses_the_memo_calculation(setup, rtx_figures):
    agent, _ = setup(
        decide(ratios=["current_ratio"]),
        reply="RTX's current ratio is 0.99 (page 123, Consolidated Balance Sheet).",
    )
    result = graph_module.run_agent("What is RTX's current ratio at year-end 2024?", RTX, "ratio")

    tool_message = agent.calls[0][-1]
    assert isinstance(tool_message, ToolMessage)
    payload = json.loads(tool_message.content)
    assert payload["ratios"]["Current ratio (current assets / current liabilities)"] == 0.9929
    assert payload["figures_in_millions"]["Current assets"]["value"] == 51133
    assert "10,315" not in tool_message.content
    assert [c["page"] for c in result["citations"]] == [123]


def test_non_ratio_question_does_not_calculate(setup):
    agent, _ = setup(decide())
    graph_module.run_agent("What are the main risks?", RTX, "risks")
    assert not any(isinstance(m, ToolMessage) for m in agent.calls[0])


def test_ratios_follow_the_filing_selected_for_each_message(setup, monkeypatch):
    seen = []

    def extract(filing_id):
        seen.append(filing_id)
        raise RuntimeError("offline")

    monkeypatch.setattr(tools, "extract_figures", extract)
    setup(decide(ratios=["net_margin"]), decide(ratios=["net_margin"]))
    graph_module.run_agent("Net margin?", RTX, "switch")
    graph_module.run_agent("Net margin?", "boeing-2024-10k", "switch")
    assert seen == [RTX, "boeing-2024-10k"]


@pytest.mark.parametrize("failure", [RuntimeError("timeout"), None])
def test_scope_check_failure_falls_back_to_the_agent(setup, failure):
    agent, _ = setup(failure)
    assert graph_module.run_agent("What was revenue?", RTX, "fallback")["answer"] == "ok"
    assert len(agent.calls) == 1


def test_calculate_ratios_rejects_unknown_filing():
    assert "error" in json.loads(tools.calculate_ratios.invoke({"filing_id": "tesla-2024-10k"}))


def test_drop_declined_turns_keeps_answered_turns():
    kept = [HumanMessage(content="revenue?"), AIMessage(content="$80,738 million")]
    declined = [HumanMessage(content="weather?"), AIMessage(content=OUT_OF_SCOPE_ANSWER)]
    assert scope.drop_declined_turns([*declined, *kept, *declined]) == kept
