#此文件实现配置文件读取和保存功能（多 provider）
import copy
import json
import os
import re
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from core import policy
from core.log import get_logger, init as init_logging
from core.plugin_system.defaults import DEFAULT_DISABLED_PLUGINS

_ROOT = Path(__file__).resolve().parent.parent

log = get_logger("config")
DEFAULT_CONFIG_PATH = _ROOT / "data" / "config.json"
THEME_DIR = _ROOT / "data" / "theme"
SAVE_LOCK = threading.Lock()


def default_config() -> dict:
    """内置默认配置：多 provider，model_name = provider_id-model_id
    providers[].advanced 为提供商级请求高级设置（设置页「提供商」标签折叠区）：
    send_temperature 勾选后请求才携带 temperature（默认不携带）；thinking_enabled
    true/false 强制开关思考，null=跟随模型档位；thinking_effort ""=跟随，
    none/low/medium/high/xhigh/max 覆盖模型档位。thinking_effort_field和thinking_enabled_field 可自定义出站 JSON 的强度/开关键名，空使用默认键名。"""
    return {
        "providers": [
            {
                "provider_id": "deepseek",
                "name": "DeepSeek",
                "api_key": "",
                "base_url": "https://api.deepseek.com",
                "default_model_id": "deepseek-flash",
                "temperature": 1.0,
                "balance_url": "https://api.deepseek.com/user/balance",
                "models": [
                    {
                        "model_id": "deepseek-flash",
                        "context_window": 1000000,
                        "max_tokens": 384000,
                        "temperature": 1.0,
                        "modalities": ["text"],
                        "thinking_effort": "high",
                    },
                    {
                        "model_id": "deepseek-v4-pro",
                        "context_window": 1000000,
                        "max_tokens": 384000,
                        "temperature": 1.0,
                        "modalities": ["text"],
                        "thinking_effort": "high",
                    },
                ],
            }
        ],
        "active_provider_id": "deepseek",
        "active_model_id": "deepseek-flash",
        # 特定功能默认模型：model_name = provider_id-model_id
        "task_models": {
            "plan": "deepseek-deepseek-flash",
            "code": "deepseek-deepseek-flash",
            "review": "deepseek-deepseek-flash",
        },
        "prompt": {
            "dir": "core/prompts",
            "system_files": ["system_prompt.md"],
            "plan_files": ["plan.md"],
            # 提示词库：system_prompt_dir 下 *.md（整文件=core 段系统提示词，支持 ^{var}^ 占位符）；
            # active_system_prompt 为文件名去后缀，空=内置模板，切换后下一回合重新注入
            "system_prompt_dir": "data/system_prompt",
            "active_system_prompt": "",
        },
        "system": {"font_size": 16},
        "security": {"delete_guard": True, "strict_delete_guard": True},
        "ui": {
            "theme": "dark",
            "mode": "auto",
            "logo": True,
            "render_mode": "inline",
            "send": "ctrl+enter",
            "newline": "shift+enter",
            "switch_focus": "tab",
            "switch_mode": "shift+tab",
            "expand": ["right", "l"],
            "collapse": ["left", "h"],
            "toggle_fold": ["enter", "space"],
            "scroll_up": ["pageup"],
            "scroll_down": ["pagedown"],
            "complete": "tab",
            "collapse_done_steps": True,
            "scroll_v0": 1.0,
            "scroll_hold_ms": 150,
            "scroll_max_step": 20,
            "tip_interval": 5,
        },
        # stream: 流式输出开关；首个 chunk 前失败自动回落非流式，
        # 已收 chunk 后失败不回落不重试（内容已上屏）；false 完全走整段路径
        "llm": {
            "retry_times": 3, "retry_delay": 1.0, "stream": True, "request_timeout": 180,
            "reasoning_replay_default": "strip",
        },#防止通通超市
        "log": {
            "level": "info",
            "modules": {},
            "console": False,
            "days_to_keep": 30,
        },
        "memory": {
            "longterm_path": "data/memory.json",
            "longterm_dir": "data/memory",
            "auto_compress": True,
            "compress_threshold": 0.85,
            # 压缩保留尾段 token 预算（最近轮次原文不压缩，按轮次边界切尾，至少保留最后一轮）
            "compress_keep_recent_tokens": 16384,
            # 摘要硬上限 token，超限则放弃本次压缩
            "compress_summary_max_tokens": 64000,
            # 摘要软目标占旧段 token 的比例（提示词内的目标字数由程序计算）
            "compress_summary_ratio": 0.06,
            # 压缩后的目标水位占可用输入预算的比例；尾段预算同时受 compress_keep_recent_tokens 限制
            "compress_target_ratio": 0.45,
            # 分级压缩触发水位：L1 轻微清理=批量剥离最老未保护工具结果；L2 部分压缩=最老一半轮次增量压缩为追加摘要；L3 全量压缩=压缩到目标水位
            "compress_light_ratio": 0.55,
            "compress_partial_ratio": 0.70,
            # 部分压缩每次压缩最老轮次的比例
            "compress_partial_oldest_fraction": 0.5,
        },
        # 上下文管理(core/toolstore.py + memory.finalize_turn):
        # tool_whitelist 内的白名单工具调用历史有更长的生命周期，当白名单工具调用累计到达一定 token 时
        # 最老的工具调用历史仍会被剥离；被剥离的调用历史写盘保存。白名单外的工具在回合内轻压缩和
        # 回合末整理时被剥离。工具剥离后保留 description、调用 id、结果摘要与落盘指针。
        "context": {
            "tool_whitelist": [
                "write_plan",
                "update_plan",
                "generate_steps",
                "update_step_status",
                "read_memory",
                "rag_search",
                "read",
                "write",
                "edit_file",
                "task",
            ],
            "whitelist_budget_tokens": 32768,
            "inline_limit_tokens": 4096,
            "large_tools": ["read", "search", "write", "edit_file", "load_skill", "webfetch"],
            "inline_limit_tokens_large": 4096,
            "inline_limit_tokens_read": 8192,
            "persist_dir": "data/toolcalls",
            "strip_keep_recent": 6,
            # 上下文优化模式：0=standard（历史字节冻结，仅在压缩分级处稀疏批量清理，缓存友好）
            # 1=aggressive（回合末滑动窗口剥离，原默认行为）2=extreme（每次请求前完整整理，原激进模式）
            "aggressive_optimization": 0,
            "aggressive_keep_tool_rounds": 12,
            # 回合中维护（memory.mid_turn_maintenance）：每次 LLM 请求前剥离保护集外的旧工具输出；保护口径独立于回合末
            "mid_turn_maintenance": True,
            "mid_turn_keep_tool_rounds": 12,
            "mid_turn_keep_reads_per_file": 3,
            # 回合中思考滑窗：只保留最近 N 条 assistant 思考出站，更旧的打 thinking_stripped 标仅留档（原文不删，回合末仍全量剥离）；0=关闭本项
            "mid_turn_keep_thinking_rounds": 3,
            # 请求预算安全余量：完整请求（系统提示/工具定义/记忆/历史）与模型窗口之间保留的 token
            "request_safety_tokens": 2048,
            # 工具结果折叠后保留的证据摘要字符数（头尾各取一部分）；0=只留指针
            "strip_digest_chars": 200,
            # 激进模式下每个文件最多保留多少个不同读取范围的记录（同范围只保留最新一次）
            "aggressive_keep_reads_per_file": 3,
            # 全会话最多保留几张图片读取原图（两种模式、回合中/回合末均生效；0=不保护，超龄即剥）
            "keep_recent_images": 3,
            # 工具结果被剥离时，同步把对应调用参数里的大段字符串（write.content 等）换成占位；0=关闭
            "strip_call_args_min_chars": 512,
            # 读图前把长边缩到该像素（需 Pillow，缺失则原样发送）；0=不缩放
            "image_max_edge": 1568,
            # read 工具读取音频的单文件大小上限（MB）
            "audio_max_mb": 12,
            # 单张图片的 token 估算（影响压缩触发与白名单预算，宁高勿低）
            "image_token_estimate": 1600,
            # 单段音频的 token 估算（时长未知，按常数计价）
            "audio_token_estimate": 3000,
            # 完整请求超压缩阈值时，压缩前先驱逐受保护的大消息（最近一个工具轮除外）
            "evict_protected_overflow": True,
        },
        #技能加载系统（core/skills.py + tools.load_skill），参考了helloAgent和qwen code的实现
        "skills": {
            "enabled": True,
            "dir": "data/skills",
            "metadata_budget_tokens": 1024,
        },
        "command_plugins": ["data/commands"],
        # 插件系统（core/plugins.py）：dir 下 <id>/plugin.json + main.py，双层目录
        # （项目级 {workspace}/.bawcode/plugins 同名覆盖全局）。插件可注册 hooks/commands/tools/skills/上下文补充；
        # enabled=false 全局关闭；disable 按 id 禁用单个插件（/plugin disable 写入）。
        # plugins_config.<id> 为插件私有配置（插件经 ctx.settings 读取，宿主不解释其内容）。
        # 插件目录可带 requirements.txt 声明独有依赖：启用插件缺依赖时后台 pip 补装
        # （TUI 底部显示进度，不阻塞使用）；auto_install_deps=false 时只检查不安装。
        # disable 缺省为内置非必要插件清单：禁用插件不装载、也不检查/安装依赖。
        "plugins": {
            "enabled": True,
            "dir": "data/plugins",
            "disable": list(DEFAULT_DISABLED_PLUGINS),
            "auto_install_deps": True,
        },
        "plugins_config": {},
        # 外置工作流（core/workflow.py）：节点=Agent 的可自定义执行流程。enabled=false（默认）
        # 时用户直接与 LLM 对话；/workflow <名称> 待命后下一条消息按节点链跑一轮；
        # Agent 经 workflow 工具派发（mode=background 后台并行实例 / foreground 阻塞执行整链）。
        # 节点引用内置 Agent（understand/analyze/plan/execute/review/llm，旧 type 字段兼容）
        # 或 data/agents/ 自定义角色（id/系统提示词/模型/任务提示词）；system_prompt/skill
        # 为注入节点。加载失败回退内置默认工作流。
        # 编辑器 gui/workflow_editor.py（/workflow edit）；WebUI 可编排预定义工作流与角色。
        # max_rounds >0 时覆盖工作流 execute/agent 节点的 max_rounds（0=用节点值）；
        # spin_kill_count：空转熔断器计数上限（core/tools.SpinGuard）——重复输出出现才开始计数、
        # 整轮全新结果清零，计满即终止回合；未计满期间续期不设次数上限；
        # max_total_rounds：可选兜底保险丝——>0 时封顶续期总量（0/未配置 = 不启用）；
        # handoff_char_cap：节点间交接摘要总字符上限（独立上下文交接的唯一纽带）。
        "workflow": {
            "enabled": False,
            "dir": "data/workflows",
            "active": "default",
            "max_rounds": 0,
            "spin_kill_count": 12,
            "handoff_char_cap": 4000,
        },
        # 子代理系统（core/subagent.py）：task 工具派发独立上下文子代理，
        # query_subagent 查询其工作过程。enabled=false 不注册工具（模型侧不可见）。
        # 全程轨迹落盘 dir/{project_id}/{session_id}/{id}.json；角色=系统提示词
        # persona（agents_dir 下 <role>.json，内置 universal），模型经角色 model
        # 字段指定；工具权限跟随主代理当前访问模式，子代理无确认通道、可申请提权。
        # max_rounds 单次派发轮次上限（配合 workflow.spin_kill_count 空转计数：
        # 重复输出才计数、全新结果清零，计满终止）；result_char_cap 结果摘要字符上限；
        # query_default_rounds 查询默认轮数；max_concurrent 同轮并行派发上限（超出排队等槽）。
        # context_fold_ratio：子代理请求达到模型窗口该比例时折叠旧工具输出；
        # context_fold_keep_rounds：折叠时最近 N 个工具轮保持原文。
        "subagent": {
            "enabled": True,
            "dir": "data/subagents",
            "agents_dir": "data/agents",
            "max_rounds": 20,
            "result_char_cap": 3200,
            "query_default_rounds": 3,
            "max_concurrent": 3,
            "context_fold_ratio": 0.85,
            "context_fold_keep_rounds": 4,
            "context_fold_digest_chars": 240,
        },
        # 工具执行层（core/tools.py）：
        # max_timeout 为模型传入 timeout 参数的钳制上限（execute_command/run_program），防止极端取值；
        # ask_user_timeout 为询问用户弹框的自动超时开关（bool，开启固定 5 分钟；数字配置 >0 视为开）；
        # default_shell 为 execute_command 默认执行器 core/shells.py：cmd/git_bash/powershell，
        # 执行时可用 shell 参数单次覆盖，执行器未安装直接报错不静默切换。
        # deferred_loading 为工具分级加载总开关（core/toolsearch.py）：低频内置工具与 MCP 工具定义不随请求携带，
        # 经 tool_search 按需激活；deferred_tools 覆盖内置延迟名单，defer_mcp 控制 MCP 是否延迟，max_search_results 为单次激活上限。
        # parallel 为同轮只读工具并发执行开关（core/parallel.py），max_parallel 为并发上限，parallel_tools 覆盖可并行名单。
        "tools": {
            "max_timeout": 1200,
            "ask_user_timeout": True,
            "default_shell": "cmd",
            "deferred_loading": True,
            "defer_mcp": True,
            "max_search_results": 5,
            "parallel": True,
            "max_parallel": 6,
        },
        # MCP 客户端（core/mcp.py）：把外部 MCP 服务器的工具桥接进本机工具循环。
        # enabled=false 不连接不注册（模型侧完全不可见）。servers 每项：stdio 用
        # command/args/env/cwd；远程用 url + headers（transport=http|sse，留空自动
        # 推断：/sse 结尾走 sse，其余 streamable HTTP）。timeout 单条调用超时秒数
        # （0 用全局 call_timeout）；include/exclude_tools 按原始工具名过滤。
        # 注册名 mcp__<服务器>__<工具>（超长/非法字符自动规范化加哈希后缀）；
        # 权限默认逐次确认，「始终允许」指纹不含参数（mcp|<server>|<tool>）。
        "mcp": {
            "enabled": False,
            "servers": {},
            "discovery_timeout_stdio": 30,
            "discovery_timeout_http": 5,
            "call_timeout": 600,
            "auto_reconnect": True,
        },
        # 回合快照与回收站（core/snapshot.py）：write/edit_file/delete_file
        # 改动前留底原始字节，回合末落盘 data/snapshots/{project}/{session}/{序号}/，
        # /undo 校验 md5 后字节级还原（用户事后改过的文件跳过）；回合开始轻量清单
        # （不含内容）回合末对账，execute_command 等绕过写入工具的改动仅列出无法还原。
        # trash_dir 项目回收站：delete_file 移入、/clear-trash 真正清空。
        # inventory_max_files 清单文件数上限（0=禁用对账；超限本回合放弃对账）。
        # inventory_max_seconds 单次扫描时间预算（0=不限时），超时只放弃外部改动对账，
        # 不影响编辑快照；默认 32 秒，兼顾大仓库完整对账与回合末等待上限。
        "snapshot": {
            "enabled": True,
            "dir": "data/snapshots",
            "trash_dir": "data/trash",
            "max_turns": 10,
            "max_file_bytes": 20971520,
            "inventory_max_files": 50000,
            "inventory_max_seconds": 32.0,
        },
        # 核心功能外部 API（UI/改配置不挂接口）
        "external_apis": {
            "prompt_refine": None,
            "plan_generate": None,
            "plan_confirm": None,
            "step_generate": None,
            "step_update": None,
            "memory_write": None,
            "memory_read": None,
            "computer_use": None,
            "llm_request": None,
            "tool_confirm": None,
        },
    }


def _deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def make_model_name(provider_id: str, model_id: str) -> str:
    """对外 model_name：provider_id-model_id"""
    return f"{provider_id}-{model_id}"


def normalize_base_url(url: str) -> str:
    """规范化 OpenAI 兼容 base_url。

    - 自动补全 http(s):// 协议前缀（默认 https）
    - 去掉尾部斜杠
    - 去掉重复的 /v1 后缀（如 /v1/v1）
    - 缺少 /v1 时自动拼接，最终以 /v1 结尾
    识别格式示例：api.deepseek.com/v1、https://api.deepseek.com
    """
    text = (url or "").strip()
    if not text:
        return ""
    if text.startswith("//"):
        text = "https:" + text
    elif not text.startswith(("http://", "https://")):
        text = "https://" + text
    while text.endswith("/"):
        text = text[:-1]
    # 去掉路径末尾重复的 /v1（大小写不敏感）
    while len(text) > 3 and text.lower().endswith("/v1"):
        text = text[:-3]
        while text.endswith("/"):
            text = text[:-1]
    return text + "/v1"


# 模型/系统枚举（设置页 ←→ 切换）
MODALITY_OPTIONS = ["text", "vision", "audio", "video", "embedding"]
THINKING_OPTIONS = ["none", "low", "medium", "high", "xhigh", "max"]
# 思考历史回放档位：verbatim=按原字段名回传（默认，DeepSeek tools 场景必需）、
# merge=并回正文（旧行为）、strip=不出站；模型条目/提供商 advanced.reasoning_replay 覆盖
REASONING_REPLAY_OPTIONS = ["verbatim", "merge", "strip"]
TASK_ROLES = {
    "plan": "任务规划",
    "code": "代码编写",
    "review": "代码审查",
}

# 模型参数预置表：按顺序 re.search 匹配 model_id（不区分大小写），首个命中生效。
# 未命中时回退到 DEFAULT_CONTEXT_WINDOW / DEFAULT_MAX_TOKENS / 纯文本模态。
# 规则为 (pattern, context_window, max_tokens, modalities, thinking_effort)；
# pattern 使用宽松的分隔符匹配，兼容中转站常见的 provider/model、连字符、下划线和点号命名。
DEFAULT_CONTEXT_WINDOW = 131072   # 128k
DEFAULT_MAX_TOKENS = 32768        # 32k
DEFAULT_MODALITIES = ["text"]
FULL_MODALITIES = ["text", "vision", "audio", "video"]

# 一大串模型预置表，用于自动填写一些模型的参数
MODEL_PRESET_RULES = [
    # 蓝色大肥鱼
    (r"deepseek[-_ ]?v4[._-]1(?:\b|[-_])", 1000000, 384000, ["text", "vision"], "high"),
    (r"deepseek[-_ ]?v(?:4(?:\.\d+)?|[5-9]\d*(?:\.\d+)?)(?:\b|[-_])", 1000000, 384000, ["text"], "high"),
    # 白色大肥龙
    (r"gpt[-_ ]?(?:5[._-](?:6|[7-9]\d*|\d{2,})|[6-9](?:[._-]\d+)?)(?:\b|[-_])", 1050000, 256000, ["text", "vision"], "high"),
    # 哈基米
    (r"gemini(?:\b|[-_])", 1000000, DEFAULT_MAX_TOKENS, FULL_MODALITIES, "none"),
    # 代码在自己上传
    (r"glm[-_ ]?5[._-]3[-_ ]?flash(?:\b|[-_])", 1000000, DEFAULT_MAX_TOKENS, FULL_MODALITIES, "high"),
    (r"glm[-_ ]?5[._-]3(?:\b|[-_])", 1000000, DEFAULT_MAX_TOKENS, ["text", "vision"], "high"),
    (r"glm[-_ ]?5[._-](?:2|[3-9]\d*|\d{2,})(?:\b|[-_])", 1000000, DEFAULT_MAX_TOKENS, ["text"], "high"),
    # A/
    (r"claude(?:[-_ ][a-z0-9]+)*[-_ ]4[-_.-]5(?:\b|[-_])", 1000000, DEFAULT_MAX_TOKENS, ["text", "vision"], "high"),
    (r"claude(?:[-_ ][a-z0-9]+)*[-_ ]4[-_.-](?:[6-9]\d*|\d{2,})(?:\b|[-_])", 1000000, DEFAULT_MAX_TOKENS, ["text", "vision"], "high"),
    (r"claude(?:[-_ ][a-z0-9]+)*[-_ ][5-9](?:[._-]\d+)?(?:\b|[-_])", 1000000, DEFAULT_MAX_TOKENS, ["text", "vision"], "high"),
    # Kimi
    (r"kimi[-_ ]?k3(?:\b|[-_])", 1000000, DEFAULT_MAX_TOKENS, ["text", "vision"], "high"),
    # wb的匿名模型
    (r"space[-_ ]?bunny(?:\b|[-_])", 1000000, DEFAULT_MAX_TOKENS, ["text", "vision"], "none"),
    # Qwen
    (r"qwen[-_ ]?3[._-]5(?:\b|[-_])", 256000, DEFAULT_MAX_TOKENS, ["text", "vision"], "high"),
    (r"qwen[-_ ]?3[._-](?:[6-9]\d*|\d{2,})(?:\b|[-_])", 256000, DEFAULT_MAX_TOKENS, ["text", "vision"], "high"),
    (r"qwen[-_ ]?[4-9](?:[._-]\d+)?(?:\b|[-_])", 256000, DEFAULT_MAX_TOKENS, ["text", "vision"], "high"),
    # 老东西
    (r"gpt-4\.1\b", 1047576, 32768, ["text", "vision"], "high"),
    (r"gpt-4o\b", 128000, 16384, ["text", "vision"], "medium"),
    (r"gpt-4-turbo\b", 128000, 4096, ["text"], "none"),
    (r"gpt-3\.5\b", 16385, 4096, ["text"], "none"),
    (r"gpt-4\b", 8192, 8192, ["text"], "none"),
    (r"o3\b", 200000, 100000, ["text"], "high"),
    (r"o1\b", 200000, 100000, ["text"], "high"),
    (r"(?:o|gpt)[-_ ]?image(?:\b|[-_])", 10000, 2048, ["text", "vision"], "none"),
    (r"claude-3\.5-sonnet", 200000, 8192, ["text", "vision"], "medium"),
    (r"claude-3-opus", 200000, 4096, ["text"], "none"),
    (r"claude-3-haiku", 200000, 4096, ["text", "vision"], "none"),
    (r"deepseek-v3", 65536, 8192, ["text"], "high"),
    (r"deepseek-v4", 1000000, 384000, ["text"], "high"),
    (r"deepseek-r1", 65536, 8192, ["text"], "high"),
    (r"kimi-k2", 131072, 8192, ["text", "vision"], "high"),
    (r"llama-4", 128000, 16384, ["text", "vision"], "none"),
    (r"llama-3\.2", 128000, 8192, ["text", "vision"], "none"),
    (r"llama-3\.1", 128000, 8192, ["text", "vision"], "none"),
    (r"mistral-large", 128000, 128000, ["text"], "none"),
    (r"mixtral", 32000, 8192, ["text"], "none"),
    (r"mistral", 32000, 8192, ["text"], "none"),
    (r"minimax", 128000, 128000, ["text"], "none"),
    (r"yi-", 32768, 4096, ["text"], "none"),
    (r"ernie", 32000, 8192, ["text"], "none"),
    (r"doubao", 32000, 4096, ["text", "vision"], "none"),
    (r"step", 32000, 4096, ["text"], "none"),
]


def model_preset_defaults(model_id: str) -> dict:
    """按正则匹配表返回模型默认参数；未命中时回退 128k/32k/text。

    返回值包含 context_window / max_tokens / modalities / thinking_effort 四项，
    用于为新增或拉取的模型条目预填合理参数。匹配不区分大小写；带 provider
    前缀的 model_id（如 free-hkbu/gpt-4.1）通过 re.search 天然支持。
    """
    mid = (model_id or "").strip().lower()
    for pattern, ctx, maxt, mods, effort in MODEL_PRESET_RULES:
        if re.search(pattern, mid):
            return {
                "context_window": ctx,
                "max_tokens": maxt,
                "modalities": list(mods),
                "thinking_effort": effort,
            }
    return {
        "context_window": DEFAULT_CONTEXT_WINDOW,
        "max_tokens": DEFAULT_MAX_TOKENS,
        "modalities": list(DEFAULT_MODALITIES),
        "thinking_effort": "none",
    }


def normalize_model_entry(entry: dict) -> dict:
    """补全单模型参数；预置只填缺失字段，不覆盖用户已保存的值。"""
    data = dict(entry or {})
    data.setdefault("model_id", data.get("model") or "")
    if "max_tokens" not in data and "max_output_tokens" in data:
        data["max_tokens"] = data.get("max_output_tokens")
    if "modalities" not in data and "modality" in data:
        data["modalities"] = data.get("modality")
    data.pop("max_output_tokens", None)
    data.pop("modality", None)
    preset = model_preset_defaults(data.get("model_id") or "")
    for key in ("context_window", "max_tokens"):
        value = data.get(key)
        if value is None or value == "":
            data[key] = preset[key]
        else:
            try:
                data[key] = max(1, int(float(value)))
            except (TypeError, ValueError):
                data[key] = preset[key]
    data.setdefault("temperature", 1.0)
    try:
        data["temperature"] = float(data.get("temperature", 1.0))
    except (TypeError, ValueError):
        data["temperature"] = 1.0
    modalities = data.get("modalities")
    if isinstance(modalities, str):
        modalities = [part.strip() for part in modalities.split(",") if part.strip()]
    if not isinstance(modalities, list) or not modalities:
        modalities = list(preset["modalities"])
    data["modalities"] = [str(m).strip().lower() for m in modalities if str(m).strip().lower() in MODALITY_OPTIONS]
    if not data["modalities"]:
        data["modalities"] = list(preset["modalities"])
    effort = str(data.get("thinking_effort") or preset["thinking_effort"]).lower()
    data["thinking_effort"] = effort if effort in THINKING_OPTIONS else preset["thinking_effort"]
    if "thinking_effort_explicit" in data:
        data["thinking_effort_explicit"] = bool(data["thinking_effort_explicit"])
    replay = str(data.get("reasoning_replay") or "").strip().lower()
    data["reasoning_replay"] = replay if replay in REASONING_REPLAY_OPTIONS else None
    return data


# 自动填充特征：参数与内置回退完全一致时视为"未手动配置"，可按预置表重填
AUTO_FILLED_SIGNATURES = {
    (65536, 8192, ("text",)),      # 旧版统一默认
    (131072, 32768, ("text",)),    # 当前统一回退
}


def is_auto_filled_model(entry: dict) -> bool:
    """判定模型参数是否为自动填充（未手动配置）：缺值或与内置回退完全一致"""
    data = entry or {}

    def _num(key: str):
        raw = data.get(key)
        if raw is None or raw == "":
            return None  # 缺值：与任何签名相容
        try:
            return int(float(raw))
        except (TypeError, ValueError):
            return False  # 有值但解析不了：视为手动配置

    ctx, maxt = _num("context_window"), _num("max_tokens")
    if ctx is False or maxt is False:
        return False
    raw_mods = data.get("modalities")
    mods = None if raw_mods is None else tuple(str(m).strip().lower() for m in raw_mods)
    for sctx, smaxt, smods in AUTO_FILLED_SIGNATURES:
        if (
            (ctx is None or ctx == sctx)
            and (maxt is None or maxt == smaxt)
            and (mods is None or mods == smods)
        ):
            return True
    return False


def refill_model_entry(entry: dict) -> dict:
    """按预置表重填单条模型参数；仅对自动填充（未手动配置）的条目生效"""
    data = dict(entry or {})
    if not is_auto_filled_model(data):
        return data
    preset = model_preset_defaults(data.get("model_id") or "")
    data["context_window"] = preset["context_window"]
    data["max_tokens"] = preset["max_tokens"]
    data["modalities"] = list(preset["modalities"])
    data["thinking_effort"] = preset["thinking_effort"]
    return data


def parse_model_name(name: str) -> tuple:
    """解析 model_name → (provider_id, model_id)；无法解析时 (None, name)"""
    text = (name or "").strip()
    if not text:
        return None, ""
    if "-" in text:
        provider_id, model_id = text.split("-", 1)
        return provider_id, model_id
    return None, text


class Config:
    """多 Provider 配置"""

    def __init__(self, config_path: Optional[str] = None):
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
        self.load_error = ""  # 启动提示用：坏配置被隔离时记录原因
        self.data = default_config()
        self._load()
        init_logging(self.data.get("log") or {})
        self.theme_dir = THEME_DIR
        self.apply_active()

    def _load(self) -> None:
        if not self.config_path.exists():
            log.info("配置文件不存在，使用内置默认配置: %s", self.config_path)
            return
        try:
            # utf-8-sig：容忍记事本等工具写入的 BOM
            raw = self.config_path.read_text(encoding="utf-8-sig").strip()
        except (OSError, UnicodeDecodeError, ValueError) as e:
            self._quarantine_bad_config(f"配置文件读取失败: {e}")
            return
        if not raw:
            log.info("配置文件为空，使用内置默认配置: %s", self.config_path)
            return
        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError as e:
            self._quarantine_bad_config(f"配置文件 JSON 解析失败: {e}")
            return
        if not isinstance(loaded, dict):
            self._quarantine_bad_config(f"配置顶层应为对象，实际为 {type(loaded).__name__}")
            return
        log.debug("已加载配置: %s", self.config_path)
        self.data = _deep_merge(self.data, loaded)
        self._sanitize_data()
        self._migrate_legacy()
        self.apply_active()

    def _quarantine_bad_config(self, reason: str) -> None:
        """坏配置隔离：原文件改名留底（不静默覆盖用户数据），以默认配置启动"""
        backup = self.config_path.with_name(
            f"{self.config_path.name}.bad-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        )
        try:
            os.replace(self.config_path, backup)
            self.load_error = f"{reason}，已回退默认配置（原文件留底为 {backup.name}）"
            log.error("%s（原文件留底为 %s）", reason, backup.name)
        except OSError as e:
            self.load_error = f"{reason}，已回退默认配置（留底失败，文件未动）"
            log.error("%s，且留底失败: %s", reason, e)

    def _sanitize_data(self) -> None:
        """字段级矫正：类型不符的关键容器回退为空，避免下游 .get/迭代崩溃"""
        # 旧默认配置把说明文字误写成字典键（相邻字符串字面量拼接），只清理这类超长伪键
        known_sections = ("context", "plugins", "workflow", "subagent", "tools", "mcp", "snapshot")
        for key in list(self.data):
            if isinstance(key, str) and len(key) > 64 and key.endswith(known_sections):
                log.warn("清理配置中的说明文字伪键: %.40s…", key)
                self.data.pop(key, None)
        if not isinstance(self.data.get("providers"), list):
            self.data["providers"] = []
        # 非 dict 的 provider 条目（脏数据）直接丢弃
        self.data["providers"] = [p for p in self.data["providers"] if isinstance(p, dict)]
        for key in ("ui", "system", "context", "workflow", "task_models", "external_apis", "log"):
            if not isinstance(self.data.get(key), dict):
                self.data[key] = {}

    def _migrate_legacy(self) -> None:
        """扁平 provider 字段归一化为 models 结构，并规范化 models / task_models"""
        if "providers" in self.data and self.data["providers"]:
            first = self.data["providers"][0]
            if "provider_id" not in first and "name" in first:
                first["provider_id"] = str(first.get("name") or "default").lower()
            if "models" not in first and first.get("model"):
                first["models"] = [
                    {
                        "model_id": first.get("model"),
                        "context_window": first.get("context_window", 65536),
                        "max_tokens": first.get("max_tokens", 8192),
                    }
                ]
                first["default_model_id"] = first.get("model")
        for provider in self.data.get("providers") or []:
            provider.setdefault("provider_id", provider.get("name", "default"))
            if provider.get("base_url"):
                provider["base_url"] = normalize_base_url(str(provider["base_url"]))
            provider["models"] = [
                normalize_model_entry(m)
                for m in (provider.get("models") or [])
                # 非 dict 的脏条目（如手写成 ["deepseek-chat"] 简写）直接丢弃
                if isinstance(m, dict) and (m.get("model_id") or m.get("model"))
            ]
        task_models = self.data.setdefault("task_models", {})
        for role in TASK_ROLES:
            task_models.setdefault(role, self.active_model_name() if hasattr(self, "model_name") else "")
        # 工具白名单缺省后补 read/edit_file/write（配置文件里显式列表会整组覆盖默认值）
        ctx_cfg = self.data.setdefault("context", {})
        whitelist = ctx_cfg.setdefault("tool_whitelist", [])
        for name in ("read", "edit_file", "write"):
            if name not in whitelist:
                whitelist.append(name)
        # aggressive_optimization 归一化为 0/1/2 枚举；存量布尔迁移 true→2(extreme) false→0(standard)；
        # 设置面板写入的形如 "1 aggressive" 的带标签选项取首位数字
        raw_mode = ctx_cfg.get("aggressive_optimization", 0)
        if isinstance(raw_mode, bool):
            ctx_cfg["aggressive_optimization"] = 2 if raw_mode else 0
        else:
            try:
                ctx_cfg["aggressive_optimization"] = min(max(int(str(raw_mode).strip()[:1] or "0"), 0), 2)
            except (TypeError, ValueError):
                ctx_cfg["aggressive_optimization"] = 0
        # 旧人格库键位迁移：active_persona→active_system_prompt（新键已非空则旧值作废）；
        # personas_dir 仅作 ensure_system_prompt_library 的迁移来源保留，自定义目录改挂 system_prompt_dir
        prompt_cfg = self.data.get("prompt")
        if isinstance(prompt_cfg, dict):
            if "active_persona" in prompt_cfg:
                if not prompt_cfg.get("active_system_prompt"):
                    prompt_cfg["active_system_prompt"] = str(prompt_cfg.get("active_persona") or "")
                prompt_cfg.pop("active_persona", None)
            if "system_prompt_dir" not in prompt_cfg:
                old_dir = str(prompt_cfg.pop("personas_dir", "") or "")
                if old_dir and old_dir != "data/personas":
                    prompt_cfg["system_prompt_dir"] = old_dir

    def providers(self) -> List[dict]:
        return list(self.data.get("providers") or [])

    def get_provider(self, provider_id: Optional[str] = None) -> Optional[dict]:
        target = provider_id or self.data.get("active_provider_id")
        for item in self.providers():
            if item.get("provider_id") == target:
                return item
        items = self.providers()
        return items[0] if items else None

    def active_model_name(self) -> str:
        pid = self.data.get("active_provider_id") or ""
        mid = self.data.get("active_model_id") or ""
        return make_model_name(pid, mid)

    def _model_row(self, provider: dict, model: dict) -> dict:
        """单个模型展开行"""
        pid = provider.get("provider_id") or ""
        mid = model.get("model_id") or ""
        return {
            "provider_id": pid,
            "model_id": mid,
            "model_name": make_model_name(pid, mid),
            "context_window": model.get("context_window", 0),
            "max_tokens": model.get("max_tokens", 0),
            "temperature": model.get("temperature", provider.get("temperature", 1.0)),
            "modalities": list(model.get("modalities") or ["text"]),
            "thinking_effort": model.get("thinking_effort", "none"),
            "thinking_effort_explicit": bool(model.get("thinking_effort_explicit", False)),
            "reasoning_replay": model.get("reasoning_replay"),
            "base_url": normalize_base_url(provider.get("base_url", "")),
            "api_key": provider.get("api_key", ""),
            "balance_url": provider.get("balance_url", ""),
            "is_active": (
                pid == self.data.get("active_provider_id")
                and mid == self.data.get("active_model_id")
            ),
        }

    def list_models(self) -> List[dict]:
        """展开全部模型项：含 model_name 与模型参数（低频场景用——面板/导出/远控；高频查找走 find_model/match_models 直查原始结构，尽可能避免全量展开）"""
        return [
            self._model_row(provider, model)
            for provider in self.providers()
            for model in (provider.get("models") or [])
        ]

    def resolve_model_row(self, model_name: str) -> Optional[dict]:
        """解析 model_name；不存在或所属 provider 无 api_key 时返回 None"""
        row = self.find_model(model_name) if model_name else None
        if row and not row.get("api_key"):
            log.warn("任务模型无 api_key，视为不可用: %s", model_name)
            return None
        return row

    def task_models(self) -> dict:
        tm = self.data.get("task_models") or {}
        active = self.active_model_name()
        defaults = {
            "plan": active,
            "code": active,
            "review": active,
        }
        for role in TASK_ROLES:
            name = tm.get(role) or defaults[role]
            row = self.resolve_model_row(name)
            if row is None:
                if name and name != active:
                    log.warn("task_models.%s=%s 不可用，回退激活模型 %s", role, name, active)
                defaults[role] = active
            else:
                defaults[role] = row.get("model_name") or name
        return defaults

    def get_task_model(self, role: str) -> str:
        return self.task_models().get(role) or self.active_model_name()

    def set_task_model(self, role: str, model_name: str) -> bool:
        if role not in TASK_ROLES:
            return False
        self.data.setdefault("task_models", {})[role] = model_name
        return True

    def find_provider(self, provider_id: str) -> Optional[dict]:
        for item in self.providers():
            if item.get("provider_id") == provider_id:
                return item
        return None

    def remove_provider(self, provider_id: str) -> None:
        """删除提供商并修复激活模型与任务引用"""
        provider = self.find_provider(provider_id)
        if provider is None:
            raise ValueError("提供商不存在")
        providers = self.providers()
        if len(providers) <= 1:
            raise ValueError("不能删除最后一个提供商")
        removed_names = {
            make_model_name(provider_id, m.get("model_id") or "")
            for m in provider.get("models") or []
        }
        task_models = self.data.get("task_models") or {}
        removed_roles = {
            role for role, name in task_models.items()
            if name in removed_names or (
                self.find_model(name) or {}
            ).get("provider_id") == provider_id
        }
        remaining = [p for p in providers if p.get("provider_id") != provider_id]
        self.data["providers"] = remaining
        if self.data.get("active_provider_id") == provider_id:
            replacement = next((p for p in remaining if p.get("models")), remaining[0])
            mids = [m.get("model_id") for m in replacement.get("models") or []]
            default = replacement.get("default_model_id")
            if not mids:
                replacement["default_model_id"] = ""
            self.data["active_provider_id"] = replacement.get("provider_id")
            self.data["active_model_id"] = default if default in mids else (mids[0] if mids else "")
        for role in removed_roles:
            task_models.pop(role, None)
        self.apply_active()

    def add_or_update_provider(self, provider: dict) -> dict:
        """新增/更新提供商；models 规范化"""
        provider = dict(provider or {})
        pid = provider.get("provider_id") or ""
        if not pid:
            raise ValueError("provider_id 不能为空")
        provider["provider_id"] = pid
        provider.setdefault("name", pid)
        provider.setdefault("api_key", "")
        provider["base_url"] = normalize_base_url(provider.get("base_url", ""))
        provider.setdefault("balance_url", "")
        provider.setdefault("temperature", 1.0)
        provider["models"] = [normalize_model_entry(m) for m in provider.get("models") or []]
        provider.setdefault("default_model_id", (provider["models"][0]["model_id"] if provider["models"] else ""))
        providers = self.data.setdefault("providers", [])
        for i, item in enumerate(providers):
            if item.get("provider_id") == pid:
                merged = _deep_merge(item, provider)
                merged["models"] = provider["models"] or merged.get("models") or []
                providers[i] = merged
                break
        else:
            providers.append(provider)
        log.debug("提供商已保存: %s（%d 个模型）", pid, len(provider.get("models") or []))
        self.apply_active()
        return provider

    def add_model(self, provider_id: str, model: dict) -> dict:
        provider = self.find_provider(provider_id)
        if provider is None:
            provider = {
                "provider_id": provider_id,
                "name": provider_id,
                "api_key": "",
                "base_url": "",
                "models": [],
            }
            self.data.setdefault("providers", []).append(provider)
        entry = normalize_model_entry(model)
        models = provider.setdefault("models", [])
        for i, m in enumerate(models):
            if m.get("model_id") == entry["model_id"]:
                models[i] = entry
                break
        else:
            models.append(entry)
        if not provider.get("default_model_id"):
            provider["default_model_id"] = entry["model_id"]
        self.apply_active()
        return entry

    def update_model(self, provider_id: str, model_id: str, updates: dict) -> Optional[dict]:
        provider = self.find_provider(provider_id)
        if not provider:
            return None
        for i, m in enumerate(provider.get("models") or []):
            if m.get("model_id") == model_id:
                merged = normalize_model_entry({**m, **(updates or {})})
                # 允许改 model_id
                provider["models"][i] = merged
                if self.data.get("active_provider_id") == provider_id and self.data.get("active_model_id") == model_id:
                    self.data["active_model_id"] = merged.get("model_id", model_id)
                self.apply_active()
                return merged
        return None

    def refill_preset_params(self, provider_id: Optional[str] = None) -> dict:
        """按预置表重填未手动配置（参数为自动填充特征）的模型参数。

        返回 updated / skipped_manual / unchanged 三组 model_id 名单；
        provider_id 为空时处理全部提供商。手动配置过的模型一律保留原值。
        """
        summary = {"updated": [], "skipped_manual": [], "unchanged": []}
        for provider in self.providers():
            if provider_id and (provider.get("provider_id") or "") != provider_id:
                continue
            models = provider.get("models") or []
            for index, model in enumerate(models):
                mid = (model or {}).get("model_id") or ""
                if not mid:
                    continue
                if not is_auto_filled_model(model):
                    summary["skipped_manual"].append(mid)
                    continue
                refilled = normalize_model_entry(refill_model_entry(model))
                if refilled == model:
                    summary["unchanged"].append(mid)
                    continue
                models[index] = refilled
                summary["updated"].append(mid)
        if summary["updated"]:
            log.info(
                "按预置表重填 %d 个模型参数（保留手动配置 %d 个）",
                len(summary["updated"]),
                len(summary["skipped_manual"]),
            )
            self.apply_active()
        return summary

    def save_provider_from_form(
        self,
        form: dict,
        models_after: Optional[List[dict]] = None,
    ) -> dict:
        """提供商独立保存：按 provider_id 创建或更新

        form: provider_id/name/api_key/base_url/balance_url/temperature/default_model_id
        models_after: 保存后期望的模型列表（可在模型页增改）；
                      程序与保存前列表 diff 得出新增/更新/重复。
                      不传时：更新保持原有模型；创建则模型列表为空。

        返回 action/existed/changes/model_dupes/model_added/model_updated/message
        """
        form = form or {}
        pid = str(form.get("provider_id") or "").strip()
        result = {
            "action": "",
            "existed": False,
            "changes": [],
            "model_dupes": [],
            "model_added": [],
            "model_updated": [],
            "message": "",
        }
        if not pid:
            result["message"] = "提供商ID不能为空，未保存"
            return result

        existing = self.find_provider(pid)
        api_key = str(form.get("api_key", ""))
        base_url = normalize_base_url(str(form.get("base_url", "")))
        name = str(form.get("name") or pid)
        balance_url = str(form.get("balance_url", ""))
        try:
            temperature = float(form.get("temperature", 1.0))
        except (TypeError, ValueError):
            temperature = 1.0
        default_model_id = str(form.get("default_model_id") or "").strip()

        before_list = [normalize_model_entry(m) for m in ((existing or {}).get("models") or [])]
        before = {m["model_id"]: m for m in before_list}

        # 保存后的模型列表
        if models_after is None:
            after_list = list(before_list) if existing is not None else []
        else:
            after_list = []
            seen = set()
            dupes = []
            for item in models_after:
                entry = normalize_model_entry(item if isinstance(item, dict) else {"model_id": item})
                mid = entry.get("model_id") or ""
                if not mid:
                    continue
                if mid in seen:
                    dupes.append(mid)
                    continue
                seen.add(mid)
                after_list.append(entry)
            result["model_dupes"] = dupes
            if dupes:
                result["changes"].append("模型重复:" + ",".join(dupes))

        after = {m["model_id"]: m for m in after_list}
        added = [mid for mid in after if mid not in before]
        updated = [
            mid
            for mid in after
            if mid in before and after[mid] != before[mid]
        ]
        removed = [mid for mid in before if mid not in after]
        result["model_added"] = added
        result["model_updated"] = updated
        if added:
            result["changes"].append("新增模型:" + ",".join(added))
        if updated:
            result["changes"].append("更新模型:" + ",".join(updated))
        if removed:
            result["changes"].append("移除模型:" + ",".join(removed))

        if default_model_id and after and default_model_id not in after:
            default_model_id = after_list[0]["model_id"]
            result["changes"].append("默认模型自动选择:" + default_model_id)
        if not default_model_id and after_list:
            default_model_id = after_list[0]["model_id"]

        provider = {
            "provider_id": pid,
            "name": name,
            "api_key": api_key,
            "base_url": base_url,
            "balance_url": balance_url,
            "temperature": temperature,
            "models": after_list,
            "default_model_id": default_model_id
            or (existing or {}).get("default_model_id")
            or (after_list[0]["model_id"] if after_list else ""),
        }
        # 高级设置随表单透传；未提交时（网页端/旧表单）保留原值，由 add_or_update_provider 深合并
        if isinstance(form.get("advanced"), dict):
            provider["advanced"] = form["advanced"]

        if existing is None:
            self.add_or_update_provider(provider)
            result["action"] = "created"
            result["existed"] = False
            log.info("创建提供商 %s · %s", pid, result["message"])
            if not result["changes"]:
                result["changes"] = ["created"]
            else:
                result["changes"] = ["created"] + result["changes"]
            mids = ",".join(m["model_id"] for m in after_list) or "（无）"
            result["message"] = f"已创建提供商「{pid}」· 模型: {mids}"
            return result

        result["existed"] = True
        result["action"] = "updated"
        if api_key != str(existing.get("api_key") or ""):
            result["changes"].append("apikey已更新")
        if base_url != normalize_base_url(str(existing.get("base_url") or "")):
            result["changes"].append("baseurl已更改")
        if name != str(existing.get("name") or ""):
            result["changes"].append("名称已更新")
        if balance_url != str(existing.get("balance_url") or ""):
            result["changes"].append("余额URL已更新")
        if temperature != float(existing.get("temperature", 1.0)):
            result["changes"].append("温度已更新")

        self.add_or_update_provider(provider)
        if not result["changes"]:
            result["message"] = f"提供商「{pid}」无变更，已刷新保存"
            log.info("提供商 %s 无变更，已刷新保存", pid)
        else:
            result["message"] = f"已更新提供商「{pid}」· " + " · ".join(result["changes"])
            log.info("更新提供商 %s · %s", pid, " · ".join(result["changes"]))
        return result

    def provider_model_ids(self, provider_id: str) -> List[str]:
        provider = self.find_provider(provider_id)
        if not provider:
            return []
        return [m.get("model_id") for m in provider.get("models") or [] if m.get("model_id")]

    def list_model_names(self) -> List[str]:
        return [row["model_name"] for row in self.list_models()]

    def find_model(self, name: str) -> Optional[dict]:
        """按 model_name 或 model_id 查找；model_id 唯一时可省略 provider 前缀"""
        text = (name or "").strip()
        if not text:
            return None
        exact = None
        by_id: List[tuple] = []
        for provider in self.providers():
            pid = provider.get("provider_id") or ""
            for model in provider.get("models") or []:
                mid = model.get("model_id") or ""
                if exact is None and make_model_name(pid, mid) == text:
                    exact = (provider, model)
                elif mid == text:
                    by_id.append((provider, model))
            if exact is not None:
                break
        if exact is None:
            if len(by_id) == 1:
                exact = by_id[0]
            elif len(by_id) > 1:
                log.warn("模型 ID 有歧义，请使用完整 model_name: %s", text)
                return None
        if exact is None:
            return None
        return self._model_row(exact[0], exact[1])

    def switch_model(self, name: str) -> Optional[dict]:
        row = self.find_model(name)
        if not row:
            log.warn("切换模型失败，未找到: %s", name)
            return None
        self.data["active_provider_id"] = row["provider_id"]
        self.data["active_model_id"] = row["model_id"]
        self.apply_active()
        log.info("已切换模型: %s", row["model_name"])
        return row

    def match_models(self, prefix: str, limit: int = 12) -> List[dict]:
        """补全：先 model_name，再 model_id/provider_id；model_name 结果在上"""
        prefix = (prefix or "").strip().lower()
        name_hits, other_hits = [], []
        for provider in self.providers():
            pid_raw = provider.get("provider_id") or ""
            pid = pid_raw.lower()
            for model in provider.get("models") or []:
                mid_raw = model.get("model_id") or ""
                full = make_model_name(pid_raw, mid_raw).lower()
                if prefix and full.startswith(prefix):
                    bucket = name_hits
                elif prefix and (mid_raw.lower().startswith(prefix) or pid.startswith(prefix) or prefix in full):
                    bucket = other_hits
                elif not prefix:
                    bucket = other_hits
                else:
                    continue
                row = self._model_row(provider, model)
                bucket.append(row)
        name_hits.sort(key=lambda r: (len(r["model_name"]), r["model_name"]))
        other_hits.sort(key=lambda r: (len(r["model_name"]), r["model_name"]))
        return (name_hits + other_hits)[:limit]

    def apply_active(self) -> None:
        provider = self.get_provider() or {}
        mid = self.data.get("active_model_id") or provider.get("default_model_id")
        self.data["active_model_id"] = mid
        model_row = None
        for model in provider.get("models") or []:
            if model.get("model_id") == mid:
                model_row = model
                break
        if model_row is None:
            models = provider.get("models") or []
            model_row = models[0] if models else {}
            if model_row:
                self.data["active_model_id"] = model_row.get("model_id")
        self.api_key = provider.get("api_key", "")
        self.base_url = normalize_base_url(provider.get("base_url", ""))
        self.provider_id = provider.get("provider_id", "")
        self.provider_name = provider.get("name", self.provider_id)
        self.model = self.data.get("active_model_id") or ""
        self.model_name = self.active_model_name()
        self.temperature = provider.get("temperature", 1.0)
        self.context_window = model_row.get("context_window", 0) if model_row else 0
        self.max_tokens = model_row.get("max_tokens", 2048) if model_row else 2048
        self.modalities = list((model_row or {}).get("modalities") or ["text"])
        self.supports_vision = "vision" in self.modalities
        self.supports_audio = "audio" in self.modalities
        self.balance_url = provider.get("balance_url", "")
        system = self.data.get("system", {})
        self.font_size = system.get("font_size", 16)
        ui = self.data.get("ui", {})
        self.theme = ui.get("theme", "dark")

    @property
    def mode(self) -> str:
        """访问模式

        策略判定（llm.evaluate_tool）、UI 显示（TuiApp.mode）与重启恢复共用此值；
        切换入口（Shift+Tab、设置页、/mode 命令）均经本属性落盘同步。
        读取时校验合法值，缺失/非法回落 auto。"""
        raw = str(((self.data or {}).get("ui") or {}).get("mode") or "").strip().lower()
        if raw == "manual":
            return policy.MODE_CONFIRM
        return raw if raw in policy.MODES else policy.MODE_AUTO

    @mode.setter
    def mode(self, value: str) -> None:
        v = str(value or "").strip().lower()
        if v == "manual":
            v = policy.MODE_CONFIRM
        if v not in policy.MODES:
            log.warn("忽略非法访问模式: %r（可选 %s）", value, "/".join(policy.MODES))
            return
        self.data.setdefault("ui", {})["mode"] = v

    def save(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        # 同目录独占临时文件，避免并发保存互相替换临时内容
        with SAVE_LOCK:
            tmp = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=self.config_path.parent,
                    prefix=self.config_path.name + ".", suffix=".tmp", delete=False,
                ) as handle:
                    tmp = Path(handle.name)
                    handle.write(json.dumps(self.data, ensure_ascii=False, indent=2))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, self.config_path)
            finally:
                if tmp is not None:
                    tmp.unlink(missing_ok=True)
        log.debug("配置已保存: %s", self.config_path)

    def list_themes(self) -> List[str]:
        """扫描 data/theme/*.json；无效文件在 load_theme 过滤"""
        if not self.theme_dir.exists():
            return ["dark"]
        names = ["dark"]
        for path in sorted(self.theme_dir.glob("*.json")):
            stem = path.stem
            if stem != "dark" and stem not in names:
                names.append(stem)
        return names
