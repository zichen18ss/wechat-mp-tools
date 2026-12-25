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
    assert r["has_docker"] is True
    assert r["has_compose"] is True
    assert r["has_demo"] is True
    assert r["demo_url"] == "https://demo.example.com"
    assert "pip install -r requirements.txt" in r["install_cmds"]
    assert "docker compose up -d" in r["install_cmds"]
    assert r["has_docs"] and r["has_examples"]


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
    assert lst["facets"]["languages"][0]["language"] == "Python"
    r = client.get("/api/open-source/projects?q=nomatch")
    assert r.get_json()["total"] == 0

    # detail / card / compare
    r = client.get("/api/open-source/project?repo_id=github:acme/agent")
    detail = r.get_json()
    assert detail["project"]["repo_id"] == "github:acme/agent"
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
