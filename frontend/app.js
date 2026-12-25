const $ = (selector) => document.querySelector(selector);
const yen = new Intl.NumberFormat("ja-JP");
const weekdays = ["日", "月", "火", "水", "木", "金", "土"];
const pages = {
  home: "ホーム",
  shifts: "シフト・勤怠",
  sales: "売上",
  consult: "AIに相談",
  staff: "スタッフ用",
};
const alertTitles = {
  absence: "出勤の記録がありません",
  rush: "お店が混み合っています",
  shortage: "スタッフが足りない見込みです",
  health_stop: "体調チェックのお知らせ",
};

let activePage = "";
let overviewRequest = 0;
let decision = null;
let submitting = false;
let attentionKey = "";
let storeDay = "";
let calendarMonth = "";
const calendar = $("#shift-calendar");
const calendarDays = $("#calendar-days");
const shiftDate = $("#shift-date");
const shiftDateButton = $("#shift-date-open");

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

async function api(path, data) {
  const response = await fetch(path, data === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "操作できませんでした。");
  return result;
}

function dateLabel(value, withYear = false) {
  const [year, month, day] = value.slice(0, 10).split("-").map(Number);
  const weekday = weekdays[new Date(value.slice(0, 10) + "T00:00:00Z").getUTCDay()];
  return `${withYear ? `${year}年` : ""}${month}月${day}日（${weekday}）`;
}

function monthLabel(value) {
  const [year, month] = value.split("-").map(Number);
  return `${year}年${month}月`;
}

function setShiftDate(day) {
  shiftDate.value = day;
  shiftDateButton.textContent = dateLabel(day, true);
}

function utcDay(day) {
  return new Date(day + "T00:00:00Z");
}

function isoDay(date) {
  return date.toISOString().slice(0, 10);
}

function calendarCells(month) {
  const first = utcDay(month + "-01");
  const last = new Date(first);
  last.setUTCMonth(last.getUTCMonth() + 1, 0);
  return [
    ...Array(first.getUTCDay()).fill(""),
    ...Array.from({ length: last.getUTCDate() }, (_, index) =>
      month + "-" + String(index + 1).padStart(2, "0")
    ),
  ];
}

function selectCalendarDay(day) {
  setShiftDate(day);
  calendar.close();
}

function renderCalendar(focusedDay = "") {
  $("#calendar-month-title").textContent = monthLabel(calendarMonth);
  $("#calendar-prev").disabled = calendarMonth === "0001-01";
  $("#calendar-next").disabled = calendarMonth === "9999-12";
  const activeDay = [focusedDay, shiftDate.value, storeDay].find(
    (day) => day.startsWith(calendarMonth + "-")
  ) || calendarMonth + "-01";
  const cells = calendarCells(calendarMonth).map((day) => {
    if (!day) return element("span");
    const selected = day === shiftDate.value;
    const button = element("button", Number(day.slice(-2)), `button ${selected ? "primary" : "secondary"}`);
    button.type = "button";
    button.dataset.day = day;
    button.tabIndex = day === activeDay ? 0 : -1;
    button.setAttribute("aria-label", dateLabel(day, true));
    button.setAttribute("aria-pressed", String(selected));
    if (day === storeDay) button.setAttribute("aria-current", "date");
    button.addEventListener("click", () => selectCalendarDay(day));
    return button;
  });
  calendarDays.replaceChildren(...cells);
}

function moveCalendarMonth(offset) {
  const first = utcDay(calendarMonth + "-01");
  first.setUTCMonth(first.getUTCMonth() + offset);
  calendarMonth = isoDay(first).slice(0, 7);
  renderCalendar();
}

shiftDateButton.addEventListener("click", () => {
  calendarMonth = shiftDate.value.slice(0, 7);
  renderCalendar();
  calendar.showModal();
  calendarDays.querySelector('[tabindex="0"]').focus();
});
$("#calendar-prev").addEventListener("click", () => moveCalendarMonth(-1));
$("#calendar-next").addEventListener("click", () => moveCalendarMonth(1));
$("#calendar-today").addEventListener("click", () => selectCalendarDay(storeDay));
$("#calendar-close").addEventListener("click", () => calendar.close());
calendarDays.addEventListener("keydown", (event) => {
  const offset = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 }[event.key];
  if (!offset || !event.target.dataset.day) return;
  event.preventDefault();
  const date = utcDay(event.target.dataset.day);
  date.setUTCDate(date.getUTCDate() + offset);
  if (date.getUTCFullYear() < 1 || date.getUTCFullYear() > 9999) return;
  const day = isoDay(date);
  if (day.slice(0, 7) !== calendarMonth) {
    calendarMonth = day.slice(0, 7);
    renderCalendar(day);
  }
  calendarDays.querySelector('[tabindex="0"]').tabIndex = -1;
  const button = calendarDays.querySelector(`[data-day="${day}"]`);
  button.tabIndex = 0;
  button.focus();
});

const hourLabel = (value) => value?.slice(11, 16) || "—";
const money = (value) => `${yen.format(value)} 円`;

function setNotice(text) {
  const node = $("#notice");
  node.textContent = text;
  node.hidden = !text;
}

function setFormStatus(node, text, isError = false) {
  node.textContent = text;
  node.hidden = !text;
  node.classList.toggle("error", isError);
}

function actionButton(text, className, action, verb) {
  const button = element("button", text, `button ${className}`);
  button.type = "button";
  button.addEventListener("click", () => openDecision(action, verb));
  return button;
}

function proposalCard(title, description, actions) {
  const card = element("article", undefined, "card proposal");
  const badge = element("span", "!", "tile-icon gold");
  badge.setAttribute("aria-hidden", "true");
  const content = element("div");
  content.append(element("h3", title));
  if (description) content.append(element("p", description, "description"));
  for (const action of actions) {
    const buttons = element("div", undefined, "actions");
    buttons.append(
      actionButton("内容を確認する", "primary", action, "confirm"),
      actionButton("見送る", "secondary", action, "cancel"),
    );
    content.append(element("p", action.summary, "recommendation"), buttons);
  }
  card.append(badge, content);
  return card;
}

function renderAttention({ alerts, pending, now }) {
  const key = JSON.stringify([alerts, pending, now.slice(0, 10)]);
  if (attentionKey === key) return;
  attentionKey = key;
  const pendingIds = new Set(pending.map(({ id }) => id));
  const alertIds = new Set();
  const cards = [];
  const history = [];
  for (const alert of [...alerts].reverse()) {
    const title = alertTitles[alert.kind] || "お店のお知らせ";
    alert.actions.forEach(({ id }) => alertIds.add(id));
    const actions = alert.actions.filter(({ id }) => pendingIds.has(id));
    if (actions.length || (!alert.actions.length && alert.at.slice(0, 10) === now.slice(0, 10))) {
      cards.push(proposalCard(title, alert.message, actions));
    } else {
      const item = element("li");
      item.append(
        element("strong", `${dateLabel(alert.at)} ${hourLabel(alert.at)} ${title}`),
        element("p", alert.message),
      );
      history.push(item);
    }
  }
  const other = pending.filter(({ id }) => !alertIds.has(id));
  const proposalCards = () => other.map((action) => proposalCard("AIからの案", "", [action]));
  const allCards = [...cards, ...proposalCards()];
  $("#alert-count").textContent = String(allCards.length) + "件";
  $("#attention").replaceChildren(...(allCards.length ? allCards : [
    element("p", "いま確認が必要なことはありません。", "card empty"),
  ]));
  $("#past-list").replaceChildren(...history);
  $("#past-alerts").hidden = !history.length;
  $("#chat-proposals").replaceChildren(...proposalCards());
  $("#chat-pending").hidden = !other.length;
}

function renderOverview(data) {
  const day = data.now.slice(0, 10);
  storeDay = day;
  $("#store-date").textContent = dateLabel(day, true);
  if (!shiftDate.value) setShiftDate(day);
  shiftDateButton.disabled = false;
  if (!$("#sales-month").value) $("#sales-month").value = data.sales.month;
  $("#wish-date").min = day;
  if (!$("#wish-date").value) $("#wish-date").value = day;

  renderAttention(data);
  const attendance = data.attendance.filter((row) => row.scheduled !== false);
  const count = attendance.filter((row) => row.punched_in).length;
  $("#shift-summary").textContent = attendance.length ? `出勤の記録 ${count} / ${attendance.length} 件` : "勤務予定はありません。";
  const rows = attendance.slice(0, 3).map((staff) => {
    const row = element("div", undefined, "summary-row");
    const state = staff.punched_out ? "退勤済み" : staff.punched_in ? "出勤済み" : "打刻なし";
    row.append(
      element("span", `${staff.staff_name}さん　${staff.start}〜${staff.end}`),
      element("span", state, staff.punched_in ? "state" : "state waiting"),
    );
    return row;
  });
  if (attendance.length > 3) rows.push(element("p", `ほか ${attendance.length - 3} 件`, "note"));
  $("#home-shifts").replaceChildren(...rows);
  $("#sales-period").textContent = monthLabel(data.sales.month);
  const total = element("div", undefined, "summary-total");
  total.append(element("span", "合計", "note"), element("strong", money(data.sales.total), "amount"));
  $("#home-sales").replaceChildren(data.sales.rows.length ? total : element("p", "売上の記録はありません。"));

  for (const select of [$("#punch-name"), $("#wish-name")]) {
    if (select.dataset.staff === JSON.stringify(data.staff)) continue;
    select.dataset.staff = JSON.stringify(data.staff);
    const selected = select.value;
    const placeholder = new Option("名前を選ぶ", "", true, true);
    placeholder.disabled = true;
    select.replaceChildren(placeholder, ...data.staff.map((name) => new Option(`${name}さん`, name)));
    if (data.staff.includes(selected)) select.value = selected;
  }

  const wishes = [...data.wishes].sort((a, b) => a.date.localeCompare(b.date));
  const wishData = $("#wish-data");
  wishData.replaceChildren();
  renderTable(wishData, [
    ["希望日", (row) => dateLabel(row.date, true)],
    ["スタッフ", (row) => `${row.staff_name}さん`],
  ], wishes, "これからの休み希望はありません。");
}

async function refreshOverview() {
  const request = ++overviewRequest;
  try {
    const data = await api("/api/store/overview");
    if (request !== overviewRequest) return;
    renderOverview(data);
    $("#connection").hidden = true;
  } catch {
    if (request === overviewRequest) $("#connection").hidden = false;
  }
}

function renderTable(target, columns, rows, emptyText) {
  if (!rows.length) {
    target.replaceChildren(element("p", emptyText));
    return;
  }
  const table = element("table", undefined, "data-table");
  const headings = table.createTHead().insertRow();
  const body = table.createTBody();
  for (const [label, , numeric] of columns) {
    const th = element("th", label, numeric ? "numeric" : "");
    th.scope = "col";
    headings.append(th);
  }
  for (const data of rows) {
    const row = body.insertRow();
    for (const [, value, numeric] of columns) {
      row.append(element("td", value(data), numeric ? "numeric" : ""));
    }
  }
  const wrap = element("div", undefined, "table-wrap");
  wrap.append(table);
  target.append(wrap);
}

function makeLoader(selector, render) {
  let latest = 0;
  return async (path) => {
    const request = ++latest;
    const target = $(selector);
    target.replaceChildren(element("p", "読み込み中です。"));
    try {
      const data = await api(path);
      if (request !== latest) return;
      target.replaceChildren();
      render(target, data);
    } catch {
      if (request === latest) target.replaceChildren(element("p", "読み込めませんでした。「表示する」を押して再試行してください。"));
    }
  };
}

const renderShifts = makeLoader("#shift-data", (target, data) => renderTable(target, [
  ["勤務日", (row) => dateLabel(row.date)],
  ["スタッフ", (row) => `${row.staff_name}さん`],
  ["勤務時間", (row) => row.start ? `${row.start}〜${row.end}` : row.pattern_name],
  ["担当", (row) => row.task_name || "—"],
  ["出勤", (row) => row.punched_in ? hourLabel(row.punched_in) : "打刻なし"],
  ["退勤", (row) => row.punched_out ? hourLabel(row.punched_out) : "打刻なし"],
], data.rows, "この期間に勤務予定や打刻はありません。"));

const renderSales = makeLoader("#sales-data", (target, data) => {
  if (data.rows.length) {
    target.append(element("p", monthLabel(data.month), "note"), element("p", `合計 ${money(data.total)}`, "amount"));
  }
  renderTable(target, [
    ["商品", (row) => row.product],
    ["販売数", (row) => `${yen.format(row.quantity)} 点`, true],
    ["売上", (row) => money(row.amount), true],
  ], data.rows, `${monthLabel(data.month)}の売上の記録はありません。`);
});

function loadShifts() {
  const date = shiftDate.value;
  return renderShifts("/api/store/shifts" + (date ? "?" + new URLSearchParams({ date }) : ""));
}
function loadSales() {
  const month = $("#sales-month").value;
  return renderSales("/api/store/sales" + (month ? "?" + new URLSearchParams({ month }) : ""));
}
function showPage(moveFocus) {
  const hash = location.hash.slice(1);
  if (hash === "main") return;
  const name = Object.hasOwn(pages, hash) ? hash : "home";
  if (activePage === name) return;
  activePage = name;
  $(".workspace").dataset.page = name;
  for (const page of document.querySelectorAll(".page")) page.hidden = page.id !== name;
  for (const link of document.querySelectorAll("[data-page]")) {
    if (link.dataset.page === name) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  $("#breadcrumb").textContent = `店舗管理 / ${pages[name]}`;
  document.title = `${pages[name]}｜お店の番台`;
  setNotice("");
  if (name === "shifts") loadShifts();
  if (name === "sales") loadSales();
  if (moveFocus) {
    document.getElementById(name).querySelector("h1").focus({ preventScroll: true });
    window.scrollTo(0, 0);
  }
}

function openDecision(action, verb) {
  decision = { action, verb };
  $("#decision-title").textContent = verb === "confirm" ? "この案を確定しますか？" : "この案を見送りますか？";
  $("#decision-summary").textContent = action.summary;
  $("#decision-submit").textContent = verb === "confirm" ? "案を確定する" : "案を見送る";
  setFormStatus($("#decision-error"), "");
  $("#decision").showModal();
}

$("#decision-back").addEventListener("click", () => $("#decision").close());
$("#decision").addEventListener("cancel", (event) => {
  if (submitting) event.preventDefault();
});
$("#decision-submit").addEventListener("click", async () => {
  const { action, verb } = decision;
  submitting = true;
  $("#decision-submit").disabled = true;
  $("#decision-back").disabled = true;
  setFormStatus($("#decision-error"), "");
  try {
    const result = await api(`/api/admin/agent/actions/${encodeURIComponent(action.id)}/${verb}`, {});
    $("#decision").close();
    const status = result.result?.status === "draft"
      ? "応援依頼の下書きを記録しました。"
      : verb === "confirm" ? "案を確定しました。" : "案を見送りました。";
    setNotice(status);
    await refreshOverview();
    const notice = $("#notice");
    notice.tabIndex = -1;
    notice.focus();
  } catch (error) {
    setFormStatus($("#decision-error"), error.message || "操作できませんでした。", true);
    await refreshOverview();
  } finally {
    submitting = false;
    $("#decision-submit").disabled = false;
    $("#decision-back").disabled = false;
  }
});

function chatEntry(label, text, className = "") {
  const entry = element("div", undefined, `chat-entry ${className}`);
  entry.append(element("strong", label), element("p", text));
  $("#chat-log").append(entry);
  return entry.lastElementChild;
}

const chatForm = $("#chat-form");
for (const button of document.querySelectorAll("[data-question]")) {
  button.addEventListener("click", () => {
    $("#chat-input").value = button.dataset.question;
    $("#chat-input").focus();
  });
}

chatForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("#chat-input");
  const message = input.value.trim();
  if (!message) {
    input.value = "";
    input.reportValidity();
    return;
  }
  const button = chatForm.querySelector("button");
  button.disabled = true;
  chatEntry("あなた", message);
  const reply = chatEntry("AI", "考えています…", "reply");
  try {
    const result = await api("/api/admin/agent/chat", { message });
    reply.textContent = result.text || "回答がありませんでした。";
    if (!result.ai_down && input.value.trim() === message) input.value = "";
    await refreshOverview();
  } catch {
    reply.textContent = "質問を送れませんでした。もう一度お試しください。";
  } finally {
    button.disabled = false;
  }
});

for (const [selector, path] of [["#punch-form", "punch"], ["#wish-form", "wish"]]) {
  $(selector).addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const fields = Object.fromEntries(new FormData(form, event.submitter));
    const buttons = [...form.querySelectorAll("button")];
    buttons.forEach((button) => { button.disabled = true; });
    const status = form.querySelector(".form-status");
    setFormStatus(status, "記録しています…");
    try {
      const { message } = await api(`/api/store/${path}`, fields);
      setFormStatus(status, message);
      await refreshOverview();
    } catch (error) {
      setFormStatus(status, error.message === "Failed to fetch" ? "記録できませんでした。接続を確認してください。" : error.message, true);
    } finally {
      buttons.forEach((button) => { button.disabled = false; });
    }
  });
}

$("#shift-filter").addEventListener("submit", (event) => { event.preventDefault(); loadShifts(); });
$("#sales-filter").addEventListener("submit", (event) => { event.preventDefault(); loadSales(); });
$("#reload").addEventListener("click", async () => {
  await refreshOverview();
  if (activePage === "shifts") loadShifts();
  if (activePage === "sales") loadSales();
});
$(".skip-link").addEventListener("click", (event) => {
  event.preventDefault();
  $("#main").focus();
});
window.addEventListener("hashchange", () => showPage(true));
showPage(false);
refreshOverview();
window.setInterval(() => {
  if (!document.hidden && !$("#decision").open && !document.activeElement.closest("#attention, #chat-proposals")) {
    refreshOverview();
  }
}, 30000);
