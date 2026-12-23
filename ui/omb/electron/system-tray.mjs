// Retain the Windows notification-area identity across app restarts.
// Per-process unique tray id avoids Windows multi-instance conflicts where
// every window would try to claim the same GUID.
import { randomUUID } from "node:crypto";
const TRAY_ID = randomUUID();

export function createSystemTray({ Tray, Menu, nativeImage, iconPath, getWindow, onQuit }) {
  const tray = new Tray(nativeImage.createFromPath(iconPath).resize({ width: 20, height: 20 }), TRAY_ID);
  let hidden = false;

  const win = () => getWindow();

  const show = () => {
    const w = win();
    if (!w || w.isDestroyed()) return false;
    hidden = false;
    w.setSkipTaskbar(false);
    if (w.isMinimized()) w.restore();
    w.show();
    w.focus();
    return true;
  };

  const hide = () => {
    const w = win();
    if (!w || w.isDestroyed()) return false;
    hidden = true;
    w.setSkipTaskbar(true);
    w.hide();
    return true;
  };

  tray.setToolTip("OpenMaus Bot");
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: "Open OpenMaus Bot", click: show },
    { type: "separator" },
    { label: "Hide Window", click: hide },
    { label: "Quit OpenMaus Bot", click: onQuit },
  ]));
  // click toggles visibility; double-click always restores/shows the window
  tray.on("click", show);
  tray.on("double-click", show);
  return {
    show,
    hide(winArg) { hidden = true; winArg.setSkipTaskbar(true); winArg.hide(); },
    isHidden() { return hidden; },
    windowShown(winArg) { hidden = false; winArg.setSkipTaskbar(false); },
    destroy() { if (!tray.isDestroyed()) tray.destroy(); },
  };
}
