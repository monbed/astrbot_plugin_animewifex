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
  const views = { groups: groupsView, pool: poolView, local: localView };
  // 没有选中本地图片时底部的操作条是 null，不能交给 replaceChildren
  app.replaceChildren(...[header(), views[state.tab](), selectionDock()].filter(Boolean));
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
        ? `抽老婆用的是${source}：${pool.characters} 位角色、${pool.images} 张图片`
        : "还没有拿到图片列表");
  }
  const selectTab = (id) => {
    state.tab = id;
    render();
    if (id === "pool" && !state.pool) loadPool(1);
    if (id === "local" && !state.local) loadLocal(1);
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
      button("刷新", refresh, "refresh"),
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
      state.failed ? `数据没有取到：${state.failed}。点右上角的「刷新」再试一次。` : "加载中…",
    );
  }
  if (!overview.groups.length) {
    return h(
      "div",
      { class: "empty" },
      "还没有任何群的数据。在群里发送「抽老婆」之后，那个群就会出现在这里。",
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
        state.loading ? "加载中…" : "这个群的数据没有取到，点右上角的「刷新」再试一次。",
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
      "nav",
      { class: "tabs sub" },
      SECTIONS.map(([id, label]) => tabButton(id, label, state.section, selectSection)),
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
      "今天抽了老婆",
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
    statCard("有图鉴的群友", collectors, "人"),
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
              res.ntr_on ? "已开启这个群的牛老婆功能" : "已关闭这个群的牛老婆功能",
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
    return h("div", { class: "empty" }, "今天这个群还没有人抽老婆。");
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
    return h("div", { class: "empty" }, "这个群还没有图鉴记录。");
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
      secTitle("群友", "点一行查看 TA 的图鉴"),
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
              h("th", null, "群友"),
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
          ? h("p", { class: "hint mt" }, `共 ${board.total} 人上榜，这里列出前 ${board.items.length} 名`)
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
              lines: `把 ${row.name} 今天的${what}次数清零？TA 今天可以重新用满次数。`,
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
              lines: `取消 ${swap.name} 向 ${swap.target_name} 发起的交换请求？今天发起的请求会把次数还给 TA。`,
              confirm: "取消这条请求",
              danger: true,
            });
            if (ok) {
              mutate("swap/cancel", { gid, uid: swap.uid }, (res) =>
                res.refunded ? "已取消这条交换请求，次数已返还" : "已取消这条交换请求",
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
      secTitle("今天用掉的次数", "已用 / 上限"),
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
                  h("th", null, "群友"),
                  USAGE.map(([, label]) => h("th", { class: "num" }, label)),
                  h("th", null, "操作"),
                ),
              ),
              h("tbody", null, usageRows),
            ),
          )
        : h("p", { class: "hint" }, "今天还没有人用过牛老婆、换老婆、重置或交换的次数。"),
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
        : h("p", { class: "hint" }, "现在没有待处理的交换请求。"),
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
      "图床给图片改名或删图之后，图鉴里按旧名字记下的角色会一直留着。",
      "先预览要处理哪些记录，确认后才会执行；执行前自动备份这个群的图鉴文件。",
      "规则和群里的管理员指令「清理图鉴」相同。",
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
    return h("p", { class: "notice" }, "这个群还没有图鉴记录，不需要清理。");
  }
  if (result.state === "clean") {
    return h(
      "p",
      { class: "notice" },
      `这个群图鉴的 ${result.total} 条记录都能在图片列表里找到，没有需要清理的旧记录。`,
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
          "图鉴或图片列表在预览之后变了，这次没有执行。请按下面新的预览重新核对。",
        )
      : null,
    h(
      "p",
      { class: "notice" },
      done
        ? `清理完成：处理了 ${result.stale} 条旧记录，涉及 ${result.users} 人。` +
            `清理前的图鉴已备份为数据目录下的 ${result.backup}`
        : `图片列表共 ${result.pool_size} 位角色，这个群图鉴的 ${result.total} 条记录里` +
            `有 ${result.stale} 条对不上，涉及 ${result.users} 人。`,
    ),
    !done && result.majority
      ? h(
          "p",
          { class: "notice warn" },
          "超过一半的记录都对不上，请先确认图片列表地址和本地图片没有配错。",
        )
      : null,
    exact.length
      ? [
          h("h3", null, `写法变了 ${result.renamed - result.renamed_guess} 条，改成新名字`),
          renameList(exact),
        ]
      : null,
    guessed.length
      ? [
          h(
            "h3",
            null,
            `作品改名 ${result.renamed_guess} 条，按角色名认出，改成新名字（请留意是不是同一个角色）`,
          ),
          renameList(guessed),
        ]
      : null,
    result.remove.length
      ? [
          h("h3", null, `删除 ${result.removed} 条，图片列表里已经没有`),
          h(
            "ul",
            { class: "changes" },
            result.remove.map((name) => h("li", null, name)),
          ),
        ]
      : null,
    hidden > 0 ? h("p", { class: "hint" }, `另有 ${hidden} 个角色没有在这里列出。`) : null,
    done
      ? null
      : button(
          "确认执行",
          async () => {
            const ok = await confirmDialog({
              title: "清理图鉴",
              lines: [
                `按上面的预览处理 ${result.stale} 条旧记录。`,
                "执行前会自动备份这个群的图鉴文件。",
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
      "还没有拿到图片列表。在群里抽一次老婆之后再来看；一直没有的话，请检查插件配置里的「图片列表 URL」，或者到「本地图片」里上传。",
    );
  } else if (!pool.items.length) {
    body = h("div", { class: "empty" }, `没有找到和「${state.poolQuery}」有关的角色。`);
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
      secTitle("图库浏览", "现在抽老婆会抽到的角色"),
      form,
      h(
        "p",
        { class: "hint mt" },
        `共 ${pool.characters} 位角色、${pool.images} 张图片，来自 ${pool.sources} 部作品`,
        state.poolQuery ? `；找到 ${pool.matched} 位` : "",
        "。同一角色的多张图片算一位。",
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
  if (BAD_NAME_CHARS.test(source + chara)) return '名字里不能有 \\ / : * ? " < > | 这些字符';
  if ((source + chara).includes("!")) return "名字里不能有半角的 !，它是作品和角色之间的分隔符";
  if ((source || chara).startsWith(".")) return "名字不能以点开头";
  return "";
}

function nameFields(model, onInput) {
  const source = h("input", {
    type: "text",
    class: "source-input",
    value: model.source,
    placeholder: "作品（可以不填）",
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
    h("b", null, "把图片拖到这里，或者"),
    button("选择图片", () => picker.click(), "primary"),
    h(
      "span",
      { class: "hint" },
      `支持 JPG、PNG、WebP、GIF、BMP，单张不超过 ${formatBytes(local.max_upload_bytes)}；上传前可以填作品和角色名`,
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
    body = h("div", { class: "empty" }, "本地图片还是空的，上传几张试试吧。");
  } else if (!local.items.length) {
    body = h("div", { class: "empty" }, `没有找到和「${state.localQuery}」有关的图片。`);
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
      h(
        "p",
        { class: local.images ? "notice" : "notice warn" },
        local.images
          ? `抽老婆现在只用这里的 ${local.images} 张图片` +
              (local.remote_images ? `，图床列表里的 ${local.remote_images} 张不参与。` : "。") +
              "把这里的图片全部删掉，就会改回使用图床。"
          : "这里一张图片都没有，抽老婆用的是图床的图片列表。" +
            "注意：只要这里有了图片，抽老婆就只用这里的图片，不再使用图床。",
      ),
      zone,
    ),
    local.images
      ? h(
          "div",
          { class: "panel" },
          form,
          h(
            "p",
            { class: "hint mt" },
            `共 ${local.images} 张图片、${local.characters} 位角色，占用 ${formatBytes(local.bytes)}`,
            state.localQuery ? `；找到 ${local.matched} 张` : "",
            "。点图片左上角的圆圈可以多选。",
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
      names.length === 1 ? `删除「${names[0]}」？` : `删除选中的 ${names.length} 张图片？`,
      "文件会从数据目录里删掉，不能恢复。图鉴里已经解锁的记录不受影响。",
      used ? `其中 ${used} 张今天被群友抽到了，删除后今天查老婆时发不出这张图。` : "",
      all ? "这是本地的全部图片，删完之后抽老婆会改回使用图床的图片列表。" : "",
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
      toast(`删除了 ${result.removed} 张，有 ${result.failed.length} 张没删掉，原因见 AstrBot 日志`, true);
    } else {
      toast(
        result.left
          ? `已删除 ${result.removed} 张图片`
          : `已删除 ${result.removed} 张图片，本地图片已清空，抽老婆改回使用图床`,
      );
    }
  } catch (error) {
    toast(errorText(error), true);
  } finally {
    state.busy = false;
  }
  await afterLocalChange();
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
        h("h2", null, "给图片改名"),
        h("p", { class: "hint" }, `现在的文件名：${item.img}`),
        h("label", { class: "field" }, h("span", null, "作品"), fields.source),
        h("label", { class: "field" }, h("span", null, "角色名"), fields.chara),
        item.used
          ? h("p", { class: "notice warn" }, "这张图片今天被群友抽到了，改名后今天查老婆时发不出这张图。")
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
        ? "已改名。图鉴里按旧名字记下的记录，可以到群数据的「清理图鉴」里处理"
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
      row.message = "这不是图片，不会上传";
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
        start.textContent = running ? "正在上传…" : ready ? `上传 ${ready} 张` : "没有要上传的了";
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
            setRow(row, "exists", `已经有同名的图片 ${result.name}`);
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
          "替换原来的",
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
        placeholder: "给下面每一张填同一个作品名",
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
          "文件名会存成「作品!角色」的样子，抽到时显示为「来自《作品》的角色」。作品可以不填。",
        ),
        rows.length > 1
          ? h("div", { class: "row mt" }, shared, button("填到每一张", applyShared, "small"))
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
        ? `已添加 ${changed} 张图片，从现在起抽老婆只用本地图片`
        : `已添加 ${changed} 张图片`,
    );
    await afterLocalChange();
  });
}

// ==================== 启动 ====================

async function start() {
  if (!bridge) {
    app.replaceChildren(
      h("p", { class: "hint" }, "这个页面要从 AstrBot WebUI 的插件详情页里打开。"),
    );
    return;
  }
  await bridge.ready();
  await loadOverview();
}

start().catch((error) => {
  app.replaceChildren(h("p", { class: "hint" }, `页面加载失败：${errorText(error)}`));
});
