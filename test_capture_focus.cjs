const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

async function checkFocusCapture() {
  const source = fs.readFileSync('clipping.js', 'utf8');
  const start = source.indexOf('// Measure only the current visit');
  const end = source.indexOf('const $=', start);
  const captureHandler = source.split('\n').find(line => line.startsWith("$('capture').onclick="));
  let now = 0;
  let focused = true;
  let request;
  const events = {};
  const button = {};
  const context = {
    document: { hidden: false, hasFocus: () => focused, addEventListener: (name, fn) => events[name] = fn },
    window: { addEventListener: (name, fn) => events[name] = fn },
    performance: { now: () => now },
    location: { hash: '' },
    $: () => button,
    api: async (path, data) => { request = { path, data }; return { id: 'capture' }; },
    refresh: async () => {},
    toast: () => {},
  };
  vm.createContext(context);
  vm.runInContext(source.slice(start, end) + '\nlet focusId;\n' + captureHandler, context);
  now = 4000;
  focused = false;
  events.blur();
  now = 10000;
  focused = true;
  events.focus();
  now = 14500;
  await button.onclick({ currentTarget: button });
  assert.equal(request.path, 'capture');
  assert.equal(request.data.exclude_tail, 5.5);
  now = 15000;
  events.focus(); // Duplicate focus notifications must preserve the original transition.
  now = 16000;
  await button.onclick({ currentTarget: button });
  assert.equal(request.data.exclude_tail, 7);
  context.document.hidden = true;
  events.visibilitychange();
  now = 20000;
  context.document.hidden = false;
  events.visibilitychange();
  now = 22000;
  await button.onclick({ currentTarget: button });
  assert.equal(request.data.exclude_tail, 3);
  console.log('Capture focus transitions passed.');
}
checkFocusCapture().catch(error => { console.error(error); process.exitCode = 1; });
