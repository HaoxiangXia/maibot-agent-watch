"""Markdown 渲染路由、纯文本清洗、暖纸 HTML 及降级投递的回归测试。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import AsyncMock

import builtins
import json
import logging
import re
import tomllib
import pytest

import plugin as monitor
import renderer


def _make_plugin(
    *,
    render_mode: str = "auto",
    max_notice_length: int = 200,
    max_image_length: int = 1700,
    stream_id: str = "stream-1",
    html2png_return: Any = None,
    html2png_side_effect: Any = None,
    hybrid_return: Any = True,
    image_return: Any = True,
    text_return: Any = True,
    napcat_return: Any = None,
) -> monitor.AgentWatchPlugin:
    instance = monitor.create_plugin()
    instance._plugin_config_instance = monitor.AgentWatchConfig(
        notification={
            "notify_user_id": "123456",
            "render_mode": render_mode,
            "max_notice_length": max_notice_length,
            "max_image_length": max_image_length,
        }
    )
    open_session_result: Dict[str, Any] = {"success": bool(stream_id), "stream_id": stream_id}
    html2png_mock = AsyncMock(return_value=html2png_return, side_effect=html2png_side_effect)
    ctx = SimpleNamespace(
        chat=SimpleNamespace(open_session=AsyncMock(return_value=open_session_result)),
        render=SimpleNamespace(html2png=html2png_mock),
        send=SimpleNamespace(
            hybrid=AsyncMock(return_value=hybrid_return),
            image=AsyncMock(return_value=image_return),
            text=AsyncMock(return_value=text_return),
        ),
        api=SimpleNamespace(call=AsyncMock(return_value=napcat_return or {"status": "ok", "retcode": 0})),
    )
    instance._ctx = ctx
    return instance


def _make_notice(
    plugin: monitor.AgentWatchPlugin,
    status: str = "completed",
    content: str = "",
    *,
    source: str = "claude",
    session_id: str = "sess-1234567890",
    errors: Any = None,
    block: Any = None,
    prompt: str = "",
) -> monitor._Notice:
    key = (source, session_id)
    session = monitor._Session(instance="inst-1", instance_start=1, updated=0.0, turn=1, phase="working", prompt=prompt)
    if block is not None:
        session.blocks[block] = (1, True)
    plugin._external_sessions[key] = session
    payload: Dict[str, Any] = {"content": content}
    if errors is not None:
        payload["errors"] = errors
    return monitor._Notice(
        key=key,
        session=session,
        status=status,
        payload=payload,
        turn=1,
        epoch=1,
        block=block,
        generation=plugin._source_generations[source],
        prompt=prompt,
    )


def test_should_render_image_rules() -> None:
    assert not renderer.should_render_image("", "auto")
    assert not renderer.should_render_image("任务已完成，共修改 2 个文件。", "auto")
    assert renderer.should_render_image("短文本", "image")
    assert not renderer.should_render_image("## 标题\n- 列表", "text")
    assert renderer.should_render_image("a" * 201, "auto")
    assert not renderer.should_render_image("a" * 200, "auto")
    assert renderer.should_render_image("## 总结", "auto")
    assert renderer.should_render_image("- 第一项", "auto")
    assert renderer.should_render_image("1. 第一步", "auto")
    assert renderer.should_render_image("> 注意事项", "auto")
    assert renderer.should_render_image("```python\nprint(1)\n```", "auto")
    assert renderer.should_render_image("| a | b |\n| --- | --- |\n| 1 | 2 |", "auto")


def test_markdown_to_plain_text_preserves_identifiers_and_structure() -> None:
    sample = (
        "## 完成总结\n"
        "已修改 `foo_bar_baz.py` 中的 **核心逻辑** 与 _斜体_，参考 [文档](https://example.com)。\n\n"
        "- 第一项\n"
        "- 第二项\n\n"
        "| 文件 | 状态 |\n"
        "| :--- | :---: |\n"
        "| my_file_name.py | 完成 |\n\n"
        "```python\n"
        "def run_job():\n"
        "    return 1\n"
        "```\n\n"
        "> 请确认\n"
    )
    cleaned = renderer.markdown_to_plain_text(sample, 500)
    assert "【完成总结】" in cleaned
    assert "foo_bar_baz.py" in cleaned
    assert "my_file_name.py · 完成" in cleaned
    assert "核心逻辑" in cleaned and "**核心逻辑**" not in cleaned
    assert "斜体" in cleaned
    assert "文档" in cleaned and "https://example.com" not in cleaned
    assert "• 第一项" in cleaned and "• 第二项" in cleaned
    assert "def run_job():" in cleaned and "```" not in cleaned
    assert "｜ 请确认" in cleaned
    assert len(renderer.markdown_to_plain_text("a" * 50, 10)) == 10
    assert renderer.markdown_to_plain_text("hello", 0) == ""


def test_build_paper_html_escapes_and_uses_warm_paper_theme() -> None:
    html = renderer.build_paper_html(
        status="completed",
        status_label="✅ 任务完成",
        source_label="Claude Code",
        session_id="<sess>",
        markdown="## 标题\n\n<script>alert(1)</script>\n\n| A | B |\n| --- | --- |\n| 1 | 2 |",
        prompt="检查 <input>",
        truncated=True,
        max_chars=2000,
        workspace="maibot_agent_watch",
        elapsed_seconds=3906,
        page_index=1,
        total_pages=2,
    )
    assert "#FAF9F5" in html
    assert "#4A7C59" in html
    assert 'id="paper"' in html
    assert "<table>" in html
    assert "<script>alert(1)</script>" not in html
    assert "&lt;sess&gt;" in html
    assert "&lt;input&gt;" in html
    assert "✅" not in html
    assert "前 2 页摘要" in html
    assert "maibot_agent_watch" in html
    assert "第 1 / 2 页" in html
    assert "用时 1 h 05 m 06 s" in html
    assert "meta-subline" not in html
    assert "<span>Paper</span>" not in html

    error_html = renderer.build_paper_html("error", "❌ 任务异常", "Codex", "abc", "boom")
    assert "#B54A35" in error_html
    ask_html = renderer.build_paper_html("ask", "⏳ 等待回答", "OMP", "abc", "continue?")
    assert "#B07D3A" in ask_html


def test_file_links_render_in_html_and_plain_text_while_blocking_xss() -> None:
    md_text = (
        "修改了 [plugin.py](file:///home/xiang/plugin.py#L10-L20)、"
        "[`renderer.py`](file:///home/xiang/renderer.py) 和 "
        "[notes.md](file:///path/with space/notes.md)，"
        "拦截 [evil](javascript:alert(1))。"
    )
    html = renderer.build_paper_html("completed", "✅ 任务完成", "AGY", "abc", md_text)
    assert '<a href="file:///home/xiang/plugin.py#L10-L20">plugin.py</a>' in html
    assert '<a href="file:///home/xiang/renderer.py"><code>renderer.py</code></a>' in html
    assert 'href="file:///path/with%20space/notes.md">notes.md</a>' in html
    assert 'href="javascript:' not in html.lower()
    assert "[plugin.py](file://" not in html

    plain = renderer.markdown_to_plain_text(md_text + " 保留 `[raw](file:///x)`。", 500)
    assert "plugin.py" in plain
    assert "renderer.py" in plain
    assert "notes.md" in plain
    assert "[renderer.py](file://" not in plain
    assert "[raw](file:///x)" in plain


def test_workspace_name_and_format_duration() -> None:
    assert renderer.workspace_name("/home/xiang/Services/MaiBot/plugins/maibot_agent_watch") == "maibot_agent_watch"
    assert renderer.workspace_name("/home/xiang/repo/") == "repo"
    assert renderer.workspace_name("") == ""
    assert renderer.format_duration(3906.9) == "1 h 05 m 06 s"
    assert renderer.format_duration(306) == "5 m 06 s"
    assert renderer.format_duration(6) == "6 s"
    assert renderer.format_duration(0) == "0 s"
    assert renderer.format_duration(None) == ""
    assert renderer.format_duration(-5) == ""


def test_split_markdown_pages_preserves_fences_and_table_headers() -> None:
    code = "```python\n" + "\n".join(f"line_{i} = {i}" for i in range(40)) + "\n```"
    pages, truncated = renderer.split_markdown_pages(code, page_limit=140, max_pages=10)
    assert not truncated and len(pages) >= 3
    for page in pages:
        assert page.startswith("```python\n") and page.endswith("\n```")

    table = "| 文件 | 状态 |\n| --- | --- |\n" + "\n".join(f"| file_{i}.py | 完成 |" for i in range(25))
    t_pages, t_truncated = renderer.split_markdown_pages(table, page_limit=160, max_pages=10)
    assert not t_truncated and len(t_pages) >= 3
    for page in t_pages:
        assert page.startswith("| 文件 | 状态 |\n| --- | --- |")

    huge = "\n\n".join(f"段落 {i}：" + "内容" * 40 for i in range(20))
    capped, was_truncated = renderer.split_markdown_pages(huge, page_limit=200, max_pages=5)
    assert was_truncated and len(capped) == 5


@pytest.mark.asyncio
async def test_multi_page_delivery_and_turn_duration_tracking(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [100.0]
    monkeypatch.setattr(monitor.time, "monotonic", lambda: clock[0])
    plugin = _make_plugin(max_image_length=200, html2png_return={"image_base64": "UEFHRQ=="})
    base = {
        "source": "omp",
        "sessionId": "sess-timer",
        "instanceId": "inst-1",
        "instanceStartedAt": 1,
        "protocolVersion": 3,
        "turnSeq": 1,
        "cwd": "/home/xiang/Services/MaiBot/plugins/maibot_agent_watch",
    }
    plugin._process_frame({**base, "type": "agent_start", "eventSeq": 1})
    clock[0] = 100.0 + 3906.0
    long_content = "\n\n".join(f"## 节 {i}\n" + "长内容" * 45 for i in range(4))
    plugin._process_frame({**base, "type": "agent_end", "eventSeq": 2, "status": "completed", "content": long_content})
    notice = plugin._notices.get_nowait()
    assert notice.elapsed_seconds == pytest.approx(3906.0)
    await plugin._deliver_notice(notice)
    assert plugin.ctx.render.html2png.await_count >= 2
    first_html = plugin.ctx.render.html2png.call_args_list[0].args[0]
    assert "maibot_agent_watch" in first_html
    assert "用时 1 h 05 m 06 s" in first_html
    assert "第 1 /" in first_html
    segments, stream_id = plugin.ctx.send.hybrid.call_args.args
    assert stream_id == "stream-1"
    assert segments[0]["type"] == "text"
    image_segments = [seg for seg in segments if seg["type"] == "image"]
    assert len(image_segments) == plugin.ctx.render.html2png.await_count


@pytest.mark.asyncio
async def test_short_plain_text_skips_render_and_uses_send_text() -> None:
    plugin = _make_plugin(html2png_return={"image_base64": "ZmFrZQ=="})
    notice = _make_notice(plugin, status="completed", content="已完成检查，一切正常。")
    await plugin._deliver_notice(notice)
    plugin.ctx.render.html2png.assert_not_awaited()
    plugin.ctx.send.hybrid.assert_not_awaited()
    plugin.ctx.send.text.assert_awaited_once()
    sent_text = plugin.ctx.send.text.call_args.args[0]
    assert "已完成检查，一切正常。" in sent_text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,kwargs",
    [
        ("completed", {"content": "## 完成\n- 已更新 `plugin.py`"}),
        ("error", {"errors": ["执行失败：\n```bash\npytest failed\n```"]}),
        ("ask", {"content": "请选择方案：\n- A\n- B", "block": ("ask", "b1")}),
        ("approval", {"content": "a" * 220, "block": ("approval", "b2")}),
    ],
)
async def test_auto_mode_renders_all_notification_types_to_hybrid(status: str, kwargs: Dict[str, Any]) -> None:
    plugin = _make_plugin(html2png_return={"success": True, "result": {"image_base64": "SU1B"}})
    notice = _make_notice(plugin, status=status, **kwargs)
    await plugin._deliver_notice(notice)
    plugin.ctx.render.html2png.assert_awaited_once()
    call_kwargs = plugin.ctx.render.html2png.call_args.kwargs
    assert call_kwargs["selector"] == "#paper"
    assert call_kwargs["allow_network"] is False
    plugin.ctx.send.hybrid.assert_awaited_once()
    segments, stream_id = plugin.ctx.send.hybrid.call_args.args
    assert stream_id == "stream-1"
    assert segments[0]["type"] == "text"
    assert segments[1] == {"type": "image", "content": "SU1B"}
    plugin.ctx.send.text.assert_not_awaited()


@pytest.mark.asyncio
async def test_hybrid_failure_falls_back_to_text_then_image() -> None:
    plugin = _make_plugin(html2png_return={"image_base64": "SU1B"}, hybrid_return=False, image_return=True)
    notice = _make_notice(plugin, status="completed", content="## 总结\n正文")
    await plugin._deliver_notice(notice)
    plugin.ctx.send.hybrid.assert_awaited_once()
    plugin.ctx.send.text.assert_awaited_once()
    plugin.ctx.send.image.assert_awaited_once_with("SU1B", "stream-1")


@pytest.mark.asyncio
async def test_render_failure_falls_back_to_cleaned_plain_text() -> None:
    plugin = _make_plugin(html2png_side_effect=RuntimeError("browser crashed"))
    notice = _make_notice(plugin, status="completed", content="## 标题\n- **要点**")
    await plugin._deliver_notice(notice)
    plugin.ctx.render.html2png.assert_awaited_once()
    plugin.ctx.send.hybrid.assert_not_awaited()
    plugin.ctx.send.text.assert_awaited_once()
    sent_text = plugin.ctx.send.text.call_args.args[0]
    assert "【标题】" in sent_text
    assert "• 要点" in sent_text


@pytest.mark.asyncio
async def test_render_modes_zero_length_and_legacy() -> None:
    text_plugin = _make_plugin(render_mode="text", html2png_return={"image_base64": "SU1B"})
    await text_plugin._deliver_notice(_make_notice(text_plugin, content="## 标题\n" + "a" * 300))
    text_plugin.ctx.render.html2png.assert_not_awaited()
    text_plugin.ctx.send.text.assert_awaited_once()

    img_plugin = _make_plugin(render_mode="image", html2png_return={"image_base64": "SU1B"})
    await img_plugin._deliver_notice(_make_notice(img_plugin, content="简短"))
    img_plugin.ctx.render.html2png.assert_awaited_once()
    img_plugin.ctx.send.hybrid.assert_awaited_once()

    zero_plugin = _make_plugin(render_mode="image", max_notice_length=0, html2png_return={"image_base64": "SU1B"})
    await zero_plugin._deliver_notice(_make_notice(zero_plugin, content="## 不应渲染"))
    zero_plugin.ctx.render.html2png.assert_not_awaited()
    zero_plugin.ctx.send.text.assert_awaited_once()

    legacy_plugin = _make_plugin(render_mode="image", html2png_return={"image_base64": "SU1B"})
    await legacy_plugin._deliver_notice(_make_notice(legacy_plugin, status="legacy", content="old"))
    legacy_plugin.ctx.render.html2png.assert_not_awaited()
    legacy_plugin.ctx.send.text.assert_awaited_once()


@pytest.mark.asyncio
async def test_agy_turn_info_uses_user_input_timestamp_and_falls_back(tmp_path: Path) -> None:
    transcript = tmp_path / "transcript.jsonl"
    steps = [
        {"step_index": 10, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-24T08:00:00Z", "content": "start"},
        {"step_index": 11, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-24T08:03:00Z", "content": ""},
        {"step_index": 12, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "created_at": "2026-12-24T08:03:01Z", "content": "exec"},
        {"step_index": 13, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-24T08:05:12Z", "content": "## Done\n- ok"},
    ]
    transcript.write_text("\n".join(json.dumps(step) for step in steps) + "\n", encoding="utf-8")

    plugin = _make_plugin(html2png_return={"image_base64": "QUdZ"})
    notice = _make_notice(plugin, source="agy", status="completed", content="")
    notice.initial_steps = 12
    notice.elapsed_seconds = 3.0  # stale short phase duration
    notice.payload["sessionPath"] = str(transcript)
    await plugin._deliver_notice(notice)
    rendered_html = plugin.ctx.render.html2png.call_args.args[0]
    assert "用时 5 m 12 s" in rendered_html

    # Fallback when USER_INPUT is absent
    no_user = tmp_path / "no_user.jsonl"
    no_user.write_text(json.dumps(steps[3]) + "\n", encoding="utf-8")
    fallback_plugin = _make_plugin(html2png_return={"image_base64": "QUdZ"})
    fallback_notice = _make_notice(fallback_plugin, source="agy", status="completed", content="")
    fallback_notice.initial_steps = 12
    fallback_notice.elapsed_seconds = 42.0
    fallback_notice.payload["sessionPath"] = str(no_user)
    await fallback_plugin._deliver_notice(fallback_notice)
    fallback_html = fallback_plugin.ctx.render.html2png.call_args.args[0]
    assert "用时 42 s" in fallback_html


@pytest.mark.asyncio
async def test_napcat_fallback_sends_text_and_image_segments(monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = _make_plugin(stream_id="", html2png_return={"image_base64": "SU1B"})
    monkeypatch.setattr(plugin, "_resolve_private_stream_id", lambda _uid: None)
    notice = _make_notice(plugin, status="completed", content="## 报告\n- 项 1")
    await plugin._deliver_notice(notice)
    plugin.ctx.api.call.assert_awaited_once()
    action = plugin.ctx.api.call.call_args.args[0]
    params = plugin.ctx.api.call.call_args.kwargs["params"]
    assert action == "adapter.napcat.message.send_private_msg"
    assert params["message"][0]["type"] == "text"
    assert params["message"][1] == {"type": "image", "data": {"file": "base64://SU1B"}}


@pytest.mark.asyncio
async def test_missing_markdown_it_warns_and_falls_back_to_plain_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "markdown_it" or name.startswith("markdown_it."):
            raise ImportError("mock missing markdown_it")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.setattr(renderer, "_warned_missing_markdown_it", False)

    with caplog.at_level(logging.WARNING, logger="maibot.plugins.agent_watch.renderer"):
        assert not renderer.can_render_markdown()
        assert not renderer.can_render_markdown()

    warnings = [record.getMessage() for record in caplog.records if "markdown-it-py" in record.getMessage()]
    assert len(warnings) == 1

    plugin = _make_plugin(html2png_return={"image_base64": "SU1B"})
    notice = _make_notice(plugin, status="completed", content="## 标题\n- **要点**")
    await plugin._deliver_notice(notice)
    plugin.ctx.render.html2png.assert_not_awaited()
    plugin.ctx.send.hybrid.assert_not_awaited()
    plugin.ctx.send.text.assert_awaited_once()
    sent_text = plugin.ctx.send.text.call_args.args[0]
    assert "【标题】" in sent_text
    assert "• 要点" in sent_text


def test_version_consistency_across_repo_files() -> None:
    root = Path(__file__).resolve().parent.parent
    manifest_version = json.loads((root / "_manifest.json").read_text(encoding="utf-8"))["version"]
    default_config_version = monitor.AgentWatchConfig().plugin.config_version
    migrated_config_version = monitor.AgentWatchConfig.model_validate({"plugin": {"config_version": "1.0.0"}}).plugin.config_version
    example_version = tomllib.loads((root / "config.example.toml").read_text(encoding="utf-8"))["plugin"]["config_version"]
    readme_first_line = (root / "README.md").read_text(encoding="utf-8").splitlines()[0]
    readme_match = re.search(r"v(\d+\.\d+\.\d+)\s*$", readme_first_line)
    changelog_text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    changelog_match = re.search(r"^## \[(\d+\.\d+\.\d+)\]", changelog_text, re.MULTILINE)

    assert readme_match is not None, f"README 标题未找到版本号: {readme_first_line}"
    assert changelog_match is not None, "CHANGELOG 未找到首个版本标题"
    assert {
        manifest_version,
        default_config_version,
        migrated_config_version,
        example_version,
        readme_match.group(1),
        changelog_match.group(1),
    } == {manifest_version}
