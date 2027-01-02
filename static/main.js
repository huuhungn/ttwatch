const tiktokUrl = (c) => `https://www.tiktok.com/@${c.unique_id || c.username}`;
const videosUrl = (c) => `${location.origin}/videos?u=${encodeURIComponent(c.username)}`;
let worker = {};
let sparks = {}; // username -> [follow...] for the trend column
const pendingDelete = new Map(); // hidden channels -> the names deleted with them, deleted for real only once the undo window expires
let firstLoad = true;

// Remediation hints for common errors; the original message is still shown verbatim.
function errorHint(msg) {
  const m = (msg || "").toLowerCase();
  if (m.includes("captcha")) return "TikTok yêu cầu xác minh. Quét lại: cửa sổ trình duyệt sẽ tự hiện để bạn giải captcha (hoặc bật \"Hiện cửa sổ trình duyệt\" trong Cài đặt); giải xong tool tự chạy tiếp.";
  if (m.includes("không tồn tại")) return "Kênh không tồn tại hoặc bị khóa – kiểm tra lại username.";
  if (m.includes("bị dừng")) return "Lần chạy trước bị tắt giữa chừng – hãy cập nhật lại.";
  if (m.includes("timeout") || m.includes("net::") || m.includes("đã thử")) return "Lỗi mạng hoặc TikTok phản hồi chậm – thử lại sau.";
  if (m.includes("hồ sơ trình duyệt")) return "Một cửa sổ trình duyệt khác đang giữ hồ sơ của tool – hãy tắt nó rồi thử lại.";
  return "";
}

function statusBadge(c) {
  if (c.status === "running") {
    const w = worker.current?.username === c.username ? worker.current : null;
    if (w?.total) return `<span class="badge run"><span class="spin"></span>Cập nhật view · ${nf.format(w.videos)}/${nf.format(w.total)}</span>`;
    return `<span class="badge run"><span class="spin"></span>Đang quét${w?.videos ? ` · ${nf.format(w.videos)} video` : "…"}</span>`;
  }
  if (c.status === "queued") return '<span class="badge">Đang chờ</span>';
  if (c.status === "error") {
    const hint = errorHint(c.message);
    return `<span class="badge err" title="${esc(c.message + (hint ? "\n\n" + hint : ""))}">⚠ ${esc(c.message || "Lỗi")}</span>`;
  }
  if (c.message) return `<span class="badge" title="${esc(c.message)}">ⓘ ${esc(c.message)}</span>`;
  return '<span class="badge ok">✓ Xong</span>';
}

// Follower change over the trend line in percent, one decimal; null when there is nothing to compare.
function trendPct(u) {
  const s = sparks[u];
  return s?.length > 1 && s[0] ? Math.round((s[s.length - 1] / s[0] - 1) * 1000) / 10 : null;
}

const pctLabel = (p) => `${p > 0 ? "+" : p < 0 ? "−" : ""}${nf.format(Math.abs(p))}%`;

// Short form of the status for the pinned username cell, which stays visible when the table scrolls sideways.
function stateMark(c) {
  if (c.status === "running") return '<span class="spin" title="Đang quét"></span>';
  if (c.status === "queued") return '<span class="mark muted" title="Đang chờ quét">◷</span>';
  if (c.status !== "error") return "";
  const hint = errorHint(c.message);
  return `<span class="mark err" title="${esc((c.message || "Lỗi") + (hint ? "\n\n" + hint : ""))}">⚠<span class="sr-only">Lỗi</span></span>`;
}

// What a channel can lead the list in, most telling first: [value, label, text].
const LEADS = [
  [(c) => (c.followers >= 500 ? trendPct(c.username) : null), "Tăng nhanh nhất", pctLabel], // small channels jump by large percents
  [(c) => c.er, "Tương tác cao nhất", (v) => v.toFixed(2).replace(".", ",") + "%"],
  [(c) => c.top_views, "Video nhiều view nhất", Charts.full],
  [(c) => c.posts_7d, "Đăng nhiều nhất", (v) => `${nf.format(v)} video/7 ngày`],
];
let leadCache = {};

// The best value per LEADS entry, null when nobody stands out. Every row asks for it, so it is kept until the data changes.
function leadMax() {
  const rows = rowsNow();
  if (leadCache.rows !== rows || leadCache.sparks !== sparks) {
    const tracked = rows.filter((c) => c.status !== "error"); // the numbers of a broken channel are old
    const max = LEADS.map(([value]) => {
      const v = tracked.map(value).filter((x) => x != null);
      const top = Math.max(...v);
      return v.length > 1 && top > 0 && top > Math.min(...v) ? top : null;
    });
    leadCache = { rows, sparks, max };
  }
  return leadCache.max;
}

function highlight(c) {
  const max = leadMax();
  const i = c.status === "error" ? -1 : LEADS.findIndex(([value], k) => max[k] !== null && value(c) === max[k]);
  if (i >= 0) return `<span class="tag">${LEADS[i][1]} · ${LEADS[i][2](max[i])}</span>`;
  const hl = (text) => `<span class="hl">${text}</span>`;
  const daysAgo = (ts) => (Date.now() / 1000 - ts) / 86400;
  // last_post is the newest video the tool has read, so it says nothing when the list was not read lately.
  const read = c.status !== "error" && !c.private && daysAgo(c.updated_at) < 3;
  if (read && c.last_post && daysAgo(c.last_post) > 14) return hl(`${nf.format(Math.floor(daysAgo(c.last_post)))} ngày chưa đăng`);
  if (c.avg_views && c.top_views >= 3 * c.avg_views) return hl(`Video top gấp ${nf.format(Math.round((c.top_views / c.avg_views) * 10) / 10)}× trung bình`);
  if (c.posts_7d > 0) return hl(`${nf.format(c.posts_7d)} video trong 7 ngày`);
  const s = sparks[c.username];
  if (!(s?.length > 1)) return '<span class="muted">–</span>';
  const d = s[s.length - 1] - s[0];
  if (!d) return hl("Follow không đổi");
  // "gần đây": with a gap between scans the first point can be much younger than 30 days, and sparks has no dates.
  return hl(`${d > 0 ? "+" : "−"}${nf.format(Math.abs(d))} follow ${daysAgo(c.added_at) < 30 ? "từ khi theo dõi" : "gần đây"}`);
}

const columns = [
  { key: "stt", label: "#", align: "r", nosort: true, fixed: true, render: (r, i) => `<span class="muted">${i + 1}</span>` },
  {
    key: "username", label: "Username", fixed: true,
    get: (r) => (r.unique_id || r.username).toLowerCase(),
    render: (r) =>
      `<div class="user-cell">${r.avatar ? `<img class="avatar" src="${esc(r.avatar)}" referrerpolicy="no-referrer" loading="lazy" onerror="this.style.visibility='hidden'">` : '<span class="avatar ph"></span>'}` +
      `<a class="uname" href="${esc(tiktokUrl(r))}" target="_blank">@${esc(r.unique_id || r.username)}</a>${stateMark(r)}</div>`,
  },
  { key: "nickname", label: "Tên kênh", render: (r) => `<span class="wrap-cell" style="display:inline-block;vertical-align:bottom">${esc(r.nickname) || '<span class="muted">–</span>'}</span>${r.verified ? '<span class="tick" title="Tick xanh">✔</span>' : ""}` },
  { key: "followers", label: "Follow", align: "r", title: "Số người theo dõi (kèm mức tăng so với lần cập nhật trước)", render: (r) => fmtNum(r.followers) + fmtDelta(r.d_followers) },
  {
    key: "trend", label: "Xu hướng 30 ngày", title: "Biến động follow từ lần quét đầu tiên trong 30 ngày qua (sắp xếp theo %)",
    get: (r) => trendPct(r.username),
    render: (r) => {
      const p = trendPct(r.username);
      const cls = Math.abs(p) < 0.5 ? "muted" : p > 0 ? "delta up" : "delta down";
      return Charts.spark(sparks[r.username]) + (p === null ? "" : ` <span class="${cls}">${pctLabel(p)}</span>`);
    },
  },
  { key: "highlight", label: "Nổi bật", nosort: true, title: "Con số đáng chú ý nhất của kênh. Nhãn màu: kênh dẫn đầu danh sách ở chỉ số đó.", render: highlight },
  { key: "d_followers", label: "+Follow", align: "r", hidden: true, title: "Tăng follow so với lần cập nhật trước", render: (r) => fmtDelta(r.d_followers) || '<span class="muted">–</span>' },
  { key: "likes", label: "Lượt thích", align: "r", title: "Tổng tim của kênh (kèm mức tăng so với lần cập nhật trước)", render: (r) => fmtNum(r.likes) + fmtDelta(r.d_likes) },
  { key: "total_views", label: "Tổng view", align: "r", title: "Tổng view của các video đã quét (kèm mức tăng so với lần cập nhật trước)", render: (r) => fmtNum(r.total_views) + fmtDelta(r.d_views) },
  { key: "d_views", label: "+View", align: "r", hidden: true, title: "Tăng view so với lần cập nhật trước", render: (r) => fmtDelta(r.d_views) || '<span class="muted">–</span>' },
  {
    key: "video_count", label: "Số video", align: "r", title: "Số video đã quét / số video kênh",
    render: (r) => (r.video_count != null && r.scanned < r.video_count ? `<span class="muted">${nf.format(r.scanned)}/</span>` : "") + fmtNum(r.video_count),
  },
  { key: "avg_views", label: "View TB/video", align: "r", render: (r) => fmtNum(r.avg_views) },
  { key: "er", label: "Tương tác %", align: "r", title: "(Tim + bình luận + chia sẻ + lưu) / view của các video", render: (r) => (r.er != null ? r.er.toFixed(2).replace(".", ",") + "%" : '<span class="muted">–</span>') },
  { key: "top_views", label: "View cao nhất", align: "r", title: "View của video cao nhất", render: (r) => fmtNum(r.top_views) },
  { key: "posts_7d", label: "Video 7 ngày", align: "r", title: "Số video đăng trong 7 ngày qua", render: (r) => fmtNum(r.posts_7d) },
  { key: "posts_30d", label: "Video 30 ngày", align: "r", hidden: true, render: (r) => fmtNum(r.posts_30d) },
  { key: "views_30d", label: "View 30 ngày", align: "r", title: "Tổng view của các video đăng trong 30 ngày qua", render: (r) => fmtNum(r.views_30d) },
  { key: "last_post", label: "Đăng gần nhất", render: (r) => `<span title="${r.last_post ? fmtDate(r.last_post, true) : ""}">${fmtAgo(r.last_post)}</span>` },
  { key: "following", label: "Following", align: "r", hidden: true, render: (r) => fmtNum(r.following) },
  { key: "group_name", label: "Nhóm", render: (r) => (r.group_name ? `<span class="tag">${esc(r.group_name)}</span>` : "") },
  { key: "note", label: "Ghi chú", render: (r) => `<span class="wrap-cell" style="display:inline-block;vertical-align:bottom" title="${esc(r.note)}">${esc(r.note)}</span>` },
  { key: "bio", label: "Bio", hidden: true, render: (r) => `<span class="wrap-cell" style="display:inline-block;vertical-align:bottom" title="${esc(r.bio)}">${esc(r.bio)}</span>` },
  { key: "bio_link", label: "Link bio", hidden: true, render: (r) => (r.bio_link ? `<a href="${esc(/^https?:/.test(r.bio_link) ? r.bio_link : "https://" + r.bio_link)}" target="_blank">${esc(r.bio_link)}</a>` : "") },
  { key: "created_at", label: "Ngày tạo kênh", hidden: true, render: (r) => fmtDate(r.created_at) },
  { key: "added_at", label: "Ngày thêm", hidden: true, render: (r) => fmtDate(r.added_at, true) },
  { key: "updated_at", label: "Cập nhật", render: (r) => `<span title="${r.updated_at ? fmtDate(r.updated_at, true) : ""}">${fmtAgo(r.updated_at)}</span>` },
  { key: "status", label: "Trạng thái", get: (r) => r.status + r.message, render: statusBadge },
];

const table = new DataTable({
  el: $("#table"),
  columns,
  rowKey: (r) => r.username,
  storageKey: "channels-table",
  rowClass: (r) => (r.status === "error" ? "err" : ""), // its numbers are old
  onOpen: (r) => openUrls([videosUrl(r)]),
  onContextMenu: (e, sel) => showMenu(e.clientX, e.clientY, sel),
  onSelectionChange: updateStatusbar,
});
table.emptyText =
  '<div style="font-size:15px;font-weight:600;color:var(--text);margin-bottom:6px">Chưa có kênh nào</div>' +
  "Dán link hoặc username vào ô phía trên rồi bấm <b>Thêm kênh</b>, hoặc dùng <b>Nhập</b> để thêm từ file.<br>" +
  '<span class="muted">Tool chỉ đọc trang công khai của TikTok. Bấm <kbd>?</kbd> để xem phím tắt.</span>';

function showMenu(x, y, sel) {
  const n = sel.length;
  const names = sel.map((c) => c.unique_id || c.username);
  const label = n === 1 ? `@${names[0]}` : `${n} kênh đã chọn`;
  ContextMenu.show(x, y, [
    { header: label },
    { icon: "↗", label: n === 1 ? "Mở kênh này" : `Mở ${n} kênh`, action: () => openUrls(sel.map(tiktokUrl)) },
    { icon: "▤", label: n === 1 ? "Mở danh sách video" : `Mở danh sách video (${n} tab)`, hint: "Enter", action: () => openUrls(sel.map(videosUrl)) },
    { icon: "📈", label: "Biểu đồ và phân tích", hint: "Space", action: () => openDrawer(sel[0]) },
    { icon: "⇄", label: "So sánh các kênh đã chọn", disabled: n < 2 || n > 6, action: () => openCompare(sel) },
    "-",
    { icon: "↻", label: "Cập nhật nhanh", hint: "F5", action: () => refresh(sel, QUICK) },
    { icon: "⟳", label: "Quét video theo số lượng / ngày…", action: () => scanChannels(sel) },
    { icon: "⟲", label: "Quét lại toàn bộ video", action: () => refresh(sel, { mode: "scan" }) },
    "-",
    { icon: "⧉", label: n === 1 ? "Sao chép username" : "Sao chép các username", hint: "Ctrl+C", action: () => copyText(names.join("\n")) },
    { icon: "🔗", label: n === 1 ? "Sao chép link kênh" : "Sao chép các link kênh", action: () => copyText(sel.map(tiktokUrl).join("\n")) },
    { icon: "▦", label: "Sao chép số liệu (dán vào Excel)", action: () => copyStats(sel) },
    "-",
    { icon: "#", label: "Gắn nhóm…", action: () => editGroup(sel) },
    { icon: "✎", label: "Ghi chú…", action: () => editNote(sel) },
    { icon: "⬇", label: "Xuất Excel các kênh này", action: () => exportExcel(sel) },
    "-",
    { icon: "✕", label: n === 1 ? "Xóa kênh" : `Xóa ${n} kênh`, hint: "Del", danger: true, action: () => removeChannels(sel) },
  ]);
}

// ---------------------------------------------------------------- data

let lastJson = "";
async function load() {
  try {
    const data = await api("/api/channels");
    worker = data.worker;
    renderWorker();
    renderInterrupted(data.interrupted || 0);
    const rows = data.channels.filter((c) => !pendingDelete.has(c.username));
    const json = JSON.stringify([rows, [...pendingDelete.keys()]]);
    if (json !== lastJson) {
      lastJson = json;
      const before = firstLoad ? null : new Map(rowsNow().map((r) => [r.username, r]));
      window.channelRows = rows;
      table.setRows(rows);
      if (before) glowChanged(before);
      updateGroups(rows);
    }
    firstLoad = false;
  } catch (e) {
    $("#worker").innerHTML = '<span style="color:var(--down)">⚠ Tool đã tắt – hãy mở lại file ttwatch.exe</span>';
  }
}

// A number that changed since the last poll glows once; the new value is there from the first frame.
function glowChanged(before) {
  for (const tr of table.tbody.rows) {
    const now = table.view[+tr.dataset.i], old = before.get(now.username);
    for (const k of ["followers", "likes", "total_views"]) {
      if (old && old[k] != null && now[k] != null && old[k] !== now[k])
        tr.querySelector(`.col-${k}`)?.classList.add(now[k] > old[k] ? "glow-up" : "glow-down");
    }
  }
}
// A class left behind would play again each time its tab is shown.
table.tbody.addEventListener("animationend", (e) => e.target.classList.remove("glow-up", "glow-down"));

function renderInterrupted(n) {
  const b = $("#bannerInterrupted");
  b.hidden = !n;
  if (n) $("#bannerText").textContent = `${n} kênh bị dừng giữa chừng ở lần chạy trước (tool bị tắt khi đang quét).`;
}

async function loadSparks() {
  try {
    sparks = await api("/api/sparklines?days=30");
    table.render();
  } catch {}
}

function pauseText(p) {
  const m = Math.floor(p.seconds / 60);
  const left = m ? `${m} phút ${p.seconds % 60} giây` : `${p.seconds} giây`;
  return (p.reason === "captcha" ? "TikTok hiện captcha" : "TikTok chưa trả dữ liệu") + `, tool nghỉ ${left} rồi quét tiếp`;
}

// Same wording as scraper.duration_text.
function fmtDur(s) {
  const m = Math.floor(s / 60);
  return !m ? `${s} giây` : m < 10 && s % 60 ? `${m} phút ${s % 60} giây` : `${m} phút`;
}

let dismissedRun = 0; // `ended` of the finished-run summary the user closed

function finishedRunHtml() {
  const l = worker.last;
  // A run with failures stays visible longer: those are the ones a person must look at.
  if (!l || l.ended === dismissedRun || l.ago > (l.errors ? 3600 : 900)) return "";
  return `${l.errors ? "⚠" : "✓"} Quét xong ${nf.format(l.done)} kênh trong ${fmtDur(l.seconds)}` +
    (l.errors ? ` · <b style="color:var(--down)">${nf.format(l.errors)} kênh lỗi</b> (xem cột Trạng thái)` : "") +
    ' <button class="btn" id="btnDismissRun" type="button">Ẩn</button>';
}

function renderWorker() {
  const c = worker.current;
  if (!c && !worker.queue) {
    $("#worker").innerHTML = finishedRunHtml();
    const dismiss = $("#btnDismissRun");
    if (dismiss) dismiss.onclick = () => { dismissedRun = worker.last.ended; renderWorker(); };
    return;
  }
  const rest = worker.queue - (c ? 1 : 0);
  if (!c && worker.pause) {
    $("#worker").innerHTML =
      `<span title="Nghỉ lâu dần để TikTok không chặn quét">⏸ ${esc(pauseText(worker.pause))}</span>` +
      (rest > 0 ? ` · còn ${rest} kênh chờ` : "") +
      ' <button class="btn" id="btnResume" type="button">Quét tiếp ngay</button>';
    $("#btnResume").onclick = async () => {
      worker = (await api("/api/worker/resume", {})).worker;
      renderWorker();
    };
    return;
  }
  const b = worker.batch;
  const stalled = c?.stalled;
  $("#worker").innerHTML =
    (stalled
      ? '<span title="Kênh đang quét sẽ báo &quot;Bị dừng&quot; sau khi mở lại tool; quét lại kênh đó khi tool chạy lại.">⚠</span>'
      : '<span class="spin"></span>') +
    (c
      ? `<span title="${esc(c.label)}">${c.total ? "Đang cập nhật view" : "Đang quét"} <b>@${esc(c.username)}</b>` +
        (c.total ? ` · ${nf.format(c.videos)}/${nf.format(c.total)} video` : c.videos ? ` · ${nf.format(c.videos)} video` : "") +
        "</span>" +
        (stalled
          ? ` · <b style="color:var(--down)">Không thấy tiến triển trong ${fmtDur(c.idle)}, có thể đang bị treo. Nếu vẫn vậy, hãy tắt tool rồi mở lại.</b>`
          : c.step ? ` · <span class="muted">${esc(c.step)}</span>` : "") +
        ` · ${fmtDur(c.elapsed)}`
      : "Đang chuẩn bị…") +
    (rest > 0 ? ` · còn ${rest} kênh chờ` : "") +
    (b && b.total > 1 ? ` · đã xong ${b.done}/${b.total}` : "") +
    (b?.eta ? ` · còn khoảng ${fmtDur(b.eta)}` : "") +
    (b?.errors ? ` · <b style="color:var(--down)">${b.errors} lỗi</b>` : "");
}

function updateStatusbar(sel) {
  const rows = sel.length ? sel : table.view;
  const sum = (k) => rows.reduce((a, r) => a + (r[k] || 0), 0);
  $("#statusbar").innerHTML =
    (sel.length ? `Đã chọn <b>${sel.length}</b>/${table.view.length} kênh` : `<b>${table.view.length}</b> kênh`) +
    `<span>Follow: <b>${fmtNum(sum("followers"))}</b></span>` +
    `<span>Lượt thích: <b>${fmtNum(sum("likes"))}</b></span>` +
    `<span>Tổng view: <b>${fmtNum(sum("total_views"))}</b></span>` +
    `<span>Video: <b>${fmtNum(sum("video_count"))}</b></span>` +
    `<span class="muted">Chuột phải để xem menu · kéo chuột / Shift / Ctrl để chọn nhiều · nhấp đúp để mở danh sách video</span>`;
}

function updateGroups(rows) {
  const groups = [...new Set(rows.map((r) => r.group_name).filter(Boolean))].sort();
  const sel = $("#groupFilter");
  const cur = sel.value;
  const hasNone = rows.some((r) => !r.group_name);
  sel.innerHTML =
    '<option value="">Tất cả nhóm</option>' +
    (groups.length && hasNone ? '<option value="__none__">(Chưa gắn nhóm)</option>' : "") +
    groups.map((g) => `<option>${esc(g)}</option>`).join("");
  sel.value = groups.includes(cur) || (cur === "__none__" && hasNone) ? cur : "";
  $("#groupList").innerHTML = groups.map((g) => `<option value="${esc(g)}">`).join("");
  renderChips(rows, groups, hasNone);
}

// Group chips: one-click quick filter; right-click to rename the group or clear it from all its channels.
function renderChips(rows, groups, hasNone) {
  const box = $("#groupChips");
  box.hidden = groups.length === 0;
  if (!groups.length) return;
  const cur = $("#groupFilter").value;
  const count = (g) => rows.filter((r) => r.group_name === g).length;
  const chip = (value, label, n) =>
    `<button class="chip" data-g="${esc(value)}" aria-pressed="${cur === value}">${esc(label)}<span class="n">${n}</span></button>`;
  box.innerHTML =
    chip("", "Tất cả", rows.length) +
    groups.map((g) => chip(g, g, count(g))).join("") +
    (hasNone ? chip("__none__", "Chưa gắn nhóm", rows.filter((r) => !r.group_name).length) : "");
}

$("#groupChips").addEventListener("click", (e) => {
  const b = e.target.closest(".chip");
  if (!b) return;
  $("#groupFilter").value = b.dataset.g;
  applyFilter();
  renderChips(rowsNow(), [...new Set(rowsNow().map((r) => r.group_name).filter(Boolean))].sort(), rowsNow().some((r) => !r.group_name));
});

$("#groupChips").addEventListener("contextmenu", (e) => {
  const b = e.target.closest(".chip");
  if (!b || !b.dataset.g || b.dataset.g === "__none__") return;
  e.preventDefault();
  const g = b.dataset.g;
  const members = () => rowsNow().filter((r) => r.group_name === g).map((r) => r.username);
  ContextMenu.show(e.clientX, e.clientY, [
    { header: `Nhóm "${g}" (${members().length} kênh)` },
    {
      icon: "✎", label: "Đổi tên nhóm…",
      async action() {
        const v = await prompt2(`Đổi tên nhóm "${g}"`, g, "Gộp vào nhóm khác bằng cách nhập tên nhóm đó.");
        if (!v || v === g) return;
        await api("/api/channels/meta", { usernames: members(), group_name: v });
        if ($("#groupFilter").value === g) $("#groupFilter").value = v;
        toast(`Đã đổi tên nhóm thành "${v}"`);
        lastJson = "";
        load();
      },
    },
    {
      icon: "✕", label: "Bỏ nhóm này khỏi các kênh", danger: true,
      async action() {
        await api("/api/channels/meta", { usernames: members(), group_name: "" });
        if ($("#groupFilter").value === g) $("#groupFilter").value = "";
        toast(`Đã bỏ nhóm "${g}" (các kênh vẫn còn)`);
        lastJson = "";
        load();
      },
    },
  ]);
});

function rowsNow() {
  return window.channelRows || [];
}

function applyFilter() {
  const q = $("#search").value.trim().toLowerCase();
  const g = $("#groupFilter").value;
  table.setFilter((r) => {
    if (g === "__none__" ? r.group_name : g && r.group_name !== g) return false;
    if (!q) return true;
    return [r.username, r.nickname, r.note, r.bio, r.group_name].some((s) => (s || "").toLowerCase().includes(q));
  });
}

// ---------------------------------------------------------------- actions

const USER_RE = /^@?[A-Za-z0-9._]{2,24}$/;
function detectCount(text) {
  const set = new Set();
  let shortLinks = 0;
  for (const tok of text.split(/[\s,;]+/)) {
    const t = tok.trim();
    if (!t) continue;
    const m = t.match(/tiktok\.com\/@([A-Za-z0-9._]{2,24})/i);
    if (m) set.add(m[1].toLowerCase());
    else if (/(vt|vm)\.tiktok\.com\/\w+|tiktok\.com\/t\/\w+/i.test(t)) shortLinks++;
    else if (USER_RE.test(t)) set.add(t.replace(/^@/, "").toLowerCase());
  }
  return { users: set.size, shortLinks };
}

$("#input").addEventListener("input", () => {
  const { users, shortLinks } = detectCount($("#input").value);
  $("#detect").innerHTML = users || shortLinks
    ? `Nhận dạng được <b>${users}</b> kênh${shortLinks ? ` + ${shortLinks} link rút gọn` : ""}`
    : "Ctrl + Enter để thêm nhanh";
});
$("#input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) addChannels();
});
$("#btnAdd").onclick = addChannels;

const addScan = mountScanOptions($("#addScan"), "scan-add");

/** Send new channels. One deleted a moment ago and still waiting for an undo starts over: delete it now, then send again. */
async function sendChannels(url, body) {
  const r = await api(url, body);
  const again = r.existed.filter((n) => pendingDelete.has(n.toLowerCase()));
  if (!again.length) return r;
  again.forEach((n) => pendingDelete.delete(n.toLowerCase()));   // first, or the delayed delete could still take the new one
  await api("/api/channels/delete", { usernames: again });
  const next = await api(url, body);
  return { ...next, added: [...r.added, ...next.added], existed: r.existed.filter((n) => !again.includes(n)) };
}

async function addChannels() {
  const text = $("#input").value.trim();
  if (!text) return $("#input").focus();
  const scan = addScan.job();
  if (!scan) return;
  $("#btnAdd").disabled = true;
  try {
    const r = await sendChannels("/api/channels", { text, scan });
    const parts = [];
    if (r.added.length) parts.push(`Đã thêm ${r.added.length} kênh – quét ${addScan.label()}`);
    if (r.existed.length) parts.push(`${r.existed.length} kênh đã có sẵn`);
    if (r.invalid.length) parts.push(`${r.invalid.length} mục không nhận dạng được`);
    toast(parts.join(" · ") || "Không tìm thấy username nào", r.added.length ? "" : "err");
    $("#input").value = r.invalid.join("\n");
    $("#input").dispatchEvent(new Event("input"));
    await load();
  } catch (e) {
    toast("Lỗi: " + e.message, "err");
  } finally {
    $("#btnAdd").disabled = false;
  }
}

const QUICK = { mode: "quick" };

async function refresh(sel, job) {
  const r = await api("/api/channels/refresh", { usernames: sel.map((c) => c.username), job });
  toast(r.queued ? `Đã thêm ${r.queued} kênh vào hàng đợi` : "Các kênh này đã có trong hàng đợi");
  load();
}

async function scanChannels(sel) {
  if (!sel.length) return;
  const job = await scanDialog(sel.length === 1 ? `Quét video @${sel[0].unique_id || sel[0].username}` : `Quét video ${sel.length} kênh`);
  if (job) refresh(sel, job);
}

// Hide immediately, delete for real only after UNDO_MS so it can still be undone (deleting a channel also removes all its videos and history).
const UNDO_MS = window.UNDO_MS || 8000;
function removeChannels(sel) {
  const names = sel.map((c) => c.username);
  // Only what this delete still holds: a name can be undone, added again or deleted a second time meanwhile.
  const held = () => names.filter((n) => pendingDelete.get(n) === names);
  names.forEach((n) => pendingDelete.set(n, names));
  table.clearSelection();
  lastJson = "";
  load();
  const label = names.length === 1 ? `@${sel[0].unique_id || sel[0].username}` : `${names.length} kênh`;
  toast(`Đã xóa ${label} cùng toàn bộ video`, "", {
    ms: UNDO_MS,
    action: {
      label: "Hoàn tác",
      fn: () => {
        const back = held();
        if (back.length < names.length) toast("Kênh đã được thêm lại thì không hoàn tác được", "err");
        back.forEach((n) => pendingDelete.delete(n));
        lastJson = "";
        load();
      },
    },
  });
  setTimeout(async () => {
    const left = held();
    if (!left.length) return;
    try {
      await api("/api/channels/delete", { usernames: left });
    } catch (e) {
      toast("Không xóa được: " + e.message, "err");
    } finally {
      left.forEach((n) => pendingDelete.delete(n));
      lastJson = "";
      load();
    }
  }, UNDO_MS + 200);
}

function prompt2(title, value, hint) {
  return new Promise((resolve) => {
    const d = $("#dlgPrompt");
    $("#promptTitle").textContent = title;
    $("#promptHint").textContent = hint || "";
    $("#promptInput").value = value || "";
    $("#promptOk").onclick = () => { d.close(); resolve($("#promptInput").value.trim()); };
    $("#promptCancel").onclick = () => { d.close(); resolve(null); };
    $("#promptInput").onkeydown = (e) => e.key === "Enter" && $("#promptOk").click();
    d.onclose = () => resolve(null);
    d.showModal();
    $("#promptInput").select();
  });
}

async function editGroup(sel) {
  const v = await prompt2(sel.length === 1 ? "Gắn nhóm cho kênh" : `Gắn nhóm cho ${sel.length} kênh`, sel[0].group_name, "Để trống để bỏ nhóm");
  if (v === null) return;
  await api("/api/channels/meta", { usernames: sel.map((c) => c.username), group_name: v });
  load();
}

async function editNote(sel) {
  const v = await prompt2(sel.length === 1 ? "Ghi chú" : `Ghi chú cho ${sel.length} kênh`, sel[0].note);
  if (v === null) return;
  await api("/api/channels/meta", { usernames: sel.map((c) => c.username), note: v });
  load();
}

function copyStats(sel) {
  const head = ["Username", "Tên kênh", "Follow", "Lượt thích", "Tổng view", "Số video", "View TB/video", "Tương tác %"];
  const lines = sel.map((c) => excelRow([c.unique_id || c.username, c.nickname || "", c.followers ?? "", c.likes ?? "", c.total_views ?? "", c.video_count ?? "", c.avg_views ?? "", c.er ?? ""]));
  copyText([excelRow(head), ...lines].join("\n"), `Đã sao chép số liệu ${sel.length} kênh`);
}

function exportExcel(sel) {
  const q = sel?.length ? "?usernames=" + encodeURIComponent(sel.map((c) => c.username).join(",")) : "";
  location.href = "/api/export/channels.xlsx" + q;
}

$("#search").addEventListener("input", applyFilter);
$("#groupFilter").addEventListener("change", applyFilter);
$("#btnRefreshAll").onclick = () => table.rows.length && refresh(table.view, QUICK);
$("#btnScan").onclick = () => scanChannels(table.getSelected().length ? table.getSelected() : table.view);
$("#btnExport").onclick = () => exportExcel(table.getSelected());
$("#btnColumns").onclick = (e) => {
  const r = e.currentTarget.getBoundingClientRect();
  table.showColumnMenu(r.left, r.bottom + 4);
};
setCompactToggle($("#btnCompact"), () => table.render());

bindTableKeys(table, {
  Enter: (sel) => openUrls(sel.map(videosUrl)),
  Delete: removeChannels,
  F5: (sel) => refresh(sel, QUICK),
  copy: (sel) => copyText(sel.map((c) => c.unique_id || c.username).join("\n")),
  " ": (sel) => openDrawer(sel[0]),
});

// ---------------------------------------------------------------- settings

const hourOptions = '<option value="">Tắt</option>' + Array.from({ length: 24 }, (_, h) => `<option value="${h}">${String(h).padStart(2, "0")}:00</option>`).join("");
$("#setQuietStart").innerHTML = hourOptions;
$("#setQuietEnd").innerHTML = hourOptions;

function applyLook() {
  const theme = localStorage.getItem("theme") || "auto";
  if (theme === "auto") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = theme;
  document.body.classList.toggle("dense", localStorage.getItem("dense") === "1");
}
applyLook();

$("#btnSettings").onclick = async () => {
  const s = await api("/api/settings");
  $("#setShowBrowser").checked = s.show_browser === "1";
  $("#setAuto").value = s.auto_refresh_minutes;
  $("#setAutoMode").value = s.auto_refresh_mode || "quick";
  $("#setQuietStart").value = s.quiet_start ?? "";
  $("#setQuietEnd").value = s.quiet_end ?? "";
  $("#setPace").value = s.scan_pace || "normal";
  $("#setAlerts").checked = s.alerts_enabled !== "0";
  $("#setAlertPct").value = s.alert_follow_pct ?? "5";
  $("#setAlertVideo").checked = s.alert_new_video !== "0";
  $("#setAlertViral").value = s.alert_viral_x ?? "3";
  $("#setTheme").value = localStorage.getItem("theme") || "auto";
  $("#setDense").checked = localStorage.getItem("dense") === "1";
  $("#setUpdCheck").checked = s.update_check !== "0";
  $("#setUpdAuto").checked = s.update_auto !== "0";
  renderUpdateInfo();
  loadAutostart();
  api("/api/backups").then((b) => {
    const n = b.backups.length;
    $("#backupInfo").textContent = n
      ? `Đã có ${n} bản sao lưu tự động, gần nhất ${new Date(b.backups[0].mtime * 1000).toLocaleString("vi-VN")}. Tool sao lưu mỗi ngày và trước khi nâng cấp cấu trúc dữ liệu (giữ 7 bản).`
      : "Tool tự sao lưu mỗi ngày và trước khi nâng cấp cấu trúc dữ liệu (giữ 7 bản).";
  }).catch(() => {});
  $("#dlgSettings").showModal();
};
let autostartState = null;
async function loadAutostart() {
  const box = $("#setAutostart");
  const info = $("#autostartInfo");
  try {
    autostartState = await api("/api/autostart");
  } catch {
    autostartState = { supported: false, reason: "Không đọc được trạng thái khởi động cùng Windows." };
  }
  const s = autostartState;
  box.disabled = !s.supported;
  box.checked = !!(s.supported && s.enabled && !s.blocked);
  info.textContent = !s.supported ? s.reason
    : s.blocked ? "Windows đang tắt mục này trong Task Manager → Khởi động. Tick và Lưu để bật lại."
    : s.stale ? "Mục khởi động đang trỏ tới vị trí cũ; bấm Lưu để cập nhật." : "";
}

$("#btnBackup").onclick = () => (location.href = "/api/export/backup");
$("#btnAbout").onclick = () => $("#dlgAbout").showModal();
$("#aboutClose").onclick = () => $("#dlgAbout").close();
$("#setCancel").onclick = () => $("#dlgSettings").close();
$("#btnShutdown").onclick = async () => {
  if (!confirm("Tắt tool? Việc quét đang chạy sẽ dừng. Mở lại bằng file ttwatch.exe.")) return;
  await api("/api/shutdown", {}).catch(() => {});
  $("#dlgSettings").close();
  toast("Đã tắt tool");
};
$("#setSave").onclick = async () => {
  localStorage.setItem("theme", $("#setTheme").value);
  localStorage.setItem("dense", $("#setDense").checked ? "1" : "0");
  applyLook();
  if (autostartState?.supported) {
    const want = $("#setAutostart").checked;
    const needs = want ? !autostartState.enabled || autostartState.blocked || autostartState.stale : autostartState.enabled;
    if (needs) {
      try {
        await api("/api/autostart", { enabled: want });
      } catch (e) {
        toast(e.message || "Không đổi được mục khởi động cùng Windows");
      }
    }
  }
  await api("/api/settings", {
    show_browser: $("#setShowBrowser").checked ? "1" : "0",
    auto_refresh_minutes: Math.max(0, parseInt($("#setAuto").value) || 0),
    auto_refresh_mode: $("#setAutoMode").value,
    quiet_start: $("#setQuietStart").value,
    quiet_end: $("#setQuietEnd").value,
    scan_pace: $("#setPace").value,
    alerts_enabled: $("#setAlerts").checked ? "1" : "0",
    alert_follow_pct: String(Math.max(0, parseFloat($("#setAlertPct").value) || 0)),
    alert_new_video: $("#setAlertVideo").checked ? "1" : "0",
    alert_viral_x: String(Math.max(0, parseFloat($("#setAlertViral").value) || 0)),
    update_check: $("#setUpdCheck").checked ? "1" : "0",
    update_auto: $("#setUpdAuto").checked ? "1" : "0",
  });
  $("#dlgSettings").close();
  toast("Đã lưu cài đặt");
};

// ---------------------------------------------------------------- self-update

let upd = null;
let updVersion = null; // version of the running server; a change means the app restarted into a new build
let updLater = false;
let updWaiting = false; // the install was started and the server is about to restart

function fmtMb(bytes) {
  return bytes ? ` (${Math.round(bytes / 1048576)} MB)` : "";
}

function renderUpdateInfo() {
  if (!upd) return;
  const bits = [`Đang dùng ${upd.current}`];
  if (upd.available) bits.push(`bản mới ${upd.latest}`);
  else if (upd.latest) bits.push("là bản mới nhất");
  $("#updInfo").textContent = upd.check_error || bits.join(" · ");
  $("#aboutVersion").textContent = upd.current;
}

function renderUpdateBar() {
  const bar = $("#updateBar");
  if (!upd) return;
  const working = upd.status === "downloading" || upd.status === "installing" || updWaiting;
  const show = (upd.available && !upd.skipped && !updLater) || working;
  bar.hidden = !show;
  if (!show) return;
  const prog = $("#updateProgress");
  prog.hidden = !working;
  for (const id of ["#updateNow", "#updateLater", "#updateSkip", "#updateNotes"]) $(id).hidden = working;
  if (working) {
    const downloading = upd.status === "downloading";
    prog.value = downloading ? Math.round(upd.progress * 100) : 100;
    $("#updateText").textContent = downloading
      ? `Đang tải bản ${upd.latest}… ${Math.round(upd.progress * 100)}%`
      : `Đang cài bản ${upd.latest}… tool sẽ tự mở lại trong giây lát.`;
    return;
  }
  $("#updateNotes").href = upd.page;
  const blocked = upd.can_install === false;
  $("#updateNow").hidden = blocked;
  $("#updateText").textContent = upd.install_error
    ? `Cập nhật lên ${upd.latest} chưa được: ${upd.install_error}`
    : blocked
      ? `Có bản mới ${upd.latest}. ${upd.block_reason}`
      : `Có bản mới ${upd.latest}${fmtMb(upd.size)}, bạn đang dùng ${upd.current}.`;
  $("#updateNow").textContent = upd.install_error ? "Thử lại" : "Cập nhật ngay";
}

async function loadUpdate() {
  let u;
  try {
    u = await api("/api/update");
  } catch {
    return; // the server is restarting
  }
  if (updVersion && u.current !== updVersion) {
    location.reload(); // the app restarted into the new version: load its page
    return;
  }
  updVersion = u.current;
  updWaiting = false; // the server's own status takes over from the click-to-response gap
  upd = u;
  renderUpdateBar();
  renderUpdateInfo();
  if (u.last_result) {
    toast(u.last_result.ok ? `Đã cập nhật lên bản ${u.last_result.version}` : `Cập nhật chưa thành công: ${u.last_result.message}`,
      u.last_result.ok ? "" : "error", { ms: 8000 });
    api("/api/update/ack", {}).catch(() => {});
  }
}

async function installUpdate(force = false) {
  try {
    updWaiting = true;
    renderUpdateBar();
    upd = await api("/api/update/install", { force });
    updWaiting = false;
    renderUpdateBar();
  } catch (e) {
    updWaiting = false;
    if (/đang quét/.test(e.message) && confirm(`${e.message}
Vẫn cập nhật và dừng việc quét?`)) return installUpdate(true);
    toast(e.message, "error");
  }
  loadUpdate();
}

$("#updateNow").onclick = () => installUpdate();
$("#updateLater").onclick = () => { updLater = true; renderUpdateBar(); };
$("#updateSkip").onclick = async () => {
  await api("/api/update/skip", { version: upd.latest });
  loadUpdate();
};
$("#btnUpdCheck").onclick = async () => {
  $("#updInfo").textContent = "Đang kiểm tra…";
  try {
    upd = await api("/api/update/check", {});
    updLater = false;
    renderUpdateInfo();
    renderUpdateBar();
  } catch (e) {
    $("#updInfo").textContent = e.message;
  }
};

load();
loadSparks();
loadUpdate();
setInterval(loadUpdate, 3000);
setInterval(load, 2000);
setInterval(loadSparks, 60000);
setInterval(() => table.render(), 60000); // refresh the "x minutes ago" labels
