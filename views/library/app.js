"use strict";
const bridge = window.AstrBotPluginPage;
const $ = (id) => document.getElementById(id);
const one = (selector) => document.querySelector(selector);
const icons = {
  archive: "M3 4h18v5H3zM5 9v11h14V9M10 13h4",
  clock: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3 2",
  search: "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0M15 15l6 6",
  image:
    "M5 3h14q2 0 2 2v14q0 2-2 2H5q-2 0-2-2V5q0-2 2-2ZM3 17l6-6 4 4 3-3 5 5M16 8h.01",
  video: "M4 5h10q2 0 2 2v10q0 2-2 2H4q-2 0-2-2V7q0-2 2-2ZM16 10l6-4v12l-6-4",
  audio: "M3 10v4m4-8v12m5-15v18m5-14v10m4-7v4",
  file: "M5 3h9l5 5v13H5zM14 3v5h5",
  refresh:
    "M20 11a8 8 0 0 0-14-4L4 9M4 4v5h5m-5 4a8 8 0 0 0 14 4l2-2m0 5v-5h-5",
  left: "m15 6-6 6 6 6",
  right: "m9 6 6 6-6 6",
  close: "M6 6l12 12M6 18 18 6",
  down: "M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5",
};
function icon(name) {
  return (
    '<svg aria-hidden="true" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="' +
    icons[name] +
    '"/></svg>'
  );
}
document
  .querySelectorAll("[data-icon]")
  .forEach((el) => (el.innerHTML = icon(el.dataset.icon)));
const types = { image: "图片", video: "视频", audio: "音频", file: "文件" };
const statusNames = {
  synced: "已写入记忆",
  retry: "等待重试",
  pending: "待写入",
};
const dialog = one("dialog");
const mib = 1024 * 1024;
let scope = "",
  kind = "",
  page = 1,
  listing,
  searchTimer,
  revision = 0,
  selected = 0,
  preview = 0,
  url;
function size(n) {
  const index = n >= 1024 * mib ? 3 : n >= mib ? 2 : n >= 1024 ? 1 : 0;
  return (
    Number((n / 1024 ** index).toFixed(index === 3 ? 2 : 1)) +
    " " +
    ["B", "KiB", "MiB", "GiB"][index]
  );
}
function date(n, full = false) {
  if (!n) return "时间未知";
  const d = new Date(n * 1000);
  const pad = (x) => String(x).padStart(2, "0");
  return (
    (full ? d.getFullYear() + "-" : "") +
    pad(d.getMonth() + 1) +
    "-" +
    pad(d.getDate()) +
    " " +
    pad(d.getHours()) +
    ":" +
    pad(d.getMinutes())
  );
}
function origin(row) {
  if (row.id.startsWith("part_")) return "回放片段";
  if (row.id.startsWith("media_")) return "原文件";
  return row.status ? "长期记忆" : "近期缓存";
}
function title(row) {
  return (
    row.caption
      .replace(/^(?:会话|工具)视频（[^）]*）：/, "")
      .replace(/^(发图|引用图片|搜图查看|搜图选图|对话中的工具图片)：/, "") ||
    types[row.kind] + " · " + row.id.slice(-8)
  );
}
let queue = [],
  active = 0;
const lazy = new IntersectionObserver(
  (entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      lazy.unobserve(entry.target);
      queue.push(entry.target);
    }
    loadThumbs();
  },
  { rootMargin: "120px" },
);
async function loadThumbs() {
  while (active < 3 && queue.length) {
    const cover = queue.shift();
    if (!cover.isConnected) continue;
    active++;
    try {
      const src = await bridge.apiGet("thumbnail", { id: cover.dataset.id });
      if (cover.isConnected) {
        const image = new Image();
        image.alt = "";
        image.src = src;
        cover.insertBefore(image, cover.lastElementChild);
      }
    } catch {
      // A missing poster still leaves the original accessible.
    } finally {
      active--;
    }
  }
}
function card(row, i) {
  const el = document.createElement("button");
  el.className = "card";
  el.innerHTML =
    '<span class="cover">' +
    icon(row.kind) +
    '<span class="tag">' +
    icon(row.kind) +
    types[row.kind] +
    '</span></span><span class="title"></span><span class="stamp"><span></span><span></span></span>';
  const cover = el.firstElementChild;
  cover.classList.add(row.kind);
  cover.dataset.id = row.id;
  if (["video", "image"].includes(row.kind)) lazy.observe(cover);
  el.querySelector(".title").textContent = title(row);
  el.title = row.caption || row.id;
  el.querySelector(".stamp span").textContent = date(row.created);
  el.querySelector(".stamp span:last-child").textContent = size(row.size);
  el.onclick = () => show(i);
  return el;
}
function empty(title, detail, action) {
  $("empty").hidden = false;
  one("#empty h2").textContent = title;
  one("#empty p").textContent = detail;
  $("reset").hidden = !action;
  $("reset").textContent = action;
}
function setActive() {
  document
    .querySelectorAll("[data-scope]")
    .forEach((el) =>
      el.setAttribute("aria-pressed", el.dataset.scope === scope),
    );
  document
    .querySelectorAll("[data-kind]")
    .forEach((el) => el.setAttribute("aria-pressed", el.dataset.kind === kind));
}
async function load(next = 1) {
  clearTimeout(searchTimer);
  const serial = ++revision;
  page = next;
  const q = $("q").value.trim();
  setActive();
  lazy.disconnect();
  queue = [];
  $("grid").replaceChildren();
  $("total").textContent = "正在读取媒体…";
  $("hint").textContent = "";
  one("footer").hidden = $("empty").hidden = true;
  try {
    const result = await bridge.apiPost("library", { scope, kind, q, page });
    if (serial !== revision) return;
    if (page > result.pages) return load(result.pages);
    listing = result;
    scope = result.scope;
    setActive();
    for (const id of ["saved", "recent"]) $(id).textContent = result[id];
    const ratio = result.used / result.limit;
    $("meter").value = ratio;
    $("used").textContent = size(result.used) + " / " + size(result.limit);
    $("percent").textContent = Number((ratio * 100).toFixed(1)) + "%";
    $("hint").textContent =
      scope === "recent"
        ? "空间不足时自动清理旧缓存"
        : result.pending
          ? result.pending + " 条待写入 LivingMemory"
          : "图片与视频共用存储空间";
    $("total").textContent = "共 " + result.total + " 项";
    $("grid").replaceChildren(...result.items.map(card));
    $("page").textContent = page + " / " + result.pages;
    $("back").disabled = page === 1;
    $("more").disabled = page >= result.pages;
    one("footer").hidden = result.pages < 2;
    if (!result.total) {
      if (kind || q)
        empty("没有匹配的媒体", "换个关键词，或试试其他类型。", "清除筛选");
      else if (scope === "saved")
        empty(
          "还没有长期记忆",
          "对话结束后，有独立摘要的新图片和视频会出现在这里。",
          "查看近期缓存",
        );
      else empty("暂无缓存", "本轮对话载入的媒体会出现在这里。", "");
    }
  } catch (error) {
    if (serial !== revision) return;
    $("total").textContent = "加载失败";
    empty(
      "无法读取媒体库",
      error.message || "请从 AstrBot 管理后台打开。",
      "重新加载",
    );
  }
}
function release() {
  preview++;
  const media = one("#stage video,#stage audio,#stage img");
  if (media) {
    media.onerror = null;
    if (media.pause) media.pause();
    media.removeAttribute("src");
    media.remove();
  }
  if (url) URL.revokeObjectURL(url);
  url = null;
}
async function show(index) {
  const row = listing.items[index];
  if (!row) return;
  release();
  selected = index;
  const current = preview;
  $("heading").textContent = types[row.kind] + "详情";
  $("state").textContent = statusNames[row.status] || origin(row);
  $("size").textContent = row.ext.toUpperCase() + " · " + size(row.size);
  $("caption").textContent = row.caption || "未保存独立摘要";
  $("code").textContent = row.id;
  $("date").textContent =
    (row.status ? "最近记录于 " : "缓存于 ") + date(row.created, true);
  $("prev").disabled = index === 0;
  $("next").disabled = index === listing.items.length - 1;
  $("feedback").textContent = "";
  const progress = $("loading");
  progress.hidden = false;
  progress.textContent = "正在加载…";
  if (!dialog.open) dialog.showModal();
  if (row.kind === "file") {
    progress.textContent = "此格式请下载后查看。";
    return;
  }
  const parts = [];
  let loaded = 0;
  try {
    for (let i = 0; loaded < row.size; i++) {
      const raw = await bridge.apiGet("chunk", { id: row.id, index: i });
      if (current !== preview) return;
      const data = atob(raw);
      if (data.length !== Math.min(row.size - loaded, mib))
        throw new Error("文件已变更，请刷新后重试。");
      const part = new Uint8Array(data.length);
      for (let j = 0; j < part.length; j++) part[j] = data.charCodeAt(j);
      parts.push(part);
      loaded += part.length;
      progress.textContent =
        "正在加载 " + Math.round((loaded / row.size) * 100) + "%";
    }
    url = URL.createObjectURL(new Blob(parts, { type: row.mime }));
    const media = document.createElement(
      row.kind === "image" ? "img" : row.kind,
    );
    if (row.kind === "image") media.alt = title(row);
    else {
      media.controls = true;
      media.playsInline = true;
    }
    media.onerror = () => {
      media.remove();
      progress.hidden = false;
      progress.textContent = "浏览器无法预览此格式，请下载后查看。";
    };
    progress.hidden = true;
    $("stage").append(media);
    media.src = url;
  } catch (error) {
    if (preview === current)
      progress.textContent = error.message || "读取失败，请稍后重试。";
  }
}
function reset() {
  $("q").value = "";
  kind = "";
  load();
}
for (const button of document.querySelectorAll("[data-scope]")) {
  button.onclick = () => {
    scope = button.dataset.scope;
    reset();
  };
}
for (const button of document.querySelectorAll("[data-kind]")) {
  button.onclick = () => {
    kind = button.dataset.kind;
    load();
  };
}
$("q").oninput = () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => load(), 240);
};
$("refresh").onclick = () => load(page);
$("reset").onclick = () => {
  if ($("reset").textContent === "查看近期缓存") scope = "recent";
  reset();
};
$("back").onclick = () => {
  load(page - 1);
  window.scrollTo(0, 0);
};
$("more").onclick = () => {
  load(page + 1);
  window.scrollTo(0, 0);
};
$("prev").onclick = () => show(selected - 1);
$("next").onclick = () => show(selected + 1);
$("download").onclick = async () => {
  const row = listing.items[selected];
  $("download").disabled = true;
  try {
    await bridge.download("download", { id: row.id }, row.id + "." + row.ext);
  } catch (error) {
    $("feedback").textContent = error.message || "下载失败";
  } finally {
    $("download").disabled = false;
  }
};
$("close").onclick = () => dialog.close();
dialog.onclose = release;
dialog.onclick = (e) => {
  if (e.target === dialog) dialog.close();
};
dialog.onkeydown = (e) => {
  if (e.target.matches("video,audio")) return;
  if (e.key === "ArrowLeft") show(selected - 1);
  if (e.key === "ArrowRight") show(selected + 1);
};
if (bridge) {
  bridge.onContext((ctx) =>
    document.documentElement.classList.toggle("dark", !!ctx.isDark),
  );
  bridge.ready().then(() => load());
} else
  empty(
    "需要登录管理后台",
    "请在 AstrBot 的 Native Media 插件中打开媒体库。",
    "",
  );
