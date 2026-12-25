import datetime as dt
import json
import time
from pathlib import Path

import pytest
from flask import Flask

from backend import config, open_source as os_
from backend import articles as articles_mod


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    # 隔离 #articles 的数据库缓存 / 本地下载记录，避免测试读到真实 data 目录
    monkeypatch.setattr(os_, "_load_article_cache_snapshot",
                        lambda fakeid: {"articles": [], "fresh": False, "updated_at": ""})
    monkeypatch.setattr(os_, "_load_download_index", lambda: {"by_link": {}, "by_title": {}})
    os_.save_os_settings({"github_enrich_enabled": False, "interval_minutes": 60})
    yield tmp_path


@pytest.fixture
def client(env):
    app = Flask(__name__)
    app.register_blueprint(os_.open_source_bp)
    return app.test_client()


# ── 抽取与归一化 ─────────────────────────────────────────────

def test_extract_repos_marks_noise_and_roles():
    html = (
        '<div id="js_content">'
        '<p>推荐一个 Agent 框架 <a href="https://github.com/Acme/My-Agent.git">'
        'github.com/Acme/My-Agent</a>，支持 MCP 与 RAG。</p>'
        '<p>更多：https://github.com/Acme/My-Agent/tree/main/docs '
        'https://github.com/topics/llm https://github.com/features/copilot '
        'https://github.com/your-name/your-repo</p>'
        '<p>徽章 https://img.shields.io/github/stars/foo/bar 与 '
        'https://gitee.com/team/tool、https://gitlab.com/group/sub/proj、'
        'https://huggingface.co/datasets/org/data-set、'
        'https://huggingface.co/spaces/demo/space-app、'
        'https://modelscope.cn/models/org/model-x。</p></div>'
    )
    repos = os_.extract_repos_from_html(html, title="推荐一个 Agent 框架", digest="")
    ids = [r["repo_id"] for r in repos]
    assert ids[0] == "github:acme/my-agent"
    assert repos[0]["role"] == "featured"
    assert repos[0]["url"] == "https://github.com/Acme/My-Agent"
    assert repos[0]["occurrences"] >= 2
    assert "github:your-name/your-repo" not in ids
    assert all("topics" not in i and "features" not in i for i in ids)
    assert "gitee:team/tool" in ids
    assert "gitlab:group/sub" in ids
    assert "huggingface:org/data-set" in ids
    assert "huggingface:demo/space-app" in ids
    assert "modelscope:org/model-x" in ids
    hf = next(r for r in repos if r["repo_id"] == "huggingface:org/data-set")
    assert hf["kind"] == "dataset"
    assert hf["url"] == "https://huggingface.co/datasets/org/data-set"


def test_extract_repos_plain_text_without_links():
    repos = os_.extract_repos_from_html(
        "项目地址 github.com/foo/bar 。欢迎 star，也看下 https://github.com/foo/bar/issues/1",
        title="今日开源",
    )
    assert [r["repo_id"] for r in repos] == ["github:foo/bar"]
    assert repos[0]["role"] == "featured"


def test_extract_repos_context_contains_neighbors():
    text = "今天发现一个本地部署工具 https://github.com/acme/local-llm 支持一键运行，适合消费级显卡。"
    repos = os_.extract_repos_from_html(text, title="其他标题")
    assert repos[0]["role"] == "mention"
    assert "本地部署工具" in repos[0]["context"]


def test_tags_and_article_type():
    tags = os_.classify_tags(
        title="开源一个本地部署的 Agent 框架",
        digest="支持 MCP、RAG 知识库和 vLLM 推理加速",
        text="支持 Docker 一键部署，提供中文教程与示例。",
    )
    assert "Agent" in tags
    assert "RAG/知识库" in tags
    assert "端侧/本地部署" in tags
    assert len(tags) <= 6
    assert os_.classify_article_type("XX v2.1 版本更新") == "版本更新"
    assert os_.classify_article_type("盘点 10 个开源 Agent 项目") == "项目清单"
    assert os_.classify_article_type("手把手教你本地部署") == "教程实战"
    assert os_.classify_article_type("三款工具实测对比") == "评测对比"
    assert os_.classify_article_type("全新开源项目首发") == "新项目首发"
    assert os_.classify_article_type("行业观察") == "行业动态"


def test_readme_analysis():
    md = (
        "# Demo\n"
        "[![stars](https://img.shields.io/github/stars/a/b.svg)](https://github.com/a/b)\n"
        "一个中文开源工具，支持 Docker 部署。\n"
        "## 快速开始\n"
        "```bash\n"
        "$ git clone https://github.com/a/b\n"
        "pip install -r requirements.txt\n"
        "docker compose up -d\n"
        "```\n"
        "在线体验：https://demo.example.com\n"
        "内置 docs/ 与 examples/ 目录\n"
    )
    r = os_.analyze_readme(md)
    assert r["has_zh"] is True
    assert r["intro"] == "一个中文开源工具，支持 Docker 部署。"
    assert "快速开始" not in r["intro"] and "pip install" not in r["intro"]
    assert r["has_docker"] is True
    assert r["has_compose"] is True
    assert r["has_demo"] is True
    assert r["demo_url"] == "https://demo.example.com"
    assert "pip install -r requirements.txt" in r["install_cmds"]
    assert "docker compose up -d" in r["install_cmds"]
    assert r["has_docs"] and r["has_examples"]


def test_readme_intro_skips_nav_badges_and_sections():
    md = (
        '<h1 align="center">Orca</h1>\n'
        '<p align="center">\n'
        '  <a href="https://x"><img src="https://img.shields.io/badge/build-passing-green"></a>\n'
        '</p>\n'
        '<p align="center">English | 中文 | 日本語 | 한국어 | Español | Français</p>\n\n'
        "Orca lets you run a fleet of bots with one command. It is built for reliable automation.\n\n"
        "## Table of Contents\n"
        "- [Features](#features)\n"
        "- [Installation](#installation)\n\n"
        "## Features\n"
        "- Fast runner\n"
        "```bash\npip install orca\n```\n"
    )
    intro = os_.analyze_readme(md)["intro"]
    assert intro.startswith("Orca lets you run a fleet of bots")
    assert "English" not in intro and "Table of Contents" not in intro
    assert "Features" not in intro and "pip install" not in intro

    bullet_md = (
        "# Foo\n"
        "- A fast CLI for converting documents.\n"
        "- Supports batch processing and plugins.\n"
        "- Works offline with no server required.\n\n"
        "## Installation\npip install foo\n"
    )
    bintro = os_.analyze_readme(bullet_md)["intro"]
    assert "A fast CLI for converting documents." in bintro
    assert "pip install" not in bintro

    # 只有 Features 章节、没有开头介绍的 README → 返回空，交由 About 兜底
    only_features = "# Bar\n## Features\n- one feature\n- two feature\n"
    assert os_.analyze_readme(only_features)["intro"] == ""


# ── 许可与评分 ───────────────────────────────────────────────

def test_license_assessment():
    assert os_.assess_license("MIT")["commercial_risk"] == "low"
    assert os_.assess_license("MPL-2.0")["commercial_risk"] == "medium"
    agpl = os_.assess_license("AGPL-3.0")
    assert agpl["commercial_risk"] == "high"
    assert "强" in agpl["commercial_note"]
    unknown = os_.assess_license("")
    assert unknown["commercial_risk"] == "unknown"
    assert "保留所有权利" in unknown["commercial_note"]
    assert os_.assess_license("NOASSERTION")["commercial_risk"] == "unknown"


def test_score_and_card(monkeypatch):
    now = os_._now_dt()
    p = os_.new_project(
        {"repo_id": "github:acme/agent", "platform": "github", "owner": "Acme", "name": "agent",
         "url": "https://github.com/Acme/agent", "kind": "repo"},
        pub_iso=(now - os_.dt.timedelta(days=2)).isoformat(timespec="seconds"),
        account="开源星探", article_id="a1",
    )
    p["stars"] = 1200
    p["forks"] = 80
    p["pushed_at"] = (now - os_.dt.timedelta(days=3)).isoformat(timespec="seconds")
    p["license"] = os_.assess_license("MIT")
    p["meta_status"] = "ok"
    p["description"] = "An open-source agent framework"
    p["topics"] = ["agent", "llm"]
    p["homepage"] = "https://acme.ai/pricing"
    p["readme"] = {
        "excerpt": "一个 Agent 框架", "has_zh": True, "install_cmds": ["pip install acme-agent"],
        "has_docker": True, "has_compose": False, "has_demo": False, "has_docs": True,
        "has_examples": False, "has_env_example": False, "demo_url": "",
    }
    p["commercial_signals"] = {"has_pricing": True, "has_cloud": True, "has_enterprise": False, "has_sponsor": False}
    p["latest_release"] = {"tag_name": "v1.0", "published_at": (now - os_.dt.timedelta(days=10)).isoformat(timespec="seconds")}
    p["contributors_count"] = 25
    p["mention_count"] = 1
    p["source_accounts"] = ["开源星探"]
    p["tags"] = ["Agent", "大模型/LLM", "端侧/本地部署"]
    p["tag_freq"] = {t: 1 for t in p["tags"]}
    # 最近 7 天 star 增长快照
    p["star_history"] = [
        {"date": (now - os_.dt.timedelta(days=8)).strftime("%Y-%m-%d"), "stars": 1000, "forks": 60, "open_issues": 0},
        {"date": now.strftime("%Y-%m-%d"), "stars": 1200, "forks": 80, "open_issues": 0},
    ]
    score = os_.recompute_project_score(p, now)
    assert 0 <= score["total"] <= 100
    assert set(score["dims"]) == {"license", "maturity", "ease", "heat", "monetize"}
    assert score["dims"]["license"]["score"] == 20
    assert score["stage"] in ("萌芽", "升温", "爆发", "成熟", "降温")
    assert any(x["path"] == "内容选题（公众号 / 短视频）" for x in score["paths"])
    assert any(x["path"] == "私有化部署服务" for x in score["paths"])

    card = os_.build_card_markdown(p)
    assert "# Acme/agent" in card
    assert "> 一个 Agent 框架" in card
    assert "## 商业价值评估" in card
    assert "pip install acme-agent" in card
    assert "启发式" in card

    # 无 License 仓库提示风险
    p2 = dict(p)
    p2["license"] = os_.assess_license("")
    s2 = os_.recompute_project_score(p2, now)
    assert s2["dims"]["license"]["score"] == 2
    assert "保留所有权利" in s2["dims"]["license"]["reason"]


# ── 抓取调度（mock 抓取链路） ────────────────────────────────

def test_run_sync_fetches_and_dedupes(env, monkeypatch):
    now = int(time.time())
    link = "https://mp.weixin.qq.com/s/abcdefghijklmnopqrstuv"
    page_calls = []

    def fake_fetch(fakeid, begin=0, count=10, **kwargs):
        page_calls.append(begin)
        if begin > 0:
            return ([], 0, False)
        return ([
            {"title": "开源一个本地部署 Agent 框架", "link": link, "digest": "支持 MCP 与 RAG 知识库，Docker 一键部署",
             "update_time": now, "cover": "", "id": "rev-1"},
            {"title": "本周 AI 开源盘点", "link": "https://mp.weixin.qq.com/s/zzzzzzzzzzzzzzzzzzzzzz",
             "digest": "盘点 10 个开源项目", "update_time": now - 3600, "cover": "", "id": "rev-2"},
        ], 2, True)

    def fake_content(url, review_id=""):
        assert url
        if url == link:
            return (
                '<div id="js_content"><p>推荐 Agent 框架 github.com/Acme/My-Agent，支持 MCP、RAG 与 '
                'vLLM 推理加速，Docker 一键部署，附中文教程。</p>'
                '<p>也看看 https://github.com/Acme/My-Agent/tree/main/docs 以及 '
                'https://github.com/Other/Tool。</p></div>'
            )
        return '<div id="js_content"><p>本周盘点 github.com/Other/Tool，一个开源工具。</p></div>'

    monkeypatch.setattr(articles_mod, "_fetch_articles_page", fake_fetch)
    monkeypatch.setattr(articles_mod, "fetch_article_detail_content", fake_content)
    monkeypatch.setattr(os_, "_sleep", lambda s: None)

    os_._save_sources([{
        "fakeid": "FAKEID123", "nickname": "开源星探", "enabled": True, "backfill_days": 7,
        "last_sync_at": "", "last_error": "",
    }])

    res = os_.tracker.run_sync(trigger="test")
    assert res["started"] is True
    assert res["run"]["new_articles"] == 2
    assert res["run"]["new_projects"] == 2

    arts = os_._load_articles()
    assert len(arts) == 2
    a1 = next(a for a in arts if a["link"] == link)
    assert "Agent" in a1["tags"] and "RAG/知识库" in a1["tags"]
    assert "github:acme/my-agent" in a1["projects"]
    assert "github:other/tool" in a1["projects"]
    assert a1["content_missing"] is False
    projs = os_._load_projects()
    p = projs["github:acme/my-agent"]
    assert p["mention_count"] == 1
    assert p["source_accounts"] == ["开源星探"]
    assert p["summary_zh"]
    assert (p.get("score") or {}).get("total", 0) > 0
    assert p["meta_status"] == "pending"

    # 第二次抓取：全部重复，不再新增
    res2 = os_.tracker.run_sync(trigger="test")
    assert res2["run"]["new_articles"] == 0
    assert res2["run"]["new_projects"] == 0
    assert len(os_._load_articles()) == 2
    assert os_._load_projects()["github:acme/my-agent"]["mention_count"] == 1
    assert len(os_._load_runs()) == 2

    # 源状态更新
    src = os_.get_sources()[0]
    assert src["last_sync_at"]
    assert src["last_error"] == ""
    assert src["last_article_time"]


def test_run_sync_respects_backfill_window(env, monkeypatch):
    now = int(time.time())
    old = now - 30 * 86400

    def fake_fetch(fakeid, begin=0, count=10, **kwargs):
        if begin > 0:
            return ([], 0, False)
        return ([{
            "title": "很旧的文章", "link": "https://mp.weixin.qq.com/s/oldoldoldoldoldoldoldold",
            "digest": "旧内容 github.com/acme/old", "update_time": old,
        }], 1, False)

    monkeypatch.setattr(articles_mod, "_fetch_articles_page", fake_fetch)
    monkeypatch.setattr(articles_mod, "fetch_article_detail_content",
                        lambda url, review_id="": "<div id='js_content'>github.com/acme/old</div>")
    monkeypatch.setattr(os_, "_sleep", lambda s: None)
    os_._save_sources([{"fakeid": "F1", "nickname": "开源星探", "enabled": True, "backfill_days": 3}])
    res = os_.tracker.run_sync(trigger="test")
    assert res["run"]["new_articles"] == 0
    assert os_.get_sources()[0]["last_sync_at"]


def test_content_failure_degrades_gracefully(env, monkeypatch):
    now = int(time.time())

    def fake_fetch(fakeid, begin=0, count=10, **kwargs):
        if begin > 0:
            return ([], 0, False)
        return ([{
            "title": "降级测试：Agent 开源项目", "link": "https://mp.weixin.qq.com/s/degrade1234567890abcd",
            "digest": "摘要里也有 github.com/acme/degrade", "update_time": now,
        }], 1, False)

    def boom(url, review_id=""):
        raise RuntimeError("blocked")

    monkeypatch.setattr(articles_mod, "_fetch_articles_page", fake_fetch)
    monkeypatch.setattr(articles_mod, "fetch_article_detail_content", boom)
    monkeypatch.setattr(os_, "_sleep", lambda s: None)
    os_._save_sources([{"fakeid": "F2", "nickname": "开源AI项目落地", "enabled": True, "backfill_days": 7}])
    res = os_.tracker.run_sync(trigger="test")
    assert res["run"]["new_articles"] == 1
    a = os_._load_articles()[0]
    assert a["content_missing"] is True
    assert "github:acme/degrade" in a["projects"]


# ── GitHub 补全（mock API） ──────────────────────────────────

class _FakeResp:
    def __init__(self, status_code=200, json_data=None, text="", headers=None):
        self.status_code = status_code
        self._json = json_data
        self.text = text if text else json.dumps(json_data or {})
        self.headers = headers or {}

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json


def test_enrich_project_with_mock_github(monkeypatch):
    now = os_._now_dt()
    p = os_.new_project(
        {"repo_id": "github:acme/agent", "platform": "github", "owner": "Acme", "name": "agent",
         "url": "https://github.com/Acme/agent", "kind": "repo"},
        pub_iso=(now - os_.dt.timedelta(days=5)).isoformat(timespec="seconds"),
        account="开源星探", article_id="a1",
    )
    p["tags"] = ["Agent"]
    p["tag_freq"] = {"Agent": 1}

    calls = []

    def fake_gh(url, token="", accept=None, timeout=10):
        calls.append(url)
        if url.endswith("/repos/Acme/agent"):
            return {"ok": True, "status": 200, "resp": _FakeResp(json_data={
                "id": 42, "full_name": "Acme/agent", "html_url": "https://github.com/Acme/agent",
                "description": "Agent framework with MCP", "language": "Python",
                "topics": ["agent", "llm", "mcp"], "stargazers_count": 2300, "forks_count": 210,
                "open_issues_count": 30, "subscribers_count": 45, "created_at": "2024-01-01T00:00:00Z",
                "pushed_at": (now - os_.dt.timedelta(days=2)).isoformat() + "Z",
                "updated_at": now.isoformat() + "Z", "archived": False, "fork": False,
                "default_branch": "main", "homepage": "https://acme.ai/pricing",
                "license": {"spdx_id": "MIT", "name": "MIT License"},
                "owner": {"type": "Organization", "avatar_url": "https://x/a.png"},
            })}
        if url.endswith("/readme"):
            assert accept == "application/vnd.github.raw"
            return {"ok": True, "status": 200, "resp": _FakeResp(text=(
                "# Agent\n本地部署的 Agent 框架，支持 MCP 与 RAG。\n```bash\npip install acme-agent\n"
                "docker compose up -d\n```\n在线体验：https://demo.acme.ai\n"
            ))}
        if "/releases?per_page=1" in url:
            return {"ok": True, "status": 200, "resp": _FakeResp(json_data=[{
                "tag_name": "v1.2.0", "name": "v1.2.0", "html_url": "https://github.com/Acme/agent/releases/v1.2.0",
                "published_at": (now - os_.dt.timedelta(days=12)).isoformat() + "Z",
            }], headers={"Link": '<https://api.github.com/x?page=8>; rel="last"'})}
        if "/contributors?per_page=1" in url:
            return {"ok": True, "status": 200, "resp": _FakeResp(json_data=[{"login": "a"}], headers={
                "Link": '<https://api.github.com/x?page=37>; rel="last"'})}
        if url.endswith("/contents/"):
            return {"ok": True, "status": 200, "resp": _FakeResp(json_data=[
                {"name": "Dockerfile"}, {"name": "docker-compose.yml"}, {"name": "docs"},
                {"name": "examples"}, {"name": ".env.example"}, {"name": "README.md"},
            ])}
        return {"ok": False, "status": 404, "error": "not_found", "resp": _FakeResp(404), "rate_limited": False}

    monkeypatch.setattr(os_, "_gh_api", fake_gh)
    ok, status = os_.enrich_project(p, token="t")
    assert ok is True and status == "ok"
    assert p["gh_id"] == 42
    assert p["stars"] == 2300 and p["forks"] == 210
    assert p["license"]["commercial_risk"] == "low"
    assert p["readme"]["has_zh"] is True
    assert p["readme"]["intro"] == "本地部署的 Agent 框架，支持 MCP 与 RAG。"
    assert p["intro"] == "本地部署的 Agent 框架，支持 MCP 与 RAG。"
    assert p["intro_source"] == "readme"
    assert os_._project_summary(p)["intro"] == "本地部署的 Agent 框架，支持 MCP 与 RAG。"
    assert p["readme"]["has_docker"] is True and p["readme"]["has_demo"] is True
    assert p["readme"]["has_docs"] and p["readme"]["has_examples"] and p["readme"]["has_env_example"]
    assert p["releases_count"] == 8 and p["contributors_count"] == 37
    assert p["latest_release"]["tag_name"] == "v1.2.0"
    assert p["commercial_signals"]["has_pricing"] is True
    assert p["meta_status"] == "ok"
    assert p["star_history"] and p["star_history"][-1]["stars"] == 2300
    assert p["score"]["total"] >= 70
    assert p["license_baseline"]["spdx"] == "mit"
    assert any("mcp" in t.lower() for t in p["topics"])
    assert len([c for c in calls if "/repos/Acme/agent" in c]) >= 5


def test_enrich_intro_falls_back_to_about(monkeypatch):
    now = os_._now_dt()
    p = os_.new_project(
        {"repo_id": "github:acme/cli", "platform": "github", "owner": "Acme", "name": "cli",
         "url": "https://github.com/Acme/cli", "kind": "repo"},
        pub_iso=now.isoformat(timespec="seconds"), account="开源星探", article_id="a1",
    )
    p["tags"] = ["工具/CLI"]
    p["tag_freq"] = {"工具/CLI": 1}

    def fake_gh(url, token="", accept=None, timeout=10):
        if url.endswith("/repos/Acme/cli"):
            return {"ok": True, "status": 200, "resp": _FakeResp(json_data={
                "id": 7, "full_name": "Acme/cli", "html_url": "https://github.com/Acme/cli",
                "description": "A tiny CLI for demos", "language": "Go", "topics": [],
                "stargazers_count": 120, "forks_count": 5, "open_issues_count": 1,
                "subscribers_count": 2, "created_at": "2025-01-01T00:00:00Z",
                "pushed_at": now.isoformat() + "Z", "updated_at": now.isoformat() + "Z",
                "archived": False, "fork": False, "default_branch": "main",
                "homepage": "", "license": None, "owner": {"type": "User", "avatar_url": ""},
            })}
        return {"ok": False, "status": 404, "error": "not_found", "resp": _FakeResp(404), "rate_limited": False}

    monkeypatch.setattr(os_, "_gh_api", fake_gh)
    ok, status = os_.enrich_project(p, token="")
    assert ok is True and status == "ok"
    assert p["intro"] == "A tiny CLI for demos"
    assert p["intro_source"] == "about"
    assert p["readme"]["intro"] == ""
    assert os_.project_intro(p) == ("A tiny CLI for demos", "about")
    assert os_._project_summary(p)["intro_source"] == "about"

    # 旧数据兼容：无 README 时优先 About，其次文章摘要
    legacy = {"description": "Old about", "summary_zh": "文章摘要", "readme": {"excerpt": ""}}
    assert os_.project_intro(legacy) == ("Old about", "about")
    legacy2 = {"description": "", "summary_zh": "文章摘要", "readme": {}}
    assert os_.project_intro(legacy2) == ("文章摘要", "article")


def test_enrich_rate_limited(monkeypatch):
    p = os_.new_project(
        {"repo_id": "github:acme/x", "platform": "github", "owner": "Acme", "name": "x",
         "url": "https://github.com/Acme/x", "kind": "repo"},
        os_._iso_now(), "开源星探", "a1",
    )
    monkeypatch.setattr(os_, "_gh_api", lambda *a, **k: {
        "ok": False, "status": 403, "error": "rate_limited", "rate_limited": True, "resp": None,
    })
    ok, status = os_.enrich_project(p, token="")
    assert ok is False and status == "rate_limited"
    assert p["meta_status"] == "rate_limited"


# ── 简报 / 预警 / 看板接口 ───────────────────────────────────

def test_alerts_for_watched(env, monkeypatch):
    now = os_._now_dt()
    p = os_.new_project(
        {"repo_id": "github:acme/agent", "platform": "github", "owner": "Acme", "name": "agent",
         "url": "https://github.com/Acme/agent", "kind": "repo"},
        (now - os_.dt.timedelta(days=20)).isoformat(timespec="seconds"), "开源星探", "a1",
    )
    p["watched"] = True
    p["full_name_first"] = "Acme/agent"
    p["full_name"] = "Acme/agent-v2"
    p["archived"] = True
    p["latest_release"] = {"tag_name": "v2.0", "published_at": (now - os_.dt.timedelta(days=2)).isoformat() + "Z"}
    p["license"] = os_.assess_license("AGPL-3.0")
    p["license_baseline"] = {"spdx": "mit", "risk": "low"}
    p["star_history"] = [
        {"date": (now - os_.dt.timedelta(days=8)).strftime("%Y-%m-%d"), "stars": 1000},
        {"date": now.strftime("%Y-%m-%d"), "stars": 1400},
    ]
    alerts = os_.compute_alerts({"github:acme/agent": p}, now)
    types = {a["type"] for a in alerts}
    assert {"release", "star_surge", "license", "renamed", "archived"} <= types


def test_briefing_markdown(env, client, monkeypatch):
    now = os_._now_dt()
    today = now.strftime("%Y-%m-%d")
    p = os_.new_project(
        {"repo_id": "github:acme/agent", "platform": "github", "owner": "Acme", "name": "agent",
         "url": "https://github.com/Acme/agent", "kind": "repo"},
        now.isoformat(timespec="seconds"), "开源星探", "a1",
    )
    p["stars"] = 800
    p["tags"] = ["Agent", "MCP"]
    p["tag_freq"] = {"Agent": 1, "MCP": 1}
    p["score"] = os_.recompute_project_score(p, now)
    os_._save_projects({"github:acme/agent": p})
    art = {
        "id": "a1", "fakeid": "F1", "account": "开源星探", "title": "今日 Agent 开源",
        "digest": "推荐", "link": "https://mp.weixin.qq.com/s/abcdefghijklmnop",
        "publish_time": int(now.timestamp()), "publish_date": today, "projects": ["github:acme/agent"],
        "tags": ["Agent"], "article_type": "新项目首发", "read": False,
    }
    os_._save_articles([art])
    os_.save_os_settings({"tag_subscriptions": ["Agent"], "github_enrich_enabled": False})

    b = os_.build_briefing("daily", today, now)
    assert b["stats"]["articles"] == 1
    assert b["stats"]["new_projects"] == 1
    assert b["subscribed"] and b["subscribed"][0]["matched_tags"] == ["Agent"]
    md = b["markdown"]
    assert "每日机会简报" in md
    assert "Acme/agent" in md
    assert "标签订阅命中" in md

    r = client.get("/api/open-source/briefing?period=weekly")
    assert r.status_code == 200
    data = r.get_json()
    assert data["briefing"]["period"] == "weekly"
    assert "# 开源项目每周机会简报" in data["markdown"]

    r = client.get("/api/open-source/export?type=briefing&format=md")
    assert r.status_code == 200
    assert "# 开源项目" in r.get_data(as_text=True)


def test_api_flow(env, client):
    now = os_._now_dt()
    p = os_.new_project(
        {"repo_id": "github:acme/agent", "platform": "github", "owner": "Acme", "name": "agent",
         "url": "https://github.com/Acme/agent", "kind": "repo"},
        (now - os_.dt.timedelta(days=2)).isoformat(timespec="seconds"), "开源星探", "a1",
    )
    p["stars"] = 1500
    p["language"] = "Python"
    p["description"] = "Agent framework"
    p["tags"] = ["Agent", "MCP"]
    p["tag_freq"] = {"Agent": 1, "MCP": 1}
    p["score"] = os_.recompute_project_score(p, now)
    os_._save_projects({"github:acme/agent": p})
    art = {
        "id": "a1", "fakeid": "F1", "account": "开源星探", "title": "今日 Agent 开源",
        "digest": "推荐", "link": "https://mp.weixin.qq.com/s/abcdefghijklmnop",
        "publish_time": int(now.timestamp()),
        "publish_date": now.strftime("%Y-%m-%d"), "projects": ["github:acme/agent"],
        "tags": ["Agent"], "article_type": "新项目首发", "read": False, "content_missing": False,
    }
    os_._save_articles([art])

    # overview
    r = client.get("/api/open-source/overview")
    assert r.status_code == 200
    ov = r.get_json()
    assert ov["stats"]["total_projects"] == 1
    assert ov["stats"]["total_articles"] == 1

    # feed
    r = client.get(f"/api/open-source/feed?date={art['publish_date']}")
    feed = r.get_json()
    assert feed["total"] == 1
    assert feed["items"][0]["projects_info"][0]["full_name"] == "Acme/agent"

    # mark read
    r = client.post("/api/open-source/articles/read", json={"id": "a1", "read": True})
    assert r.status_code == 200 and os_._load_articles()[0]["read"] is True

    # projects list & filters
    r = client.get("/api/open-source/projects?tag=Agent&sort=score")
    lst = r.get_json()
    assert lst["total"] == 1 and lst["items"][0]["full_name"] == "Acme/agent"
    assert lst["items"][0]["intro"] == "Agent framework"
    assert lst["items"][0]["intro_source"] == "about"
    assert lst["facets"]["languages"][0]["language"] == "Python"
    r = client.get("/api/open-source/projects?q=framework")
    assert r.get_json()["total"] == 1
    r = client.get("/api/open-source/projects?q=nomatch")
    assert r.get_json()["total"] == 0

    # detail / card / compare
    r = client.get("/api/open-source/project?repo_id=github:acme/agent")
    detail = r.get_json()
    assert detail["project"]["repo_id"] == "github:acme/agent"
    assert detail["project"]["intro"] == "Agent framework"
    assert detail["project"]["brief"]["intro"] == "Agent framework"
    assert "related" in detail
    r = client.get("/api/open-source/project/card?repo_id=github:acme/agent")
    assert "# Acme/agent" in r.get_json()["markdown"]
    r = client.get("/api/open-source/project/compare?ids=github:acme/agent,unknown/x")
    assert len(r.get_json()["items"]) == 1

    # watch & pipeline
    r = client.post("/api/open-source/project/watch", json={"repo_id": "github:acme/agent"})
    assert r.get_json()["watched"] is True
    r = client.patch("/api/open-source/project/pipeline", json={
        "repo_id": "github:acme/agent", "stage": "validating", "priority": "P0",
        "next_action": "本地跑一次 Demo", "note": "适合做私有化部署选题",
    })
    assert r.status_code == 200
    assert r.get_json()["pipeline"]["stage"] == "validating"
    r = client.patch("/api/open-source/project/pipeline", json={"repo_id": "github:acme/agent", "stage": "bad"})
    assert r.status_code == 400

    # tags
    r = client.get("/api/open-source/tags")
    assert any(x["tag"] == "Agent" for x in r.get_json()["items"])

    # collections
    r = client.post("/api/open-source/collections", json={
        "name": "本地 Agent 清单", "description": "专题", "repo_ids": ["github:acme/agent", "bad/x"],
    })
    col = r.get_json()["collection"]
    assert col["repo_ids"] == ["github:acme/agent"]
    r = client.get("/api/open-source/collections")
    assert r.get_json()["items"][0]["count"] == 1
    r = client.patch("/api/open-source/collections", json={"id": col["id"], "name": "Agent 清单"})
    assert r.get_json()["collection"]["name"] == "Agent 清单"
    r = client.get(f"/api/open-source/export?type=collection&id={col['id']}")
    assert "本地 Agent 清单" not in r.get_data(as_text=True)  # 已改名
    assert "Agent 清单" in r.get_data(as_text=True)
    assert client.delete(f"/api/open-source/collections?id={col['id']}").status_code == 200

    # export projects / articles
    r = client.get("/api/open-source/export?type=projects&format=csv")
    text = r.get_data(as_text=True)
    assert r.status_code == 200 and "Acme/agent" in text and "opportunity_score" in text
    r = client.get("/api/open-source/export?type=projects&format=json")
    data = json.loads(r.get_data(as_text=True))
    assert data["items"][0]["repo_id"] == "github:acme/agent"
    r = client.get("/api/open-source/export?type=projects&format=md")
    assert "开源项目库" in r.get_data(as_text=True)
    r = client.get("/api/open-source/export?type=articles&format=csv")
    assert "今日 Agent 开源" in r.get_data(as_text=True)

    # obsidian export
    out_dir = env / "obsidian"
    os_.save_os_settings({"obsidian_export_dir": str(out_dir), "github_enrich_enabled": False})
    r = client.post("/api/open-source/export/obsidian", json={
        "repo_ids": ["github:acme/agent"], "include_briefing": True,
    })
    res = r.get_json()
    assert res["written"] == 2
    files = list(out_dir.glob("*.md"))
    assert len(files) == 2
    note = next(f for f in files if "Acme__agent" in f.name).read_text(encoding="utf-8")
    assert note.startswith("---")
    assert 'repo_id: "github:acme/agent"' in note
    assert "# Acme/agent" in note

    # settings masking & save
    r = client.get("/api/open-source/settings")
    s = r.get_json()
    assert "github_token" in s and s["github_token"] == ""
    r = client.post("/api/open-source/settings", json={
        "github_token": "ghp_1234567890abcdef", "interval_minutes": 30,
        "llm": {"endpoint": "https://api.example.com/v1", "api_key": "sk-secret-123456", "model": "demo-model"},
    })
    assert r.status_code == 200
    saved = os_.get_os_settings()
    assert saved["github_token"] == "ghp_1234567890abcdef"
    assert saved["interval_minutes"] == 30
    assert saved["llm"]["api_key"] == "sk-secret-123456"
    r = client.get("/api/open-source/settings")
    s = r.get_json()
    assert s["github_token"] == "" and s["github_token_set"] is True
    assert s["github_token_masked"].startswith("****")
    assert s["llm"]["api_key"] == "" and s["llm"]["api_key_set"] is True
    assert s["llm_configured"] is True
    # 空 token 不覆盖已有 token
    client.post("/api/open-source/settings", json={"github_token": ""})
    assert os_.get_os_settings()["github_token"] == "ghp_1234567890abcdef"
    # 显式清除
    client.post("/api/open-source/settings", json={"clear_github_token": True})
    assert os_.get_os_settings()["github_token"] == ""


def test_sources_add_api(env, client, monkeypatch):
    monkeypatch.setattr(os_, "resolve_source", lambda nickname="", fakeid="": {
        "fakeid": "FAKE_OSS_1", "nickname": nickname or "开源星探", "avatar": "",
    })
    r = client.post("/api/open-source/sources", json={"nickname": "开源星探", "backfill_days": 14})
    assert r.status_code == 200
    src = r.get_json()["source"]
    assert src["fakeid"] == "FAKE_OSS_1" and src["backfill_days"] == 14
    r = client.get("/api/open-source/sources")
    data = r.get_json()
    assert len(data["sources"]) == 1
    assert any(p["nickname"] == "开源星探" and p["added"] for p in data["presets"])
    r = client.patch("/api/open-source/sources", json={"fakeid": "FAKE_OSS_1", "enabled": False})
    assert r.get_json()["source"]["enabled"] is False
    r = client.delete("/api/open-source/sources?fakeid=FAKE_OSS_1")
    assert r.status_code == 200
    assert len(os_.get_sources()) == 0


def test_sources_add_api(env, client, monkeypatch):
    monkeypatch.setattr(os_, "resolve_source", lambda nickname="", fakeid="": {
        "fakeid": "FAKE_OSS_1", "nickname": nickname or "开源星探", "avatar": "",
    })
    r = client.post("/api/open-source/sources", json={"nickname": "开源星探", "backfill_days": 14})
    assert r.status_code == 200
    src = r.get_json()["source"]
    assert src["fakeid"] == "FAKE_OSS_1" and src["backfill_days"] == 14
    r = client.get("/api/open-source/sources")
    data = r.get_json()
    assert len(data["sources"]) == 1
    assert any(p["nickname"] == "开源星探" and p["added"] for p in data["presets"])
    r = client.patch("/api/open-source/sources", json={"fakeid": "FAKE_OSS_1", "enabled": False})
    assert r.get_json()["source"]["enabled"] is False
    r = client.delete("/api/open-source/sources?fakeid=FAKE_OSS_1")
    assert r.status_code == 200
    assert len(os_.get_sources()) == 0


def test_viewer_readonly_prefix():
    from backend import admin_auth
    assert admin_auth._viewer_allowed("/api/open-source/overview", "GET") is True
    assert admin_auth._viewer_allowed("/api/open-source/projects", "HEAD") is True
    assert admin_auth._viewer_allowed("/api/open-source/sources", "POST") is False
    assert admin_auth._viewer_allowed("/api/open-source/run", "POST") is False


# ── 时间段筛选 ──────────────────────────────────────────────

def _time_article(aid, title, when, link):
    return {
        "id": aid, "fakeid": "F_RANGE", "account": "开源星探", "title": title,
        "digest": "", "link": link, "publish_time": int(when.timestamp()),
        "publish_date": when.strftime("%Y-%m-%d"), "tags": [], "projects": [],
        "article_type": "行业动态", "read": False, "content_missing": False,
    }


def test_filter_articles_with_time_range(env, client):
    arts = [
        _time_article("t0", "昨夜文章", dt.datetime(2026, 12, 24, 23, 30), "https://mp.weixin.qq.com/s/prevnight12345678901"),
        _time_article("t1", "早间文章", dt.datetime(2026, 12, 25, 8, 30), "https://mp.weixin.qq.com/s/morning123456789012"),
        _time_article("t2", "上午文章", dt.datetime(2026, 12, 25, 10, 15), "https://mp.weixin.qq.com/s/forenoon12345678901"),
        _time_article("t3", "午后文章", dt.datetime(2026, 12, 25, 14, 0), "https://mp.weixin.qq.com/s/afternoon1234567890"),
    ]
    os_._save_articles(arts)

    # 分钟精度：结束时间补齐到该分钟最后一秒，10:15 命中
    got = os_._filter_articles({"start": "2026-12-25T09:00", "end": "2026-12-25T10:15"})
    assert [a["id"] for a in got] == ["t2"]

    # 日期精度：按整天边界
    got = os_._filter_articles({"start": "2026-12-25", "end": "2026-12-25"})
    assert {a["id"] for a in got} == {"t1", "t2", "t3"}

    # 边界包含：14:00 整点文章命中到 14:00 结束
    got = os_._filter_articles({"start": "2026-12-25T10:00", "end": "2026-12-25T14:00"})
    assert {a["id"] for a in got} == {"t2", "t3"}

    # 跨天范围
    got = os_._filter_articles({"start": "2026-12-24T20:00", "end": "2026-12-25T09:00"})
    assert {a["id"] for a in got} == {"t0", "t1"}

    # /feed 接口：范围查询 + 回显
    r = client.get("/api/open-source/feed?start=2026-12-25T09:00&end=2026-12-25T11:00")
    assert r.status_code == 200
    data = r.get_json()
    assert data["total"] == 1 and data["items"][0]["id"] == "t2"
    assert data["start"] == "2026-12-25T09:00" and data["end"] == "2026-12-25T11:00"
    assert data["items"][0]["content_source"] == ""

    # 原 date 参数仍兼容
    r = client.get("/api/open-source/feed?date=2026-12-25")
    assert r.get_json()["total"] == 3

    # 非法格式 / 起止倒置
    assert client.get("/api/open-source/feed?start=not-a-date").status_code == 400
    assert client.get("/api/open-source/feed?end=2026-13-40").status_code == 400
    r = client.get("/api/open-source/feed?start=2026-12-25T10:00&end=2026-12-25T09:00")
    assert r.status_code == 400

    # 导出遵循同一时间范围
    r = client.get("/api/open-source/export?type=articles&format=csv&start=2026-12-25T09:00&end=2026-12-25T11:00")
    text = r.get_data(as_text=True)
    assert "上午文章" in text and "早间文章" not in text


# ── 复用 #articles 已抓取的文章 ──────────────────────────────

def test_local_downloaded_content_prefers_content_txt(tmp_path):
    d = tmp_path / "art"
    d.mkdir()
    (d / "content.txt").write_text("正文优先：推荐 github.com/Acme/Local-Tool 本地部署", encoding="utf-8")
    (d / "whatever.md").write_text("markdown github.com/Acme/Other-Tool", encoding="utf-8")
    link = "https://mp.weixin.qq.com/s/abcdefghijklmnopqrstuv"
    from backend.config import normalize_wechat_url
    index = {
        "by_link": {normalize_wechat_url(link): {"path": str(d), "title": "t", "account": "开源星探"}},
        "by_title": {},
    }
    text, path = os_._find_local_downloaded_content(index, link, "t", "开源星探")
    assert path == str(d)
    assert "Local-Tool" in text and "Other-Tool" not in text
    # 未命中
    assert os_._find_local_downloaded_content(index, "https://mp.weixin.qq.com/s/zzzzzzzzzzzzzzzzzz", "t") == ("", "")


def test_sync_reuses_list_cache_and_local_download(env, monkeypatch, tmp_path):
    now = int(time.time())
    link_dl = "https://mp.weixin.qq.com/s/localdownloaded1234567890"
    link_net = "https://mp.weixin.qq.com/s/networkfetch123456789012"
    link_exist = "https://mp.weixin.qq.com/s/alreadyexisting123456789"
    from backend.config import normalize_wechat_url

    # 已追踪文章：不应重复处理
    os_._save_articles([{
        "id": "exist1", "fakeid": "FAKE_CACHE", "account": "开源星探", "title": "已存在文章",
        "link": link_exist, "publish_time": now - 1200, "publish_date": "2026-01-01",
        "projects": [], "tags": [], "article_type": "行业动态", "read": False,
    }])

    # 本地已下载产物目录（content.txt 保留 GitHub 链接）
    dl_dir = tmp_path / "articles_full" / "article_dl"
    dl_dir.mkdir(parents=True)
    (dl_dir / "content.txt").write_text(
        "本地已下载全文：推荐 github.com/Acme/Local-Tool，支持 Docker 本地部署与 MCP。",
        encoding="utf-8",
    )
    index = {"by_link": {normalize_wechat_url(link_dl): {"path": str(dl_dir), "title": "已下载文章", "account": "开源星探"}},
             "by_title": {}}
    monkeypatch.setattr(os_, "_load_download_index", lambda: index)

    cache_articles = [
        {"title": "已下载文章", "link": link_dl, "digest": "", "update_time": now, "id": "rev-dl"},
        {"title": "缓存新文章", "link": link_net, "digest": "github.com/Acme/Net-Tool 开源框架",
         "update_time": now - 600, "id": "rev-net"},
        {"title": "已存在文章", "link": link_exist, "update_time": now - 1200, "id": "rev-exist"},
    ]
    monkeypatch.setattr(os_, "_load_article_cache_snapshot", lambda fakeid: {
        "articles": cache_articles, "fresh": True, "updated_at": os_._iso_now(),
    })

    def forbid_upstream(*a, **k):
        raise AssertionError("缓存新鲜时不应请求上游列表")

    monkeypatch.setattr(articles_mod, "_fetch_articles_page", forbid_upstream)

    detail_calls = []

    def fake_content(url, review_id=""):
        detail_calls.append((url, review_id))
        return '<div id="js_content"><p>缓存新文章正文 github.com/Acme/Net-Tool 开源框架</p></div>'

    monkeypatch.setattr(articles_mod, "fetch_article_detail_content", fake_content)
    monkeypatch.setattr(os_, "_sleep", lambda s: None)
    os_._save_sources([{"fakeid": "FAKE_CACHE", "nickname": "开源星探", "enabled": True, "backfill_days": 7}])

    res = os_.tracker.run_sync(trigger="test")
    assert res["started"] is True
    run = res["run"]
    assert run["new_articles"] == 2 and run["new_projects"] == 2
    assert run["reused_list"] == 2
    assert run["reused_downloads"] == 1
    assert run["sources"][0]["list_from_cache"] is True
    assert detail_calls == [(normalize_wechat_url(link_net), "rev-net")]

    arts = {a["link"]: a for a in os_._load_articles()}
    a_dl = arts[normalize_wechat_url(link_dl)]
    assert a_dl["content_source"] == "local_download"
    assert "github:acme/local-tool" in a_dl["projects"]
    assert a_dl["content_missing"] is False
    a_net = arts[normalize_wechat_url(link_net)]
    assert a_net["content_source"] == "network"
    assert "github:acme/net-tool" in a_net["projects"]
    assert "github:acme/net-tool" in os_._load_projects()
    # 缓存中已存在的文章未被重复入库
    assert normalize_wechat_url(link_exist) in arts


def test_sync_stale_cache_still_falls_back_to_upstream(env, monkeypatch):
    now = int(time.time())
    link_cache = "https://mp.weixin.qq.com/s/cacheitem1234567890123456"
    link_up = "https://mp.weixin.qq.com/s/upstreamitem1234567890123"
    from backend.config import normalize_wechat_url

    monkeypatch.setattr(os_, "_load_article_cache_snapshot", lambda fakeid: {
        "articles": [{"title": "缓存里的新文章", "link": link_cache, "update_time": now - 3600, "id": "rev-cache"}],
        "fresh": False, "updated_at": "2026-01-01T00:00:00",
    })
    upstream_calls = []

    def fake_fetch(fakeid, begin=0, count=10, **kwargs):
        upstream_calls.append(begin)
        if begin > 0:
            return ([], 0, False)
        return ([{
            "title": "上游新文章", "link": link_up, "digest": "github.com/acme/up-tool 工具",
            "update_time": now, "id": "rev-up",
        }], 1, False)

    monkeypatch.setattr(articles_mod, "_fetch_articles_page", fake_fetch)
    monkeypatch.setattr(articles_mod, "fetch_article_detail_content", lambda url, review_id="": (
        '<div id="js_content"><p>正文 github.com/acme/up-tool 与 github.com/acme/cache-tool</p></div>'
    ))
    monkeypatch.setattr(os_, "_sleep", lambda s: None)
    os_._save_sources([{"fakeid": "FAKE_STALE", "nickname": "开源星探", "enabled": True, "backfill_days": 7}])

    res = os_.tracker.run_sync(trigger="test")
    assert res["run"]["new_articles"] == 2
    assert res["run"]["reused_list"] == 1
    assert res["run"]["sources"][0]["list_from_cache"] is False
    assert upstream_calls == [0]  # 缓存过期仍会翻上游
    assert len(os_._load_articles()) == 2


# ── 历史文章回填（#articles 缓存早于默认 7 天窗口） ──────────

def test_sync_backfills_history_beyond_legacy_per_run_limit(env, monkeypatch):
    """回溯不限时，单次可回填超过旧上限 max_pages*count(=50) 的历史缓存条目"""
    now = int(time.time())
    cache_articles = [
        {
            "title": f"历史文章 {i}",
            "link": f"https://mp.weixin.qq.com/s/history{i:024d}",
            "digest": f"github.com/Acme/Hist-{i} 工具",
            "update_time": now - i * 86400,
            "id": f"rev-h{i}",
        }
        for i in range(60)
    ]
    monkeypatch.setattr(os_, "_load_article_cache_snapshot", lambda fakeid: {
        "articles": cache_articles, "fresh": True, "updated_at": os_._iso_now(),
    })

    def forbid_upstream(*a, **k):
        raise AssertionError("缓存新鲜时不应请求上游列表")

    monkeypatch.setattr(articles_mod, "_fetch_articles_page", forbid_upstream)
    monkeypatch.setattr(
        articles_mod, "fetch_article_detail_content",
        lambda url, review_id="": f'<div id="js_content"><p>正文 github.com/Acme/Hist-{review_id[5:]} 开源项目</p></div>',
    )
    monkeypatch.setattr(os_, "_sleep", lambda s: None)
    os_._save_sources([{"fakeid": "FAKE_HIST", "nickname": "开源AI项目落地", "enabled": True, "backfill_days": 0}])

    res = os_.tracker.run_sync(trigger="test")
    run = res["run"]
    assert run["new_articles"] == 60
    assert run["reused_list"] == 60
    assert run["sources"][0]["list_from_cache"] is True
    # 保留期默认 90 天，60 天内的历史文章不会被裁剪
    assert len(os_._load_articles()) == 60
    assert "github:acme/hist-0" in os_._load_projects()
    assert "github:acme/hist-59" in os_._load_projects()


def test_sync_backfill_per_run_cap_continues_next_run(env, monkeypatch):
    """backfill_per_run 限制单次回填量，剩余历史由下次运行继续补齐"""
    now = int(time.time())
    os_.save_os_settings({
        "github_enrich_enabled": False, "interval_minutes": 60, "backfill_per_run": 5,
    })
    cache_articles = [
        {
            "title": f"历史文章 {i}",
            "link": f"https://mp.weixin.qq.com/s/capitem{i:025d}",
            "digest": "github.com/Acme/Cap-Tool 开源工具",
            "update_time": now - i * 3600,
            "id": f"rev-c{i}",
        }
        for i in range(12)
    ]
    monkeypatch.setattr(os_, "_load_article_cache_snapshot", lambda fakeid: {
        "articles": cache_articles, "fresh": True, "updated_at": os_._iso_now(),
    })
    monkeypatch.setattr(
        articles_mod, "fetch_article_detail_content",
        lambda url, review_id="": '<div id="js_content"><p>测试正文 github.com/Acme/Cap-Tool 开源项目</p></div>',
    )
    monkeypatch.setattr(os_, "_sleep", lambda s: None)
    os_._save_sources([{"fakeid": "FAKE_CAP", "nickname": "开源星探", "enabled": True, "backfill_days": 0}])

    r1 = os_.tracker.run_sync(trigger="test")
    assert r1["run"]["new_articles"] == 5
    r2 = os_.tracker.run_sync(trigger="test")
    assert r2["run"]["new_articles"] == 5
    r3 = os_.tracker.run_sync(trigger="test")
    assert r3["run"]["new_articles"] == 2
    assert len(os_._load_articles()) == 12
    assert os_._load_projects()["github:acme/cap-tool"]["mention_count"] == 12


def test_backfill_window_respects_retention_and_source_window(env, monkeypatch):
    """回溯不限仍受文章保留期约束；显式回溯天数小于窗口时按源设置排除"""
    now = int(time.time())
    os_.save_os_settings({
        "github_enrich_enabled": False, "interval_minutes": 60,
        "retention_days": 30, "backfill_per_run": 50,
    })
    old_art = {
        "title": "保留期外文章", "link": "https://mp.weixin.qq.com/s/oldretention1234567890",
        "digest": "github.com/Acme/Old-Tool 工具", "update_time": now - 45 * 86400, "id": "rev-old",
    }
    recent_art = {
        "title": "近期文章", "link": "https://mp.weixin.qq.com/s/recentwithin12345678901",
        "digest": "github.com/Acme/New-Tool 工具", "update_time": now - 5 * 86400, "id": "rev-new",
    }
    monkeypatch.setattr(os_, "_load_article_cache_snapshot", lambda fakeid: {
        "articles": [old_art, recent_art], "fresh": True, "updated_at": os_._iso_now(),
    })
    monkeypatch.setattr(
        articles_mod, "fetch_article_detail_content",
        lambda url, review_id="": f'<div id="js_content"><p>正文 github.com/Acme/Hist-{review_id} 开源项目</p></div>',
    )
    monkeypatch.setattr(os_, "_sleep", lambda s: None)
    os_._save_sources([{"fakeid": "FAKE_RET", "nickname": "开源星探", "enabled": True, "backfill_days": 0}])

    res = os_.tracker.run_sync(trigger="test")
    assert res["run"]["new_articles"] == 1
    assert [a["title"] for a in os_._load_articles()] == ["近期文章"]
    assert "github:acme/old-tool" not in os_._load_projects()
    # 再次运行不会重复抓取保留期外文章
    res2 = os_.tracker.run_sync(trigger="test")
    assert res2["run"]["new_articles"] == 0

    # 显式回溯 3 天：5 天前的文章被源窗口排除
    os_._save_articles([])
    os_._save_sources([{"fakeid": "FAKE_WIN", "nickname": "开源星探", "enabled": True, "backfill_days": 3}])
    res3 = os_.tracker.run_sync(trigger="test")
    assert res3["run"]["new_articles"] == 0
    assert os_._load_articles() == []


def test_settings_backfill_per_run_api(env, client):
    r = client.post("/api/open-source/settings", json={"backfill_per_run": 200})
    assert r.status_code == 200
    assert r.get_json()["settings"]["backfill_per_run"] == 200
    assert os_.get_os_settings()["backfill_per_run"] == 200
    # 越界收敛
    client.post("/api/open-source/settings", json={"backfill_per_run": 0})
    assert os_.get_os_settings()["backfill_per_run"] == 1
    client.post("/api/open-source/settings", json={"backfill_per_run": 99999})
    assert os_.get_os_settings()["backfill_per_run"] == 1000


# ── 代码块抽取 / 正文受限 / 检索补全 ─────────────────────────────

def test_extract_repos_from_wechat_code_block_splits_highlights():
    """微信把代码块里的链接拆进语法高亮 span，去标签时必须还原连续文本"""
    html = (
        '<div id="js_content"><p>项目地址见代码块：</p>'
        '<pre class="code-snippet__js"><code>'
        '<span leaf="">https:<span class="code-snippet__regexp">//gi</span>thub.com/'
        'zhongerxin/iPhone-<span class="code-snippet__keyword">use</span></span></code></pre>'
        '</div>'
    )
    repos = os_.extract_repos_from_html(html, title="让Codex操控iPhone", digest="")
    assert [r["repo_id"] for r in repos] == ["github:zhongerxin/iphone-use"]


def test_restricted_content_reason_detects_privacy_shell():
    shell = (
        '<html><body><div id="app"></div>'
        '<script src="https://res.wx.qq.com/private.my2jyfis123.js"></script>'
        '<script>window.appmsg = {}</script></body></html>'
    )
    assert "隐私设置" in os_._restricted_content_reason(shell, "视频 小程序 赞")
    # 正常正文页不判受限
    normal = '<div id="js_content"><p>正文内容，项目 github.com/foo/bar</p></div>'
    assert os_._restricted_content_reason(normal, "正文内容") == ""
    # 页面直接给出受限文案
    assert "根据作者隐私设置" in os_._restricted_content_reason(
        '<div id="js_content"><p>根据作者隐私设置，无法查看该内容</p></div>', ""
    )


def test_sync_marks_restricted_and_recovers_mapped_projects(env, monkeypatch):
    """受限文章：标记 content_restricted、丢弃伪正文，并按 RECOVERY_MAP 补录项目"""
    now = int(time.time())
    restricted_link = "https://mp.weixin.qq.com/s/1mfM09l2kitu6BMY8vv7yw"  # 2026-09-28 映射条目（受限 + 仓库）
    normal_link = "https://mp.weixin.qq.com/s/empty-restricted-unmapped-0001"
    cache_articles = [
        {"title": "自媒体 AI 讲解视频 skill 开源了", "link": restricted_link,
         "digest": "", "update_time": now - 3600, "id": "rev-1"},
        {"title": "普通受限文章", "link": normal_link,
         "digest": "", "update_time": now - 1800, "id": "rev-2"},
    ]
    monkeypatch.setattr(os_, "_load_article_cache_snapshot", lambda fakeid: {
        "articles": cache_articles, "fresh": True, "updated_at": os_._iso_now(),
    })

    def fake_fetch(url, review_id=""):
        if "empty-restricted" in url:
            return '<div id="js_content"><p>根据作者隐私设置，无法查看该内容</p></div>'
        return ('<html><body><div id="app"></div>'
                '<script src="https://res.wx.qq.com/private.my2jyfis.js"></script></body></html>')

    monkeypatch.setattr(articles_mod, "fetch_article_detail_content", fake_fetch)
    monkeypatch.setattr(os_, "_sleep", lambda s: None)
    os_.save_os_settings({"github_enrich_enabled": False, "interval_minutes": 60,
                          "backfill_per_run": 50, "default_backfill_days": 0})
    os_._save_sources([{"fakeid": "FAKE_R", "nickname": "开源AI项目落地", "enabled": True, "backfill_days": 0}])

    res = os_.tracker.run_sync(trigger="test")
    assert res["run"]["new_articles"] == 2
    arts = {a["link"]: a for a in os_._load_articles()}
    mapped = arts[restricted_link]
    assert mapped["content_restricted"] is True
    assert "隐私设置" in mapped["restricted_reason"]
    assert mapped["content_source"] == "restricted"
    assert "轻点两下" not in mapped.get("content_excerpt", "")
    assert mapped["projects"] == ["github:vincentwei1021/anything2explainer"]
    assert mapped["recovered"]["source"] == "web_search"
    projs = os_._load_projects()
    assert projs["github:vincentwei1021/anything2explainer"]["mention_count"] == 1

    plain_restricted = arts[normal_link]
    assert plain_restricted["content_restricted"] is True
    assert plain_restricted["projects"] == []
    assert plain_restricted.get("recovered") is None

    brief = os_._article_brief(mapped)
    assert brief["content_restricted"] is True
    assert brief["recovered"]["source"] == "web_search"
    assert os_._article_brief(plain_restricted)["recovered"] is None


def test_recover_missing_projects_marks_restricted_and_is_idempotent(env):
    """对已入库的旧文章补录：标记受限、清空伪正文、建项目；重复执行不重复追加提及"""
    filee_link = "https://mp.weixin.qq.com/s/HNSEHjINGXbudh6rIE4iMQ"
    restricted_only = "https://mp.weixin.qq.com/s/Dk_etLRjy6YN6Q1xMYIoig"
    os_._save_articles([
        {
            "id": "old1", "account": "开源AI项目落地", "title": "263 种格式转换器",
            "link": filee_link, "digest": "", "publish_time": 1700000000,
            "publish_date": "2026-11-13", "content_excerpt": "： ， ， ， 视频 小程序 赞",
            "content_source": "network", "content_restricted": False, "projects": [],
            "tags": ["开源项目"],
        },
        {
            "id": "old2", "account": "开源AI项目落地", "title": "5 个开源 Skill",
            "link": restricted_only, "digest": "", "publish_time": 1700000100,
            "publish_date": "2026-11-03", "content_excerpt": "",
            "content_source": "network", "projects": [], "tags": [],
        },
        {
            "id": "old3", "account": "开源星探", "title": "已有项目的文章",
            "link": "https://mp.weixin.qq.com/s/not-in-map-000000", "digest": "x",
            "publish_time": 1700000200, "publish_date": "2026-11-01",
            "content_excerpt": "已有正文", "projects": ["github:existing/repo"], "tags": ["开源项目"],
        },
    ])
    os_._save_projects({})

    stats = os_.recover_missing_projects()
    assert stats["articles"] == 2
    assert stats["recovered_articles"] == 1
    assert stats["new_projects"] == 1

    arts = {a["id"]: a for a in os_._load_articles()}
    a1 = arts["old1"]
    assert a1["content_restricted"] is True
    assert a1["content_source"] == "restricted"
    assert a1["content_excerpt"] == ""
    assert a1["projects"] == ["github:knifelemon/filee"]
    assert a1["recovered"]["repos"] == ["github:knifelemon/filee"]
    a2 = arts["old2"]
    assert a2["content_restricted"] is True
    assert a2["projects"] == []
    assert a2.get("recovered") is None
    assert arts["old3"]["projects"] == ["github:existing/repo"]

    projs = os_._load_projects()
    assert list(projs.keys()) == ["github:knifelemon/filee"]
    assert projs["github:knifelemon/filee"]["mention_count"] == 1

    # 幂等：再次执行不新增项目、不重复提及
    stats2 = os_.recover_missing_projects()
    assert stats2["new_projects"] == 0
    assert stats2["articles"] == 0
    assert os_._load_projects()["github:knifelemon/filee"]["mention_count"] == 1
