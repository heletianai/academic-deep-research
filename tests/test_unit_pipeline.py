"""
Offline deterministic unit tests for core debate pipeline and revision drift guard.
Zero network calls, zero API keys required.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from src.agents.defender import DefenderAgent, is_valid_section_revision
from src.graph import _draft_to_text, run_pipeline


def test_draft_to_text_formats_sections_and_citations() -> None:
    draft = {
        "background": "Background summary.",
        "methods": "Methods overview.",
        "findings": "Key findings.",
        "citations": [
            {"arxiv_id": "2305.14325", "title": "Multi-Agent Debate"},
            {"arxiv_id": "2401.00001", "title": "Survey Paper"},
        ],
    }
    text = _draft_to_text(draft)
    assert "## Background\n\nBackground summary." in text
    assert "## Methods\n\nMethods overview." in text
    assert "## Findings\n\nKey findings." in text
    assert "- [2305.14325] Multi-Agent Debate" in text
    assert "- [2401.00001] Survey Paper" in text


def test_revision_guard_blocks_meta_notes_json_and_truncation() -> None:
    original = (
        "Multi-agent debate systems evaluate factual claims across iterative rounds. "
        "Without fresh external retrieval, repeated rewrites can degrade faithfulness "
        "and drop valid citation identifiers across model families."
    )
    assert not is_valid_section_revision(original, "")
    assert not is_valid_section_revision(original, "TODO: rewrite this section with new refs")
    assert not is_valid_section_revision(original, "Revision notes: add citation 2305.14325")
    assert not is_valid_section_revision(original, "Should revise the opening sentence.")
    assert not is_valid_section_revision(original, "修改建议：这里需要补充更多实验数字")
    assert not is_valid_section_revision(original, '{"background": "raw json leak"}')
    assert not is_valid_section_revision(original, "```json\n{\"a\": 1}\n```")
    assert not is_valid_section_revision(original, "Too short.")

    valid_rewrite = (
        "Multi-agent debate systems inspect factual claims across structured rounds, "
        "and empirical ablation demonstrates that adding verifiable retrieval evidence "
        "is required to preserve citation fidelity."
    )
    assert is_valid_section_revision(original, valid_rewrite)


def test_apply_revisions_updates_valid_section_guards_drift_and_dedups_citations() -> None:
    original = {
        "background": "A" * 160,
        "methods": "Original methods description with sufficient detail.",
        "findings": "Original findings text.",
        "citations": [{"arxiv_id": "2305.14325", "title": "Paper A", "url": ""}],
    }
    defense = {
        "revised_sections": {
            "background": "建议修改：补充更多背景说明",
            "methods": "Updated methods description backed by paired bootstrap evaluation.",
            "findings": "",
        },
        "evidence_papers": [
            {"arxiv_id": "2305.14325", "title": "Paper A Duplicate", "url": ""},
            {"arxiv_id": "2402.12345", "title": "Paper B", "url": "https://arxiv.org/abs/2402.12345"},
        ],
    }

    updated = DefenderAgent.apply_revisions(original, defense)
    assert updated["background"] == "A" * 160
    assert updated["_rejected_revisions"] == ["background"]
    assert updated["methods"] == "Updated methods description backed by paired bootstrap evaluation."
    assert updated["findings"] == "Original findings text."
    assert [c["arxiv_id"] for c in updated["citations"]] == ["2305.14325", "2402.12345"]
    # Ensure original citations list was not mutated in place
    assert len(original["citations"]) == 1


def test_gather_evidence_skips_network_when_budget_zero() -> None:
    arxiv_mock = MagicMock()
    defender = DefenderAgent(llm_client=MagicMock(), arxiv_tool=arxiv_mock, search_per_critique=0)
    critique = {"factual": ["Claim needs citation"], "logical": [], "citation": []}

    all_papers, per_critique = defender._gather_evidence(critique)
    assert all_papers == []
    assert per_critique == {}
    arxiv_mock.search.assert_not_called()


def test_run_pipeline_aborts_cleanly_on_stage1_parse_error() -> None:
    researcher = MagicMock()
    researcher.run.return_value = {"parse_error": "invalid json"}
    critic = MagicMock()
    defender = MagicMock()
    judge = MagicMock()

    result = run_pipeline(
        query="test topic",
        researcher=researcher,
        critic=critic,
        defender=defender,
        judge=judge,
        max_rounds=2,
        verbose=False,
    )
    assert result["rounds_used"] == 0
    assert result["verdict"]["verdict"] == "REJECT"
    assert result["debate_history"] == []
    critic.run.assert_not_called()
    defender.run.assert_not_called()
    judge.run.assert_not_called()


def test_run_pipeline_executes_mocked_debate_and_stops_on_empty_critique() -> None:
    researcher = MagicMock()
    researcher.run.return_value = {
        "background": "Initial background text for survey.",
        "methods": "Initial methods text for survey.",
        "findings": "Initial findings text for survey.",
        "citations": [{"arxiv_id": "2305.14325", "title": "Base Paper"}],
    }

    critic = MagicMock()
    critic.run.side_effect = [
        {"factual": ["Missing limitation"], "logical": [], "citation": []},
        {"factual": [], "logical": [], "citation": []},
    ]

    defender = MagicMock()
    defender.run.return_value = {
        "responses": [{"stance": "CONCEDE", "content": "Added limitation"}],
        "conceded_points": ["Missing limitation"],
        "revised_sections": {
            "findings": "Revised findings explicitly noting the zero-retrieval limitation."
        },
        "evidence_papers": [],
    }
    defender.apply_revisions.side_effect = DefenderAgent.apply_revisions

    judge = MagicMock()
    judge.run.return_value = {
        "verdict": "ACCEPT",
        "average": 0.85,
        "scores": {"factual": 0.85, "logical": 0.85, "citation": 0.85},
    }

    result = run_pipeline(
        query="multi-agent debate",
        researcher=researcher,
        critic=critic,
        defender=defender,
        judge=judge,
        max_rounds=2,
        verbose=False,
    )
    assert result["rounds_used"] == 1
    assert len(result["debate_history"]) == 2
    assert result["debate_history"][1]["defense"] is None
    assert "zero-retrieval limitation" in result["final_draft"]["findings"]
    assert result["verdict"]["verdict"] == "ACCEPT"
    assert defender.run.call_count == 1
    judge.run.assert_called_once()
