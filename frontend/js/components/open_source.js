/**
 * 开源项目追踪页面组件
 * 每日更新 Feed / 项目库 / 机会看板 / 专题合集 / 追踪源
 */
const OpenSourcePage = {
    state: {
        tab: 'feed',
        overview: null,
        tags: [],
        articleTypes: ['新项目首发', '版本更新', '项目清单', '教程实战', '评测对比', '行业动态'],
        pipelineStages: [
            { key: 'inbox', label: '待研究' },
            { key: 'validating', label: '验证中' },
            { key: 'producing', label: '内容制作' },
            { key: 'monetized', label: '已变现' },
            { key: 'dropped', label: '放弃' },
        ],
        sources: [],
        sourcePresets: [],
        settings: null,
        runs: null,
        feedDate: '',
        feedStart: '',
        feedEnd: '',
        rangePreset: 'today',
        feed: null,
        feedFilters: { source: '', tag: '', article_type: '', q: '', unread: false },
        feedPage: 1,
        feedPageSize: 20,
        projects: [],
        projectTotal: 0,
        projectPage: 1,
        projectPageSize: 24,
        projFacets: null,
        projFilters: { q: '', tag: '', language: '', pipeline_stage: '', watched: false, sort: 'recent' },
        projectsLoading: false,
        board: null,
        collections: [],
        collectionsCache: [],
        selected: {},
        drawer: null,
        drawerRelated: [],
        drawerAlerts: [],
        modal: null,
        briefing: null,
    },
    _pollTimer: null,
    _keyHandler: null,

    // ── 基础格式化 ─────────────────────────────────────────

    esc(v) {
        return String(v === null || v === undefined ? '' : v)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    },

    fmtStars(n) {
        n = Number(n) || 0;
        if (n >= 10000) return (n / 1000).toFixed(1) + 'k';
        if (n >= 1000) return (n / 1000).toFixed(1) + 'k';
        return String(n);
    },

    fmtTime(v) {
        if (!v) return '-';
        return String(v).replace('T', ' ').slice(5, 16);
    },

    pad2(n) {
        return String(n).padStart(2, '0');
    },

    toLocalInput(d) {
        return `${d.getFullYear()}-${this.pad2(d.getMonth() + 1)}-${this.pad2(d.getDate())}T${this.pad2(d.getHours())}:${this.pad2(d.getMinutes())}`;
    },

    // 文章发布时间（本地时区 MM-DD HH:MM）
    fmtArticleTime(a) {
        const ts = Number(a && a.publish_time) || 0;
        if (ts > 0) {
            const d = new Date(ts * 1000);
            return `${this.pad2(d.getMonth() + 1)}-${this.pad2(d.getDate())} ${this.pad2(d.getHours())}:${this.pad2(d.getMinutes())}`;
        }
        return (a && a.publish_date) || '';
    },

    // 当前筛选时间段的展示文案
    rangeLabel() {
        const s = (this.state.feedStart || '').replace('T', ' ');
        const e = (this.state.feedEnd || '').replace('T', ' ');
        if (!s && !e) return '';
        if (s && e) {
            if (s.slice(0, 10) === e.slice(0, 10)) {
                return `${s.slice(0, 10)} ${s.slice(11, 16) || '00:00'} ~ ${e.slice(11, 16) || '23:59'}`;
            }
            return `${s} ~ ${e}`;
        }
        return s ? `${s} 起` : `截至 ${e}`;
    },

    riskLabel(r) {
        return { low: '低风险', medium: '中风险', high: '高风险', unknown: '未知' }[r || 'unknown'] || '未知';
    },

    scoreClass(n) {
        n = Number(n) || 0;
        if (n >= 75) return 'os-score-high';
        if (n >= 55) return 'os-score-mid';
        return 'os-score-low';
    },

    riskClass(r) {
        return { low: 'os-risk-low', medium: 'os-risk-mid', high: 'os-risk-high', unknown: 'os-risk-unknown' }[r || 'unknown'] || 'os-risk-unknown';
    },

    pipelineLabel(key) {
        const found = this.state.pipelineStages.find(s => s.key === key);
        return found ? found.label : (key || '待研究');
    },

    loadingHtml(text) {
        return `<div class="loading-screen" style="min-height: 180px;"><div class="spinner"></div><p>${this.esc(text || '加载中...')}</p></div>`;
    },

    selectedIds() {
        return Object.keys(this.state.selected || {});
    },

    // ── 页面生命周期 ───────────────────────────────────────

    render() {
        const tabs = [
            ['feed', '每日更新'],
            ['projects', '项目库'],
            ['board', '机会看板'],
            ['collections', '专题合集'],
            ['sources', '追踪源'],
        ];
        return `
            <div class="page-header os-header">
                <div>
                    <h2 class="page-title">开源项目</h2>
                    <p class="page-description">追踪公众号的开源项目日报 · 自动抽取 GitHub 地址、打标签、评估商业价值</p>
                </div>
                <div class="os-header-actions">
                    <span id="os-run-status" class="os-run-status"></span>
                    <button class="btn btn-primary" id="os-btn-run" onclick="OpenSourcePage.runAll()">立即抓取</button>
                </div>
            </div>
            <div id="os-stats" class="os-stats"></div>
            <div class="os-tabs" id="os-tabs">
                ${tabs.map(t => `<button class="os-tab${t[0] === 'feed' ? ' active' : ''}" data-tab="${t[0]}" onclick="OpenSourcePage.selectTab('${t[0]}')">${t[1]}</button>`).join('')}
            </div>
            <div id="os-view" class="os-view">${this.loadingHtml('加载开源项目…')}</div>
            <div id="os-drawer-root"></div>
            <div id="os-modal-root"></div>
        `;
    },

    async init() {
        this.state.selected = {};
        this.state.drawer = null;
        this.state.modal = null;
        this.state.briefing = null;
        try {
            const [ov, tagRes] = await Promise.all([
                API.openSource.overview(),
                API.openSource.tags().catch(() => ({ items: [] })),
            ]);
            this.state.overview = ov;
            this.state.tags = tagRes.items || [];
            if (Array.isArray(tagRes.article_types) && tagRes.article_types.length) this.state.articleTypes = tagRes.article_types;
            if (Array.isArray(tagRes.pipeline_stages) && tagRes.pipeline_stages.length) this.state.pipelineStages = tagRes.pipeline_stages;
            this.state.sources = ov.sources || [];
            this.renderHeader();
            const today = ov.today || '';
            this.state.feedDate = today;
            this.setFeedRangePreset('today', false);
            await this.loadTab('feed', false);
        } catch (err) {
            const view = document.getElementById('os-view');
            if (view) view.innerHTML = `<div class="os-empty">加载失败：${this.esc(err.message || '未知错误')}</div>`;
        }
        this.startPolling();
        this._keyHandler = (e) => {
            if (e.key !== 'Escape') return;
            if (this.state.modal) this.closeModal();
            else if (this.state.drawer) this.closeDrawer();
        };
        document.addEventListener('keydown', this._keyHandler);
    },

    async onShow() {
        if (!this.state.tab) return;
        try {
            const ov = await API.openSource.overview();
            this.state.overview = ov;
            this.state.sources = ov.sources || [];
            this.renderHeader();
        } catch (e) { /* ignore */ }
        if (this.state.tab !== 'sources') this.loadTab(this.state.tab, true);
    },

    onHide() { /* 保留状态与轮询，返回后 onShow 自动刷新 */ },

    destroy() {
        this.stopPolling();
        if (this._keyHandler) document.removeEventListener('keydown', this._keyHandler);
        this._keyHandler = null;
        this.state.drawer = null;
        this.state.modal = null;
    },

    startPolling() {
        this.stopPolling();
        const tick = async () => {
            const view = document.getElementById('os-view');
            if (!view) return;
            let delay = 15000;
            try {
                const was = !!(this.state.overview && this.state.overview.running);
                const ov = await API.openSource.overview();
                this.state.overview = ov;
                this.state.sources = ov.sources || [];
                this.renderHeader();
                if (was && !ov.running) {
                    Toast.success('抓取任务已完成，列表已刷新');
                    if (this.state.tab !== 'sources') this.loadTab(this.state.tab, true);
                    else this.loadRuns();
                } else if (ov.running && this.state.tab === 'sources') {
                    this.loadRuns();
                }
                delay = ov.running ? 3000 : 15000;
            } catch (e) { /* ignore polling errors */ }
            if (document.getElementById('os-view')) this._pollTimer = setTimeout(tick, delay);
        };
        this._pollTimer = setTimeout(tick, 8000);
    },

    stopPolling() {
        if (this._pollTimer) clearTimeout(this._pollTimer);
        this._pollTimer = null;
    },

    // ── 头部与 Tab ─────────────────────────────────────────

    renderHeader() {
        const ov = this.state.overview || {};
        const st = ov.stats || {};
        const statsEl = document.getElementById('os-stats');
        if (statsEl) {
            const cells = [
                ['今日更新', st.today_articles || 0, '篇文章'],
                ['今日新增项目', st.today_new_projects || 0, '个'],
                ['累计项目', st.total_projects || 0, '个'],
                ['追踪源', `${st.enabled_sources || 0}/${st.sources || 0}`, '启用'],
                ['未读文章', st.unread || 0, '篇'],
                ['关注动态', st.alerts || 0, '条'],
            ];
            statsEl.innerHTML = cells.map(c => `
                <div class="os-stat card">
                    <div class="os-stat-num">${c[1]}</div>
                    <div class="os-stat-label">${c[0]} <span>${c[2]}</span></div>
                </div>`).join('');
        }
        const statusEl = document.getElementById('os-run-status');
        const btn = document.getElementById('os-btn-run');
        if (statusEl) {
            if (ov.running) {
                statusEl.innerHTML = '<span class="os-dot os-dot-run"></span>正在抓取…';
            } else if (ov.run) {
                const r = ov.run;
                statusEl.innerHTML = `<span class="os-dot"></span>上次运行 ${this.esc(this.fmtTime(r.finished_at || r.started_at))} · 新增 ${r.new_articles || 0} 篇 / ${r.new_projects || 0} 项目`;
            } else {
                statusEl.textContent = '';
            }
        }
        if (btn) {
            btn.disabled = !!ov.running;
            btn.textContent = ov.running ? '抓取中…' : '立即抓取';
        }
    },

    selectTab(tab) {
        this.loadTab(tab, false);
    },

    async loadTab(tab, silent) {
        this.state.tab = tab;
        document.querySelectorAll('.os-tab').forEach(el => el.classList.toggle('active', el.getAttribute('data-tab') === tab));
        if (!silent) {
            const view = document.getElementById('os-view');
            if (view) view.innerHTML = this.loadingHtml('加载中…');
        }
        if (tab === 'feed') await this.loadFeed(false);
        else if (tab === 'projects') await this.loadProjects(false);
        else if (tab === 'board') await this.loadBoard();
        else if (tab === 'collections') await this.loadCollectionsView();
        else if (tab === 'sources') await this.loadSourcesView();
    },

    async runAll() {
        try {
            const res = await API.openSource.run();
            if (res.started) {
                Toast.info('已开始抓取追踪源，完成后会自动刷新（需要账号池处于登录状态）');
                this.refreshOverview();
            } else {
                Toast.info('已有抓取任务在运行，请稍候');
            }
        } catch (err) {
            Toast.error(err.message || '启动抓取失败');
        }
    },

    async refreshOverview() {
        try {
            const ov = await API.openSource.overview();
            this.state.overview = ov;
            this.state.sources = ov.sources || [];
            this.renderHeader();
        } catch (e) { /* ignore */ }
    },

    // ── 每日更新 Feed ──────────────────────────────────────

    tagOptionsHtml(selected, withCount) {
        const seen = {};
        const opts = ['<option value="">全部标签</option>'];
        (this.state.tags || []).forEach(t => {
            if (!t.tag || seen[t.tag]) return;
            if (withCount && !(t.projects || t.articles)) return;
            seen[t.tag] = true;
            opts.push(`<option value="${this.esc(t.tag)}"${t.tag === selected ? ' selected' : ''}>${this.esc(t.tag)}${withCount ? ' (' + (t.projects || 0) + ')' : ''}</option>`);
        });
        return opts.join('');
    },

    projectChip(p) {
        const gain = Number(p.star_gain_7d) > 0
            ? `<span class="os-chip-gain" title="近 ${p.star_span_days || 7} 日新增 Star">+${this.fmtStars(p.star_gain_7d)}</span>` : '';
        return `<button class="os-proj-chip" title="${this.esc(p.intro || p.description || p.summary_zh || '')}" onclick="OpenSourcePage.openDrawer('${p.repo_id}')">
            <span class="os-chip-name">${this.esc(p.full_name)}</span>
            <span class="os-chip-star">★ ${this.fmtStars(p.stars)}</span>${gain}
            <span class="os-chip-score ${this.scoreClass(p.score_total)}">${p.score_total}</span>
        </button>`;
    },

    articleCard(a) {
        const tags = (a.tags || []).map(t => `<span class="os-tag">${this.esc(t)}</span>`).join('');
        const projs = (a.projects_info || []).map(p => this.projectChip(p)).join('');
        const missing = a.content_missing ? '<span class="os-badge os-badge-warn">未取到正文</span>' : '';
        const restricted = a.content_restricted
            ? `<span class="os-badge os-badge-warn" title="${this.esc(a.restricted_reason || '作者隐私设置限制')}">正文受限</span>`
            : '';
        const recovered = a.recovered && a.recovered.source === 'web_search'
            ? '<span class="os-badge os-badge-info" title="正文受作者隐私限制，项目链接通过公开检索补全">检索补全项目</span>'
            : '';
        const reused = a.content_source === 'local_download' ? '<span class="os-badge os-badge-ok" title="正文复用文章下载中已保存的本地全文，未重复请求微信">复用已下载</span>' : '';
        let emptyHint = '本文未识别到 GitHub 等仓库链接';
        if (a.content_restricted) emptyHint = '正文受作者隐私设置限制无法读取；可点「原文」在微信内查看';
        else if (a.content_missing) emptyHint = '正文抓取失败（可能触发微信验证），可稍后重试';
        return `<article class="card os-article${a.read ? ' is-read' : ''}">
            <div class="os-article-top">
                <div class="os-article-meta">
                    <span class="os-account">${this.esc(a.account)}</span>
                    <span class="os-article-type">${this.esc(a.article_type || '')}</span>
                    ${missing}${restricted}${recovered}${reused}
                    <span class="os-time" title="${this.esc(a.publish_date || '')}">${this.esc(this.fmtArticleTime(a))}</span>
                </div>
                <div class="os-article-actions">
                    <button class="os-link-btn" onclick="OpenSourcePage.toggleRead('${a.id}', ${a.read ? 'false' : 'true'})">${a.read ? '标为未读' : '标为已读'}</button>
                    <a class="os-link-btn" href="${this.esc(a.link)}" target="_blank" rel="noopener">原文 ↗</a>
                </div>
            </div>
            <h3 class="os-article-title"><a href="${this.esc(a.link)}" target="_blank" rel="noopener">${this.esc(a.title)}</a></h3>
            ${a.digest ? `<p class="os-article-digest">${this.esc(a.digest)}</p>` : ''}
            ${tags ? `<div class="os-tags">${tags}</div>` : ''}
            ${projs ? `<div class="os-proj-chips">${projs}</div>` : `<div class="os-hint">${emptyHint}</div>`}
            ${a.recovered && a.recovered.note ? `<div class="os-hint">${this.esc(a.recovered.note)}</div>` : ''}
        </article>`;
    },

    renderFeedView() {
        const view = document.getElementById('os-view');
        if (!view) return;
        const ov = this.state.overview || {};
        const sources = ov.sources || [];
        const f = this.state.feedFilters;
        const feed = this.state.feed || { items: [], total: 0, has_more: false };
        const srcOpts = ['<option value="">全部来源</option>'].concat(sources.map(s => {
            const n = s.nickname || s.fakeid;
            return `<option value="${this.esc(n)}"${n === f.source ? ' selected' : ''}>${this.esc(n)}</option>`;
        })).join('');
        const typeOpts = ['<option value="">全部类型</option>'].concat(this.state.articleTypes.map(t => `<option value="${this.esc(t)}"${t === f.article_type ? ' selected' : ''}>${this.esc(t)}</option>`)).join('');

        const toolbar = `
            <div class="card os-toolbar">
                <div class="os-range-bar">
                    <div class="os-range-presets">
                        ${[['today', '今天'], ['yesterday', '昨天'], ['24h', '近24小时'], ['3d', '近3天'], ['7d', '近7天']].map(p =>
                            `<button class="os-range-btn${this.state.rangePreset === p[0] ? ' is-active' : ''}" onclick="OpenSourcePage.setFeedRangePreset('${p[0]}')">${p[1]}</button>`
                        ).join('')}
                    </div>
                    <div class="os-range-inputs">
                        <input type="datetime-local" class="form-input os-range-input" id="os-feed-start" value="${this.esc(this.state.feedStart)}" onchange="OpenSourcePage.onFeedRangeInput()">
                        <span class="os-range-sep">至</span>
                        <input type="datetime-local" class="form-input os-range-input" id="os-feed-end" value="${this.esc(this.state.feedEnd)}" onchange="OpenSourcePage.onFeedRangeInput()">
                        <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.applyFeedFilters()">查询</button>
                    </div>
                </div>
                <div class="os-toolbar-filters">
                    <select class="form-select os-filter" id="os-feed-source" onchange="OpenSourcePage.applyFeedFilters()">${srcOpts}</select>
                    <select class="form-select os-filter" id="os-feed-tag" onchange="OpenSourcePage.applyFeedFilters()">${this.tagOptionsHtml(f.tag, false)}</select>
                    <select class="form-select os-filter" id="os-feed-type" onchange="OpenSourcePage.applyFeedFilters()">${typeOpts}</select>
                    <label class="os-check"><input type="checkbox" id="os-feed-unread"${f.unread ? ' checked' : ''} onchange="OpenSourcePage.applyFeedFilters()"> 仅未读</label>
                    <input type="text" class="form-input os-search" id="os-feed-q" placeholder="搜索标题 / 公众号 / 项目" value="${this.esc(f.q)}" onkeydown="if(event.key==='Enter') OpenSourcePage.applyFeedFilters()">
                    <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.applyFeedFilters()">筛选</button>
                </div>
                <div class="os-toolbar-extra">
                    <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.openBriefing('daily')">机会简报</button>
                    <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.exportArticles('md')">导出 MD</button>
                    <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.exportArticles('csv')">导出 CSV</button>
                </div>
            </div>`;

        let body = '';
        if (!sources.length) {
            body = `<div class="card os-onboard">
                <h3>先添加追踪源</h3>
                <p>添加「开源星探」「开源AI项目落地」等公众号，系统会每天自动抓取它们的开源项目更新，并抽取 GitHub 地址、打标签、评估商业价值。</p>
                <div class="os-onboard-actions">
                    ${['开源星探', '开源AI项目落地'].map(n => `<button class="btn btn-primary" onclick="OpenSourcePage.addPresetByName('${n}')">＋ ${n}</button>`).join('')}
                    <button class="btn btn-secondary" onclick="OpenSourcePage.selectTab('sources')">前往追踪源设置</button>
                </div>
                <p class="os-hint">抓取依赖「账号池」登录状态；首次解析公众号 fakeid 需要账号池可用。</p>
            </div>`;
        } else if (!feed.items || !feed.items.length) {
            body = `<div class="os-empty">
                <div class="os-empty-title">${this.esc(this.rangeLabel())} 暂无更新</div>
                <p>可以让追踪源回填历史文章，或在上方切换到更早 / 更宽的时间段；首次使用请点击右上角「立即抓取」。</p>
                <div class="os-empty-actions">
                    <button class="btn btn-primary btn-sm" onclick="OpenSourcePage.runAll()">立即抓取</button>
                    ${(ov.dates || []).length ? `<button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.jumpToLatestDate()">查看最近有更新的日期（${this.esc(ov.dates[0])}）</button>` : ''}
                </div>
            </div>`;
        } else {
            body = `<div class="os-feed-meta">${this.esc(this.rangeLabel())} 共 ${feed.total} 篇文章</div>
                <div class="os-feed-list">${feed.items.map(a => this.articleCard(a)).join('')}</div>
                ${feed.has_more ? `<div class="os-loadmore"><button class="btn btn-secondary" onclick="OpenSourcePage.loadMoreFeed()">加载更多</button></div>` : ''}`;
        }
        view.innerHTML = toolbar + body;
    },

    async loadFeed(append) {
        if (!append) {
            this.state.feedPage = 1;
            const view = document.getElementById('os-view');
            if (view) view.innerHTML = this.loadingHtml('加载文章中…');
        }
        if (!this.state.feedStart && !this.state.feedEnd) this.setFeedRangePreset('today', false);
        const f = this.state.feedFilters;
        const params = {
            start: this.state.feedStart, end: this.state.feedEnd,
            page: this.state.feedPage, page_size: this.state.feedPageSize,
            source: f.source, tag: f.tag, article_type: f.article_type, q: f.q, unread: f.unread,
        };
        try {
            const res = await API.openSource.feed(params);
            if (append && this.state.feed) {
                this.state.feed.items = (this.state.feed.items || []).concat(res.items || []);
                this.state.feed.total = res.total;
                this.state.feed.has_more = res.has_more;
            } else {
                this.state.feed = res;
            }
            if (this.state.tab === 'feed') this.renderFeedView();
        } catch (err) {
            const view = document.getElementById('os-view');
            if (view) view.innerHTML = `<div class="os-empty">加载文章失败：${this.esc(err.message || '')}<br><button class="btn btn-secondary" onclick="OpenSourcePage.loadFeed(false)">重试</button></div>`;
        }
    },

    setFeedRangePreset(preset, apply = true) {
        const now = new Date();
        const startOfDay = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate(), 0, 0, 0, 0);
        const endOfDay = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate(), 23, 59, 0, 0);
        let start, end;
        if (preset === 'yesterday') {
            const y = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
            start = startOfDay(y);
            end = endOfDay(y);
        } else if (preset === '24h') {
            end = new Date(now.getFullYear(), now.getMonth(), now.getDate(), now.getHours(), now.getMinutes(), 0, 0);
            start = new Date(end.getTime() - 24 * 3600 * 1000);
        } else if (preset === '3d') {
            start = startOfDay(new Date(now.getFullYear(), now.getMonth(), now.getDate() - 2));
            end = endOfDay(now);
        } else if (preset === '7d') {
            start = startOfDay(new Date(now.getFullYear(), now.getMonth(), now.getDate() - 6));
            end = endOfDay(now);
        } else {
            preset = 'today';
            start = startOfDay(now);
            end = endOfDay(now);
        }
        this.state.feedStart = this.toLocalInput(start);
        this.state.feedEnd = this.toLocalInput(end);
        this.state.rangePreset = preset;
        if (apply) this.loadFeed(false);
    },

    onFeedRangeInput() {
        const sEl = document.getElementById('os-feed-start');
        const eEl = document.getElementById('os-feed-end');
        if (sEl) this.state.feedStart = sEl.value || '';
        if (eEl) this.state.feedEnd = eEl.value || '';
        this.state.rangePreset = '';
        if (!this.validateFeedRange()) return;
        this.loadFeed(false);
    },

    validateFeedRange() {
        const s = this.state.feedStart || '';
        const e = this.state.feedEnd || '';
        if (s && e && s > e) {
            Toast.warning('开始时间不能晚于结束时间');
            return false;
        }
        return true;
    },

    applyFeedFilters() {
        const getVal = (id) => { const el = document.getElementById(id); return el ? el.value : ''; };
        const unreadEl = document.getElementById('os-feed-unread');
        const startVal = getVal('os-feed-start');
        const endVal = getVal('os-feed-end');
        if (startVal !== this.state.feedStart || endVal !== this.state.feedEnd) {
            this.state.feedStart = startVal;
            this.state.feedEnd = endVal;
            this.state.rangePreset = '';
        }
        if (!this.validateFeedRange()) return;
        this.state.feedFilters = {
            source: getVal('os-feed-source'),
            tag: getVal('os-feed-tag'),
            article_type: getVal('os-feed-type'),
            q: (getVal('os-feed-q') || '').trim(),
            unread: !!(unreadEl && unreadEl.checked),
        };
        this.loadFeed(false);
    },

    jumpToLatestDate() {
        const dates = (this.state.overview && this.state.overview.dates) || [];
        if (!dates.length) return;
        const day = dates[0];
        this.state.feedStart = `${day}T00:00`;
        this.state.feedEnd = `${day}T23:59`;
        this.state.rangePreset = '';
        this.loadFeed(false);
    },

    loadMoreFeed() {
        this.state.feedPage += 1;
        this.loadFeed(true);
    },

    async toggleRead(id, read) {
        try {
            await API.openSource.markRead(id, read);
            const items = (this.state.feed && this.state.feed.items) || [];
            const item = items.find(a => a.id === id);
            if (item) item.read = read;
            if (this.state.tab === 'feed') this.renderFeedView();
            this.refreshOverview();
        } catch (err) {
            Toast.error(err.message || '操作失败');
        }
    },

    exportArticles(format) {
        const f = this.state.feedFilters;
        window.location.href = API.openSource.exportUrl('articles', format, {
            start: this.state.feedStart, end: this.state.feedEnd,
            source: f.source, tag: f.tag, article_type: f.article_type, q: f.q, unread: f.unread,
        });
    },

    // ── 项目库 ─────────────────────────────────────────────

    selectionBarHtml() {
        const ids = this.selectedIds();
        const ov = this.state.overview || {};
        return `<div class="os-selbar">
            <span class="os-selbar-info">已选 <b>${ids.length}</b> 个项目</span>
            <button class="btn btn-secondary btn-sm" ${ids.length < 2 ? 'disabled' : ''} onclick="OpenSourcePage.openCompare()">对比（2–4 个）</button>
            <button class="btn btn-primary btn-sm" ${ids.length < 1 ? 'disabled' : ''} onclick="OpenSourcePage.openCollectionModal('add', true)">加入专题</button>
            <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.syncObsidian()">${ids.length ? '导出所选到 Obsidian' : '导出关注项目到 Obsidian'}</button>
            <button class="btn btn-secondary btn-sm" ${ids.length < 1 ? 'disabled' : ''} onclick="OpenSourcePage.clearSelection()">清空选择</button>
            <span class="os-hint os-selbar-hint">${ov.config && ov.config.obsidian_configured ? 'Obsidian 目录已配置' : 'Obsidian 导出需先在追踪源设置中填写目录'}</span>
        </div>`;
    },

    updateSelBar() {
        const bar = document.getElementById('os-proj-selbar');
        if (bar) bar.innerHTML = this.selectionBarHtml();
    },

    projectCard(p) {
        const tags = (p.tags || []).slice(0, 4).map(t => `<span class="os-tag">${this.esc(t)}</span>`).join('');
        const gain = Number(p.star_gain_7d) > 0
            ? `<span class="os-trend-up" title="近 ${p.star_span_days || 7} 日 +${p.star_gain_7d}（+${p.star_pct_7d || 0}%）">+${this.fmtStars(p.star_gain_7d)} / ${p.star_span_days || 7}日</span>` : '';
        const checked = this.state.selected[p.repo_id] ? ' checked' : '';
        const stageOpts = this.state.pipelineStages.map(s => `<option value="${s.key}"${(p.pipeline_stage || 'inbox') === s.key ? ' selected' : ''}>${s.label}</option>`).join('');
        const risk = (p.license && p.license.commercial_risk) || 'unknown';
        const desc = p.intro || p.description || p.summary_zh || '暂无简介';
        const metaWarn = p.meta_status !== 'ok' ? '<span class="os-badge os-badge-muted" title="尚未补全 GitHub 元数据">元数据待补全</span>' : '';
        return `<div class="card os-proj-card${p.watched ? ' is-watched' : ''}">
            <div class="os-proj-head">
                <label class="os-check"><input type="checkbox" class="os-proj-check"${checked} onchange="OpenSourcePage.toggleSelect('${p.repo_id}', this.checked)"></label>
                <a class="os-proj-name" href="${this.esc(p.url)}" target="_blank" rel="noopener">${this.esc(p.full_name)}</a>
                <button class="os-star-btn${p.watched ? ' is-on' : ''}" title="${p.watched ? '取消关注' : '关注（Release / Star 异动预警）'}" onclick="OpenSourcePage.toggleWatch('${p.repo_id}', false)">${p.watched ? '★' : '☆'}</button>
            </div>
            <p class="os-proj-desc" title="${this.esc(desc)}">${this.esc(desc)}</p>
            <div class="os-tags">${tags}${metaWarn}</div>
            <div class="os-proj-metrics">
                <span class="os-metric">${p.language ? this.esc(p.language) : '—'}</span>
                <span class="os-metric">★ ${this.fmtStars(p.stars)}</span>
                ${gain}
                <span class="os-score-pill ${this.scoreClass(p.score_total)}" title="机会分：许可/活跃/易用/热度/变现">${p.score_total || 0}<small>机会分</small></span>
            </div>
            <div class="os-proj-foot">
                <span class="os-license ${this.riskClass(risk)}" title="${this.esc((p.license && p.license.commercial_note) || '')}">${this.esc((p.license && (p.license.spdx || p.license.name)) || '未声明')} · ${this.riskLabel(risk)}</span>
                <span class="os-mentions">${p.mention_count || 0} 次提及</span>
                <select class="form-select os-mini-select" title="推进管线阶段" onchange="OpenSourcePage.setStage('${p.repo_id}', this.value)">${stageOpts}</select>
                <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.openDrawer('${p.repo_id}')">详情</button>
                <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.copyCard('${p.repo_id}')">速览卡</button>
            </div>
        </div>`;
    },

    renderProjectsView() {
        const view = document.getElementById('os-view');
        if (!view) return;
        const f = this.state.projFilters;
        const facets = this.state.projFacets || { languages: [] };
        const langOpts = ['<option value="">全部语言</option>'].concat((facets.languages || []).map(l => `<option value="${this.esc(l.language)}"${l.language === f.language ? ' selected' : ''}>${this.esc(l.language)} (${l.count})</option>`)).join('');
        const stageOpts = ['<option value="">全部管线阶段</option>'].concat(this.state.pipelineStages.map(s => `<option value="${s.key}"${s.key === f.pipeline_stage ? ' selected' : ''}>${s.label}</option>`)).join('');
        const sortOpts = [['recent', '最近提及'], ['score', '机会分高'], ['velocity', '7日 Star 增速'], ['stars', 'Stars 最多'], ['mentions', '提及次数']]
            .map(x => `<option value="${x[0]}"${x[0] === f.sort ? ' selected' : ''}>${x[1]}</option>`).join('');
        const items = this.state.projects || [];
        const grid = items.length
            ? `<div class="os-proj-grid">${items.map(p => this.projectCard(p)).join('')}</div>`
            : `<div class="os-empty"><div class="os-empty-title">项目库暂无匹配项目</div><p>调整筛选条件，或先抓取追踪源文章并补全 GitHub 元数据。</p></div>`;
        const toolbar = `
            <div class="card os-toolbar">
                <div class="os-toolbar-filters">
                    <input type="text" class="form-input os-search" id="os-proj-q" placeholder="搜索仓库名 / 简介 / 标签" value="${this.esc(f.q)}" onkeydown="if(event.key==='Enter') OpenSourcePage.applyProjFilters()">
                    <select class="form-select os-filter" id="os-proj-tag" onchange="OpenSourcePage.applyProjFilters()">${this.tagOptionsHtml(f.tag, true)}</select>
                    <select class="form-select os-filter" id="os-proj-lang" onchange="OpenSourcePage.applyProjFilters()">${langOpts}</select>
                    <select class="form-select os-filter" id="os-proj-stage" onchange="OpenSourcePage.applyProjFilters()">${stageOpts}</select>
                    <select class="form-select os-filter" id="os-proj-sort" onchange="OpenSourcePage.applyProjFilters()">${sortOpts}</select>
                    <label class="os-check"><input type="checkbox" id="os-proj-watched"${f.watched ? ' checked' : ''} onchange="OpenSourcePage.applyProjFilters()"> 仅关注</label>
                    <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.applyProjFilters()">筛选</button>
                    <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.resetProjFilters()">重置</button>
                </div>
                <div class="os-toolbar-extra">
                    <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.exportProjects('md')">导出 MD</button>
                    <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.exportProjects('csv')">导出 CSV</button>
                    <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.exportProjects('json')">导出 JSON</button>
                </div>
            </div>`;
        view.innerHTML = toolbar +
            `<div id="os-proj-selbar">${this.selectionBarHtml()}</div>` +
            `<div class="os-proj-count">共 ${this.state.projectTotal} 个项目</div>` +
            grid +
            (this.state.projectTotal > items.length ? `<div class="os-loadmore"><button class="btn btn-secondary" onclick="OpenSourcePage.loadMoreProjects()">加载更多</button></div>` : '');
    },

    async loadProjects(append) {
        if (!append) {
            this.state.projectPage = 1;
            const view = document.getElementById('os-view');
            if (view) view.innerHTML = this.loadingHtml('加载项目库…');
        }
        const f = this.state.projFilters;
        try {
            const res = await API.openSource.projects({
                q: f.q, tag: f.tag, language: f.language, pipeline_stage: f.pipeline_stage,
                watched: f.watched, sort: f.sort, page: this.state.projectPage, page_size: this.state.projectPageSize,
            });
            if (append) {
                this.state.projects = (this.state.projects || []).concat(res.items || []);
            } else {
                this.state.projects = res.items || [];
            }
            this.state.projectTotal = res.total || 0;
            this.state.projFacets = res.facets || this.state.projFacets;
            if (this.state.tab === 'projects') this.renderProjectsView();
        } catch (err) {
            const view = document.getElementById('os-view');
            if (view) view.innerHTML = `<div class="os-empty">加载项目库失败：${this.esc(err.message || '')}<br><button class="btn btn-secondary" onclick="OpenSourcePage.loadProjects(false)">重试</button></div>`;
        }
    },

    applyProjFilters() {
        const getVal = (id) => { const el = document.getElementById(id); return el ? el.value : ''; };
        const watchedEl = document.getElementById('os-proj-watched');
        this.state.projFilters = {
            q: (getVal('os-proj-q') || '').trim(),
            tag: getVal('os-proj-tag'),
            language: getVal('os-proj-lang'),
            pipeline_stage: getVal('os-proj-stage'),
            sort: getVal('os-proj-sort') || 'recent',
            watched: !!(watchedEl && watchedEl.checked),
        };
        this.loadProjects(false);
    },

    resetProjFilters() {
        this.state.projFilters = { q: '', tag: '', language: '', pipeline_stage: '', watched: false, sort: 'recent' };
        this.loadProjects(false);
    },

    loadMoreProjects() {
        this.state.projectPage += 1;
        this.loadProjects(true);
    },

    toggleSelect(repoId, checked) {
        if (checked) this.state.selected[repoId] = true;
        else delete this.state.selected[repoId];
        this.updateSelBar();
    },

    clearSelection() {
        this.state.selected = {};
        document.querySelectorAll('.os-proj-check').forEach(cb => { cb.checked = false; });
        this.updateSelBar();
    },

    async setStage(repoId, stage) {
        try {
            await API.openSource.pipeline(repoId, { stage });
            const item = (this.state.projects || []).find(p => p.repo_id === repoId);
            if (item) { item.pipeline_stage = stage; item.pipeline = Object.assign({}, item.pipeline || {}, { stage }); }
            if (this.state.drawer && this.state.drawer.repo_id === repoId) {
                this.state.drawer.pipeline = Object.assign({}, this.state.drawer.pipeline || {}, { stage });
            }
            Toast.success('已移至「' + this.pipelineLabel(stage) + '」');
            this.refreshOverview();
        } catch (err) {
            Toast.error(err.message || '更新失败');
        }
    },

    async toggleWatch(repoId, fromDrawer) {
        let cur = null;
        if (this.state.drawer && this.state.drawer.repo_id === repoId) cur = !!this.state.drawer.watched;
        if (cur === null) {
            const item = (this.state.projects || []).find(p => p.repo_id === repoId);
            if (item) cur = !!item.watched;
        }
        if (cur === null && this.state.board) {
            Object.keys(this.state.board.board || {}).forEach(k => {
                const found = (this.state.board.board[k] || []).find(p => p.repo_id === repoId);
                if (found) cur = !!found.watched;
            });
        }
        cur = !!cur;
        try {
            const res = await API.openSource.watch(repoId, !cur);
            const watched = !!res.watched;
            this.applyLocalWatched(repoId, watched);
            Toast.success(watched ? '已关注，新 Release / Star 异动会预警' : '已取消关注');
            if (fromDrawer) {
                if (this.state.drawer && this.state.drawer.repo_id === repoId) this.renderDrawer();
            } else if (this.state.tab === 'projects') {
                if (this.state.projFilters.watched && !watched) this.loadProjects(false);
                else this.renderProjectsView();
            } else if (this.state.tab === 'board') {
                this.renderBoardView();
            }
            this.refreshOverview();
        } catch (err) {
            Toast.error(err.message || '操作失败');
        }
    },

    applyLocalWatched(repoId, watched) {
        (this.state.projects || []).forEach(p => { if (p.repo_id === repoId) p.watched = watched; });
        if (this.state.drawer && this.state.drawer.repo_id === repoId) this.state.drawer.watched = watched;
        if (this.state.board && this.state.board.board) {
            Object.keys(this.state.board.board).forEach(k => {
                (this.state.board.board[k] || []).forEach(p => { if (p.repo_id === repoId) p.watched = watched; });
            });
        }
    },

    exportProjects(format) {
        const f = this.state.projFilters;
        window.location.href = API.openSource.exportUrl('projects', format, {
            q: f.q, tag: f.tag, language: f.language, pipeline_stage: f.pipeline_stage, watched: f.watched, sort: f.sort,
        });
    },

    async syncObsidian() {
        const ids = this.selectedIds();
        try {
            const payload = ids.length
                ? { repo_ids: ids, include_briefing: true }
                : { only_watched: true, include_briefing: true };
            const res = await API.openSource.exportObsidian(payload);
            Toast.success(`已写入 ${res.written} 个 Markdown 文件到 ${res.dir}`);
        } catch (err) {
            Toast.error(err.message || '导出失败');
        }
    },

    async exportSingleObsidian(repoId) {
        try {
            const res = await API.openSource.exportObsidian({ repo_ids: [repoId], include_briefing: false });
            Toast.success(`已写入 Obsidian：${res.dir}`);
        } catch (err) {
            Toast.error(err.message || '导出失败');
        }
    },

    // ── 复制工具 ───────────────────────────────────────────

    copyText(text) {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            return navigator.clipboard.writeText(text).then(() => true).catch(() => this._fallbackCopy(text));
        }
        return Promise.resolve(this._fallbackCopy(text));
    },

    _fallbackCopy(text) {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.position = 'fixed';
        ta.style.left = '-9999px';
        document.body.appendChild(ta);
        ta.select();
        let ok = false;
        try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
        ta.remove();
        return ok;
    },

    async copyCard(repoId) {
        try {
            const res = await API.openSource.card(repoId);
            const ok = await this.copyText(res.markdown || '');
            if (ok) Toast.success('速览卡 Markdown 已复制');
            else Toast.warning('复制失败，请手动选择文本');
            return res.markdown || '';
        } catch (err) {
            Toast.error(err.message || '生成速览卡失败');
            return '';
        }
    },

    // ── 机会看板 ───────────────────────────────────────────

    async loadBoard() {
        const view = document.getElementById('os-view');
        if (view) view.innerHTML = this.loadingHtml('加载机会看板…');
        const stages = this.state.pipelineStages;
        try {
            const results = await Promise.all(stages.map(s => API.openSource.projects({
                pipeline_stage: s.key, sort: 'score', page_size: 100,
            })));
            const board = {};
            stages.forEach((s, i) => { board[s.key] = (results[i] && results[i].items) || []; });
            this.state.board = { board };
            if (this.state.tab === 'board') this.renderBoardView();
        } catch (err) {
            if (view) view.innerHTML = `<div class="os-empty">加载看板失败：${this.esc(err.message || '')}<br><button class="btn btn-secondary" onclick="OpenSourcePage.loadBoard()">重试</button></div>`;
        }
    },

    renderBoardView() {
        const view = document.getElementById('os-view');
        if (!view || !this.state.board) return;
        const stages = this.state.pipelineStages;
        const board = this.state.board.board || {};
        const cols = stages.map(s => {
            const items = board[s.key] || [];
            const cards = items.length ? items.map(p => {
                const tags = (p.tags || []).slice(0, 3).map(t => `<span class="os-tag os-tag-mini">${this.esc(t)}</span>`).join('');
                const next = p.pipeline && p.pipeline.next_action ? `<p class="os-board-next">下一步：${this.esc(p.pipeline.next_action)}</p>` : '';
                const note = p.pipeline && p.pipeline.note ? `<p class="os-board-note">${this.esc(p.pipeline.note).slice(0, 60)}</p>` : '';
                return `<div class="os-board-card" onclick="OpenSourcePage.openDrawer('${p.repo_id}')">
                    <div class="os-board-card-top">
                        <span class="os-board-name">${this.esc(p.full_name)}</span>
                        <span class="os-prio os-prio-${(p.priority || 'P2').toLowerCase()}">${this.esc(p.priority || 'P2')}</span>
                    </div>
                    <div class="os-board-metrics">
                        <span class="os-score-pill ${this.scoreClass(p.score_total)}">${p.score_total || 0}<small>分</small></span>
                        <span class="os-metric">★ ${this.fmtStars(p.stars)}</span>
                        <span class="os-metric">${p.mention_count || 0} 次提及</span>
                        ${p.watched ? '<span class="os-star-on">★</span>' : ''}
                    </div>
                    ${next}${note}
                    <div class="os-tags">${tags}</div>
                </div>`;
            }).join('') : '<div class="os-board-empty">暂无项目</div>';
            return `<div class="os-board-col">
                <div class="os-board-head"><span>${s.label}</span><span class="os-count">${items.length}</span></div>
                <div class="os-board-cards">${cards}</div>
            </div>`;
        }).join('');
        view.innerHTML = `<div class="os-hint os-board-hint">点击卡片查看详情并推进管线（待研究 → 验证中 → 内容制作 → 已变现 / 放弃）</div><div class="os-board">${cols}</div>`;
    },

    // ── 专题合集 ───────────────────────────────────────────

    async loadCollectionsView() {
        try {
            const res = await API.openSource.collections();
            this.state.collections = res.items || [];
            this.state.collectionsCache = res.items || [];
            if (this.state.tab === 'collections') this.renderCollectionsView();
        } catch (err) {
            const view = document.getElementById('os-view');
            if (view) view.innerHTML = `<div class="os-empty">加载专题失败：${this.esc(err.message || '')}<br><button class="btn btn-secondary" onclick="OpenSourcePage.loadCollectionsView()">重试</button></div>`;
        }
    },

    renderCollectionsView() {
        const view = document.getElementById('os-view');
        if (!view) return;
        const cols = this.state.collections || [];
        const cards = cols.length ? cols.map(c => {
            const items = (c.projects || []).map(p => `<div class="os-col-item">
                <a href="${this.esc(p.url)}" target="_blank" rel="noopener" class="os-col-item-name">${this.esc(p.full_name)}</a>
                <span class="os-chip-star">★ ${this.fmtStars(p.stars)}</span>
                <span class="os-score-pill ${this.scoreClass(p.score_total)}">${p.score_total || 0}<small>分</small></span>
                <span class="os-tag os-tag-mini">${this.esc((p.tags || [])[0] || '未分类')}</span>
                <button class="os-link-btn" onclick="OpenSourcePage.removeFromCollection('${c.id}', '${p.repo_id}')">移除</button>
            </div>`).join('');
            const more = c.count > (c.projects || []).length ? `<div class="os-hint">仅展示前 ${(c.projects || []).length} / ${c.count} 个项目</div>` : '';
            return `<div class="card os-col-card">
                <div class="os-col-head">
                    <div>
                        <h3 class="os-col-name">${this.esc(c.name)}</h3>
                        ${c.description ? `<p class="os-col-desc">${this.esc(c.description)}</p>` : ''}
                    </div>
                    <div class="os-col-meta">${c.count || 0} 个项目 · 更新 ${this.esc(this.fmtTime(c.updated_at))}</div>
                </div>
                <div class="os-col-items">${items || '<div class="os-hint">专题还是空的：到「项目库」勾选项目后点「加入专题」。</div>'}</div>
                ${more}
                <div class="os-col-foot">
                    <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.copyCollectionMd('${c.id}')">复制 Markdown</button>
                    <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.downloadCollectionMd('${c.id}')">导出 MD</button>
                    <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.deleteCollection('${c.id}')">删除</button>
                </div>
            </div>`;
        }).join('') : `<div class="os-empty"><div class="os-empty-title">还没有专题合集</div><p>把同主题项目打包成「本地部署 Agent 清单」这类合集，快速产出清单文或付费专栏素材。</p></div>`;
        view.innerHTML = `
            <div class="os-col-top">
                <div>
                    <h3>专题合集</h3>
                    <p class="os-hint">按主题打包项目，支持复制 Markdown、导出专题与同步到 Obsidian。</p>
                </div>
                <button class="btn btn-primary" onclick="OpenSourcePage.openCollectionModal('new', false)">新建空专题</button>
            </div>
            <div class="os-col-list">${cards}</div>`;
    },

    async copyCollectionMd(id) {
        try {
            const resp = await fetch(API.openSource.exportUrl('collection', 'md', { id }));
            const text = await resp.text();
            const ok = await this.copyText(text);
            if (ok) Toast.success('专题 Markdown 已复制');
            else Toast.warning('复制失败');
        } catch (err) {
            Toast.error(err.message || '复制失败');
        }
    },

    downloadCollectionMd(id) {
        window.location.href = API.openSource.exportUrl('collection', 'md', { id });
    },

    deleteCollection(id) {
        const col = (this.state.collections || []).find(c => c.id === id);
        const name = col ? col.name : id;
        Modal.confirm('删除专题', `确定删除专题「${this.esc(name)}」吗？不会删除项目本身。`, async () => {
            try {
                await API.openSource.deleteCollection(id);
                Toast.success('专题已删除');
                this.loadCollectionsView();
            } catch (err) {
                Toast.error(err.message || '删除失败');
            }
        });
    },

    async removeFromCollection(colId, repoId) {
        try {
            await API.openSource.updateCollection({ id: colId, remove_repo: repoId });
            Toast.success('已从专题移除');
            this.loadCollectionsView();
        } catch (err) {
            Toast.error(err.message || '移除失败');
        }
    },

    // ── 追踪源 & 设置 ──────────────────────────────────────

    async loadSourcesView() {
        try {
            const [srcRes, settings, runsRes] = await Promise.all([
                API.openSource.sources(),
                API.openSource.settings(),
                API.openSource.runs().catch(() => null),
            ]);
            this.state.sourcePresets = srcRes.presets || [];
            this.state.sources = srcRes.sources || [];
            this.state.settings = settings;
            this.state.runs = runsRes;
            if (this.state.tab === 'sources') this.renderSourcesView();
        } catch (err) {
            const view = document.getElementById('os-view');
            if (view) view.innerHTML = `<div class="os-empty">加载追踪源失败：${this.esc(err.message || '')}<br><button class="btn btn-secondary" onclick="OpenSourcePage.loadSourcesView()">重试</button></div>`;
        }
    },

    renderSourcesView() {
        const view = document.getElementById('os-view');
        if (!view) return;
        const sources = this.state.sources || [];
        const presets = this.state.sourcePresets || [];
        const s = this.state.settings || {};
        const llm = s.llm || {};
        const runsRes = this.state.runs || { items: [] };
        const ov = this.state.overview || {};

        const presetBtns = presets.filter(p => !p.added).map(p => `<button class="btn btn-secondary btn-sm" title="${this.esc(p.description || '')}" onclick="OpenSourcePage.addPresetByName('${this.esc(p.nickname)}')">＋ ${this.esc(p.nickname)}</button>`).join('');

        const sourceRows = sources.length ? sources.map((src, idx) => {
            const name = src.nickname || src.fakeid;
            return `<div class="os-source-row">
                <div class="os-source-main">
                    <label class="os-switch" title="启用 / 停用">
                        <input type="checkbox"${src.enabled ? ' checked' : ''} onchange="OpenSourcePage.toggleSource(${idx}, this.checked)">
                        <span></span>
                    </label>
                    ${src.avatar ? `<img class="os-source-avatar" src="${this.esc(src.avatar)}" alt="" onerror="this.style.display='none'">` : `<div class="os-source-avatar os-source-avatar-txt">${this.esc(name.slice(0, 1))}</div>`}
                    <div class="os-source-info">
                        <div class="os-source-name">${this.esc(name)} ${src.enabled ? '' : '<span class="os-badge os-badge-muted">已停用</span>'}</div>
                        <div class="os-source-sub">fakeid：${this.esc(src.fakeid)} · 上次同步：${this.esc(this.fmtTime(src.last_sync_at))} · 最新文章：${this.esc(this.fmtTime(src.last_article_time))}</div>
                        ${src.last_error ? `<div class="os-source-error">上次错误：${this.esc(src.last_error)}</div>` : ''}
                    </div>
                </div>
                <div class="os-source-actions">
                    <label class="os-backfill" title="回溯天数：0 表示不限（仍受文章保留天数限制）">回溯 <input type="number" min="0" max="365" class="form-input os-num-input" id="os-src-days-${idx}" value="${src.backfill_days === undefined ? 7 : src.backfill_days}" title="0 表示不限"> 天
                        <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.saveBackfill(${idx})">保存</button>
                    </label>
                    <button class="btn btn-secondary btn-sm" title="把回溯设为不限并立即抓取 #articles 中已缓存的历史文章" onclick="OpenSourcePage.backfillSourceHistory(${idx})">回填历史</button>
                    <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.runSource('${this.esc(src.fakeid)}')">抓取</button>
                    <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.deleteSource(${idx})">删除</button>
                </div>
            </div>`;
        }).join('') : '<div class="os-hint os-pad">还没有追踪源，点击上方「添加」或一键添加预置公众号。</div>';

        const runs = (runsRes.items || []).slice(0, 12);
        const runRows = runs.length ? runs.map(r => {
            const cls = r.status === 'ok' ? 'os-badge-ok' : (r.status === 'partial' || r.status === 'interrupted' ? 'os-badge-warn' : (r.status === 'running' ? 'os-badge-info' : 'os-badge-err'));
            const statusLabel = { ok: '成功', partial: '部分失败', failed: '失败', running: '运行中', interrupted: '已中断' }[r.status] || r.status || '-';
            const srcInfo = (r.sources || []).map(x => {
                const flags = (x.list_from_cache ? '·复用列表缓存' : '') + (x.reused_downloads ? `·复用已下载${x.reused_downloads}篇` : '');
                return `${x.nickname || x.fakeid}：+${x.new_articles || 0} 篇${flags}${x.error ? '（' + this.esc(x.error) + '）' : ''}`;
            }).join('；');
            const reuseInfo = (r.reused_list || r.reused_downloads)
                ? ` · 复用列表缓存 ${r.reused_list || 0} 篇 / 复用已下载全文 ${r.reused_downloads || 0} 篇` : '';
            const errs = (r.errors || []).slice(0, 2).map(e => `<div class="os-run-err">${this.esc(e)}</div>`).join('');
            return `<div class="os-run-row">
                <div class="os-run-head"><span class="os-badge ${cls}">${statusLabel}</span><span class="os-run-time">${this.esc(this.fmtTime(r.started_at))}</span><span class="os-hint">${this.esc(r.trigger || '')}</span></div>
                <div class="os-run-stats">新增 ${r.new_articles || 0} 篇 / ${r.new_projects || 0} 项目 · 补全元数据 ${r.enriched || 0}${r.enrich_failed ? ' · 失败 ' + r.enrich_failed : ''}${reuseInfo}</div>
                ${srcInfo ? `<div class="os-run-src">${this.esc(srcInfo)}</div>` : ''}${errs}
            </div>`;
        }).join('') : '<div class="os-hint os-pad">暂无抓取记录。</div>';

        const setting = (label, inputHtml, hint) => `<div class="os-field"><label class="os-field-label">${label}</label>${inputHtml}${hint ? `<div class="os-field-hint">${hint}</div>` : ''}</div>`;
        const tokenHint = s.github_token_set
            ? `已保存：${this.esc(s.github_token_masked || '****')}（留空保持不变）`
            : (s.github_token_source === 'env' ? '当前使用环境变量 GITHUB_TOKEN / GH_TOKEN' : '未配置：匿名限速 60 次/小时，仅补全少量新项目');
        const llmHint = s.llm_configured ? '已配置：项目详情可生成 AI 解读与变现建议' : '未配置时全部使用规则版速览卡与建议（接口已预留）';
        const feishuHint = s.feishu_webhook_set ? `已保存：${this.esc(s.feishu_webhook_masked || '****')}` : '飞书群自定义机器人 Webhook，用于推送机会简报';

        const settingsHtml = `
            <div class="card os-settings">
                <div class="os-section-head"><h3>抓取与补全设置</h3></div>
                <div class="os-form-grid">
                    ${setting('自动抓取', `<label class="os-check"><input type="checkbox" id="os-set-enabled"${s.enabled ? ' checked' : ''}> 启用后台定时抓取</label>`)}
                    ${setting('抓取间隔（分钟）', `<input class="form-input" type="number" min="5" max="1440" id="os-set-interval" value="${Number(s.interval_minutes) || 60}">`)}
                    ${setting('每次抓取条数', `<input class="form-input" type="number" min="1" max="20" id="os-set-count" value="${Number(s.fetch_count) || 10}">`)}
                    ${setting('最大翻页数', `<input class="form-input" type="number" min="1" max="20" id="os-set-pages" value="${Number(s.max_pages) || 5}">`)}
                    ${setting('默认回溯天数', `<input class="form-input" type="number" min="0" max="365" id="os-set-backfill" value="${s.default_backfill_days === undefined ? 7 : s.default_backfill_days}">`, '新追踪源默认回溯天数，0 表示不限（仍受文章保留天数限制）')}
                    ${setting('单次回填上限（篇）', `<input class="form-input" type="number" min="1" max="1000" id="os-set-backfill-max" value="${Number(s.backfill_per_run) || 120}">`, '一次抓取最多从 #articles 列表缓存入库的文章数，历史多时分多次补齐')}
                    ${setting('单次补全元数据上限', `<input class="form-input" type="number" min="1" max="100" id="os-set-enrich" value="${Number(s.enrich_per_run) || 12}">`)}
                    ${setting('文章保留天数', `<input class="form-input" type="number" min="1" max="3650" id="os-set-retention" value="${Number(s.retention_days) || 90}">`)}
                    ${setting('复用文章下载缓存', `<label class="os-check"><input type="checkbox" id="os-set-reuse-cache"${s.reuse_article_cache === undefined || s.reuse_article_cache ? ' checked' : ''}> 优先复用「文章下载」已抓取的列表与已下载全文</label>`, '已下载过全文的文章不再请求微信；列表缓存新鲜时跳过上游翻页')}
                    ${setting('列表缓存有效期（分钟）', `<input class="form-input" type="number" min="0" max="1440" id="os-set-cache-fresh" value="${s.cache_fresh_minutes === undefined ? 30 : s.cache_fresh_minutes}">`, '0 表示仍复用缓存条目但总会检查上游；「文章下载」刷新列表后的有效期内直接跳过上游翻页')}
                    ${setting('GitHub 元数据补全', `<label class="os-check"><input type="checkbox" id="os-set-ghenrich"${s.github_enrich_enabled ? ' checked' : ''}> 补全 Stars / README / License / Release</label>`)}
                    ${setting('GitHub Token（可选）', `<input class="form-input" type="password" id="os-set-ghtoken" placeholder="${s.github_token_set ? '已保存，留空保持不变' : 'ghp_...（强烈建议配置，5000 次/小时）'}" autocomplete="off"><label class="os-check os-check-sm"><input type="checkbox" id="os-set-ghtoken-clear"> 清除已保存 Token</label>`, this.esc(tokenHint))}
                    ${setting('Star 历史采样页数', `<input class="form-input" type="number" min="1" max="10" id="os-set-star-pages" value="${Number(s.star_history_pages) || 3}">`, '每个仓库最多采样 N 页 stargazers（每页 100 人），近似还原历史曲线')}
                </div>
                <div class="os-section-head os-section-head-gap"><h3>AI 解读（可选，OpenAI 兼容接口）</h3></div>
                <div class="os-form-grid">
                    ${setting('Endpoint', `<input class="form-input" id="os-set-llm-endpoint" placeholder="https://api.openai.com/v1" value="${this.esc(llm.endpoint || '')}">`)}
                    ${setting('模型名', `<input class="form-input" id="os-set-llm-model" placeholder="gpt-4o-mini / deepseek-chat" value="${this.esc(llm.model || '')}">`, this.esc(llmHint))}
                    ${setting('API Key', `<input class="form-input" type="password" id="os-set-llm-key" placeholder="${llm.api_key_set ? '已保存，留空保持不变' : 'sk-...'}" autocomplete="off"><label class="os-check os-check-sm"><input type="checkbox" id="os-set-llm-key-clear"> 清除已保存 Key</label>`, llm.api_key_set ? `已保存：${this.esc(llm.api_key_masked || '****')}` : '')}
                </div>
                <div class="os-section-head os-section-head-gap"><h3>同步与推送</h3></div>
                <div class="os-form-grid">
                    ${setting('Obsidian 导出目录', `<input class="form-input" id="os-set-obsidian" placeholder="D:/obsidian-doc/开源项目" value="${this.esc(s.obsidian_export_dir || '')}"><label class="os-check os-check-sm"><input type="checkbox" id="os-set-obsidian-auto"${s.obsidian_auto_export ? ' checked' : ''}> 每次抓取后自动导出关注项目与简报</label>`)}
                    ${setting('飞书机器人 Webhook', `<input class="form-input" type="password" id="os-set-feishu" placeholder="${s.feishu_webhook_set ? '已保存，留空保持不变' : 'https://open.feishu.cn/open-apis/bot/v2/hook/...'}" autocomplete="off"><label class="os-check os-check-sm"><input type="checkbox" id="os-set-feishu-clear"> 清除已保存 Webhook</label>`, this.esc(feishuHint))}
                    ${setting('标签订阅（命中提醒）', `<input class="form-input" id="os-set-tagsubs" placeholder="Agent, MCP, 端侧/本地部署" value="${this.esc((s.tag_subscriptions || []).join(', '))}">`, '用逗号分隔；新项目命中这些标签时在简报里高亮')}
                </div>
                <div class="os-settings-foot">
                    <button class="btn btn-primary" onclick="OpenSourcePage.saveSettingsForm()">保存设置</button>
                </div>
            </div>`;

        view.innerHTML = `
            <div class="card os-add-source">
                <div class="os-add-source-row">
                    <input class="form-input" id="os-src-input" placeholder="输入公众号昵称 / 文章链接；或粘贴 biz:FAKEID" onkeydown="if(event.key==='Enter') OpenSourcePage.addSourceFromInput()">
                    <button class="btn btn-primary" id="os-btn-add-source" onclick="OpenSourcePage.addSourceFromInput()">添加追踪源</button>
                    ${presetBtns}
                </div>
                <div class="os-hint">通过「账号池」的微信读书检索按昵称解析 fakeid；需要账号池处于登录状态。也可以输入公众号文章链接自动解析。</div>
            </div>
            <div class="card os-sources-card">
                <div class="os-section-head"><h3>追踪源（${sources.length}）</h3><span class="os-hint">停用后保留历史文章与项目</span></div>
                <div class="os-source-list">${sourceRows}</div>
            </div>
            ${settingsHtml}
            <div class="card os-runs-card">
                <div class="os-section-head"><h3>抓取日志</h3><button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.loadRuns()">刷新</button></div>
                <div class="os-run-list">${runRows}</div>
            </div>`;
    },

    async loadRuns() {
        try {
            const res = await API.openSource.runs();
            this.state.runs = res;
            if (this.state.tab === 'sources' && this.state.settings) this.renderSourcesView();
        } catch (e) { /* ignore */ }
    },

    async addPresetByName(name) {
        try {
            await API.openSource.addSource({ nickname: name });
            Toast.success(`已添加「${name}」，可随时手动抓取`);
            await this.refreshSourcesState();
        } catch (err) {
            Toast.error(err.message || '添加失败');
        }
    },

    async addSourceFromInput() {
        const input = document.getElementById('os-src-input');
        const btn = document.getElementById('os-btn-add-source');
        const raw = (input ? input.value : '').trim();
        if (!raw) { Toast.warning('请输入公众号昵称、文章链接或 fakeid'); return; }
        const payload = raw.toLowerCase().startsWith('biz:') ? { fakeid: raw.slice(4).trim() } : { nickname: raw };
        if (btn) { btn.disabled = true; btn.textContent = '解析中…'; }
        try {
            const res = await API.openSource.addSource(payload);
            Toast.success(`已添加「${(res.source && res.source.nickname) || raw}」`);
            await this.refreshSourcesState();
        } catch (err) {
            Toast.error(err.message || '添加失败');
        } finally {
            const b = document.getElementById('os-btn-add-source');
            if (b) { b.disabled = false; b.textContent = '添加追踪源'; }
        }
    },

    async refreshSourcesState() {
        await this.refreshOverview();
        if (this.state.tab === 'sources') await this.loadSourcesView();
        else await this.loadSourcesView().catch(() => {});
    },

    async toggleSource(idx, enabled) {
        const src = (this.state.sources || [])[idx];
        if (!src) return;
        try {
            await API.openSource.updateSource({ fakeid: src.fakeid, enabled });
            src.enabled = enabled;
            Toast.success(enabled ? `已启用「${src.nickname}」` : `已停用「${src.nickname}」`);
            this.refreshOverview();
            if (this.state.tab === 'sources') this.renderSourcesView();
        } catch (err) {
            Toast.error(err.message || '操作失败');
            if (this.state.tab === 'sources') this.renderSourcesView();
        }
    },

    async saveBackfill(idx) {
        const src = (this.state.sources || [])[idx];
        if (!src) return;
        const input = document.getElementById('os-src-days-' + idx);
        const days = Math.max(0, Math.min(365, parseInt(input ? input.value : '7', 10) || 0));
        try {
            await API.openSource.updateSource({ fakeid: src.fakeid, backfill_days: days });
            src.backfill_days = days;
            Toast.success('回溯天数已保存');
        } catch (err) {
            Toast.error(err.message || '保存失败');
        }
    },

    async backfillSourceHistory(idx) {
        const src = (this.state.sources || [])[idx];
        if (!src) return;
        try {
            await API.openSource.updateSource({ fakeid: src.fakeid, backfill_days: 0 });
            src.backfill_days = 0;
            const input = document.getElementById('os-src-days-' + idx);
            if (input) input.value = 0;
            Toast.info(`已开始回填「${src.nickname || src.fakeid}」历史文章（回溯不限，受文章保留天数限制）`);
            await this.runSource(src.fakeid);
        } catch (err) {
            Toast.error(err.message || '回填失败');
        }
    },

    async runSource(fakeid) {
        try {
            const res = await API.openSource.run(fakeid);
            if (res.started) {
                Toast.info('已开始抓取该追踪源');
                this.refreshOverview();
            } else {
                Toast.info('已有抓取任务在运行，请稍候');
            }
        } catch (err) {
            Toast.error(err.message || '启动失败');
        }
    },

    deleteSource(idx) {
        const src = (this.state.sources || [])[idx];
        if (!src) return;
        const name = src.nickname || src.fakeid;
        Modal.confirm('删除追踪源', `确定不再追踪「${this.esc(name)}」吗？已抓取的文章与项目会保留。`, async () => {
            try {
                await API.openSource.deleteSource(src.fakeid);
                Toast.success('追踪源已删除');
                await this.refreshSourcesState();
            } catch (err) {
                Toast.error(err.message || '删除失败');
            }
        });
    },

    async saveSettingsForm() {
        const val = (id) => { const el = document.getElementById(id); return el ? el.value : ''; };
        const checked = (id) => { const el = document.getElementById(id); return !!(el && el.checked); };
        const num = (id, fallback) => { const n = parseInt(val(id), 10); return isNaN(n) ? fallback : n; };
        const payload = {
            enabled: checked('os-set-enabled'),
            interval_minutes: num('os-set-interval', 60),
            fetch_count: num('os-set-count', 10),
            max_pages: num('os-set-pages', 5),
            default_backfill_days: num('os-set-backfill', 7),
            backfill_per_run: num('os-set-backfill-max', 120),
            enrich_per_run: num('os-set-enrich', 12),
            retention_days: num('os-set-retention', 90),
            reuse_article_cache: checked('os-set-reuse-cache'),
            cache_fresh_minutes: num('os-set-cache-fresh', 30),
            github_enrich_enabled: checked('os-set-ghenrich'),
            star_history_pages: num('os-set-star-pages', 3),
            obsidian_export_dir: val('os-set-obsidian').trim(),
            obsidian_auto_export: checked('os-set-obsidian-auto'),
            tag_subscriptions: val('os-set-tagsubs').split(/[,，\n]/).map(x => x.trim()).filter(Boolean),
            llm: { endpoint: val('os-set-llm-endpoint').trim(), model: val('os-set-llm-model').trim() },
        };
        const ghToken = val('os-set-ghtoken').trim();
        if (checked('os-set-ghtoken-clear')) payload.clear_github_token = true;
        else if (ghToken) payload.github_token = ghToken;
        const llmKey = val('os-set-llm-key').trim();
        if (checked('os-set-llm-key-clear')) payload.llm.clear_api_key = true;
        else if (llmKey) payload.llm.api_key = llmKey;
        const webhook = val('os-set-feishu').trim();
        if (checked('os-set-feishu-clear')) payload.clear_feishu_webhook = true;
        else if (webhook) payload.feishu_webhook_url = webhook;
        try {
            await API.openSource.saveSettings(payload);
            Toast.success('设置已保存');
            await this.refreshOverview();
            await this.loadSourcesView();
        } catch (err) {
            Toast.error(err.message || '保存失败');
        }
    },

    // ── 项目详情抽屉 ───────────────────────────────────────

    async openDrawer(repoId) {
        try {
            const res = await API.openSource.project(repoId);
            this.state.drawer = res.project;
            this.state.drawerRelated = res.related || [];
            this.state.drawerAlerts = (res.project && res.project.alerts) || [];
            this.renderDrawer();
            document.body.classList.add('os-no-scroll');
        } catch (err) {
            Toast.error(err.message || '加载项目详情失败');
        }
    },

    async refreshDrawerProject(repoId) {
        try {
            const res = await API.openSource.project(repoId);
            if (this.state.drawer && this.state.drawer.repo_id === repoId) {
                this.state.drawer = res.project;
                this.state.drawerRelated = res.related || [];
                this.state.drawerAlerts = (res.project && res.project.alerts) || [];
                this.renderDrawer();
            }
        } catch (e) { /* ignore */ }
    },

    closeDrawer() {
        this.state.drawer = null;
        this.state.drawerRelated = [];
        this.state.drawerAlerts = [];
        const root = document.getElementById('os-drawer-root');
        if (root) root.innerHTML = '';
        document.body.classList.remove('os-no-scroll');
    },

    drawerOverlayClick(e) {
        if (e.target && e.target.classList && e.target.classList.contains('os-drawer-overlay')) this.closeDrawer();
    },

    starTrendSvg(p) {
        const daily = (p.star_history || []).filter(h => h && h.stars !== undefined);
        const est = (p.star_history_est || []).filter(h => h && h.stars !== undefined);
        const useEst = daily.length < 2 && est.length >= 2;
        const hist = (useEst ? est : daily).slice().sort((a, b) => String(a.date).localeCompare(String(b.date)));
        if (hist.length < 2) {
            return `<div class="os-empty-mini">暂无足够的 Star 快照：每天补全元数据后会累积；关注项目后可点上方「刷新 Star 历史」采样近似历史曲线。</div>`;
        }
        const W = 560, H = 150, PAD = 16;
        const vals = hist.map(h => Number(h.stars) || 0);
        const min = Math.min.apply(null, vals);
        const max = Math.max.apply(null, vals);
        const span = Math.max(1, max - min);
        const innerH = H - PAD * 2 - 18;
        const pts = hist.map((h, i) => {
            const x = PAD + (W - PAD * 2) * (i / (hist.length - 1));
            const y = PAD + 18 + innerH - innerH * ((Number(h.stars) - min) / span);
            return [x, y];
        });
        const poly = pts.map(pt => pt[0].toFixed(1) + ',' + pt[1].toFixed(1)).join(' ');
        const lastPt = pts[pts.length - 1];
        const first = hist[0];
        const last = hist[hist.length - 1];
        return `<div class="os-trend-wrap">
            <svg viewBox="0 0 ${W} ${H}" class="os-trend-svg" role="img" aria-label="Star 增长趋势">
                <line x1="${PAD}" y1="${H - PAD}" x2="${W - PAD}" y2="${H - PAD}" stroke="var(--border-color)" stroke-width="1"/>
                <polyline points="${poly}" fill="none" stroke="var(--primary)" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>
                <circle cx="${lastPt[0].toFixed(1)}" cy="${lastPt[1].toFixed(1)}" r="4" fill="var(--primary)"/>
                <text x="${PAD}" y="${PAD + 10}" font-size="12" fill="var(--text-secondary)">★ ${this.fmtStars(max)}</text>
                <text x="${PAD}" y="${H - PAD - 4}" font-size="11" fill="var(--text-muted)">${this.esc(first.date)}</text>
                <text x="${W - PAD}" y="${H - PAD - 4}" font-size="11" fill="var(--text-muted)" text-anchor="end">${this.esc(last.date)} · ★ ${this.fmtStars(last.stars)}</text>
            </svg>
            <div class="os-hint">${useEst ? '曲线由 GitHub stargazers 时间戳采样近似，仅供趋势参考。' : '按每日补全快照绘制。'}</div>
        </div>`;
    },

    drawerBodyHtml(p) {
        const score = p.score || {};
        const dims = score.dims || {};
        const lic = p.license || {};
        const readme = p.readme || {};
        const ai = p.ai || null;
        const ov = this.state.overview || {};
        const configuredAi = !!(ov.config && ov.config.llm_configured);
        const order = ['license', 'maturity', 'ease', 'heat', 'monetize'];
        const dimRows = order.map(k => {
            const d = dims[k] || { label: k, score: 0, max: 0, reason: '' };
            const pct = d.max ? Math.round((Number(d.score) || 0) / d.max * 100) : 0;
            return `<div class="os-dim-row">
                <div class="os-dim-head"><span>${this.esc(d.label || k)}</span><b>${d.score || 0}<small>/${d.max || 0}</small></b></div>
                <div class="os-dim-bar"><div class="os-dim-fill" style="width:${pct}%"></div></div>
                <div class="os-dim-reason">${this.esc(d.reason || '暂无明显信号')}</div>
            </div>`;
        }).join('');
        const paths = score.paths || [];
        const pathsHtml = paths.map(x => `<li><b>${this.esc(x.path)}</b> — ${this.esc(x.reason)}</li>`).join('');
        const alerts = (this.state.drawerAlerts || []).map(a => `<div class="os-alert-item os-alert-${a.severity || 'info'}"><span class="os-badge">${this.esc(a.type)}</span> ${this.esc(a.message)}</div>`).join('');
        const tags = (p.tags || []).map(t => `<span class="os-tag">${this.esc(t)}</span>`).join('');
        const topics = (p.topics || []).slice(0, 12).map(t => `<span class="os-tag os-tag-ghost">#${this.esc(t)}</span>`).join('');
        const flags = [
            readme.has_zh ? '<span class="os-badge os-badge-ok">中文说明</span>' : '',
            readme.has_docker ? '<span class="os-badge os-badge-ok">Docker</span>' : '',
            readme.has_demo ? '<span class="os-badge os-badge-ok">在线 Demo</span>' : '',
            readme.has_docs ? '<span class="os-badge os-badge-ok">文档</span>' : '',
            readme.has_examples ? '<span class="os-badge os-badge-ok">示例</span>' : '',
            readme.has_env_example ? '<span class="os-badge os-badge-ok">.env 示例</span>' : '',
        ].filter(Boolean).join('');
        const cmds = readme.install_cmds || [];
        const installHtml = cmds.length ? `<pre class="os-code">${this.esc(cmds.join('\n'))}</pre>` : '<div class="os-hint">README 中未识别到安装命令，请前往仓库查看。</div>';
        const mentions = (p.mentions || []).slice().sort((a, b) => (b.publish_time || 0) - (a.publish_time || 0));
        const mentionHtml = mentions.length ? mentions.map(m => `<div class="os-tl-item">
            <div class="os-tl-dot${m.role === 'featured' ? ' is-featured' : ''}"></div>
            <div class="os-tl-body">
                <div class="os-tl-head"><span class="os-account">${this.esc(m.account)}</span><span class="os-badge ${m.role === 'featured' ? 'os-badge-info' : 'os-badge-muted'}">${m.role === 'featured' ? '主角' : '提及'}</span><span class="os-time">${this.esc(m.publish_date || this.fmtTime(m.publish_time ? new Date(m.publish_time * 1000).toISOString() : ''))}</span></div>
                <a class="os-tl-title" href="${this.esc(m.link)}" target="_blank" rel="noopener">${this.esc(m.title || '（无标题）')}</a>
                ${m.context ? `<div class="os-tl-context">${this.esc(m.context)}</div>` : ''}
            </div>
        </div>`).join('') : '<div class="os-hint">暂无提及记录</div>';

        const related = (this.state.drawerRelated || []).map(r => `<button class="os-related-item" onclick="OpenSourcePage.openDrawer('${r.repo_id}')">
            <span class="os-related-name">${this.esc(r.full_name)}</span>
            <span class="os-related-meta">${this.esc(r.relation || '')}${(r.shared_tags && r.shared_tags.length) ? ' · ' + this.esc(r.shared_tags.slice(0, 2).join('、')) : ''} · ★ ${this.fmtStars(r.stars)}</span>
        </button>`).join('');

        const stageOpts = this.state.pipelineStages.map(s => `<option value="${s.key}"${((p.pipeline && p.pipeline.stage) || 'inbox') === s.key ? ' selected' : ''}>${s.label}</option>`).join('');
        const prios = ['P0', 'P1', 'P2'].map(v => `<option value="${v}"${((p.pipeline && p.pipeline.priority) || 'P2') === v ? ' selected' : ''}>${v}</option>`).join('');

        const aiHtml = ai ? `
            <div class="os-ai-box">
                ${ai.summary ? `<p class="os-ai-summary">${this.esc(ai.summary)}</p>` : ''}
                ${(ai.highlights || []).length ? `<div class="os-ai-block"><b>亮点</b><ul>${ai.highlights.map(x => `<li>${this.esc(x)}</li>`).join('')}</ul></div>` : ''}
                ${ai.audience ? `<div class="os-ai-block"><b>适合人群</b><div>${this.esc(ai.audience)}</div></div>` : ''}
                ${(ai.monetization || []).length ? `<div class="os-ai-block"><b>变现建议</b><ul>${ai.monetization.map(x => `<li>${this.esc(x)}</li>`).join('')}</ul></div>` : ''}
                ${(ai.risks || []).length ? `<div class="os-ai-block"><b>风险</b><ul>${ai.risks.map(x => `<li>${this.esc(x)}</li>`).join('')}</ul></div>` : ''}
                <div class="os-hint">模型：${this.esc(ai.model || '')} · ${this.esc(this.fmtTime(ai.generated_at))}</div>
            </div>` : (configuredAi
                ? `<button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.generateAi('${p.repo_id}')">生成 AI 解读与变现建议</button>`
                : `<div class="os-hint">未配置 LLM，当前使用规则版速览卡与建议。可在「追踪源 → 设置」中配置 OpenAI 兼容接口后启用 AI 解读。</div>`);

        const metaWarn = p.meta_status !== 'ok'
            ? `<div class="os-meta-warn">${p.meta_status === 'pending' ? '尚未补全 GitHub 元数据（Stars / README / License 为初始状态），可点击「刷新元数据」。' : (p.meta_status === 'rate_limited' ? 'GitHub API 限流，元数据尚未补全，稍后重试或配置 Token。' : '元数据补全失败：' + this.esc(p.meta_error || p.meta_status || ''))}</div>` : '';
        const intro = p.intro || p.description || p.summary_zh || '暂无简介';
        const introSrc = p.intro_source || (p.intro ? 'readme' : (p.description ? 'about' : (p.summary_zh ? 'article' : '')));
        const aboutDiff = p.description && p.description !== intro ? p.description : '';
        const introHint = introSrc === 'readme'
            ? `<div class="os-hint">项目介绍来自 GitHub README${aboutDiff ? ` · GitHub About：${this.esc(aboutDiff)}` : ''}</div>`
            : (introSrc === 'about'
                ? '<div class="os-hint">项目介绍来自 GitHub About（未从 README 提取到简介）</div>'
                : (introSrc === 'article' ? '<div class="os-hint">暂无 README / About 简介，暂用文章摘要</div>' : ''));

        return `
            <section class="os-dr-section">
                <h4>定位</h4>
                <p class="os-dr-summary">${this.esc(intro)}</p>
                ${introHint}
                ${metaWarn}
            </section>
            <section class="os-dr-section">
                <h4>商业价值评分卡 <span class="os-hint">总分 ${score.total || 0}/100 · ${this.esc(score.stage || '-')}</span></h4>
                <div class="os-dims">${dimRows}</div>
            </section>
            <section class="os-dr-section">
                <h4>变现路径建议</h4>
                <ul class="os-path-list">${pathsHtml || '<li>暂无</li>'}</ul>
            </section>
            <section class="os-dr-section">
                <h4>许可与风险</h4>
                <div class="os-license-line"><span class="os-license ${this.riskClass(lic.commercial_risk)}">${this.esc(lic.spdx || lic.name || '未声明')} · ${this.riskLabel(lic.commercial_risk)}</span> <span class="os-hint">${this.esc(lic.commercial_note || '')}</span></div>
                ${alerts ? `<div class="os-alerts">${alerts}</div>` : ''}
            </section>
            <section class="os-dr-section">
                <h4>Star 增长趋势</h4>
                ${this.starTrendSvg(p)}
            </section>
            <section class="os-dr-section">
                <h4>标签与仓库信息</h4>
                <div class="os-tags">${tags || '<span class="os-hint">未分类</span>'}${topics ? ' ' + topics : ''}</div>
                <div class="os-dr-kv">
                    <span>语言：${this.esc(p.language || '—')}</span>
                    <span>Fork：${this.fmtStars(p.forks)}</span>
                    <span>Issues：${p.open_issues || 0}</span>
                    <span>贡献者：${p.contributors_count || 0}</span>
                    <span>Release：${this.esc((p.latest_release && (p.latest_release.tag_name || p.latest_release.name)) || '—')}</span>
                    <span>最近提交：${this.esc(this.fmtTime(p.pushed_at))}</span>
                    <span>首次提及：${this.esc(this.fmtTime(p.first_seen))}</span>
                    <span>最近提及：${this.esc(this.fmtTime(p.last_seen))}</span>
                </div>
                ${p.homepage ? `<div class="os-hint">官网：<a href="${this.esc(p.homepage)}" target="_blank" rel="noopener">${this.esc(p.homepage)}</a></div>` : ''}
            </section>
            <section class="os-dr-section">
                <h4>上手方式</h4>
                <div class="os-flags">${flags || '<span class="os-hint">暂无 README 结构识别结果</span>'}</div>
                ${installHtml}
                ${readme.demo_url ? `<div class="os-hint">在线体验：<a href="${this.esc(readme.demo_url)}" target="_blank" rel="noopener">${this.esc(readme.demo_url)}</a></div>` : ''}
            </section>
            <section class="os-dr-section">
                <h4>AI 解读</h4>
                ${aiHtml}
            </section>
            <section class="os-dr-section">
                <h4>机会管线</h4>
                <div class="os-pipe-grid">
                    <div class="os-field"><label class="os-field-label">阶段</label><select class="form-select" id="os-dr-stage">${stageOpts}</select></div>
                    <div class="os-field"><label class="os-field-label">优先级</label><select class="form-select" id="os-dr-priority">${prios}</select></div>
                    <div class="os-field"><label class="os-field-label">结论</label><input class="form-input" id="os-dr-verdict" placeholder="强推 / 观察 / 跳过" value="${this.esc((p.pipeline && p.pipeline.verdict) || '')}"></div>
                    <div class="os-field"><label class="os-field-label">下一步动作</label><input class="form-input" id="os-dr-next" placeholder="如：本地跑一次 Demo / 写一篇部署教程" value="${this.esc((p.pipeline && p.pipeline.next_action) || '')}"></div>
                </div>
                <div class="os-field"><label class="os-field-label">验证笔记</label><textarea class="form-textarea" id="os-dr-note" rows="3" placeholder="试跑结论、踩坑、商业化想法…">${this.esc((p.pipeline && p.pipeline.note) || '')}</textarea></div>
                <div class="os-pipe-foot"><button class="btn btn-primary btn-sm" onclick="OpenSourcePage.saveDrawerPipeline('${p.repo_id}')">保存管线</button><span class="os-hint">${p.pipeline && p.pipeline.updated_at ? '上次更新：' + this.esc(this.fmtTime(p.pipeline.updated_at)) : ''}</span></div>
            </section>
            <section class="os-dr-section">
                <h4>提及时间线（${(p.mentions || []).length}）</h4>
                <div class="os-timeline">${mentionHtml}</div>
            </section>
            <section class="os-dr-section">
                <h4>相关项目</h4>
                <div class="os-related-list">${related || '<div class="os-hint">暂无相似标签或同组织项目</div>'}</div>
            </section>`;
    },

    renderDrawer() {
        const root = document.getElementById('os-drawer-root');
        if (!root) return;
        const p = this.state.drawer;
        if (!p) { root.innerHTML = ''; return; }
        const gain = Number(p.velocity && p.velocity.gain) || 0;
        const gainHtml = gain > 0 ? `<span class="os-badge os-badge-trend">近 ${(p.velocity && p.velocity.span) || 7} 日 +${this.fmtStars(gain)}（+${(p.velocity && p.velocity.pct) || 0}%）</span>` : '';
        const score = p.score || {};
        const lic = p.license || {};
        const pl = p.pipeline || {};
        root.innerHTML = `<div class="os-drawer-overlay" onclick="OpenSourcePage.drawerOverlayClick(event)">
            <aside class="os-drawer" role="dialog" aria-label="项目详情">
                <div class="os-drawer-head">
                    <div class="os-drawer-title-wrap">
                        <div class="os-drawer-eyebrow">${this.esc((p.platform || 'github').toUpperCase())}${p.kind && p.kind !== 'repo' ? ' · ' + this.esc(p.kind) : ''}</div>
                        <h3 class="os-drawer-title"><a href="${this.esc(p.url)}" target="_blank" rel="noopener">${this.esc(p.full_name)}</a></h3>
                    </div>
                    <button class="os-icon-btn os-drawer-close" title="关闭" onclick="OpenSourcePage.closeDrawer()">✕</button>
                </div>
                <div class="os-drawer-badges">
                    <span class="os-badge">★ ${this.fmtStars(p.stars)}</span>
                    ${gainHtml}
                    <span class="os-badge os-score-badge ${this.scoreClass(score.total)}">机会分 ${score.total || 0}/100</span>
                    <span class="os-badge">${this.esc(score.stage || '-')}</span>
                    <span class="os-badge ${this.riskClass(lic.commercial_risk)}">${this.esc(lic.spdx || '未声明')} · ${this.riskLabel(lic.commercial_risk)}</span>
                    <span class="os-badge">${this.pipelineLabel(pl.stage || 'inbox')}</span>
                    ${p.watched ? '<span class="os-badge os-badge-ok">已关注</span>' : ''}
                </div>
                <div class="os-drawer-actions">
                    <button class="btn btn-sm ${p.watched ? 'btn-secondary os-btn-watched' : 'btn-primary'}" onclick="OpenSourcePage.toggleWatch('${p.repo_id}', true)">${p.watched ? '★ 取消关注' : '☆ 关注'}</button>
                    <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.copyCard('${p.repo_id}')">复制速览卡</button>
                    ${p.platform === 'github' ? `<button class="btn btn-secondary btn-sm" id="os-btn-refresh-meta" onclick="OpenSourcePage.refreshMeta('${p.repo_id}')">刷新元数据</button>` : ''}
                    ${p.platform === 'github' ? `<button class="btn btn-secondary btn-sm" id="os-btn-star-history" onclick="OpenSourcePage.fetchStarHistory('${p.repo_id}')">刷新 Star 历史</button>` : ''}
                    <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.exportSingleObsidian('${p.repo_id}')">导出 Obsidian</button>
                    <a class="btn btn-secondary btn-sm" href="${this.esc(p.url)}" target="_blank" rel="noopener">打开仓库 ↗</a>
                </div>
                <div class="os-drawer-body">${this.drawerBodyHtml(p)}</div>
            </aside>
        </div>`;
    },

    async saveDrawerPipeline(repoId) {
        const val = (id) => { const el = document.getElementById(id); return el ? el.value : ''; };
        try {
            const res = await API.openSource.pipeline(repoId, {
                stage: val('os-dr-stage'),
                priority: val('os-dr-priority'),
                verdict: val('os-dr-verdict'),
                next_action: val('os-dr-next'),
                note: val('os-dr-note'),
            });
            if (this.state.drawer && this.state.drawer.repo_id === repoId) this.state.drawer.pipeline = res.pipeline || this.state.drawer.pipeline;
            const item = (this.state.projects || []).find(p => p.repo_id === repoId);
            if (item && res.pipeline) {
                item.pipeline = res.pipeline;
                item.pipeline_stage = res.pipeline.stage;
            }
            Toast.success('管线已保存');
            if (this.state.drawer && this.state.drawer.repo_id === repoId) this.renderDrawer();
        } catch (err) {
            Toast.error(err.message || '保存失败');
        }
    },

    async refreshMeta(repoId) {
        const btn = document.getElementById('os-btn-refresh-meta');
        if (btn) { btn.disabled = true; btn.textContent = '刷新中…'; }
        try {
            await API.openSource.refresh(repoId);
            Toast.success('元数据已更新');
            await this.refreshDrawerProject(repoId);
            this.refreshOverview();
        } catch (err) {
            Toast.error(err.message || '更新元数据失败');
            if (btn) { btn.disabled = false; btn.textContent = '刷新元数据'; }
        }
    },

    async fetchStarHistory(repoId) {
        const btn = document.getElementById('os-btn-star-history');
        if (btn) { btn.disabled = true; btn.textContent = '采样中…'; }
        try {
            const res = await API.openSource.starHistory(repoId);
            Toast.success(`已采样 ${(res.points || []).length} 个 Star 历史时间点`);
            await this.refreshDrawerProject(repoId);
        } catch (err) {
            Toast.error(err.message || '获取 Star 历史失败');
            const b = document.getElementById('os-btn-star-history');
            if (b) { b.disabled = false; b.textContent = '刷新 Star 历史'; }
        }
    },

    async generateAi(repoId) {
        try {
            Toast.info('正在生成 AI 解读…');
            await API.openSource.ai(repoId);
            Toast.success('AI 解读已生成');
            await this.refreshDrawerProject(repoId);
        } catch (err) {
            Toast.error(err.message || 'AI 解读失败');
        }
    },

    // ── 弹窗（简报 / 对比 / 专题） ─────────────────────────

    closeModal() {
        this.state.modal = null;
        this.state.briefing = null;
        const root = document.getElementById('os-modal-root');
        if (root) root.innerHTML = '';
    },

    modalOverlayClick(e) {
        if (e.target && e.target.classList && e.target.classList.contains('os-modal-overlay')) this.closeModal();
    },

    renderModal() {
        const root = document.getElementById('os-modal-root');
        if (!root) return;
        const m = this.state.modal;
        if (!m) { root.innerHTML = ''; return; }
        let html = '';
        if (m.type === 'briefing') html = this.briefingModalHtml();
        else if (m.type === 'compare') html = this.compareModalHtml();
        else if (m.type === 'collection') html = this.collectionModalHtml();
        root.innerHTML = `<div class="os-modal-overlay" onclick="OpenSourcePage.modalOverlayClick(event)"><div class="os-modal os-modal-${m.type}" role="dialog">${html}</div></div>`;
    },

    briefingModalHtml() {
        const m = this.state.modal;
        const b = this.state.briefing;
        const md = (b && b.markdown) || '';
        const ov = this.state.overview || {};
        let body = '';
        if (m.loading) body = this.loadingHtml('生成简报中…');
        else if (m.error) body = `<div class="os-empty">${this.esc(m.error)}</div>`;
        else body = `<pre class="os-briefing-md">${this.esc(md)}</pre>`;
        const configured = !!(ov.config && ov.config.feishu_configured);
        return `
            <div class="os-modal-head">
                <h3>开源项目机会简报</h3>
                <button class="os-icon-btn" onclick="OpenSourcePage.closeModal()">✕</button>
            </div>
            <div class="os-briefing-tabs">
                <button class="os-mini-tab${m.period === 'daily' ? ' active' : ''}" onclick="OpenSourcePage.openBriefing('daily')">每日</button>
                <button class="os-mini-tab${m.period === 'weekly' ? ' active' : ''}" onclick="OpenSourcePage.openBriefing('weekly')">每周</button>
                <span class="os-hint">${this.esc(m.date || '')}</span>
            </div>
            <div class="os-modal-body">${body}</div>
            <div class="os-modal-foot">
                <button class="btn btn-secondary btn-sm" ${!md ? 'disabled' : ''} onclick="OpenSourcePage.copyBriefing()">复制 Markdown</button>
                <button class="btn btn-secondary btn-sm" ${!md ? 'disabled' : ''} onclick="OpenSourcePage.downloadBriefing()">下载 MD</button>
                <button class="btn btn-secondary btn-sm" ${!md || !configured ? 'disabled title="需在追踪源设置中配置飞书 Webhook"' : ''} onclick="OpenSourcePage.pushBriefing()">推送飞书</button>
                <button class="btn btn-primary btn-sm" onclick="OpenSourcePage.closeModal()">关闭</button>
            </div>`;
    },

    async openBriefing(period) {
        const date = (this.state.overview && this.state.overview.today) || this.state.feedDate || '';
        this.state.briefing = null;
        this.state.modal = { type: 'briefing', period, date, loading: true, error: '' };
        this.renderModal();
        try {
            const res = await API.openSource.briefing(period, date);
            if (this.state.modal && this.state.modal.type === 'briefing') {
                this.state.modal = { type: 'briefing', period, date, loading: false, error: '' };
                this.state.briefing = res;
                this.renderModal();
            }
        } catch (err) {
            if (this.state.modal && this.state.modal.type === 'briefing') {
                this.state.modal = { type: 'briefing', period, date, loading: false, error: err.message || '生成简报失败' };
                this.renderModal();
            }
        }
    },

    async copyBriefing() {
        const md = (this.state.briefing && this.state.briefing.markdown) || '';
        if (!md) return;
        const ok = await this.copyText(md);
        Toast[ok ? 'success' : 'warning'](ok ? '简报 Markdown 已复制' : '复制失败');
    },

    downloadBriefing() {
        const m = this.state.modal || {};
        window.location.href = API.openSource.exportUrl('briefing', 'md', { period: m.period || 'daily', date: m.date || '' });
    },

    async pushBriefing() {
        const m = this.state.modal || {};
        try {
            await API.openSource.pushBriefing(m.period || 'daily', m.date || '');
            Toast.success('简报已推送到飞书');
        } catch (err) {
            Toast.error(err.message || '推送失败');
        }
    },

    async openCompare() {
        const ids = this.selectedIds().slice(0, 4);
        if (ids.length < 2) { Toast.warning('请至少勾选 2 个项目'); return; }
        try {
            const res = await API.openSource.compare(ids);
            this.state.modal = { type: 'compare', items: res.items || [] };
            this.renderModal();
        } catch (err) {
            Toast.error(err.message || '加载对比失败');
        }
    },

    compareModalHtml() {
        const items = this.state.modal.items || [];
        const rows = [
            ['机会分', p => `<span class="os-score-pill ${this.scoreClass(p.score_total)}">${p.score_total || 0}<small>分</small></span>`],
            ['热度阶段', p => this.esc(p.heat_stage || '-')],
            ['Stars', p => `★ ${this.fmtStars(p.stars)}`],
            ['7日增速', p => {
                const gain = Number(p.star_gain_7d) || 0;
                return gain > 0 ? `<span class="os-trend-up">+${this.fmtStars(gain)}（+${p.star_pct_7d || 0}%）</span>` : '-';
            }],
            ['许可风险', p => {
                const lic = p.license || {};
                return `<span class="os-license ${this.riskClass(lic.commercial_risk)}">${this.esc(lic.spdx || '未声明')} · ${this.riskLabel(lic.commercial_risk)}</span>`;
            }],
            ['语言', p => this.esc(p.language || '—')],
            ['管线阶段', p => this.esc(this.pipelineLabel(p.pipeline_stage || 'inbox'))],
            ['标签', p => (p.tags || []).slice(0, 4).map(t => `<span class="os-tag os-tag-mini">${this.esc(t)}</span>`).join(' ') || '-'],
            ['变现路径', p => this.esc(((p.paths || [])[1] || (p.paths || [])[0] || {}).path || '-')],
            ['来源公众号', p => this.esc((p.source_accounts || []).join('、') || '-')],
            ['简介', p => `<span class="os-compare-desc">${this.esc(p.intro || p.description || p.summary_zh || '-')}</span>`],
        ];
        const head = items.map(p => `<th><a href="${this.esc(p.url)}" target="_blank" rel="noopener">${this.esc(p.full_name)}</a><div class="os-hint">${this.esc(p.pipeline_stage ? this.pipelineLabel(p.pipeline_stage) : '')}</div></th>`).join('');
        const body = rows.map(r => `<tr><td class="os-compare-label">${r[0]}</td>${items.map(p => `<td>${r[1](p)}</td>`).join('')}</tr>`).join('');
        return `
            <div class="os-modal-head"><h3>项目对比（${items.length}）</h3><button class="os-icon-btn" onclick="OpenSourcePage.closeModal()">✕</button></div>
            <div class="os-modal-body">
                <div class="os-table-wrap"><table class="os-compare-table"><thead><tr><th>维度</th>${head}</tr></thead><tbody>${body}</tbody></table></div>
            </div>
            <div class="os-modal-foot"><button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.closeModal()">关闭</button></div>`;
    },

    async openCollectionModal(mode, useSelected) {
        try {
            const res = await API.openSource.collections();
            this.state.collectionsCache = res.items || [];
        } catch (e) {
            this.state.collectionsCache = [];
        }
        this.state.modal = {
            type: 'collection',
            mode: mode || 'add',
            selected: useSelected === false ? [] : this.selectedIds(),
        };
        this.renderModal();
    },

    collectionModalHtml() {
        const m = this.state.modal;
        const cols = this.state.collectionsCache || [];
        const count = (m.selected || []).length;
        const existingRow = m.mode === 'add' ? `<div class="os-form-row">
                <label class="os-field-label">加入已有专题</label>
                <select class="form-select" id="os-col-select">
                    <option value="__new__">＋ 新建专题…</option>
                    ${cols.map(c => `<option value="${this.esc(c.id)}">${this.esc(c.name)}（${c.count || 0} 个项目）</option>`).join('')}
                </select>
            </div>` : '';
        return `
            <div class="os-modal-head"><h3>${m.mode === 'add' ? '加入专题合集' : '新建专题合集'}</h3><button class="os-icon-btn" onclick="OpenSourcePage.closeModal()">✕</button></div>
            <div class="os-modal-body">
                <p class="os-hint">已选 ${count} 个项目。${m.mode === 'add' ? '可加入已有专题或新建专题；已有专题会保留原有项目并追加所选项目。' : '新专题稍后也可以从项目库继续添加项目。'}</p>
                ${existingRow}
                <div class="os-form-row">
                    <label class="os-field-label">专题名称</label>
                    <input class="form-input" id="os-col-name" placeholder="例如：本地部署 Agent 清单">
                </div>
                <div class="os-form-row">
                    <label class="os-field-label">专题说明（可选）</label>
                    <input class="form-input" id="os-col-desc" placeholder="一句话描述这个专题">
                </div>
            </div>
            <div class="os-modal-foot">
                <button class="btn btn-secondary btn-sm" onclick="OpenSourcePage.closeModal()">取消</button>
                <button class="btn btn-primary btn-sm" onclick="OpenSourcePage.submitCollectionModal()">保存专题</button>
            </div>`;
    },

    async submitCollectionModal() {
        const m = this.state.modal;
        if (!m || m.type !== 'collection') return;
        const sel = m.selected || [];
        const selEl = document.getElementById('os-col-select');
        const selId = selEl ? selEl.value : '__new__';
        const nameEl = document.getElementById('os-col-name');
        const descEl = document.getElementById('os-col-desc');
        const name = (nameEl ? nameEl.value : '').trim();
        const desc = (descEl ? descEl.value : '').trim();
        try {
            if (selId !== '__new__') {
                const col = (this.state.collectionsCache || []).find(c => c.id === selId);
                if (!col) throw new Error('专题不存在');
                const merged = Array.from(new Set([].concat(col.repo_ids || [], sel)));
                await API.openSource.updateCollection({ id: selId, repo_ids: merged });
                Toast.success(`已加入专题「${col.name}」`);
            } else {
                if (!name) { Toast.warning('请填写专题名称'); return; }
                await API.openSource.createCollection({ name, description: desc, repo_ids: sel });
                Toast.success(`已创建专题「${name}」`);
            }
            this.closeModal();
            if (this.state.tab === 'collections') await this.loadCollectionsView();
        } catch (err) {
            Toast.error(err.message || '保存失败');
        }
    },
};
