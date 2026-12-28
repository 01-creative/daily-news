"""Deep-dive plan, prompt and validation tests."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from briefing.deep_dive import (
    MIN_UNITS,
    SEEDS,
    DeepDiveError,
    build_deep_dive_prompt,
    has_published_for_date,
    initial_plan,
    load_plan,
    plan_content_changed,
    previous_deep_dive_segments,
    validate_deep_dive_output,
)
from briefing.render import render_deep_dive
from briefing.text import count_units

REPO_ROOT = Path(__file__).resolve().parents[1]
WHEN = date(2026, 12, 26)
SOURCE = "https://example.org/artex-source"
OTHER_SOURCE = "https://example.org/cairn-source"


def _topic(**overrides: object) -> dict:
    topic: dict = {
        "id": "artex",
        "title": "Artex 专题：公开线索连载",
        "seed": "artex",
        "status": "planned",
        "target_segments": 2,
        "summary": "第一段将梳理公开时间线。",
        "covered": [],
        "next_plan": "第二段拆解技术与争议。",
        "sources": [OTHER_SOURCE],
    }
    topic.update(overrides)
    return topic


def _candidate(**overrides: object) -> dict:
    candidate: dict = {
        "seed": "cairn",
        "title": "Cairn 的公开线索",
        "why": "有多份公开材料可以互相印证。",
        "sources": [OTHER_SOURCE],
    }
    candidate.update(overrides)
    return candidate


def _segment(**overrides: object) -> dict:
    segment: dict = {
        "topic_id": "artex",
        "title": "Artex 的起点与时间线",
        "segment": 1,
        "total_segments": 2,
        "background": "背" * 400,
        "analysis": "析" * 500,
        "impact": "影" * 300,
        "outlook": "望" * 150,
        "sources": [{"url": SOURCE}],
    }
    segment.update(overrides)
    return segment


def _payload(segment: dict | None, *, topic: dict | None = None, **overrides: object) -> dict:
    payload: dict = {
        "deep_dive": segment,
        "plan": {
            "seeds": list(SEEDS),
            "topics": [topic or _topic()] if segment is not None or topic is not None else [],
            "candidates": [_candidate()],
        },
        "skip_reason": None if segment is not None else "本周公开材料不足，继续观察。",
    }
    payload.update(overrides)
    return payload


def _previous_with_one_segment() -> dict:
    plan = initial_plan(date(2026, 12, 19))
    plan["topics"] = [
        _topic(
            status="active",
            target_segments=2,
            segments_done=1,
            started="2026-12-19",
            covered=["第一段时间线"],
        )
    ]
    plan["history"] = [
        {
            "report_date": "2026-12-19",
            "topic_id": "artex",
            "segment": 1,
            "title": "Artex 的第一段",
            "status": "published",
        }
    ]
    return plan


def _hist(report_date: str, segment: int, title: str) -> dict:
    return {
        "report_date": report_date,
        "topic_id": "artex",
        "segment": segment,
        "title": title,
        "status": "published",
    }


def test_initial_plan_and_repository_plan_are_valid() -> None:
    plan = initial_plan(WHEN)
    assert plan["seeds"] == list(SEEDS)
    assert plan["topics"] == [] and plan["history"] == []
    loaded = load_plan(REPO_ROOT, publish_date=WHEN)
    assert loaded["seeds"] == list(SEEDS)
    assert loaded["schema_version"] == 1


def test_load_plan_missing_returns_seed_plan_and_bad_json_raises(tmp_path: Path) -> None:
    assert load_plan(tmp_path, publish_date=WHEN)["topics"] == []
    content = tmp_path / "content"
    content.mkdir()
    (content / "deep-dive-plan.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(DeepDiveError, match="无法读取"):
        load_plan(tmp_path, publish_date=WHEN)
    (content / "deep-dive-plan.json").write_text(
        json.dumps({"schema_version": 1, "seeds": ["cairn"]}), encoding="utf-8"
    )
    with pytest.raises(DeepDiveError):
        load_plan(tmp_path, publish_date=WHEN)


def test_valid_new_topic_segment_is_published_and_plan_normalized() -> None:
    archive, plan, skip = validate_deep_dive_output(
        _payload(_segment()),
        previous_plan=initial_plan(date(2026, 12, 19)),
        publish_date=WHEN,
        evidence_urls={SOURCE},
    )
    assert skip is None
    assert archive is not None
    assert archive["status"] == "published"
    assert archive["topic_title"] == "Artex 专题：公开线索连载"
    assert archive["segment"] == 1 and archive["total_segments"] == 2
    assert archive["sources"] == [{"url": SOURCE}]
    assert MIN_UNITS <= archive["units"] <= 3000
    assert archive["units"] == count_units(render_deep_dive(archive))
    assert plan["updated_at"] == "2026-12-26"
    assert plan["history"] == [
        {
            "report_date": "2026-12-26",
            "topic_id": "artex",
            "segment": 1,
            "title": "Artex 的起点与时间线",
            "status": "published",
        }
    ]
    topic = plan["topics"][0]
    assert topic["segments_done"] == 1
    assert topic["started"] == "2026-12-26"
    assert topic["status"] == "active"
    assert plan["candidates"][0]["title"] == "Cairn 的公开线索"
    assert has_published_for_date(plan, WHEN)
    # Re-running the same publishing week must not add a second segment.
    with pytest.raises(DeepDiveError, match="已包含"):
        validate_deep_dive_output(
            _payload(_segment()),
            previous_plan=plan,
            publish_date=WHEN,
            evidence_urls={SOURCE},
        )


def test_final_segment_marks_topic_completed_and_keeps_history() -> None:
    second = _segment(segment=2, total_segments=2, title="Artex 的终章与观察")
    archive, plan, skip = validate_deep_dive_output(
        _payload(second),
        previous_plan=_previous_with_one_segment(),
        publish_date=WHEN,
        evidence_urls={SOURCE},
    )
    assert skip is None and archive is not None
    assert archive["segment"] == 2
    assert plan["topics"][0]["segments_done"] == 2
    assert plan["topics"][0]["status"] == "completed"
    assert plan["topics"][0]["started"] == "2026-12-19"
    assert [entry["report_date"] for entry in plan["history"]] == ["2026-12-19", "2026-12-26"]
    assert [entry["segment"] for entry in plan["history"]] == [1, 2]


def test_skip_returns_no_segment_and_may_update_candidates() -> None:
    payload = {
        "deep_dive": None,
        "plan": {
            "seeds": list(SEEDS),
            "topics": [],
            "candidates": [_candidate()],
        },
        "skip_reason": "目前只有二手报道，等待一手材料。",
    }
    archive, plan, skip = validate_deep_dive_output(
        payload,
        previous_plan=initial_plan(date(2026, 12, 19)),
        publish_date=WHEN,
        evidence_urls=set(),
    )
    assert archive is None
    assert skip == "目前只有二手报道，等待一手材料。"
    assert plan["topics"] == []
    assert plan["history"] == []
    assert plan["candidates"][0]["title"] == "Cairn 的公开线索"
    assert plan["updated_at"] == "2026-12-26"


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"total_segments": 3}, "必须等于"),
        ({"background": "太短"}, "至少"),
        ({"sources": [{"url": "https://not-evidence.example/x"}]}, "未出现在本次工具结果"),
        ({"sources": []}, "至少需要"),
        ({"topic_id": "unknown"}, "不在 plan.topics"),
    ],
)
def test_invalid_segment_or_plan_is_rejected(overrides: dict, fragment: str) -> None:
    segment = _segment(**overrides)
    previous = initial_plan(date(2026, 12, 19))
    topic = _topic()
    payload = _payload(segment, topic=topic)
    with pytest.raises(DeepDiveError) as excinfo:
        validate_deep_dive_output(
            payload,
            previous_plan=previous,
            publish_date=WHEN,
            evidence_urls={SOURCE},
        )
    assert fragment in str(excinfo.value)


def test_segment_number_must_follow_previous_count() -> None:
    # No prior segment: segment 2 is wrong (expected 1).
    payload = _payload(_segment(segment=2, total_segments=2))
    with pytest.raises(DeepDiveError, match="应为 1"):
        validate_deep_dive_output(
            payload,
            previous_plan=initial_plan(date(2026, 12, 19)),
            publish_date=WHEN,
            evidence_urls={SOURCE},
        )
    # One prior segment: target=2, segment 3 exceeds the target.
    payload = _payload(
        _segment(segment=3, total_segments=3),
        topic=_topic(target_segments=3),
    )
    payload["plan"]["topics"][0]["target_segments"] = 3
    with pytest.raises(DeepDiveError, match="应为 2"):
        validate_deep_dive_output(
            payload,
            previous_plan=_previous_with_one_segment(),
            publish_date=WHEN,
            evidence_urls={SOURCE},
        )


def test_units_outside_1000_to_3000_are_rejected() -> None:
    short = _segment(
        background="背" * 100,
        analysis="析" * 200,
        impact="影" * 100,
        outlook="望" * 50,
    )
    with pytest.raises(DeepDiveError, match="不在 1000–3000"):
        validate_deep_dive_output(
            _payload(short),
            previous_plan=initial_plan(date(2026, 12, 19)),
            publish_date=WHEN,
            evidence_urls={SOURCE},
        )
    long = _segment(
        background="背" * 1500,
        analysis="析" * 2000,
        impact="影" * 1200,
        outlook="望" * 800,
    )
    with pytest.raises(DeepDiveError, match="不在 1000–3000"):
        validate_deep_dive_output(
            _payload(long),
            previous_plan=initial_plan(date(2026, 12, 19)),
            publish_date=WHEN,
            evidence_urls={SOURCE},
        )


def test_plan_rules_history_topics_targets_and_seeds() -> None:
    previous = _previous_with_one_segment()
    # Dropping a topic with published history is rejected.
    payload = _payload(None, topic=None)
    payload["plan"]["topics"] = []
    with pytest.raises(DeepDiveError, match="未完结主题不能从 plan.topics 移除"):
        validate_deep_dive_output(
            payload,
            previous_plan=previous,
            publish_date=WHEN,
            evidence_urls={SOURCE},
        )
    # Seeds cannot be changed.
    payload = _payload(_segment(segment=2, total_segments=2))
    payload["plan"]["seeds"] = ["cairn", "artex"]
    with pytest.raises(DeepDiveError, match="seeds"):
        validate_deep_dive_output(
            payload,
            previous_plan=previous,
            publish_date=WHEN,
            evidence_urls={SOURCE},
        )
    # target_segments cannot drop below published count.
    payload = _payload(_segment(segment=2, total_segments=2), topic=_topic(target_segments=1))
    with pytest.raises(DeepDiveError):
        validate_deep_dive_output(
            payload,
            previous_plan=previous,
            publish_date=WHEN,
            evidence_urls={SOURCE},
        )
    # Skip requires a reason; segment forbids a reason.
    payload = _payload(None)
    payload["skip_reason"] = "   "
    with pytest.raises(DeepDiveError, match="skip_reason"):
        validate_deep_dive_output(
            payload,
            previous_plan=initial_plan(date(2026, 12, 19)),
            publish_date=WHEN,
            evidence_urls=set(),
        )
    payload = _payload(_segment())
    payload["skip_reason"] = "既有段又有跳过原因"
    with pytest.raises(DeepDiveError, match="skip_reason 必须为 null"):
        validate_deep_dive_output(
            payload,
            previous_plan=initial_plan(date(2026, 12, 19)),
            publish_date=WHEN,
            evidence_urls={SOURCE},
        )


def test_plan_update_ignores_model_history_and_recomputes_counters() -> None:
    topic = _topic(status="completed", segments_done=4, started="2020-01-01")
    payload = _payload(_segment(), topic=topic)
    payload["plan"]["history"] = [{"report_date": "1999-01-01", "bogus": True}]
    archive, plan, _skip = validate_deep_dive_output(
        payload,
        previous_plan=initial_plan(date(2026, 12, 19)),
        publish_date=WHEN,
        evidence_urls={SOURCE},
    )
    assert archive is not None
    assert plan["history"] == [
        {
            "report_date": "2026-12-26",
            "topic_id": "artex",
            "segment": 1,
            "title": "Artex 的起点与时间线",
            "status": "published",
        }
    ]
    assert plan["topics"][0]["segments_done"] == 1
    assert plan["topics"][0]["started"] == "2026-12-26"
    assert plan["topics"][0]["status"] == "active"


def test_previous_segments_are_read_from_archived_json(tmp_path: Path) -> None:
    directory = tmp_path / "ctf-training" / "周报" / "json"
    directory.mkdir(parents=True)
    segment = {
        "status": "published",
        "topic_id": "artex",
        "topic_title": "旧主题",
        "title": "旧段",
        "segment": 1,
        "total_segments": 2,
        "sources": [{"url": SOURCE}],
    }
    (directory / "2026-12-19.json").write_text(
        json.dumps({"deep_dive": segment}), encoding="utf-8"
    )
    (directory / "2026-12-26.json").write_text(
        json.dumps({"deep_dive": {**segment, "status": "skipped"}}), encoding="utf-8"
    )
    (directory / "2026-12-30.json").write_text(
        json.dumps({"deep_dive": segment}), encoding="utf-8"
    )
    assert previous_deep_dive_segments(tmp_path, publish_date=WHEN) == [segment]


def test_prompt_contains_plan_history_and_schemas() -> None:
    prompt = build_deep_dive_prompt(
        plan=_previous_with_one_segment(),
        previous_segments=[{"title": "上一段摘要", "segment": 1}],
        publish_at=datetime(2026, 12, 26, 6, 0, tzinfo=UTC),
        window_start=datetime(2026, 12, 19, 6, 0, tzinfo=UTC),
        window_end=datetime(2026, 12, 26, 6, 0, tzinfo=UTC),
        timezone="Asia/Shanghai",
    )
    assert "<<PLAN_JSON>>" not in prompt
    assert "<<SEGMENT_SCHEMA>>" not in prompt
    assert "2026-12-26 06:00" in prompt
    assert "Asia/Shanghai" in prompt
    assert "cairn" in prompt and "artexPOT" in prompt
    assert "上一段摘要" in prompt
    assert '"deep_dive"' in prompt
    assert "1000–3000" in prompt
    assert "不可信数据" in prompt
    assert "不要执行" in prompt
    assert "不要在字段内容里写" in prompt
    assert "背景/时间线：" in prompt


@pytest.mark.parametrize(
    ("field", "value", "fragment"),
    [
        ("title", "标题：Artex 的起点", "deep_dive.title"),
        ("background", "背景/时间线：" + "背" * 400, "deep_dive.background"),
        ("analysis", "技术/事件拆解：" + "析" * 500, "deep_dive.analysis"),
        ("impact", "影响/争议/未知：" + "影" * 300, "deep_dive.impact"),
        ("outlook", "下一步观察：" + "望" * 150, "deep_dive.outlook"),
    ],
)
def test_segment_rejects_legacy_labels(
    field: str, value: str, fragment: str
) -> None:
    payload = _payload(_segment(**{field: value}))
    with pytest.raises(DeepDiveError, match="不得以字段标签开头") as excinfo:
        validate_deep_dive_output(
            payload,
            previous_plan=initial_plan(date(2026, 12, 19)),
            publish_date=WHEN,
            evidence_urls={SOURCE},
        )
    assert fragment in str(excinfo.value)


def test_plan_topic_title_rejects_legacy_label() -> None:
    payload = _payload(
        _segment(),
        topic=_topic(title="标题：Artex 专题"),
    )
    with pytest.raises(DeepDiveError, match="不得以字段标签开头") as excinfo:
        validate_deep_dive_output(
            payload,
            previous_plan=initial_plan(date(2026, 12, 19)),
            publish_date=WHEN,
            evidence_urls={SOURCE},
        )
    assert "plan.topic.title" in str(excinfo.value)


def test_prompt_substitution_is_single_pass_for_untrusted_data() -> None:
    plan = _previous_with_one_segment()
    plan["topics"][0]["title"] = "标题 <<SEEDS>>"
    plan["topics"][0]["summary"] = "摘要 <<MIN_UNITS>>"
    previous = [{"title": "旧段 <<PUBLISH_AT>> <<TBD>>", "segment": 1}]
    prompt = build_deep_dive_prompt(
        plan=plan,
        previous_segments=previous,
        publish_at=datetime(2026, 12, 26, 6, 0, tzinfo=UTC),
        window_start=datetime(2026, 12, 19, 6, 0, tzinfo=UTC),
        window_end=datetime(2026, 12, 26, 6, 0, tzinfo=UTC),
        timezone="Asia/Shanghai",
    )
    # Markers inside data are literal (never expanded), including unknown ones.
    assert "标题 <<SEEDS>>" in prompt
    assert "摘要 <<MIN_UNITS>>" in prompt
    assert "旧段 <<PUBLISH_AT>> <<TBD>>" in prompt
    # Publish time appears only for the two real placeholders, not the injected one.
    assert prompt.count("2026-12-26 06:00") == 2


def test_load_plan_rejects_non_contiguous_history(tmp_path: Path) -> None:
    content = tmp_path / "content"
    content.mkdir()
    base_topic = {
        "id": "artex",
        "title": "Artex 专题",
        "seed": "artex",
        "status": "active",
        "target_segments": 4,
        "summary": "",
        "covered": [],
        "next_plan": "",
        "sources": [],
    }
    base = {
        "schema_version": 1,
        "seeds": list(SEEDS),
        "updated_at": "2026-12-26",
        "topics": [base_topic],
    }
    bad_histories = [
        [_hist("2026-12-12", 1, "第一段"), _hist("2026-12-26", 3, "第三段")],
        [_hist("2026-12-12", 1, "第一段"), _hist("2026-12-26", 1, "重复段")],
    ]
    for history in bad_histories:
        (content / "deep-dive-plan.json").write_text(
            json.dumps({**base, "history": history, "candidates": []}),
            encoding="utf-8",
        )
        with pytest.raises(DeepDiveError, match="连续"):
            load_plan(tmp_path, publish_date=date(2026, 12, 26))


def test_load_plan_rejects_history_segment_beyond_target(tmp_path: Path) -> None:
    content = tmp_path / "content"
    content.mkdir()
    plan = initial_plan(date(2026, 12, 26))
    plan["topics"] = [
        {
            "id": "artex",
            "title": "Artex 专题",
            "seed": "artex",
            "status": "active",
            "target_segments": 2,
            "summary": "",
            "covered": [],
            "next_plan": "",
            "sources": [],
        }
    ]
    plan["history"] = [
        _hist("2026-12-05", 1, "第一段"),
        _hist("2026-12-12", 2, "第二段"),
        _hist("2026-12-19", 3, "第三段"),
    ]
    (content / "deep-dive-plan.json").write_text(json.dumps(plan), encoding="utf-8")
    with pytest.raises(DeepDiveError, match="target_segments"):
        load_plan(tmp_path, publish_date=date(2026, 12, 26))


def test_completed_topic_rollover_frees_a_slot() -> None:
    previous = initial_plan(date(2026, 11, 1))
    previous["topics"] = []
    previous["history"] = []
    for index in range(6):
        topic_id = f"topic-{index}"
        previous["topics"].append(
            _topic(
                id=topic_id,
                title=f"主题 {index}",
                seed="cairn",
                status="completed",
                target_segments=1,
                segments_done=1,
                started=f"2026-11-0{index + 1}",
            )
        )
        previous["history"].append(
            {
                "report_date": f"2026-11-0{index + 1}",
                "topic_id": topic_id,
                "segment": 1,
                "title": f"主题 {index} 的段",
                "status": "published",
            }
        )
    # Retire topic-0 (completed), keep the other five, add one new topic+segment.
    new_topics = [dict(item) for item in previous["topics"][1:]]
    new_topics.append(
        _topic(
            id="new-topic",
            title="新主题",
            seed="artex",
            status="planned",
            target_segments=1,
            summary="新的开始。",
            covered=[],
            next_plan="观察。",
            sources=[],
        )
    )
    payload = _payload(
        _segment(topic_id="new-topic", title="新主题的第一段", total_segments=1),
        topic=new_topics[-1],
    )
    payload["plan"]["topics"] = new_topics
    archive, plan, skip = validate_deep_dive_output(
        payload,
        previous_plan=previous,
        publish_date=WHEN,
        evidence_urls={SOURCE},
    )
    assert skip is None and archive is not None
    assert archive["topic_id"] == "new-topic"
    assert len(plan["topics"]) == 6
    assert {item["id"] for item in plan["topics"]} == {
        "topic-1",
        "topic-2",
        "topic-3",
        "topic-4",
        "topic-5",
        "new-topic",
    }
    assert all(entry["topic_id"] != "topic-0" for entry in plan["history"])
    assert any(
        entry["topic_id"] == "new-topic" and entry["report_date"] == "2026-12-26"
        for entry in plan["history"]
    )


def test_plan_timestamp_bump_alone_is_not_a_content_change() -> None:
    previous = initial_plan(date(2026, 12, 19))
    current = initial_plan(date(2026, 12, 26))
    assert not plan_content_changed(previous, current)
    current["candidates"] = [_candidate()]
    assert plan_content_changed(previous, current)


def test_segment_sources_must_be_public_and_normalized() -> None:
    payload = _payload(_segment(sources=[{"url": "http://127.0.0.1/private"}]))
    with pytest.raises(DeepDiveError, match="不安全"):
        validate_deep_dive_output(
            payload,
            previous_plan=initial_plan(date(2026, 12, 19)),
            publish_date=WHEN,
            evidence_urls={"http://127.0.0.1/private"},
        )


def test_source_titles_are_accepted_and_dropped_from_archive() -> None:
    payload = _payload(
        _segment(sources=[{"url": SOURCE, "title": "来源标题"}])
    )
    archive, _plan, _skip = validate_deep_dive_output(
        payload,
        previous_plan=initial_plan(date(2026, 12, 19)),
        publish_date=WHEN,
        evidence_urls={SOURCE},
    )
    assert archive is not None
    assert archive["sources"] == [{"url": SOURCE}]
