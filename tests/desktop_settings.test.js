'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');
const { dataDirectory, readSettings, windowState } = require('../desktop/settings');

test('explicit data directories and source launches bypass migration', () => {
  const app = { isPackaged: true, getPath: () => assert.fail('Unexpected profile access') };
  assert.equal(dataDirectory(app, { RELEASE_BOARD_DATA_DIR: 'custom' }), path.resolve('custom'));
  assert.equal(dataDirectory({ isPackaged: false }, {}), path.resolve(__dirname, '..'));
});

test('resume an interrupted migration without overwriting current or legacy data', t => {
  const root = fs.mkdtempSync(path.resolve(__dirname, '../.release-test-migration-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const env = { LOCALAPPDATA: root };
  const legacy = path.join(root, 'Release-Board');
  const profile = path.join(root, 'Release Board');
  const app = { isPackaged: true, getPath: () => profile };
  const state = path.join('data', 'sample', 'state.json');
  for (const dir of [legacy, profile]) fs.mkdirSync(path.dirname(path.join(dir, state)), { recursive: true });
  fs.writeFileSync(path.join(legacy, 'config.json'), '\uFEFF{"port":18421}');
  fs.writeFileSync(path.join(legacy, state), 'legacy');
  fs.writeFileSync(path.join(legacy, 'data', 'other.json'), 'copy');
  fs.writeFileSync(path.join(profile, state), 'local');
  assert.equal(dataDirectory(app, env), profile);
  assert.equal(readSettings(path.join(profile, 'config.json')).port, 18421);
  assert.equal(fs.readFileSync(path.join(legacy, state), 'utf8'), 'legacy');
  assert.equal(fs.readFileSync(path.join(profile, state), 'utf8'), 'local');
  assert.equal(fs.readFileSync(path.join(profile, 'data', 'other.json'), 'utf8'), 'copy');
  fs.writeFileSync(path.join(profile, 'config.json'), '{}');
  fs.writeFileSync(path.join(legacy, 'data', 'new.json'), 'later');
  dataDirectory(app, env);
  assert.deepEqual(readSettings(path.join(profile, 'config.json')), {});
  assert.equal(fs.existsSync(path.join(profile, 'data', 'new.json')), false);
});

test('the update bridge exposes no renderer-supplied path or command', async () => {
  const script = fs.readFileSync(path.join(__dirname, '../desktop/preload.js'), 'utf8');
  let bridge;
  const calls = [];
  const electron = {
    contextBridge: { exposeInMainWorld: (name, value) => {
      assert.equal(name, 'releaseBoardDesktop');
      bridge = value;
    } },
    ipcRenderer: { invoke: async (...args) => { calls.push(args); return true; } }
  };
  vm.runInNewContext(script, { require: name => {
    assert.equal(name, 'electron');
    return electron;
  } });
  assert.equal(await bridge.installUpdate('ignore.exe', '/unsafe'), true);
  assert.deepEqual(calls, [['app:installUpdate']]);
});

const primary = { workArea: { x: 0, y: 0, width: 1600, height: 1000 } };
const left = { workArea: { x: -1024, y: 40, width: 1024, height: 680 } };
const restore = (saved, size) => windowState(saved, [left, primary], primary, size);

test('restore normal bounds entirely inside the target work area on another display', () => {
  assert.deepEqual(restore({ x: -100, y: 150, width: 1600, height: 800, maximized: true }),
    { x: -1024, y: 40, width: 1024, height: 680, maximized: true });
});

test('center disconnected or invalid bounds and honor a deterministic capture size', () => {
  const saved = { x: 3000, y: 0, width: -5, height: 'bad', maximized: true };
  assert.deepEqual(restore(saved), { x: 220, y: 120, width: 1160, height: 760, maximized: true });
  assert.deepEqual(restore(saved, '860x560'), { x: 370, y: 220, width: 860, height: 560, maximized: false });
  assert.deepEqual(restore({}, '800x1200'), { x: 370, y: 0, width: 860, height: 1000, maximized: false });
});
