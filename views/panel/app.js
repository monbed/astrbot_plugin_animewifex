// 二次元老婆 · WebUI 面板
// 页面运行在 AstrBot 的受限 iframe 里：只能通过 bridge 调后端接口；
// 没有 allow-modals，所以不用 alert / confirm / prompt，弹窗都是页面自己画的。
// 昵称、角色名这些来自群聊和文件名的文字一律当作文本节点插入，不拼 HTML。

const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
const app = document.getElementById("app");
const modalEl = document.getElementById("modal");
const toastEl = document.getElementById("toast");

const TABS = [
  ["groups", "群数据"],
  ["pool", "图库浏览"],
  ["local", "本地图片"],
  ["settings", "设置"],
];
const SECTIONS = [
  ["wives", "今日老婆"],
  ["gallery", "图鉴"],
  ["rank", "排行"],
  ["usage", "次数与交换"],
  ["cleanup", "清理图鉴"],
];
// 每日次数的类别，与后端 records 的键一致
const USAGE = [
  ["ntr", "牛老婆"],
  ["change", "换老婆"],
  ["reset", "重置机会"],
  ["swap", "交换请求"],
];
const LOCAL_SORTS = [
  ["recent", "最近添加的在前"],
  ["name", "按作品和角色名"],
];
const THUMB_BATCH = 24; // 一次请求取多少张缩略图
const THUMB_CACHE_MAX = 800; // 页面里最多留多少张缩略图
const THUMB_RETRY_MS = 60000; // 没取到的缩略图隔多久再试
// 浏览器报的图片类型对应的扩展名；最终以后端按图片内容认出的格式为准
const TYPE_EXT = {
  "image/jpeg": ".jpg",
  "image/png": ".png",
  "image/webp": ".webp",
  "image/gif": ".gif",
  "image/bmp": ".bmp",
};
const IMAGE_EXTS = [".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"];
const BAD_NAME_CHARS = /[\\/:*?"<>|\u0000-\u001f]/;

const state = {
  tab: "groups",
  overview: null,
  failed: "", // 总览没取到时的原因
  gid: null,
  group: null,
  loading: false,
  section: "wives",
  member: null, // 正在看的群友图鉴
  cleanup: null, // 最近一次图鉴清理的预览或结果
  pool: null,
  poolQuery: "",
  local: null,
  localQuery: "",
  localSort: "recent",
  localSelected: new Set(), // 选中的本地图片（文件名）
  theme: "auto", // 面板外观：auto=跟随 WebUI，light / dark=固定为日间 / 夜间
  settings: null, // 设置页的内容：分组、配置定义、现在的值
  settingsFailed: "",
  draft: {}, // 设置页里还没保存的修改 {配置键: 值}；文案类是 {配置键: {文案键: 文字}}
  invalid: new Set(), // 填的不是数字的数值配置
  textsOpen: new Set(), // 展开着的文案分组
  busy: false,
};

// ==================== 小工具 ====================

/** 建一个元素。attrs 里 on 开头的是事件；children 里的字符串都是文本节点 */
function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === false || value == null) continue;
    if (key === "class") el.className = value;
    else if (key === "dataset") Object.assign(el.dataset, value);
    else if (key === "style") Object.assign(el.style, value);
    else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat(Infinity)) {
    if (child == null || child === false || child === "") continue;
    el.append(child.nodeType ? child : document.createTextNode(String(child)));
  }
  return el;
}

function errorText(error) {
  return (error && error.message) || "请求失败";
}

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

let toastTimer = 0;
function toast(text, isError = false) {
  toastEl.textContent = text;
  toastEl.className = isError ? "show error" : "show";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (toastEl.className = ""), isError ? 6000 : 3000);
}

function button(label, onclick, cls = "", attrs = {}) {
  return h("button", { class: `btn ${cls}`.trim(), type: "button", onclick, ...attrs }, label);
}

function secTitle(title, note) {
  return h(
    "div",
    { class: "sec-title" },
    h("h2", null, title),
    note ? h("span", { class: "note" }, note) : null,
  );
}

function pager(page, pages, go) {
  if (pages <= 1) return null;
  return h(
    "div",
    { class: "pager" },
    button("上一页", () => go(page - 1), "small", { disabled: page <= 1 }),
    `第 ${page} / ${pages} 页`,
    button("下一页", () => go(page + 1), "small", { disabled: page >= pages }),
  );
}

/** 收集进度的文字：有图片列表时是「已有 / 总数」，没有时只有已有的数量 */
function progressParts(progress) {
  const percent = progress.total ? (progress.count / progress.total) * 100 : 0;
  return {
    value: progress.total ? `${progress.count} / ${progress.total}` : `${progress.count}`,
    percent,
    note: [
      progress.total ? `${percent.toFixed(1)}%` : "",
      progress.gone ? `另有 ${progress.gone} 位已不在图库` : "",
    ]
      .filter(Boolean)
      .join("，"),
  };
}

function statCard(label, value, unit, extra) {
  return h(
    "div",
    { class: "stat" },
    h("div", { class: "label" }, label),
    h("div", { class: "value" }, value, unit && h("small", null, unit)),
    extra,
  );
}

/** 一格老婆。badge 是左上角的小标签，mark 是右上角歪着的圆章，extra 放在名字下面 */
function wifeCard(item, { foot = "", badge = "", corner = "", mark = "", cls = "", extra = null } = {}) {
  return h(
    "div",
    { class: `card ${item.gone ? "gone" : ""} ${cls}`.trim() },
    h("div", { class: "thumb", dataset: item.img ? { img: item.img } : null }, item.initial),
    badge && h("span", { class: "badge" }, badge),
    corner && h("span", { class: "badge right" }, corner),
    mark && h("span", { class: "mark" }, mark),
    h(
      "div",
      { class: "body" },
      h("div", { class: "name", title: item.name }, item.name),
      h("div", { class: "source", title: item.source }, item.source || "\u00a0"),
      foot && h("div", { class: "foot", title: foot }, foot),
      extra,
    ),
  );
}

// ==================== 弹窗 ====================

let closeCurrentDialog = null;

/**
 * 打开一个弹窗。build(close) 返回弹窗里的内容；调用 close(结果) 关掉它。
 * 返回的 Promise 在弹窗关掉时给出结果；按 Esc、点弹窗外面相当于 close(undefined)。
 */
function showDialog(build, { wide = false, locked = () => false } = {}) {
  if (closeCurrentDialog) closeCurrentDialog();
  return new Promise((resolve) => {
    const close = (value) => {
      if (closeCurrentDialog !== close) return;
      closeCurrentDialog = null;
      modalEl.replaceChildren();
      app.inert = false;
      resolve(value);
    };
    closeCurrentDialog = close;
    // 弹窗开着的时候，后面的页面不能点、也不能用 Tab 键走到
    app.inert = true;
    const card = h(
      "div",
      { class: wide ? "dialog wide" : "dialog", role: "dialog", "aria-modal": "true" },
      build(close),
    );
    // 正在上传之类的时候不让点外面关掉
    modalEl.onclick = (event) => {
      if (event.target === modalEl && !locked()) close();
    };
    modalEl.onkeydown = (event) => {
      if (event.key === "Escape" && !locked()) close();
    };
    modalEl.replaceChildren(card);
    const first = card.querySelector("input, button");
    if (first && first.focus) first.focus();
  });
}

/** 确认弹窗，返回用户是否点了确认 */
function confirmDialog({ title, lines, confirm = "确认", danger = false }) {
  return showDialog((close) => [
    h("h2", null, title),
    [lines].flat().map((line) => h("p", null, line)),
    h(
      "div",
      { class: "actions" },
      button("取消", () => close(false)),
      button(confirm, () => close(true), danger ? "danger solid" : "primary"),
    ),
  ]).then(Boolean);
}

// ==================== 缩略图 ====================
// 缩略图由后端内嵌在 JSON 里返回（data URI）：iframe 里的 <img> 带不了登录信息。

const thumbCache = new Map(); // 图片标识 -> data URI
const thumbTried = new Map(); // 图片标识 -> 上次没取到的时间
const thumbPending = new Set(); // 正在取的图片标识，页面重画时不重复请求
let thumbRun = 0;

function paintThumbs() {
  for (const el of app.querySelectorAll(".thumb[data-img]")) {
    const uri = thumbCache.get(el.dataset.img);
    if (uri && !el.querySelector("img")) {
      el.replaceChildren(h("img", { src: uri, alt: "" }));
    }
  }
}

async function loadThumbs() {
  const run = ++thumbRun;
  paintThumbs();
  const now = Date.now();
  const wanted = new Set();
  for (const el of app.querySelectorAll(".thumb[data-img]")) {
    const img = el.dataset.img;
    if (thumbCache.has(img) || thumbPending.has(img)) continue;
    if (now - (thumbTried.get(img) || 0) < THUMB_RETRY_MS) continue;
    wanted.add(img);
  }
  const need = [...wanted];
  for (let i = 0; i < need.length; i += THUMB_BATCH) {
    // 页面已经重新画过时，剩下的交给新的一轮
    if (run !== thumbRun) return;
    const batch = need.slice(i, i + THUMB_BATCH).filter((img) => !thumbPending.has(img));
    if (!batch.length) continue;
    for (const img of batch) thumbPending.add(img);
    let found = null;
    try {
      found = (await bridge.apiPost("thumbs", { imgs: batch })).thumbs || {};
    } catch {
      // 这一批没取到：不记成失败，下次重画时再试
    }
    for (const img of batch) {
      thumbPending.delete(img);
      if (!found) continue;
      const uri = found[img];
      if (typeof uri === "string" && uri.startsWith("data:image/")) {
        thumbCache.set(img, uri);
      } else {
        thumbTried.set(img, Date.now());
      }
    }
    if (!found) return;
    while (thumbCache.size > THUMB_CACHE_MAX) {
      thumbCache.delete(thumbCache.keys().next().value);
    }
    paintThumbs();
  }
}

/** 本地图片换过内容或改过名之后，原来的缩略图不能再用 */
function forgetThumbs(names) {
  for (const name of names) {
    thumbCache.delete(name);
    thumbTried.delete(name);
  }
}

// ==================== 取数据 ====================

let groupSeq = 0;
let memberSeq = 0;
let poolSeq = 0;
let localSeq = 0;

async function loadOverview() {
  try {
    state.overview = await bridge.apiGet("overview");
    state.failed = "";
    state.theme = state.overview.theme || "auto";
    applyTheme();
  } catch (error) {
    state.failed = errorText(error);
    render();
    return;
  }
  const groups = state.overview.groups;
  if (!groups.some((group) => group.gid === state.gid)) {
    state.gid = groups.length ? groups[0].gid : null;
    state.group = null;
    state.member = null;
    state.cleanup = null;
  }
  if (state.gid) await loadGroup();
  else render();
}

async function loadGroup() {
  const gid = state.gid;
  const seq = ++groupSeq;
  let data = null;
  try {
    data = await bridge.apiGet("group", { gid });
  } catch (error) {
    toast(errorText(error), true);
  }
  // 等结果的时候又换了群：这份结果不要了
  if (seq !== groupSeq) return;
  state.group = data;
  state.loading = false;
  render();
}

function selectGroup(gid) {
  if (gid === state.gid && state.group) return;
  state.gid = gid;
  state.group = null;
  state.member = null;
  state.cleanup = null;
  state.loading = true;
  render();
  loadGroup();
}

async function loadMember(uid, page = 1) {
  const gid = state.gid;
  const seq = ++memberSeq;
  try {
    const data = await bridge.apiGet("gallery", { gid, uid, page, size: 24 });
    if (seq !== memberSeq || gid !== state.gid) return;
    state.member = data;
  } catch (error) {
    toast(errorText(error), true);
    return;
  }
  render();
}

async function loadPool(page = 1) {
  const seq = ++poolSeq;
  try {
    const data = await bridge.apiGet("pool", { q: state.poolQuery, page, size: 30 });
    if (seq !== poolSeq) return;
    state.pool = data;
  } catch (error) {
    toast(errorText(error), true);
    return;
  }
  render();
}

async function loadLocal(page = 1) {
  const seq = ++localSeq;
  try {
    const data = await bridge.apiGet("local", {
      q: state.localQuery,
      sort: state.localSort,
      page,
      size: 30,
    });
    if (seq !== localSeq) return;
    state.local = data;
  } catch (error) {
    toast(errorText(error), true);
    return;
  }
  render();
}

async function refresh() {
  await loadOverview();
  if (state.member) loadMember(state.member.uid, state.member.page);
  // 正在看的那一页就算上次没取到，也重新取
  if (state.pool || state.tab === "pool") loadPool(state.pool ? state.pool.page : 1);
  if (state.local || state.tab === "local") loadLocal(state.local ? state.local.page : 1);
  if (state.settings || state.tab === "settings") loadSettings();
}

/** 本地图片变了之后：图片池跟着变，总览、图库浏览和本地图片都重新取 */
async function afterLocalChange() {
  state.localSelected.clear();
  state.pool = null;
  await Promise.all([loadOverview(), loadLocal(state.local ? state.local.page : 1)]);
}

/** 执行一个会改数据的操作，然后重新取这个群的数据（失败时也取，页面上可能已经过时） */
async function mutate(endpoint, body, done) {
  if (state.busy) return;
  state.busy = true;
  try {
    toast(done(await bridge.apiPost(endpoint, body)));
  } catch (error) {
    toast(errorText(error), true);
  } finally {
    state.busy = false;
  }
  await loadGroup();
}

async function runCleanup(token) {
  if (state.busy) return;
  const gid = state.gid;
  state.busy = true;
  render();
  let done = false;
  try {
    const result = await bridge.apiPost("cleanup", token ? { gid, token } : { gid });
    if (gid === state.gid) state.cleanup = result;
    done = result.state === "done";
  } catch (error) {
    toast(errorText(error), true);
  } finally {
    state.busy = false;
  }
  if (done) {
    // 图鉴变了：各处的收集数和正在看的群友图鉴都要重新取
    toast("图鉴清理完成");
    state.member = null;
    await loadOverview();
  } else {
    render();
  }
}

// ==================== 画页面 ====================

function render() {
  const views = { groups: groupsView, pool: poolView, local: localView, settings: settingsView };
  // 底部的操作条不需要显示时是 null，不能交给 replaceChildren
  app.replaceChildren(
    ...[header(), views[state.tab](), selectionDock(), settingsDock()].filter(Boolean),
  );
  loadThumbs();
}

function tabButton(id, label, current, select) {
  return h(
    "button",
    { class: id === current ? "tab active" : "tab", type: "button", onclick: () => select(id) },
    label,
  );
}

function header() {
  const overview = state.overview;
  let meta = "";
  if (overview) {
    const pool = overview.pool;
    const source = pool.local ? "本地图片" : "图床的图片列表";
    meta =
      `今天是 ${overview.today} · ` +
      (pool.images
        ? `抽老婆使用${source}：${pool.characters} 位角色、${pool.images} 张图片`
        : "尚未获取到图片列表");
  }
  const selectTab = (id) => {
    state.tab = id;
    render();
    if (id === "pool" && !state.pool) loadPool(1);
    if (id === "local" && !state.local) loadLocal(1);
    if (id === "settings" && !state.settings) loadSettings();
  };
  return h(
    "div",
    null,
    h(
      "header",
      { class: "hero" },
      h("span", { class: "kicker" }, "ANIME WIFE"),
      h("h1", { class: "title", "data-text": "二次元老婆" }, "二次元老婆"),
      h("div", { class: "hearts", "aria-hidden": "true" }, h("i"), h("i"), h("i")),
      h("div", { class: "meta" }, meta),
      h(
        "div",
        { class: "tools" },
        themeButton(),
        button("刷新", refresh),
      ),
    ),
    h(
      "nav",
      { class: "tabs" },
      TABS.map(([id, label]) => tabButton(id, label, state.tab, selectTab)),
    ),
  );
}

function groupsView() {
  const overview = state.overview;
  if (!overview) {
    return h(
      "div",
      { class: "empty" },
      state.failed ? `数据获取失败：${state.failed}。请点击右上角的「刷新」重试。` : "加载中…",
    );
  }
  if (!overview.groups.length) {
    return h(
      "div",
      { class: "empty" },
      "暂无任何群的数据。在群内发送「抽老婆」后，该群会显示在此处。",
    );
  }
  const chips = overview.groups.map((group) =>
    h(
      "button",
      {
        class: group.gid === state.gid ? "group active" : "group",
        type: "button",
        onclick: () => selectGroup(group.gid),
      },
      h("b", null, `群 ${group.gid}`),
      h("span", null, `今日 ${group.wives_today} 人 · 图鉴 ${group.collected} 位`),
    ),
  );
  const group = state.group;
  if (!group) {
    return h(
      "div",
      null,
      h("div", { class: "groups" }, chips),
      h(
        "div",
        { class: "empty" },
        state.loading ? "加载中…" : "该群的数据获取失败，请点击右上角的「刷新」重试。",
      ),
    );
  }
  const selectSection = (id) => {
    state.section = id;
    render();
  };
  return h(
    "div",
    null,
    h("div", { class: "groups" }, chips),
    groupStats(group),
    h(
      "div",
      { class: "subbar" },
      h(
        "nav",
        { class: "tabs sub" },
        SECTIONS.map(([id, label]) => tabButton(id, label, state.section, selectSection)),
      ),
      button("删除群数据", () => deleteGroupDialog(group), "small danger", {
        title: `删除群 ${group.gid} 在本插件中的全部数据`,
      }),
    ),
    {
      wives: wivesSection,
      gallery: gallerySection,
      rank: rankSection,
      usage: usageSection,
      cleanup: cleanupSection,
    }[state.section](group),
  );
}

function groupStats(group) {
  const progress = progressParts(group.progress);
  const clashes = new Set(group.wives.filter((w) => w.clash).map((w) => w.key)).size;
  const collectors = group.members.filter((member) => member.collected > 0).length;
  return h(
    "div",
    { class: "stats" },
    statCard(
      "今日抽老婆",
      group.wives.length,
      "人",
      clashes ? h("div", { class: "label" }, `撞老婆 ${clashes} 组`) : null,
    ),
    statCard("全群图鉴", progress.value, "位", [
      group.progress.total
        ? h("div", { class: "bar" }, h("i", { style: { width: `${progress.percent}%` } }))
        : null,
      progress.note ? h("div", { class: "label" }, progress.note) : null,
    ]),
    statCard("有图鉴的成员", collectors, "人"),
    statCard(
      "牛老婆功能",
      h("span", { class: group.ntr_on ? "chip on" : "chip off" }, group.ntr_on ? "已开启" : "已关闭"),
      "",
      h(
        "div",
        { class: "row mt" },
        button(
          group.ntr_on ? "关闭" : "开启",
          () =>
            mutate("ntr", { gid: group.gid, enabled: !group.ntr_on }, (res) =>
              res.ntr_on ? "已开启该群的牛老婆功能" : "已关闭该群的牛老婆功能",
            ),
          "small",
        ),
      ),
    ),
  );
}

// ---------- 今日老婆 ----------

function wivesSection(group) {
  if (!group.wives.length) {
    return h("div", { class: "empty" }, "该群今天尚无人抽老婆。");
  }
  return h(
    "div",
    { class: "grid" },
    group.wives.map((wife) => wifeCard(wife, { foot: wife.owner, mark: wife.clash ? "撞" : "" })),
  );
}

// ---------- 图鉴 ----------

function gallerySection(group) {
  const members = group.members.filter((member) => member.collected > 0);
  if (!members.length) {
    return h("div", { class: "empty" }, "该群暂无图鉴记录。");
  }
  const selected = state.member ? state.member.uid : null;
  const rows = members.map((member) =>
    h(
      "tr",
      {
        class: member.uid === selected ? "clickable selected" : "clickable",
        onclick: () => loadMember(member.uid, 1),
      },
      h("td", null, member.name, h("span", { class: "uid" }, member.uid)),
      h("td", { class: "num" }, member.collected),
      h("td", { class: "num" }, member.ntr_ok),
      h("td", { class: "num" }, member.ntr_lost),
      h("td", { class: "num" }, member.revenge_ok),
    ),
  );
  return h(
    "div",
    null,
    h(
      "div",
      { class: "panel" },
      secTitle("成员", "点击一行查看其图鉴"),
      h(
        "div",
        { class: "scroll" },
        h(
          "table",
          null,
          h(
            "thead",
            null,
            h(
              "tr",
              null,
              h("th", null, "成员"),
              h("th", { class: "num" }, "已收集"),
              h("th", { class: "num" }, "牛到"),
              h("th", { class: "num" }, "被牛"),
              h("th", { class: "num" }, "复仇成功"),
            ),
          ),
          h("tbody", null, rows),
        ),
      ),
    ),
    state.member ? memberPanel(state.member) : null,
  );
}

function memberPanel(member) {
  const progress = progressParts(member.progress);
  return h(
    "div",
    { class: "panel" },
    secTitle(`${member.name} 的图鉴`, "最近解锁的排在前面"),
    h(
      "p",
      { class: "hint" },
      `已收集 ${progress.value} 位`,
      progress.note ? `（${progress.note}）` : "",
    ),
    h(
      "div",
      { class: "grid mt" },
      member.items.map((item) =>
        wifeCard(item, { badge: item.date, foot: item.gone ? "已不在图库" : "" }),
      ),
    ),
    pager(member.page, member.pages, (page) => loadMember(member.uid, page)),
  );
}

// ---------- 排行 ----------

function rankSection(group) {
  return h(
    "div",
    { class: "boards" },
    group.boards.map((board) => {
      const best = board.items.length ? board.items[0].value : 1;
      return h(
        "div",
        { class: "panel board" },
        secTitle(board.title),
        board.items.length
          ? h(
              "ol",
              null,
              board.items.map((entry) =>
                h(
                  "li",
                  { class: entry.rank <= 3 ? `top${entry.rank}` : null },
                  h("span", { class: "no" }, entry.rank),
                  h("span", { class: "who", title: `${entry.name}（${entry.uid}）` }, entry.name),
                  h(
                    "span",
                    { class: "meter" },
                    h("i", { style: { width: `${Math.max(6, (entry.value / best) * 100)}%` } }),
                  ),
                  h("span", { class: "val" }, h("b", null, entry.value), ` ${board.unit}`),
                ),
              ),
            )
          : h("p", { class: "hint" }, "暂无数据"),
        board.total > board.items.length
          ? h("p", { class: "hint mt" }, `共 ${board.total} 人上榜，此处列出前 ${board.items.length} 名`)
          : null,
      );
    }),
  );
}

// ---------- 次数与交换 ----------

function usageSection(group) {
  const gid = group.gid;
  const resetButton = (row, category, label, what) =>
    row[category] > 0
      ? button(
          label,
          async () => {
            const ok = await confirmDialog({
              title: label,
              lines: `确认将 ${row.name} 当天的${what}次数清零？清零后其当天可重新使用全部次数。`,
              confirm: "重置",
            });
            if (ok) {
              mutate("reset", { gid, uid: row.uid, category }, () => `已重置 ${row.name} 的${what}次数`);
            }
          },
          "small",
        )
      : null;
  const usageRows = group.usage.map((row) =>
    h(
      "tr",
      null,
      h("td", null, row.name, h("span", { class: "uid" }, row.uid)),
      USAGE.map(([kind]) => h("td", { class: "num" }, `${row[kind]} / ${group.limits[kind]}`)),
      h(
        "td",
        null,
        h(
          "div",
          { class: "row" },
          resetButton(row, "ntr", "重置牛", "牛老婆"),
          resetButton(row, "change", "重置换", "换老婆"),
        ),
      ),
    ),
  );
  const swapRows = group.swaps.map((swap) =>
    h(
      "tr",
      null,
      h("td", null, swap.name, h("span", { class: "uid" }, swap.uid)),
      h("td", null, swap.target_name, h("span", { class: "uid" }, swap.target)),
      h(
        "td",
        null,
        button(
          "取消请求",
          async () => {
            const ok = await confirmDialog({
              title: "取消交换请求",
              lines: `确认取消 ${swap.name} 向 ${swap.target_name} 发起的交换请求？当天发起的请求会返还次数。`,
              confirm: "取消该请求",
              danger: true,
            });
            if (ok) {
              mutate("swap/cancel", { gid, uid: swap.uid }, (res) =>
                res.refunded ? "已取消该交换请求，次数已返还" : "已取消该交换请求",
              );
            }
          },
          "small danger",
        ),
      ),
    ),
  );
  return h(
    "div",
    null,
    h(
      "div",
      { class: "panel" },
      secTitle("当天已用次数", "已用 / 上限"),
      usageRows.length
        ? h(
            "div",
            { class: "scroll" },
            h(
              "table",
              null,
              h(
                "thead",
                null,
                h(
                  "tr",
                  null,
                  h("th", null, "成员"),
                  USAGE.map(([, label]) => h("th", { class: "num" }, label)),
                  h("th", null, "操作"),
                ),
              ),
              h("tbody", null, usageRows),
            ),
          )
        : h("p", { class: "hint" }, "当天尚无人使用牛老婆、换老婆、重置或交换的次数。"),
    ),
    h(
      "div",
      { class: "panel" },
      secTitle("待处理的交换请求"),
      swapRows.length
        ? h(
            "div",
            { class: "scroll" },
            h(
              "table",
              null,
              h(
                "thead",
                null,
                h("tr", null, h("th", null, "发起者"), h("th", null, "交换对象"), h("th", null, "操作")),
              ),
              h("tbody", null, swapRows),
            ),
          )
        : h("p", { class: "hint" }, "当前没有待处理的交换请求。"),
    ),
  );
}

// ---------- 清理图鉴 ----------

function cleanupSection() {
  const result = state.cleanup;
  return h(
    "div",
    { class: "panel" },
    secTitle("清理图鉴"),
    h(
      "p",
      { class: "hint" },
      "图床对图片改名或删图后，图鉴中按旧名称记录的角色会一直保留。",
      "先预览待处理的记录，确认后才会执行；执行前自动备份该群的图鉴文件。",
      "规则与群内的管理员指令「清理图鉴」相同。",
    ),
    h(
      "div",
      { class: "row mt" },
      button(
        state.busy ? "正在核对…" : result ? "重新预览" : "预览",
        () => runCleanup(null),
        "primary",
        { disabled: state.busy },
      ),
    ),
    result ? cleanupResult(result) : null,
  );
}

function cleanupResult(result) {
  if (result.state === "empty") {
    return h("p", { class: "notice" }, "该群暂无图鉴记录，无需清理。");
  }
  if (result.state === "clean") {
    return h(
      "p",
      { class: "notice" },
      `该群图鉴的 ${result.total} 条记录均可在图片列表中找到，没有需要清理的旧记录。`,
    );
  }
  const done = result.state === "done";
  const guessed = result.rename.filter((item) => item.guessed);
  const exact = result.rename.filter((item) => !item.guessed);
  const renameList = (items) =>
    h(
      "ul",
      { class: "changes" },
      items.map((item) => h("li", null, `${item.from} → ${item.to}`)),
    );
  const hidden =
    result.rename_total - result.rename.length + (result.remove_total - result.remove.length);
  return h(
    "div",
    null,
    result.state === "changed"
      ? h(
          "p",
          { class: "notice warn" },
          "图鉴或图片列表在预览后发生了变化，本次未执行。请按下方新的预览重新核对。",
        )
      : null,
    h(
      "p",
      { class: "notice" },
      done
        ? `清理完成：已处理 ${result.stale} 条旧记录，涉及 ${result.users} 人。` +
            `清理前的图鉴已备份为数据目录下的 ${result.backup}`
        : `图片列表共 ${result.pool_size} 位角色，该群图鉴的 ${result.total} 条记录中` +
            `有 ${result.stale} 条无法匹配，涉及 ${result.users} 人。`,
    ),
    !done && result.majority
      ? h(
          "p",
          { class: "notice warn" },
          "超过一半的记录无法匹配，请先确认图片列表地址和本地图片配置无误。",
        )
      : null,
    exact.length
      ? [
          h("h3", null, `仅写法不同 ${result.renamed - result.renamed_guess} 条，改为新名称`),
          renameList(exact),
        ]
      : null,
    guessed.length
      ? [
          h(
            "h3",
            null,
            `作品改名 ${result.renamed_guess} 条，按角色名识别，改为新名称（请核对是否为同一角色）`,
          ),
          renameList(guessed),
        ]
      : null,
    result.remove.length
      ? [
          h("h3", null, `删除 ${result.removed} 条，图片列表中已不存在`),
          h(
            "ul",
            { class: "changes" },
            result.remove.map((name) => h("li", null, name)),
          ),
        ]
      : null,
    hidden > 0 ? h("p", { class: "hint" }, `另有 ${hidden} 个角色未在此处列出。`) : null,
    done
      ? null
      : button(
          "确认执行",
          async () => {
            const ok = await confirmDialog({
              title: "清理图鉴",
              lines: [
                `将按上方的预览处理 ${result.stale} 条旧记录。`,
                "执行前会自动备份该群的图鉴文件。",
              ],
              confirm: "执行",
              danger: true,
            });
            if (ok) runCleanup(result.token);
          },
          "danger",
        ),
  );
}

// ---------- 图库浏览 ----------

function searchForm(value, placeholder, search, extra) {
  const input = h("input", {
    type: "search",
    class: "search",
    value,
    placeholder,
    maxlength: 50,
    "aria-label": placeholder,
  });
  return h(
    "form",
    {
      class: "row",
      onsubmit: (event) => {
        event.preventDefault();
        search(input.value.trim());
      },
    },
    input,
    h("button", { class: "btn primary", type: "submit" }, "搜索"),
    value ? button("清除", () => search("")) : null,
    extra,
  );
}

function poolView() {
  const pool = state.pool;
  const form = searchForm(state.poolQuery, "搜索角色名或作品名", (query) => {
    state.poolQuery = query;
    loadPool(1);
  });
  if (!pool) {
    return h("div", null, h("div", { class: "panel" }, form), h("div", { class: "empty" }, "加载中…"));
  }
  let body;
  if (!pool.images) {
    body = h(
      "div",
      { class: "empty" },
      "尚未获取到图片列表。请在群内抽一次老婆后再查看；仍未获取到时，请检查插件配置中的「图片列表 URL」，或在「本地图片」页上传图片。",
    );
  } else if (!pool.items.length) {
    body = h("div", { class: "empty" }, `未找到与「${state.poolQuery}」相关的角色。`);
  } else {
    body = h(
      "div",
      { class: "grid" },
      pool.items.map((item) => wifeCard(item, { corner: item.count > 1 ? `${item.count} 张` : "" })),
    );
  }
  return h(
    "div",
    null,
    h(
      "div",
      { class: "panel" },
      secTitle("图库浏览", "当前抽老婆会抽到的角色"),
      form,
      h(
        "p",
        { class: "hint mt" },
        `共 ${pool.characters} 位角色、${pool.images} 张图片，来自 ${pool.sources} 部作品`,
        state.poolQuery ? `；找到 ${pool.matched} 位` : "",
        "。同一角色的多张图片计为一位。",
      ),
    ),
    body,
    pager(pool.page, pool.pages, loadPool),
  );
}

// ---------- 本地图片 ----------
// 文件名就是角色的名字：「作品!角色.jpg」，没有作品时只写角色名。

/** 把文件名拆成作品、角色和扩展名 */
function splitFileName(name) {
  const dot = name.lastIndexOf(".");
  let stem = name;
  let ext = "";
  if (dot > 0 && IMAGE_EXTS.includes(name.slice(dot).toLowerCase())) {
    stem = name.slice(0, dot);
    ext = name.slice(dot).toLowerCase();
  }
  const bang = stem.indexOf("!");
  if (bang > 0) {
    return { source: stem.slice(0, bang).trim(), chara: stem.slice(bang + 1).trim(), ext };
  }
  return { source: "", chara: stem.trim(), ext };
}

function joinFileName(source, chara, ext) {
  return (source ? `${source}!${chara}` : chara) + ext;
}

/** 作品名和角色名能不能用，不能用时返回原因；和后端的规则一致，后端还会再查一遍 */
function nameProblem(source, chara) {
  if (!chara) return "角色名不能为空";
  if (BAD_NAME_CHARS.test(source + chara)) return '名称中不能包含 \\ / : * ? " < > |';
  if ((source + chara).includes("!")) return "名称中不能包含半角的 !，该字符用作作品与角色之间的分隔符";
  if ((source || chara).startsWith(".")) return "名称不能以点开头";
  return "";
}

function nameFields(model, onInput) {
  const source = h("input", {
    type: "text",
    class: "source-input",
    value: model.source,
    placeholder: "作品（可留空）",
    maxlength: 80,
    "aria-label": "作品",
  });
  const chara = h("input", {
    type: "text",
    value: model.chara,
    placeholder: "角色名",
    maxlength: 80,
    "aria-label": "角色名",
  });
  const sync = () => {
    model.source = source.value.trim();
    model.chara = chara.value.trim();
    if (onInput) onInput();
  };
  source.addEventListener("input", sync);
  chara.addEventListener("input", sync);
  return { source, chara };
}

function localView() {
  const local = state.local;
  if (!local) return h("div", { class: "empty" }, "加载中…");

  const picker = h("input", {
    type: "file",
    accept: "image/*",
    multiple: true,
    onchange: () => {
      const files = [...picker.files];
      picker.value = "";
      if (files.length) uploadDialog(files);
    },
  });
  const zone = h(
    "div",
    {
      class: "dropzone",
      ondragover: (event) => {
        event.preventDefault();
        zone.classList.add("over");
      },
      ondragleave: () => zone.classList.remove("over"),
      ondrop: (event) => {
        event.preventDefault();
        zone.classList.remove("over");
        const files = [...((event.dataTransfer && event.dataTransfer.files) || [])];
        if (files.length) uploadDialog(files);
      },
    },
    h("b", null, "将图片拖到此处，或"),
    button("选择图片", () => picker.click(), "primary"),
    h(
      "span",
      { class: "hint" },
      `支持 JPG、PNG、WebP、GIF、BMP，单张不超过 ${formatBytes(local.max_upload_bytes)}；上传前可填写作品和角色名`,
    ),
    picker,
  );

  const sort = h(
    "select",
    {
      "aria-label": "排序方式",
      onchange: () => {
        state.localSort = sort.value;
        loadLocal(1);
      },
    },
    LOCAL_SORTS.map(([id, label]) =>
      h("option", { value: id, selected: id === state.localSort }, label),
    ),
  );
  const form = searchForm(
    state.localQuery,
    "搜索角色名或作品名",
    (query) => {
      state.localQuery = query;
      loadLocal(1);
    },
    sort,
  );

  let body;
  if (!local.images) {
    body = h("div", { class: "empty" }, "暂无本地图片。");
  } else if (!local.items.length) {
    body = h("div", { class: "empty" }, `未找到与「${state.localQuery}」相关的图片。`);
  } else {
    body = h("div", { class: "grid" }, local.items.map(localCard));
  }
  return h(
    "div",
    null,
    h(
      "div",
      { class: "panel" },
      secTitle("本地图片", "数据目录的 img/wife"),
      h("p", { class: local.images ? "notice" : "notice warn" }, localNotice(local)),
      h(
        "div",
        { class: "row syncbar" },
        local.syncing
          ? [
              h("span", { class: "chip on" }, "正在与图床同步"),
              button("查看进度", () => syncDialog(true), "primary"),
            ]
          : button("与图床同步", () => syncDialog(false), "primary"),
        h(
          "span",
          { class: "hint grow" },
          "下载图床新增的图片，更新图床已替换的图片，删除图床已删除的图片；开始前会先列出具体内容。",
        ),
      ),
      zone,
    ),
    local.images
      ? h(
          "div",
          { class: "panel" },
          form,
          h(
            "div",
            { class: "row mt" },
            h(
              "span",
              { class: "hint grow" },
              `共 ${local.images} 张图片、${local.characters} 位角色，占用 ${formatBytes(local.bytes)}`,
              state.localQuery ? `；找到 ${local.matched} 张` : "",
              "。点击图片左上角的圆圈可多选。",
            ),
            button("全部删除", () => clearLocalDialog(local), "small danger", {
              disabled: local.syncing,
              title: local.syncing ? "正在与图床同步，完成或停止后才能删除" : "删除全部本地图片",
            }),
          ),
        )
      : null,
    body,
    pager(local.page, local.pages, loadLocal),
  );
}

function localCard(item) {
  const name = item.img;
  const picked = state.localSelected.has(name);
  const toggle = () => {
    if (picked) state.localSelected.delete(name);
    else state.localSelected.add(name);
    render();
  };
  return wifeCard(item, {
    cls: picked ? "selected" : "",
    corner: item.used ? "今日在用" : "",
    foot: formatBytes(item.bytes),
    extra: [
      h("button", {
        class: picked ? "pick on" : "pick",
        type: "button",
        title: picked ? "取消选择" : "选择",
        "aria-label": picked ? `取消选择 ${name}` : `选择 ${name}`,
        "aria-pressed": picked ? "true" : "false",
        onclick: toggle,
      }),
      h(
        "div",
        { class: "actions" },
        button("改名", () => renameDialog(item), "small"),
        button("删除", () => deleteLocal([item]), "small danger"),
      ),
    ],
  });
}

/**
 * 本地图片页上方的说明：抽老婆现在用的是哪一边的图片。
 * 本地的图片可能就是从图床下载的同一批，所以按角色对照已保存的图床列表，
 * 说明图床的角色里有多少位本地也有、多少位现在抽不到。这份列表不会自动更新
 * （只在与图床同步的预览时更新），所以写明它的更新时间。
 */
function localNotice(local) {
  if (!local.images) {
    return (
      "此处暂无图片，抽老婆使用图床的图片列表。" +
      "注意：此处存在图片后，抽老婆将仅使用本地图片，不再使用图床。"
    );
  }
  const remote = local.remote || { characters: 0, covered: 0, updated: "" };
  const missing = remote.characters - remote.covered;
  const stamp = remote.updated ? `（图床列表更新于 ${remote.updated}）` : "";
  let compare = "";
  if (remote.characters && !missing) {
    compare = `图床列表中的 ${remote.characters} 位角色本地均已包含${stamp}。`;
  } else if (remote.characters) {
    compare =
      `图床列表共 ${remote.characters} 位角色，其中 ${remote.covered} 位本地已有，` +
      `其余 ${missing} 位当前不会被抽到${stamp}。`;
  }
  return (
    `抽老婆当前仅使用本地图片（${local.images} 张、${local.characters} 位角色），` +
    `不使用图床。${compare}将本地图片全部删除后，会恢复使用图床。`
  );
}

/** 选中了本地图片时，页面底部的操作条 */
function selectionDock() {
  const count = state.localSelected.size;
  if (state.tab !== "local" || !count || !state.local) return null;
  const shown = state.local.items;
  return h(
    "div",
    { class: "dock", role: "region", "aria-label": "批量操作" },
    h("span", null, "已选 ", h("b", null, count), " 张"),
    button(
      "全选本页",
      () => {
        for (const item of shown) state.localSelected.add(item.img);
        render();
      },
      "small",
    ),
    button(
      "删除已选",
      () => {
        // 选中的图片可能在别的页上，那些只知道文件名
        const known = new Map(shown.map((item) => [item.img, item]));
        deleteLocal([...state.localSelected].map((name) => known.get(name) || { img: name }));
      },
      "small danger solid",
    ),
    button(
      "取消选择",
      () => {
        state.localSelected.clear();
        render();
      },
      "small",
    ),
  );
}

async function deleteLocal(items) {
  const names = items.map((item) => item.img);
  const used = items.filter((item) => item.used).length;
  const all = state.local && names.length >= state.local.images;
  const ok = await confirmDialog({
    title: names.length === 1 ? "删除图片" : `删除 ${names.length} 张图片`,
    lines: [
      names.length === 1 ? `确认删除「${names[0]}」？` : `确认删除选中的 ${names.length} 张图片？`,
      "文件会从数据目录中删除，无法恢复。图鉴中已解锁的记录不受影响。",
      used
        ? `其中 ${used} 张当天已被群成员抽到，删除后当天查老婆时改用图床中的同名图片；图床中没有时只发送文字。`
        : "",
      all ? "这是全部的本地图片，删除后抽老婆会恢复使用图床的图片列表。" : "",
    ].filter(Boolean),
    confirm: "删除",
    danger: true,
  });
  if (!ok || state.busy) return;
  state.busy = true;
  try {
    const result = await bridge.apiPost("local/delete", { names });
    forgetThumbs(names);
    if (result.failed.length) {
      toast(`已删除 ${result.removed} 张，另有 ${result.failed.length} 张删除失败，原因见 AstrBot 日志`, true);
    } else {
      toast(
        result.left
          ? `已删除 ${result.removed} 张图片`
          : `已删除 ${result.removed} 张图片，本地图片已清空，抽老婆恢复使用图床`,
      );
    }
  } catch (error) {
    toast(errorText(error), true);
  } finally {
    state.busy = false;
  }
  await afterLocalChange();
}

// 带风险提示的确认弹窗里，勾选确认之后要等这么多秒才能点确认
const RISK_COUNTDOWN = 5;

/**
 * 不能撤销、一次影响一大片数据的操作用的确认弹窗，比普通的确认多两道：
 * 先勾选「我已理解该操作不可恢复」，勾选后倒计时 RISK_COUNTDOWN 秒，确认按钮才能点。
 * 取消勾选会停掉倒计时，再勾选时重新开始。
 *
 * lines 是弹窗里的说明（字符串或元素，空的略过）；label 是确认按钮上的字；
 * run() 在点了确认之后执行，执行期间弹窗关不掉，出错时提示错误。
 * 返回的 Promise 在弹窗关掉时给出「有没有执行过 run」。
 */
function riskDialog({ title, lines, label, run }) {
  let timer = 0;
  let busy = false;
  return showDialog(
    (close) => {
      const check = h("input", { type: "checkbox" });
      const status = h("p", { class: "hint" });
      const confirm = button(label, submit, "danger solid", { disabled: true });
      const cancel = button("取消", () => close());

      function show(left) {
        confirm.disabled = busy || !check.checked || left > 0;
        confirm.textContent = check.checked && left > 0 ? `${label}（${left}）` : label;
        if (!check.checked) status.textContent = `勾选后开始 ${RISK_COUNTDOWN} 秒倒计时。`;
        else if (left > 0) status.textContent = `${left} 秒后可以点击「${label}」。`;
        else status.textContent = `倒计时结束，可以点击「${label}」。`;
      }

      check.addEventListener("change", () => {
        clearInterval(timer);
        if (!check.checked) {
          show(RISK_COUNTDOWN);
          return;
        }
        let left = RISK_COUNTDOWN;
        show(left);
        timer = setInterval(() => {
          left -= 1;
          show(left);
          if (left <= 0) clearInterval(timer);
        }, 1000);
      });

      async function submit() {
        if (busy || confirm.disabled) return;
        busy = true;
        check.disabled = true;
        cancel.disabled = true;
        confirm.disabled = true;
        confirm.textContent = "正在删除…";
        try {
          await run();
        } catch (error) {
          toast(errorText(error), true);
        }
        busy = false;
        close(true);
      }

      show(RISK_COUNTDOWN);
      return [
        h("h2", null, title),
        lines.filter(Boolean).map((line) => (line.nodeType ? line : h("p", null, line))),
        h(
          "div",
          { class: "notice warn risk" },
          h("b", null, "风险提示"),
          h("p", null, "此操作无法撤销。"),
          h("label", null, check, "我已理解该操作不可恢复"),
          status,
        ),
        h("div", { class: "actions" }, cancel, confirm),
      ];
    },
    { locked: () => busy },
  ).then((requested) => {
    clearInterval(timer);
    return Boolean(requested);
  });
}

/** 删除全部本地图片 */
async function clearLocalDialog(local) {
  const requested = await riskDialog({
    title: "删除全部本地图片",
    label: "全部删除",
    lines: [
      `将删除本地图片中的全部 ${local.images} 张图片（${local.characters} 位角色，` +
        `占用 ${formatBytes(local.bytes)}）。`,
      "删除后抽老婆恢复使用图床的图片列表。图鉴中已解锁的记录不受影响；" +
        "img/wife 目录中的子目录和非图片文件不会被删除。",
      local.used
        ? `其中 ${local.used} 张当天已被群成员抽到，删除后当天查老婆时改用图床中的同名图片；` +
          "图床中没有时只发送文字。"
        : "",
    ],
    run: async () => {
      const result = await bridge.apiPost("local/clear", {
        confirm: true,
        count: local.images,
      });
      thumbCache.clear();
      thumbTried.clear();
      state.localSelected.clear();
      if (result.failed) {
        toast(
          `已删除 ${result.removed} 张，另有 ${result.failed} 张删除失败，原因见 AstrBot 日志`,
          true,
        );
      } else {
        toast(`已删除全部 ${result.removed} 张本地图片，抽老婆恢复使用图床`);
      }
    },
  });
  // 发出过删除请求（不论成功与否）才需要重新获取本地图片页
  if (requested) await afterLocalChange();
}

/** 删除一个群的全部数据 */
async function deleteGroupDialog(group) {
  const gid = group.gid;
  const collectors = group.members.filter((member) => member.collected > 0).length;
  const requested = await riskDialog({
    title: "删除群数据",
    label: "删除群数据",
    lines: [
      `将删除群 ${gid} 在本插件中的全部数据：`,
      h(
        "ul",
        { class: "changes" },
        h("li", null, `今日老婆：${group.wives.length} 人`),
        h("li", null, `图鉴与排行统计：${group.members.length} 位成员，其中 ${collectors} 位有图鉴`),
        h("li", null, "当天的牛老婆、换老婆、重置、交换次数，可复仇的对象，待处理的交换请求"),
        h("li", null, "牛老婆功能的开关状态"),
        h("li", null, "清理图鉴时留下的图鉴备份"),
      ),
      "本地图片、图床和插件设置不受影响。该群之后再次使用时从空数据开始，" +
        "牛老婆功能恢复为默认的开启状态。",
    ],
    run: async () => {
      const result = await bridge.apiPost("group/delete", { gid, confirm: true });
      if (result.failed.length) {
        toast(
          `群 ${gid} 的数据未能全部删除：${result.failed.length} 个文件删除失败，原因见 AstrBot 日志`,
          true,
        );
      } else {
        toast(`已删除群 ${gid} 的全部数据`);
      }
    },
  });
  if (!requested) return;
  // 这个群多半已经不在列表里了：重新获取总览，由它决定接下来看哪个群
  state.group = null;
  state.member = null;
  state.cleanup = null;
  await loadOverview();
}

function renameDialog(item) {
  const model = splitFileName(item.img);
  let sending = false;
  showDialog(
    (close) => {
      const error = h("p", { class: "error-text", role: "alert" });
      const fields = nameFields(model, () => (error.textContent = ""));
      const save = button("保存", submit, "primary");
      const onEnter = (event) => {
        if (event.key === "Enter" && !sending) submit();
      };
      fields.source.addEventListener("keydown", onEnter);
      fields.chara.addEventListener("keydown", onEnter);
      async function submit() {
        const problem = nameProblem(model.source, model.chara);
        if (problem) {
          error.textContent = problem;
          return;
        }
        sending = true;
        save.disabled = true;
        try {
          const result = await bridge.apiPost("local/rename", {
            name: item.img,
            new_name: joinFileName(model.source, model.chara, model.ext),
          });
          forgetThumbs([item.img]);
          sending = false;
          close(result);
        } catch (failure) {
          sending = false;
          save.disabled = false;
          error.textContent = errorText(failure);
        }
      }
      return [
        h("h2", null, "修改图片名称"),
        h("p", { class: "hint" }, `当前文件名：${item.img}`),
        h("label", { class: "field" }, h("span", null, "作品"), fields.source),
        h("label", { class: "field" }, h("span", null, "角色名"), fields.chara),
        item.used
          ? h(
              "p",
              { class: "notice warn" },
              "该图片当天已被群成员抽到，改名后当天查老婆时改用图床中的同名图片；图床中没有时只发送文字。",
            )
          : null,
        error,
        h("div", { class: "actions" }, button("取消", () => close()), save),
      ];
    },
    { locked: () => sending },
  ).then(async (result) => {
    if (!result) return;
    toast(
      result.key_changed
        ? "已改名。图鉴中按旧名称记录的条目，可在群数据的「清理图鉴」中处理"
        : "已改名",
    );
    await afterLocalChange();
  });
}

/** 上传弹窗：每张图片可以先填作品和角色名，再逐张上传；重名的可以选择替换 */
function uploadDialog(files) {
  const maxBytes = state.local ? state.local.max_upload_bytes : Infinity;
  let running = false;
  let changed = 0;
  let switched = false; // 这次上传的是本地的第一张图片：抽老婆从图床换成了本地图片
  const rows = files.map((file) => {
    const parts = splitFileName(file.name || "");
    const row = {
      file,
      source: parts.source,
      chara: parts.chara,
      ext: TYPE_EXT[file.type] || parts.ext || ".jpg",
      status: "ready", // ready | busy | done | exists | error | skip
      url: "",
    };
    if (file.type && !file.type.startsWith("image/")) {
      row.status = "skip";
      row.message = "不是图片，不会上传";
    } else if (file.size > maxBytes) {
      row.status = "skip";
      row.message = `超过 ${formatBytes(maxBytes)}，不会上传`;
    } else {
      row.url = URL.createObjectURL(file);
    }
    return row;
  });

  showDialog(
    (close) => {
      const start = button("", run, "primary");
      const done = button("关闭", () => close());

      function syncFooter() {
        const ready = rows.filter((row) => row.status === "ready").length;
        start.textContent = running ? "正在上传…" : ready ? `上传 ${ready} 张` : "没有待上传的图片";
        start.disabled = running || !ready;
        done.disabled = running;
        done.textContent = changed ? "完成" : "关闭";
      }

      function setRow(row, status, message) {
        row.status = status;
        row.state.className = `state ${status}`;
        row.text.textContent = message;
        row.replace.hidden = status !== "exists";
        const editable = status === "ready" || status === "exists" || status === "error";
        row.fields.source.disabled = !editable;
        row.fields.chara.disabled = !editable;
        syncFooter();
      }

      async function send(row, replace) {
        const problem = nameProblem(row.source, row.chara);
        if (problem) {
          setRow(row, "error", problem);
          return;
        }
        setRow(row, "busy", "上传中…");
        // bridge 只传文件本身，文件名就是要存成的名字
        const file = new File([row.file], joinFileName(row.source, row.chara, row.ext), {
          type: row.file.type,
        });
        try {
          const result = replace
            ? await bridge.upload("local/replace", file)
            : await bridge.upload("local/upload", file);
          if (result.saved) {
            changed += 1;
            switched = switched || Boolean(result.first);
            forgetThumbs([result.name]);
            setRow(row, "done", result.replaced ? `已替换 ${result.name}` : `已添加 ${result.name}`);
          } else {
            setRow(row, "exists", `已存在同名图片 ${result.name}`);
          }
        } catch (error) {
          setRow(row, "error", errorText(error));
        }
      }

      async function run() {
        if (running) return;
        running = true;
        syncFooter();
        for (const row of rows) {
          if (row.status === "ready") await send(row, false);
        }
        running = false;
        syncFooter();
      }

      const list = rows.map((row) => {
        row.text = h("span", null, row.message || "等待上传");
        row.replace = button(
          "替换原图",
          async () => {
            if (running) return;
            running = true;
            await send(row, true);
            running = false;
            syncFooter();
          },
          "small danger",
        );
        row.replace.hidden = true;
        row.state = h("div", { class: `state ${row.status}` }, row.text, row.replace);
        // 改了名字之后，重名或出错的这一张可以重新上传
        row.fields = nameFields(row, () => {
          if (row.status === "exists" || row.status === "error") setRow(row, "ready", "等待上传");
        });
        if (row.status === "skip") {
          row.fields.source.disabled = true;
          row.fields.chara.disabled = true;
        }
        return h(
          "div",
          { class: "upload" },
          row.url
            ? h("img", { class: "preview", src: row.url, alt: "" })
            : h("div", { class: "preview" }),
          row.fields.source,
          row.fields.chara,
          h("span", { class: "chip" }, row.ext),
          row.state,
        );
      });

      const shared = h("input", {
        type: "text",
        class: "grow",
        placeholder: "为下方所有图片填写同一个作品名",
        maxlength: 80,
        "aria-label": "统一的作品名",
      });
      const applyShared = () => {
        const value = shared.value.trim();
        for (const row of rows) {
          if (row.status === "skip" || row.status === "done" || row.status === "busy") continue;
          row.source = value;
          row.fields.source.value = value;
          if (row.status !== "ready") setRow(row, "ready", "等待上传");
        }
      };

      syncFooter();
      return [
        h("h2", null, `上传 ${rows.length} 张图片`),
        h(
          "p",
          { class: "hint" },
          "文件名将保存为「作品!角色」的格式，抽到时显示为「来自《作品》的角色」。作品可留空。",
        ),
        rows.length > 1
          ? h("div", { class: "row mt" }, shared, button("应用到全部", applyShared, "small"))
          : null,
        h("div", { class: "uploads" }, list),
        h("div", { class: "actions" }, done, start),
      ];
    },
    { wide: true, locked: () => running },
  ).then(async () => {
    for (const row of rows) {
      if (row.url) URL.revokeObjectURL(row.url);
    }
    if (!changed) return;
    toast(
      switched
        ? `已添加 ${changed} 张图片，此后抽老婆仅使用本地图片`
        : `已添加 ${changed} 张图片`,
    );
    await afterLocalChange();
  });
}

// ---------- 与图床同步 ----------
// 弹窗里分三步：获取图床列表并预览方案 → 确认 → 显示进度和结果。
// 同步在服务器后台进行，关掉弹窗不会中断；再次打开时接着看进度。

const SYNC_POLL_MS = 1500;

/** 可以折叠的文件名清单；items 可能只是前一部分，count 是总数 */
function nameList(title, group, open = false) {
  const rest = group.count - group.items.length;
  return h(
    "details",
    { class: "texts", open },
    h("summary", null, title),
    h(
      "ul",
      { class: "changes" },
      group.items.map((name) => h("li", null, name)),
    ),
    rest > 0 ? h("p", { class: "hint" }, `另有 ${rest} 张未在此处列出。`) : null,
  );
}

function syncDialog(resume) {
  let open = true;
  let timer = 0;
  let stopRequested = false;
  showDialog(
    (close) => {
      const body = h("div", null, h("p", { class: "hint" }, "正在获取图床的图片列表…"));
      const show = (...nodes) => body.replaceChildren(...nodes.flat(Infinity).filter(Boolean));
      const actions = (...buttons) => h("div", { class: "actions" }, buttons);
      const fail = (error) =>
        show(
          h("p", { class: "notice warn" }, errorText(error)),
          actions(button("关闭", () => close())),
        );

      // ---- 第三步：进度和结果 ----
      function showProgress(progress) {
        if (progress.state === "running") {
          const applying = progress.phase === "apply";
          const percent = progress.total ? (progress.done / progress.total) * 100 : 100;
          show(
            h(
              "p",
              null,
              applying
                ? "正在将下载的图片放入图库…"
                : `正在下载：${progress.done} / ${progress.total} 张` +
                    (progress.failed ? `，失败 ${progress.failed} 张` : ""),
            ),
            h("div", { class: "bar" }, h("i", { style: { width: `${percent}%` } })),
            h(
              "p",
              { class: "hint" },
              applying
                ? "同步在后台进行，关闭此窗口不会中断。这一步很快完成，期间无法停止。"
                : "同步在后台进行，关闭此窗口不会中断。下载完成后才会改动本地图片。",
            ),
            actions(
              // 已经在改动本地图片时停不下来，不提供停止
              applying ? null : button("停止同步", stop, "danger"),
              button("在后台继续", () => close(), "primary"),
            ),
          );
          return;
        }
        if (progress.state === "idle") {
          show(h("p", null, "当前没有进行中的同步。"), actions(button("关闭", () => close())));
          return;
        }
        // 下载到的内容和图床的大小清单对不上：多半是图床刚替换过图片，CDN 还在给旧内容
        const mismatchNote = progress.mismatched
          ? `其中 ${progress.mismatched} 张下载到的内容与图床清单中的大小不一致，` +
            "可能是图床刚更新、CDN 缓存尚未刷新，请稍后再同步。"
          : "";
        const failedNote = progress.failed
          ? `有 ${progress.failed} 张下载失败，再次同步时会重试。${mismatchNote}`
          : "";
        let text;
        let warn = false;
        if (progress.state === "done") {
          text =
            // 点停止时图片已经开始放入图库：停不下来，等到的是完成的结果
            (stopRequested ? "停止时图片已开始放入图库，无法中断。" : "") +
            `同步完成：新增 ${progress.added} 张，更新 ${progress.updated} 张，` +
            `删除 ${progress.deleted} 张。` +
            failedNote +
            (progress.delete_failed
              ? `有 ${progress.delete_failed} 张未能删除，原因见 AstrBot 日志。`
              : "");
          warn = Boolean(progress.failed || progress.delete_failed);
        } else if (progress.state === "cancelled") {
          text =
            `同步已停止，本地图片没有改动。已下载的 ${progress.downloaded} 张保留在暂存目录，` +
            "下次同步时不会重复下载。";
          warn = true;
        } else {
          text = progress.failed
            ? `同步未完成：${progress.total} 张图片中有 ${progress.failed} 张下载失败，` +
              `本地图片没有改动。${mismatchNote}` +
              "请检查网络和插件设置中的「图片服务器基础 URL」后重试；" +
              "已下载的图片保留在暂存目录，不会重复下载。"
            : "同步未完成，本地图片可能只改动了一部分，详细原因见 AstrBot 日志。";
          warn = true;
        }
        show(
          h("p", { class: warn ? "notice warn" : "notice" }, text),
          progress.failed && progress.failed_names && progress.failed_names.length
            ? nameList(`下载失败的图片（${progress.failed} 张）`, {
                count: progress.failed,
                items: progress.failed_names,
              })
            : null,
          actions(button("关闭", () => close(true), "primary")),
        );
      }

      async function poll() {
        if (!open) return;
        let progress;
        try {
          progress = await bridge.apiGet("sync/progress");
        } catch (error) {
          if (open) fail(error);
          return;
        }
        if (!open) return;
        showProgress(progress);
        if (progress.state === "running") timer = setTimeout(poll, SYNC_POLL_MS);
      }

      async function stop() {
        clearTimeout(timer);
        stopRequested = true;
        try {
          showProgress(await bridge.apiPost("sync/cancel", {}));
        } catch (error) {
          fail(error);
        }
      }

      // ---- 第二步：方案 ----
      function showPlan(plan) {
        const deletes = new Set(); // 「本地独有」里勾选了要删除的
        const replaces = new Set(); // 「同名但大小不同」里勾选了要用图床的图片覆盖的
        const start = button("", begin, "danger solid");
        // 要删除或覆盖本地图片时才显示的提醒
        const warning = h("p", { class: "notice warn" });
        // 今天被群成员抽到、这次会被删除的图片
        const inUse = plan.in_use || { removed: [], extra: [] };
        const syncStart = () => {
          const downloadCount = plan.download.count;
          const updateCount = plan.update.count + replaces.size;
          const deleteCount = plan.removed.count + deletes.size;
          const usedCount =
            inUse.removed.length + inUse.extra.filter((name) => deletes.has(name)).length;
          const parts = [
            downloadCount ? `下载 ${downloadCount} 张` : "",
            updateCount ? `更新 ${updateCount} 张` : "",
            deleteCount ? `删除 ${deleteCount} 张` : "",
          ].filter(Boolean);
          start.disabled = !parts.length;
          start.textContent = parts.length
            ? `开始同步（${parts.join("，")}）`
            : "没有需要同步的内容";
          warning.hidden = !updateCount && !deleteCount;
          warning.textContent =
            [
              updateCount ? "更新会用图床的图片直接覆盖本地的同名图片" : "",
              deleteCount ? "删除会将图片从磁盘上直接删除" : "",
            ]
              .filter(Boolean)
              .join("，") +
            "，无法恢复。" +
            (deleteCount
              ? "图床已删除的图片无法重新下载；图鉴中已解锁的记录不受影响，" +
                "可在「群数据 → 清理图鉴」中另行处理。"
              : "") +
            (usedCount
              ? `将删除的图片中有 ${usedCount} 张当天已被群成员抽到，` +
                "删除后当天查老婆时只发送文字，不带图片。"
              : "");
        };

        async function begin() {
          start.disabled = true;
          try {
            const progress = await bridge.apiPost("sync/start", {
              token: plan.token,
              extras: [...deletes],
              replaces: [...replaces],
            });
            showProgress(progress);
            timer = setTimeout(poll, SYNC_POLL_MS);
          } catch (error) {
            fail(error);
          }
        }

        /** 要逐张勾选的清单：默认都不勾选，勾选的文件名放进 picked */
        function pickList(title, hint, group, picked, restNote) {
          if (!group.count) return null;
          const boxes = group.items.map((name) => {
            const input = h("input", { type: "checkbox" });
            input.addEventListener("change", () => {
              if (input.checked) picked.add(name);
              else picked.delete(name);
              syncStart();
            });
            return { name, input };
          });
          const setAll = (checked) => {
            for (const box of boxes) {
              box.input.checked = checked;
              if (checked) picked.add(box.name);
              else picked.delete(box.name);
            }
            syncStart();
          };
          const rest = group.count - group.items.length;
          return h(
            "details",
            { class: "texts", open: plan.first },
            h("summary", null, title),
            h("p", { class: "hint" }, hint),
            h(
              "div",
              { class: "row" },
              button("全选", () => setAll(true), "small"),
              button("全不选", () => setAll(false), "small"),
            ),
            h(
              "ul",
              { class: "changes checks" },
              boxes.map((box) => h("li", null, h("label", null, box.input, " ", box.name))),
            ),
            rest > 0 ? h("p", { class: "hint" }, `另有 ${rest} 张未在此处列出，${restNote}`) : null,
          );
        }

        // 同名、大小不同，但无法确定来自图床的图片：默认保留，勾选的才会被覆盖
        const differBlock = pickList(
          `同名但大小不同的图片 ${plan.differ.count} 张（默认保留）`,
          plan.first
            ? "这些图片与图床中的同名图片大小不同。这是第一次同步，无法判断它们是图床已替换的旧图片，" +
                "还是自行添加的图片，因此默认保留；勾选的图片会被图床的图片覆盖。"
            : "这些图片与图床中的同名图片大小不同，且不是此前从图床同步来的，同步不会改动它们；" +
                "勾选的图片会被图床的图片覆盖。",
          plan.differ,
          replaces,
          "它们会被保留。",
        );
        // 本地有、图床没有的图片：默认保留，勾选的才会删除
        const extraBlock = pickList(
          `本地独有的图片 ${plan.extra.count} 张（默认保留）`,
          plan.first
            ? "这些图片不在图床列表中。这是第一次同步，无法判断它们是图床已删除的旧图片，" +
                "还是自行添加的图片，因此默认保留；勾选的图片会被一并删除。"
            : "这些图片不在图床列表中，也不是此前从图床同步来的，同步不会改动它们；" +
                "勾选的图片会被一并删除。",
          plan.extra,
          deletes,
          "它们会被保留。",
        );

        syncStart();
        show(
          h(
            "p",
            null,
            `图床列表共 ${plan.remote_images} 张图片，本地共 ${plan.local_images} 张，` +
              `其中 ${plan.matched} 张两边一致。`,
          ),
          plan.sizes
            ? null
            : h(
                "p",
                { class: "notice" },
                "图床未提供图片大小清单（sizes.txt），本次仅按文件名对照，" +
                  "无法发现内容已被替换的同名图片。",
              ),
          plan.state === "synced"
            ? h(
                "p",
                { class: "notice" },
                "本地图片已与图床一致，没有需要下载、更新或删除的图片。",
              )
            : null,
          plan.download.count
            ? nameList(`将下载图床新增的图片 ${plan.download.count} 张`, plan.download)
            : null,
          plan.update.count
            ? nameList(
                `将更新图床已替换的图片 ${plan.update.count} 张（同名、大小不同）`,
                plan.update,
                true,
              )
            : null,
          plan.removed.count
            ? nameList(
                `将删除图床已删除的图片 ${plan.removed.count} 张`,
                plan.removed,
                true,
              )
            : null,
          differBlock,
          extraBlock,
          plan.skipped
            ? h(
                "p",
                { class: "hint" },
                `图床列表中有 ${plan.skipped} 个文件名无法用于本地保存（含不允许的字符或重名），已跳过。`,
              )
            : null,
          plan.many_removed
            ? h(
                "p",
                { class: "notice warn" },
                "此前从图床同步的图片中有较多不在这次的图床列表中，可能是图床列表不完整。" +
                  "请先确认插件设置中的「图片列表 URL」没有配置错误。",
              )
            : null,
          !plan.local_images && plan.download.count
            ? h(
                "p",
                { class: "notice warn" },
                "本地目前没有图片。同步完成后，抽老婆将改为仅使用本地图片。",
              )
            : null,
          warning,
          actions(button("取消", () => close()), start),
        );
      }

      // ---- 第一步 ----
      if (resume) {
        poll();
      } else {
        bridge
          .apiPost("sync/preview", {})
          .then((plan) => open && showPlan(plan))
          .catch((error) => open && fail(error));
      }
      return [h("h2", null, "与图床同步"), body];
    },
    { wide: true },
  ).then(async () => {
    open = false;
    clearTimeout(timer);
    // 同步可能替换了本地图片的内容：页面里留着的缩略图不能再用
    thumbCache.clear();
    thumbTried.clear();
    // 同步可能改动了本地图片，也可能还在后台进行：重新获取本地图片页的内容
    await afterLocalChange();
  });
}

// ---------- 外观 ----------
// 日间 / 夜间由右上角的按钮切换，不是插件配置项。没有手动切换过时跟随 WebUI 的亮暗主题。
// 记在服务器上的值：auto=跟随 WebUI，light / dark=固定为日间 / 夜间。

/** WebUI 现在是亮色还是暗色；AstrBot 没有告知时看它写在 <html> 上的 data-theme */
function webuiSkin() {
  const context = bridge && bridge.getContext ? bridge.getContext() : null;
  if (context && typeof context.isDark === "boolean") return context.isDark ? "dark" : "light";
  return document.documentElement.dataset.theme === "dark" ? "dark" : "light";
}

/** 面板现在显示的是日间还是夜间 */
function currentSkin() {
  return state.theme === "light" || state.theme === "dark" ? state.theme : webuiSkin();
}

/** 给 <html> 写上 data-skin，样式表据此选用日间或夜间的配色 */
function applyTheme() {
  document.documentElement.dataset.skin = currentSkin();
}

/** 右上角的日间 / 夜间切换按钮：显示的是点了之后会换成的那一种 */
function themeButton() {
  const target = currentSkin() === "dark" ? "light" : "dark";
  const label = target === "dark" ? "夜间" : "日间";
  return h(
    "button",
    {
      class: "btn theme",
      type: "button",
      title: `切换到${label}外观`,
      "aria-label": `切换到${label}外观`,
      onclick: () => setSkin(target),
    },
    h("i", { class: target === "dark" ? "ico moon" : "ico sun", "aria-hidden": "true" }),
    label,
  );
}

/** 切换日间 / 夜间：立即生效，并记到服务器上，下次打开仍然是它 */
async function setSkin(skin) {
  // 换成的正好是 WebUI 现在的主题时，恢复为跟随 WebUI
  state.theme = skin === webuiSkin() ? "auto" : skin;
  applyTheme();
  render();
  try {
    await bridge.apiPost("theme", { theme: state.theme });
  } catch (error) {
    toast(`外观已切换，但未能保存，刷新页面后会恢复：${errorText(error)}`, true);
  }
}

// ---------- 设置 ----------
// 设置页按后端给的配置定义生成，修改的是插件配置本身。输入时只更新草稿，不重画页面
// （重画会让输入框失去焦点）；未保存的修改数显示在页面底部的操作条中。

let settingsSeq = 0;
let settingsDockEl = null;
let settingsCountEl = null;

async function loadSettings() {
  const seq = ++settingsSeq;
  try {
    const data = await bridge.apiGet("settings");
    if (seq !== settingsSeq) return;
    state.settings = data;
    state.settingsFailed = "";
  } catch (error) {
    if (seq !== settingsSeq) return;
    state.settingsFailed = errorText(error);
  }
  render();
}

function settingValue(key) {
  return key in state.draft ? state.draft[key] : state.settings.values[key];
}

/** 记下一项修改；改回了原来的值就不算修改 */
function setDraft(key, value) {
  if (JSON.stringify(value) === JSON.stringify(state.settings.values[key])) {
    delete state.draft[key];
  } else {
    state.draft[key] = value;
  }
  syncSettingsDock();
}

/** 记下一条文案的修改（文案按组保存，只提交改过的几条） */
function setDraftText(key, sub, value) {
  const group = { ...(state.draft[key] || {}) };
  if (value === state.settings.values[key][sub]) delete group[sub];
  else group[sub] = value;
  if (Object.keys(group).length) state.draft[key] = group;
  else delete state.draft[key];
  syncSettingsDock();
}

function draftCount() {
  const schema = state.settings ? state.settings.schema : {};
  let count = state.invalid.size;
  for (const [key, value] of Object.entries(state.draft)) {
    const isTexts = schema[key] && schema[key].type === "object";
    count += isTexts ? Object.keys(value).length : 1;
  }
  return count;
}

/** 有未保存的修改时，页面底部的操作条 */
function settingsDock() {
  if (state.tab !== "settings" || !state.settings) {
    settingsDockEl = null;
    return null;
  }
  settingsCountEl = h("b", null, "0");
  settingsDockEl = h(
    "div",
    { class: "dock", role: "region", "aria-label": "未保存的修改" },
    h("span", null, "有 ", settingsCountEl, " 项修改尚未保存"),
    button("放弃修改", discardSettings, "small"),
    button("保存", saveSettings, "small primary"),
  );
  syncSettingsDock();
  return settingsDockEl;
}

function syncSettingsDock() {
  if (!settingsDockEl) return;
  const count = draftCount();
  settingsDockEl.hidden = !count;
  settingsCountEl.textContent = String(count);
}

function discardSettings() {
  state.draft = {};
  state.invalid.clear();
  render();
}

async function saveSettings() {
  if (state.busy) return;
  if (state.invalid.size) {
    const [key] = state.invalid;
    toast(`「${state.settings.schema[key].description || key}」需要填写数字`, true);
    return;
  }
  if (!Object.keys(state.draft).length) return;
  state.busy = true;
  try {
    state.settings = await bridge.apiPost("settings/save", { values: state.draft });
    state.draft = {};
    toast("设置已保存并生效");
  } catch (error) {
    toast(errorText(error), true);
    return;
  } finally {
    state.busy = false;
  }
  // 每日次数上限等会显示在其他页面，一并重新获取
  await loadOverview();
}

/** 一个配置项的输入控件，按配置定义里的类型选择 */
function settingControl(key, spec) {
  const value = settingValue(key);
  const name = spec.description || key;
  const options = spec.options;
  const labelOf = (option, index) => (spec.labels || [])[index] || option;

  if (spec.type === "bool") {
    const input = h("input", { type: "checkbox", checked: value === true, "aria-label": name });
    input.addEventListener("change", () => setDraft(key, Boolean(input.checked)));
    return h("label", { class: "switch" }, input, h("span"));
  }
  if (spec.type === "string" && options) {
    const select = h(
      "select",
      { "aria-label": name },
      options.map((option, index) =>
        h("option", { value: option, selected: option === value }, labelOf(option, index)),
      ),
    );
    select.addEventListener("change", () => setDraft(key, select.value));
    return select;
  }
  if (spec.type === "list" && options) {
    const picked = new Set(value);
    return options.map((option, index) => {
      const input = h("input", { type: "checkbox", checked: picked.has(option) });
      const chip = h(
        "label",
        { class: picked.has(option) ? "pick-chip on" : "pick-chip" },
        input,
        labelOf(option, index),
      );
      input.addEventListener("change", () => {
        if (input.checked) {
          picked.add(option);
          chip.classList.add("on");
        } else {
          picked.delete(option);
          chip.classList.remove("on");
        }
        setDraft(
          key,
          options.filter((item) => picked.has(item)),
        );
      });
      return chip;
    });
  }
  if (spec.type === "list") {
    const area = h(
      "textarea",
      { rows: 4, placeholder: "每行填写一个", "aria-label": name },
      value.join("\n"),
    );
    area.addEventListener("input", () =>
      setDraft(
        key,
        area.value
          .split(/\r?\n/)
          .map((line) => line.trim())
          .filter(Boolean),
      ),
    );
    return area;
  }
  if (spec.type === "int" || spec.type === "float") {
    const [min, max] = state.settings.ranges[key] || [];
    const input = h("input", {
      type: "number",
      value: String(value),
      min,
      max,
      step: spec.type === "int" ? 1 : 0.01,
      "aria-label": name,
    });
    input.addEventListener("input", () => {
      const raw = input.value.trim();
      const number = Number(raw);
      if (raw === "" || !Number.isFinite(number)) {
        state.invalid.add(key);
        input.classList.add("invalid");
        delete state.draft[key];
        syncSettingsDock();
        return;
      }
      state.invalid.delete(key);
      input.classList.remove("invalid");
      setDraft(key, number);
    });
    return input;
  }
  const input = h("input", {
    type: "text",
    value,
    placeholder: spec.default || "",
    maxlength: 1000,
    "aria-label": name,
  });
  input.addEventListener("input", () => setDraft(key, input.value.trim()));
  return input;
}

function settingRow(spec, fallbackName, control, wide) {
  return h(
    "div",
    { class: wide ? "setting wide" : "setting" },
    h(
      "div",
      null,
      h("div", { class: "label" }, spec.description || fallbackName),
      spec.hint ? h("div", { class: "help" }, spec.hint) : null,
    ),
    h("div", { class: "control" }, control),
  );
}

/** 一组文案（回复文案、提示文案）：条目较多，默认收起 */
function textsBlock(key, spec) {
  const items = Object.entries(spec.items || {});
  const details = h(
    "details",
    { class: "texts", open: state.textsOpen.has(key) },
    h("summary", null, `共 ${items.length} 条文案，点击展开或收起`),
    items.map(([sub, child]) => {
      const drafted = state.draft[key] && sub in state.draft[key];
      const input = h("input", {
        type: "text",
        class: "grow",
        value: drafted ? state.draft[key][sub] : state.settings.values[key][sub],
        placeholder: child.default || "",
        maxlength: 1000,
        "aria-label": child.description || sub,
      });
      input.addEventListener("input", () => setDraftText(key, sub, input.value));
      return settingRow(child, sub, input, true);
    }),
  );
  details.addEventListener("toggle", () => {
    if (details.open) state.textsOpen.add(key);
    else state.textsOpen.delete(key);
  });
  return [spec.hint ? h("p", { class: "hint" }, spec.hint) : null, details];
}

function settingsView() {
  const settings = state.settings;
  if (!settings) {
    return h(
      "div",
      { class: "empty" },
      state.settingsFailed
        ? `设置获取失败：${state.settingsFailed}。请点击右上角的「刷新」重试。`
        : "加载中…",
    );
  }
  return h(
    "div",
    null,
    h(
      "p",
      { class: "notice" },
      "此处修改的是插件配置本身，与 AstrBot 插件配置页中的内容相同。保存后立即生效，无需重载插件。",
    ),
    settings.groups.map((group) =>
      h(
        "div",
        { class: "panel" },
        secTitle(group.title),
        group.keys.map((key) => {
          const spec = settings.schema[key];
          if (!spec) return null;
          if (spec.type === "object") return textsBlock(key, spec);
          // 多选、多行和较长的文字：输入控件单独占一行
          const wide = spec.type === "list" || (spec.type === "string" && !spec.options);
          return settingRow(spec, key, settingControl(key, spec), wide);
        }),
      ),
    ),
  );
}

// ==================== 启动 ====================

async function start() {
  if (!bridge) {
    app.replaceChildren(
      h("p", { class: "hint" }, "该页面需从 AstrBot WebUI 的插件详情页打开。"),
    );
    return;
  }
  await bridge.ready();
  applyTheme();
  // WebUI 切换亮暗主题时，跟随 WebUI 的面板跟着切换，右上角的按钮也要跟着变
  if (bridge.onContext) {
    bridge.onContext(() => {
      applyTheme();
      render();
    });
  }
  await loadOverview();
}

start().catch((error) => {
  app.replaceChildren(h("p", { class: "hint" }, `页面加载失败：${errorText(error)}`));
});
