/**
 * 小雷版 M0 入口：OMB 视觉壳（设计 token + 皮肤）+ xiaolei 数据层。
 * 与 OMB 原 App（/src/main.tsx）并存，互不影响。
 */
import { createRoot } from "react-dom/client";
import "../styles.css";
import { setLocale } from "@/lib/i18n";
import { applySkin, readSkin } from "@/lib/skins";
import { hasPriorRun } from "@/lib/prior-run";
import { XlbShell } from "./XlbShell";

setLocale("zh");
document.documentElement.lang = "zh";

// 2026-10-27 loop 批 6: 默认皮对齐 5199 = meadow（OMB DEFAULT_SKIN, "The MausBot look"）。
// 壳首访（无 OMB 痕迹、无壳痕迹）→ meadow；有痕（老 OMB 浏览器 / 壳旧安装选过皮）→ 走共享
// readSkin()（尊重 localStorage omb-skin 或 PRIOR_INSTALL_SKIN）。用户经 SkinPicker 选皮后
// localStorage 有 omb-skin, 从此尊重选择, 不再落回。
try {
  const store = localStorage;
  applySkin(hasPriorRun(store) ? readSkin() : "meadow");
} catch {
  applySkin("meadow");
}

const el = document.getElementById("root");
if (!el) throw new Error("missing #root in index-xlb.html");
createRoot(el).render(<XlbShell />);
