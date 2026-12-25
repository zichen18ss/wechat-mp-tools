"""
开源项目追踪模块

追踪指定公众号（如「开源星探」「开源AI项目落地」）的每日更新：
1. 复用现有公众号抓取链路（账号池 / 昵称搜索解析 fakeid / _fetch_articles_page / 正文抓取）
2. 从文章正文抽取 GitHub / Gitee / GitLab / HuggingFace / ModelScope 仓库地址
3. 为文章与项目打标签、评估商用许可风险、补全 GitHub 元数据
4. 输出「每日更新 Feed + 项目库 + 机会看板 + 专题合集 + 机会简报」
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import html as html_lib
import io
import json
import logging
import math
import os
import random
import re
import threading
import time
import urllib.parse
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import requests as req
from flask import Blueprint, Response, jsonify, request

from backend import config
from backend.config import load_json, normalize_wechat_url, save_json

logger = logging.getLogger(__name__)

open_source_bp = Blueprint("open_source", __name__, url_prefix="/api/open-source")

# ─────────────────────────────────────────────────────────────
# 常量
# ─────────────────────────────────────────────────────────────

BUILTIN_SOURCES = ["开源星探", "开源AI项目落地"]

PIPELINE_STAGES = [
    {"key": "inbox", "label": "待研究"},
    {"key": "validating", "label": "验证中"},
    {"key": "producing", "label": "内容制作"},
    {"key": "monetized", "label": "已变现"},
    {"key": "dropped", "label": "放弃"},
]
PIPELINE_STAGE_KEYS = {s["key"] for s in PIPELINE_STAGES}
PIPELINE_STAGE_LABELS = {s["key"]: s["label"] for s in PIPELINE_STAGES}
PIPELINE_PRIORITIES = {"P0", "P1", "P2"}

DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": True,
    "interval_minutes": 60,
    "fetch_count": 10,
    "max_pages": 5,
    "default_backfill_days": 7,
    # 单次运行最多从「文章下载」列表缓存回填的历史文章数（含回溯窗口内的历史条目）
    "backfill_per_run": 120,
    "enrich_per_run": 12,
    "retention_days": 90,
    "max_articles": 2000,
    # 优先复用「文章下载」（#articles）已抓取的列表缓存 / 已下载全文，避免重复请求上游
    "reuse_article_cache": True,
    "cache_fresh_minutes": 30,
    "github_token": "",
    "github_enrich_enabled": True,
    "star_history_pages": 3,
    "obsidian_export_dir": "",
    "obsidian_auto_export": False,
    "feishu_webhook_url": "",
    "llm": {"endpoint": "", "api_key": "", "model": ""},
    "tag_subscriptions": [],
    "updated_at": "",
}

_STORE_LOCK = threading.RLock()


# ─────────────────────────────────────────────────────────────
# 通用工具
# ─────────────────────────────────────────────────────────────

def _os_dir() -> Path:
    return Path(config.DATA_DIR) / "open_source"


def _store_path(name: str) -> Path:
    return _os_dir() / name


def _read_list(name: str) -> list:
    data = load_json(_store_path(name), [])
    return data if isinstance(data, list) else []


def _write_list(name: str, data: list) -> None:
    save_json(_store_path(name), data)


def _read_dict(name: str) -> dict:
    data = load_json(_store_path(name), {})
    return data if isinstance(data, dict) else {}


def _write_dict(name: str, data: dict) -> None:
    save_json(_store_path(name), data)


def _now_dt() -> dt.datetime:
    return dt.datetime.now()


def _now_ts() -> float:
    return time.time()


def _iso_now() -> str:
    return _now_dt().isoformat(timespec="seconds")


def _ts_to_iso(ts) -> str:
    try:
        return dt.datetime.fromtimestamp(float(ts)).isoformat(timespec="seconds")
    except Exception:
        return _iso_now()


def _ts_to_date(ts) -> str:
    try:
        return dt.datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d")
    except Exception:
        return _now_dt().strftime("%Y-%m-%d")


def _parse_iso(value) -> dt.datetime | None:
    if not value:
        return None
    if isinstance(value, dt.datetime):
        return value.replace(tzinfo=None)
    s = str(value).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is not None:
            d = d.astimezone().replace(tzinfo=None)
        return d
    except Exception:
        return None


def _date_part(value) -> str:
    d = _parse_iso(value)
    return d.strftime("%Y-%m-%d") if d else ""


def _safe_int(value, default=0) -> int:
    try:
        return int(float(value))
    except Exception:
        return default


def _clean_ws(text: str) -> str:
    return re.sub(r"\s+", " ", html_lib.unescape(str(text or ""))).strip()


def _safe_float(value, default=0.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


def _sleep(seconds: float) -> None:
    """可被测试替换的等待（避免真实网络测试变慢）"""
    if seconds and seconds > 0:
        time.sleep(seconds)


def _new_run_id() -> str:
    return "run_" + _now_dt().strftime("%Y%m%d%H%M%S") + "_" + os.urandom(2).hex()


def _mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "****"
    return "****" + value[-4:]


def _err(message: str, status: int = 400, code: str = ""):
    payload = {"error": message}
    if code:
        payload["code"] = code
    return jsonify(payload), status


# ─────────────────────────────────────────────────────────────
# 设置 / 追踪源 / 运行记录 存取
# ─────────────────────────────────────────────────────────────

def _merge_settings(raw: dict) -> dict:
    merged = dict(DEFAULT_SETTINGS)
    llm = dict(DEFAULT_SETTINGS["llm"])
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k == "llm" and isinstance(v, dict):
                llm.update(v)
            elif k in DEFAULT_SETTINGS:
                merged[k] = v
    merged["llm"] = {
        "endpoint": str(llm.get("endpoint") or "").strip(),
        "api_key": str(llm.get("api_key") or "").strip(),
        "model": str(llm.get("model") or "").strip(),
    }
    if not isinstance(merged.get("tag_subscriptions"), list):
        merged["tag_subscriptions"] = []
    merged["tag_subscriptions"] = [str(t).strip() for t in merged["tag_subscriptions"] if str(t).strip()][:50]
    return merged


def get_os_settings() -> dict:
    return _merge_settings(_read_dict("settings.json"))


def save_os_settings(settings: dict) -> dict:
    settings = _merge_settings(settings)
    settings["updated_at"] = _iso_now()
    with _STORE_LOCK:
        _write_dict("settings.json", settings)
    return settings


def _effective_github_token(settings: dict | None = None) -> str:
    settings = settings or get_os_settings()
    token = str(settings.get("github_token") or "").strip()
    if token:
        return token
    for env_key in ("GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(env_key, "").strip():
            return os.environ[env_key].strip()
    return ""


def _llm_config(settings: dict | None = None) -> dict:
    settings = settings or get_os_settings()
    llm = settings.get("llm") or {}
    endpoint = str(llm.get("endpoint") or os.environ.get("OPEN_SOURCE_LLM_ENDPOINT") or "").strip()
    api_key = str(llm.get("api_key") or os.environ.get("OPEN_SOURCE_LLM_API_KEY") or "").strip()
    model = str(llm.get("model") or os.environ.get("OPEN_SOURCE_LLM_MODEL") or "").strip()
    if not endpoint or not api_key or not model:
        return {"endpoint": "", "api_key": "", "model": ""}
    return {"endpoint": endpoint, "api_key": api_key, "model": model}


def get_sources() -> list[dict]:
    sources = _read_list("sources.json")
    cleaned = []
    for s in sources:
        if not isinstance(s, dict) or not s.get("fakeid"):
            continue
        cleaned.append({
            "fakeid": s.get("fakeid", ""),
            "nickname": s.get("nickname") or s.get("fakeid", ""),
            "alias": s.get("alias", ""),
            "avatar": s.get("avatar", ""),
            "enabled": bool(s.get("enabled", True)),
            "backfill_days": _safe_int(s.get("backfill_days"), get_os_settings().get("default_backfill_days", 7)),
            "last_sync_at": s.get("last_sync_at", ""),
            "last_article_time": s.get("last_article_time", ""),
            "last_error": s.get("last_error", ""),
            "added_at": s.get("added_at", ""),
        })
    return cleaned


def _save_sources(sources: list[dict]) -> None:
    with _STORE_LOCK:
        _write_list("sources.json", sources)


def _load_articles() -> list[dict]:
    data = _read_list("articles.json")
    return [a for a in data if isinstance(a, dict)]


def _save_articles(articles: list[dict]) -> None:
    with _STORE_LOCK:
        _write_list("articles.json", articles)


def _load_projects() -> dict[str, dict]:
    data = _read_dict("projects.json")
    return {k: v for k, v in data.items() if isinstance(v, dict)}


def _save_projects(projects: dict[str, dict]) -> None:
    with _STORE_LOCK:
        _write_dict("projects.json", projects)


def _load_runs() -> list[dict]:
    return [r for r in _read_list("runs.json") if isinstance(r, dict)]


def _save_runs(runs: list[dict]) -> None:
    with _STORE_LOCK:
        _write_list("runs.json", runs[-100:])


def _load_collections() -> list[dict]:
    return [c for c in _read_list("collections.json") if isinstance(c, dict)]


def _save_collections(items: list[dict]) -> None:
    with _STORE_LOCK:
        _write_list("collections.json", items)


# ─────────────────────────────────────────────────────────────
# 仓库地址抽取
# ─────────────────────────────────────────────────────────────

_PLATFORM_WEB = {
    "github": "github.com",
    "gitee": "gitee.com",
    "gitlab": "gitlab.com",
    "huggingface": "huggingface.co",
    "modelscope": "modelscope.cn",
}

_PLATFORM_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("github", re.compile(
        r"(?:https?://)?(?:www\.)?github\.com/"
        r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)/"
        r"([A-Za-z0-9_.-]{1,100})", re.I)),
    ("gitee", re.compile(
        r"(?:https?://)?(?:www\.)?gitee\.com/"
        r"([A-Za-z0-9][A-Za-z0-9_-]{0,49})/"
        r"([A-Za-z0-9_.-]{1,100})", re.I)),
    ("gitlab", re.compile(
        r"(?:https?://)?(?:www\.)?gitlab\.com/"
        r"([A-Za-z0-9][A-Za-z0-9_.-]{0,60})/"
        r"([A-Za-z0-9][A-Za-z0-9_.-]{0,100})", re.I)),
    ("huggingface", re.compile(
        r"(?:https?://)?(?:www\.)?huggingface\.co/"
        r"(?:(datasets|spaces)/)?"
        r"([A-Za-z0-9][A-Za-z0-9_.-]{0,95})/"
        r"([A-Za-z0-9][A-Za-z0-9_.-]{0,95})", re.I)),
    ("modelscope", re.compile(
        r"(?:https?://)?(?:www\.)?modelscope\.cn/"
        r"(models|datasets)/"
        r"([A-Za-z0-9][A-Za-z0-9_.-]{0,95})/"
        r"([A-Za-z0-9][A-Za-z0-9_.-]{0,95})", re.I)),
]

_NOISE_OWNERS = {
    "github": {
        "features", "topics", "trending", "pricing", "login", "join", "sponsors", "marketplace",
        "orgs", "organizations", "users", "search", "explore", "collections", "settings",
        "notifications", "new", "apps", "codespaces", "about", "security", "contact", "site",
        "solutions", "resources", "team", "enterprise", "events", "readme", "issues", "pulls",
        "dashboard", "account", "signup", "logout", "customer-stories", "stars", "watching",
        "sessions", "mobile", "desktop", "git-guides", "open-source", "sponsorships", "covid-19",
    },
    "gitee": {
        "explore", "enterprises", "login", "signup", "help", "pricing", "features", "about",
        "organizations", "search", "orgs", "notifications", "dashboard", "projects", "trending",
    },
    "gitlab": {
        "explore", "users", "dashboard", "help", "pricing", "features", "solutions",
        "enterprise", "login", "signup", "search", "groups", "projects", "snippets", "topics",
    },
    "huggingface": {
        "spaces", "datasets", "models", "docs", "blog", "papers", "tasks", "learn", "pricing",
        "login", "join", "new", "settings", "organizations", "search", "chat", "connectors",
        "inference", "datasets-server", "course", "pay", "paperswithcode", "daily_papers",
    },
    "modelscope": set(),
}

_PLACEHOLDER_OWNERS = {
    "your-name", "your-org", "your-username", "username", "user", "owner", "example", "xxx",
    "yourname", "your_org", "your-org-name", "yourgithub", "your-github", "yournamehere",
}
_NOISE_REPOS = {
    "your-repo", "your-repository", "your-repo-name", "repo-name", "repository-name",
    "example-repo", "your_project", "your-project", "xxx", "xxxx", "placeholder",
    "your_repo", "your_repository",
}

_TRAILING_PUNCT = ".,;:!?)]}>\"'，。；：、！？）】》」』"


def _strip_html(html_text: str) -> str:
    text = html_text or ""
    text = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _clean_repo_parts(owner: str, name: str) -> tuple[str, str]:
    owner = html_lib.unescape(str(owner or "")).strip().strip(_TRAILING_PUNCT)
    name = html_lib.unescape(str(name or "")).strip().strip(_TRAILING_PUNCT)
    if name.lower().endswith(".git"):
        name = name[:-4]
    name = name.rstrip(_TRAILING_PUNCT + ".")
    return owner, name


def _normalize_repo(platform: str, owner: str, name: str, kind_hint: str = "") -> dict | None:
    owner, name = _clean_repo_parts(owner, name)
    if not owner or not name:
        return None
    if owner.lower() in _PLACEHOLDER_OWNERS or name.lower() in _NOISE_REPOS:
        return None
    if owner.lower() in _NOISE_OWNERS.get(platform, set()):
        return None
    if name.lower() in ("pulls", "issues", "discussions", "releases", "actions"):
        return None
    if platform in ("github", "gitee", "gitlab"):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", name):
            return None
        if platform == "github" and not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", owner):
            return None
        if platform == "gitee" and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,49}", owner):
            return None
        if platform == "gitlab" and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,60}", owner):
            return None
    else:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", owner):
            return None
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", name):
            return None

    kind = kind_hint or ("model" if platform in ("huggingface", "modelscope") else "repo")
    if platform == "github":
        url = f"https://github.com/{owner}/{name}"
    elif platform == "gitee":
        url = f"https://gitee.com/{owner}/{name}"
    elif platform == "gitlab":
        url = f"https://gitlab.com/{owner}/{name}"
    elif platform == "huggingface":
        prefix = "datasets/" if kind == "dataset" else ("spaces/" if kind == "space" else "")
        url = f"https://huggingface.co/{prefix}{owner}/{name}"
    else:
        prefix = "datasets/" if kind == "dataset" else "models/"
        url = f"https://modelscope.cn/{prefix}{owner}/{name}"
    return {
        "repo_id": f"{platform}:{owner}/{name}".lower(),
        "platform": platform,
        "kind": kind,
        "owner": owner,
        "name": name,
        "url": url,
    }


def _scan_repos(text: str, found: dict, occurrences: dict, is_attr: bool = False) -> None:
    if not text:
        return
    for platform, pattern in _PLATFORM_PATTERNS:
        for m in pattern.finditer(text):
            if platform in ("huggingface", "modelscope"):
                kind_raw = (m.group(1) or "").lower()
                owner, raw_name = m.group(2), m.group(3)
                if platform == "huggingface":
                    kind = "dataset" if kind_raw == "datasets" else ("space" if kind_raw == "spaces" else "model")
                else:
                    kind = "dataset" if kind_raw == "datasets" else "model"
            else:
                owner, raw_name = m.group(1), m.group(2)
                kind = "repo"
            norm = _normalize_repo(platform, owner, raw_name, kind)
            if not norm:
                continue
            rid = norm["repo_id"]
            if rid not in found:
                found[rid] = norm
            ctx = ""
            if not is_attr:
                start = max(0, m.start() - 70)
                end = min(len(text), m.end() + 70)
                ctx = text[start:end]
            occurrences[rid].append({"context": ctx, "pos": m.start(), "attr": is_attr})


def _clean_context(ctx: str) -> str:
    ctx = _clean_ws(ctx)
    ctx = re.sub(r"https?://\S+", " ", ctx)
    ctx = re.sub(r"\s+", " ", ctx).strip()
    return ctx[:220]


def _restricted_content_reason(html_text: str, plain: str = "") -> str:
    """判断抓到的正文是否为受限/不可见页面（作者隐私设置、删除、违规等），返回原因"""
    html = html_text or ""
    if not html:
        return ""
    for phrase in (
        "根据作者隐私设置",
        "内容已被作者删除",
        "该内容已被发布者删除",
        "此内容因违规无法查看",
        "该内容暂时无法查看",
        "链接已过期",
    ):
        if phrase in html:
            return phrase
    has_body = ("js_content" in html) or ("rich_media_content" in html)
    if not has_body:
        # 新版 SPA 壳页面：只有 <div id="app"> + private appmsg 脚本，正文由 JS 渲染；
        # 未登录/非微信环境渲染后提示「根据作者隐私设置，无法查看该内容」
        if "private.my2jy" in html or ('id="app"' in html and "appmsg" in html):
            return "作者隐私设置限制（页面无正文）"
        if len(plain) < 80 and ("id=\"app\"" in html or "<div id=\"app\"" in html):
            return "页面无正文"
    return ""


def _code_block_texts(html_text: str) -> list[str]:
    """提取 <pre>/<code> 块文本（去掉标签时不插入空格，还原被高亮 span 拆开的链接）"""
    if not html_text or "<" not in html_text:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(r"<(pre|code)\b[^>]*>(.*?)</\1\s*>", html_text, flags=re.S | re.I):
        inner = re.sub(r"(?s)<[^>]+>", "", m.group(2))
        inner = html_lib.unescape(inner).strip()
        if inner and inner not in seen:
            seen.add(inner)
            out.append(inner)
    return out


def extract_repos_from_html(html_text: str, title: str = "", digest: str = "") -> list[dict]:
    """从正文 HTML（<a href> + 纯文本 + 代码块）抽取仓库，含上下文与角色（featured/mention）"""
    html_text = html_text or ""
    plain = _strip_html(html_text)
    attrs = re.findall(
        r"""(?:href|data-url|data-link|data-href)\s*=\s*["']([^"']+)["']""",
        html_text,
        flags=re.I,
    )
    found: dict[str, dict] = {}
    occurrences: dict[str, list[dict]] = defaultdict(list)
    _scan_repos(plain, found, occurrences, is_attr=False)
    # 微信常把项目地址放进代码块并用语法高亮 span 切碎（如 https: //gi thub.com/...），
    # 这类链接在 _strip_html 后会断开，单独从代码块原文里补抽
    for code_text in _code_block_texts(html_text):
        tmp_found: dict[str, dict] = {}
        tmp_occ: dict[str, list[dict]] = defaultdict(list)
        _scan_repos(code_text, tmp_found, tmp_occ, is_attr=False)
        for rid, info in tmp_found.items():
            if rid in found:
                continue
            found[rid] = info
            occurrences[rid].extend(tmp_occ[rid])
    for raw in attrs:
        url = html_lib.unescape(raw)
        low = url.lower()
        if any(host in low for host in ("github.com", "gitee.com", "gitlab.com", "huggingface.co", "modelscope.cn")):
            _scan_repos(url, found, occurrences, is_attr=True)

    title_l = (title or "").lower()
    digest_l = (digest or "").lower()
    results = []
    for rid, info in found.items():
        items = occurrences.get(rid, [])
        plain_items = [i for i in items if not i["attr"]]
        total = len(items)
        name_l = info["name"].lower()
        owner_l = info["owner"].lower()
        name_in_title = bool(re.search(
            r"(?<![a-z0-9_-])" + re.escape(name_l) + r"(?![a-z0-9_-])", title_l
        )) or (owner_l + "/" + name_l) in title_l
        in_digest = name_l in digest_l
        role = "featured" if (name_in_title or in_digest or len(plain_items) >= 2 or total >= 2) else "mention"
        ctx = ""
        if plain_items:
            best = max(plain_items, key=lambda x: len(x.get("context") or ""))
            ctx = _clean_context(best.get("context") or "")
        first_pos = min((i["pos"] for i in items), default=10**9)
        results.append({
            **info,
            "role": role,
            "context": ctx,
            "occurrences": total,
            "first_pos": first_pos,
        })
    results.sort(key=lambda r: (0 if r["role"] == "featured" else 1, r["first_pos"], r["repo_id"]))
    return results


# ─────────────────────────────────────────────────────────────
# 标签体系与文章类型
# ─────────────────────────────────────────────────────────────

def _kw_pattern(kw: str) -> re.Pattern:
    if re.search(r"[\u4e00-\u9fff]", kw):
        return re.compile(re.escape(kw), re.I)
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(kw) + r"(?![A-Za-z0-9])", re.I)


# (标签, 分类, 关键词)
_TAG_DEFS: list[tuple[str, str, list[str]]] = [
    ("大模型/LLM", "tech", [
        "大模型", "llm", "gpt", "claude", "deepseek", "qwen", "千问", "通义", "llama", "gemini",
        "语言模型", "基座模型", "chatgpt", "kimi", "glm", "豆包", "文心", "混元", "mistral",
        "推理模型", "foundation model", "开源模型",
    ]),
    ("Agent", "tech", [
        "agent", "智能体", "multi-agent", "多智能体", "autogen", "crewai", "langgraph",
        "自主执行", "tool use", "工具调用", "agentic", "ai agent", "智能代理",
    ]),
    ("RAG/知识库", "tech", [
        "rag", "知识库", "检索增强", "向量数据库", "embedding", "知识图谱", "graphrag",
        "向量检索", "问答系统", "vectordb", "retrieval", "记忆库",
    ]),
    ("MCP", "tech", ["mcp", "model context protocol", "模型上下文协议", "上下文协议"]),
    ("多模态", "tech", [
        "多模态", "multimodal", "vlm", "视觉语言", "图文理解", "图文", "omni", "vision-language", "视觉模型",
    ]),
    ("图像生成", "tech", [
        "图像生成", "ai绘画", "文生图", "stable diffusion", "comfyui", "midjourney",
        "image generation", "sdxl", "flux", "图片生成", "绘画模型", "生图", "controlnet",
    ]),
    ("视频生成", "tech", [
        "视频生成", "文生视频", "图生视频", "text-to-video", "sora", "可灵", "hunyuanvideo",
        "video generation", "ai视频", "短视频生成", "seedance", "vidu", "wan2", "video model",
    ]),
    ("语音/音乐", "tech", [
        "语音", "tts", "asr", "语音识别", "语音合成", "声音克隆", "whisper", "播客",
        "music generation", "音乐生成", "音频", "配音", "语音克隆", "cosyvoice", "index-tts",
    ]),
    ("3D/数字人", "tech", [
        "3d", "数字人", "虚拟人", "avatar", "3d生成", "gaussian", "点云", "动捕", "数字分身",
        "3d重建", "mesh", "text-to-3d",
    ]),
    ("训练/微调", "tech", [
        "训练", "微调", "fine-tune", "finetune", "qlora", "强化学习", "rlhf", "预训练",
        "sft", "dpo", "post-training", "继续预训练", "蒸馏",
    ]),
    ("推理加速/部署", "tech", [
        "推理", "部署", "推理加速", "vllm", "sglang", "llama.cpp", "量化", "tensorrt", "onnx",
        "显存", "吞吐", "serving", "inference", "加速引擎", "高性能推理", "gguf", "kvcache",
    ]),
    ("端侧/本地部署", "tech", [
        "本地部署", "端侧", "离线", "私有化", "离线部署", "本地运行", "edge", "on-device",
        "消费级显卡", "4090", "笔记本", "一键部署", "本地化",
    ]),
    ("数据/数据集", "tech", [
        "数据集", "dataset", "语料", "数据清洗", "数据标注", "数据合成", "benchmark",
        "评测集", "数据采集", "合成数据", "数据引擎",
    ]),
    ("搜索/爬虫", "tech", [
        "爬虫", "抓取", "搜索引擎", "scraper", "crawler", "search engine", "内容采集",
        "rss", "深度搜索", "deep research", "检索",
    ]),
    ("自动化/工作流", "tech", [
        "工作流", "workflow", "自动化", "n8n", "dify", "coze", "低代码", "机器人流程",
        "定时任务", "pipeline", "编排", "a2a",
    ]),
    ("编程助手", "tech", [
        "编程", "代码生成", "coding", "copilot", "code review", "ide", "cursor", "claude code",
        "程序员", "开发助手", "代码补全", "vibe coding", "codex",
    ]),
    ("安全", "tech", [
        "安全", "漏洞", "渗透测试", "jailbreak", "越狱", "对抗攻击", "隐私", "脱敏",
        "red team", "红队", "防护",
    ]),
    ("机器人/具身智能", "tech", [
        "机器人", "具身", "机械臂", "无人机", "ros", "自动驾驶", "智能硬件", "嵌入式",
        "embodied", "人形机器人",
    ]),
    ("框架/SDK", "form", [
        "框架", "framework", "sdk", "开发库", "工具库", "library", "开源库", "工具箱",
    ]),
    ("工具/CLI", "form", [
        "命令行", "cli", "终端工具", "效率工具", "桌面应用", "浏览器插件", "vscode", "ide插件", "工具集",
    ]),
    ("应用/产品", "form", [
        "应用", "产品", "平台", "网站", "saas", "系统", "app", "工具站", "开源产品", "一站式", "工作台",
    ]),
    ("模型/权重", "form", [
        "模型权重", "model weights", "checkpoint", "gguf", "safetensors", "模型下载", "权重",
    ]),
    ("教程/资源", "form", [
        "教程", "指南", "学习", "awesome", "路线图", "roadmap", "课程", "电子书", "速查表",
    ]),
    ("插件", "form", ["插件", "plugin", "extension", "浏览器扩展"]),
    ("开源项目", "form", []),
]

_COMPILED_TAGS: list[tuple[str, str, list[re.Pattern]]] = [
    (tag, cat, [_kw_pattern(k) for k in keywords])
    for tag, cat, keywords in _TAG_DEFS
]
TAG_CATEGORY: dict[str, str] = {tag: cat for tag, cat, _ in _TAG_DEFS}
TAG_ORDER: list[str] = [tag for tag, _, _ in _TAG_DEFS]


def classify_tags(
    title: str = "",
    digest: str = "",
    text: str = "",
    context: str = "",
    extra: str = "",
    fallback: str = "",
) -> list[str]:
    """按字段加权打分（标题×3 / 摘要×2 / 上下文×2 / 正文×1 / 额外×1），返回最多 6 个标签"""
    fields = [
        (title or "", 3),
        (digest or "", 2),
        (context or "", 2),
        (text or "", 1),
        (extra or "", 1),
    ]
    scores: dict[str, tuple[int, str]] = {}
    for tag, cat, patterns in _COMPILED_TAGS:
        if not patterns:
            continue
        raw = 0
        for ftext, weight in fields:
            if not ftext:
                continue
            hits = 0
            for pat in patterns:
                cnt = len(pat.findall(ftext))
                if cnt:
                    hits += min(cnt, 3)
            if hits:
                raw += min(hits, 6) * weight
        if raw >= 2:
            scores[tag] = (raw, cat)
    if not scores:
        return [fallback] if fallback else []
    cat_rank = {"tech": 0, "form": 1}

    def _sort_key(item):
        tag, (score, cat) = item
        return (cat_rank.get(cat, 2), -score, TAG_ORDER.index(tag))

    ordered = sorted(scores.items(), key=_sort_key)
    return [tag for tag, _ in ordered[:6]]


ARTICLE_TYPE_RULES: list[tuple[str, str]] = [
    ("版本更新", r"更新|升级|版本|发布.{0,8}v?\d|v\d+\.\d+|release|新增.{0,6}功能"),
    ("评测对比", r"评测|实测|测评|对比|横评|选型|哪个好|pk\b|vs\b|体验"),
    ("项目清单", r"盘点|合集|清单|汇总|推荐|top\s*\d+|十大|\d+\s*个|一周|精选|周报|日报|月度|必看"),
    ("教程实战", r"教程|手把手|实战|入门|指南|如何|怎么|从零|保姆级|搭建|部署|安装|使用|上手"),
    ("新项目首发", r"首发|开源|发布|上线|推出|亮相|登场|重磅|新项目|new"),
]
ARTICLE_TYPES = ["新项目首发", "版本更新", "项目清单", "教程实战", "评测对比", "行业动态"]


def classify_article_type(title: str, text: str = "") -> str:
    t = (title or "").lower()
    for label, pat in ARTICLE_TYPE_RULES:
        if re.search(pat, t, re.I):
            return label
    # 标题未命中时，用正文开头少量信号做兜底（避免长篇正文误伤）
    head = (text or "")[:200].lower()
    if re.search(r"教程|手把手|实战|入门|指南", head):
        return "教程实战"
    if re.search(r"盘点|合集|汇总|推荐", head):
        return "项目清单"
    return "行业动态"


# ─────────────────────────────────────────────────────────────
# 许可协议与商业评分
# ─────────────────────────────────────────────────────────────

_LICENSE_RISK_MAP = {
    # low
    "mit": "low", "apache-2.0": "low", "bsd-2-clause": "low", "bsd-3-clause": "low",
    "isc": "low", "0bsd": "low", "unlicense": "low", "cc0-1.0": "low", "zlib": "low",
    "bsl-1.0": "low", "postgresql": "low", "artistic-2.0": "low", "wtfpl": "low",
    "cc-by-4.0": "low",
    # medium
    "mpl-2.0": "medium", "lgpl-2.1": "medium", "lgpl-3.0": "medium", "epl-2.0": "medium",
    "cc-by-sa-4.0": "medium", "eupl-1.2": "medium",
    # high
    "gpl-2.0": "high", "gpl-3.0": "high", "agpl-3.0": "high", "sspl-1.0": "high",
    "busl-1.1": "high", "elastic-2.0": "high", "cc-by-nc-4.0": "high", "cc-by-nc-sa-4.0": "high",
    "osl-3.0": "high",
}
_STRONG_HIGH_RISK = {"agpl-3.0", "sspl-1.0", "busl-1.1", "elastic-2.0", "cc-by-nc-4.0", "cc-by-nc-sa-4.0"}

LICENSE_NOTES = {
    "low": "宽松许可：商业使用、修改、分发风险低（需保留版权与许可声明）",
    "medium": "弱著佐权：修改库文件需开源，服务/内容层一般可商用，需谨慎",
    "high": "强著佐权/非商业限制：分发或提供网络服务可能触发开源或不可商用，商用前务必确认",
    "unknown": "未获取到许可信息（可能未声明 LICENSE），默认保留所有权利，商用前请联系作者",
}


def assess_license(spdx: str = "", name: str = "", metadata_ok: bool = True) -> dict:
    spdx_l = (spdx or "").strip().lower()
    if not spdx_l or spdx_l in ("noassertion", "other", "none"):
        risk = "unknown"
        note = LICENSE_NOTES["unknown"]
    else:
        risk = _LICENSE_RISK_MAP.get(spdx_l, "unknown")
        if risk == "unknown":
            note = f"未识别的许可协议（{name or spdx_l}），需人工核实商用条款"
        else:
            note = LICENSE_NOTES[risk]
    return {
        "spdx": spdx_l,
        "name": (name or spdx or "").strip(),
        "commercial_risk": risk,
        "commercial_note": note,
        "metadata_ok": bool(metadata_ok),
    }


def _score_license(project: dict) -> tuple[int, str]:
    lic = project.get("license") or {}
    risk = lic.get("commercial_risk") or "unknown"
    spdx = (lic.get("spdx") or "").lower()
    label = lic.get("name") or spdx or "未声明"
    if risk == "low":
        return 20, f"{label} 属宽松许可，可商用"
    if risk == "medium":
        return 13, f"{label} 属弱著佐权，修改库文件需开源"
    if risk == "high":
        if spdx in _STRONG_HIGH_RISK:
            return 4, f"{label} 属强限制许可（网络服务/非商业限制），商用风险高"
        return 8, f"{label} 属强著佐权，分发或 SaaS 化需开源"
    if project.get("meta_status") == "ok":
        return 2, "仓库未声明 License，默认保留所有权利"
    return 8, "尚未获取 License 信息，需人工核实"


def _score_maturity(project: dict, now: dt.datetime | None = None) -> tuple[int, str]:
    now = now or _now_dt()
    if project.get("archived"):
        return 0, "仓库已归档"
    score = 0
    reasons: list[str] = []
    pushed = _parse_iso(project.get("pushed_at"))
    if pushed:
        days = max(0, (now - pushed).days)
        if days <= 7:
            score += 12
            reasons.append("近 7 天有提交")
        elif days <= 30:
            score += 10
            reasons.append(f"{days} 天前有提交")
        elif days <= 90:
            score += 7
            reasons.append(f"{days} 天前有提交")
        elif days <= 365:
            score += 4
            reasons.append(f"{days} 天前有提交")
        else:
            score += 1
            reasons.append("超过 1 年未提交")
    else:
        score += 2
        reasons.append("暂无活跃数据")
    latest = project.get("latest_release") or {}
    released = _parse_iso(latest.get("published_at"))
    if released:
        rdays = max(0, (now - released).days)
        if rdays <= 90:
            score += 4
            reasons.append("近 90 天发过 Release")
        elif rdays <= 365:
            score += 2
            reasons.append("近 1 年发过 Release")
        else:
            score += 1
    elif project.get("releases_count"):
        score += 2
    contrib = _safe_int(project.get("contributors_count"))
    if contrib >= 20:
        score += 4
        reasons.append(f"贡献者 {contrib} 人")
    elif contrib >= 5:
        score += 3
        reasons.append(f"贡献者 {contrib} 人")
    elif contrib >= 1:
        score += 1
    if project.get("is_fork"):
        reasons.append("为 fork 仓库")
    return min(20, score), "；".join(reasons) or "暂无活跃度数据"


def _score_ease(project: dict) -> tuple[int, str]:
    readme = project.get("readme") or {}
    if project.get("meta_status") != "ok" and not readme.get("excerpt"):
        return 0, "尚未获取 README / 仓库结构"
    score = 0
    reasons: list[str] = []
    if readme.get("excerpt"):
        score += 3
    if readme.get("has_zh"):
        score += 4
        reasons.append("提供中文说明")
    if readme.get("install_cmds"):
        score += 5
        reasons.append("有明确安装命令")
    if readme.get("has_docker"):
        score += 5
        reasons.append("提供 Docker 部署")
    if readme.get("has_demo") or project.get("homepage"):
        score += 4
        reasons.append("有 Demo/官网")
    if readme.get("has_docs") or readme.get("has_examples"):
        score += 4
        reasons.append("有文档/示例")
    return min(25, score), "、".join(reasons) or "仅有基础 README"


_TAG_PATH_RULES: list[tuple[set[str], str, str]] = [
    ({"应用/产品", "自动化/工作流", "Agent", "RAG/知识库", "MCP"}, "私有化部署服务",
     "可面向企业/个人做本地部署、配置与定制交付"),
    ({"框架/SDK", "工具/CLI", "编程助手", "插件"}, "插件 / API 封装",
     "把项目能力封装成插件、API 或集成到现有产品"),
    ({"大模型/LLM", "模型/权重", "推理加速/部署", "端侧/本地部署", "训练/微调", "语音/音乐",
      "图像生成", "视频生成", "3D/数字人", "多模态"}, "内容测评 + 部署托管",
     "围绕模型能力做实测内容、课程或算力/部署托管"),
    ({"数据/数据集"}, "数据服务 / 评测", "数据集整理、评测榜单、数据咨询"),
    ({"教程/资源"}, "教程 / 课程", "整理成体系化教程、课程或付费专栏"),
]


def recommend_paths(project: dict) -> list[dict]:
    tags = set(project.get("tags") or [])
    lic = project.get("license") or {}
    risk = lic.get("commercial_risk") or "unknown"
    caution = ""
    if risk == "high":
        caution = "（⚠ 强限制许可，直接商用/分发需评估风险）"
    elif risk == "unknown":
        caution = "（⚠ 未确认 License，商用前先联系作者授权）"

    paths: list[dict] = [{
        "path": "内容选题（公众号 / 短视频）",
        "reason": "把项目定位、亮点与上手方式写成速览卡，直接转化为选题素材",
    }]
    matched: list[tuple[int, str, str]] = []
    for rule_tags, path, reason in _TAG_PATH_RULES:
        common = sorted(tags & rule_tags)
        if common:
            matched.append((len(common), path, f"命中标签：{'、'.join(common[:3])}；{reason}"))
    matched.sort(key=lambda x: -x[0])
    for _, path, reason in matched:
        if len(paths) >= 3:
            break
        if any(p["path"] == path for p in paths):
            continue
        paths.append({"path": path, "reason": reason + caution})
    if len(paths) == 1 and not matched:
        paths.append({
            "path": "选型 / 二次开发线索",
            "reason": "结合 Stars、活跃度与许可风险，评估是否适合集成或二次开发" + caution,
        })
    return paths[:3]


def star_velocity(project: dict, now: dt.datetime | None = None) -> dict:
    """根据 star_history 计算近期增速（7 日快照差值，可用时退回最早快照）"""
    now = now or _now_dt()
    hist = sorted(
        [h for h in (project.get("star_history") or []) if isinstance(h, dict) and h.get("date")],
        key=lambda h: h["date"],
    )
    latest = hist[-1] if hist else None
    result = {"gain": 0, "pct": 0.0, "span": 0, "has_history": len(hist) >= 2}
    if len(hist) < 2 or not latest:
        return result
    latest_d = _parse_iso(latest["date"])
    latest_stars = _safe_int(latest.get("stars"))
    cutoff = (latest_d or now) - dt.timedelta(days=7)
    base = None
    for h in hist[:-1]:
        hd = _parse_iso(h["date"])
        if hd and hd <= cutoff:
            base = h
    if not base:
        # 历史不足 7 天：用最早快照，并要求至少间隔 1 天
        first = hist[0]
        fd = _parse_iso(first["date"])
        if fd and latest_d and (latest_d - fd).days >= 1:
            base = first
    if not base:
        return result
    base_stars = _safe_int(base.get("stars"))
    gain = latest_stars - base_stars
    span = max(1, ((latest_d or now) - (_parse_iso(base["date"]) or now)).days)
    result.update({
        "gain": gain,
        "pct": round((gain / max(1, base_stars)) * 100, 1),
        "span": span,
        "from_date": base["date"],
        "to_date": latest["date"],
    })
    return result


def _score_heat(project: dict, now: dt.datetime | None = None) -> tuple[int, str]:
    stars = _safe_int(project.get("stars"))
    vel = star_velocity(project, now)
    gain = _safe_int(vel.get("gain"))
    reasons: list[str] = []
    if stars > 0:
        base = min(12, int(round(math.log10(stars + 1) / 5.0 * 12)))
        reasons.append(f"Stars {stars}")
    else:
        base = 0
    v = 0
    if gain >= 500:
        v = 6
    elif gain >= 100:
        v = 5
    elif gain >= 20:
        v = 4
    elif gain >= 5:
        v = 2
    elif gain > 0:
        v = 1
    if gain > 0:
        reasons.append(f"近 {vel.get('span') or 7} 日 +{gain} Stars")
    mentions = _safe_int(project.get("mention_count"))
    sources = len(project.get("source_accounts") or [])
    social = min(2, (2 if sources >= 2 else (1 if sources >= 1 else 0)))
    if sources >= 2:
        reasons.append(f"{sources} 个来源提及")
    if stars == 0 and not reasons:
        return min(6, mentions * 2 + sources), "暂无 GitHub 数据，按公众号提及度估算"
    return min(20, base + v + social), "；".join(reasons) or "暂无热度数据"


def _score_monetize(project: dict, paths: list[dict] | None = None) -> tuple[int, str]:
    paths = paths if paths is not None else recommend_paths(project)
    score = 0
    reasons: list[str] = []
    sig = project.get("commercial_signals") or {}
    signs = sum(1 for k in ("has_pricing", "has_cloud", "has_enterprise", "has_sponsor") if sig.get(k))
    if signs:
        add = min(6, signs * 2)
        score += add
        reasons.append("检测到官网定价/云服务/企业版/赞助等商业化信号")
    if project.get("homepage"):
        score += 3
        reasons.append("有官网/产品主页")
    if paths:
        score += min(4, 2 + max(0, len(paths) - 1))
        reasons.append(f"匹配变现路径：{paths[0]['path']}")
    risk = (project.get("license") or {}).get("commercial_risk") or "unknown"
    if risk == "low":
        score += 3
    elif risk == "medium":
        score += 2
    elif risk == "unknown":
        score += 1
    if _safe_int(project.get("stars")) >= 500:
        score += 2
    if project.get("topics") or project.get("tags"):
        score += 1
    return min(15, score), "；".join(reasons) or "暂未发现明确商业化信号"


def _compute_stage(project: dict, now: dt.datetime | None = None) -> str:
    now = now or _now_dt()
    first = _parse_iso(project.get("first_seen"))
    last = _parse_iso(project.get("last_seen"))
    days_first = (now - first).days if first else 9999
    days_last = (now - last).days if last else 9999
    vel = star_velocity(project, now)
    gain = _safe_int(vel.get("gain"))
    pct = _safe_float(vel.get("pct"))
    stars = _safe_int(project.get("stars"))
    recent_mentions = 0
    for m in project.get("mentions") or []:
        pt = _parse_iso(m.get("publish_time"))
        if pt and (now - pt).days <= 7:
            recent_mentions += 1
    if days_last > 30 and gain <= 0:
        return "降温"
    if (gain >= 100 and pct >= 10) or (gain >= 500):
        return "爆发"
    if days_first <= 7 and gain < 20 and recent_mentions <= 2 and stars < 1000:
        return "萌芽"
    if gain >= 20 or pct >= 5 or recent_mentions >= 2 or days_first <= 14:
        return "升温"
    if stars >= 10000 or days_first > 60:
        return "成熟"
    return "升温"


def recompute_project_score(project: dict, now: dt.datetime | None = None) -> dict:
    """重算五维评分卡（总分 100）并写回 project['score']"""
    now = now or _now_dt()
    paths = recommend_paths(project)
    dims = {}

    lic_score, lic_reason = _score_license(project)
    dims["license"] = {"label": "商用许可合规", "score": lic_score, "max": 20, "reason": lic_reason}

    mat_score, mat_reason = _score_maturity(project, now)
    dims["maturity"] = {"label": "工程活跃度", "score": mat_score, "max": 20, "reason": mat_reason}

    ease_score, ease_reason = _score_ease(project)
    dims["ease"] = {"label": "开箱易用度", "score": ease_score, "max": 25, "reason": ease_reason}

    heat_score, heat_reason = _score_heat(project, now)
    dims["heat"] = {"label": "热度与趋势", "score": heat_score, "max": 20, "reason": heat_reason}

    mon_score, mon_reason = _score_monetize(project, paths)
    dims["monetize"] = {"label": "商业意图与路径", "score": mon_score, "max": 15, "reason": mon_reason}

    total = sum(d["score"] for d in dims.values())
    score = {
        "total": total,
        "dims": dims,
        "stage": _compute_stage(project, now),
        "paths": paths,
        "computed_at": now.isoformat(timespec="seconds"),
        "note": "启发式评估，仅供参考，不构成投资或法律建议；许可条款以仓库 LICENSE 原文为准",
    }
    project["score"] = score
    return score


# ─────────────────────────────────────────────────────────────
# 项目对象 / 提及维护
# ─────────────────────────────────────────────────────────────

def new_project(repo: dict, pub_iso: str, account: str, article_id: str) -> dict:
    return {
        "repo_id": repo["repo_id"],
        "platform": repo["platform"],
        "kind": repo.get("kind", "repo"),
        "owner": repo["owner"],
        "name": repo["name"],
        "full_name": f"{repo['owner']}/{repo['name']}",
        "full_name_first": "",
        "url": repo["url"],
        "gh_id": None,
        "description": "",
        "summary_zh": "",
        "intro": "",
        "intro_source": "",
        "language": "",
        "topics": [],
        "tags": [],
        "tag_freq": {},
        "license": {
            "spdx": "", "name": "", "commercial_risk": "unknown",
            "commercial_note": LICENSE_NOTES["unknown"], "metadata_ok": False,
        },
        "license_baseline": {},
        "stars": 0, "forks": 0, "open_issues": 0, "subscribers": 0,
        "created_at": "", "pushed_at": "", "updated_at": "",
        "archived": False, "is_fork": False, "default_branch": "",
        "homepage": "", "owner_type": "", "owner_avatar": "",
        "latest_release": {}, "releases_count": 0, "contributors_count": 0,
        "readme": {
            "excerpt": "", "intro": "", "has_zh": False, "install_cmds": [], "has_docker": False,
            "has_compose": False, "has_demo": False, "has_docs": False,
            "has_examples": False, "has_env_example": False, "demo_url": "",
        },
        "commercial_signals": {
            "has_pricing": False, "has_cloud": False, "has_enterprise": False, "has_sponsor": False,
        },
        "first_seen": pub_iso,
        "last_seen": pub_iso,
        "first_account": account,
        "first_article_id": article_id,
        "source_accounts": [account] if account else [],
        "mention_count": 0,
        "mentions": [],
        "watched": False,
        "pipeline": {
            "stage": "inbox", "priority": "P2", "verdict": "", "next_action": "",
            "note": "", "updated_at": "",
        },
        "star_history": [],
        "star_history_est": [],
        "stargazer_synced_at": "",
        "meta_status": "pending",
        "meta_error": "",
        "meta_refreshed_at": "",
        "ai": None,
        "score": {},
    }


def _add_mention(project: dict, article: dict, repo_info: dict, tags: list[str], pub_iso: str) -> None:
    aid = article["id"]
    mentions = [m for m in (project.get("mentions") or []) if m.get("article_id") != aid]
    mentions.append({
        "article_id": aid,
        "account": article.get("account", ""),
        "title": article.get("title", ""),
        "link": article.get("link", ""),
        "publish_time": article.get("publish_time") or 0,
        "publish_date": article.get("publish_date", ""),
        "role": repo_info.get("role", "mention"),
        "context": repo_info.get("context", ""),
        "tags": list(tags),
    })
    mentions.sort(key=lambda m: (m.get("publish_time") or 0, m.get("article_id", "")))
    project["mentions"] = mentions[-400:]
    project["mention_count"] = len(project["mentions"])

    # 首次 / 最近提及
    first = _parse_iso(project.get("first_seen"))
    pub_dt = _parse_iso(pub_iso)
    if not first or (pub_dt and pub_dt < first):
        project["first_seen"] = pub_iso
        project["first_account"] = article.get("account", "")
        project["first_article_id"] = aid
    last = _parse_iso(project.get("last_seen"))
    if not last or (pub_dt and pub_dt > last):
        project["last_seen"] = pub_iso

    accounts = project.setdefault("source_accounts", [])
    acc = article.get("account", "")
    if acc and acc not in accounts:
        accounts.append(acc)

    # 标签累积
    freq = project.setdefault("tag_freq", {})
    for t in tags or []:
        freq[t] = _safe_int(freq.get(t)) + 1
    project["tags"] = sorted(freq.keys(), key=lambda t: (-_safe_int(freq.get(t)), TAG_ORDER.index(t) if t in TAG_ORDER else 99, t))[:8]

    # 中文摘要上下文：优先用主角链接的上下文，其次任意上下文 / 文章摘要
    ctx = (repo_info.get("context") or "").strip()
    if ctx and (not project.get("summary_zh") or (repo_info.get("role") == "featured" and len(ctx) > len(project.get("summary_zh") or ""))):
        project["summary_zh"] = ctx[:240]
    elif not project.get("summary_zh") and (article.get("digest") or article.get("title")):
        project["summary_zh"] = (article.get("digest") or article.get("title") or "")[:240]
    # 文章写入时若尚未有中文摘要，先用首次上下文占位
    if not project.get("summary_zh") and ctx:
        project["summary_zh"] = ctx[:240]


# ─────────────────────────────────────────────────────────────
# 正文受限 / 正文无仓库链接文章的「检索补全」映射
# ─────────────────────────────────────────────────────────────
# 背景：部分公众号文章正文受「作者隐私设置」限制（外部只能拿到 SPA 壳页面），
# 或项目地址只写在代码块/图片/站外页面里，自动抽取拿不到 GitHub 链接。
# 这里收录人工结合公开检索核实过的文章 → 仓库映射（key 为规范化后的文章链接）。
# 补录结果写入 article["recovered"]，不伪装成正文抽取结果，UI 会标注「检索补全项目」。
# 新增条目格式：
#   "<规范化文章链接>": {
#       "restricted": "作者隐私设置限制（页面无正文）",   # 可选：标记正文受限原因
#       "note": "补录说明（展示在文章卡片与项目中文摘要）",
#       "repos": [{"platform": "github", "owner": "...", "name": "...", "context": "可选简介"}],
#   }
# 注意：repos 留空表示仅确认正文受限、暂无可核实仓库（UI 仍会显示「正文受限」徽章）。
RECOVERY_MAP: dict[str, dict] = {
    # 2026-09-28 自媒体 AI 讲解视频 skill（正文受限）
    "https://mp.weixin.qq.com/s/1mfM09l2kitu6BMY8vv7yw": {
        "restricted": "作者隐私设置限制（页面无正文）",
        "note": "正文受「作者隐私设置」限制无法读取；项目经公开检索核实补录",
        "repos": [{"platform": "github", "owner": "Vincentwei1021", "name": "anything2explainer",
                   "context": "anything2explainer：把自媒体内容做成 AI 讲解视频的开源 Skill"}],
    },
    # 2026-10-13 REA 开源 12 个传统软件（正文只给了 getartcraft.com 综合链接）
    "https://mp.weixin.qq.com/s/vMAB-Sw5MBLyUhBiXG58sQ": {
        "note": "正文仅给出 getartcraft.com 综合链接；12 个 Craft 应用经检索核实归属于 GitHub 组织 storytold",
        "repos": [
            {"platform": "github", "owner": "storytold", "name": "photocraft", "context": "PhotoCraft：纯 Rust 开源图像编辑（Photoshop 替代）"},
            {"platform": "github", "owner": "storytold", "name": "vectorcraft", "context": "VectorCraft：纯 Rust 开源矢量图形设计（Illustrator 替代）"},
            {"platform": "github", "owner": "storytold", "name": "filmcraft", "context": "FilmCraft：纯 Rust 开源非线性视频剪辑（Premiere 替代）"},
            {"platform": "github", "owner": "storytold", "name": "effectcraft", "context": "EffectCraft：纯 Rust 开源动效与合成（After Effects 替代）"},
            {"platform": "github", "owner": "storytold", "name": "designcraft", "context": "DesignCraft：纯 Rust 开源页面与排版设计（InDesign 替代）"},
            {"platform": "github", "owner": "storytold", "name": "lightcraft", "context": "LightCraft：纯 Rust 开源无损照片调整（Lightroom 替代）"},
            {"platform": "github", "owner": "storytold", "name": "wordcraft", "context": "WordCraft：纯 Rust 开源文档编辑（Word 替代）"},
            {"platform": "github", "owner": "storytold", "name": "soundcraft", "context": "SoundCraft：纯 Rust 开源数字音频工作站（DAW）"},
            {"platform": "github", "owner": "storytold", "name": "deckcraft", "context": "DeckCraft：纯 Rust 开源演示文稿制作（PowerPoint 替代）"},
            {"platform": "github", "owner": "storytold", "name": "cadcraft", "context": "CADCraft：纯 Rust 开源 CAD 制图工具"},
            {"platform": "github", "owner": "storytold", "name": "gridcraft", "context": "GridCraft：纯 Rust 开源电子表格（Excel 替代）"},
            {"platform": "github", "owner": "storytold", "name": "pdfcraft", "context": "PdfCraft：纯 Rust 开源 PDF 阅读与编辑器"},
        ],
    },
    # 2026-10-16 4.2k★ 按内容描述搜索文件（正文受限）
    "https://mp.weixin.qq.com/s/j5QNFWwHxyAasjYJkEEITg": {
        "restricted": "作者隐私设置限制（页面无正文）",
        "note": "正文受「作者隐私设置」限制无法读取；项目经公开检索核实补录",
        "repos": [{"platform": "github", "owner": "ARahim3", "name": "DigUp",
                   "context": "DigUp：根据内容描述在电脑里搜索任意格式文件"}],
    },
    # 2026-10-20 7.7k★ 自带 MCP 的开源 CAD（正文受限）
    "https://mp.weixin.qq.com/s/I0JL9m-aKF0pxZWJbjl8pQ": {
        "restricted": "作者隐私设置限制（页面无正文）",
        "note": "正文受「作者隐私设置」限制无法读取；项目经公开检索核实补录",
        "repos": [{"platform": "github", "owner": "tangency-labs", "name": "solidcraft",
                   "context": "SolidCraft：自带 MCP、把人和 Agent 放进同一个工作台的开源 CAD"}],
    },
    # 2026-10-26 4.2k★ 照片定位开源 skill（正文受限）
    "https://mp.weixin.qq.com/s/d0HzVRqs79ViPp4yfuhS5g": {
        "restricted": "作者隐私设置限制（页面无正文）",
        "note": "正文受「作者隐私设置」限制无法读取；项目经公开检索核实补录",
        "repos": [{"platform": "github", "owner": "oldcircle", "name": "geo-sleuth",
                   "context": "geo-sleuth：让 Agent 根据照片内容推断拍摄地点的开源 Skill"}],
    },
    # 2026-11-03 5 个开源 Skill（正文受限，暂未找到确定的主仓库）
    "https://mp.weixin.qq.com/s/Dk_etLRjy6YN6Q1xMYIoig": {
        "restricted": "作者隐私设置限制（页面无正文）",
        "note": "正文受「作者隐私设置」限制无法读取，且未找到可确认的主仓库",
        "repos": [],
    },
    # 2026-11-06 1w★ 专治 AI 网页模板味（正文受限）
    "https://mp.weixin.qq.com/s/RxL0JGzxoUXNjsHrCvPjzQ": {
        "restricted": "作者隐私设置限制（页面无正文）",
        "note": "正文受「作者隐私设置」限制无法读取；项目经公开检索核实补录",
        "repos": [{"platform": "github", "owner": "Nutlope", "name": "hallmark",
                   "context": "Hallmark：专治 AI 生成网页模板味的开源设计 Skill"}],
    },
    # 2026-11-13 26.5k★ 263 种格式转换器（正文受限）
    "https://mp.weixin.qq.com/s/HNSEHjINGXbudh6rIE4iMQ": {
        "restricted": "作者隐私设置限制（页面无正文）",
        "note": "正文受「作者隐私设置」限制无法读取；项目经公开检索核实补录",
        "repos": [{"platform": "github", "owner": "KnifeLemon", "name": "Filee",
                   "context": "Filee：支持 263 种格式的开源文件转换器，配套 Skill/CLI"}],
    },
    # 2026-11-16 Google 开源 AI 网页开发 skill（正文可读但无 GitHub 链接）
    "https://mp.weixin.qq.com/s/TERpANsLSYpOSdOGhf-wrQ": {
        "note": "正文未给出仓库链接；项目经公开检索核实为 googlechrome/modern-web-guidance",
        "repos": [{"platform": "github", "owner": "googlechrome", "name": "modern-web-guidance",
                   "context": "modern-web-guidance：Google 开源的 AI 网页开发 Skill，专注交互体验与浏览器兼容"}],
    },
    # 2026-11-21 20.6k★ 解锁消费级显卡隐藏算力（正文受限）
    "https://mp.weixin.qq.com/s/6Z9JUYjjt9YfGhIUvI_ZgA": {
        "restricted": "作者隐私设置限制（页面无正文）",
        "note": "正文受「作者隐私设置」限制无法读取；项目经公开检索核实补录",
        "repos": [{"platform": "github", "owner": "Zagitta", "name": "gpu-unlock",
                   "context": "gpu-unlock：解锁消费级显卡隐藏算力，Tensor 吞吐翻倍的底层工具"}],
    },
    # 2026-11-23 1996 年的中国论文里就有多 Agent（正文受限，暂未找到确定仓库）
    "https://mp.weixin.qq.com/s/tLjxekSWx3I6v6ICaICarA": {
        "restricted": "作者隐私设置限制（页面无正文）",
        "note": "正文受「作者隐私设置」限制无法读取，且未找到可确认的主仓库",
        "repos": [],
    },
    # 2026-11-27 24 万人下载的轻量化 AI 桌宠（正文受限）
    "https://mp.weixin.qq.com/s/BI_J83FHEErwSEP2lSx9sA": {
        "restricted": "作者隐私设置限制（页面无正文）",
        "note": "正文受「作者隐私设置」限制无法读取；项目经公开检索核实补录",
        "repos": [{"platform": "github", "owner": "qianyiai", "name": "KuroCat",
                   "context": "KuroCat：轻量化开源 AI 桌宠小黑猫，能接管键盘互动"}],
    },
    # 2026-12-02 亚马逊首个开放权重旗舰模型（正文受限，非 GitHub 项目）
    "https://mp.weixin.qq.com/s/2PipJD5Fm78cfh6U-Fr4DA": {
        "restricted": "作者隐私设置限制（页面无正文）",
        "note": "正文受「作者隐私设置」限制无法读取；模型托管在 HuggingFace，经公开检索核实补录",
        "repos": [{"platform": "huggingface", "owner": "Amazon-FMR", "name": "Ergo", "kind": "model",
                   "context": "Amazon Ergo：亚马逊首个开放权重旗舰大模型"}],
    },
    # 2026-12-05 DeepSeek 开源推理框架（正文受限）
    "https://mp.weixin.qq.com/s/LJ1BIBtvDVmIgsI2EP8FXw": {
        "restricted": "作者隐私设置限制（页面无正文）",
        "note": "正文受「作者隐私设置」限制无法读取；项目经公开检索核实补录",
        "repos": [{"platform": "github", "owner": "deepseek-ai", "name": "DeepInfer",
                   "context": "DeepInfer：DeepSeek 开源的推理框架，支持华为昇腾等国产卡"}],
    },
    # 2026-12-14 在安卓上跑 iOS 应用（正文受限）
    "https://mp.weixin.qq.com/s/iTFE8pVnm2WKmGA3M5xXvA": {
        "restricted": "作者隐私设置限制（页面无正文）",
        "note": "正文受「作者隐私设置」限制无法读取；项目经公开检索核实补录",
        "repos": [{"platform": "github", "owner": "tiann", "name": "iDroid",
                   "context": "iDroid：不用刷机，在安卓手机上直接运行 iOS 应用的开源项目"}],
    },
}


def _recovery_repos(entry: dict) -> list[dict]:
    """把 RECOVERY_MAP 里的仓库描述规整成 extract_repos_from_html 同构结构（含 role/context）"""
    specs = [s for s in (entry.get("repos") or []) if isinstance(s, dict)]
    total = len(specs)
    out: list[dict] = []
    for spec in specs:
        repo = _normalize_repo(
            str(spec.get("platform") or "github"), str(spec.get("owner") or ""),
            str(spec.get("name") or ""), str(spec.get("kind") or ""),
        )
        if not repo:
            continue
        out.append({
            **repo,
            "role": "featured" if total == 1 else "mention",
            "context": _clean_ws(str(spec.get("context") or entry.get("note") or ""))[:220],
        })
    return out


def _attach_repos(article: dict, repos: list[dict], projects: dict, tags: list[str],
                  pub_iso: str, now_dt: dt.datetime | None = None,
                  recovered: dict | None = None) -> tuple[int, int]:
    """把一批仓库挂到文章与项目（新建项目 / 追加提及 / 重算评分），返回 (新增项目数, 新增提及数)"""
    new_p = 0
    mentions = 0
    account = article.get("account", "")
    for repo in repos:
        rid = repo["repo_id"]
        p = projects.get(rid)
        if p is None:
            p = new_project(repo, pub_iso, account, article["id"])
            projects[rid] = p
            new_p += 1
        _add_mention(p, article, repo, tags, pub_iso)
        recompute_project_score(p, now_dt)
        mentions += 1
    if recovered is not None:
        article["recovered"] = recovered
    return new_p, mentions


def recover_missing_projects(now_dt: dt.datetime | None = None) -> dict:
    """按 RECOVERY_MAP 给已入库的无项目/受限文章补录仓库与受限标记，并落盘。

    幂等：已有项目的文章不会被覆盖；已补录过的不会重复新增项目。
    返回 {"articles": 标记受限数, "recovered_articles": 补录文章数, "new_projects": 新增项目数}。
    """
    now_dt = now_dt or _now_dt()
    stats = {"articles": 0, "recovered_articles": 0, "new_projects": 0, "items": []}
    with _STORE_LOCK:
        articles = _load_articles()
        projects = _load_projects()
        changed = False
        for art in articles:
            norm = normalize_wechat_url(art.get("link") or "")
            entry = RECOVERY_MAP.get(norm)
            if not entry:
                continue
            reason = entry.get("restricted")
            if reason and not art.get("content_restricted"):
                art["content_restricted"] = True
                art["restricted_reason"] = reason
                art["content_source"] = "restricted"
                art["content_missing"] = False
                # 受限页面抓到的多为空白/菜单伪文本，清掉以免污染摘要
                art["content_excerpt"] = art.get("digest") or ""
                stats["articles"] += 1
                changed = True
            if art.get("projects"):
                continue
            repos = _recovery_repos(entry)
            if not repos:
                continue
            pub_iso = _ts_to_iso(_safe_int(art.get("publish_time")))
            tags = classify_tags(
                title=art.get("title", ""), digest=art.get("digest", ""),
                text=entry.get("note", ""), fallback="开源项目",
            ) or ["开源项目"]
            recovered = {
                "source": "web_search",
                "note": entry.get("note", ""),
                "at": _iso_now(),
                "repos": [r["repo_id"] for r in repos][:20],
            }
            new_p, _ = _attach_repos(art, repos, projects, tags, pub_iso, now_dt, recovered=recovered)
            art["projects"] = [r["repo_id"] for r in repos]
            if "开源项目" not in (art.get("tags") or []):
                art["tags"] = list(dict.fromkeys(list(art.get("tags") or []) + ["开源项目"]))
            stats["recovered_articles"] += 1
            stats["new_projects"] += new_p
            stats["items"].append({
                "date": art.get("publish_date", ""), "title": art.get("title", ""),
                "projects": len(repos), "new_projects": new_p,
            })
            changed = True
        if changed:
            _save_articles(articles)
            _save_projects(projects)
    return stats


def _merge_tags(project: dict, tags: list[str]) -> None:
    freq = project.setdefault("tag_freq", {})
    for t in tags or []:
        freq[t] = _safe_int(freq.get(t)) + 1
    project["tags"] = sorted(freq.keys(), key=lambda t: (-_safe_int(freq.get(t)), TAG_ORDER.index(t) if t in TAG_ORDER else 99, t))[:8]


def _record_star_snapshot(project: dict, now: dt.datetime | None = None) -> None:
    now = now or _now_dt()
    today = now.strftime("%Y-%m-%d")
    hist = [h for h in (project.get("star_history") or []) if isinstance(h, dict) and h.get("date") != today]
    hist.append({
        "date": today,
        "stars": _safe_int(project.get("stars")),
        "forks": _safe_int(project.get("forks")),
        "open_issues": _safe_int(project.get("open_issues")),
    })
    hist.sort(key=lambda h: h["date"])
    project["star_history"] = hist[-365:]


def project_intro(p: dict) -> tuple[str, str]:
    """项目介绍优先级：GitHub README 介绍 → GitHub About（仓库描述）→ 文章摘要兜底"""
    intro = _clean_ws(p.get("intro") or "")
    if intro:
        return intro, (p.get("intro_source") or "readme")
    readme = p.get("readme") or {}
    if "intro" in readme:
        r_intro = _clean_ws(readme.get("intro") or "")
    else:
        # 兼容未回填的旧数据：旧版只存了 readme.excerpt
        r_intro = _clean_ws(readme.get("excerpt") or "")
    if r_intro:
        return r_intro, "readme"
    desc = _clean_ws(p.get("description") or "")
    if desc:
        return desc, "about"
    art = _clean_ws(p.get("summary_zh") or "")
    if art:
        return art, "article"
    return "", ""


def _project_brief(p: dict) -> dict:
    score = p.get("score") or {}
    vel = star_velocity(p)
    lic = p.get("license") or {}
    intro, intro_source = project_intro(p)
    return {
        "repo_id": p.get("repo_id"),
        "platform": p.get("platform", "github"),
        "owner": p.get("owner", ""),
        "name": p.get("name", ""),
        "full_name": p.get("full_name") or p.get("repo_id", ""),
        "url": p.get("url", ""),
        "description": p.get("description", ""),
        "summary_zh": p.get("summary_zh", ""),
        "intro": intro,
        "intro_source": intro_source,
        "language": p.get("language", ""),
        "stars": _safe_int(p.get("stars")),
        "forks": _safe_int(p.get("forks")),
        "star_gain_7d": _safe_int(vel.get("gain")),
        "star_pct_7d": _safe_float(vel.get("pct")),
        "star_span_days": _safe_int(vel.get("span")),
        "tags": p.get("tags", [])[:6],
        "license": {
            "spdx": lic.get("spdx", ""),
            "name": lic.get("name", ""),
            "commercial_risk": lic.get("commercial_risk", "unknown"),
            "commercial_note": lic.get("commercial_note", ""),
        },
        "score_total": _safe_int(score.get("total")),
        "heat_stage": score.get("stage", ""),
        "pipeline_stage": (p.get("pipeline") or {}).get("stage", "inbox"),
        "priority": (p.get("pipeline") or {}).get("priority", "P2"),
        "watched": bool(p.get("watched")),
        "mention_count": _safe_int(p.get("mention_count")),
        "source_accounts": p.get("source_accounts", []),
        "first_seen": p.get("first_seen", ""),
        "last_seen": p.get("last_seen", ""),
        "homepage": p.get("homepage", ""),
        "latest_release": p.get("latest_release") or {},
        "archived": bool(p.get("archived")),
        "meta_status": p.get("meta_status", "pending"),
        "meta_refreshed_at": p.get("meta_refreshed_at", ""),
        "has_ai": bool(p.get("ai")),
    }


def _project_summary(p: dict) -> dict:
    data = _project_brief(p)
    data.update({
        "kind": p.get("kind", "repo"),
        "topic_list": p.get("topics", [])[:10],
        "pipeline": p.get("pipeline") or {},
        "paths": (p.get("score") or {}).get("paths", []),
        "score_dims": (p.get("score") or {}).get("dims", {}),
        "readme": {
            "intro": (p.get("readme") or {}).get("intro") or (p.get("readme") or {}).get("excerpt", ""),
            "has_zh": bool((p.get("readme") or {}).get("has_zh")),
            "has_docker": bool((p.get("readme") or {}).get("has_docker")),
            "has_demo": bool((p.get("readme") or {}).get("has_demo")),
            "install_cmds": (p.get("readme") or {}).get("install_cmds", [])[:3],
        },
    })
    return data


# ─────────────────────────────────────────────────────────────
# GitHub 元数据补全
# ─────────────────────────────────────────────────────────────

def _gh_api(url: str, token: str = "", accept: str | None = None, timeout: int = 10) -> dict:
    headers = {
        "User-Agent": "wechat-mp-tools-open-source/1.0",
        "Accept": accept or "application/vnd.github+json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        resp = req.get(url, headers=headers, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": 0, "error": str(exc)[:200], "resp": None, "rate_limited": False}
    if resp.status_code == 404:
        return {"ok": False, "status": 404, "error": "not_found", "resp": resp, "rate_limited": False}
    if resp.status_code in (403, 429):
        remaining = resp.headers.get("X-RateLimit-Remaining")
        if remaining == "0" or "rate limit" in (resp.text or "").lower() or resp.status_code == 429:
            return {"ok": False, "status": resp.status_code, "error": "rate_limited", "resp": resp, "rate_limited": True}
    if resp.status_code >= 400:
        return {"ok": False, "status": resp.status_code, "error": f"HTTP {resp.status_code}", "resp": resp, "rate_limited": False}
    return {"ok": True, "status": resp.status_code, "error": "", "resp": resp, "rate_limited": False}


def _link_last_page(resp) -> int:
    try:
        link = resp.headers.get("Link", "") or ""
        m = re.search(r'[?&]page=(\d+)[^>]*>;\s*rel="last"', link)
        if m:
            return max(1, int(m.group(1)))
    except Exception:
        pass
    return 0


_README_STOP_KEYS = (
    "installation", "install", "setup", "getting started", "quick start", "quickstart",
    "usage", "how to use", "features", "feature", "highlights", "key features",
    "docs", "doc", "documentation", "table of contents", "contents",
    "project structure", "directory structure", "structure", "architecture", "tech stack",
    "screenshots", "screenshot", "demos", "demo", "examples", "example", "roadmap",
    "changelog", "change log", "contributing", "contributions", "contribution",
    "license", "licence", "acknowledgements", "acknowledgments", "faq", "requirements",
    "prerequisites", "benchmark", "performance", "deployment", "deploy", "configuration",
    "config", "environment variables", "testing", "tests", "sponsors", "sponsor", "contact",
    "安装", "安装步骤", "安装指南", "安装教程", "快速开始", "快速上手", "使用方法", "使用说明", "使用指南", "用法",
    "功能", "功能特性", "功能介绍", "主要功能", "核心功能", "核心特性", "特性", "特点", "亮点", "文档", "项目文档", "文档目录", "目录",
    "项目结构", "目录结构", "架构", "系统架构", "技术架构", "技术栈", "截图", "界面截图", "演示",
    "示例", "样例", "案例", "路线图", "更新日志", "变更日志", "贡献", "贡献指南", "参与贡献",
    "许可", "许可证", "开源协议", "协议", "致谢", "鸣谢", "常见问题", "环境要求", "环境变量",
    "配置", "配置说明", "部署", "部署方式", "运行", "启动", "测试", "基准", "性能", "赞助",
    "联系", "联系方式", "star history",
)


def _is_intro_stop_heading(text: str) -> bool:
    norm = re.sub(r"[^\w\u4e00-\u9fff&+\s-]", " ", text or "")
    norm = re.sub(r"\s+", " ", norm).strip().lower()
    if not norm:
        return False
    for key in _README_STOP_KEYS:
        if norm == key or norm.startswith(key + " "):
            return True
        if re.match(r"[\u4e00-\u9fff]", key) and norm.startswith(key):
            return True
    return False


def _looks_like_intro_prose(line: str) -> bool:
    if len(line) < 10:
        return False
    cjk = len(re.findall(r"[\u4e00-\u9fff]", line))
    words = len(re.findall(r"[A-Za-z][A-Za-z0-9'._-]*", line))
    return cjk >= 5 or words >= 4


def _normalize_intro_text(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    text = re.sub(r"(?<=[\u4e00-\u9fff，。！？；：、）】》」』])\s+(?=[\u4e00-\u9fff，。！？；：、（【《「『])", "", text)
    text = re.sub(r"\s+(?=[，。！？；：、])", "", text)
    return text.strip()


def _extract_readme_intro(md_text: str, limit: int = 300) -> str:
    """从 README 抽取开头的项目介绍（跳过标题、徽章、目录、代码块与安装/功能等后续章节）"""
    md = (md_text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not md.strip() or limit <= 0:
        return ""
    md = re.sub(r"<!--.*?-->", " ", md, flags=re.S)
    md = re.sub(r"\A---\s*\n.*?\n---\s*\n", "", md, flags=re.S)
    md = re.sub(r"```.*?```", "\n\n", md, flags=re.S)
    md = re.sub(r"~~~.*?~~~", "\n\n", md, flags=re.S)
    md = re.sub(r"<picture\b[^>]*>.*?</picture>", " ", md, flags=re.S | re.I)
    md = re.sub(r"<a\b[^>]*>\s*<img\b[^>]*>\s*</a>", " ", md, flags=re.I)
    md = re.sub(r"<img\b[^>]*>", " ", md, flags=re.I)

    def _html_heading(m):
        inner = re.sub(r"<[^>]+>", " ", m.group(2) or "").strip()
        return "\n\n" + "#" * int(m.group(1)) + " " + inner + "\n\n"

    md = re.sub(r"<h([1-6])\b[^>]*>(.*?)</h\1>", _html_heading, md, flags=re.S | re.I)
    md = re.sub(r"<br\s*/?>", "\n", md, flags=re.I)
    md = re.sub(
        r"</?(?:p|div|center|section|article|header|footer|span|a|b|strong|em|i|u|small|sub|sup|"
        r"code|pre|ul|ol|li|blockquote|table|tr|td|th|hr|details|summary|figure|figcaption)\b[^>]*>",
        " ", md, flags=re.I,
    )
    md = html_lib.unescape(md)

    paragraphs: list[str] = []
    bullets: list[str] = []
    cur: list[str] = []

    def _flush() -> None:
        nonlocal cur
        if cur:
            para = _normalize_intro_text(" ".join(cur))
            if len(para) >= 10:
                paragraphs.append(para)
            cur = []

    lines = md.splitlines()
    for idx, raw in enumerate(lines):
        raw_line = raw.strip()
        if not raw_line:
            _flush()
            continue
        # Setext 标题（=== / --- 下划线）与分隔线
        if re.match(r"^(?:={3,}|-{3,}|\*{3,}|_{3,})$", raw_line):
            continue
        if idx + 1 < len(lines) and re.match(r"^\s*(?:={3,}|-{3,})\s*$", lines[idx + 1]):
            continue
        heading_match = re.match(r"^(#{1,6})\s+(.+?)\s*#*$", raw_line)
        if heading_match:
            _flush()
            level = len(heading_match.group(1))
            if level == 1:
                continue
            if _is_intro_stop_heading(heading_match.group(2)):
                break
            continue
        # 徽章 / 图片 / HTML 残留行
        if raw_line.startswith("![") or raw_line.startswith("[![") or raw_line.startswith("<"):
            continue
        if raw_line.startswith("|") or "](#" in raw_line:
            continue
        is_bullet = bool(re.match(r"^(?:[-*+]|\d+[.)])\s+", raw_line))
        line = raw_line
        line = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", line)
        line = re.sub(r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)", " ", line)
        line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
        line = re.sub(r"\[([^\]]+)\]\[[^\]]*\]", r"\1", line)
        line = re.sub(r"<https?://[^>]+>", " ", line)
        line = re.sub(r"https?://\S+", " ", line)
        if is_bullet:
            line = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", line)
        line = re.sub(r"^\s*>\s*", "", line)
        line = re.sub(r"(\*\*|__|\*|`)", "", line)
        line = re.sub(r"\s+", " ", line).strip()
        if not line or re.fullmatch(r"[\W_]+", line):
            continue
        # 语言切换导航 / 徽章文字残留 / 表格残留
        if len(line) <= 80 and len(re.findall(r"[|·•]", line)) >= 2 and not re.search(r"[。.!?！？]", line):
            continue
        if len(line) <= 80 and re.fullmatch(
            r"(?i)(?:(?:english|中文|简体中文|繁體中文|日本語|한국어|español|français|deutsch|русский)\s*[|·/]?\s*)+",
            line,
        ):
            continue
        if not _looks_like_intro_prose(line):
            continue
        if is_bullet:
            if len(bullets) < 4 and re.search(r"[\u4e00-\u9fff]{4,}|\b[a-zA-Z]{3,}\s+[a-zA-Z]{3,}", line):
                bullets.append(line)
            continue
        cur.append(line)
        if sum(len(x) for x in cur) >= limit:
            _flush()
            break
    _flush()

    chosen: list[str] = []
    total = 0
    for para in paragraphs:
        if chosen and total + len(para) > limit:
            break
        chosen.append(para)
        total += len(para) + 1
        if total >= min(limit, 160):
            break
    if not chosen and bullets:
        btxt = _normalize_intro_text(" ".join(bullets[:3]))
        if len(btxt) >= 10:
            chosen = [btxt]
    if not chosen:
        return ""
    intro = _normalize_intro_text(" ".join(chosen))
    if len(intro) <= limit:
        return intro
    cut = intro[:limit]
    ends = list(re.finditer(r"[。！？!?；;]|\.(?=\s|$)", cut))
    if ends and ends[-1].end() >= max(30, limit // 2):
        cut = cut[:ends[-1].end()]
    else:
        cut = cut[:limit - 1].rstrip() + "…"
    return cut.strip()


def analyze_readme(md_text: str) -> dict:
    """从 README Markdown 提取低门槛事实：中文、安装命令、Docker、Demo、文档/示例、项目介绍"""
    md = md_text or ""
    head = md[:8000]
    cjk = len(re.findall(r"[\u4e00-\u9fff]", head))
    letters = len(re.findall(r"[A-Za-z]", head))
    has_zh = cjk >= 20 or (cjk >= 8 and cjk >= letters * 0.05)

    # 去掉徽章/图片/HTML 取摘要
    text = re.sub(r"(?m)^\s*\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)\s*$", " ", md)
    text = re.sub(r"(?m)^\s*!\[[^\]]*\]\([^)]*\)\s*$", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    lines = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") and len(line) > 60:
            continue
        if re.match(r"^\[!\[|^!\[|^<img|^\[!\[", line):
            continue
        line = re.sub(r"^\#{1,6}\s*", "", line)
        line = re.sub(r"^[-*+]\s+", "", line)
        line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
        line = re.sub(r"[*_`>|]", "", line).strip()
        if len(line) >= 12:
            lines.append(line)
        if sum(len(x) for x in lines) >= 500:
            break
    excerpt = " ".join(lines)[:320]
    intro = _extract_readme_intro(md)

    install_cmds: list[str] = []
    for block in re.findall(r"```[a-zA-Z0-9_-]*\n(.*?)```", md, flags=re.S):
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            line = re.sub(r"^\$\s*", "", line)
            if len(line) > 160:
                continue
            if re.match(
                r"^(pip3?\s+install|pip\s+install|uv\s+(pip\s+install|add|sync|run)|python3?\s+-m\s+pip|"
                r"conda\s+(create|install)|npm\s+(install|i|run|create)|pnpm\s+(install|i|add|dev|dlx)|"
                r"yarn\s+(install|add|dev|create)|bun\s+(install|add|run|x)|git\s+clone|docker\s+(run|compose|pull|build)|"
                r"docker-compose|make\s+\w+|cargo\s+(install|build|run)|go\s+(install|run|get)|"
                r"brew\s+install|ollama\s+run|huggingface-cli|hf\s+download|modelscope\s+download|"
                r"curl\s+-|wget\s+|npx\s+|streamlit\s+run|gradio\s+|uvicorn\s+|python3?\s+\S+\.py)",
                line,
                flags=re.I,
            ):
                if line not in install_cmds:
                    install_cmds.append(line)
            if len(install_cmds) >= 6:
                break
        if len(install_cmds) >= 6:
            break

    low = md.lower()
    has_docker = bool(install_cmds and any(("docker" in c.lower()) for c in install_cmds)) or bool(
        re.search(r"docker\s+(run|compose)|docker-compose|dockerfile", low)
    )
    has_compose = "docker compose" in low or "docker-compose" in low
    has_zh = bool(has_zh or re.search(r"[\u4e00-\u9fff]{4,}", excerpt + " " + intro))
    demo_url = ""
    m = re.search(
        r"https?://[^\s)\"'>]*(?:demo|spaces\.huggingface\.co|huggingface\.co/spaces|modelscope\.cn/studios|"
        r"replicate\.com|streamlit\.app|gradio\.live|vercel\.app|netlify\.app)[^\s)\"'>]*",
        md,
        flags=re.I,
    )
    if m:
        demo_url = m.group(0).rstrip(".,;)")
    has_demo = bool(demo_url) or bool(re.search(r"live\s+demo|在线体验|在线演示|demo\s*地址|try\s+it", low))
    has_docs = bool(re.search(r"\bdocs?/|documentation|文档", low))
    has_examples = bool(re.search(r"\bexamples?/|examples\b|示例|样例|tutorials?/", low))
    return {
        "excerpt": excerpt,
        "intro": intro,
        "has_zh": has_zh,
        "install_cmds": install_cmds[:5],
        "has_docker": has_docker,
        "has_compose": bool(has_compose),
        "has_demo": has_demo,
        "has_docs": has_docs,
        "has_examples": has_examples,
        "has_env_example": False,
        "demo_url": demo_url,
        "readme_chars": len(md),
    }


def _fetch_raw_text(url: str, token: str = "") -> str:
    headers = {"User-Agent": "wechat-mp-tools-open-source/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        resp = req.get(url, headers=headers, timeout=10)
        if resp.status_code == 200:
            return resp.text or ""
    except Exception:
        pass
    return ""


def enrich_project(project: dict, token: str = "", settings: dict | None = None) -> tuple[bool, str]:
    """补全单个项目的 GitHub 元数据（repo / README / release / contributors / contents / star 快照）"""
    settings = settings or get_os_settings()
    now = _now_dt()
    now_iso = now.isoformat(timespec="seconds")
    if project.get("platform") != "github":
        project["meta_status"] = "unsupported"
        project["meta_refreshed_at"] = now_iso
        recompute_project_score(project, now)
        return False, "unsupported"

    owner, name = project.get("owner", ""), project.get("name", "")
    base = f"https://api.github.com/repos/{owner}/{name}"

    r = _gh_api(base, token=token)
    if not r["ok"]:
        status = "rate_limited" if r.get("rate_limited") else ("not_found" if r["status"] == 404 else "error")
        project["meta_status"] = status
        project["meta_error"] = r.get("error", "")[:200]
        project["meta_refreshed_at"] = now_iso
        recompute_project_score(project, now)
        return False, status

    data = r["resp"].json() or {}
    old_full = project.get("full_name") or f"{owner}/{name}"
    full_name = data.get("full_name") or old_full
    if not project.get("full_name_first"):
        project["full_name_first"] = full_name
    project["gh_id"] = data.get("id")
    if full_name and full_name.lower() != old_full.lower():
        logger.info("open_source: repo renamed %s -> %s", old_full, full_name)
        parts = full_name.split("/", 1)
        if len(parts) == 2:
            project["owner"], project["name"] = parts[0], parts[1]
    project["full_name"] = full_name or old_full
    project["url"] = data.get("html_url") or project.get("url")
    project["description"] = _clean_ws(data.get("description") or "")
    project["language"] = data.get("language") or ""
    project["topics"] = [str(t) for t in (data.get("topics") or [])][:20]
    project["stars"] = _safe_int(data.get("stargazers_count"))
    project["forks"] = _safe_int(data.get("forks_count"))
    project["open_issues"] = _safe_int(data.get("open_issues_count"))
    project["subscribers"] = _safe_int(data.get("subscribers_count"))
    project["created_at"] = data.get("created_at") or ""
    project["pushed_at"] = data.get("pushed_at") or ""
    project["updated_at"] = data.get("updated_at") or ""
    project["archived"] = bool(data.get("archived"))
    project["is_fork"] = bool(data.get("fork"))
    project["default_branch"] = data.get("default_branch") or ""
    project["homepage"] = _clean_ws(data.get("homepage") or "")
    owner_info = data.get("owner") or {}
    project["owner_type"] = owner_info.get("type") or ""
    project["owner_avatar"] = owner_info.get("avatar_url") or ""

    lic_raw = data.get("license") or {}
    spdx = (lic_raw.get("spdx_id") or "").strip()
    lic_name = (lic_raw.get("name") or "").strip()
    if spdx.lower() == "noassertion":
        spdx = ""
    project["license"] = assess_license(spdx=spdx, name=lic_name, metadata_ok=True)
    if not project.get("license_baseline") and (spdx or lic_name):
        project["license_baseline"] = {"spdx": spdx.lower(), "risk": project["license"]["commercial_risk"]}

    # README（raw）
    readme_data = {
        "excerpt": "", "intro": "", "has_zh": False, "install_cmds": [], "has_docker": False, "has_compose": False,
        "has_demo": False, "has_docs": False, "has_examples": False, "has_env_example": False, "demo_url": "",
    }
    readme_md = ""
    rm = _gh_api(base + "/readme", token=token, accept="application/vnd.github.raw")
    if rm["ok"]:
        readme_md = rm["resp"].text or ""
    if readme_md:
        readme_data = analyze_readme(readme_md)

    # 最新 Release 与数量
    project["latest_release"] = {}
    project["releases_count"] = 0
    rel = _gh_api(base + "/releases?per_page=1", token=token)
    if rel["ok"]:
        try:
            arr = rel["resp"].json() or []
        except Exception:
            arr = []
        if isinstance(arr, list) and arr:
            first = arr[0] or {}
            project["latest_release"] = {
                "tag_name": first.get("tag_name") or first.get("name") or "",
                "name": first.get("name") or "",
                "published_at": first.get("published_at") or first.get("created_at") or "",
                "url": first.get("html_url") or "",
            }
            last_page = _link_last_page(rel["resp"])
            project["releases_count"] = last_page or len(arr)

    # 贡献者数量（Link 尾页）
    contributors = _gh_api(base + "/contributors?per_page=1&anon=false", token=token)
    if contributors["ok"]:
        last_page = _link_last_page(contributors["resp"])
        if last_page:
            project["contributors_count"] = last_page
        else:
            try:
                arr = contributors["resp"].json() or []
                project["contributors_count"] = len(arr) if isinstance(arr, list) else 0
            except Exception:
                project["contributors_count"] = 0

    # 根目录结构（识别 Docker / .env.example / docs / examples）
    contents = _gh_api(base + "/contents/", token=token)
    root_names: list[str] = []
    if contents["ok"]:
        try:
            arr = contents["resp"].json() or []
            if isinstance(arr, list):
                root_names = [str(x.get("name") or "") for x in arr if isinstance(x, dict)]
        except Exception:
            root_names = []
    if root_names:
        low_names = {n.lower() for n in root_names}
        readme_data["has_docker"] = bool(readme_data.get("has_docker")) or bool(
            "dockerfile" in low_names or "docker-compose.yml" in low_names
            or "docker-compose.yaml" in low_names or "compose.yaml" in low_names
            or "compose.yml" in low_names or ".devcontainer" in low_names
        )
        readme_data["has_compose"] = bool(readme_data.get("has_compose")) or bool(
            "docker-compose.yml" in low_names or "docker-compose.yaml" in low_names
            or "compose.yaml" in low_names or "compose.yml" in low_names
        )
        readme_data["has_env_example"] = ".env.example" in low_names or ".env.sample" in low_names or ".env.template" in low_names
        readme_data["has_docs"] = bool(readme_data.get("has_docs")) or "docs" in low_names or "doc" in low_names
        readme_data["has_examples"] = bool(readme_data.get("has_examples")) or bool(
            {"examples", "example", "demo", "demos", "samples", "tutorials"} & low_names
        )
        if not readme_data.get("has_zh"):
            has_zh_file = any(
                re.match(r"readme[._-]?(zh|cn|chinese)", n.lower()) or "中文" in n for n in root_names
            )
            if has_zh_file:
                readme_data["has_zh"] = True
                # 用 raw.githubusercontent 拉中文 README（不占用 API 限流）
                zh_candidates = [
                    n for n in root_names
                    if re.match(r"readme[._-]?(zh|cn|chinese)", n.lower()) or "中文" in n
                ]
                branch = project.get("default_branch") or "main"
                for zn in zh_candidates[:1]:
                    raw = _fetch_raw_text(
                        f"https://raw.githubusercontent.com/{full_name}/{branch}/{urllib.parse.quote(zn)}",
                        token=token,
                    )
                    if raw:
                        zh_analysis = analyze_readme(raw)
                        readme_data["excerpt"] = zh_analysis.get("excerpt") or readme_data.get("excerpt") or ""
                        if zh_analysis.get("intro"):
                            readme_data["intro"] = zh_analysis["intro"]
                        if zh_analysis.get("install_cmds"):
                            merged = list(readme_data.get("install_cmds") or [])
                            for c in zh_analysis["install_cmds"]:
                                if c not in merged:
                                    merged.append(c)
                            readme_data["install_cmds"] = merged[:5]
                        break
    project["readme"] = readme_data

    # 项目介绍：优先 GitHub README 的介绍，没有则用仓库 About（description）
    readme_intro = _clean_ws(readme_data.get("intro") or "")
    description = _clean_ws(project.get("description") or "")
    if readme_intro:
        project["intro"] = readme_intro[:600]
        project["intro_source"] = "readme"
    elif description:
        project["intro"] = description[:600]
        project["intro_source"] = "about"
    else:
        project["intro"] = ""
        project["intro_source"] = ""

    # 商业化信号
    hp = (project.get("homepage") or "").lower()
    blob = " ".join([hp, project.get("description", "").lower(), (readme_md or "").lower()[:12000]])
    signals = {
        "has_pricing": bool(re.search(r"pricing|pricing page|/plans|价格|定价|套餐|订阅", blob))
        or bool(re.search(r"pricing|plans|subscribe", hp)),
        "has_cloud": bool(re.search(r"cloud|hosted|managed|saas|云托管|云服务|托管", blob)) or bool(
            re.search(r"cloud|app\.|platform", hp)
        ),
        "has_enterprise": bool(re.search(r"enterprise|business plan|企业版|企业级", blob)),
        "has_sponsor": bool(re.search(r"sponsor|github sponsors|赞助|捐助", blob)),
    }
    project["commercial_signals"] = signals

    # 用 GitHub description / topics / README 额外补充标签
    extra_text = " ".join([
        project.get("description", ""),
        " ".join(project.get("topics") or []),
        (readme_md or "")[:4000],
    ])
    extra_tags = classify_tags(
        title=project.get("full_name", ""),
        digest=project.get("description", ""),
        text=" ".join(project.get("topics") or []),
        extra=extra_text[:2000],
    )
    if extra_tags:
        _merge_tags(project, extra_tags)

    _record_star_snapshot(project, now)
    project["meta_status"] = "ok"
    project["meta_error"] = ""
    project["meta_refreshed_at"] = now_iso
    recompute_project_score(project, now)
    return True, "ok"


def refresh_stargazer_history(project: dict, token: str = "", max_pages: int = 3) -> tuple[bool, str]:
    """采样 GitHub stargazers 时间戳，近似还原 Star 增长历史（按页采样，避免拉全量）"""
    if project.get("platform") != "github":
        return False, "unsupported"
    full_name = project.get("full_name") or f"{project.get('owner')}/{project.get('name')}"
    base = f"https://api.github.com/repos/{full_name}/stargazers?per_page=100"
    max_pages = max(1, min(10, _safe_int(max_pages, 3)))

    first = _gh_api(base + "&page=1", token=token, accept="application/vnd.github.star+json")
    if not first["ok"]:
        return False, "rate_limited" if first.get("rate_limited") else first.get("error", "error")
    try:
        arr = first["resp"].json() or []
    except Exception:
        arr = []
    if not isinstance(arr, list) or not arr:
        return False, "no_data"
    total_pages = _link_last_page(first["resp"]) or max(1, math.ceil(_safe_int(project.get("stars")) / 100))
    total_pages = max(1, total_pages)
    pages = {1, total_pages}
    if total_pages > 2:
        step = max(1, total_pages // max_pages)
        for pg in range(1, total_pages + 1, step):
            pages.add(pg)
        while len(pages) > max_pages:
            pages.discard(max(pages))
    pages = sorted(pages)[:max_pages]

    samples: dict[str, int] = {}
    first_starred = (arr[0] or {}).get("starred_at") if isinstance(arr[0], dict) else ""
    if first_starred:
        samples[first_starred[:10]] = 1
    for pg in pages:
        if pg == 1:
            page_arr = arr
        else:
            rr = _gh_api(base + f"&page={pg}", token=token, accept="application/vnd.github.star+json")
            if not rr["ok"]:
                if rr.get("rate_limited"):
                    break
                continue
            try:
                page_arr = rr["resp"].json() or []
            except Exception:
                page_arr = []
        if not isinstance(page_arr, list) or not page_arr:
            continue
        first_item = page_arr[0] if isinstance(page_arr[0], dict) else {}
        starred_at = first_item.get("starred_at") or ""
        if starred_at:
            date_str = str(starred_at)[:10]
            approx = min(_safe_int(project.get("stars")) or 10**9, (pg - 1) * 100 + 1)
            if approx > samples.get(date_str, 0):
                samples[date_str] = approx
    if len(samples) < 2:
        return False, "insufficient_history"
    project["star_history_est"] = [
        {"date": d, "stars": samples[d]} for d in sorted(samples)
    ][:200]
    project["stargazer_synced_at"] = _iso_now()
    return True, f"sampled {len(pages)} pages / {len(samples)} points"


# ─────────────────────────────────────────────────────────────
# 公众号搜索（复用微信读书检索接口，按昵称解析 fakeid）
# ─────────────────────────────────────────────────────────────

def search_mp_accounts(keyword: str, limit: int = 8) -> list[dict]:
    """按公众号昵称 / 文章链接搜索，返回 [{fakeid, nickname, avatar, signature}]"""
    keyword = (keyword or "").strip()
    if not keyword:
        return []
    from backend.account_pool import borrow_weread_session, get_weread_session
    from backend.waterwall import detect_waterwall, is_waterwall_active, record_failure, waterwall_hit
    from backend.weread_signer import (
        pace_weread_request, get_rate_limit_status, mark_rate_limited, sanitize_apk_headers,
    )

    # 链接 / biz 模式：优先解析 __biz
    if keyword.startswith("http://") or keyword.startswith("https://") or "mp.weixin.qq.com" in keyword:
        parsed = urllib.parse.urlparse(keyword)
        qs = urllib.parse.parse_qs(parsed.query)
        biz = (qs.get("__biz") or [""])[0].strip()
        if not biz:
            raise ValueError("未能从链接中解析出公众号 __biz，请直接输入公众号名称")
        nickname = biz
        avatar = ""
        signature = ""
        try:
            from backend.accounts import biz_to_book_id
            acc_id, _vid, _token, headers = borrow_weread_session()
            headers = sanitize_apk_headers(headers)
            s = get_weread_session()
            pace_weread_request("https://i.weread.qq.com/book/info")
            info = s.get(
                f"https://i.weread.qq.com/book/info?bookId={biz_to_book_id(biz)}",
                headers=headers, timeout=10,
            ).json()
            nickname = info.get("title") or nickname
            avatar = info.get("cover") or ""
            signature = info.get("intro") or ""
        except Exception:
            pass
        return [{"fakeid": biz, "nickname": nickname, "avatar": avatar, "signature": signature}]

    try:
        acc_id, vid, token, headers = borrow_weread_session()
    except RuntimeError as exc:
        raise RuntimeError(str(exc)) from exc
    s = get_weread_session()
    headers = sanitize_apk_headers(headers)

    throttled, left = get_rate_limit_status()
    if throttled:
        raise RuntimeError(f"微信读书接口频控冷却中，请 {int(left)} 秒后再试")

    encoded_kw = urllib.parse.quote(keyword)
    url_mp = f"https://i.weread.qq.com/store/search?keyword={encoded_kw}&scope=2&v=2&count=20"
    resp = None
    for _attempt in range(2):
        if is_waterwall_active() or get_rate_limit_status()[0]:
            break
        pace_weread_request(url_mp)
        try:
            resp = s.get(url_mp, headers=headers, timeout=10)
        except Exception as exc:
            raise RuntimeError(f"搜索公众号失败：{exc}") from exc
        ww = detect_waterwall(resp.status_code, resp.text)
        if ww:
            record_failure(url_mp, resp.status_code, resp.headers, resp.text, ww)
            waterwall_hit(url_mp, resp.status_code, ww)
            break
        if resp.status_code == 401:
            acc_id, vid, token, headers = borrow_weread_session()
            headers = sanitize_apk_headers(headers)
            continue
        if resp.status_code == 200:
            try:
                if (resp.json() or {}).get("errcode") == -2014:
                    mark_rate_limited(url_mp)
            except Exception:
                pass
        break

    results: list[dict] = []
    seen = set()
    if resp is not None and resp.status_code == 200:
        try:
            books = resp.json().get("books", [])
        except Exception:
            books = []
        for b in books:
            b_info = (b or {}).get("bookInfo") or {}
            b_id = b_info.get("bookId", "")
            if not b_id or b_id in seen:
                continue
            # scope=2 返回的即公众号检索结果；做一次类型校验避免混入电子书
            title = _clean_ws(b_info.get("title") or "")
            author = _clean_ws(b_info.get("author") or "")
            if not (b_id.startswith("MP_") or author == "公众号" or b_info.get("type") == 3 or title):
                continue
            seen.add(b_id)
            try:
                from backend.accounts import book_id_to_biz
                fid = book_id_to_biz(b_id) or b_id
            except Exception:
                fid = b_id
            results.append({
                "fakeid": fid,
                "bookId": b_id,
                "nickname": title,
                "avatar": b_info.get("cover") or "",
                "signature": _clean_ws(b_info.get("intro") or ""),
            })
    # 精确匹配优先
    kw_l = keyword.lower()
    results.sort(key=lambda r: (0 if r["nickname"].lower() == kw_l else 1, 0 if kw_l in r["nickname"].lower() else 1))
    return results[:limit]


def resolve_source(nickname: str = "", fakeid: str = "") -> dict:
    """解析追踪源：优先 fakeid；否则按昵称搜索并取精确匹配，其次第一个结果"""
    nickname = (nickname or "").strip()
    fakeid = (fakeid or "").strip()
    if fakeid:
        return {"fakeid": fakeid, "nickname": nickname or fakeid, "avatar": ""}
    if not nickname:
        raise ValueError("请填写公众号昵称或 fakeid")
    matches = search_mp_accounts(nickname)
    if not matches:
        raise ValueError(f"未搜索到公众号「{nickname}」，请检查名称；也可在高级选项里直接粘贴 fakeid")
    chosen = matches[0]
    for m in matches:
        if m["nickname"].strip().lower() == nickname.lower():
            chosen = m
            break
    return {
        "fakeid": chosen["fakeid"],
        "nickname": chosen.get("nickname") or nickname,
        "avatar": chosen.get("avatar") or "",
    }


# ─────────────────────────────────────────────────────────────
# 复用「文章下载」（#articles）已抓取的文章
# ─────────────────────────────────────────────────────────────

def _load_article_cache_snapshot(fakeid: str) -> dict:
    """读取「文章下载」页写入 article_list_cache 的列表快照。

    返回 {"articles": [...], "fresh": bool, "updated_at": str}；
    fresh 表示缓存在 cache_fresh_minutes 内刷新过，可直接跳过上游翻页。
    """
    result: dict[str, Any] = {"articles": [], "fresh": False, "updated_at": ""}
    if not fakeid:
        return result
    try:
        from backend.db import get_article_list_cache
        cache = get_article_list_cache(fakeid, "")
    except Exception as exc:  # noqa: BLE001
        logger.debug("open_source read article_list_cache failed: %s", exc)
        return result
    if not isinstance(cache, dict):
        return result
    arts = cache.get("articles")
    result["articles"] = [a for a in (arts or []) if isinstance(a, dict)]
    updated_at = str(cache.get("updated_at") or "")
    result["updated_at"] = updated_at
    fresh_minutes = max(0, _safe_int(get_os_settings().get("cache_fresh_minutes"), 30))
    if fresh_minutes > 0 and updated_at:
        try:
            raw = updated_at.strip().replace("Z", "+00:00")
            upd = dt.datetime.fromisoformat(raw)
            if upd.tzinfo is not None:
                upd = upd.astimezone().replace(tzinfo=None)
            age = (_now_dt() - upd).total_seconds()
            result["fresh"] = -120 <= age <= fresh_minutes * 60
        except Exception:  # noqa: BLE001
            result["fresh"] = False
    return result


def _load_download_index() -> dict:
    """索引下载历史（数据库 + JSON 回落）中的成功下载记录：链接 / 标题 → 本地路径。"""
    by_link: dict[str, dict] = {}
    by_title: dict[tuple[str, str], dict] = {}

    def _put(link: str, path: str, title: str = "", account: str = "") -> None:
        if not path:
            return
        rec = {"path": str(path), "title": title or "", "account": account or ""}
        norm = normalize_wechat_url(link or "")
        if norm:
            by_link[norm] = rec
        key = ((title or "").strip().lower(), (account or "").strip().lower())
        if key[0]:
            by_title[key] = rec

    try:
        from backend.db import get_connection
        conn, _driver = get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT link, title, account, path FROM download_history "
                "WHERE success = 1 AND path IS NOT NULL AND path <> '' ORDER BY id ASC"
            )
            rows = cur.fetchall()
        finally:
            conn.close()
        for row in rows:
            try:
                _put(row["link"], row["path"], row["title"] or "", row["account"] or "")
            except Exception:  # noqa: BLE001
                continue
    except Exception as exc:  # noqa: BLE001
        logger.debug("open_source read download_history db failed: %s", exc)

    try:
        hist_file = Path(config.DATA_DIR) / "download_history.json"
        hist = load_json(hist_file, [])
        if isinstance(hist, list):
            for h in hist:
                if isinstance(h, dict) and h.get("success") and h.get("path"):
                    _put(h.get("link") or "", h.get("path"), h.get("title") or "", h.get("account") or "")
    except Exception as exc:  # noqa: BLE001
        logger.debug("open_source read download_history json failed: %s", exc)

    return {"by_link": by_link, "by_title": by_title}


def _read_local_article_file(path_str: str, max_chars: int = 200000) -> str:
    """读取已下载文章产物目录中的正文（优先 content.txt，其次 .md / .html）。"""
    p = Path(str(path_str or ""))
    try:
        if p.is_file():
            candidates = [p]
        elif p.is_dir():
            candidates = []
            txt = p / "content.txt"
            if txt.is_file():
                candidates.append(txt)
            candidates.extend(sorted(p.glob("*.md")))
            candidates.extend(sorted(p.glob("*_raw.html")))
            candidates.extend(sorted(p.glob("*.html")))
        else:
            return ""
        seen: set[str] = set()
        for f in candidates:
            key = str(f)
            if key in seen or not f.is_file():
                continue
            seen.add(key)
            try:
                if f.stat().st_size > 8 * 1024 * 1024:
                    continue
                text = f.read_text(encoding="utf-8", errors="ignore").strip()
            except Exception:  # noqa: BLE001
                continue
            if len(text) >= 20:
                return text[:max_chars]
    except Exception as exc:  # noqa: BLE001
        logger.debug("open_source read local article failed: %s", exc)
    return ""


def _find_local_downloaded_content(index: dict, link: str, title: str = "", account: str = "") -> tuple[str, str]:
    """按规范化链接（或标题+公众号）查找本地已下载全文，返回 (正文, 路径)。"""
    if not index:
        return "", ""
    norm = normalize_wechat_url(link or "")
    rec = (index.get("by_link") or {}).get(norm) if norm else None
    if not rec:
        key = ((title or "").strip().lower(), (account or "").strip().lower())
        rec = (index.get("by_title") or {}).get(key) if key[0] else None
    if not rec:
        return "", ""
    path_str = rec.get("path") or ""
    content = _read_local_article_file(path_str)
    return (content, path_str) if content else ("", "")


# ─────────────────────────────────────────────────────────────
# 抓取调度器
# ─────────────────────────────────────────────────────────────

class OpenSourceTracker:
    def __init__(self):
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._current_run: dict | None = None

    # ── 生命周期 ──
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="open-source-tracker")
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=3)

    def is_running(self) -> bool:
        return self._run_lock.locked()

    def current_run(self) -> dict | None:
        with self._lock:
            return dict(self._current_run) if self._current_run else None

    def _loop(self):
        # 启动后稍等再检查，避免与其它启动任务争抢
        if self._stop_event.wait(20):
            return
        while not self._stop_event.wait(15):
            try:
                settings = get_os_settings()
                if not settings.get("enabled", True):
                    continue
                if self._run_lock.locked():
                    continue
                sources = [s for s in get_sources() if s.get("enabled", True)]
                if not sources:
                    continue
                interval = max(5, _safe_int(settings.get("interval_minutes"), 60)) * 60
                now = _now_ts()
                due = False
                for s in sources:
                    last = _parse_iso(s.get("last_sync_at"))
                    if not last or (now - last.timestamp()) >= interval:
                        due = True
                        break
                if due:
                    self.run_sync(trigger="schedule")
            except Exception as exc:  # noqa: BLE001
                logger.warning("open_source scheduler tick failed: %s", exc)

    # ── 单次运行 ──
    def run_sync(self, fakeid: str | None = None, trigger: str = "manual", run_id: str | None = None) -> dict:
        if not self._run_lock.acquire(blocking=False):
            cur = self.current_run() or {}
            return {"started": False, "busy": True, "run_id": cur.get("id", "")}
        try:
            run = {
                "id": run_id or _new_run_id(),
                "trigger": trigger,
                "scope": fakeid or "all",
                "status": "running",
                "started_at": _iso_now(),
                "finished_at": "",
                "new_articles": 0,
                "new_projects": 0,
                "reused_list": 0,
                "reused_downloads": 0,
                "enriched": 0,
                "enrich_failed": 0,
                "sources": [],
                "errors": [],
            }
            with self._lock:
                self._current_run = dict(run)

            default_days = _safe_int(get_os_settings().get("default_backfill_days"), 7)
            sources = get_sources()
            if fakeid:
                targets = [s for s in sources if s.get("fakeid") == fakeid]
                if not targets:
                    targets = [{
                        "fakeid": fakeid, "nickname": fakeid, "enabled": True,
                        "backfill_days": default_days,
                    }]
            else:
                targets = [s for s in sources if s.get("enabled", True)]

            for idx, src in enumerate(targets):
                src_result = {
                    "fakeid": src.get("fakeid", ""),
                    "nickname": src.get("nickname", ""),
                    "new_articles": 0, "new_projects": 0,
                    "reused_list": 0, "reused_downloads": 0, "list_from_cache": False,
                    "error": "",
                }
                try:
                    n_articles, n_projects, sync_stats = self._sync_source(src)
                    src_result["new_articles"] = n_articles
                    src_result["new_projects"] = n_projects
                    src_result["reused_list"] = sync_stats.get("reused_list", 0)
                    src_result["reused_downloads"] = sync_stats.get("reused_downloads", 0)
                    src_result["list_from_cache"] = bool(sync_stats.get("list_from_cache"))
                    run["new_articles"] += n_articles
                    run["new_projects"] += n_projects
                    run["reused_list"] += sync_stats.get("reused_list", 0)
                    run["reused_downloads"] += sync_stats.get("reused_downloads", 0)
                except Exception as exc:  # noqa: BLE001
                    msg = str(exc)[:300]
                    src_result["error"] = msg
                    run["errors"].append(f"{src.get('nickname') or src.get('fakeid')}: {msg}")
                    self._touch_source_error(src.get("fakeid"), msg)
                run["sources"].append(src_result)
                with self._lock:
                    self._current_run = {**run, "sources": list(run["sources"])}
                if idx < len(targets) - 1:
                    _sleep(random.uniform(1.5, 3.0))

            # 元数据补全
            try:
                enr = self._enrich_queued()
                run["enriched"] = enr.get("ok", 0)
                run["enrich_failed"] = enr.get("failed", 0)
            except Exception as exc:  # noqa: BLE001
                run["errors"].append(f"metadata: {str(exc)[:200]}")
                logger.warning("open_source enrich failed: %s", exc)
            with self._lock:
                self._current_run = {**run, "sources": list(run["sources"])}

            try:
                self._trim_articles()
            except Exception as exc:  # noqa: BLE001
                logger.warning("open_source trim failed: %s", exc)

            # 简报与自动导出
            settings = get_os_settings()
            try:
                b = build_briefing("daily")
                _store_briefing(b)
            except Exception as exc:  # noqa: BLE001
                logger.warning("open_source briefing failed: %s", exc)
            if settings.get("obsidian_auto_export") and (settings.get("obsidian_export_dir") or "").strip():
                try:
                    export_to_obsidian(settings=settings, repo_ids=None, include_briefing=True, only_watched=True)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("open_source obsidian auto export failed: %s", exc)

            run["status"] = "partial" if run["errors"] else "ok"
            run["finished_at"] = _iso_now()
            with _STORE_LOCK:
                runs = _load_runs()
                runs.append(run)
                _save_runs(runs)
            with self._lock:
                self._current_run = None
            return {"started": True, "busy": False, "run_id": run["id"], "run": run}
        finally:
            self._run_lock.release()

    # ── 单源抓取 ──
    def _sync_source(self, src: dict) -> tuple[int, int, dict]:
        from backend.articles import _fetch_articles_page, fetch_article_detail_content

        settings = get_os_settings()
        fakeid = (src.get("fakeid") or "").strip()
        nickname = (src.get("nickname") or "").strip()
        if not fakeid and nickname:
            resolved = resolve_source(nickname=nickname)
            fakeid = resolved["fakeid"]
            src["fakeid"] = fakeid
            self._patch_source(fakeid, {"nickname": resolved.get("nickname") or nickname})
        if not fakeid:
            raise RuntimeError("无法解析公众号 fakeid（请检查昵称或手动粘贴 fakeid）")

        now_dt = _now_dt()
        now_ts = now_dt.timestamp()
        max_pages = max(1, _safe_int(settings.get("max_pages"), 5))
        count = max(1, min(20, _safe_int(settings.get("fetch_count"), 10)))
        backfill_days = src.get("backfill_days")
        backfill_days = _safe_int(backfill_days if backfill_days is not None else settings.get("default_backfill_days", 7), 7)
        # 有效回溯窗口 = 源回溯窗口 ∩ 文章保留期：
        # 1) 0（不限）时仍限制在保留期内，否则刚入库的历史文章会在本次 run 收尾的
        #    _trim_articles 中被裁剪，下次运行又因 by_link 不存在而被重复抓取；
        # 2) 显式指定的回溯天数小于保留期时按更窄的窗口执行。
        retention_days = max(1, _safe_int(settings.get("retention_days"), 90))
        # 预留 1 天安全边距：run 收尾时才执行 _trim_articles，避免边界文章入库后立刻被裁剪
        retention_cutoff = now_ts - max(1, retention_days - 1) * 86400
        backfill_cutoff = 0 if backfill_days <= 0 else now_ts - backfill_days * 86400
        cutoff_ts = max(retention_cutoff, backfill_cutoff)
        backfill_per_run = max(1, min(1000, _safe_int(settings.get("backfill_per_run"), 120)))
        reuse_enabled = bool(settings.get("reuse_article_cache", True))

        with _STORE_LOCK:
            articles = _load_articles()
            projects = _load_projects()
        by_link = {normalize_wechat_url(a.get("link")): a for a in articles if a.get("link")}

        new_articles = 0
        new_projects = 0
        latest_publish = 0
        stats: dict[str, Any] = {
            "reused_list": 0,          # 复用 #articles 列表缓存新增的文章数
            "reused_downloads": 0,     # 复用本地已下载全文的文章数（免网络抓正文）
            "list_from_cache": False,  # 本次是否直接用缓存列表跳过上游翻页
            "cache_updated_at": "",
        }
        download_index = _load_download_index() if reuse_enabled else {}

        def _ingest(art: dict) -> str:
            """处理一条列表文章，返回 added / dup / old / skip"""
            nonlocal new_articles, new_projects, latest_publish
            link = (art.get("link") or "").strip()
            norm = normalize_wechat_url(link) if link else ""
            if not norm:
                return "skip"
            if norm in by_link:
                return "dup"
            pub_ts = _safe_int(art.get("update_time") or art.get("create_time") or art.get("publish_time")) or int(now_ts)
            if cutoff_ts and pub_ts < cutoff_ts:
                return "old"

            title = _clean_ws(art.get("title") or "") or "（无标题）"
            digest = _clean_ws(art.get("digest") or "")
            content_html = ""
            content_source = ""
            content_missing = False
            content_restricted = False
            restricted_reason = ""

            # 1) 优先复用「文章下载」保存在本地的全文，不再请求微信
            if reuse_enabled:
                local_text, _local_path = _find_local_downloaded_content(download_index, norm, title, nickname)
                if local_text:
                    content_html = local_text
                    content_source = "local_download"
                    stats["reused_downloads"] += 1

            # 2) 本地没有时才走网络抓正文
            if not content_html:
                try:
                    content_html = fetch_article_detail_content(norm, review_id=art.get("id") or "") or ""
                    content_source = "network" if content_html else "digest"
                except Exception as exc:  # noqa: BLE001
                    content_missing = True
                    content_source = "missing"
                    content_html = ""
                    logger.info("open_source content fetch failed: %s (%s)", norm, exc)

            plain = _strip_html(content_html) if content_html else ""
            if content_html:
                restricted_reason = _restricted_content_reason(content_html, plain)
                if restricted_reason:
                    # 作者隐私设置/删除/违规：页面只有壳或错误文案，丢弃伪正文，不用它做抽取与摘要
                    content_restricted = True
                    content_source = "restricted"
                    content_missing = False
                    content_html = ""
                    plain = ""
                    logger.info("open_source content restricted: %s (%s)", norm, restricted_reason)
            if content_html and not plain and digest:
                plain = digest
            elif not content_html and digest and not content_restricted:
                plain = digest

            repos = extract_repos_from_html(content_html or (title + "\n" + digest), title=title, digest=digest)
            # 正文受限 / 正文无仓库链接的文章：按已核实的补录映射补上仓库（显式标记 recovered，不冒充正文抽取）
            rec = RECOVERY_MAP.get(norm)
            recovered_info = None
            if rec:
                if rec.get("restricted") and not content_restricted:
                    content_restricted = True
                    restricted_reason = rec["restricted"]
                    content_source = "restricted"
                    content_missing = False
                if not repos:
                    rec_repos = _recovery_repos(rec)
                    if rec_repos:
                        repos = rec_repos
                        recovered_info = {
                            "source": "web_search",
                            "note": rec.get("note", ""),
                            "at": _iso_now(),
                            "repos": [r["repo_id"] for r in rec_repos][:20],
                        }
            ctx_all = " ".join(r.get("context", "") for r in repos)
            tags = classify_tags(
                title=title, digest=digest, text=plain, context=ctx_all,
                fallback="开源项目" if repos else "",
            )
            atype = classify_article_type(title, plain or digest)
            pub_iso = _ts_to_iso(pub_ts)
            aid = hashlib.sha1(norm.encode("utf-8", "ignore")).hexdigest()[:12]
            article = {
                "id": aid,
                "fakeid": fakeid,
                "account": nickname,
                "title": title,
                "digest": digest[:500],
                "link": norm,
                "cover": art.get("cover") or "",
                "publish_time": pub_ts,
                "publish_date": _ts_to_date(pub_ts),
                "fetched_at": _iso_now(),
                "content_excerpt": plain[:4000] if plain else digest[:4000],
                "content_missing": content_missing,
                "content_restricted": content_restricted,
                "restricted_reason": restricted_reason,
                "content_source": content_source,
                "projects": [r["repo_id"] for r in repos],
                "recovered": recovered_info,
                "tags": tags,
                "article_type": atype,
                "read": False,
                "read_at": "",
            }

            added_p, _ = _attach_repos(article, repos, projects, tags, pub_iso, now_dt, recovered=recovered_info)
            new_projects += added_p

            articles.append(article)
            with _STORE_LOCK:
                _save_articles(articles)
                _save_projects(projects)
            by_link[norm] = article
            new_articles += 1
            latest_publish = max(latest_publish, pub_ts)
            return "added"

        # ── 1) 优先消费 #articles 的文章列表缓存（不请求上游列表） ──
        skip_upstream = False
        if reuse_enabled:
            snapshot = _load_article_cache_snapshot(fakeid)
            cache_items = [a for a in (snapshot.get("articles") or []) if isinstance(a, dict)]
            stats["cache_updated_at"] = snapshot.get("updated_at") or ""
            if cache_items:
                deduped: dict[str, dict] = {}
                for art in cache_items:
                    norm = normalize_wechat_url(art.get("link") or "")
                    if norm and norm not in deduped:
                        deduped[norm] = art
                # 缓存里已有完整列表：按发布时间倒序消费回溯窗口（含历史窗口）内的
                # 未入库条目，已追踪的直接跳过；单次最多回填 backfill_per_run 篇，
                # 剩余历史条目会在后续运行中继续补齐（已入库的会被 by_link 跳过）
                ordered = sorted(
                    deduped.values(),
                    key=lambda a: _safe_int(a.get("update_time") or a.get("create_time") or a.get("publish_time")),
                    reverse=True,
                )
                cache_limit = backfill_per_run
                added_from_cache = 0
                for art in ordered:
                    norm = normalize_wechat_url(art.get("link") or "")
                    if not norm or norm in by_link:
                        continue
                    pub_ts = _safe_int(art.get("update_time") or art.get("create_time") or art.get("publish_time"))
                    if cutoff_ts and pub_ts and pub_ts < cutoff_ts:
                        break  # 已按时间倒序，后面只会更旧
                    status = _ingest(art)
                    if status == "added":
                        added_from_cache += 1
                        stats["reused_list"] += 1
                        _sleep(random.uniform(0.8, 1.8))
                    if added_from_cache >= cache_limit:
                        break
                # 缓存刚在 #articles 刷新过：直接视为最新列表，不再翻上游
                if snapshot.get("fresh"):
                    skip_upstream = True
                    stats["list_from_cache"] = True

        # ── 2) 缓存不存在 / 已过期 / 未开启复用时，再走上游翻页 ──
        if not skip_upstream:
            begin = 0
            pages = 0
            while pages < max_pages:
                res = _fetch_articles_page(
                    fakeid, begin=begin, count=count, account_name=nickname,
                    allow_cover_fallback=False, wait_on_rate_limit=True,
                )
                page_articles = list(res[0] or []) if res else []
                if not page_articles:
                    break
                can_continue = bool(res[2]) if len(res) > 2 else False
                dup_count = 0
                last_is_dup = False
                for art in page_articles:
                    if not isinstance(art, dict):
                        continue
                    status = _ingest(art)
                    if status in ("dup", "old"):
                        dup_count += 1
                        last_is_dup = True
                        continue
                    if status == "skip":
                        continue
                    last_is_dup = False
                    _sleep(random.uniform(0.8, 1.8))

                pages += 1
                if dup_count > 0 and (last_is_dup or dup_count >= 2):
                    break
                if not can_continue:
                    break
                begin += count
                _sleep(random.uniform(1.5, 3.0))

        self._touch_source_ok(fakeid, latest_publish or None)
        return new_articles, new_projects, stats

    def _patch_source(self, fakeid: str, patch: dict) -> None:
        if not fakeid:
            return
        with _STORE_LOCK:
            sources = get_sources()
            changed = False
            for s in sources:
                if s.get("fakeid") == fakeid:
                    s.update({k: v for k, v in patch.items() if k in {
                        "nickname", "avatar", "alias", "enabled", "backfill_days",
                        "last_sync_at", "last_article_time", "last_error",
                    }})
                    changed = True
                    break
            if changed:
                _save_sources(sources)

    def _touch_source_ok(self, fakeid: str, latest_publish: int | None) -> None:
        patch: dict[str, Any] = {"last_sync_at": _iso_now(), "last_error": ""}
        if latest_publish:
            patch["last_article_time"] = _ts_to_iso(latest_publish)
        self._patch_source(fakeid, patch)

    def _touch_source_error(self, fakeid: str, message: str) -> None:
        self._patch_source(fakeid or "", {"last_sync_at": _iso_now(), "last_error": message})

    # ── 元数据补全队列 ──
    def _enrich_queued(self) -> dict:
        settings = get_os_settings()
        if not settings.get("github_enrich_enabled", True):
            return {"ok": 0, "failed": 0}
        token = _effective_github_token(settings)
        limit = max(1, _safe_int(settings.get("enrich_per_run"), 12))
        if not token:
            limit = min(limit, 8)
        with _STORE_LOCK:
            projects = _load_projects()
        now = _now_dt()

        def due(p: dict) -> bool:
            if p.get("platform") != "github":
                return False
            ref = _parse_iso(p.get("meta_refreshed_at"))
            if not ref:
                return True
            age_h = (now - ref).total_seconds() / 3600
            if p.get("watched"):
                return age_h >= 24
            if _safe_int(p.get("stars")) >= 200 or _safe_int(p.get("mention_count")) >= 2:
                return age_h >= 24
            return age_h >= 24 * 7

        candidates = [p for p in projects.values() if due(p)]
        candidates.sort(key=lambda p: (
            0 if p.get("watched") else 1,
            -_safe_int(p.get("mention_count")),
            -len(p.get("source_accounts") or []),
            p.get("repo_id", ""),
        ))
        ok = failed = 0
        for p in candidates[:limit]:
            success, status = enrich_project(p, token=token, settings=settings)
            if success:
                ok += 1
                if p.get("watched") and token:
                    try:
                        refresh_stargazer_history(p, token=token, max_pages=_safe_int(settings.get("star_history_pages"), 3))
                    except Exception as exc:  # noqa: BLE001
                        logger.info("stargazer history failed: %s", exc)
            else:
                failed += 1
                if status == "rate_limited":
                    with _STORE_LOCK:
                        _save_projects(projects)
                    break
            with _STORE_LOCK:
                _save_projects(projects)
            _sleep(random.uniform(0.2, 0.6))
        return {"ok": ok, "failed": failed}

    def _trim_articles(self) -> int:
        settings = get_os_settings()
        retention_days = max(1, _safe_int(settings.get("retention_days"), 90))
        max_articles = max(100, _safe_int(settings.get("max_articles"), 2000))
        cutoff = _now_ts() - retention_days * 86400
        with _STORE_LOCK:
            articles = _load_articles()
            kept = [a for a in articles if _safe_int(a.get("publish_time")) >= cutoff or not a.get("publish_time")]
            if len(kept) > max_articles:
                kept.sort(key=lambda a: _safe_int(a.get("publish_time")), reverse=True)
                kept = kept[:max_articles]
            if len(kept) != len(articles):
                kept.sort(key=lambda a: _safe_int(a.get("publish_time")))
                _save_articles(kept)
        return len(articles) - len(kept)

    def _enrich_single(self, repo_id: str) -> tuple[bool, str]:
        settings = get_os_settings()
        token = _effective_github_token(settings)
        with _STORE_LOCK:
            projects = _load_projects()
        p = projects.get(repo_id)
        if not p:
            return False, "not_found"
        ok, status = enrich_project(p, token=token, settings=settings)
        if ok and p.get("watched") and token:
            try:
                refresh_stargazer_history(p, token=token, max_pages=_safe_int(settings.get("star_history_pages"), 3))
            except Exception:
                pass
        with _STORE_LOCK:
            _save_projects(projects)
        return ok, status


# 全局单例
tracker = OpenSourceTracker()


# ─────────────────────────────────────────────────────────────
# 简报 / 预警 / 关联
# ─────────────────────────────────────────────────────────────

def _load_briefings() -> list[dict]:
    return [b for b in _read_list("briefings.json") if isinstance(b, dict)]


def _save_briefings(items: list[dict]) -> None:
    with _STORE_LOCK:
        _write_list("briefings.json", items[-30:])


def _store_briefing(briefing: dict) -> None:
    with _STORE_LOCK:
        items = _load_briefings()
        key = (briefing.get("period"), briefing.get("date"))
        items = [b for b in items if (b.get("period"), b.get("date")) != key]
        items.append(briefing)
        items.sort(key=lambda b: (b.get("date", ""), b.get("period", "")))
        _save_briefings(items)


def compute_alerts(projects: dict[str, dict], now: dt.datetime | None = None) -> list[dict]:
    now = now or _now_dt()
    alerts: list[dict] = []
    for p in projects.values():
        if not p.get("watched"):
            continue
        base = _project_brief(p)
        rid = p.get("repo_id", "")
        # 1) 新 Release（7 天内）
        lr = p.get("latest_release") or {}
        lrd = _parse_iso(lr.get("published_at"))
        if lrd and (now - lrd).days <= 7:
            tag = lr.get("tag_name") or lr.get("name") or "新版本"
            alerts.append({
                "repo_id": rid, "repo_id_label": base["full_name"], "type": "release",
                "message": f"发布新版本 {tag}", "at": lr.get("published_at", ""),
                "url": lr.get("url") or p.get("url", ""), "severity": "success",
            })
        # 2) Star 激增
        vel = star_velocity(p, now)
        if _safe_int(vel.get("gain")) >= 100 and _safe_float(vel.get("pct")) >= 10:
            alerts.append({
                "repo_id": rid, "repo_id_label": base["full_name"], "type": "star_surge",
                "message": f"近 {vel.get('span') or 7} 日 Stars +{vel['gain']}（+{vel['pct']}%）",
                "at": vel.get("to_date", ""), "url": p.get("url", ""), "severity": "info",
            })
        # 3) License 风险上升
        base_lic = p.get("license_baseline") or {}
        cur_lic = p.get("license") or {}
        rank = {"low": 0, "unknown": 1, "medium": 1, "high": 2}
        if base_lic.get("risk") and cur_lic.get("commercial_risk"):
            if rank.get(cur_lic["commercial_risk"], 1) > rank.get(base_lic["risk"], 1):
                alerts.append({
                    "repo_id": rid, "repo_id_label": base["full_name"], "type": "license",
                    "message": f"许可风险由 {base_lic.get('spdx') or base_lic.get('risk')} 变为 "
                               f"{cur_lic.get('spdx') or '未知'}（{cur_lic.get('commercial_risk')}）",
                    "at": p.get("meta_refreshed_at", ""), "url": p.get("url", ""), "severity": "warning",
                })
        # 4) 改名 / 转移
        first_full = p.get("full_name_first") or ""
        if first_full and p.get("full_name") and first_full.lower() != p["full_name"].lower():
            alerts.append({
                "repo_id": rid, "repo_id_label": base["full_name"], "type": "renamed",
                "message": f"仓库已由 {first_full} 更名为 {p['full_name']}（已按 GitHub 数字 ID 跟踪）",
                "at": p.get("meta_refreshed_at", ""), "url": p.get("url", ""), "severity": "info",
            })
        # 5) 归档
        if p.get("archived"):
            alerts.append({
                "repo_id": rid, "repo_id_label": base["full_name"], "type": "archived",
                "message": "仓库已归档（停止维护）", "at": p.get("pushed_at", ""),
                "url": p.get("url", ""), "severity": "warning",
            })
    alerts.sort(key=lambda a: (a.get("at") or ""), reverse=True)
    return alerts


def _article_brief(a: dict) -> dict:
    return {
        "id": a.get("id", ""),
        "fakeid": a.get("fakeid", ""),
        "account": a.get("account", ""),
        "title": a.get("title", ""),
        "digest": a.get("digest", ""),
        "link": a.get("link", ""),
        "cover": a.get("cover", ""),
        "publish_time": a.get("publish_time", 0),
        "publish_date": a.get("publish_date", ""),
        "tags": a.get("tags", []),
        "article_type": a.get("article_type", ""),
        "projects": a.get("projects", []),
        "read": bool(a.get("read")),
        "content_missing": bool(a.get("content_missing")),
        "content_restricted": bool(a.get("content_restricted")),
        "restricted_reason": a.get("restricted_reason", ""),
        "recovered": a.get("recovered") or None,
        "content_source": a.get("content_source", ""),
    }


def build_briefing(period: str = "daily", date_str: str = "", now: dt.datetime | None = None) -> dict:
    now = now or _now_dt()
    period = "weekly" if (period or "").lower().startswith("week") else "daily"
    day = now.date()
    if date_str:
        try:
            day = dt.date.fromisoformat(str(date_str)[:10])
        except Exception:
            day = now.date()
    if period == "weekly":
        start_day = day - dt.timedelta(days=6)
    else:
        start_day = day
    end_day = day
    start_s, end_s = start_day.isoformat(), end_day.isoformat()

    with _STORE_LOCK:
        articles = _load_articles()
        projects = _load_projects()
        settings = get_os_settings()

    period_articles = [a for a in articles if start_s <= (a.get("publish_date") or _date_part(_ts_to_iso(a.get("publish_time", 0)))) <= end_s]
    period_articles.sort(key=lambda a: _safe_int(a.get("publish_time")), reverse=True)

    new_projects = [
        p for p in projects.values()
        if start_s <= (_date_part(p.get("first_seen")) or "") <= end_s
    ]
    new_projects.sort(key=lambda p: (-_safe_int((p.get("score") or {}).get("total")), p.get("repo_id", "")))

    def _velocity_brief(p):
        b = _project_brief(p)
        vel = star_velocity(p, now)
        b["gain"] = _safe_int(vel.get("gain"))
        b["pct"] = _safe_float(vel.get("pct"))
        b["span"] = _safe_int(vel.get("span"))
        return b

    rising = [
        _velocity_brief(p) for p in projects.values()
        if star_velocity(p, now).get("gain", 0) > 0
    ]
    rising.sort(key=lambda b: (-b["gain"], -b["pct"]))
    rising = rising[:8]

    cutoff_recent = (now - dt.timedelta(days=14)).date().isoformat()
    consensus = []
    for p in projects.values():
        last_d = _date_part(p.get("last_seen"))
        if last_d and last_d < cutoff_recent:
            continue
        sources = len(p.get("source_accounts") or [])
        mentions = _safe_int(p.get("mention_count"))
        if sources >= 2 or mentions >= 3:
            b = _project_brief(p)
            b["sources"] = sources
            consensus.append(b)
    consensus.sort(key=lambda b: (-b["sources"], -b["mention_count"], -b["score_total"]))
    consensus = consensus[:8]

    alerts = compute_alerts(projects, now)
    subs = set(settings.get("tag_subscriptions") or [])
    subscribed = []
    for p in projects.values():
        if not subs:
            break
        first_d = _date_part(p.get("first_seen"))
        if first_d and first_d >= start_s:
            hit = sorted(subs & set(p.get("tags") or []))
            if hit:
                b = _project_brief(p)
                b["matched_tags"] = hit
                subscribed.append(b)

    briefing = {
        "period": period,
        "date": end_day.isoformat(),
        "range": [start_s, end_s],
        "generated_at": _iso_now(),
        "stats": {
            "articles": len(period_articles),
            "new_projects": len(new_projects),
            "rising": len(rising),
            "consensus": len(consensus),
            "alerts": len(alerts),
            "subscribed": len(subscribed),
        },
        "new_projects": [_project_brief(p) for p in new_projects[:15]],
        "articles": [_article_brief(a) for a in period_articles[:30]],
        "rising": rising,
        "consensus": consensus,
        "alerts": alerts,
        "subscribed": subscribed[:12],
    }
    briefing["markdown"] = briefing_to_markdown(briefing)
    return briefing


def _fmt_stars(n) -> str:
    n = _safe_int(n)
    if n >= 10000:
        return f"{n / 1000:.1f}k"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def _risk_label(risk: str) -> str:
    return {"low": "低风险", "medium": "中风险", "high": "高风险", "unknown": "未知"}.get(risk or "unknown", "未知")


def _project_line(b: dict) -> str:
    meta = [f"⭐ {_fmt_stars(b.get('stars'))}"]
    if b.get("gain"):
        meta.append(f"+{_fmt_stars(b.get('gain'))}/{b.get('span') or 7}日")
    if b.get("score_total"):
        meta.append(f"机会分 {b.get('score_total')}")
    if b.get("tags"):
        meta.append(" · ".join(b.get("tags")[:3]))
    if b.get("license"):
        meta.append(f"{b['license'].get('spdx') or '未声明'}/{_risk_label(b['license'].get('commercial_risk'))}")
    if b.get("source_accounts"):
        meta.append("来源：" + "、".join(b.get("source_accounts")[:3]))
    page_url = ""
    if page_url:
        pass
    return f"- **[{b.get('full_name')}]({b.get('url')})** — {' | '.join(meta)}"


def briefing_to_markdown(b: dict) -> str:
    period_label = "每周机会简报" if b.get("period") == "weekly" else "每日机会简报"
    date_label = b.get("date", "")
    if b.get("period") == "weekly" and b.get("range"):
        date_label = f"{b['range'][0]} ~ {b['range'][1]}"
    lines = [f"# 开源项目{period_label} · {date_label}", ""]
    st = b.get("stats") or {}
    lines.append(
        f"> 文章 {st.get('articles', 0)} 篇 · 新增项目 {st.get('new_projects', 0)} 个 · "
        f"飙升 {st.get('rising', 0)} 个 · 多源共识 {st.get('consensus', 0)} 个 · "
        f"关注动态 {st.get('alerts', 0)} 条"
    )
    lines.append("")

    def _section(title: str, items: list[str]):
        lines.append(f"## {title}")
        if items:
            lines.extend(items)
        else:
            lines.append("- （无）")
        lines.append("")

    _section(
        "新增项目",
        [f"- **[{b['full_name']}]({b.get('url')})** ⭐ {_fmt_stars(b.get('stars'))} · 机会分 {b.get('score_total', 0)} · "
         f"{' / '.join(b.get('tags', [])[:3]) or '未分类'} · "
         f"{('许可 ' + (b.get('license', {}).get('spdx') or '未声明')) if b.get('license') else ''}"
         for b in b.get("new_projects", [])[:10]],
    )
    _section(
        "飙升项目（近 7 日 Star 增长）",
        [f"- **[{b['full_name']}]({b.get('url')})** ⭐ {_fmt_stars(b.get('stars'))} · "
         f"近 {b.get('span') or 7} 日 +{_fmt_stars(b.get('gain'))}（+{b.get('pct', 0)}%） · 机会分 {b.get('score_total', 0)}"
         for b in b.get("rising", [])],
    )
    _section(
        "多源共识",
        [f"- **[{b['full_name']}]({b.get('url')})** — {b.get('sources', len(b.get('source_accounts', [])))} 个来源 · "
         f"提及 {b.get('mention_count', 0)} 次 · {'、'.join(b.get('source_accounts', []))}"
         for b in b.get("consensus", [])],
    )
    alerts = b.get("alerts") or []
    _section(
        "关注动态",
        [f"- **{a.get('repo_id_label', a.get('repo_id'))}** [{a.get('type')}] {a.get('message')}" for a in alerts[:12]],
    )
    if b.get("subscribed"):
        _section(
            "标签订阅命中",
            [f"- **[{x['full_name']}]({x.get('url')})** — 命中：{'、'.join(x.get('matched_tags', []))}" for x in b.get("subscribed", [])],
        )
    articles = b.get("articles") or []
    if articles:
        lines.append("## 追踪文章")
        for a in articles[:20]:
            proj = f"（{len(a.get('projects', []))} 个项目）" if a.get("projects") else ""
            lines.append(f"- [{a.get('title')}]({a.get('link')}) — {a.get('account')} · {a.get('publish_date')} {proj}")
        lines.append("")
    lines.append("---")
    lines.append(f"生成时间：{b.get('generated_at', '')} · 评分与许可提示为启发式参考，不构成投资或法律建议")
    return "\n".join(lines)


def _related_projects(p: dict, projects: dict[str, dict], limit: int = 6) -> list[dict]:
    tags = set(p.get("tags") or [])
    owner = (p.get("owner") or "").lower()
    scored = []
    for q in projects.values():
        if q.get("repo_id") == p.get("repo_id"):
            continue
        qtags = set(q.get("tags") or [])
        overlap = tags & qtags
        same_owner = (q.get("owner") or "").lower() == owner
        if not overlap and not same_owner:
            continue
        val = len(overlap) * 2 + (3 if same_owner else 0) + (1 if _safe_int((q.get("score") or {}).get("total")) >= 60 else 0)
        scored.append((val, q, sorted(overlap)))
    scored.sort(key=lambda x: (-x[0], -_safe_int(x[1].get("stars")), x[1].get("repo_id", "")))
    out = []
    for val, q, shared in scored[:limit]:
        b = _project_brief(q)
        b["relation"] = "同一组织" if (q.get("owner") or "").lower() == owner and not shared else "相似标签"
        b["shared_tags"] = shared
        out.append(b)
    return out


# ─────────────────────────────────────────────────────────────
# LLM 可选增强（未配置时全部走规则版）
# ─────────────────────────────────────────────────────────────

def _llm_url(endpoint: str) -> str:
    ep = endpoint.strip().rstrip("/")
    if "/chat/completions" in ep:
        return ep
    return ep + "/chat/completions"


def llm_insights(project: dict) -> dict:
    cfg = _llm_config()
    if not cfg["endpoint"]:
        raise RuntimeError("尚未配置 LLM（设置 → AI 解读），当前使用规则版速览卡")
    brief = _project_summary(project)
    prompt = {
        "role": "user",
        "content": (
            "请分析下面这个开源项目的商业价值，输出严格 JSON（不要 markdown 代码围栏），字段：\n"
            '{"summary":"一句话定位（中文，40字内）","highlights":["亮点1","亮点2","亮点3"],'
            '"audience":"适合人群/场景（40字内）","monetization":["变现建议1","变现建议2"],'
            '"risks":["风险1","风险2"]}\n\n'
            f"仓库：{brief['full_name']}\n简介：{brief.get('intro') or brief['description'] or brief['summary_zh']}\n"
            f"语言：{brief['language']}；Stars：{brief['stars']}；标签：{'、'.join(brief['tags'])}\n"
            f"许可：{brief['license'].get('spdx') or '未声明'}（{brief['license'].get('commercial_risk')}）\n"
            f"机会分：{brief['score_total']}；阶段：{brief['heat_stage']}\n"
            f"README 摘要：{((project.get('readme') or {}).get('intro') or (project.get('readme') or {}).get('excerpt', ''))[:900]}\n"
            f"安装命令：{(project.get('readme') or {}).get('install_cmds', [])[:4]}"
        ),
    }
    resp = req.post(
        _llm_url(cfg["endpoint"]),
        headers={"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"},
        json={"model": cfg["model"], "messages": [prompt], "temperature": 0.3},
        timeout=40,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"LLM 请求失败：HTTP {resp.status_code} {resp.text[:160]}")
    data = resp.json() or {}
    content = ""
    try:
        content = data["choices"][0]["message"]["content"] or ""
    except Exception:
        content = ""
    raw = content.strip()
    parsed = None
    try:
        parsed = json.loads(raw)
    except Exception:
        m = re.search(r"\{.*\}", raw, flags=re.S)
        if m:
            try:
                parsed = json.loads(m.group(0))
            except Exception:
                parsed = None
    if not isinstance(parsed, dict):
        parsed = {"summary": raw[:120], "highlights": [], "audience": "", "monetization": [], "risks": []}

    def _as_list(v, limit=4):
        if isinstance(v, list):
            return [str(x).strip()[:160] for x in v if str(x).strip()][:limit]
        if isinstance(v, str) and v.strip():
            return [v.strip()[:160]]
        return []

    return {
        "summary": str(parsed.get("summary") or "").strip()[:160],
        "highlights": _as_list(parsed.get("highlights")),
        "audience": str(parsed.get("audience") or "").strip()[:160],
        "monetization": _as_list(parsed.get("monetization")),
        "risks": _as_list(parsed.get("risks")),
        "model": cfg["model"],
        "generated_at": _iso_now(),
    }


# ─────────────────────────────────────────────────────────────
# 速览卡 / 导出 / Obsidian / 飞书
# ─────────────────────────────────────────────────────────────

def build_card_markdown(project: dict) -> str:
    if not (project.get("score") or {}).get("total"):
        recompute_project_score(project)
    score = project.get("score") or {}
    dims = score.get("dims") or {}
    lic = project.get("license") or {}
    readme = project.get("readme") or {}
    ai = project.get("ai") or {}
    tags = project.get("tags") or []

    def _label(t: str) -> str:
        return f"`{t}`"

    title = project.get("full_name") or project.get("repo_id", "")
    lines = [f"# {title}", ""]
    intro, _intro_source = project_intro(project)
    summary = ai.get("summary") or intro or "（暂无简介）"
    lines.append(f"> {summary}")
    lines.append("")
    lines.append(f"- 仓库：{project.get('url', '')}")
    lines.append(f"- 标签：{' '.join(_label(t) for t in tags[:6]) if tags else '未分类'}")
    if project.get("language"):
        lines.append(f"- 语言：{project.get('language')}")
    lines.append(
        f"- Stars：{_fmt_stars(project.get('stars'))} · 机会分：{score.get('total', 0)}/100 · "
        f"阶段：{score.get('stage', '-')}"
    )
    lines.append(
        f"- 许可：{lic.get('name') or lic.get('spdx') or '未声明'}（{_risk_label(lic.get('commercial_risk', 'unknown'))}）"
    )
    lines.append("")

    highlights = ai.get("highlights") or []
    if not highlights:
        if project.get("summary_zh"):
            highlights.append(project["summary_zh"][:120])
        if project.get("stars"):
            highlights.append(f"GitHub {_fmt_stars(project['stars'])} Stars，{project.get('language') or '多语言'} 项目")
        if readme.get("has_docker"):
            highlights.append("提供 Docker 部署，落地门槛较低")
        if readme.get("has_zh"):
            highlights.append("提供中文说明，上手成本低")
        if project.get("latest_release"):
            highlights.append(f"最新版本：{project['latest_release'].get('tag_name') or project['latest_release'].get('name') or ''}")
        for path in (score.get("paths") or [])[:2]:
            highlights.append(f"{path['path']}：{path['reason']}")
    if highlights:
        lines.append("## 为什么值得看")
        lines.extend(f"- {h}" for h in highlights)
        lines.append("")

    audience = ai.get("audience") or ""
    if not audience:
        if any(t in tags for t in ("Agent", "RAG/知识库", "自动化/工作流", "MCP")):
            audience = "想做 AI 应用 / 工作流自动化的开发者、创业者与内容创作者"
        elif any(t in tags for t in ("模型/权重", "推理加速/部署", "端侧/本地部署", "训练/微调")):
            audience = "关注模型部署、私有化与算力优化的工程师 / 企业技术负责人"
        elif any(t in tags for t in ("教程/资源", "工具/CLI", "编程助手")):
            audience = "希望提效的开发者、技术博主与开源学习者"
        else:
            audience = "技术开发者、开源爱好者与寻找项目机会的内容创作者"
    lines.append("## 适合人群")
    lines.append(f"- {audience}")
    lines.append("")

    lines.append("## 如何上手")
    cmds = readme.get("install_cmds") or []
    if cmds:
        lines.append("```bash")
        lines.extend(cmds[:5])
        lines.append("```")
    elif project.get("url"):
        lines.append(f"- 前往仓库 README 查看安装说明：{project['url']}")
    else:
        lines.append("- 暂无安装信息")
    if readme.get("demo_url"):
        lines.append(f"- 在线体验：{readme['demo_url']}")
    lines.append("")

    lines.append("## 商业价值评估")
    lines.append(f"**机会分 {score.get('total', 0)} / 100 · {score.get('stage', '-')}**")
    lines.append("")
    lines.append("| 维度 | 得分 | 依据 |")
    lines.append("|---|---|---|")
    for key in ("license", "maturity", "ease", "heat", "monetize"):
        d = dims.get(key) or {}
        lines.append(f"| {d.get('label', key)} | {d.get('score', 0)}/{d.get('max', 0)} | {d.get('reason', '')} |")
    lines.append("")
    lines.append("**变现路径**")
    paths = ai.get("monetization") or [f"{x['path']}：{x['reason']}" for x in (score.get("paths") or [])]
    for path in paths[:3]:
        lines.append(f"- {path}")
    lines.append("")

    risks = ai.get("risks") or []
    if lic.get("commercial_note"):
        risks.append(f"许可：{lic.get('commercial_note')}")
    if project.get("archived"):
        risks.append("仓库已归档，后续无维护更新")
    if not project.get("meta_refreshed_at"):
        risks.append("尚未补全 GitHub 元数据，热度/活跃度分数为估算值")
    if risks:
        lines.append("## 风险提示")
        lines.extend(f"- {r}" for r in risks[:5])
        lines.append("")

    mentions = sorted(project.get("mentions") or [], key=lambda m: m.get("publish_time") or 0, reverse=True)
    if mentions:
        lines.append("## 来源文章")
        for m in mentions[:8]:
            lines.append(f"- [{m.get('title', '')}]({m.get('link', '')}) — {m.get('account', '')} · {m.get('publish_date', '')}")
        lines.append("")
    lines.append("---")
    lines.append("> 评分为启发式评估，仅供参考，不构成投资或法律建议；以仓库 LICENSE 原文为准。")
    return "\n".join(lines)


def _safe_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", str(name or "")).strip() or "untitled"


def _obsidian_frontmatter(data: dict) -> str:
    lines = ["---"]
    for k, v in data.items():
        if isinstance(v, list):
            if v:
                lines.append(f"{k}:")
                lines.extend(f"  - {json.dumps(str(x), ensure_ascii=False)}" for x in v)
            else:
                lines.append(f"{k}: []")
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            lines.append(f"{k}: {v}")
        else:
            lines.append(f"{k}: {json.dumps(str(v), ensure_ascii=False)}")
    lines.append("---")
    return "\n".join(lines)


def export_to_obsidian(
    settings: dict | None = None,
    repo_ids: list[str] | None = None,
    include_briefing: bool = False,
    only_watched: bool = False,
) -> dict:
    settings = settings or get_os_settings()
    export_dir = (settings.get("obsidian_export_dir") or "").strip()
    if not export_dir:
        raise RuntimeError("请先在「追踪源 → 设置」中填写 Obsidian 导出目录")
    out_dir = Path(export_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    projects = _load_projects()
    if repo_ids:
        targets = [projects[r] for r in repo_ids if r in projects]
    elif only_watched:
        targets = [p for p in projects.values() if p.get("watched")]
    else:
        targets = list(projects.values())
    written: list[str] = []
    for p in targets:
        card = build_card_markdown(p)
        fm = _obsidian_frontmatter({
            "title": p.get("full_name") or p.get("repo_id"),
            "repo_id": p.get("repo_id", ""),
            "url": p.get("url", ""),
            "source": "open-source-tracker",
            "created": _now_dt().strftime("%Y-%m-%d"),
            "tags": ["开源项目"] + list(p.get("tags") or [])[:6],
            "stars": _safe_int(p.get("stars")),
            "opportunity_score": _safe_int((p.get("score") or {}).get("total")),
            "license": (p.get("license") or {}).get("spdx", ""),
        })
        filename = _safe_filename(f"{p.get('owner', '')}__{p.get('name', '')}.md")
        path = out_dir / filename
        path.write_text(fm + "\n\n" + card + "\n", encoding="utf-8")
        written.append(str(path))
    if include_briefing:
        b = build_briefing("daily")
        md = b.get("markdown") or ""
        path = out_dir / f"开源项目机会简报-{b.get('date')}.md"
        path.write_text(md + "\n", encoding="utf-8")
        written.append(str(path))
    return {"written": len(written), "dir": str(out_dir), "files": written}


def push_feishu_briefing(briefing: dict, settings: dict | None = None) -> dict:
    settings = settings or get_os_settings()
    webhook = (settings.get("feishu_webhook_url") or "").strip()
    if not webhook:
        raise RuntimeError("尚未配置飞书机器人 Webhook（设置 → 机会简报推送）")
    md = briefing.get("markdown") or briefing_to_markdown(briefing)
    title = f"开源项目{'每周' if briefing.get('period') == 'weekly' else '每日'}机会简报 · {briefing.get('date', '')}"
    payload = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {"template": "blue", "title": {"tag": "plain_text", "content": title}},
            "elements": [{"tag": "markdown", "content": md[:3500] + ("\n\n…（内容过长已截断，完整版见系统）" if len(md) > 3500 else "")}],
        },
    }
    resp = req.post(webhook, json=payload, timeout=15)
    if resp.status_code >= 400:
        raise RuntimeError(f"飞书推送失败：HTTP {resp.status_code} {resp.text[:160]}")
    try:
        body = resp.json()
    except Exception:
        body = {}
    if isinstance(body, dict) and _safe_int(body.get("code"), 0) != 0:
        raise RuntimeError(f"飞书推送失败：{body.get('msg') or body}")
    return {"ok": True, "title": title}


# ─────────────────────────────────────────────────────────────
# 筛选 / 导出数据准备
# ─────────────────────────────────────────────────────────────

def _parse_time_bound(value, *, is_end: bool = False) -> int | None:
    """解析时间范围边界为 epoch 秒。

    支持：YYYY-MM-DD（按本地日首/日尾）、datetime-local 的 YYYY-MM-DDTHH:MM
    （结束统一补齐到该分钟最后一秒）、以及完整 ISO 时间。非法返回 None。
    """
    s = str(value or "").strip()
    if not s:
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            parsed = dt.datetime.strptime(s, "%Y-%m-%d")
            if is_end:
                parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999999)
            return int(parsed.timestamp())
        raw = s.replace("Z", "+00:00").replace("/", "-")
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", raw):
            parsed = dt.datetime.strptime(raw.replace(" ", "T"), "%Y-%m-%dT%H:%M")
            if is_end:
                parsed = parsed.replace(second=59, microsecond=999999)
            return int(parsed.timestamp())
        parsed = dt.datetime.fromisoformat(raw)
        return int(parsed.timestamp())
    except Exception:  # noqa: BLE001
        return None


def _filter_articles(args) -> list[dict]:
    with _STORE_LOCK:
        articles = _load_articles()
        projects = _load_projects()
    date = (args.get("date") or "").strip()
    start_raw = (args.get("start") or "").strip()
    end_raw = (args.get("end") or "").strip()
    use_range = bool(start_raw or end_raw)
    start_ts = _parse_time_bound(start_raw, is_end=False) if start_raw else None
    end_ts = _parse_time_bound(end_raw, is_end=True) if end_raw else None
    if use_range and ((start_raw and start_ts is None) or (end_raw and end_ts is None)):
        return []
    source = (args.get("source") or "").strip()
    q = (args.get("q") or "").strip().lower()
    tag = (args.get("tag") or "").strip()
    atype = (args.get("article_type") or args.get("atype") or "").strip()
    unread = str(args.get("unread") or "").lower() in ("1", "true", "yes")
    items = []
    for a in articles:
        if use_range:
            ts = _safe_int(a.get("publish_time"))
            if start_ts is not None and ts < start_ts:
                continue
            if end_ts is not None and ts > end_ts:
                continue
        elif date and (a.get("publish_date") or "") != date:
            continue
        if source and source not in (a.get("account") or "") and source != (a.get("fakeid") or ""):
            continue
        if atype and (a.get("article_type") or "") != atype:
            continue
        if unread and a.get("read"):
            continue
        if tag:
            p_tags = {t for rid in a.get("projects") or [] for t in ((projects.get(rid) or {}).get("tags") or [])}
            if tag not in (a.get("tags") or []) and tag not in p_tags:
                continue
        if q:
            hay = " ".join([
                a.get("title") or "", a.get("digest") or "", a.get("account") or "",
                " ".join(a.get("projects") or []),
            ]).lower()
            if q not in hay:
                continue
        items.append(a)
    sort = (args.get("sort") or "newest").lower()
    items.sort(key=lambda a: _safe_int(a.get("publish_time")), reverse=(sort != "oldest"))
    return items


def _article_payload(a: dict, projects: dict[str, dict]) -> dict:
    data = _article_brief(a)
    briefs = []
    for rid in a.get("projects") or []:
        p = projects.get(rid)
        if p:
            briefs.append(_project_brief(p))
    data["projects_info"] = briefs
    return data


def _filter_projects(args) -> list[dict]:
    with _STORE_LOCK:
        projects = list(_load_projects().values())
    now = _now_dt()
    q = (args.get("q") or "").strip().lower()
    tag = (args.get("tag") or "").strip()
    language = (args.get("language") or "").strip()
    source = (args.get("source") or "").strip()
    pipeline_stage = (args.get("pipeline_stage") or "").strip()
    heat_stage = (args.get("heat_stage") or "").strip()
    watched = str(args.get("watched") or "").lower() in ("1", "true", "yes")
    items = []
    for p in projects:
        if watched and not p.get("watched"):
            continue
        if tag and tag not in (p.get("tags") or []):
            continue
        if language and (p.get("language") or "").lower() != language.lower():
            continue
        if source and source not in (p.get("source_accounts") or []):
            continue
        if pipeline_stage and (p.get("pipeline") or {}).get("stage") != pipeline_stage:
            continue
        if heat_stage and ((p.get("score") or {}).get("stage") or "") != heat_stage:
            continue
        if q:
            hay = " ".join([
                p.get("full_name") or "", p.get("intro") or "",
                (p.get("readme") or {}).get("intro") or "",
                p.get("description") or "", p.get("summary_zh") or "",
                " ".join(p.get("tags") or []), p.get("language") or "",
            ]).lower()
            if q not in hay:
                continue
        items.append(p)

    sort = (args.get("sort") or "recent").lower()
    if sort == "score":
        items.sort(key=lambda p: (-_safe_int((p.get("score") or {}).get("total")), p.get("repo_id", "")))
    elif sort == "stars":
        items.sort(key=lambda p: (-_safe_int(p.get("stars")), p.get("repo_id", "")))
    elif sort == "velocity":
        items.sort(key=lambda p: (-_safe_int(star_velocity(p, now).get("gain")), -_safe_int(p.get("stars"))))
    elif sort == "mentions":
        items.sort(key=lambda p: (-_safe_int(p.get("mention_count")), p.get("repo_id", "")))
    else:
        items.sort(key=lambda p: (p.get("last_seen") or "", -_safe_int(p.get("stars"))), reverse=True)
    return items


def _projects_facets(projects: list[dict]) -> dict:
    lang_counter = Counter((p.get("language") or "").strip() for p in projects if (p.get("language") or "").strip())
    tag_counter = Counter(t for p in projects for t in (p.get("tags") or []))
    source_counter = Counter(s for p in projects for s in (p.get("source_accounts") or []))
    stage_counter = Counter((p.get("pipeline") or {}).get("stage", "inbox") for p in projects)
    return {
        "languages": [{"language": k, "count": v} for k, v in lang_counter.most_common(20)],
        "tags": [{"tag": k, "count": v} for k, v in tag_counter.most_common(30)],
        "sources": [{"account": k, "count": v} for k, v in source_counter.most_common(20)],
        "pipeline": [{"stage": k, "count": v} for k, v in stage_counter.items()],
    }


def _csv_response(rows: list[list], headers: list[str], filename: str) -> Response:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    data = "\ufeff" + buf.getvalue()
    return Response(
        data,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _text_response(text: str, filename: str, mimetype: str = "text/markdown; charset=utf-8") -> Response:
    return Response(
        text,
        mimetype=mimetype,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ─────────────────────────────────────────────────────────────
# API 路由
# ─────────────────────────────────────────────────────────────

@open_source_bp.route("/overview", methods=["GET"])
def api_overview():
    settings = get_os_settings()
    today = _now_dt().strftime("%Y-%m-%d")
    with _STORE_LOCK:
        articles = _load_articles()
        projects = _load_projects()
        sources = get_sources()
        runs = _load_runs()
    today_articles = sum(1 for a in articles if a.get("publish_date") == today)
    today_new = sum(1 for p in projects.values() if _date_part(p.get("first_seen")) == today)
    alerts = compute_alerts(projects)
    dates = sorted({a.get("publish_date") for a in articles if a.get("publish_date")}, reverse=True)[:30]
    running = tracker.current_run() if tracker.is_running() else None
    last_run = None
    for r in reversed(runs):
        if r.get("status") != "running":
            last_run = r
            break
    llm_cfg = _llm_config(settings)
    return jsonify({
        "today": today,
        "dates": dates,
        "stats": {
            "today_articles": today_articles,
            "today_new_projects": today_new,
            "total_projects": len(projects),
            "total_articles": len(articles),
            "sources": len(sources),
            "enabled_sources": sum(1 for s in sources if s.get("enabled", True)),
            "unread": sum(1 for a in articles if not a.get("read")),
            "watched": sum(1 for p in projects.values() if p.get("watched")),
            "alerts": len(alerts),
            "today_alerts": len([a for a in alerts if _date_part(a.get("at")) == today]),
        },
        "running": tracker.is_running(),
        "run": running or last_run,
        "dates": dates,
        "config": {
            "enabled": bool(settings.get("enabled", True)),
            "interval_minutes": _safe_int(settings.get("interval_minutes"), 60),
            "github_token_configured": bool(_effective_github_token(settings)),
            "github_token_from_env": bool(not settings.get("github_token") and _effective_github_token(settings)),
            "llm_configured": all(llm_cfg.values()),
            "feishu_configured": bool(settings.get("feishu_webhook_url")),
            "obsidian_configured": bool(settings.get("obsidian_export_dir")),
            "obsidian_auto_export": bool(settings.get("obsidian_auto_export")),
            "tag_subscriptions": settings.get("tag_subscriptions") or [],
        },
        "sources": sources,
    })


@open_source_bp.route("/feed", methods=["GET"])
def api_feed():
    today = _now_dt().strftime("%Y-%m-%d")
    start_raw = (request.args.get("start") or "").strip()
    end_raw = (request.args.get("end") or "").strip()
    use_range = bool(start_raw or end_raw)
    date = ""
    if use_range:
        start_ts = _parse_time_bound(start_raw, is_end=False) if start_raw else None
        end_ts = _parse_time_bound(end_raw, is_end=True) if end_raw else None
        if start_raw and start_ts is None:
            return _err("开始时间格式无效，请使用 2026-12-25 或 2026-12-25T09:30")
        if end_raw and end_ts is None:
            return _err("结束时间格式无效，请使用 2026-12-25 或 2026-12-25T09:30")
        if start_ts is not None and end_ts is not None and start_ts > end_ts:
            return _err("开始时间不能晚于结束时间")
    else:
        date = (request.args.get("date") or today).strip()
    page = max(1, _safe_int(request.args.get("page"), 1))
    page_size = max(1, min(100, _safe_int(request.args.get("page_size"), 20)))
    with _STORE_LOCK:
        projects = _load_projects()
    filtered = _filter_articles({**request.args, "date": date})
    total = len(filtered)
    start = (page - 1) * page_size
    items = [_article_payload(a, projects) for a in filtered[start:start + page_size]]
    return jsonify({
        "date": date,
        "start": start_raw if use_range else "",
        "end": end_raw if use_range else "",
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_more": start + page_size < total,
    })


@open_source_bp.route("/articles/read", methods=["POST"])
def api_article_read():
    data = request.get_json(silent=True) or {}
    aid = str(data.get("id") or "").strip()
    if not aid:
        return _err("缺少文章 id")
    read = bool(data.get("read", True))
    with _STORE_LOCK:
        articles = _load_articles()
        target = next((a for a in articles if a.get("id") == aid), None)
        if not target:
            return _err("文章不存在", 404)
        target["read"] = read
        target["read_at"] = _iso_now() if read else ""
        _save_articles(articles)
    return jsonify({"ok": True, "id": aid, "read": read})


@open_source_bp.route("/projects", methods=["GET"])
def api_projects():
    page = max(1, _safe_int(request.args.get("page"), 1))
    page_size = max(1, min(100, _safe_int(request.args.get("page_size"), 24)))
    filtered = _filter_projects(request.args)
    total = len(filtered)
    start = (page - 1) * page_size
    items = [_project_summary(p) for p in filtered[start:start + page_size]]
    with _STORE_LOCK:
        all_projects = list(_load_projects().values())
    return jsonify({
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_more": start + page_size < total,
        "facets": _projects_facets(all_projects),
    })


@open_source_bp.route("/project", methods=["GET"])
def api_project_detail():
    repo_id = (request.args.get("repo_id") or "").strip().lower()
    if not repo_id:
        return _err("缺少 repo_id")
    with _STORE_LOCK:
        projects = _load_projects()
    p = projects.get(repo_id)
    if not p:
        return _err("项目不存在", 404)
    if not (p.get("score") or {}).get("total"):
        recompute_project_score(p)
    data = dict(p)
    data["score"] = p.get("score") or {}
    data["velocity"] = star_velocity(p)
    data["alerts"] = [a for a in compute_alerts({repo_id: p})]
    data["related"] = _related_projects(p, projects)
    data["brief"] = _project_summary(p)
    data["intro"], data["intro_source"] = project_intro(p)
    return jsonify({"project": data, "related": data["related"]})


@open_source_bp.route("/project/card", methods=["GET"])
def api_project_card():
    repo_id = (request.args.get("repo_id") or "").strip().lower()
    with _STORE_LOCK:
        projects = _load_projects()
    p = projects.get(repo_id)
    if not p:
        return _err("项目不存在", 404)
    md = build_card_markdown(p)
    return jsonify({"repo_id": repo_id, "markdown": md, "brief": _project_summary(p)})


@open_source_bp.route("/project/compare", methods=["GET"])
def api_project_compare():
    ids = [x.strip().lower() for x in (request.args.get("ids") or "").split(",") if x.strip()]
    ids = ids[:6]
    with _STORE_LOCK:
        projects = _load_projects()
    items = []
    for rid in ids:
        p = projects.get(rid)
        if p:
            items.append(_project_summary(p))
    return jsonify({"items": items})


@open_source_bp.route("/project/watch", methods=["POST"])
def api_project_watch():
    data = request.get_json(silent=True) or {}
    repo_id = str(data.get("repo_id") or "").strip().lower()
    if not repo_id:
        return _err("缺少 repo_id")
    with _STORE_LOCK:
        projects = _load_projects()
        p = projects.get(repo_id)
        if not p:
            return _err("项目不存在", 404)
        if "watched" in data:
            p["watched"] = bool(data.get("watched"))
        else:
            p["watched"] = not bool(p.get("watched"))
        _save_projects(projects)
    return jsonify({"ok": True, "repo_id": repo_id, "watched": p["watched"]})


@open_source_bp.route("/project/pipeline", methods=["PATCH", "POST"])
def api_project_pipeline():
    data = request.get_json(silent=True) or {}
    repo_id = str(data.get("repo_id") or "").strip().lower()
    if not repo_id:
        return _err("缺少 repo_id")
    with _STORE_LOCK:
        projects = _load_projects()
        p = projects.get(repo_id)
        if not p:
            return _err("项目不存在", 404)
        pipe = p.get("pipeline") or {}
        if "stage" in data:
            stage = str(data.get("stage") or "").strip()
            if stage not in PIPELINE_STAGE_KEYS:
                return _err("无效的管线阶段")
            pipe["stage"] = stage
        if "priority" in data:
            pr = str(data.get("priority") or "").strip().upper()
            if pr not in PIPELINE_PRIORITIES:
                return _err("优先级只能是 P0 / P1 / P2")
            pipe["priority"] = pr
        if "verdict" in data:
            pipe["verdict"] = str(data.get("verdict") or "")[:40]
        if "next_action" in data:
            pipe["next_action"] = str(data.get("next_action") or "")[:300]
        if "note" in data:
            pipe["note"] = str(data.get("note") or "")[:2000]
        pipe["updated_at"] = _iso_now()
        p["pipeline"] = pipe
        _save_projects(projects)
    return jsonify({"ok": True, "repo_id": repo_id, "pipeline": pipe})


@open_source_bp.route("/project/refresh", methods=["POST"])
def api_project_refresh():
    data = request.get_json(silent=True) or {}
    repo_id = str(data.get("repo_id") or "").strip().lower()
    if not repo_id:
        return _err("缺少 repo_id")
    ok, status = tracker._enrich_single(repo_id)
    if not ok:
        msg = "GitHub API 限流，请稍后再试或配置 Token" if status == "rate_limited" else f"更新失败：{status}"
        return _err(msg, 429 if status == "rate_limited" else 400)
    with _STORE_LOCK:
        projects = _load_projects()
    p = projects.get(repo_id)
    if not p:
        return _err("项目不存在", 404)
    return jsonify({
        "ok": True,
        "repo_id": repo_id,
        "project": _project_summary(p),
        "velocity": star_velocity(p),
    })


@open_source_bp.route("/project/star-history", methods=["POST"])
def api_project_star_history():
    data = request.get_json(silent=True) or {}
    repo_id = str(data.get("repo_id") or "").strip().lower()
    if not repo_id:
        return _err("缺少 repo_id")
    settings = get_os_settings()
    token = _effective_github_token(settings)
    with _STORE_LOCK:
        projects = _load_projects()
    p = projects.get(repo_id)
    if not p:
        return _err("项目不存在", 404)
    max_pages = _safe_int(data.get("max_pages"), _safe_int(settings.get("star_history_pages"), 3))
    ok, msg = refresh_stargazer_history(p, token=token, max_pages=max_pages)
    if not ok:
        if msg == "rate_limited":
            return _err("GitHub API 限流，请稍后再试或配置 Token", 429)
        return _err(f"获取 Star 历史失败：{msg}", 400)
    with _STORE_LOCK:
        projects[repo_id] = p
        _save_projects(projects)
    return jsonify({"ok": True, "repo_id": repo_id, "points": p.get("star_history_est", []), "message": msg})


@open_source_bp.route("/project/ai", methods=["POST"])
def api_project_ai():
    data = request.get_json(silent=True) or {}
    repo_id = str(data.get("repo_id") or "").strip().lower()
    if not repo_id:
        return _err("缺少 repo_id")
    with _STORE_LOCK:
        projects = _load_projects()
    p = projects.get(repo_id)
    if not p:
        return _err("项目不存在", 404)
    try:
        insight = llm_insights(p)
    except RuntimeError as exc:
        return _err(str(exc), 400)
    except Exception as exc:  # noqa: BLE001
        return _err(f"AI 解读失败：{exc}", 502)
    p["ai"] = insight
    with _STORE_LOCK:
        projects[repo_id] = p
        _save_projects(projects)
    return jsonify({"ok": True, "repo_id": repo_id, "ai": insight})


@open_source_bp.route("/tags", methods=["GET"])
def api_tags():
    with _STORE_LOCK:
        articles = _load_articles()
        projects = _load_projects()
    proj_counter = Counter(t for p in projects.values() for t in (p.get("tags") or []))
    art_counter = Counter(t for a in articles for t in (a.get("tags") or []))
    items = []
    for tag in TAG_ORDER:
        items.append({
            "tag": tag,
            "category": TAG_CATEGORY.get(tag, "other"),
            "projects": proj_counter.get(tag, 0),
            "articles": art_counter.get(tag, 0),
        })
    items.sort(key=lambda x: (-(x["projects"] + x["articles"]), TAG_ORDER.index(x["tag"])))
    return jsonify({"items": items, "article_types": ARTICLE_TYPES, "pipeline_stages": PIPELINE_STAGES})


@open_source_bp.route("/sources", methods=["GET"])
def api_sources():
    sources = get_sources()
    counts = Counter(a.get("account") for a in _load_articles())
    for s in sources:
        s["article_count"] = counts.get(s.get("nickname"), 0)
    presets = []
    existing_names = {s.get("nickname") for s in sources}
    preset_meta = {
        "开源星探": "追踪新开源项目与 GitHub 热门",
        "开源AI项目落地": "关注可落地的 AI 开源项目",
    }
    for name in BUILTIN_SOURCES:
        presets.append({
            "nickname": name,
            "description": preset_meta.get(name, ""),
            "added": name in existing_names,
        })
    return jsonify({"sources": sources, "presets": presets})


@open_source_bp.route("/sources", methods=["POST"])
def api_sources_add():
    data = request.get_json(silent=True) or {}
    nickname = str(data.get("nickname") or "").strip()
    fakeid = str(data.get("fakeid") or "").strip()
    backfill_days = data.get("backfill_days")
    if nickname.lower().startswith("biz:"):
        fakeid = nickname[4:].strip()
        nickname = ""
    if not nickname and not fakeid:
        return _err("请输入公众号昵称或 fakeid")
    try:
        resolved = resolve_source(nickname=nickname, fakeid=fakeid)
    except ValueError as exc:
        return _err(str(exc), 400)
    except RuntimeError as exc:
        return _err(str(exc), 400)
    settings = get_os_settings()
    default_days = _safe_int(settings.get("default_backfill_days"), 7)
    backfill = default_days if backfill_days is None else max(0, min(365, _safe_int(backfill_days, default_days)))
    with _STORE_LOCK:
        sources = get_sources()
        existing = next((s for s in sources if s.get("fakeid") == resolved["fakeid"]), None)
        if existing:
            existing.update({
                "nickname": resolved.get("nickname") or existing.get("nickname"),
                "avatar": resolved.get("avatar") or existing.get("avatar"),
                "enabled": True,
                "backfill_days": backfill,
            })
            source = existing
        else:
            source = {
                "fakeid": resolved["fakeid"],
                "nickname": resolved.get("nickname") or nickname or resolved["fakeid"],
                "alias": "",
                "avatar": resolved.get("avatar") or "",
                "enabled": True,
                "backfill_days": backfill,
                "last_sync_at": "",
                "last_article_time": "",
                "last_error": "",
                "added_at": _iso_now(),
            }
            sources.append(source)
        _save_sources(sources)
    return jsonify({"ok": True, "source": source})


@open_source_bp.route("/sources", methods=["PATCH", "PUT"])
def api_sources_patch():
    data = request.get_json(silent=True) or {}
    fakeid = str(data.get("fakeid") or "").strip()
    if not fakeid:
        return _err("缺少 fakeid")
    with _STORE_LOCK:
        sources = get_sources()
        target = next((s for s in sources if s.get("fakeid") == fakeid), None)
        if not target:
            return _err("追踪源不存在", 404)
        if "enabled" in data:
            target["enabled"] = bool(data.get("enabled"))
        if "backfill_days" in data:
            target["backfill_days"] = max(0, min(365, _safe_int(data.get("backfill_days"), 7)))
        if "nickname" in data and str(data.get("nickname") or "").strip():
            target["nickname"] = str(data.get("nickname")).strip()[:80]
        _save_sources(sources)
    return jsonify({"ok": True, "source": target})


@open_source_bp.route("/sources", methods=["DELETE"])
def api_sources_delete():
    fakeid = str(request.args.get("fakeid") or "").strip()
    if not fakeid:
        return _err("缺少 fakeid")
    with _STORE_LOCK:
        sources = get_sources()
        remain = [s for s in sources if s.get("fakeid") != fakeid]
        if len(remain) == len(sources):
            return _err("追踪源不存在", 404)
        _save_sources(remain)
    return jsonify({"ok": True, "fakeid": fakeid})


@open_source_bp.route("/run", methods=["POST"])
def api_run():
    data = request.get_json(silent=True) or {}
    fakeid = str(data.get("fakeid") or "").strip() or None
    if tracker.is_running():
        return jsonify({"started": False, "busy": True, "run": tracker.current_run()})
    if fakeid:
        sources = get_sources()
        if not any(s.get("fakeid") == fakeid for s in sources):
            return _err("追踪源不存在，请先添加", 400)
    run_id = _new_run_id()

    def _bg():
        try:
            tracker.run_sync(fakeid=fakeid, trigger="manual", run_id=run_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("open_source manual run failed: %s", exc)

    threading.Thread(target=_bg, daemon=True, name="open-source-run").start()
    return jsonify({"started": True, "busy": False, "run_id": run_id})


@open_source_bp.route("/runs", methods=["GET"])
def api_runs():
    with _STORE_LOCK:
        runs = _load_runs()
        now_iso = _iso_now()
        stale = False
        for r in runs:
            if r.get("status") == "running" and not tracker.is_running():
                r["status"] = "interrupted"
                r["finished_at"] = now_iso
                r["errors"] = list(r.get("errors") or []) + ["服务重启或任务中断"]
                stale = True
        if stale:
            _save_runs(runs)
    running = tracker.current_run() if tracker.is_running() else None
    return jsonify({
        "items": list(reversed(runs))[:50],
        "running": tracker.is_running(),
        "current": running,
    })


@open_source_bp.route("/briefing", methods=["GET"])
def api_briefing():
    period = request.args.get("period") or "daily"
    date_str = request.args.get("date") or ""
    b = build_briefing(period=period, date_str=date_str)
    return jsonify({"briefing": b, "markdown": b.get("markdown", "")})


@open_source_bp.route("/briefing/push", methods=["POST"])
def api_briefing_push():
    data = request.get_json(silent=True) or {}
    period = data.get("period") or "daily"
    date_str = data.get("date") or ""
    b = build_briefing(period=period, date_str=date_str)
    try:
        res = push_feishu_briefing(b)
    except RuntimeError as exc:
        return _err(str(exc), 400)
    except Exception as exc:  # noqa: BLE001
        return _err(f"飞书推送失败：{exc}", 502)
    return jsonify({"ok": True, "result": res, "title": res.get("title")})


@open_source_bp.route("/collections", methods=["GET"])
def api_collections():
    cols = _load_collections()
    with _STORE_LOCK:
        projects = _load_projects()
    items = []
    for c in cols:
        ids = [r for r in (c.get("repo_ids") or []) if r in projects]
        items.append({
            **c,
            "repo_ids": ids,
            "count": len(ids),
            "projects": [_project_brief(projects[r]) for r in ids[:12]],
        })
    items.sort(key=lambda c: c.get("updated_at") or "", reverse=True)
    return jsonify({"items": items})


@open_source_bp.route("/collections", methods=["POST"])
def api_collections_create():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    if not name:
        return _err("请填写专题名称")
    repo_ids = [str(r).strip().lower() for r in (data.get("repo_ids") or []) if str(r).strip()]
    with _STORE_LOCK:
        projects = _load_projects()
        cols = _load_collections()
        cid = "col_" + hashlib.sha1(f"{name}-{_iso_now()}".encode("utf-8")).hexdigest()[:8]
        col = {
            "id": cid,
            "name": name[:80],
            "description": str(data.get("description") or "")[:300],
            "repo_ids": [r for r in dict.fromkeys(repo_ids) if r in projects],
            "created_at": _iso_now(),
            "updated_at": _iso_now(),
        }
        cols.append(col)
        _save_collections(cols)
    return jsonify({"ok": True, "collection": col})


@open_source_bp.route("/collections", methods=["PATCH", "PUT"])
def api_collections_update():
    data = request.get_json(silent=True) or {}
    cid = str(data.get("id") or "").strip()
    if not cid:
        return _err("缺少专题 id")
    with _STORE_LOCK:
        cols = _load_collections()
        target = next((c for c in cols if c.get("id") == cid), None)
        if not target:
            return _err("专题不存在", 404)
        projects = _load_projects()
        if "name" in data and str(data.get("name") or "").strip():
            target["name"] = str(data.get("name")).strip()[:80]
        if "description" in data:
            target["description"] = str(data.get("description") or "")[:300]
        if "repo_ids" in data:
            ids = [str(r).strip().lower() for r in (data.get("repo_ids") or []) if str(r).strip()]
            target["repo_ids"] = [r for r in dict.fromkeys(ids) if r in projects]
        if "add_repo" in data:
            r = str(data.get("add_repo") or "").strip().lower()
            if r in projects and r not in target["repo_ids"]:
                target["repo_ids"].append(r)
        if "remove_repo" in data:
            r = str(data.get("remove_repo") or "").strip().lower()
            target["repo_ids"] = [x for x in target["repo_ids"] if x != r]
        target["updated_at"] = _iso_now()
        _save_collections(cols)
    return jsonify({"ok": True, "collection": target})


@open_source_bp.route("/collections", methods=["DELETE"])
def api_collections_delete():
    cid = str(request.args.get("id") or "").strip()
    if not cid:
        return _err("缺少专题 id")
    with _STORE_LOCK:
        cols = _load_collections()
        remain = [c for c in cols if c.get("id") != cid]
        if len(remain) == len(cols):
            return _err("专题不存在", 404)
        _save_collections(remain)
    return jsonify({"ok": True, "id": cid})


def _collections_markdown(col: dict, projects: dict[str, dict]) -> str:
    lines = [f"# {col.get('name', '开源项目专题')}", ""]
    if col.get("description"):
        lines.extend([f"> {col['description']}", ""])
    ids = [r for r in (col.get("repo_ids") or []) if r in projects]
    lines.append(f"共 {len(ids)} 个项目 · 由开源项目追踪生成 · {_now_dt().strftime('%Y-%m-%d')}")
    lines.append("")
    for idx, rid in enumerate(ids, 1):
        p = projects[rid]
        b = _project_brief(p)
        lines.append(f"## {idx}. {b['full_name']}")
        lines.append("")
        lines.append(f"- 定位：{b.get('intro') or b.get('description') or b.get('summary_zh') or '待补充'}")
        lines.append(f"- 仓库：{b.get('url')} · ⭐ {_fmt_stars(b.get('stars'))} · 机会分 {b.get('score_total', 0)}")
        lines.append(
            f"- 标签：{'、'.join(b.get('tags', [])[:5]) or '未分类'} · "
            f"许可：{b.get('license', {}).get('spdx') or '未声明'}（{_risk_label(b.get('license', {}).get('commercial_risk', 'unknown'))}）"
        )
        paths = (p.get("score") or {}).get("paths") or []
        if paths:
            lines.append(f"- 变现路径：{paths[0]['path']} — {paths[0]['reason']}")
        lines.append("")
    lines.append("---")
    lines.append("> 评分为启发式评估，仅供参考；商用前请以仓库 LICENSE 原文为准。")
    return "\n".join(lines)


@open_source_bp.route("/export", methods=["GET"])
def api_export():
    export_type = (request.args.get("type") or "projects").strip().lower()
    fmt = (request.args.get("format") or "md").strip().lower()
    stamp = _now_dt().strftime("%Y%m%d")
    with _STORE_LOCK:
        projects_map = _load_projects()

    if export_type == "projects":
        items = _filter_projects(request.args)
        if fmt == "json":
            payload = {"exported_at": _iso_now(), "type": "projects", "items": [_project_summary(p) for p in items]}
            return _text_response(json.dumps(payload, ensure_ascii=False, indent=2),
                                  f"open-source-projects-{stamp}.json", "application/json; charset=utf-8")
        if fmt == "csv":
            headers = [
                "repo_id", "full_name", "url", "platform", "language", "stars", "star_gain_7d",
                "star_pct_7d", "license", "license_risk", "opportunity_score", "heat_stage",
                "pipeline_stage", "priority", "tags", "first_seen", "last_seen", "mention_count",
                "source_accounts", "description", "summary_zh", "intro", "intro_source", "homepage",
            ]
            rows = []
            for p in items:
                b = _project_summary(p)
                rows.append([
                    b["repo_id"], b["full_name"], b["url"], b["platform"], b["language"], b["stars"],
                    b["star_gain_7d"], b["star_pct_7d"], b["license"].get("spdx", ""),
                    b["license"].get("commercial_risk", ""), b["score_total"], b["heat_stage"],
                    b["pipeline_stage"], b["priority"], " / ".join(b["tags"]),
                    b["first_seen"], b["last_seen"], b["mention_count"],
                    " / ".join(b["source_accounts"]), b["description"], b["summary_zh"],
                    b.get("intro", ""), b.get("intro_source", ""), b["homepage"],
                ])
            return _csv_response(rows, headers, f"open-source-projects-{stamp}.csv")
        lines = [
            "---",
            f"title: 开源项目库导出（{stamp}）",
            f"exported: {_iso_now()}",
            "source: open-source-tracker",
            "tags: [开源项目]",
            "---",
            "",
            f"# 开源项目库（{len(items)} 个）",
            "",
            "| 项目 | Stars | 7日增速 | 机会分 | 阶段 | 许可 | 标签 | 管线 |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for p in items:
            b = _project_summary(p)
            gain = f"+{b['star_gain_7d']}" if b["star_gain_7d"] else "-"
            lic = b["license"].get("spdx") or "未声明"
            lines.append(
                f"| [{b['full_name']}]({b['url']}) | {_fmt_stars(b['stars'])} | {gain} | "
                f"{b['score_total']} | {b['heat_stage'] or '-'} | {lic}（{_risk_label(b['license'].get('commercial_risk', 'unknown'))}） | "
                f"{'、'.join(b['tags'][:4]) or '-'} | {PIPELINE_STAGE_LABELS.get(b['pipeline_stage'], b['pipeline_stage'])} |"
            )
        lines.append("")
        lines.append("> 评分与许可提示为启发式参考，不构成投资或法律建议。")
        return _text_response("\n".join(lines), f"open-source-projects-{stamp}.md")

    if export_type == "articles":
        items = _filter_articles(request.args)
        if fmt == "json":
            payload = {"exported_at": _iso_now(), "type": "articles", "items": [_article_brief(a) for a in items]}
            return _text_response(json.dumps(payload, ensure_ascii=False, indent=2),
                                  f"open-source-articles-{stamp}.json", "application/json; charset=utf-8")
        if fmt == "csv":
            headers = ["id", "account", "title", "publish_date", "publish_time", "link", "article_type", "tags", "projects", "read"]
            rows = []
            for a in items:
                rows.append([
                    a.get("id", ""), a.get("account", ""), a.get("title", ""), a.get("publish_date", ""),
                    _ts_to_iso(a.get("publish_time", 0)), a.get("link", ""), a.get("article_type", ""),
                    " / ".join(a.get("tags") or []), " / ".join(a.get("projects") or []),
                    "1" if a.get("read") else "0",
                ])
            return _csv_response(rows, headers, f"open-source-articles-{stamp}.csv")
        lines = [f"# 开源项目追踪文章（{len(items)} 篇）", ""]
        for a in items:
            lines.append(f"## [{a.get('title')}]({a.get('link')})")
            lines.append("")
            lines.append(f"- {a.get('account')} · {a.get('publish_date')} · {a.get('article_type', '')} · 标签：{'、'.join(a.get('tags') or []) or '-'}")
            if a.get("projects"):
                lines.append("- 项目：" + "、".join(a.get("projects") or []))
            if a.get("digest"):
                lines.append(f"- 摘要：{a.get('digest')}")
            lines.append("")
        return _text_response("\n".join(lines), f"open-source-articles-{stamp}.md")

    if export_type == "briefing":
        b = build_briefing(period=request.args.get("period") or "daily", date_str=request.args.get("date") or "")
        if fmt == "json":
            return _text_response(json.dumps(b, ensure_ascii=False, indent=2),
                                  f"open-source-briefing-{b.get('date')}.json", "application/json; charset=utf-8")
        return _text_response(b.get("markdown", ""), f"open-source-briefing-{b.get('date')}.md")

    if export_type == "collection":
        cid = (request.args.get("id") or "").strip()
        col = next((c for c in _load_collections() if c.get("id") == cid), None)
        if not col:
            return _err("专题不存在", 404)
        md = _collections_markdown(col, projects_map)
        if fmt == "json":
            return _text_response(json.dumps(col, ensure_ascii=False, indent=2),
                                  f"open-source-collection-{stamp}.json", "application/json; charset=utf-8")
        return _text_response(md, f"open-source-collection-{stamp}.md")

    return _err("不支持的导出类型")


@open_source_bp.route("/export/obsidian", methods=["POST"])
def api_export_obsidian():
    data = request.get_json(silent=True) or {}
    repo_ids = data.get("repo_ids")
    if repo_ids is not None and not isinstance(repo_ids, list):
        return _err("repo_ids 应为数组")
    try:
        res = export_to_obsidian(
            repo_ids=repo_ids,
            include_briefing=bool(data.get("include_briefing", True)),
            only_watched=bool(data.get("only_watched", False)),
        )
    except RuntimeError as exc:
        return _err(str(exc), 400)
    except Exception as exc:  # noqa: BLE001
        return _err(f"导出失败：{exc}", 500)
    return jsonify({"ok": True, **res})


@open_source_bp.route("/settings", methods=["GET"])
def api_settings_get():
    settings = get_os_settings()
    llm = settings.get("llm") or {}
    token = _effective_github_token(settings)
    view = dict(settings)
    view["llm"] = dict(llm)
    view["github_token"] = ""
    view["github_token_set"] = bool(settings.get("github_token"))
    view["github_token_masked"] = _mask_secret(settings.get("github_token") or "")
    view["github_token_effective"] = bool(token)
    view["github_token_source"] = "settings" if settings.get("github_token") else ("env" if token else "")
    view["llm"]["api_key"] = ""
    view["llm"]["api_key_set"] = bool(llm.get("api_key"))
    view["llm"]["api_key_masked"] = _mask_secret(llm.get("api_key") or "")
    view["llm_configured"] = all(_llm_config(settings).values())
    view["feishu_webhook_url"] = ""
    view["feishu_webhook_set"] = bool(settings.get("feishu_webhook_url"))
    view["feishu_webhook_masked"] = _mask_secret(settings.get("feishu_webhook_url") or "")
    return jsonify(view)


@open_source_bp.route("/settings", methods=["POST"])
def api_settings_save():
    data = request.get_json(silent=True) or {}
    settings = get_os_settings()
    if "enabled" in data:
        settings["enabled"] = bool(data.get("enabled"))
    for key, lo, hi in (
        ("interval_minutes", 5, 1440),
        ("fetch_count", 1, 20),
        ("max_pages", 1, 20),
        ("default_backfill_days", 0, 365),
        ("backfill_per_run", 1, 1000),
        ("enrich_per_run", 1, 100),
        ("retention_days", 1, 3650),
        ("max_articles", 100, 20000),
        ("star_history_pages", 1, 10),
        ("cache_fresh_minutes", 0, 1440),
    ):
        if key in data:
            settings[key] = max(lo, min(hi, _safe_int(data.get(key), settings.get(key, lo))))
    for key in ("github_enrich_enabled", "obsidian_auto_export", "auto_briefing", "reuse_article_cache"):
        if key in data:
            settings[key] = bool(data.get(key))
    if "obsidian_export_dir" in data:
        settings["obsidian_export_dir"] = str(data.get("obsidian_export_dir") or "").strip()[:500]
    # GitHub Token：留空不修改，显式 clear 才清空
    if data.get("clear_github_token"):
        settings["github_token"] = ""
    elif isinstance(data.get("github_token"), str) and data["github_token"].strip() and not data["github_token"].strip().startswith("****"):
        settings["github_token"] = data["github_token"].strip()
    # 飞书 Webhook
    if data.get("clear_feishu_webhook"):
        settings["feishu_webhook_url"] = ""
    elif isinstance(data.get("feishu_webhook_url"), str) and data["feishu_webhook_url"].strip() and not data["feishu_webhook_url"].strip().startswith("****"):
        url = data["feishu_webhook_url"].strip()
        if not url.startswith("https://"):
            return _err("飞书 Webhook 需为 https:// 开头的地址")
        settings["feishu_webhook_url"] = url
    # LLM
    if isinstance(data.get("llm"), dict):
        llm_in = data["llm"]
        llm = dict(settings.get("llm") or {})
        for k in ("endpoint", "model"):
            if k in llm_in:
                llm[k] = str(llm_in.get(k) or "").strip()[:300]
        if llm_in.get("clear_api_key"):
            llm["api_key"] = ""
        elif isinstance(llm_in.get("api_key"), str) and llm_in["api_key"].strip() and not llm_in["api_key"].strip().startswith("****"):
            llm["api_key"] = llm_in["api_key"].strip()
        if llm.get("endpoint") and not re.match(r"^https?://", llm["endpoint"]):
            return _err("LLM Endpoint 需为 http(s):// 开头的地址")
        settings["llm"] = llm
    if "tag_subscriptions" in data:
        subs = data.get("tag_subscriptions")
        if not isinstance(subs, list):
            return _err("tag_subscriptions 应为数组")
        settings["tag_subscriptions"] = [str(t).strip() for t in subs if str(t).strip()][:50]
    saved = save_os_settings(settings)
    return jsonify({"ok": True, "settings": {k: v for k, v in saved.items() if k not in ("github_token", "llm", "feishu_webhook_url")}})
