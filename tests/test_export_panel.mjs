import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const dashboard = JSON.parse(fs.readFileSync('dashboards/activities.json', 'utf8'));
const code = dashboard.panels.find((p) => p.id === 124).options.getOption;

class Element {
  constructor(tag) {
    this.tag = tag;
    this.style = {};
    this.children = [];
    this.attributes = {};
    this.listeners = {};
  }
  setAttribute(name, value) { this.attributes[name] = value; }
  appendChild(child) { child.parent = this; this.children.push(child); }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this);
  }
  querySelector() { return this.children.find((c) => 'data-activity-export' in c.attributes); }
  addEventListener(name, action) { this.listeners[name] = action; }
  click() { if (!this.disabled) return this.listeners.click?.(); }
  focus() { this.focused = true; }
  select() { this.selected = true; }
}

function setup({ blocked = false, raw, state = 'Done' } = {}) {
  const host = new Element('div');
  const document = { activity: { id: '7', start_time: '2026-12-14T16:00:00-06:00' }, intervals: [] };
  const copied = [];
  const downloads = [];
  const urls = [];
  const revoked = [];
  let selected = '7';
  const data = {
    state,
    series: [{ fields: [
      { name: 'document', values: [raw === undefined ? JSON.stringify(document) : raw] },
      { name: 'generated_at', values: [1797285600000] },
    ] }],
  };
  const context = {
    panel: { data, chart: { getDom: () => host } },
    grafana: {
      replaceVariables: () => selected,
      theme: { colors: { text: { primary: 'white' }, background: { primary: 'black', secondary: 'gray' }, border: { medium: 'gray' } } },
    },
  };
  const sandbox = {
    context,
    document: { createElement: (tag) => {
      const element = new Element(tag);
      if (tag === 'a') element.click = () => downloads.push({ name: element.download, href: element.href });
      return element;
    } },
    navigator: { clipboard: { writeText: async (text) => {
      if (blocked) throw new Error('denied');
      copied.push(text);
    } } },
    URL: { createObjectURL: (blob) => { urls.push(blob); return 'blob:test'; }, revokeObjectURL: (url) => revoked.push(url) },
    Blob,
    setTimeout: (fn) => fn(),
  };
  const run = () => vm.runInNewContext(`(function () { ${code} })()`, sandbox);
  const result = run();
  const root = host.children[0];
  return { host, root, result, run, copied, downloads, urls, revoked, document,
    buttons: root.children[1].children, preview: root.children[2], status: root.children[0],
    selectActivity: (value) => { selected = value; }, data };
}

test('copy and download contain the same standalone activity document', async () => {
  const page = setup();
  await page.buttons[0].click();
  assert.deepEqual(JSON.parse(page.copied[0]), page.document);
  page.buttons[1].click();
  assert.equal(await page.urls[0].text(), page.copied[0]);
  assert.equal(page.downloads[0].name, 'activity-2026-12-14-7.json');
  assert.equal(page.urls[0].type, 'application/json;charset=utf-8');
  assert.deepEqual(page.revoked, ['blob:test']);
  page.buttons[2].click();
  assert.equal(page.preview.value, page.copied[0]);
  assert.equal(page.preview.selected, true);
});

test('clipboard denial exposes selectable text', async () => {
  const page = setup({ blocked: true });
  await page.buttons[0].click();
  assert.equal(page.preview.hidden, false);
  assert.equal(page.preview.selected, true);
  assert.match(page.status.textContent, /Clipboard access is unavailable/);
});

test('old activity data cannot be copied or downloaded after selection changes', async () => {
  const page = setup();
  page.selectActivity('8');
  await page.buttons[0].click();
  page.buttons[1].click();
  assert.equal(page.copied.length, 0);
  assert.equal(page.downloads.length, 0);
  assert.equal(page.preview.value, '');
  assert.ok(page.buttons.every((b) => b.disabled));
});

test('missing, malformed, and pending query data disable export controls', () => {
  for (const options of [{ raw: null }, { raw: 'invalid JSON' }, { state: 'Loading' }, { state: 'Error' }]) {
    const page = setup(options);
    assert.ok(page.buttons.every((b) => b.disabled));
    assert.equal(page.preview.hidden, true);
  }
});

test('refresh and disposal do not leave duplicate controls', () => {
  const page = setup();
  const refreshed = page.run();
  assert.equal(page.host.children.length, 1);
  page.result.unsubscribe();
  assert.equal(page.host.children.length, 1);
  refreshed.unsubscribe();
  assert.equal(page.host.children.length, 0);
});
