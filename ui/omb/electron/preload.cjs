// contextIsolation stays on: the renderer sees only window.ogb, never Node or ipcRenderer.
const { contextBridge, ipcRenderer, webUtils } = require("electron");

/** Unified IPC error handling: Electron wraps main-process throws in
 * "Error invoking remote method '<channel>': Error: <msg>".
 * Strip that envelope so the UI shows the real message, and normalize non-Error rejections. */
function invoke(channel, ...args) {
  return ipcRenderer.invoke(channel, ...args).catch((error) => {
    const raw = String(error?.message ?? error);
    const message = raw.replace(/^Error invoking remote method '[^']*':\s*(?:Error:\s*)?/, "");
    throw new Error(message);
  });
}

// Sandboxed preloads get Electron's restricted `require`, which cannot load sibling CommonJS files.
const desktopRemoteClient = process.argv.includes("--openmausbot-remote-client");

let pendingPackageInstallUrl = null;
const packageInstallListeners = new Set();
ipcRenderer.on("package:install", (_event, url) => {
  if (typeof url !== "string") return;
  pendingPackageInstallUrl = url;
  for (const listener of packageInstallListeners) listener(url);
});

let pendingChatLink = null;
const chatLinkListeners = new Set();
ipcRenderer.on("chat:open", (_event, link) => {
  if (typeof link !== "string") return;
  if (!chatLinkListeners.size) {
    pendingChatLink = link;
    return;
  }
  for (const listener of chatLinkListeners) listener(link);
});

// Only fixed actions are retained, never a destination supplied by a renderer.
const FIXED_SETTINGS_ACTIONS = new Set(["organization", "cloud", "cloud-settings", "cloud-add", "cloud-add-howto"]);
let pendingSettingsAction = null;
const appSettingsListeners = new Set();
ipcRenderer.on("app:open-settings", (_event, section) => {
  const fixedSection = FIXED_SETTINGS_ACTIONS.has(section) ? section : undefined;
  if (fixedSection && !appSettingsListeners.size) pendingSettingsAction = fixedSection;
  if (!appSettingsListeners.size) return;
  pendingSettingsAction = null;
  for (const listener of appSettingsListeners) listener(fixedSection);
});

// The full bridge goes only to the local server's UI; a remote page gets the safe subset, and main enforces the same rule.
const localOrigin = process.argv.find((arg) => arg.startsWith("--omb-local-origin="))?.slice("--omb-local-origin=".length) ?? null;
const isLocalPage = !localOrigin || location.origin === localOrigin;
const savedServer = id => isLocalPage && typeof id === "string" && /^[\w-]{1,64}$/.test(id) ? [id] : [];
const REMOTE_SAFE = new Set(["platform", "getCapabilities", "onCapabilitiesChanged", "applySkin", "setUnreadCount", "permStatus", "workspaces", "cloudMove", "cloudLending", "cloudPlan", "cloudSendPage", "desktopNotices", "desktopAnalytics"]);
function updaterOffered() {
  try { return ipcRenderer.sendSync("update:offered") === true; } catch { return false; }
}
function savedAnalyticsChoice() {
  try { const saved = ipcRenderer.sendSync("desktop-analytics:read"); return typeof saved === "boolean" ? saved : null; } catch { return null; }
}
let analyticsChoice;
const remoteKeys = isLocalPage ? REMOTE_SAFE : new Set([...REMOTE_SAFE, ...(updaterOffered() ? ["updater"] : [])]);

// Keep in parity with shared/workspace-backup-client.ts (a sandboxed preload cannot import it).
const COMPANY_BACKUP_CLIENT_KEYS = [
  "omb-drafts", "omb-draft-attachments", "omb-draft-send-ids", "omb-draft-channel-modes",
  "omb-skin", "omb-show-threads", "omb-show-run-card", "omb-send-key", "omb-color-user-bubbles", "omb-chat-width", "openmausbot.sidebarDensity",
  "openmausbot.sidebarToolsLayout",
  "openmausbot.sidebarCollapsedSections.v1", "openmausbot.sidebarSectionOrder.v1",
  "omb-analytics-opt-out", "openmausbot.remote-voice.v1",
];
if (isLocalPage && !desktopRemoteClient && process.argv.includes("--omb-company-desktop=1")) {
  ipcRenderer.on("company-backups:collect-client-state", (_event, request) => {
    if (!request || typeof request.requestId !== "string" || !/^[a-f0-9-]{36}$/.test(request.requestId)) return;
    try {
      // Check the origin again; a later navigation must not export remote data.
      if (!localOrigin || location.origin !== localOrigin) throw new Error("Not the local workspace");
      const clientState = {};
      for (const key of COMPANY_BACKUP_CLIENT_KEYS) {
        const value = localStorage.getItem(key);
        if (value !== null) clientState[key] = value;
      }
      if (new TextEncoder().encode(JSON.stringify(clientState)).byteLength > 2 * 1024 ** 2) throw new Error("Browser state too large");
      ipcRenderer.send("company-backups:client-state", { requestId: request.requestId, clientState });
    } catch {
      ipcRenderer.send("company-backups:client-state", { requestId: request.requestId, unavailable: true });
    }
  });
}

const bridge = {
  platform: process.platform,
  // Safe on a cloud page: the person chooses in a native menu; no direct switching, saved-list reads, host files or secrets.
  workspaces: {
    state: () => invoke("workspaces:state"),
    menu: (options) => invoke("workspaces:menu", ...(options?.from === "howto" ? ["howto"] : [])),
  },
  getCapabilities: () => invoke("desktop:capabilities"),
  onCapabilitiesChanged: (cb) => {
    const handler = (_event, capabilities) => cb(capabilities);
    ipcRenderer.on("desktop:capabilities-changed", handler);
    return () => ipcRenderer.removeListener("desktop:capabilities-changed", handler);
  },
  /** The bearer stays in the main process and is never returned over this bridge. */
  remoteClient: {
    active: desktopRemoteClient,
    state: () => invoke("desktop-remote:state"),
    pair: (endpoint, code) => invoke("desktop-remote:pair", endpoint, code),
    disconnect: () => invoke("desktop-remote:disconnect"),
  },
  companion: {
    state: () => invoke("companion:state"),
    start: () => invoke("companion:start"),
    stop: () => invoke("companion:stop"),
    keepAwake: (enabled) => invoke("companion:keep-awake", enabled),
    refreshTailscale: () => invoke("companion:refresh-tailscale"),
    pairing: (open, expectedToken) => invoke("companion:pairing", open, expectedToken),
    cloudDesktop: (deviceId, allowed) => invoke("companion:cloud-desktop", deviceId, allowed),
    browserControl: (deviceId, allowed) => invoke("companion:browser-control", deviceId, allowed),
    revoke: (deviceId) => invoke("companion:revoke", deviceId),
  },
  routines: {
    wakeState: () => invoke("routines:wake-state"),
    keepAwake: (enabled) => invoke("routines:keep-awake", enabled),
  },
  /** Secrets stay in the main process; the renderer sees only status and narrow actions. */
  companionAccount: {
    state: () => invoke("companion-account:state"),
    requestCode: (email) => invoke("companion-account:request-code", email),
    verifyCode: (email, code) => invoke("companion-account:verify-code", email, code),
    retry: () => invoke("companion-account:retry"),
    prepare: () => invoke("companion-account:prepare"),
    signOut: () => invoke("companion-account:sign-out"),
  },
  /** Full/Custom never go through the loopback API, only the embedded server's private utilityProcess port. */
  approvals: {
    setMode: (botId, mode, options) => invoke("approvals:set-trusted-mode", botId, mode, options),
  },
  localControl: {
    status: () => invoke("cua:linux-status"),
    enable: () => invoke("cua:linux-enable"),
    disable: () => invoke("cua:linux-disable"),
    retry: () => invoke("cua:linux-retry"),
  },
  /** Arms exactly one display-media request from the current renderer frame. */
  beginScreenPreviewIntent: () => ipcRenderer.sendSync("screen:preview-intent"),
  screenFrame: () => invoke("screen:frame"),
  /** Physical USB devices only; network ADB is deliberately excluded. */
  androidDevice: {
    status: () => invoke("android-device:status"),
    frame: (serial) => invoke("android-device:frame", serial),
    input: (serial, payload) =>
      invoke("android-device:input", serial, payload).then(() => undefined),
  },
  speechStart: (options) => invoke("speech:start", options),
  speechStop: () => invoke("speech:stop"),
  speechFinish: () => invoke("speech:finish"),
  onSpeechTranscript: (cb) => {
    const handler = (_event, line) => cb(line);
    ipcRenderer.on("speech:transcript", handler);
    return () => ipcRenderer.removeListener("speech:transcript", handler);
  },
  onSpeechEnd: (cb) => {
    const handler = (_event, info) => cb(info);
    ipcRenderer.on("speech:end", handler);
    return () => ipcRenderer.removeListener("speech:end", handler);
  },
  onOpenAppSettings: (cb) => {
    appSettingsListeners.add(cb);
    queueMicrotask(() => {
      const section = pendingSettingsAction;
      if (!section || !appSettingsListeners.size) return;
      pendingSettingsAction = null;
      for (const listener of appSettingsListeners) listener(section);
    });
    return () => appSettingsListeners.delete(cb);
  },
  /** Electron 32 removed File.path, and only the preload can ask. */
  getPathForFile: (file) => {
    try {
      return webUtils.getPathForFile(file);
    } catch {
      return "";
    }
  },
  /** No screen field: macOS 15+ caches that status per process, so it would lie after a grant. */
  permStatus: () => invoke("perm:status"),
  permRequestMic: () => invoke("perm:request-mic"),
  permOpenSettings: (pane) => invoke("perm:open-settings", pane),
  relaunch: () => invoke("desktop:relaunch"),

  openInstallTerminal: (command) => invoke("engine:open-terminal", command),
  copyText: (text) => invoke("clipboard:write-text", text),
  /** Unlike window.open, this still works after an asynchronous API request. */
  openExternal: (url) => invoke("desktop:open-external", url),
  applySkin: (skin) => invoke("desktop:skin", skin),
  windowControls: {
    minimize: () => invoke("window:minimize"),
    toggleMaximize: () => invoke("window:toggle-maximize"),
    close: () => invoke("window:close"),
    state: () => invoke("window:state"),
    onMaximizedChanged: (cb) => {
      const handler = (_event, maximized) => cb(maximized);
      ipcRenderer.on("window:maximized-changed", handler);
      return () => ipcRenderer.removeListener("window:maximized-changed", handler);
    },
  },
  onPackageInstall: (cb) => {
    packageInstallListeners.add(cb);
    if (pendingPackageInstallUrl) cb(pendingPackageInstallUrl);
    return () => packageInstallListeners.delete(cb);
  },
  onChatLink: (cb) => {
    chatLinkListeners.add(cb);
    if (pendingChatLink) {
      const link = pendingChatLink;
      pendingChatLink = null;
      cb(link);
    }
    return () => chatLinkListeners.delete(cb);
  },
  setUnreadCount: (count) => ipcRenderer.send("desktop:unread-count", count),
  desktopViewer: {
    open: (url, title, contextId) => invoke("desktop-viewer:open", url, title, contextId),
    close: (contextId) => invoke("desktop-viewer:close", contextId),
    currentState: () => invoke("desktop-viewer:state-now"),
    onState: (cb) => {
      const handler = (_event, state) => cb(state);
      ipcRenderer.on("desktop-viewer:state", handler);
      return () => ipcRenderer.removeListener("desktop-viewer:state", handler);
    },
  },
  desktopWorkspace: {
    open: (input) => invoke("desktop-workspace:open", input),
    layout: (items) => invoke("desktop-workspace:layout", items),
    setInteractive: (contextId) => invoke("desktop-workspace:set-interactive", contextId),
    close: (contextId) => invoke("desktop-workspace:close", contextId),
    onState: (cb) => {
      const handler = (_event, state) => cb(state);
      ipcRenderer.on("desktop-workspace:state", handler);
      return () => ipcRenderer.removeListener("desktop-workspace:state", handler);
    },
  },
  pickFolder: (current) => invoke("desktop:pick-folder", current),
  exportDiagnostics: () => invoke("desktop:export-diagnostics"),
  saveFile: (filePath) => invoke("desktop:save-file", filePath),
  revealInFolder: (filePath) => invoke("desktop:reveal-file", filePath),
  // This app's own logs folder (server.log, desktop-crashes.log, updater.log); the page names no path.
  openLogsFolder: () => invoke("desktop:open-logs"),
  setCredential: (name, value) => invoke("credential:set", name, value),

  updater: {
    check: () => invoke("update:check"),
    install: () => isLocalPage || navigator.userActivation?.isActive === true
      ? invoke("update:install") : Promise.reject(new Error("Choose Restart to update.")),
    onState: (cb) => {
      ipcRenderer
        .invoke("update:get-state")
        .then((s) => cb(s))
        .catch(() => {});
      const handler = (_event, s) => cb(s);
      ipcRenderer.on("update:state", handler);
      return () => ipcRenderer.removeListener("update:state", handler);
    },
  },

  /** A remote page may read the list but never change where this window goes. */
  environments: {
    state: () => invoke("environments:state"),
    switch: (id) => invoke("environments:switch", id),
    addFromLink: (link, name) => invoke("environments:add-from-link", link, name),
    create: (name, dataDir) => invoke("environments:create", name, dataDir),
    pickDir: () => invoke("environments:pick-dir"),
    forget: (id, purge) => invoke("environments:forget", id, purge === true),
    onOpenSettings: (cb) => {
      const handler = (_event, computerId, panel) => cb(computerId, panel === "copy" ? "copy" : undefined);
      ipcRenderer.on("workspaces:open-settings", handler);
      return () => ipcRenderer.removeListener("workspaces:open-settings", handler);
    },
  },
  cloudAccount: process.argv.includes("--omb-company-desktop=1") ? {
    state: () => invoke("cloud-account:state"),
    begin: () => invoke("cloud-account:begin"),
    signInAgain: () => invoke("cloud-account:signInAgain"),
    reopen: () => invoke("cloud-account:reopen"),
    cancel: () => invoke("cloud-account:cancel"),
    refresh: () => invoke("cloud-account:refresh"),
    signOut: () => invoke("cloud-account:signOut"),
    openDashboard: () => invoke("cloud-account:openDashboard"),
    offer: () => invoke("cloud-account:offer"),
    checkout: (plan, source) => invoke("cloud-account:checkout", String(plan), String(source)),
    // The buying sheet: plain text in, outcomes out; the attempt, the token and the checkout page stay in main.
    signInStart: email => invoke("cloud-account:signInStart", String(email)),
    signInVerify: code => invoke("cloud-account:signInVerify", String(code)),
    signInCancel: () => invoke("cloud-account:signInCancel"),
    reopenCheckout: (plan, source) => invoke("cloud-account:reopenCheckout", String(plan), String(source)),
    copyCheckoutLink: () => invoke("cloud-account:copyCheckoutLink"),
    interest: () => invoke("cloud-account:interest"),
    look: () => invoke("cloud-account:look"),
    setLook: (name, color) => invoke("cloud-account:setLook", String(name), String(color)),
    sheet: open => invoke("cloud-account:sheet", open === true),
    readySeen: () => invoke("cloud-account:readySeen"),
    connectHome: () => invoke("cloud-account:connectHome"),
    connectHomeForPhone: () => invoke("cloud-account:connectHomeForPhone"),
    onState: cb => {
      const handler = (_event, state) => cb(state);
      ipcRenderer.on("cloud-account:state-changed", handler);
      return () => ipcRenderer.removeListener("cloud-account:state-changed", handler);
    },
    lending: {
      state: () => invoke("lending:state"),
      chooseFolder: () => invoke("lending:folder"),
      save: input => invoke("lending:save", input),
      stop: () => invoke("lending:stop"),
    },
    files: {
      state: () => invoke("files:state"),
      pickFolder: () => invoke("files:pick"),
      checkFolders: paths => invoke("files:check", paths),
      share: token => invoke("files:share", token),
      stopSharing: folderId => invoke("files:stop", folderId),
      answerDeletes: (folderId, remove) => invoke("files:deletes", folderId, remove),
      locate: folderId => invoke("files:locate", folderId),
      setOutputs: enabled => invoke("files:outputs", enabled),
      open: target => invoke("files:open", target),
      moreSpace: () => invoke("files:more-space"),
      onState: cb => {
        const handler = (_event, state) => cb(state);
        ipcRenderer.on("files:state-changed", handler);
        return () => ipcRenderer.removeListener("files:state-changed", handler);
      },
    },
  } : undefined,
  cloudMove: process.argv.includes("--omb-company-desktop=1") ? {
    state: id => invoke("cloud-move:state", ...savedServer(id)),
    start: id => isLocalPage ? invoke("cloud-move:start", ...savedServer(id))
      : navigator.userActivation?.isActive === true ? invoke("cloud-move:start") : Promise.reject(new Error("Choose Copy to start copying.")),
    cancel: () => invoke("cloud-move:cancel"),
    restorePrevious: id => invoke("cloud-move:restore-previous", ...savedServer(id)),
    bring: id => isLocalPage ? invoke("cloud-move:bring", ...savedServer(id)) : Promise.reject(new Error("Bring newer chats from this computer's Settings.")),
    dismiss: id => invoke("cloud-move:dismiss", ...savedServer(id)),
    onState: cb => {
      const handler = (_event, state) => cb(state);
      ipcRenderer.on("cloud-move:state-changed", handler);
      return () => ipcRenderer.removeListener("cloud-move:state-changed", handler);
    },
  } : undefined,
  cloudLending: process.argv.includes("--omb-company-desktop=1") ? {
    open: () => invoke("cloud-lending:open"),
  } : undefined,
  // This computer's Settings only (never a remote page): what of Logins My Cloud has, and Also use on My Cloud.
  cloudLogins: process.argv.includes("--omb-company-desktop=1") && isLocalPage ? {
    state: () => invoke("cloud-logins:state"),
    send: what => invoke("cloud-logins:send", what?.kind === "login" ? { kind: "login", id: String(what.id) } : { kind: "1password" }),
  } : undefined,
  // This computer's Settings → MausBot Cloud: the comparison, Send everything and the switches.
  cloudSend: process.argv.includes("--omb-company-desktop=1") && isLocalPage ? {
    state: () => invoke("cloud-send:state"),
    refresh: () => invoke("cloud-send:refresh"),
    send: options => invoke("cloud-send:send", {
      keys: Array.isArray(options?.keys) ? options.keys.map(String) : undefined,
      force: Array.isArray(options?.force) ? options.force.map(String) : undefined,
    }),
    setAuto: on => invoke("cloud-send:auto", on === true),
    setItem: (key, on) => invoke("cloud-send:item", String(key), on === true),
    onState: cb => {
      const handler = (_event, state) => cb(state);
      ipcRenderer.on("cloud-send:state-changed", handler);
      return () => ipcRenderer.removeListener("cloud-send:state-changed", handler);
    },
  } : undefined,
  // My Cloud's own page: what this computer has waiting, and Bring them over from the person's click.
  cloudSendPage: process.argv.includes("--omb-company-desktop=1") ? {
    notice: () => invoke("cloud-send:notice"),
    send: () => isLocalPage || navigator.userActivation?.isActive === true
      ? invoke("cloud-send:page-send") : Promise.reject(new Error("Choose Bring them over to send.")),
    dismiss: signature => invoke("cloud-send:dismiss", String(signature)),
    onNotice: cb => {
      const handler = (_event, notice) => cb(notice);
      ipcRenderer.on("cloud-send:notice-changed", handler);
      return () => ipcRenderer.removeListener("cloud-send:notice-changed", handler);
    },
  } : undefined,
  cloudPlan: process.argv.includes("--omb-company-desktop=1") ? {
    state: () => invoke("cloud-plan:state"),
    manage: () => isLocalPage || navigator.userActivation?.isActive === true
      ? invoke("cloud-plan:manage") : Promise.reject(new Error("Choose Manage to open your Plan page.")),
    useThisComputer: () => isLocalPage || navigator.userActivation?.isActive === true
      ? invoke("cloud-plan:local") : Promise.reject(new Error("Choose Use this computer to switch.")),
    noticeSeen: () => invoke("cloud-plan:notice-seen"),
  } : undefined,
  organization: process.argv.includes("--omb-company-desktop=1") ? {
    settingsOpened: () => invoke("organization:settings-opened"),
    state: () => invoke("organization:state"),
    begin: input => invoke("organization:begin", input),
    reopen: () => invoke("organization:reopen"),
    cancelEnrollment: () => invoke("organization:cancel"),
    refresh: () => invoke("organization:refresh"),
    disconnect: () => invoke("organization:disconnect"),
    onState: cb => {
      const handler = (_event, state) => cb(state);
      ipcRenderer.on("organization:state-changed", handler);
      return () => ipcRenderer.removeListener("organization:state-changed", handler);
    },
  } : undefined,
  companyBackups: process.argv.includes("--omb-company-desktop=1") ? {
    state: () => invoke("company-backups:state"),
    list: () => invoke("company-backups:list"),
    create: input => invoke("company-backups:create", input),
    configureSchedule: input => invoke("company-backups:configure-schedule", input),
    prepareRestore: input => invoke("company-backups:preview", input),
    restore: input => invoke("company-backups:restore", input),
    delete: input => invoke("company-backups:delete", input),
    cancel: () => invoke("company-backups:cancel"),
    onState: cb => {
      const handler = (_event, state) => cb(state);
      ipcRenderer.on("company-backups:state-changed", handler);
      return () => ipcRenderer.removeListener("company-backups:state-changed", handler);
    },
  } : undefined,
  computerSharing: {
    state: id => invoke("sharing:state", id),
    chooseFolder: () => invoke("sharing:folder"),
    save: (id, grant) => invoke("sharing:save", id, grant),
    revoke: id => invoke("sharing:revoke", id),
    activity: id => invoke("sharing:activity", id),
  },
  confirm: message => invoke("dialog:confirm", message),
  desktopNotices: {
    state: () => invoke("desktop-notices:state"),
    seen: id => invoke("desktop-notices:seen", String(id)),
    shown: id => invoke("desktop-notices:shown", String(id)),
    thisComputer: intent => isLocalPage || navigator.userActivation?.isActive !== true ? Promise.reject(new Error("Choose Continue on this computer to switch."))
      : intent === "manage" || intent === "cloud-pro" ? invoke("desktop-notices:this-computer", intent) : Promise.reject(new Error("The popup hands over only its own click.")),
  },
  desktopAnalytics: {
    enabled: () => {
      if (analyticsChoice === undefined) analyticsChoice = savedAnalyticsChoice();
      return analyticsChoice;
    },
    ...(isLocalPage ? { set: enabled => { analyticsChoice = enabled === true; return invoke("desktop-analytics:set", analyticsChoice); } } : {}),
  },
};

contextBridge.exposeInMainWorld(
  "ogb",
  isLocalPage ? bridge : Object.fromEntries(Object.entries(bridge).filter(([key]) => remoteKeys.has(key))),
);
