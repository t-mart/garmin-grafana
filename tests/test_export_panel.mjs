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
}

function setup({ blocked = false, raw, state = 'Done' } = {}) {
  const host = new Element('div');
  const document = { activity: { id: '7', start_time: '2026-12-14T16:00:00-06:00' }, intervals: [] };
  const copied = [];
  const errors = [];
  const timers = new Map();
  let selected = '7';
  const data = {
    state,
    series: [{ fields: [{ name: 'document', values: [raw === undefined ? JSON.stringify(document) : raw] }] }],
  };
  const context = {
    panel: { data, chart: { getDom: () => host } },
    grafana: {
      replaceVariables: () => selected,
      notifyError: (message) => errors.push(message),
      theme: { colors: { text: { secondary: 'gray' }, border: { weak: 'gray' } } },
    },
  };
  const sandbox = {
    context,
    document: { createElement: (tag) => new Element(tag) },
    navigator: { clipboard: { writeText: async (text) => {
      if (blocked) throw new Error('denied');
      copied.push(text);
    } } },
    setTimeout: (fn) => { timers.set(fn, fn); return fn; },
    clearTimeout: (id) => timers.delete(id),
  };
  const run = () => vm.runInNewContext(`(function () { ${code} })()`, sandbox);
  const result = run();
  const root = host.children[0];
  return { host, root, result, run, copied, errors, timers, document,
    button: root.children[0],
    selectActivity: (value) => { selected = value; }, data };
}

test('the single button copies the standalone document and briefly confirms success', async () => {
  const page = setup();
  assert.equal(page.root.children.length, 2);
  assert.equal(page.root.children[1].textContent, 'Copy a workout summary as JSON to share with an LLM coach.');
  assert.equal(page.button.textContent, 'Copy JSON');
  await page.button.click();
  assert.deepEqual(JSON.parse(page.copied[0]), page.document);
  assert.equal(page.button.textContent, 'Copied');
  for (const timer of page.timers.values()) timer();
  assert.equal(page.button.textContent, 'Copy JSON');
});

test('clipboard denial displays a notification without extra panel content', async () => {
  const page = setup({ blocked: true });
  await page.button.click();
  assert.equal(page.errors.length, 1);
  assert.match(page.errors[0][0], /Could not copy JSON/);
  assert.equal(page.root.children.length, 2);
  assert.equal(page.button.textContent, 'Copy JSON');
});

test('old activity data cannot be copied after selection changes', async () => {
  const page = setup();
  page.selectActivity('8');
  await page.button.click();
  assert.equal(page.copied.length, 0);
  assert.equal(page.button.disabled, true);
});

test('missing, malformed, and pending query data disable the copy button', () => {
  for (const options of [{ raw: null }, { raw: 'invalid JSON' }, { state: 'Loading' }, { state: 'Error' }]) {
    const page = setup(options);
    assert.equal(page.button.disabled, true);
  }
});

test('refresh and disposal remove old controls and confirmation timers', async () => {
  const page = setup();
  await page.button.click();
  const refreshed = page.run();
  assert.equal(page.host.children.length, 1);
  page.result.unsubscribe();
  assert.equal(page.timers.size, 0);
  assert.equal(page.host.children.length, 1);
  refreshed.unsubscribe();
  assert.equal(page.host.children.length, 0);
});
