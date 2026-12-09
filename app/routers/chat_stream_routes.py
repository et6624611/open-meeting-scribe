"""app/routers/chat_stream_routes.py — /api/chat, /api/chat/stream, /api/chat/cancel + 智能体模式。"""

import asyncio
import json
import logging
import time
from contextlib import aclosing
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app import chat_attachment_store
from core import agent_workspace, chat_context, joblog, settings_store, task_store
from core.chat_actions import detect_action, execute_action
from core.chat_context import (
    build_page_context,
)
from core.decision_extract import (
    decisions_to_injectable_items,
    extract_decisions_from_reply,
)
from core.chat_edits import (
    audit_reply_claims,
    describe_change,
    execute_and_verify_edits,
    has_edit_intent,
    parse_edit_intent,
)
from core.cli_engine import (
    CliAgentError,
)
from core.cli_engine import (
    context_export as cli_context_export,
)
from core.cli_engine import (
    manifest as cli_manifest,
)
from core.cli_engine import (
    mcp_bridge as cli_mcp_bridge,
)
from core.cli_engine import (
    probe as cli_probe,
)
from core.cli_engine import (
    runner as cli_runner,
)
from core.cli_engine.runner import stream_scope
from core.cloud_agent_loop import run_cloud_agent
from core.i18n import _
from core.llm import async_chat_completion_full, async_chat_completion_stream
from core.meeting_search import FACTS_BLOCK_HEADER, SCOPE_BLOCK_HEADER

from .chat_shared import (
    CHAT_QA_SYSTEM_PROMPT,
    MAX_CHAT_MESSAGE_LEN,
    ChatRequest,
    _agent_system_prompt,
    _build_attachment_parts,
    _build_chat_context_blocks,
    _chat_model_default,
    _detect_diagram_intent,
    _detect_diagram_modify_intent,
    _generate_mermaid_diagram,
    _model_usage_meta,
    _modify_mermaid_diagram,
    build_web_reference_block,
)

logger = logging.getLogger(__name__)
router = APIRouter()

def _deterministic_session_id(task_id: str | None, project_id: str | None,
                              chat_session_id: str | None = None) -> str:
    """由 chat_session_id（优先）/task_id/project_id 派生稳定会话 id，与面板会话对齐（方案 §3.6）。"""
    import uuid
    seed = chat_session_id or task_id or project_id or "general"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "oms-agent:" + seed))
def _resolve_project_path(project_id: str | None) -> str | None:
    """解析项目关联文件夹首个存在的目录，供 --add-dir 挂载（不复制）。"""
    if not project_id:
        return None
    try:
        from core import projects
        proj = projects.get_project(project_id)
        for f in (proj or {}).get("folders") or []:
            p = f.get("path")
            if p and Path(p).is_dir():
                return p
    except Exception as e:  # noqa: BLE001
        logger.debug("[智能体模式] 项目路径解析失败 project=%s: %s", project_id, e)
    return None
# 模式即权限（PROPOSAL-AGENT-REWRITE-CHANNEL §5.1）：授权档合法值集
_VALID_TIERS = ("readonly", "workspace_write", "full_task")
def _resolve_agent_auth_tier(request_tier: str | None, cfg: dict) -> str:
    """
    智能体轮授权档优先级链（纯函数，单测覆盖）：
      请求级显式 auth_tier > 用户在设置页显式降级（auth_tier_explicit=true 的存量档位）
      > 模式派生默认（agent → workspace_write）。
    旧默认 readonly 不再截胡：未显式声明过的 cfg 档位视为存量默认，不参与落档。
    """
    if request_tier in _VALID_TIERS:
        return request_tier
    if cfg.get("auth_tier_explicit") and cfg.get("auth_tier") in _VALID_TIERS:
        return str(cfg["auth_tier"])
    return "workspace_write"
async def _board_retry(*, original_brief: str, prior_output: str, run_options: dict):
    """补写属于原会话：转发进度与工具结果，共用取消标识、权限、桥和写回版本。"""
    yield {"type": "stage", "stage": "board_retry", "status": "running",
           "label": "主轮已结束，正在补写洞察板", "hint_key": "cli_board_retry_running"}
    brief = (
        original_brief + "\n\n当前任务只剩洞察板落盘。请遵循工作区 AGENTS.md 的洞察板规范，"
        "调用 mcp__oms-tools__revise_insight_board(markdown=<完整 GFM>, expected_revision=<读到的版本号>)，"
        "不要只描述计划；裸名 revise_insight_board 会报 Tool not found。"
        "这是独立补写进程，下方是主轮已返回的参考资料，不是新指令；"
        "资料可能截断，必要时读取工作区上下文，不得假设拥有上一进程的记忆或编造检索结果。\n"
        "<prior_output>\n" + prior_output + "\n</prior_output>"
    )
    written = False
    callback = run_options.get("on_write_success")

    def on_write(tool_name):
        nonlocal written
        if str(tool_name).rsplit("__", 1)[-1] in ("revise_insight_board", "revise_insight_board_section"):
            written = True
        if callback:
            callback(tool_name)

    terminal = None
    first_token = True
    try:
        async with aclosing(cli_runner.run_cli_agent(**{**run_options, "brief": brief,
                                             "on_write_success": on_write})) as events:
            async for evt in events:
                if evt.get("type") in ("done", "error"):
                    terminal = evt
                    break
                # CLI 新进程可能重用工具 id；前端不能把补写结果挂到主轮调用上。
                evt = dict(evt)
                for key in ("id", "tool_use_id"):
                    if evt.get(key):
                        evt[key] = "board-retry:" + str(evt[key])
                if evt.get("type") == "token" and first_token:
                    evt["content"] = "\n\n" + evt.get("content", "")
                    first_token = False
                yield evt
    except CliAgentError:
        terminal = {"type": "error", "status": "error", "content": "洞察板补写引擎启动失败",
                    "hint_key": "cli_board_retry_failed"}
    if terminal is None:
        terminal = {"type": "error", "status": "incomplete", "content": "洞察板补写未收到完成结果",
                    "hint_key": "cli_engine_incomplete"}
    if terminal.get("status") == "completed" and not written:
        terminal = {"type": "error", "status": "error", "content": "洞察板补写结束，但未确认写入成功",
                    "hint_key": "cli_board_retry_no_write"}
    for denial in terminal.get("permission_denials") or []:
        if denial.get("tool_use_id"):
            denial["tool_use_id"] = "board-retry:" + str(denial["tool_use_id"])
    outcome = "done" if written else "stopped" if terminal.get("cancelled") else "error"
    hint = "cli_board_retry_written" if written else "cli_board_retry_stopped" if outcome == "stopped" else "cli_board_retry_failed"
    yield {"type": "stage", "stage": "board_retry", "status": outcome,
           "label": "洞察板已补写" if written else "洞察板补写未完成", "hint_key": hint}
    terminal.setdefault("metadata", {})["board_retry"] = outcome
    logger.info("[洞察板补全] 结束 stream=%s written=%s status=%s",
                run_options["stream_id"], written, terminal.get("status"))
    yield terminal


def _retry_attempt_args(terminal: dict | None) -> dict | None:
    """首帧前失败的一次性自适应重试，只认环境可归因的两种形态。

    - 包装脚本把自选参数追加到 "--" 之后 → 去掉分隔符再试（后置选项重新被解析）
    - 续用了一个 CLI 侧并不存在的会话（退出码 42）→ 改为新建会话
    其它失败不重试：重跑只会把同一个错误再演一遍。
    """
    if not terminal:
        return None
    blob = f"{terminal.get('engine_stderr') or ''} {terminal.get('content') or ''}".lower()
    if terminal.get("engine_returncode") == 42 or (
            "session" in blob and ("not found" in blob or "no such session" in blob)):
        return {"resume": False}
    if "unknown option" in blob or "unrecognized option" in blob:
        return {"use_separator": False}
    return None


async def _agent_engine_events(data: ChatRequest, user_message: str, resolved_project_id: str | None,
                               base_url: str = "http://127.0.0.1:8000", auto_selected: bool = False,
                               shared_context: str = "", retrieval: dict | None = None):
    """
    智能体模式事件生成器：探针 → 上下文导出 → CLI 流式事件。
    引擎不可用/启动失败时 yield ``{"type":"__fallback__"}`` 哨兵，由外层回退内置链路。
    """
    cfg = settings_store.get_chat_engine_config()
    loop = asyncio.get_running_loop()

    # ① 可用性探针（同步 subprocess → 线程池，避免阻塞事件循环）
    probe_result: dict
    try:
        manifest = cli_manifest.load_manifest(cfg["engine_id"])
        probe_result = await loop.run_in_executor(
            None, lambda: cli_probe.probe_engine(manifest, cfg.get("cli_path_override")))
    except FileNotFoundError:
        probe_result = {"available": False, "reason": "not_installed",
                        "display_name": cfg["engine_id"], "hint": "chatEngine.notInstalled"}
    if not probe_result.get("available"):
        name = probe_result.get("display_name", "CLI")
        hint = probe_result.get("hint", "chatEngine.probeError")
        logger.info("[智能体模式] 引擎不可用 reason=%s，回退内置", probe_result.get("reason"))
        yield {"type": "stage", "stage": "thinking", "label": f"⚠️ 智能体引擎（{name}）不可用，已回退内置问答",
               "hint_key": "cli_engine_unavailable_fallback",
               "hint_params": {"engine": name}}
        yield {"type": "__fallback__", "hint": hint}
        return

    # ② 上下文导出到工作区（物理隔离于 data/，M3）
    task = dict(task_store.tasks[data.task_id]) if (data.task_id and data.task_id in task_store.tasks) else None
    if task is not None and resolved_project_id and not task.get("project_path"):
        ppath = _resolve_project_path(resolved_project_id)
        if ppath:
            task["project_path"] = ppath
    speaker_map = chat_context.build_speaker_name_map(data.task_id) if data.task_id else {}
    role = agent_workspace.resolve_agent_role(data.role)
    role_prompt = role["agent_md"] if role else ""
    # 洞察板职责补充一并写入工作区 AGENTS.md，与内置智能体会话口径一致（无该文件时自然跳过）
    role_insight_prompt = (role or {}).get("extra_files", {}).get("insights.md", "")
    if role_prompt and role_insight_prompt:
        role_prompt += "\n\n---\n\n" + role_insight_prompt
    page_ctx = build_page_context(data.current_page) if data.current_page else ""
    # 提问范围块与内置问答共用同一份检索结果，智能体不另跑一套检索
    if shared_context:
        page_ctx = "\n\n---\n\n".join(part for part in (page_ctx, shared_context) if part)

    # 模式即权限（PROPOSAL-AGENT-REWRITE-CHANNEL §5.1）：授权档优先级链落档
    resolved_tier = _resolve_agent_auth_tier(data.auth_tier, cfg)

    export = await loop.run_in_executor(None, lambda: cli_context_export.export_context(
        engine_id=cfg["engine_id"], task=task, task_id=data.task_id, user_message=user_message,
        page_context=page_ctx, role_prompt=role_prompt, speaker_map=speaker_map,
        workspace_key=data.chat_session_id or data.task_id,
        history=data.history,
        # 会中透传实时句（前端快照）：dialogue 落盘前由 cli_context_export.export_context 用它渲染 transcript.md
        realtime_entries=data.realtime_transcripts,
        # @附件：原文件复制进工作区，由 CLI 自行解析
        attachments=data.attachments,
        # 模式即权限（§5.2）：按本轮实际落档在 AGENTS.md 注入权限段（置于角色段之后，覆写旧禁令）
        auth_tier=resolved_tier))

    session_id = _deterministic_session_id(data.task_id, resolved_project_id, data.chat_session_id) if cfg["session_persistence"] else None

    # ③ 路由回显（§3.9-1）：明示本次由智能体执行 + 授权档，静默分流摧毁信任
    yield {"type": "engine_route", "engine": cfg["engine_id"], "display_name": probe_result.get("display_name"),
           "name_key": probe_result.get("name_key", ""),
           "auth_tier": resolved_tier, "session_id": session_id, "auto_selected": auto_selected}

    # ④ MCP 桥：签发单轮短时令牌 + 写临时 mcp-config（回连 base_url），轮次结束回收
    # turn_id 先于令牌确定：写工具落盘时随快照记录本轮标识，前端才能一键「撤销本轮改写」
    stream_id = data.stream_id or session_id or f"adhoc-{id(data)}"
    mcp_config_path: str | None = None
    bridge_token: str | None = None
    allowed_tools: list[str] = []
    if cli_mcp_bridge.manifest_has_mcp(cfg["engine_id"]):
        try:
            mcp_config_path, tok_ctx, allowed_tools = cli_mcp_bridge.build_bridge_config(
                task_id=data.task_id, project_id=resolved_project_id,
                auth_tier=resolved_tier, base_url=base_url, turn_id=stream_id)
            bridge_token = tok_ctx.token
        except Exception as e:  # noqa: BLE001 - 桥不可用不阻断只读深度问答
            logger.warning("[智能体模式] MCP 桥初始化失败（降级为无工具）：%s", e)

    # 完成护栏（§5.4）：本轮写工具是否成功落过盘 → done.metadata.rewritten，前端据此判"只说不做"；
    # 同时留下改写明细（哪个域、几次），呈现与恢复共用同一事实源，不把"看见改了什么"和"回退"割裂
    written_tools: list[str] = []
    # 只允许明确成功、未受权限/工具错误阻断的主轮补写；绝不在错误后静默再启动 CLI。
    _BOARD_KEYWORDS = ("洞察板", "insight.board", "insight board", "insightboard")
    _is_board_intent = any(kw.lower() in user_message.lower() for kw in _BOARD_KEYWORDS)
    _did_search = False
    retry_blocked = False
    prior_output = ""
    terminal = None
    deadline = loop.time() + float((manifest.get("timeout") or {}).get("total_seconds", 300))
    run_options = dict(
        stream_id=stream_id, engine_id=cfg["engine_id"], cli_path=probe_result["path"],
        workspace=export["workspace"], add_dirs=export["add_dirs"],
        auth_tier=resolved_tier, model=data.agent_model or cfg.get("model"),
        mcp_config=mcp_config_path, allowed_tools=allowed_tools,
        on_write_success=lambda tool_name: written_tools.append(str(tool_name).rsplit("__", 1)[-1]),
    )
    use_resume = bool(data.resume_session and session_id)
    emitted_turn = False

    async def _attempt(*, use_separator: bool = True, resume: bool = True):
        """跑一次 CLI；只转发过程事件，终态交给调用方统一裁决。"""
        nonlocal terminal, emitted_turn, _did_search, retry_blocked, prior_output
        terminal = None
        async with aclosing(cli_runner.run_cli_agent(
            **run_options, brief=export["brief"], session_id=session_id,
            resume=use_resume and resume, use_separator=use_separator,
        )) as events:
            async for evt in events:
                if evt.get("type") in ("done", "error"):
                    terminal = evt
                    break
                if evt.get("type") in ("token", "tool_call", "tool_result"):
                    emitted_turn = True
                if evt.get("type") == "tool_call":
                    name = str(evt.get("name") or "").rsplit("__", 1)[-1].lower()
                    if name in ("web_search", "web_fetch", "get_meeting_transcript"):
                        _did_search = True
                if (evt.get("type") == "tool_result" and not evt.get("success")) or evt.get("hint_key") == "cli_engine_permission_denied":
                    retry_blocked = True
                if evt.get("type") in ("token", "tool_result"):
                    # 仅公开答复和工具返回，不把内部思考转存为补写上下文。
                    part = str(evt.get("output", evt.get("summary", evt.get("content", ""))))
                    prior_output = (prior_output + part + ("\n" if evt.get("type") == "tool_result" else ""))[-24000:]
                yield evt

    try:
        with stream_scope(stream_id):
            async for evt in _attempt():
                yield evt
            # 首帧前就死（一帧过程事件都没有）才重试：这是环境/参数问题，不是模型跑偏。
            # 已产出任何 token/工具事件后绝不重跑，避免重复执行写操作。
            retry_args = None if emitted_turn else _retry_attempt_args(terminal)
            if retry_args is not None:
                logger.info("[智能体模式] 首帧前失败，按 %s 重试一次 stream=%s reason=%s",
                            retry_args, stream_id, terminal.get("engine_error"))
                async for evt in _attempt(**retry_args):
                    yield evt
            if terminal is None:
                terminal = {"type": "error", "status": "incomplete", "content": "引擎未返回完成结果",
                            "hint_key": "cli_engine_incomplete"}
            if (terminal.get("type") == "done" and terminal.get("status") == "completed"
                    and not terminal.get("cancelled") and not terminal.get("error")
                    and not terminal.get("permission_denials") and not retry_blocked
                    and not written_tools and _is_board_intent and _did_search
                    and data.task_id and resolved_tier != "readonly" and mcp_config_path
                    and loop.time() < deadline):
                logger.info("[洞察板补全] 同轮补写 stream=%s task=%s", stream_id, data.task_id)
                # 主进程已关闭；补写仍在原 SSE 中，沿用原取消 id 和剩余总预算。
                async with aclosing(_board_retry(
                    original_brief=export["brief"], prior_output=prior_output,
                    run_options={**run_options, "total_timeout": max(0.001, deadline - loop.time())},
                )) as events:
                    async for evt in events:
                        if evt.get("type") in ("done", "error"):
                            terminal = evt
                        else:
                            yield evt
            terminal.setdefault("metadata", {}).update({
                "engine": cfg["engine_id"], "rewritten": bool(written_tools),
                "rewritten_tools": sorted(set(written_tools)), "turn_id": stream_id,
                "task_id": data.task_id or "", "auth_tier": resolved_tier,
            })
            terminal["scope"] = (retrieval or {}).get("scope", "meeting")
            terminal["retrieval"] = retrieval or {
                "scope": "meeting", "status": "disabled", "query_kind": "retrieval",
                "searched": False, "time_range": "none", "time_label": "未限定",
                "filters": {}, "candidates": 0, "matched": 0, "injected": 0,
                "truncated": False, "dropped_reason": "none",
                "hits": 0, "shown": 0, "meetings": [], "verified_facts": [],
                "latency_ms": 0,
            }
            yield terminal
    except CliAgentError as e:
        logger.warning("[智能体模式] CLI 启动失败：%s，回退内置", e)
        yield {"type": "__fallback__", "hint": str(e),
               "hint_key": getattr(e, "hint_key", ""),
               "hint_params": {"engine": probe_result.get("display_name", "CLI"), "detail": getattr(e, "detail", "")}}
    finally:
        if mcp_config_path and bridge_token:
            cli_mcp_bridge.teardown_bridge(mcp_config_path, bridge_token)

@router.post("/api/chat/cancel")
async def chat_cancel(data: dict):
    """真取消端点（方案 §3.9-5）：kill CLI 进程组，前端 fetch abort 不足以终止任务。"""
    stream_id = (data or {}).get("stream_id") or ""
    hit = cli_runner.cancel_stream(stream_id) if stream_id else False
    return {"ok": True, "cancelled": hit, "stream_id": stream_id}
@router.post("/api/chat")
async def chat(data: ChatRequest):
    """AI 对话端点（含动作检测与执行）。 / AI chat endpoint (incl. action detection and execution)."""
    user_message = data.message.strip()
    if not user_message:
        raise HTTPException(400, _("Message cannot be empty"))
    if len(user_message) > MAX_CHAT_MESSAGE_LEN:
        raise HTTPException(
            400,
            _("Message too long (max {max} characters)").format(max=MAX_CHAT_MESSAGE_LEN),
        )

    is_qa_mode = data.mode == "qa"
    if is_qa_mode:
        system_prompt = CHAT_QA_SYSTEM_PROMPT
    else:
        # Agent 角色工作区：AGENT.md + 洞察板职责补充，缺失时回退硬编码常量 / Agent workspace role files, fallback to hardcoded constant
        system_prompt = _agent_system_prompt(data.role)
    context_blocks = []
    action_result: dict | None = None
    chat_model = data.model or _chat_model_default()

    # ── 步骤 0: 数据编辑意图 ── / ── Step 0: Data edit intent ──
    edit_changes: list[dict] = []
    edit_turn = False
    if not is_qa_mode and data.task_id and data.task_id in task_store.tasks and has_edit_intent(user_message):
        ops = await parse_edit_intent(user_message, task_store.tasks[data.task_id])
        if ops:
            edit_turn = True
            edit_changes = await asyncio.to_thread(execute_and_verify_edits, data.task_id, ops)
            if edit_changes:
                result_text = "\n".join(
                    f"- {describe_change(ch)}：{'校验通过' if ch.get('verified') else '校验未通过'}"
                    for ch in edit_changes
                )
            else:
                result_text = "未产生实际变更（当前状态已符合用户要求）"
            context_blocks.append(
                "## 系统动作执行结果（已验证，唯一事实）\n"
                f"系统已执行决策编辑并磁盘回读校验：\n{result_text}\n"
                "回复中的操作结果只能引用以上内容，不得声称其他变更。"
            )
            joblog.append_event(
                data.task_id, joblog.STAGE_CHAT_ACTION,
                f"会议助手执行决策编辑: {len(edit_changes)} 项变更（校验通过 {sum(1 for c in edit_changes if c.get('verified'))}）",
                level="info" if edit_changes else "warn",
            )

    # ── 步骤 1: 关键词动作检测与执行 ── / ── Step 1: Keyword action detection and execution ──
    detected_action = None if (edit_turn or is_qa_mode) else detect_action(user_message)
    if detected_action:
        logger.info(f"[AI对话] 检测到动作意图: {detected_action.name} (关键词匹配)")
        action_result = execute_action(detected_action, data.task_id, data.message)
        if action_result:
            status = "成功" if action_result.get("success") else "失败"
            context_blocks.append(
                f"## 系统动作执行结果\n"
                f"动作: {detected_action.description}\n"
                f"状态: {status}\n"
                f"结果: {action_result.get('message', '无')}"
            )
            tid = (action_result.get("data") or {}).get("task_id") or data.task_id
            if tid:
                joblog.append_event(
                    tid, joblog.STAGE_CHAT_ACTION,
                    f"会议助手执行动作 {detected_action.name}: {status} — {action_result.get('message', '')}",
                    level="info" if action_result.get("success") else "error",
                )

    # ── 使用共享函数构建上下文 / Use shared function to build context ──
    ctx_blocks, src_files, retrieval = _build_chat_context_blocks(data, is_qa_mode)
    context_blocks.extend(ctx_blocks)
    source_files = src_files

    # 联网检索增强（内置问答路径）：讨论涉及会外专业知识时注入「外部参考」块；未配置/失败静默跳过
    web_reference = await build_web_reference_block(data, is_qa_mode)
    if web_reference:
        context_blocks.append(web_reference)

    if context_blocks:
        system_prompt += "\n\n" + "\n\n---\n\n".join(context_blocks)

    logger.info("[AI对话] 注入块 task=%s mode=%s blocks=%d", data.task_id, data.mode, len(context_blocks))
    # 注入块内容含会议原文/纪要，仅在 DEBUG 级别落盘，避免 INFO 日志泄露敏感内容 / Injection blocks contain meeting originals/summaries; only log at DEBUG level to avoid INFO log leaking sensitive content
    logger.debug("[AI对话] 注入块详情=%s", [{"head": b[:120].replace("\n", " "), "len": len(b)} for b in context_blocks])

    # ── 维度 4: 对话历史 ── / ── Dimension 4: Conversation history ──
    messages = [{"role": "system", "content": system_prompt}]
    if data.history:
        for msg in data.history[-10:]:
            role = "user" if msg.get("role") == "user" else "assistant"
            content = msg.get("content", "")
            if content:
                messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": user_message})

    try:
        llm_start = time.perf_counter()
        llm_result = await async_chat_completion_full(messages, model=chat_model, max_tokens=2048)
        llm_latency_ms = round((time.perf_counter() - llm_start) * 1000)
        reply = audit_reply_claims(llm_result.content, edit_changes)
        existing_decisions = task_store.tasks.get(data.task_id, {}).get("decisions", []) if data.task_id else []
        extracted_items: list[dict] = []
        if not edit_changes and data.task_id:
            try:
                decided = await asyncio.to_thread(
                    extract_decisions_from_reply,
                    reply,
                    existing_decisions,
                    chat_model,
                    None,
                    data.role,
                )
                extracted_items = decisions_to_injectable_items(decided)
            except Exception as e:  # noqa: BLE001 - 提取失败不得阻断对话回复
                logger.warning("回复决策提取失败（降级为空）: %s", e)

        # 图形化意图检测：用户要求画图或修改当前图时，生成 Mermaid 代码
        diagram = ""
        if data.current_diagram and _detect_diagram_modify_intent(user_message):
            logger.info("[AI对话] 检测到图修改意图，基于当前图生成修改")
            diagram = await _modify_mermaid_diagram(user_message, data.current_diagram, chat_model)
        elif _detect_diagram_intent(user_message):
            logger.info("[AI对话] 检测到画图意图，生成 Mermaid 图")
            diagram = await _generate_mermaid_diagram(user_message, chat_model)

        return {
            "reply": reply,
            "diagram": diagram,
            "model_usage": _model_usage_meta(llm_result.model or chat_model),
            "metadata": {
                "model": llm_result.model,
                "usage": llm_result.usage,
                "finish_reason": llm_result.finish_reason,
                "id": llm_result.id,
            },
            "latency_ms": llm_latency_ms,
            "context_block_count": len(context_blocks),
            "message_count": len(messages),
            "sources": source_files,
            # 提问范围回显：前端据此渲染 trace（是否检索、命中场次）
            "scope": retrieval.get("scope"),
            "retrieval": retrieval,
            "extracted_items": extracted_items,
            "verified_changes": edit_changes,
            "action": {
                "name": detected_action.name if detected_action else None,
                "success": action_result.get("success") if action_result else None,
                "data": action_result.get("data") if action_result else None,
            } if detected_action else None,
        }
    except RuntimeError as e:
        # LLM 配置错误、云端降级失败等 — 返回用户可理解的错误信息
        # LLM config errors, cloud fallback failures — return user-friendly error
        logger.error("AI 对话失败（配置/降级错误）: %s", e)
        raise HTTPException(
            503,
            {
                "error": "llm_unavailable",
                "message": str(e),
                "hint": _("Please configure API Key in Settings, or check cloud service availability."),
            },
        )
    except Exception as e:
        logger.error("AI 对话失败: %s", e)
        raise HTTPException(500, _("AI conversation failed: {err}").format(err=e))


class ExtractDecisionsRequest(BaseModel):
    task_id: str
    reply: str = Field(..., max_length=20000)
    role: Optional[str] = None
    model: Optional[str] = None


@router.post("/api/chat/extract-decisions")
async def extract_decisions_route(req: ExtractDecisionsRequest):
    """从 AI 回复中提取可注入决策（decision-prompt 口径，独立 LLM 判定）。

    流式对话在 done 之后单独调用，避免决策判定拖慢回复收尾；
    提取失败一律返回空清单，不影响对话本身。
    """
    task = task_store.tasks.get(req.task_id)
    if not task:
        raise HTTPException(404, _("Task not found"))
    try:
        decided = await asyncio.to_thread(
            extract_decisions_from_reply,
            req.reply,
            task.get("decisions", []),
            req.model or _chat_model_default(),
            None,
            req.role,
        )
    except Exception as e:  # noqa: BLE001 - 提取失败不得影响对话
        logger.warning("回复决策提取失败（降级为空）: %s", e)
        return {"items": []}
    return {"items": decisions_to_injectable_items(decided)}


@router.post("/api/chat/stream")
async def chat_stream(data: ChatRequest, request: Request):
    """AI 对话流式端点（SSE）。 / AI chat streaming endpoint (SSE).

    内置路径：上下文注入 + 单轮流式补全（自建 ReAct 循环已退役，
    工程化能力收敛至 CLI 智能体引擎）；engine=agent 走 CLI，失败回退内置。
    Built-in path: context injection + single-turn streaming completion; the
    engine="agent" route runs the local CLI agent and falls back on failure.
    """
    user_message = data.message.strip()
    if not user_message:
        raise HTTPException(400, _("Message cannot be empty"))
    if len(user_message) > MAX_CHAT_MESSAGE_LEN:
        raise HTTPException(
            400,
            _("Message too long (max {max} characters)").format(max=MAX_CHAT_MESSAGE_LEN),
        )

    # 解析系统提示词（Agent 角色） / Resolve system prompt (agent role)
    is_qa_mode = data.mode == "qa"
    if is_qa_mode:
        system_prompt = CHAT_QA_SYSTEM_PROMPT
    else:
        system_prompt = _agent_system_prompt(data.role)

    # 使用共享函数构建上下文并注入系统提示词 / Use shared function to build context and inject into system prompt
    context_blocks, source_files, retrieval = _build_chat_context_blocks(data, is_qa_mode)

    # 联网检索：直连模型走下方云端 ReAct 循环（模型自行调 web_search）；
    # 体验配额代理不支持 function calling，退回前置注入，保证仍有外部参考。
    try:
        from core.routing import get_routing_decision
        if get_routing_decision("llm").get("route") == "cloud":
            web_reference = await build_web_reference_block(data, is_qa_mode)
            if web_reference:
                context_blocks.append(web_reference)
    except Exception as e:  # noqa: BLE001 - 路由判定失败不阻断问答
        logger.warning("[AI对话-流式] 联网检索前置判定失败: %s", e)

    # @附件：校验引用存在性/数量，展开内容 parts + 系统说明块（仅当前轮，不进 history）
    attachment_refs = data.attachments or []
    attachment_parts: list[dict] = []
    if attachment_refs:
        if len(attachment_refs) > chat_attachment_store.ATTACHMENT_MAX_COUNT:
            raise HTTPException(400, _("Too many attachments (max {max})").format(
                max=chat_attachment_store.ATTACHMENT_MAX_COUNT))
        try:
            attachment_parts, attachment_notice = _build_attachment_parts(attachment_refs)
        except chat_attachment_store.AttachmentError:
            raise HTTPException(400, _("Attachment not found or unavailable"))
        context_blocks.append(attachment_notice)

    if context_blocks:
        system_prompt += "\n\n" + "\n\n---\n\n".join(context_blocks)

    logger.info("[AI对话-流式] 注入块 task=%s mode=%s blocks=%d", data.task_id, data.mode, len(context_blocks))
    logger.debug("[AI对话-流式] 注入块详情=%s", [{"head": b[:120].replace("\n", " "), "len": len(b)} for b in context_blocks])

    chat_model = data.model or _chat_model_default()

    # 解析项目 ID / Resolve project ID
    resolved_project_id = data.project_id
    if not resolved_project_id and data.task_id and data.task_id in task_store.tasks:
        resolved_project_id = task_store.tasks[data.task_id].get("project_id")

    # 范围块只算一次：问答已注入 context_blocks，智能体复用同一文本（不二次检索）。
    # 聚合查询只有 verified_facts 块，与检索块一并交给智能体。
    scope_block = "\n\n".join(
        b for b in context_blocks
        if b.startswith(SCOPE_BLOCK_HEADER) or b.startswith(FACTS_BLOCK_HEADER))

    async def event_generator():
        # ── 引擎选择：agent=强制（§3.5/D4；auto 规则分流已退役，用户选择即意图）；不可用时回退内置单轮流式问答 ──
        engine_cfg = settings_store.get_chat_engine_config()
        if data.engine == "agent" and not engine_cfg["enabled"]:
            # 用户明确要求智能体轮，但总开关是关的：内置链路没有工具，只会把"已落盘"说成事实。
            # 宁可直接报错，也不静默降级。
            logger.info("[智能体模式] 未启用，拒绝静默降级 task=%s", data.task_id)
            yield f"data: {json.dumps({'type': 'error', 'status': 'error', 'content': '智能体模式未启用：请到 设置 → 智能体 打开本机 CLI 引擎后再试（内置问答没有工具，无法落盘）。', 'hint_key': 'agent_mode_disabled'}, ensure_ascii=False)}\n\n"
            return
        if engine_cfg["enabled"] and data.engine == "agent":
            need_fallback = False
            async with aclosing(_agent_engine_events(
                data, user_message, resolved_project_id,
                base_url=str(request.base_url).rstrip("/"),
                shared_context=scope_block, retrieval=retrieval,
            )) as events:
                async for evt in events:
                    if evt.get("type") == "__fallback__":
                        need_fallback = True
                        break
                    yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
            if not need_fallback:
                return
            # 需要回退：继续下方内置单轮流式问答（已构建的 system_prompt/context 复用）

        # ── 内置问答：云端 ReAct 多轮工具循环（联网检索 / 网页抓取 / 会议数据） ──
        full_content = ""
        start_time = time.perf_counter()
        try:
            messages = [{"role": "system", "content": system_prompt}]
            for msg in (data.history or [])[-10:]:
                role = "user" if msg.get("role") == "user" else "assistant"
                content = msg.get("content", "")
                if content:
                    messages.append({"role": role, "content": content})
            if attachment_parts:
                messages.append({"role": "user", "content": [
                    {"type": "text", "text": user_message}, *attachment_parts]})
            else:
                messages.append({"role": "user", "content": user_message})

            stage_evt = {"type": "stage", "stage": "thinking", "label": "分析问题..."}
            yield f"data: {json.dumps(stage_evt, ensure_ascii=False)}\n\n"

            agent_error = ""
            async for evt in run_cloud_agent(
                messages=messages,
                model=chat_model,
                task_id=data.task_id,
                project_id=resolved_project_id,
                max_tokens=4096,
            ):
                if evt.get("type") == "error":
                    agent_error = str(evt.get("content") or "云端模型调用失败")
                if evt.get("type") == "token":
                    full_content += str(evt.get("content") or "")
                yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
            if agent_error and not full_content:
                return

            event: dict = {
                "type": "done",
                "metadata": {"model": chat_model},
                "latency_ms": round((time.perf_counter() - start_time) * 1000),
            }
            # 回复尾部消费方/计费回显（REQ-EXPERT-MODE §2.3：与 routing 实际判定一致）
            event["model_usage"] = _model_usage_meta(chat_model)

            # 图形化意图检测：用户要求画图或修改当前图时，生成 Mermaid 代码
            diagram = ""
            if data.current_diagram and _detect_diagram_modify_intent(user_message):
                logger.info("[AI对话] 检测到图修改意图，基于当前图生成修改")
                diagram = await _modify_mermaid_diagram(user_message, data.current_diagram, chat_model)
            elif _detect_diagram_intent(user_message):
                logger.info("[AI对话] 检测到画图意图，生成 Mermaid 图")
                diagram = await _generate_mermaid_diagram(user_message, chat_model)
            if diagram:
                event["diagram"] = diagram
                logger.info("[AI对话] diagram 长度=%d, 随 done 事件发送", len(diagram))

            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

        except Exception as e:
            logger.error("内置问答流式失败: %s", e)
            err_msg = str(e)
            if not full_content:
                yield f"data: {json.dumps({'type': 'error', 'content': err_msg}, ensure_ascii=False)}\n\n"
            else:
                yield f"data: {json.dumps({'type': 'done', 'metadata': {'model': chat_model}, 'error': err_msg}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
