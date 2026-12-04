const title = document.getElementById("section-title");
const content = document.getElementById("page-content");

let currentPage = "home";
let balanceValue = null;
let tasksData = null;
let rewardsData = [];
let historyData = null;
let profileData = null;

function sendHamadaAction(payload) {
  console.log("HAMADA:" + JSON.stringify(payload));
}

function addText(parent, tag, value, className = "") {
  const el = document.createElement(tag);
  el.textContent = String(value ?? "");
  if (className) el.className = className;
  parent.appendChild(el);
  return el;
}

function addButton(parent, label, action, disabled = false) {
  const btn = addText(parent, "button", label, "app-action-button");
  btn.type = "button";
  btn.disabled = disabled;
  btn.addEventListener("click", action);
  return btn;
}

function setStatus(message) {
  const login = document.getElementById("login-status");
  const connection = document.getElementById("connection-status");
  const appStatus = document.getElementById("app-status");

  if (login) login.textContent = message;
  if (connection) connection.textContent = message;
  if (appStatus) appStatus.textContent = message;
}

function addStatusArea() {
  addText(content, "p", "", "app-status").id = "app-status";
}

function renderHome() {
  addText(content, "div", "💜", "big-icon");
  addText(content, "h2", "أهلاً بيك في Hamada Twist");
  addText(content, "p", "كل مهامك ومكافآتك في مكان واحد.");

  const balanceCard = document.createElement("section");
  balanceCard.className = "status-card";
  addText(balanceCard, "b", "رصيدك الحالي");
  addText(
    balanceCard,
    "p",
    balanceValue === null ? "في انتظار البيانات..." : `${balanceValue} Coins`
  );
  content.appendChild(balanceCard);

  addButton(content, "🔄 تحديث البيانات", () => {
    sendHamadaAction({action: "refresh"});
  });

  addStatusArea();
}

function renderTasks(sections) {
  addButton(content, "🔄 تحديث المهام", () => {
    sendHamadaAction({action: "refresh"});
  });

  addButton(content, "🚀 تنفيذ المهام المتاحة", () => {
    sendHamadaAction({action: "execute_tasks"});
  });

  const groups = [
    ["new", "مهام جديدة"],
    ["active", "مهام جارية"],
    ["completed", "مهام مكتملة"]
  ];

  for (const [key, label] of groups) {
    const items = Array.isArray(sections?.[key]) ? sections[key] : [];
    addText(content, "h3", `${label} (${items.length})`);

    if (!items.length) {
      addText(content, "p", "لا توجد مهام في هذا القسم.");
      continue;
    }

    for (const task of items) {
      const card = document.createElement("article");
      card.className = "status-card";
      addText(card, "h4", task.title || "مهمة Twist");
      addText(card, "p", task.description || "");
      addText(card, "p", `الحالة: ${task.status || ""}`);
      addText(card, "p", `المكافأة: ${task.reward ?? ""}`);
      content.appendChild(card);
    }
  }

  addStatusArea();
}

function renderRewards(items) {
  addButton(content, "🔄 تحديث الباقات", () => {
    sendHamadaAction({action: "refresh"});
  });

  if (!Array.isArray(items) || !items.length) {
    addText(content, "p", "لا توجد باقات متاحة حاليًا.");
    addStatusArea();
    return;
  }

  for (const reward of items) {
    const card = document.createElement("article");
    card.className = "status-card";

    addText(card, "h3", reward.name || "باقة Twist");
    addText(card, "p", reward.category || "");
    addText(card, "p", reward.description || "");
    addText(card, "p", `التكلفة: ${reward.cost ?? 0} Coins`);

    const eligible = Boolean(
      reward.available &&
      reward.can_afford &&
      reward.id !== undefined &&
      reward.id !== null
    );

    addText(
      card,
      "p",
      eligible ? "متاحة للاستبدال" : "غير متاحة أو الرصيد غير كافٍ"
    );

    addButton(
      card,
      "🎁 استبدال الباقة",
      () => sendHamadaAction({
        action: "redeem_reward",
        reward_id: String(reward.id)
      }),
      !eligible
    );

    content.appendChild(card);
  }

  addStatusArea();
}

function renderHistory(items) {
  if (!Array.isArray(items) || !items.length) {
    addText(content, "p", "لا توجد عمليات سابقة.");
    addStatusArea();
    return;
  }

  for (const item of items) {
    const card = document.createElement("article");
    card.className = "status-card";

    addText(card, "h4", item.description || "عملية Coins");
    addText(card, "p", `المبلغ: ${item.amount ?? 0}`);
    addText(card, "p", `النوع: ${item.direction || ""}`);
    addText(card, "p", `التاريخ: ${item.date || ""}`);

    content.appendChild(card);
  }

  addStatusArea();
}

function renderAccountPage() {
  const info = profileData || {};

  addText(content, "h3", "بيانات الحساب");
  addText(content, "p", `رقم الهاتف: ${info.phone || "غير متاح"}`);
  addText(
    content,
    "p",
    `الرصيد: ${info.balance ?? balanceValue ?? "--"} Coins`
  );
  addText(content, "p", `إجمالي المهام: ${info.totalTasks ?? "--"}`);

  addText(content, "h3", "سجل العمليات");
  addButton(content, "📜 تحديث سجل العمليات", () =>
    sendHamadaAction({action: "history"})
  );

  if (historyData) {
    renderHistory(historyData);
  } else {
    addText(content, "p", "اضغط لعرض سجل العمليات.");
    addStatusArea();
  }
}

function showPage(name) {
  const allowed = ["home", "tasks", "rewards", "account"];
  currentPage = allowed.includes(name) ? name : "home";

  content.replaceChildren();

  const names = {
    home: "نظرة عامة",
    tasks: "المهام",
    rewards: "المكافآت",
    account: "حسابي"
  };

  title.textContent = names[currentPage];

  if (currentPage === "home") {
    renderHome();
  } else if (currentPage === "tasks") {
    if (tasksData) renderTasks(tasksData);
    else {
      addText(content, "p", "اضغط تحديث البيانات لجلب المهام.");
      addButton(content, "🔄 تحديث البيانات", () =>
        sendHamadaAction({action: "refresh"})
      );
      addStatusArea();
    }
  } else if (currentPage === "rewards") {
    renderRewards(rewardsData);
  } else if (currentPage === "account") {
    renderAccountPage();
  }

  document.querySelectorAll("[data-page]").forEach(button => {
    button.classList.toggle(
      "active",
      button.dataset.page === currentPage
    );
  });

  if (currentPage === "account") {
    sendHamadaAction({action: "history"});
  }
}

function showLogin() {
  document.getElementById("login-screen").hidden = false;
  document.querySelector("main").hidden = true;
  document.querySelector(".bottom-nav").hidden = true;
}

function showApp() {
  document.getElementById("login-screen").hidden = true;
  document.querySelector("main").hidden = false;
  document.querySelector(".bottom-nav").hidden = false;
  showPage("home");
}

document.querySelectorAll("[data-page]").forEach(button => {
  button.addEventListener("click", () => showPage(button.dataset.page));
});

document.getElementById("send-code").addEventListener("click", () => {
  const phone = document.getElementById("phone-input").value.trim();

  if (!phone) {
    document.getElementById("login-status").textContent =
      "اكتب رقم الموبايل أولاً.";
    return;
  }

  sendHamadaAction({action: "send_code", phone});
});

document.getElementById("verify-code").addEventListener("click", () => {
  const phone = document.getElementById("phone-input").value.trim();
  const code = document.getElementById("code-input").value.trim();

  if (!phone || !code) {
    document.getElementById("login-status").textContent =
      "اكتب رقم الموبايل وكود التحقق.";
    return;
  }

  sendHamadaAction({action: "verify_code", phone, code});
});

document.getElementById("logout").addEventListener("click", () => {
  sendHamadaAction({action: "logout"});
});

window.hamadaReceive = function(data) {
  if (typeof data === "string") {
    try {
      data = JSON.parse(data);
    } catch (_) {
      return;
    }
  }

  if (!data || typeof data !== "object") return;

  if (data.type === "bridge" && data.status === "connected") {
    setStatus("الاتصال بالتطبيق يعمل.");
  }

  if (data.type === "status") {
    setStatus(data.message || "");
  }

  if (data.type === "balance") {
    balanceValue = data.balance ?? 0;

    const balanceElement = document.getElementById("balance");
    if (balanceElement) {
      balanceElement.textContent = String(balanceValue);
    }

    if (currentPage === "home") showPage("home");
  }

  if (data.type === "tasks") {
    tasksData = data.sections || {};
    if (currentPage === "tasks") showPage("tasks");
  }

  if (data.type === "rewards") {
    rewardsData = Array.isArray(data.items) ? data.items : [];
    if (currentPage === "rewards") showPage("rewards");
  }

  if (data.type === "profile") {
    profileData = data.profile || {};
    if (currentPage === "account") showPage("account");
  }

  if (data.type === "history") {
    historyData = Array.isArray(data.items) ? data.items : [];
    if (currentPage === "account") showPage("account");
  }

  if (data.type === "otp_sent") {
    document.getElementById("otp-area").hidden = false;
    document.getElementById("login-status").textContent =
      data.message || "تم إرسال الكود.";
  }

  if (data.type === "authenticated") {
    showApp();
  }

  if (data.type === "logged_out" || data.type === "auth_required") {
    balanceValue = null;
    tasksData = null;
    rewardsData = [];
    historyData = null;
    showLogin();
  }
};

showLogin();
console.log("HAMADA:" + JSON.stringify({action: "ready"}));
