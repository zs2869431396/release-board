'use strict';

const { app, BrowserWindow, dialog, ipcMain, Menu, nativeTheme, screen, shell, Tray } = require('electron');
const { spawn, execFile } = require('node:child_process');
const fs = require('node:fs');
const { randomBytes } = require('node:crypto');
const updateKey = randomBytes(32).toString('hex');
const net = require('node:net');
const path = require('node:path');
const { setTimeout: delay } = require('node:timers/promises');
const { dataDirectory, readSettings, windowState, MIN_WIDTH, MIN_HEIGHT } = require('./settings');

const backendDir = app.isPackaged ? path.join(process.resourcesPath, 'backend') : path.resolve(__dirname, '..');
const icon = path.join(backendDir, 'assets', 'app.ico');
const testInstance = process.env.RELEASE_BOARD_ALLOW_MULTI === '1';
let win, tray, backend;
let isQuitting = false;
let stopping = false;

function probe(port) {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.once('error', reject);
    server.listen(port, '127.0.0.1', () => {
      const selected = server.address().port;
      server.close(() => resolve(selected));
    });
  });
}

async function availablePort(port) {
  try {
    return await probe(port);
  } catch (error) {
    if (error.code !== 'EADDRINUSE' && error.code !== 'EACCES') throw error;
    return probe(0);
  }
}

function alive(child) {
  return child?.pid && child.exitCode === null && child.signalCode === null;
}

async function startBackend(dir) {
  const bundled = path.join(app.isPackaged ? process.resourcesPath : backendDir, 'runtime', 'python', 'python.exe');
  const python = app.isPackaged || fs.existsSync(bundled) ? bundled : 'python.exe';
  const { port: configured } = readSettings(path.join(dir, 'config.json'));
  const port = await availablePort(Number.isInteger(configured) && configured > 0 && configured <= 65535
    ? configured : 18420);
  if (isQuitting) return;
  const origin = 'http://127.0.0.1:' + port;
  const env = {
    ...process.env, RELEASE_BOARD_DATA_DIR: dir, RELEASE_BOARD_PORT: String(port),
    PYTHONUTF8: '1', PYTHONDONTWRITEBYTECODE: '1'
  };
  delete env.ELECTRON_RUN_AS_NODE;
  env.RELEASE_BOARD_UPDATE_KEY = updateKey;
  env.RELEASE_BOARD_APP_EXE = app.isPackaged && process.platform === 'win32' ? process.execPath : '';
  const child = backend = spawn(python, [path.join(backendDir, 'server.py')], {
    cwd: backendDir, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'], env
  });
  // Drain both pipes even while the window is in the tray. Never log private request URLs.
  child.stdout.resume();
  child.stderr.resume();
  let failed = false;
  child.on('error', () => { failed = true; });
  const deadline = Date.now() + 12000;
  while (!isQuitting && !failed && alive(child) && Date.now() < deadline) {
    try {
      const response = await fetch(origin + '/api/health', {
        redirect: 'error', signal: AbortSignal.timeout(Math.min(1000, deadline - Date.now()))
      });
      // A different service could have taken the port between the probe and Python's bind.
      if (response.status === 200 && (await response.json()).pid === child.pid && alive(child)) {
        child.once('exit', () => {
          if (!isQuitting) fail('本地服务意外停止。请重新打开 Release Board。');
        });
        return origin;
      }
    } catch {
      // Python is still starting.
    }
    await delay(100);
  }
  if (!isQuitting) throw new Error('Backend unavailable');
}

function stopBackend(event) {
  isQuitting = true;
  if (!alive(backend)) return;
  event.preventDefault();
  if (stopping) return;
  stopping = true;
  const child = backend;
  const timer = setTimeout(() => {
    if (process.platform === 'win32' && alive(child)) {
      execFile('taskkill.exe', ['/PID', String(child.pid), '/T', '/F'], { windowsHide: true });
    }
  }, 1500);
  child.once('exit', () => {
    clearTimeout(timer);
    app.quit();
  });
  child.kill();
}

function showWindow() {
  if (!win || win.isDestroyed()) return;
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
}

function setupTray() {
  tray = new Tray(icon);
  tray.setToolTip('Release Board · 发布看板');
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: '打开 Release Board', click: showWindow },
    { label: '退出', click: () => app.quit() }
  ]));
  tray.on('click', () => {
    if (win.isVisible() && !win.isMinimized()) win.hide();
    else showWindow();
  });
}

async function openExternal(value) {
  if (typeof value !== 'string' || !URL.canParse(value)) return false;
  const url = new URL(value);
  if (url.protocol !== 'https:' && url.protocol !== 'http:') return false;
  await shell.openExternal(url.href);
  return true;
}

function setupBridge(origin) {
  const contents = win.webContents;
  const isLocal = url => url.startsWith(origin + '/');
  const guard = event => {
    if (!isLocal(event.url)) event.preventDefault();
  };
  contents.on('will-navigate', guard);
  contents.on('will-redirect', guard);
  contents.setWindowOpenHandler(({ url }) => {
    openExternal(url).catch(() => {});
    return { action: 'deny' };
  });

  function handle(channel, handler) {
    ipcMain.handle(channel, (event, ...args) => {
      if (event.sender !== contents || event.senderFrame !== contents.mainFrame || !isLocal(event.senderFrame.url)) {
        throw new Error('只允许本地看板调用桌面功能。');
      }
      return handler(...args);
    });
  }
  handle('window:minimize', () => win.minimize());
  handle('window:toggleMaximize', () => win.isMaximized() ? win.unmaximize() : win.maximize());
  handle('window:close', () => win.close());
  handle('window:isMaximized', () => win.isMaximized());
  handle('dialog:pickDirectory', async defaultPath => {
    const options = { title: '选择本地项目文件夹', properties: ['openDirectory'] };
    if (typeof defaultPath === 'string' && path.isAbsolute(defaultPath)) options.defaultPath = defaultPath;
    const result = await dialog.showOpenDialog(win, options);
    return result.canceled ? null : result.filePaths[0];
  });
  handle('shell:openExternal', openExternal);
  handle('app:installUpdate', async () => {
    if (!app.isPackaged || !alive(backend)) throw new Error('请使用已安装的桌面版更新。');
    const response = await fetch(origin + '/api/app/update-install', {
      method: 'POST', redirect: 'error', body: '{}',
      headers: { 'Content-Type': 'application/json', 'X-Board-Update': updateKey }
    });
    const result = await response.json();
    if (!response.ok || !result.ok) throw new Error(result.error || '更新失败。');
    app.quit();
    return true;
  });
  handle('app:getInfo', () => ({ name: app.getName(), version: app.getVersion(), electron: process.versions.electron }));
}

async function capture(png) {
  await delay(1200);
  const info = await win.webContents.executeJavaScript(`
    (async () => {
      const { scrollHeight, clientHeight, scrollWidth, clientWidth } = document.documentElement;
      const bridge = window.releaseBoardDesktop;
      const panels = document.querySelectorAll('.app-shell, .main, #content, #onboarding, #welcomeLocal, #connectForm');
      return {
        scrollHeight, clientHeight, scrollWidth, clientWidth,
        contentFits: [...panels].every(el => !el.getClientRects().length ||
          (el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight)),
        isElectron: bridge?.isElectron,
        electron: (await bridge?.getInfo())?.electron,
        onboarding: !!document.querySelector('#welcomeLocal')?.getClientRects().length,
        workspace: !!document.querySelector('.reqOverview')?.getClientRects().length
      };
    })()
  `);
  const image = await win.webContents.capturePage();
  fs.mkdirSync(path.dirname(png), { recursive: true });
  fs.writeFileSync(png, image.toPNG());
  fs.writeFileSync(png + '.json', JSON.stringify(info, null, 2));
  app.quit();
}

async function createWindow(dir, origin) {
  const stateFile = path.join(dir, 'window-state.json');
  const { maximized, ...bounds } = windowState(readSettings(stateFile), screen.getAllDisplays(),
    screen.getPrimaryDisplay(), process.env.RELEASE_BOARD_WINDOW_SIZE);
  win = new BrowserWindow({
    ...bounds, minWidth: MIN_WIDTH, minHeight: MIN_HEIGHT, frame: false, show: false, icon,
    backgroundColor: nativeTheme.shouldUseDarkColors ? '#181a21' : '#ffffff',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'), contextIsolation: true, nodeIntegration: false, sandbox: true
    }
  });
  setupBridge(origin);
  setupTray();
  let saveTimer;
  function saveBounds() {
    clearTimeout(saveTimer);
    if (win.isDestroyed()) return;
    try {
      fs.writeFileSync(stateFile, JSON.stringify({ ...win.getNormalBounds(), maximized: win.isMaximized() }));
    } catch {
      // Failure to save window preferences must not prevent quitting.
    }
  }
  function scheduleSave() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(saveBounds, 300);
  }
  win.on('move', scheduleSave);
  win.on('resize', scheduleSave);
  for (const event of ['maximize', 'unmaximize']) {
    win.on(event, () => {
      win.webContents.send('window:maximized', win.isMaximized());
      scheduleSave();
    });
  }
  win.on('close', event => {
    saveBounds();
    if (!isQuitting && process.env.RELEASE_BOARD_CLOSE_QUITS !== '1') {
      event.preventDefault();
      win.hide();
    }
  });
  win.once('ready-to-show', () => {
    if (maximized) win.maximize();
    win.show();
  });
  const png = process.env.RELEASE_BOARD_CAPTURE_PNG;
  if (png) win.webContents.once('did-finish-load', () => {
    capture(png).catch(() => fail('无法保存窗口截图，请检查输出目录。'));
  });
  await win.loadURL(origin + '/');
}

function fail(message) {
  if (isQuitting) return;
  dialog.showErrorBox('Release Board · 发布看板', message);
  app.quit();
}

async function start() {
  if (process.env.RELEASE_BOARD_CAPTURE_PNG && process.env.RELEASE_BOARD_WINDOW_SIZE) {
    // Capture one physical pixel per requested DIP, independent of Windows display scaling.
    app.commandLine.appendSwitch('force-device-scale-factor', '1');
  }
  if (testInstance && process.env.RELEASE_BOARD_DATA_DIR) {
    // Parallel tests must not share Chromium storage or touch a user's existing profile.
    const profile = path.resolve(process.env.RELEASE_BOARD_DATA_DIR, 'browser');
    fs.mkdirSync(profile, { recursive: true });
    app.setPath('userData', profile);
  }
  app.setAppUserModelId('io.github.releaseboard.desktop');
  await app.whenReady();
  const dir = dataDirectory(app);
  fs.mkdirSync(dir, { recursive: true });
  const origin = await startBackend(dir);
  if (!isQuitting) await createWindow(dir, origin);
}

if (!testInstance && !app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', showWindow);
  app.on('before-quit', stopBackend);
  app.on('will-quit', stopBackend);
  app.on('window-all-closed', () => app.quit());
  start().catch(() => fail('无法启动本地看板。请检查数据目录权限、配置文件和内置 Python 是否完整，然后重试。'));
}
