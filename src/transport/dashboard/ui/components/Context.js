import { html, Component, css } from '../lib.js';
import { api } from './api.js';

const cl = {};
const spaced = n => n.toLocaleString('ru-RU');
const total = items => items.reduce((n, item) => n + item.tokens, 0);

/** Из чего состоит контекст модели в треде (оценка в токенах). Обновляется при переходе на вкладку. */
export class Context extends Component {
    componentDidMount() { this.load(); }
    componentDidUpdate(prev) { if (this.props.active && !prev.active) this.load(); }

    load = async () => this.setState({ sections: await api(`api/context?thread_id=${encodeURIComponent(this.props.threadId)}`) });

    render(_, { sections }) {
        return html`<div class=${cl.pane}>
            ${sections && html`<div class=${cl.total}>Всего ≈ ${spaced(sections.reduce((n, section) => n + total(section.items), 0))} токенов</div>`}
            ${sections?.map(section => html`<details open>
                <summary>${section.title} — ${spaced(total(section.items))}</summary>
                ${section.items.map(item => html`<details class=${cl.item}>
                    <summary>${item.title} — ${spaced(item.tokens)}</summary>
                    <pre class=${cl.text}>${item.text}</pre>
                </details>`)}
            </details>`)}
        </div>`;
    }
}

cl.pane = css`flex: 1; overflow: auto; padding: 8px 12px; font-size: 12px; & summary { cursor: pointer; padding: 2px 0; }`;
cl.total = css`padding: 2px 0 8px; font-weight: 600;`;
cl.item = css`margin-left: 16px;`;
cl.text = css`
  margin: 4px 0 8px; padding: 8px; max-height: 480px; overflow: auto;
  background: var(--surface); border: 1px solid var(--border); white-space: pre-wrap; word-break: break-word;
`;
