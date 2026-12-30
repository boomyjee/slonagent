import { html, Component, css, keyframes, persist } from '../../lib.js';
import { Tabs } from './Tabs.js';
import { ChatDialog } from './ChatDialog.js';
import { Dialog } from './Dialog.js';
import * as unread from './unread.js';

const cl = {};


const ICON_CLOCK = html`
    <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor"
         stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
        <circle cx="12" cy="12" r="10"/>
        <polyline points="12 6 12 12 16 14"/>
    </svg>`;
const ICON_PLUS = html`
    <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor"
         stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
        <path d="M12 5v14M5 12h14"/>
    </svg>`;


// Контейнер: владеет вкладками-тредами. Сообщения и стримы лежат в каждом
// ChatDialog отдельно — Chat лишь маршрутизирует входящие WS-события в
// нужный диалог по thread_id (через ref). Глобально здесь обрабатываются
// только тред-уровневые события: send_processing (спиннер на табе) и
// thread_rename. Все треды держим в DOM — скрываем неактивные через
// display:none, чтоб сохранять scroll/sticky-bottom/раскрытые блоки.
export class Chat extends Component {
    constructor(props) {
        super(props);
        const enabled = props.threadsEnabled !== false;
        const saved = enabled ? persist.get('chat:tabs', null) : null;
        const tabs = saved?.tabs?.length ? saved.tabs : [''];
        const active = saved?.active != null ? saved.active : tabs[0];
        this.state = {
            tabs,                                   // [id, id, ...]
            activeTab: active,
            processingByThread: {},                 // tid → bool (для спиннера на табе)
            threads: {},                            // uuid → label
            ready: false,                           // false до завершения thread_list
        };
        this._dialogs = {};      // tid → ChatDialog instance
    }

    componentDidMount() {
        this._fetchThreadList();
        this._unsub = unread.subscribe(() => this.forceUpdate());
    }

    componentWillUnmount() {
        this._unsub?.();
        Object.values(this._processingTimeouts).forEach(clearTimeout);
    }

    _processingTimeouts = {};   // tid → таймер, гасящий индикатор

    async _fetchThreadList() {
        let list = {};
        try {
            const r = await fetch('api/thread_list');
            if (r.ok) list = await r.json();    // {uuid: {name, ...}}
        } catch (e) {
            console.warn('thread_list fetch failed', e);
        }
        const threads = Object.fromEntries(
            Object.entries(list).map(([id, info]) => [id, info?.name || ''])
        );
        for (const tid in unread.counts()) if (tid && !(tid in threads)) unread.forget(tid);   // удалён, пока дашборд был закрыт
        this.setState(({ tabs, activeTab }) => {
            // Выкидываем tabs, которых нет в server registry. '' (primary)
            let valid = tabs.filter(id => id === '' || id in threads);
            if (!valid.length) valid = [''];
            return {
                threads, ready: true,
                tabs: valid,
                activeTab: valid.includes(activeTab) ? activeTab : valid[0],
            };
        }, () => {
            this._persist();
            for (const tid in threads) if (!this.state.tabs.includes(tid)) this._loadClosed(tid);
        });
        // _pending дренит componentDidUpdate когда видит ready=true.
    }

    // Закрытый тред: его ленту никто не грузит — берём историю, чтобы посчитать пришедшее без нас (число — в «Истории тредов»).
    async _loadClosed(tid) {
        let events = [];
        try {
            const r = await fetch(`api/history?thread_id=${encodeURIComponent(tid)}`);
            if (r.ok) ({ events } = await r.json());
        } catch (e) {
            console.warn('history fetch failed', e);
        }
        for (const e of events || []) if (e.method === 'send_message' && e.final !== false) unread.loaded(tid, e.id);
        if (events?.[0]?.id != null) unread.readBefore(tid, events[0].id);
    }

    componentDidUpdate() {
        if (this.state.ready && this._pending?.length)
            for (const ev of this._pending.splice(0)) this.handleMessage(ev);
    }

    handleMessage(ev) {
        if (!this.state.ready) return (this._pending ??= []).push(ev);

        const tid = ev.thread_id || '';
        const m = ev.method;
        if (m === 'thread_rename') {
            this.setState(({ threads }) => ({
                threads: { ...threads, [ev.uuid]: ev.name },
            }));
            return;
        }
        if (m === 'thread_delete') {
            this.setState(({ tabs, threads, activeTab, processingByThread }) => {
                const t = { ...threads }; delete t[ev.uuid];
                const p = { ...processingByThread }; delete p[ev.uuid];
                const next = tabs.filter(id => id !== ev.uuid);
                const active = activeTab === ev.uuid ? (next[0] || '') : activeTab;
                return { threads: t, tabs: next, activeTab: active, processingByThread: p };
            }, () => this._persist());
            unread.forget(ev.uuid);
            return;
        }
        if (m === 'send_processing') {
            this._setProcessing(tid, !!ev.active);
            // Сервер повторяет «занят» каждые 4 с. Замолчал — «закончил» потерялось вместе с сокетом.
            clearTimeout(this._processingTimeouts[tid]);
            if (ev.active) this._processingTimeouts[tid] = setTimeout(() => this._setProcessing(tid, false), 10000);
            return;
        }
        this._dialogs[tid]?.handleEvent(ev);
    }    

    _setProcessing(tid, active) {
        this.setState(({ processingByThread }) =>
            !!processingByThread[tid] === active ? null : { processingByThread: { ...processingByThread, [tid]: active } });
    }

    _tabMenu = (tab) => [
        { label: 'Переименовать', action: () => this._onRenameTab(tab.id) },
        ...(this.props.app.openContext ? [{ label: 'Контекст', action: () => this.props.app.openContext(tab.id, this.state.threads[tab.id]) }] : []),
    ];

    _onUnreadClick = (id) => (e) => {
        e.stopPropagation();
        this._dialogs[id]?.jumpToUnread();
        this.setState({ activeTab: id }, () => this._persist());
    };

    _persist() {
        if (this.props.threadsEnabled === false) return;
        persist.set('chat:tabs', { tabs: this.state.tabs, active: this.state.activeTab });
    }

    _onSelectTab = (id) => {
        this.setState({ activeTab: id }, () => this._persist());
    };

    _onCloseTab = (id) => {
        const next = this.state.tabs.filter(t => t !== id);
        const active = this.state.activeTab === id ? (next[0] || '') : this.state.activeTab;
        this.setState(({ processingByThread }) => {
            const p = { ...processingByThread }; delete p[id];
            return { tabs: next, activeTab: active, processingByThread: p };
        }, () => this._persist());
    };

    _onReorderTab = (srcId, insertAt) => {
        const srcIdx = this.state.tabs.indexOf(srcId);
        const filtered = this.state.tabs.filter(t => t !== srcId);
        // После удаления src вставки правее srcIdx сдвигаются на один влево.
        const target = insertAt > srcIdx ? insertAt - 1 : insertAt;
        this.setState({
            tabs: [...filtered.slice(0, target), srcId, ...filtered.slice(target)],
        }, () => this._persist());
    };

    _onAddTab = () => {
        // Тред регистрируется на сервере лениво — при первом сообщении (через make_agent
        // → Agent.start) или явном rename. Закрытие пустого таба не оставит хвостов.
        const id = (crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`).replace(/-/g, '').slice(0, 8);
        this.setState({
            tabs: [...this.state.tabs, id],
            activeTab: id,
        }, () => this._persist());
    };

    _onRenameTab = (id) => {
        const cur = this.state.threads[id] || '';
        const name = prompt('Имя треда:', cur);
        if (name == null || name === cur) return;
        this.props.app.send({ type: 'transport', method: 'thread_rename', uuid: id, name });
    };

    _openTabFromHistory = (id) => {
        this.setState({
            tabs: [...this.state.tabs, id],
            activeTab: id,
        }, () => this._persist());
        Dialog.close();
    };

    _deleteThread = (id, label) => {
        if (!confirm(`Удалить тред "${label || 'Untitled'}"?`)) return;
        this.props.app.send({ type: 'transport', method: 'thread_delete', uuid: id });
        this.setState(s => {
            const threads = { ...s.threads };
            delete threads[id];
            return { threads };
        }, () => this._onShowHistory());
    };

    _onShowHistory = () => {
        const openIds = new Set(this.state.tabs);
        const closed = Object.entries(this.state.threads).filter(([id]) => !openIds.has(id));
        Dialog.open(html`
            <div class=${cl.historyHeader}>История тредов</div>
            ${closed.length === 0
                ? html`<div class=${cl.historyEmpty}>Все треды уже открыты</div>`
                : html`<div class=${cl.historyList}>${closed.map(([id, label]) => html`
                    <div key=${id} class=${cl.historyItem}>
                        <span class=${label ? '' : cl.untitled} onClick=${() => this._openTabFromHistory(id)}>${label || 'Untitled'}${unread.counts()[id] ? html`<span class=${cl.unread}>${unread.counts()[id]}</span>` : null}</span>
                        <button class=${cl.deleteBtn} title="Удалить" onClick=${(e) => { e.stopPropagation(); this._deleteThread(id, label); }}><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg></button>
                    </div>`)}
                </div>`}
        `);
    };

    _onSend = (tid) => (parts) => {
        this.props.app.send({
            type: 'transport', method: 'process_message',
            thread_id: tid,
            content_parts: parts,
        });
    };

    _setDialogRef = (id) => (c) => {
        if (c) this._dialogs[id] = c;
        else delete this._dialogs[id];
    };

    render({ connected, className, threadsEnabled = true }, { tabs, activeTab, processingByThread, threads, ready }) {
        if (!ready) return null;
        const counts = unread.counts();
        const tabsRender = tabs.map(id => {
            const name = threads[id] || '';
            return {
                id,
                tooltip: id || '(primary)',
                label: html`<span class=${name ? '' : cl.untitled}>${name || 'Untitled'}</span>${processingByThread[id] ? html`<span class=${cl.tabSpinner}></span>` : null}${counts[id] ? html`<span class=${cl.unread} title="Непрочитанные — к первому" onClick=${this._onUnreadClick(id)}>${counts[id]}</span>` : null}`,
                closable: threadsEnabled,
            };
        });
        // Диалоги в стабильном порядке, не в порядке табов: иначе перестановка
        // табов двигает DOM-узлы диалогов, а перенос узла сбрасывает scroll.
        const dialogIds = [...tabs].sort();
        return html`
            <div class="${cl.chat} ${className || ''}">
                <div class=${cl.tabBar}>
                    <${Tabs} tabs=${tabsRender} active=${activeTab}
                             onSelect=${this._onSelectTab}
                             onClose=${this._onCloseTab}
                             onReorder=${this._onReorderTab}
                             contextItems=${threadsEnabled ? this._tabMenu : null} />
                    ${threadsEnabled && html`
                        <button class=${cl.headerBtn} title="История тредов" onClick=${this._onShowHistory}>${ICON_CLOCK}</button>
                        <button class=${cl.headerBtn} title="Новый тред" onClick=${this._onAddTab}>${ICON_PLUS}</button>`}
                </div>
                ${dialogIds.map(id => html`
                    <${ChatDialog}
                        key=${id}
                        ref=${this._setDialogRef(id)}
                        connected=${connected}
                        className=${id === activeTab ? '' : cl.hidden}
                        threadId=${id}
                        onSend=${this._onSend(id)}
                        app=${this.props.app} />`)}
            </div>
        `;
    }
}


// --- styles ---

cl.chat = css`
  flex: 1 1 0; min-width: 200px; min-height: 0; display: flex; flex-direction: column;
  border-left: 1px solid var(--border); background: var(--surface);
  &, & * { box-sizing: border-box; }
`;
cl.hidden = css`display: none !important;`;
cl.unread = css`
  display: inline-block; margin-left: 4px; padding: 0 5px; border-radius: 4px; vertical-align: 1px;
  background: color-mix(in srgb, var(--accent) 30%, var(--surface2)); color: var(--text);
  font-size: 10px; font-weight: 600; line-height: 15px; text-align: center; cursor: pointer;
`;
cl.tabBar = css`
  display: flex; align-items: stretch;
  border-bottom: 1px solid var(--border);
  /* Tabs занимают всё свободное место слева, кнопки прижаты вправо. */
  & > :first-child { flex: 1 1 0; min-width: 0; border-bottom: none; }
`;
cl.headerBtn = css`
  flex: 0 0 auto;
  background: transparent; color: var(--text-dim); border: none;
  padding: 0 10px; cursor: pointer;
  display: inline-flex; align-items: center; justify-content: center;
  &:hover { background: var(--surface2); color: var(--text); }
  & svg { display: block; }
`;
const spin = keyframes`to { transform: rotate(360deg); }`;
cl.untitled = css`color: var(--text-dim); font-style: italic;`;
cl.historyHeader = css`
  padding: 12px 16px; font-size: 14px; font-weight: 500; color: var(--text);
  border-bottom: 1px solid var(--border);
`;
cl.historyList = css`
  min-width: 280px; max-height: 60vh; overflow-y: auto;
`;
cl.historyItem = css`
  padding: 10px 16px; cursor: pointer; font-size: 13px; color: var(--text);
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  &:hover { background: var(--surface2); }
  & > span { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
`;
cl.deleteBtn = css`
  flex: 0 0 auto; background: transparent; border: none; color: var(--text-dim);
  cursor: pointer; font-size: 16px; padding: 4px 8px; border-radius: 4px;
  &:hover { background: var(--red, #e64553); color: #fff; }
`;
cl.historyEmpty = css`padding: 16px; font-size: 13px; color: var(--text-dim); text-align: center;`;
cl.tabSpinner = css`
  display: inline-block; width: 8px; height: 8px;
  margin-left: 6px; vertical-align: middle;
  border: 1.5px solid var(--surface3); border-top-color: var(--accent);
  border-radius: 50%; animation: ${spin} 0.8s linear infinite;
`;
