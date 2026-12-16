'use strict';

const fs = require('node:fs');
const path = require('node:path');

const MIN_WIDTH = 860;
const MIN_HEIGHT = 560;

function dataDirectory(app, env = process.env) {
  const override = env.RELEASE_BOARD_DATA_DIR?.trim();
  if (override) return path.resolve(override);
  if (!app.isPackaged) return path.resolve(__dirname, '..');

  const dir = app.getPath('userData');
  const config = path.join(dir, 'config.json');
  if (!env.LOCALAPPDATA || fs.existsSync(config)) return dir;
  const legacy = path.join(env.LOCALAPPDATA, 'Release-Board');
  const oldConfig = path.join(legacy, 'config.json');
  if (!fs.existsSync(oldConfig) || !fs.lstatSync(oldConfig).isFile()) return dir;

  // Copy config last so an interrupted first launch can resume without replacing newer data.
  fs.mkdirSync(dir, { recursive: true });
  const data = path.join(legacy, 'data');
  if (fs.existsSync(data)) {
    fs.cpSync(data, path.join(dir, 'data'), {
      recursive: true,
      force: false,
      filter: (source, target) => !fs.lstatSync(source).isSymbolicLink()
        && !fs.lstatSync(target, { throwIfNoEntry: false })?.isSymbolicLink()
    });
  }
  fs.copyFileSync(oldConfig, config, fs.constants.COPYFILE_EXCL);
  return dir;
}

function readSettings(file) {
  try {
    return JSON.parse(fs.readFileSync(file, 'utf8').replace(/^\uFEFF/, '')) ?? {};
  } catch {
    // Window state is optional. The backend validates the actual board configuration.
    return {};
  }
}

function windowState(saved, displays, primary, size) {
  const override = /^(\d+)x(\d+)$/i.exec(size || '');
  const { x, y } = saved;
  const target = !override && Number.isSafeInteger(x) && Number.isSafeInteger(y)
    && displays.find(({ workArea: area }) =>
      x >= area.x && x < area.x + area.width && y >= area.y && y < area.y + area.height);
  const area = (target || primary).workArea;
  const dimension = (value, fallback, min, max) =>
    Math.min(max, Math.max(min, Number.isSafeInteger(value) && value > 0 ? value : fallback));
  const width = dimension(override ? Number(override[1]) : saved.width, 1160, MIN_WIDTH, area.width);
  const height = dimension(override ? Number(override[2]) : saved.height, 760, MIN_HEIGHT, area.height);
  return {
    width, height,
    x: target ? Math.min(x, area.x + area.width - width) : area.x + Math.floor((area.width - width) / 2),
    y: target ? Math.min(y, area.y + area.height - height) : area.y + Math.floor((area.height - height) / 2),
    maximized: !override && saved.maximized === true
  };
}

module.exports = { dataDirectory, readSettings, windowState, MIN_WIDTH, MIN_HEIGHT };
