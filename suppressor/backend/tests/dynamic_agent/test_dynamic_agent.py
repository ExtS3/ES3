"""embedding/scenario/dynamic_agent.py 의 LLM 루프 동작 고정 테스트.

Ollama·Playwright 없이 가짜 call_llm, 가짜 execute_action, 가짜 시계로 실행한다.
"""
import glob
import os

import pytest

import embedding.scenario.dynamic_agent as agent
from embedding.scenario.compact import compact_agent_result
from embedding.scenario.llm_client import LLMCallError
from embedding.scenario.pipeline import _llm_loop_issue_notes
from embedding.scenario.prompt_builder import _extract_scenario_sections
from embedding.scenario.action_schema import get_allowed_actions

URL = "http://127.0.0.1:8080/mock/index.html"
BOOTSTRAP_STEPS = len(agent._bootstrap_actions(URL))
DOCS_DIR = os.path.join(os.path.dirname(agent.__file__), "..", "scenario_docs")

COLLECT = {"action": "collect_dom_events", "target": URL, "input": {}, "reason": "x"}
INVALID = {"action": "collect_tab_events", "target": URL, "input": {}, "reason": "x"}
FINISH_NO_FA = {"action": "finish_analysis", "reason": "done"}
FINISH_FA = {"action": "finish_analysis", "reason": "done", "final_assessment": {
    "scenario_matched": True, "confidence_score": 0.7,
    "matched_evidence": ["x"], "missing_evidence": [], "safety_notes": []}}


class FakeClock:
    """agent 모듈의 time 을 대체. call_llm 한 번마다 step 초씩 흐르게 한다."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    c = FakeClock()
    monkeypatch.setattr(agent, "time", c)
    monkeypatch.setenv("DYNAMIC_ANALYSIS_TIMEOUT_SEC", "60")
    return c


def fake_llm(monkeypatch, replies, clock=None, step=0.0):
    calls = []
    it = iter(replies)

    def call(messages, **kw):
        calls.append(messages[-1]["content"])
        if clock is not None:
            clock.now += step
        nxt = next(it)
        if isinstance(nxt, Exception):
            raise nxt
        return dict(nxt)

    monkeypatch.setattr(agent, "call_llm", call)
    return calls


def run(enable_llm=True, max_rounds=4, on_action=None):
    executed = []

    def execute_action(action):
        executed.append(action["action"])
        if on_action:
            on_action(action)
        return {"execution": {"extension_loaded": True}}

    res = agent.run_llm_dynamic_analysis_agent(
        vector_fingerprint={}, selected_match={"pattern_name": "t"}, scenario_doc="# Scenario",
        execute_action=execute_action, max_rounds=max_rounds, enable_llm=enable_llm,
        preferred_target_url=URL)
    return res, executed


def test_invalid_action_twice_stops_loop_and_keeps_observations(monkeypatch, clock):
    calls = fake_llm(monkeypatch, [INVALID] * 10)
    res, executed = run()
    assert res["status"] == "ok"
    assert res["error_type"] == "InvalidLLMAction"
    assert len(res["actions_executed"]) >= BOOTSTRAP_STEPS
    assert executed[-1] == "cleanup_harness" and executed.count("cleanup_harness") == 1
    # 라운드마다 본 호출 + 허용 목록 안내 재요청 1번
    assert len(calls) == 4


def test_missing_final_assessment_is_requested_once(monkeypatch, clock):
    calls = fake_llm(monkeypatch, [COLLECT, FINISH_NO_FA, FINISH_FA])
    res, _ = run()
    assert res["status"] == "ok"
    assert res["final_assessment"]["confidence_score"] == 0.7
    assert len(calls) == 3


def test_finish_without_any_action_is_retried_once(monkeypatch, clock):
    calls = fake_llm(monkeypatch, [FINISH_FA, COLLECT, FINISH_FA])
    res, executed = run()
    assert "collect_dom_events" in executed[BOOTSTRAP_STEPS:]
    assert res["final_assessment"]["confidence_score"] == 0.7
    assert len(calls) == 3


def test_no_time_for_retry_keeps_answer_already_received(monkeypatch, clock):
    # 본 호출에 58초가 걸려 남은 시간이 2초 -> 재요청은 건너뛰고 받은 finish 를 그대로 사용
    calls = fake_llm(monkeypatch, [FINISH_NO_FA, FINISH_FA], clock=clock, step=58.0)
    res, executed = run()
    assert res["status"] == "ok"
    assert len(calls) == 1
    assert executed[-1] == "cleanup_harness"


def test_deadline_before_round_keeps_observations(monkeypatch, clock):
    calls = fake_llm(monkeypatch, [COLLECT])

    def slow_bootstrap(action):
        if action["action"] == "collect_network_requests":
            clock.now += 61.0

    res, _ = run(on_action=slow_bootstrap)
    assert res["status"] == "ok"
    assert res["error_type"] == "DynamicAnalysisTimeout"
    assert len(res["actions_executed"]) >= BOOTSTRAP_STEPS
    assert calls == []


def test_deadline_in_main_call_keeps_observations(monkeypatch, clock):
    # 첫 라운드 호출 후 남은 시간이 5초 미만 -> 다음 라운드 본 호출 불가 -> ok 로 종료
    fake_llm(monkeypatch, [COLLECT], clock=clock, step=56.0)
    res, _ = run()
    assert res["status"] == "ok"
    assert res["error_type"] == "DynamicAnalysisTimeout"
    assert compact_agent_result(res)["dynamic_analysis_timeout"] is True


def test_max_rounds_requests_closing_assessment_once(monkeypatch, clock):
    calls = fake_llm(monkeypatch, [COLLECT, COLLECT, FINISH_FA])
    res, _ = run(max_rounds=2)
    assert res["status"] == "max_rounds_reached"
    assert res["final_assessment"]["confidence_score"] == 0.7
    assert len(calls) == 3


def test_llm_call_error_keeps_observations(monkeypatch, clock):
    fake_llm(monkeypatch, [LLMCallError("Ollama server is not reachable")])
    res, executed = run()
    assert res["status"] == "ok"
    assert res["error_type"] == "LLMUnavailable"
    assert executed[-1] == "cleanup_harness"
    notes = _llm_loop_issue_notes([{"agent_result": res}])
    assert notes and "LLMUnavailable" in notes[0]


def test_other_runtime_error_is_not_reported_as_llm_outage(monkeypatch, clock):
    fake_llm(monkeypatch, [RuntimeError("prompt builder bug")])
    with pytest.raises(RuntimeError, match="prompt builder bug"):
        run()


def test_llm_loop_skipped_is_visible(monkeypatch, clock):
    monkeypatch.delenv("DYNAMIC_AGENT_LLM_AFTER_BOOTSTRAP", raising=False)
    monkeypatch.setenv("ENABLE_REAL_LLM_CALL", "false")
    calls = fake_llm(monkeypatch, [])
    res, executed = run(enable_llm=None)
    assert calls == []
    assert compact_agent_result(res)["llm_loop_skipped"] is True
    assert executed[-1] == "cleanup_harness"


def test_scenario_docs_are_distinct_and_only_allowed_actions():
    docs = sorted(glob.glob(os.path.join(DOCS_DIR, "*.md")))
    docs = [d for d in docs if os.path.basename(d) != "README.md"]
    assert docs
    allowed = set(get_allowed_actions())
    seen = set()
    for d in docs:
        with open(d, encoding="utf-8") as f:
            sec = _extract_scenario_sections(f.read())
        seen.add(repr(sorted(sec.items())))
        for line in sec.get("allowed_actions", "").splitlines():
            assert line.strip().lstrip("-* ").strip("` ") in allowed
    assert len(seen) == len(docs)
