import { flush, makeContainer } from './_dom.mjs';
import { test } from 'node:test';
import assert from 'node:assert/strict';

const { render, html } = await import('../../src/transport/web/ui/lib.js');
const { Editor } = await import('../../src/transport/dashboard/ui/components/Editor.js');

// Media tabs don't need Monaco or its CDN loader.
class TestEditor extends Editor {
    componentDidMount() { this._handleActive(); }
}

for (const [tag, path] of [['video', '/movie.mp4'], ['audio', '/sound.wav']]) {
    test(`closing the ${tag} tab releases its player even behind Logs`, async () => {
        const container = makeContainer();
        let editor;
        const select = active => render(html`<${TestEditor} active=${active}
            ref=${c => { editor = c; }} />`, container);
        select(path);
        await flush();
        const player = container.querySelector(tag);
        assert.ok(player);
        let paused = false;
        player.pause = () => { paused = true; };
        player.load = () => {};
        select(null); // Switched to Logs, file tab still open.
        await flush();
        editor.closeFile('/unrelated.mp4');
        await flush();
        assert.equal(container.querySelector(tag), player);
        assert.equal(paused, false);
        editor.closeFile(path);
        await flush();
        assert.equal(container.querySelector(tag), null);
        assert.ok(paused);
        assert.equal(player.hasAttribute('src'), false);
        render(null, container);
    });
}
