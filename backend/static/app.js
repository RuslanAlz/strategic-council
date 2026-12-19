
// =========================================================================
// ОБРАБОТКА МНОГОСТРОЧНОГО ВВОДА (SHIFT+ENTER) И АВТО-РЕСАЙЗ
// =========================================================================

function autoResizeTextarea(textarea) {
  if (!textarea) return;
  textarea.style.height = "auto";
  const newHeight = Math.min(textarea.scrollHeight, 192);
  textarea.style.height = (newHeight > 42 ? newHeight : 42) + "px";
}

function handleCabinetInputKeydown(event) {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    handleCabinetActionBtn();
  } else if (event.key === "Escape") {
    if (isCabinetGenerating) {
      event.preventDefault();
      stopCabinetMessage();
    }
  }
}

function handleClarificationKeydown(event) {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    submitClarification();
  }
}

function handleTaskInputKeydown(event) {
  // В основном поле ввода: Enter делает перенос строки, Ctrl+Enter или Cmd+Enter запускает Совет
  if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
    event.preventDefault();
    startCouncilSession();
  }
}

/**
 * Логика фронтенда Совета Стратегов (Vanilla JS + SSE).
 * Включает: Историю сессий, счетчик токенов/$, кнопку СТОП, чат Кабинета и кликабельные источники.
 */

let currentThreadId = null;
let eventSource = null;
let allSessions = [];
let attachedReferenceDna = null;
let currentRunsHistory = [];
let currentActiveRun = 1;
let currentViewingRun = 1;
let cachedIntakePrompt = null;
let activeDefaultPreset = "standard";
let activePresetsConfig = {};
let activePricingConfig = {
  "gemini-4-hydrogen": { input: 1.50, cached_input: 0.075, output: 7.50 },
  "gemini-4-argon": { input: 2.00, cached_input: 0.20, output: 10.00 },
  "gemini-3.8-flash": { input: 0.75, cached_input: 0.075, output: 3.75 },
  "gemini-3.1-pro": { input: 2.00, cached_input: 0.20, output: 12.00 }
};
const PRESET_LABELS = {
  economy: "⚡ Эконом (Flash)",
  standard: "⚖️ Стандарт (4-Hydrogen)",
  deep: "🧠 Глубокий (4-Argon XHigh)"
};
let lastTokenUsage = { prompt_tokens: 0, candidates_tokens: 0, thoughts_tokens: 0, total_cost_usd: 0.0 };
let cardRawMarkdown = {
  director: "",
  critic: "",
  realist: "",
  validator: "",
  synthesizer: ""
};

// Переменные управления Кабинетом и отменой генерации
let cabinetAbortController = null;
let pendingCabinetMessage = "";
let isCabinetGenerating = false;


// Инициализация
function getSelectedPreset() {
  const sel = document.getElementById("modelPresetSelect");
  return (sel && sel.value) ? sel.value : (activeDefaultPreset || "standard");
}

function getActivePresetPricing(presetName) {
  const p = presetName || getSelectedPreset();
  const presetMap = activePresetsConfig[p];
  const primaryModel = (presetMap && presetMap.director && presetMap.director.model)
    || (p === "economy" ? "gemini-3.8-flash" : (p === "deep" ? "gemini-4-argon" : "gemini-4-hydrogen"));
  const rates = activePricingConfig[primaryModel] || { input: 1.50, output: 7.50 };
  return {
    preset: p,
    label: PRESET_LABELS[p] || p,
    model: primaryModel,
    inputRate: rates.input,
    outputRate: rates.output
  };
}

function updateHeaderModelBadge(presetName) {
  const badge = document.getElementById("headerModelBadge");
  const info = getActivePresetPricing(presetName);
  if (badge) {
    badge.textContent = info.label;
    badge.title = `Активный пресет: ${info.label} (основная модель: ${info.model}, ~$${info.inputRate.toFixed(2)} in / $${info.outputRate.toFixed(2)} out за 1M)`;
  }
}

function onModelPresetChange() {
  const preset = getSelectedPreset();
  updateHeaderModelBadge(preset);
  updateCostDisplay(lastTokenUsage);
}

async function loadHealthConfig() {
  try {
    const res = await fetch("/api/health");
    if (!res.ok) return;
    const data = await res.json();
    if (data.default_preset) activeDefaultPreset = data.default_preset;
    if (data.presets) activePresetsConfig = data.presets;
    if (data.pricing) activePricingConfig = data.pricing;
    const sel = document.getElementById("modelPresetSelect");
    if (sel && activeDefaultPreset && !currentThreadId) {
      sel.value = activeDefaultPreset;
    }
    updateHeaderModelBadge(getSelectedPreset());
  } catch (err) {
    console.warn("[Config] Не удалось загрузить конфигурацию пресетов:", err);
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  lucide.createIcons();
  await loadHealthConfig();
  lucide.createIcons();
  await loadSessionsList();

  // Авто-восстановление последней активной сессии при F5
  const savedId = localStorage.getItem("active_council_session");
  if (savedId) {
    try {
      await selectSession(savedId, true);
    } catch (e) {
      console.warn(`[Council] Сессия #${savedId} не найдена (удалена), сброс:`, e);
      try {
        localStorage.removeItem("active_council_session");
      } catch (_) {}
      createNewSession();
    }
  }
});

// Быстрые примеры
function setExample(num) {
  const input = document.getElementById("taskInput");
  if (num === 1) {
    input.value = "Маркетплейс аренды тяжелой строительной техники (экскаваторы, краны) с оплатой по смарт-контрактам и телематикой GPS/IoT для мониторинга моточасов. Цель: запустить MVP в РФ за 3 месяца с бюджетом $15,000.";
  } else if (num === 2) {
    input.value = "B2B SaaS сервис на базе LLM для автоматического аудита договоров поставки и аренды. Система должна находить скрытые штрафы и невыгодные условия. Целевая аудитория: малый бизнес без штатного юриста.";
  }
}

// Создание новой задачи (сброс текущей)
function createNewSession() {
  if (eventSource) {
    eventSource.close();
    eventSource = null;
  }
  currentThreadId = null;
  try {
    localStorage.removeItem("active_council_session");
  } catch (e) {}
  resetSpecEditorUI();
  const input = document.getElementById("taskInput");
  if (input) input.value = "";
  resetUI();
  const presetSelect = document.getElementById("modelPresetSelect");
  if (presetSelect) presetSelect.value = activeDefaultPreset || "standard";
  updateHeaderModelBadge(getSelectedPreset());
  updateSessionIndicator(null, false);
  if (input) input.focus();
}

// Названия узлов для кнопки продолжения
const NODE_DISPLAY_NAMES = {
  director: "Директора",
  critic: "Критика",
  realist: "Реалиста",
  validator: "Зама Реалиста",
  synthesizer: "Спецификации"
};

// Индикатор сессии и надпись на кнопке
function updateSessionIndicator(threadId, isExisting = false, canContinue = false, nextNode = null) {
  const display = document.getElementById("currentSessionIdDisplay");
  const startBtn = document.getElementById("startBtn");
  const continueBtn = document.getElementById("continueBtn");
  const continueBtnText = document.getElementById("continueBtnText");

  if (threadId && isExisting) {
    if (display) {
      const badgeStyle = canContinue 
        ? "bg-amber-500/20 text-amber-300 border border-amber-500/30"
        : "bg-indigo-500/20 text-indigo-300";
      const badgeText = canContinue ? "На паузе / Прервано" : "Архив";

      display.innerHTML = `
        <span class="inline-flex items-center gap-1.5 font-mono text-indigo-400">
          <span>Сессия: #${threadId}</span>
          <span class="text-[10px] px-1.5 py-0.5 rounded ${badgeStyle}">${badgeText}</span>
          <button id="newSessionBtn" type="button" onclick="createNewSession()" title="Начать новую задачу с чистого листа" class="ml-1 text-[11px] underline text-slate-400 hover:text-indigo-300">
            [Новая задача]</button>

        </span>
      `;
    }

    if (canContinue && continueBtn) {
      const label = NODE_DISPLAY_NAMES[nextNode] || nextNode || "следующего шага";
      if (continueBtnText) {
        continueBtnText.textContent = `Продолжить расчет (с ${label})`;
      }
      continueBtn.classList.remove("hidden");
      continueBtn.classList.add("inline-flex");
    } else if (continueBtn) {
      continueBtn.classList.add("hidden");
      continueBtn.classList.remove("inline-flex");
    }

    if (startBtn) {
      startBtn.innerHTML = `
        <i data-lucide="rotate-ccw" class="w-4 h-4"></i>
        <span>${canContinue ? 'С чистого листа' : 'Перезапустить Совет'}</span>
      `;
      startBtn.title = canContinue 
        ? `Сбросить прогресс и начать сессию #${threadId} заново с 1 шага` 
        : `Перезапустить Совет для сессии #${threadId}`;
    }
  } else if (threadId) {
    if (continueBtn) {
      continueBtn.classList.add("hidden");
      continueBtn.classList.remove("inline-flex");
    }
    if (display) {
      display.innerHTML = `<span class="text-indigo-400 font-mono">Сессия: #${threadId}</span>`;
    }
    if (startBtn) {
      startBtn.innerHTML = `
        <i data-lucide="play" class="w-4 h-4 fill-current"></i>
        <span>Собрать Совет</span>
      `;
      startBtn.title = "Запустить Совет";
    }
  } else {
    if (continueBtn) {
      continueBtn.classList.add("hidden");
      continueBtn.classList.remove("inline-flex");
    }
    if (display) {
      display.innerHTML = `<span class="text-slate-500 font-mono">Новая сессия</span>`;
    }
    if (startBtn) {
      startBtn.innerHTML = `
        <i data-lucide="play" class="w-4 h-4 fill-current"></i>
        <span>Собрать Совет</span>
      `;
      startBtn.title = "Создать новую сессию и запустить Совет";
    }
  }
  lucide.createIcons();
}

// =========================================================================
// 1. УПРАВЛЕНИЕ СЕССИЕЙ И СТРИМИНГ
// =========================================================================

async function startCouncilSession() {
  const taskInput = document.getElementById("taskInput");
  const task = taskInput.value.trim();

  if (!task) {
    alert("Пожалуйста, введите описание задачи.");
    return;
  }

  // resetUI прячет СТОП и включает кнопку запуска, поэтому вызываем его до переключения кнопок
  resetUI();

  const startBtn = document.getElementById("startBtn");
  const continueBtn = document.getElementById("continueBtn");
  const abortBtn = document.getElementById("abortBtn");

  startBtn.disabled = true;
  if (continueBtn) {
    continueBtn.classList.add("hidden");
    continueBtn.classList.remove("inline-flex");
  }
  abortBtn.classList.remove("hidden");
  abortBtn.classList.add("inline-flex");

  try {
    const payload = { task, model_preset: getSelectedPreset() };
    // Если пользователь перезапускает существующую сессию из истории:
    if (currentThreadId) {
      payload.thread_id = currentThreadId;
    }
    if (attachedReferenceDna) {
      payload.reference_dna = attachedReferenceDna;
    }

    const res = await fetch("/api/council/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });

    if (!res.ok) throw new Error(`Ошибка сервера: ${res.statusText}`);

    const data = await res.json();
    currentThreadId = data.thread_id;
    try {
      localStorage.setItem("active_council_session", currentThreadId);
    } catch (e) {}
    updateSessionIndicator(currentThreadId, false);
    console.log(`[Council] Сессия #${currentThreadId} запущена`);

    connectSSE(currentThreadId, true);
    loadSessionsList();

  } catch (err) {
    alert("Не удалось запустить сессию: " + err.message);
    finishExecutionState();
  }
}

async function continueCouncilSession() {
  if (!currentThreadId) return;

  const startBtn = document.getElementById("startBtn");
  const continueBtn = document.getElementById("continueBtn");
  const abortBtn = document.getElementById("abortBtn");

  startBtn.disabled = true;
  if (continueBtn) {
    continueBtn.classList.add("hidden");
    continueBtn.classList.remove("inline-flex");
  }
  abortBtn.classList.remove("hidden");
  abortBtn.classList.add("inline-flex");

  try {
    const res = await fetch(`/api/council/continue/${currentThreadId}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" }
    });

    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      throw new Error(errData.detail || res.statusText);
    }

    const data = await res.json();
    console.log(`[Council] Продолжение сессии #${currentThreadId} с узла ${data.next_node}`);

    const nextNode = data.next_node;
    const nodeStatusLabels = {
      director: "Формирует концепт...",
      critic: "Анализирует логику...",
      realist: "Поиск фактов в Google...",
      validator: "Стресс-тест данных...",
      synthesizer: "Синтез спецификации..."
    };
    if (nextNode) {
      handleNodeStart(nextNode, nodeStatusLabels[nextNode] || "Выполняется...");
    }

    connectSSE(currentThreadId, false);
    loadSessionsList();

  } catch (err) {
    alert("Не удалось продолжить расчет: " + err.message);
    finishExecutionState();
  }
}

function connectSSE(threadId, isNew = true) {
  if (eventSource) {
    try {
      eventSource.close();
    } catch (_) {}
    eventSource = null;
  }

  if (isNew) {
    handleNodeStart("director", "Формирует концепт...");
  }

  eventSource = new EventSource(`/api/council/stream/${threadId}`);

  eventSource.onmessage = (e) => {
    try {
      const data = JSON.parse(e.data);
      handleServerEvent(data);
    } catch (err) {
      console.warn("Ошибка парсинга SSE:", e.data);
    }
  };

  eventSource.onerror = () => {
    console.log("[SSE] Соединение закрыто или переподключается");
  };
}

function handleServerEvent(event) {
  console.log("[SSE Event]", event);

  switch (event.event) {
    case "connected":
      console.log("[Council] Поток подключен к серверу");
      break;

    case "node_start":
      handleNodeStart(event.node, event.status_text);
      break;

    case "pivot":
      handlePivot(event.pivot_count, event.reason);
      break;

    case "node_update":
      handleNodeUpdate(event.node, event.data);
      break;

    case "interrupt":
      handleInterrupt(event.payload);
      break;

    case "completed":
      handleCompleted(event.specification, event.token_usage);
      break;

    case "aborted":
      handleAborted(event.message);
      break;

    case "error":
      alert("Ошибка работы графа: " + event.message);
      const continueBtn = document.getElementById("continueBtn");
      if (continueBtn && currentThreadId) {
        continueBtn.classList.remove("hidden");
        continueBtn.classList.add("inline-flex");
      }
      finishExecutionState();
      break;
  }
}

function handleNodeStart(node, statusText) {
  console.log(`[Council Node Start] Узел ${node} начал работу: ${statusText}`);
  setStepStatus(node, "working", statusText);
  setCardWorking(node, statusText);
}

function setCardWorking(node, statusText) {
  const badge = document.getElementById(`badge-${node}`);
  const content = document.getElementById(`content-${node}`);

  const isPivot = statusText && statusText.includes("Пивот");
  if (badge) {
    badge.textContent = isPivot ? "Пивот..." : "В процессе...";
    badge.className = isPivot
      ? "text-xs px-2.5 py-0.5 rounded-full bg-amber-500/20 text-amber-300 border border-amber-500/40 font-medium pulse-indicator"
      : "text-xs px-2.5 py-0.5 rounded-full bg-indigo-500/20 text-indigo-300 border border-indigo-500/40 font-medium pulse-indicator";
  }

  if (content) {
    let iconName = "loader-2";
    let agentRoleText = "Агент выполняет задачу...";
    if (node === "director") {
      iconName = isPivot ? "refresh-cw" : "compass";
      agentRoleText = isPivot
        ? "Директор автономно перерабатывает техническую архитектуру (Пивот)..."
        : "Директор формирует концепт и базовую техническую архитектуру...";
    } else if (node === "critic") {
      iconName = "flame";
      agentRoleText = "Критик ищет архитектурные уязвимости, парадоксы и узкие места...";
    } else if (node === "realist") {
      iconName = "globe";
      agentRoleText = "Реалист проверяет стек, цены и ограничения в реальном мире (Google Search)...";
    } else if (node === "validator") {
      iconName = "check-check";
      agentRoleText = "Зам Реалиста проводит стресс-тест формул, алгоритмов и данных...";
    } else if (node === "synthesizer") {
      iconName = "file-text";
      agentRoleText = "Синтезатор объединяет артефакты и формирует финальную спецификацию...";
    }

    content.innerHTML = `
      <div class="flex items-center gap-3 py-6 px-4 rounded-xl bg-slate-900/60 border border-indigo-500/30 text-slate-300 animate-pulse">
        <div class="w-8 h-8 rounded-lg bg-indigo-600/20 border border-indigo-500/40 flex items-center justify-center text-indigo-400 shrink-0">
          <i data-lucide="${iconName}" class="w-4 h-4 animate-spin"></i>
        </div>
        <div class="flex-1 min-w-0">
          <div class="text-xs font-semibold ${isPivot ? 'text-amber-300' : 'text-indigo-300'}">${statusText || "Выполняется..."}</div>
          <div class="text-[11px] text-slate-400 mt-0.5">${agentRoleText}</div>
        </div>
      </div>
    `;

  }
}

function handlePivot(pivotCount, reason) {
  console.log(`[Council Pivot] Сработал пивот #${pivotCount}. Причина: ${reason}`);
  const banner = document.getElementById("pivotAlertBanner");
  const title = document.getElementById("pivotBannerTitle");
  const reasonEl = document.getElementById("pivotBannerReason");

  if (banner) {

    banner.classList.remove("hidden");
    banner.classList.add("flex");
  }
  if (title) {
    title.textContent = `🔄 Пивот (Попытка ${pivotCount + 1 || 2}): Концепт пересмотрен`;
  }
  if (reasonEl) {
    reasonEl.textContent = `Причина отклонения Советом: ${reason || "Архитектурная несостоятельность первой гипотезы."}`;
  }
  lucide.createIcons();

  // Сохраняем отчет забраковавшего концепт узла, сбрасываем только последующие шаги
  updateCard("realist", "В очереди", "<p class='text-slate-500 italic'>Ожидание критики...</p>", "slate");
  updateCard("validator", "В очереди", "<p class='text-slate-500 italic'>Ожидание фактов Реалиста...</p>", "slate");

  setStepStatus("realist", "pending", "Ожидание");
  setStepStatus("validator", "pending", "Ожидание");
  setStepStatus("synthesizer", "pending", "Ожидание");

  // Очистка найденных ссылок Google Search
  const sourcesBox = document.getElementById("sourcesBox-realist");
  if (sourcesBox) sourcesBox.classList.add("hidden");
  const sourcesList = document.getElementById("sourcesList-realist");
  if (sourcesList) sourcesList.innerHTML = "";
  renderValidatorCalculations([]);
}

function handleNodeUpdate(nodeName, nodeData) {
  // Обновляем счетчик токенов, если они есть
  if (nodeData.token_usage) {
    updateCostDisplay(nodeData.token_usage);
  }

  // 1. Директор
  if (nodeName === "director") {
    setStepStatus("director", "done", "Готово");
    if (nodeData.director_draft) {
      updateCard("director", "Сформирован", nodeData.director_draft, "emerald");
    }
  }
  // 2. Критик
  else if (nodeName === "critic") {
    const isRejected = !!nodeData.rejection_reason;
    if (isRejected) {
      setStepStatus("critic", "paused", "Концепт отклонен (Пивот)");
      if (nodeData.critic_report) {
        updateCard("critic", "Отклонен (Пивот)", nodeData.critic_report, "amber");
      }
    } else {
      setStepStatus("critic", "done", "Готово");
      if (nodeData.critic_report) {
        updateCard("critic", "Атака завершена", nodeData.critic_report, "emerald");
      }
    }
  }
  // 3. Реалист
  else if (nodeName === "realist") {
    const isRejected = !!nodeData.rejection_reason;
    if (isRejected) {
      setStepStatus("realist", "paused", "Отклонен (Пивот)");
      if (nodeData.realist_report) {
        updateCard("realist", "Отклонен (Пивот)", nodeData.realist_report, "amber");
      }
    } else {
      setStepStatus("realist", "done", "Готово");
      if (nodeData.realist_report) {
        updateCard("realist", "Факты собраны", nodeData.realist_report, "emerald");
      }
    }
    if (nodeData.sources) {
      renderRealistSources(nodeData.sources);
    }
  }
  // 4. Зам Реалиста
  else if (nodeName === "validator") {
    setStepStatus("validator", "done", "Готово");
    if (nodeData.validation_report) {
      updateCard("validator", "Проверено", nodeData.validation_report, "emerald");
    }
    if (nodeData.calculations) {
      renderValidatorCalculations(nodeData.calculations);
    }
  }
  // 5. Синтезатор
  else if (nodeName === "synthesizer") {
    if (nodeData.status === "refining") {
      setStepStatus("synthesizer", "paused", "Отправлено на доработку");
    }
  }
}




function selectConflictOption(optionText) {
  const input = document.getElementById("clarificationAnswerInput");
  if (!input) return;
  input.value = optionText || "";
  autoResizeTextarea(input);
  input.focus();
}

function handleInterrupt(payload) {
  if (!payload) return;




  if (payload.type === "clarification_needed" || payload.type === "constraint_conflict") {
    const isConflict = payload.type === "constraint_conflict";
    setStepStatus("director", "paused", isConflict ? "Конфликт ограничений" : "Ожидает ответа");

    const banner = document.getElementById("clarificationBanner");
    const titleEl = document.getElementById("clarificationBannerTitle");
    const optionsEl = document.getElementById("clarificationOptionsContainer");
    if (titleEl) {
      titleEl.textContent = isConflict
        ? "Совет обнаружил конфликт ограничений"
        : "Директор запрашивает уточнение деталей";
    }
    document.getElementById("clarificationQuestionText").textContent = isConflict
      ? (payload.reason || payload.message || "Обнаружен конфликт между ограничениями задачи.")
      : (payload.question || "Уточните детали задачи.");
    document.getElementById("clarificationReasoningText").textContent = isConflict
      ? (payload.source ? `Источник конфликта: ${payload.source}` : "")
      : (payload.reasoning ? `Контекст: ${payload.reasoning}` : "");

    if (optionsEl) {
      const rawOpts = isConflict ? payload.options : null;
      let optsList = [];
      if (Array.isArray(rawOpts)) {
        optsList = rawOpts;
      } else if (typeof rawOpts === "string" && rawOpts.trim()) {
        optsList = rawOpts.split("\n").map(s => s.trim()).filter(Boolean);
      }

      if (optsList.length) {
        optionsEl.innerHTML = `
          <div class="text-xs font-semibold text-amber-200">Предложенные Советом варианты (нажмите, чтобы выбрать):</div>
          <div class="grid grid-cols-1 gap-2">
            ${optsList.map((opt, idx) => {
              const label = typeof opt === "string" ? opt : (opt.label || opt.title || opt.description || JSON.stringify(opt));
              const safeAttr = escapeHtml(label).replace(/"/g, "&quot;");
              return `
                <button
                  type="button"
                  onclick="selectConflictOption(this.getAttribute('data-option'))"
                  data-option="${safeAttr}"
                  class="text-left p-2.5 rounded-xl bg-slate-950/80 hover:bg-amber-500/15 border border-amber-500/30 hover:border-amber-400 text-xs text-amber-100 transition flex items-start gap-2"
                >
                  <span class="px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-300 font-mono text-[10px] shrink-0">${String.fromCharCode(65 + idx)}</span>
                  <span class="leading-relaxed">${escapeHtml(label)}</span>
                </button>
              `;
            }).join("")}
          </div>
        `;
        optionsEl.classList.remove("hidden");
      } else {
        optionsEl.innerHTML = "";
        optionsEl.classList.add("hidden");
      }
    }

    if (banner) banner.classList.remove("hidden");
    const ansInput = document.getElementById("clarificationAnswerInput");
    if (ansInput) ansInput.focus();
    lucide.createIcons();
    return;
  }

  if (payload.type === "review_specification") {








    setStepStatus("synthesizer", "paused", "Ожидает утверждения");
    showSpecification(payload.specification);
    showCabinet();
  }
}

// =========================================================================
// 2. АВАРИЙНАЯ ОСТАНОВКА (КНОПКА СТОП)
// =========================================================================

async function abortCouncilSession() {
  if (!currentThreadId) return;

  if (!confirm("Прервать выполнение и остановить сжигание токенов?")) return;

  try {
    await fetch(`/api/council/abort/${currentThreadId}`, { method: "POST" });
    handleAborted();
  } catch (err) {
    alert("Ошибка при остановке: " + err.message);
  }
}

function handleAborted(message) {
  if (eventSource) eventSource.close();
  finishExecutionState();

  const isDoubleDeath = message && message.includes("Double Death");
  const banner = document.getElementById("pivotAlertBanner");
  if (isDoubleDeath && banner) {
    const title = document.getElementById("pivotBannerTitle");
    const reasonEl = document.getElementById("pivotBannerReason");
    if (title) title.textContent = "🛑 Сессия остановлена Советом (Double Death)";
    if (reasonEl) reasonEl.textContent = message;

    banner.classList.remove("hidden");
    banner.classList.add("flex");
  }

  // Отмечаем текущий шаг как прерванный
  const nodes = ["director", "critic", "realist", "validator", "synthesizer"];
  nodes.forEach(node => {
    const stepEl = document.getElementById(`step-${node}`);
    const statusEl = stepEl.querySelector(".step-status");
    if (statusEl && statusEl.textContent.includes("...")) {
      setStepStatus(node, "paused", isDoubleDeath ? "Отклонено" : "Прервано пользователем");
    }
  });

  if (isDoubleDeath) {
    alert("🛑 " + message);
  } else {
    alert("⏹ Сессия Совета принудительно остановлена. Расход токенов прекращен.");
  }
  loadSessionsList();
}

function finishExecutionState() {
  document.getElementById("startBtn").disabled = false;
  const abortBtn = document.getElementById("abortBtn");
  abortBtn.classList.add("hidden");
  abortBtn.classList.remove("inline-flex");
}

// =========================================================================
// 3. ПЕРСИСТЕНТНОСТЬ И ИСТОРИЯ СЕССИЙ (DRAWER)
// =========================================================================

function closeHistorySidebar() {
  const sidebar = document.getElementById("historySidebar");
  const overlay = document.getElementById("sidebarOverlay");
  if (sidebar) sidebar.classList.add("-translate-x-full");
  if (overlay) overlay.classList.add("hidden");
}

function toggleHistorySidebar() {
  const sidebar = document.getElementById("historySidebar");
  const overlay = document.getElementById("sidebarOverlay");
  const isOpen = !sidebar.classList.contains("-translate-x-full");

  if (isOpen) {
    closeHistorySidebar();
  } else {
    sidebar.classList.remove("-translate-x-full");
    overlay.classList.remove("hidden");
    loadSessionsList();
  }
}

async function loadSessionsList() {
  try {
    const res = await fetch("/api/council/sessions");
    if (!res.ok) return;

    const data = await res.json();
    allSessions = data.sessions || [];

    // Обновляем бейдж количества сессий в шапке
    document.getElementById("sessionsCountBadge").textContent = allSessions.length;

    renderSessionsList(allSessions);
  } catch (err) {
    console.error("Ошибка загрузки истории:", err);
  }
}

function renderSessionsList(sessions) {
  const container = document.getElementById("historySessionsList");
  if (!sessions.length) {
    container.innerHTML = '<div class="text-center py-8 text-xs text-slate-500">Нет сохраненных сессий</div>';
    return;
  }

  container.innerHTML = sessions.map(s => {
    const dateStr = s.created_at ? new Date(s.created_at).toLocaleDateString("ru-RU", { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' }) : "";
    const isCurrent = s.thread_id === currentThreadId;
    const cost = formatCost(s.total_cost_usd);

    let statusBadge = '<span class="px-1.5 py-0.5 rounded text-[10px] bg-emerald-500/20 text-emerald-400">Завершено</span>';
    if (s.status === "aborted") {
      statusBadge = '<span class="px-1.5 py-0.5 rounded text-[10px] bg-rose-500/20 text-rose-400">Прервано</span>';
    } else if (s.status === "clarifying" || s.status === "debating" || s.status === "review") {
      statusBadge = '<span class="px-1.5 py-0.5 rounded text-[10px] bg-amber-500/20 text-amber-400">В процессе</span>';
    }

    return `
      <div 
        onclick="selectSession('${s.thread_id}')"
        class="p-3 rounded-xl border ${isCurrent ? 'border-indigo-500 bg-indigo-950/30' : 'border-slate-800 bg-slate-950/60'} hover:border-slate-700 cursor-pointer transition flex flex-col gap-1.5 group relative"
      >
        <div class="flex items-center justify-between text-[11px] text-slate-400">
          <div class="flex items-center gap-2">
            <span class="font-mono text-indigo-400 font-semibold">#${s.thread_id}</span>
            <span>${dateStr}</span>
          </div>

          <div class="flex items-center gap-1">
            <button onclick="renameSessionItem('${s.thread_id}', event)" title="Переименовать задачу" class="p-1 rounded text-slate-500 hover:text-indigo-300 hover:bg-slate-800 transition"><i data-lucide="pencil" class="w-3.5 h-3.5"></i></button>
            <button onclick="deleteSessionItem('${s.thread_id}', event)" title="Удалить сессию" class="p-1 rounded text-slate-500 hover:text-rose-400 hover:bg-rose-950/40 transition"><i data-lucide="trash-2" class="w-3.5 h-3.5"></i></button>
          </div>





        </div>
        <p class="text-xs text-slate-200 line-clamp-2 font-medium group-hover:text-indigo-300 transition pr-2">
          ${escapeHtml(s.title || s.task || "Без описания")}
        </p>
        <div class="flex items-center justify-between pt-1 border-t border-slate-800/60 text-[10px]">
          ${statusBadge}
          <span class="font-mono text-emerald-400" title="Фактическая стоимость по леджеру вызовов (${escapeHtml(s.model_preset || 'standard')})">${cost} (${(s.total_tokens || 0).toLocaleString()} tok)</span>
        </div>
      </div>
    `;
  }).join("");

  lucide.createIcons();
}


async function renameSessionItem(threadId, event) {
  if (event) event.stopPropagation();
  const session = allSessions.find(s => s.thread_id === threadId);
  const currentTitle = session ? (session.custom_title || session.title || session.task || "") : "";
  const newTitle = prompt("Введите название для этой задачи:", currentTitle);
  if (newTitle === null) return;
  const trimmed = newTitle.trim();
  if (!trimmed) {
    alert("Название не может быть пустым.");
    return;
  }

  try {
    const res = await fetch(`/api/council/session/${threadId}/title`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: trimmed })
    });

    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || "Не удалось переименовать задачу");
    }

    const data = await res.json();
    if (session) {
      session.custom_title = data.custom_title;
      session.title = data.title;
    }
    renderSessionsList(allSessions);

    if (currentThreadId === threadId) {
      const activeText = document.getElementById("activeSessionTaskText");
      if (activeText) activeText.textContent = data.title;
    }
  } catch (err) {
    alert("Ошибка переименования: " + err.message);
  }
}

async function deleteSessionItem(threadId, event) {
  if (event) event.stopPropagation();
  if (!confirm(`Удалить сессию #${threadId} и все её сохраненные отчеты?`)) return;

  try {
    const res = await fetch(`/api/council/session/${threadId}`, { method: "DELETE" });
    if (!res.ok) throw new Error("Не удалось удалить сессию");

    if (currentThreadId === threadId) {
      createNewSession();
    } else {
      try {
        if (localStorage.getItem("active_council_session") === threadId) {
          localStorage.removeItem("active_council_session");
        }
      } catch (e) {}
    }
    loadSessionsList();
  } catch (err) {
    alert("Ошибка при удалении: " + err.message);
  }
}

async function clearAllHistory() {
  if (!confirm("Вы уверены, что хотите удалить ВСЮ историю сессий из хранилища?")) return;

  try {
    const res = await fetch("/api/council/sessions", { method: "DELETE" });
    if (!res.ok) throw new Error("Не удалось очистить историю");

    createNewSession();
    loadSessionsList();
  } catch (err) {
    alert("Ошибка при очистке: " + err.message);
  }
}

function filterHistoryList() {
  const query = document.getElementById("historySearchInput").value.toLowerCase();
  const filtered = allSessions.filter(s => s.task.toLowerCase().includes(query) || s.thread_id.toLowerCase().includes(query));
  renderSessionsList(filtered);
}

function resetReviewButtons(isApproved = false) {
  const container = document.getElementById("reviewButtons");
  if (!container) return;
  if (isApproved) {
    container.innerHTML = `
      <span class="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl text-sm font-semibold bg-emerald-500/20 text-emerald-400 border border-emerald-500/30">
        <i data-lucide="check-circle" class="w-4 h-4"></i>
        <span>Спецификация официально утверждена!</span>
      </span>
    `;
  } else {
    container.innerHTML = `
      <button 
        onclick="approveSpecification()"
        class="px-4 py-2 rounded-xl text-sm font-semibold bg-emerald-500 hover:bg-emerald-400 text-slate-950 shadow-lg shadow-emerald-500/20 transition flex items-center gap-2"
      >
        <i data-lucide="check" class="w-4 h-4"></i>
        <span>Утвердить спецификацию</span>
      </button>
      <button 
        onclick="toggleRefineBox()"
        class="px-4 py-2 rounded-xl text-sm font-semibold bg-slate-800 hover:bg-slate-700 text-slate-200 border border-slate-700 transition flex items-center gap-2"
      >
        <i data-lucide="rotate-ccw" class="w-4 h-4"></i>
        <span>Отправить на доработку</span>
      </button>
    `;
  }
  lucide.createIcons();
}

// Восстановление сессии в 1 клик
async function selectSession(threadId, silent = false) {
  // 1. Немедленно отключаем активный фоновый SSE стрим
  if (eventSource) {
    eventSource.close();
    eventSource = null;
  }

  // 2. Полный сброс всего интерфейса до чистого состояния (исключает залипание старых данных)
  resetUI();
  closeHistorySidebar();

  try {
    const res = await fetch(`/api/council/session/${threadId}`);
    if (!res.ok) throw new Error("Не удалось загрузить данные сессии");

    const data = await res.json();
    restoreFullSession(data);
  } catch (err) {
    if (!silent) {
      alert("Ошибка загрузки сессии: " + err.message);
    }
    throw err;
  }
}

function restoreFullSession(data) {
  const meta = data.meta || {};
  currentThreadId = meta.thread_id;
  const canContinue = !!data.can_continue;
  const nextNode = data.next_node || null;
  const isRunning = !!data.is_running;

  // Сохраняем активную сессию в localStorage для авто-восстановления при F5
  if (currentThreadId) {
    try {
      localStorage.setItem("active_council_session", currentThreadId);
    } catch (e) {}
  }

  updateSessionIndicator(currentThreadId, true, canContinue, nextNode);
  document.getElementById("taskInput").value = meta.task || "";
  const presetSel = document.getElementById("modelPresetSelect");
  const restoredPreset = meta.model_preset || activeDefaultPreset || "standard";
  if (presetSel) presetSel.value = restoredPreset;
  updateHeaderModelBadge(restoredPreset);

  // 1. Восстановление баннера Пивота или аварийного останова (Double Death)
  const pBanner = document.getElementById("pivotAlertBanner");
  const pTitle = document.getElementById("pivotBannerTitle");
  const pReason = document.getElementById("pivotBannerReason");

  if (meta.is_aborted || meta.status === "aborted") {
    if (pBanner) {
      pBanner.classList.remove("hidden");
      pBanner.classList.add("flex");
      if (pTitle) pTitle.textContent = "🛑 Сессия остановлена Советом (Double Death)";
      if (pReason) pReason.textContent = "Совет отклонил обе предложенные технические гипотезы реализации.";
    }
  } else if (meta.pivot_count && meta.pivot_count > 0) {
    if (pBanner) {
      pBanner.classList.remove("hidden");
      pBanner.classList.add("flex");
      if (pTitle) pTitle.textContent = `🔄 В сессии был совершен Пивот (Попытка ${meta.pivot_count + 1})`;
      if (pReason) pReason.textContent = "Концепт был автоматически пересмотрен Директором после замечаний Совета.";
    }
  } else {
    if (pBanner) {
      pBanner.classList.add("hidden");
      pBanner.classList.remove("flex");
    }
  }

  // 2. Карточки агентов и таймлайн (с гарантированной изоляцией и защитой от залипания)
  // Директор
  if (data.director_draft) {
    updateCard("director", "Сформирован", data.director_draft, "emerald");
    setStepStatus("director", "done", "Готово");
  } else {
    setStepStatus("director", "pending", "Ожидание");
  }

  // Критик
  if (data.critic_report) {
    const isRejected = (meta.pivot_count > 0 && !data.realist_report) || (meta.rejection_reason && !data.realist_report);
    if (isRejected) {
      updateCard("critic", "Отклонен (Пивот)", data.critic_report, "amber");
      setStepStatus("critic", "paused", "Концепт отклонен (Пивот)");
    } else {
      updateCard("critic", "Атака завершена", data.critic_report, "emerald");
      setStepStatus("critic", "done", "Готово");
    }
  } else {
    setStepStatus("critic", "pending", "Ожидание");
  }

  // Реалист
  if (data.realist_report) {
    const isRejected = (meta.rejection_reason && !data.validation_report);
    if (isRejected) {
      updateCard("realist", "Отклонен (Пивот)", data.realist_report, "amber");
      setStepStatus("realist", "paused", "Отклонен (Пивот)");
    } else {
      updateCard("realist", "Факты собраны", data.realist_report, "emerald");
      setStepStatus("realist", "done", "Готово");
    }
  } else {
    setStepStatus("realist", "pending", "Ожидание");
  }

  // Валидатор
  if (data.validation_report) {
    updateCard("validator", "Проверено", data.validation_report, "emerald");
    setStepStatus("validator", "done", "Готово");
  } else if (nextNode === "validator") {
    setStepStatus("validator", "paused", "Остановлен (429)");
  } else {
    setStepStatus("validator", "pending", "Ожидание");
  }

  // Синтезатор / Спецификация
  if (data.final_specification) {
    // ВАЖНО: shouldScroll = false при загрузке архива, чтобы страница не прыгала
    showSpecification(data.final_specification, false);
    setStepStatus("synthesizer", "done", meta.is_approved ? "Утверждено" : "Готово");
    resetReviewButtons(!!meta.is_approved);
  } else {
    const specSec = document.getElementById("specificationSection");
    if (specSec) specSec.classList.add("hidden");
    cardRawMarkdown.synthesizer = "";
    resetReviewButtons(false);
    if (nextNode === "synthesizer") {
      setStepStatus("synthesizer", "paused", "В очереди");
    } else {
      setStepStatus("synthesizer", "pending", "Ожидание");
    }
  }

  // 3. Источники Реалиста
  if (meta.sources && meta.sources.length) {
    renderRealistSources(meta.sources);
  } else {
    const sBox = document.getElementById("sourcesBox-realist");
    if (sBox) sBox.classList.add("hidden");
    const sList = document.getElementById("sourcesList-realist");
    if (sList) sList.innerHTML = "";
  }

  renderValidatorCalculations(data.calculations || []);

  // 4. Кабинет: открывается строго при наличии спецификации или непустого чата
  if (data.final_specification || (data.cabinet_chat && data.cabinet_chat.length)) {
    showCabinet();
    renderCabinetHistory(data.cabinet_chat || []);
  } else {
    const cab = document.getElementById("cabinetSection");
    if (cab) cab.classList.add("hidden");
    const cabMsg = document.getElementById("cabinetMessages");
    if (cabMsg) cabMsg.innerHTML = "";
  }

  // 5. Обработка прерываний (clarification_needed)
  if (data.interrupt_payload) {
    handleInterrupt(data.interrupt_payload);
  } else {
    const clarBanner = document.getElementById("clarificationBanner");
    if (clarBanner) clarBanner.classList.add("hidden");
  }

  // 6. Счетчики токенов
  if (meta.token_usage) {
    updateCostDisplay(meta.token_usage);
  } else {
    updateCostDisplay({ prompt_tokens: 0, candidates_tokens: 0, total_cost_usd: 0.0 });
  }

  // 7. Навигация по прогонам (Run Tabs)
  renderRunTabs(data.runs_history || [], data.current_run, data.viewing_run);

  // 8. Управление фоновым выполнением и кнопками
  if (isRunning) {
    const startBtn = document.getElementById("startBtn");
    const abortBtn = document.getElementById("abortBtn");
    if (startBtn) startBtn.disabled = true;
    if (abortBtn) {
      abortBtn.classList.remove("hidden");
      abortBtn.classList.add("inline-flex");
    }
    // Подключаемся к живому потоку активной сессии
    connectSSE(currentThreadId, false);
  } else {
    finishExecutionState();
  }
}

// =========================================================================
// 4. ИНТЕРАКТИВНЫЙ ЧАТ «КАБИНЕТ» (ГЛАВНЫЙ СОВЕТНИК)
// =========================================================================

let currentCabinetHistory = [];

function showCabinet() {
  document.getElementById("cabinetSection").classList.remove("hidden");
  lucide.createIcons();
}

function setCabinetButtonState(generating) {
  isCabinetGenerating = generating;
  const sendBtn = document.getElementById("cabinetSendBtn");
  const sendIcon = document.getElementById("cabinetSendIcon");
  const sendText = document.getElementById("cabinetSendText");
  if (!sendBtn) return;

  if (generating) {
    sendBtn.disabled = false;
    sendBtn.className = "px-5 py-2.5 rounded-xl text-sm font-semibold bg-rose-600 hover:bg-rose-500 text-white shadow-lg shadow-rose-600/30 transition flex items-center gap-2 h-[42px] shrink-0 animate-pulse";
    if (sendIcon) sendIcon.setAttribute("data-lucide", "square");
    if (sendText) sendText.textContent = "Стоп";
  } else {
    sendBtn.disabled = false;
    sendBtn.className = "px-5 py-2.5 rounded-xl text-sm font-semibold bg-indigo-600 hover:bg-indigo-500 text-white shadow-lg shadow-indigo-600/20 transition flex items-center gap-2 disabled:opacity-50 h-[42px] shrink-0";
    if (sendIcon) sendIcon.setAttribute("data-lucide", "send");
    if (sendText) sendText.textContent = "Спросить";
  }
  lucide.createIcons();
}

function handleCabinetActionBtn() {
  if (isCabinetGenerating) {
    stopCabinetMessage();
  } else {
    sendCabinetMessage();
  }
}

async function stopCabinetMessage() {
  if (!isCabinetGenerating) return;

  if (cabinetAbortController) {
    cabinetAbortController.abort();
    cabinetAbortController = null;
  }

  if (currentThreadId) {
    fetch(`/api/cabinet/stop/${currentThreadId}`, { method: "POST" }).catch(() => {});
  }

  const loadingBubble = document.getElementById("cabinetLoadingBubble");
  if (loadingBubble) loadingBubble.remove();

  // ВОЗВРАЩАЕМ ВВЕДЕННЫЙ ТЕКСТ ОБРАТНО В ПОЛЕ ВВОДА (как в Antigravity)
  const input = document.getElementById("cabinetInput");
  if (input && pendingCabinetMessage) {
    input.value = pendingCabinetMessage;
    autoResizeTextarea(input);
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  }

  setCabinetButtonState(false);
}

function appendCabinetLoadingBubble() {
  const container = document.getElementById("cabinetMessages");
  const bubble = document.createElement("div");
  bubble.id = "cabinetLoadingBubble";
  bubble.className = "bg-slate-950/80 border border-indigo-500/20 rounded-2xl p-4 text-xs text-indigo-300 flex items-center gap-3 animate-pulse";
  bubble.innerHTML = `
    <i data-lucide="loader-2" class="w-4 h-4 animate-spin text-indigo-400"></i>
    <span>Главный советник анализирует контекст спецификации и готовит взвешенный ответ...</span>
  `;
  container.appendChild(bubble);
  container.scrollTop = container.scrollHeight;
  lucide.createIcons();
}

async function sendCabinetMessage() {
  if (isCabinetGenerating) {
    return stopCabinetMessage();
  }
  const input = document.getElementById("cabinetInput");
  const msg = input.value.trim();
  if (!msg || !currentThreadId) return;

  pendingCabinetMessage = msg;
  input.value = "";
  autoResizeTextarea(input);

  // Добавляем реплику пользователя
  appendCabinetBubble("user", msg, currentCabinetHistory.length);

  // Добавляем временный спиннер загрузки
  appendCabinetLoadingBubble();

  setCabinetButtonState(true);
  cabinetAbortController = new AbortController();

  try {
    const res = await fetch(`/api/cabinet/chat/${currentThreadId}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: msg }),
      signal: cabinetAbortController.signal
    });

    const loadingBubble = document.getElementById("cabinetLoadingBubble");
    if (loadingBubble) loadingBubble.remove();

    if (!res.ok) {
      if (res.status === 499) {
        return; // Отменено пользователем
      }
      const errData = await res.json().catch(() => ({}));
      throw new Error(errData.detail || "Ошибка сервера при обращении к Кабинету");
    }

    const data = await res.json();
    if (data.history) {
      currentCabinetHistory = data.history;
      renderCabinetHistory(currentCabinetHistory);
    } else {
      appendCabinetBubble("advisor", data, currentCabinetHistory.length);
    }

    // Успешный ответ: сбрасываем pending сообщение
    pendingCabinetMessage = "";

    // Обновляем счетчик расходов
    if (data.total_cost_usd !== undefined) {
      updateCostDisplay({
        total_tokens: data.total_tokens,
        total_cost_usd: data.total_cost_usd
      });
    }

  } catch (err) {
    const loadingBubble = document.getElementById("cabinetLoadingBubble");
    if (loadingBubble) loadingBubble.remove();

    if (err.name === "AbortError") {
      console.log("[Cabinet] Генерация отменена пользователем");
      return;
    }
    alert("Ошибка Кабинета: " + err.message);
    if (input && pendingCabinetMessage) {
      input.value = pendingCabinetMessage;
      autoResizeTextarea(input);
    }
  } finally {
    setCabinetButtonState(false);
    cabinetAbortController = null;
  }
}

function appendCabinetBubble(type, content, turnIndex = null) {
  const container = document.getElementById("cabinetMessages");
  if (!container) return;

  if (type === "user") {
    const userText = typeof content === "string" ? content : (content.user || "");
    const bubble = document.createElement("div");
    bubble.className = "flex justify-end group relative mb-3";
    
    const rollbackBtnHtml = turnIndex !== null ? `
      <button 
        type="button" 
        onclick="rollbackCabinetTurn(${turnIndex})" 
        class="px-2 py-0.5 rounded-md text-indigo-300 hover:text-white hover:bg-indigo-500/50 transition flex items-center gap-1 text-[11px] font-medium" 
        title="Вернуть в поле ввода (удалит это и все последующие сообщения)"
      >
        <i data-lucide="rotate-ccw" class="w-3.5 h-3.5"></i>
        <span class="text-[10px]">Вернуть</span>
      </button>
    ` : '';

    bubble.innerHTML = `
      <div class="max-w-2xl bg-indigo-600/30 border border-indigo-500/40 rounded-2xl px-4 py-3 text-sm text-slate-100 shadow-md relative group/userMsg">
        <div class="flex items-center justify-between mb-1 gap-4">
          <div class="text-[10px] font-semibold text-indigo-300 uppercase tracking-wider">Вы:</div>
          <div class="opacity-0 group-hover:opacity-100 group-hover/userMsg:opacity-100 transition-opacity flex items-center gap-1.5 -mr-1">
            ${rollbackBtnHtml}
            <button 
              type="button" 
              onclick="copyCabinetUserMessage(this, ${turnIndex})" 
              class="px-1.5 py-0.5 rounded-md text-indigo-300 hover:text-white hover:bg-indigo-500/50 transition flex items-center gap-1 text-[11px]" 
              title="Скопировать текст вопроса"
            >
              <i data-lucide="copy" class="w-3.5 h-3.5"></i>
            </button>
          </div>
        </div>
        <div class="whitespace-pre-wrap leading-relaxed">${escapeHtml(userText)}</div>
      </div>
    `;
    container.appendChild(bubble);
  } else {
    const bubble = document.createElement("div");
    bubble.className = "space-y-2.5 mb-3 group relative";

    const advisorText = typeof content === "string" ? content : (
      content.advisor || content.reply || content.director_reply || content.director || ""
    );
    const criticText = typeof content === "object" ? (content.critic_reply || content.critic || "") : "";

    let html = "";

    if (advisorText) {
      html += `
        <div class="bg-slate-950/80 border border-indigo-500/30 rounded-2xl p-4 text-sm shadow-md group/advisor relative">
          <div class="flex items-center justify-between mb-1.5">
            <div class="flex items-center gap-2 text-xs font-bold text-indigo-400">
              <i data-lucide="target" class="w-3.5 h-3.5"></i>
              <span>🎯 Главный советник (Product & System Lead):</span>
            </div>
            <div class="opacity-0 group-hover:opacity-100 group-hover/advisor:opacity-100 transition-opacity">
              <button 
                type="button" 
                onclick="copyCabinetAdvisorText(this, ${turnIndex}, 'advisor')" 
                class="px-2 py-0.5 rounded-md text-slate-400 hover:text-white hover:bg-slate-800 transition flex items-center gap-1 text-[11px]" 
                title="Скопировать ответ Советника"
              >
                <i data-lucide="copy" class="w-3.5 h-3.5"></i>
                <span class="text-[10px] copy-label">Копировать</span>
              </button>
            </div>
          </div>
          <div class="prose text-slate-200 text-xs sm:text-sm leading-relaxed">${marked.parse(advisorText)}</div>
        </div>
      `;
    }

    if (criticText) {
      html += `
        <div class="bg-slate-950/80 border border-rose-500/30 rounded-2xl p-4 text-sm shadow-md group/critic relative">
          <div class="flex items-center justify-between mb-1.5">
            <div class="flex items-center gap-2 text-xs font-bold text-rose-400">
              <i data-lucide="flame" class="w-3.5 h-3.5"></i>
              <span>🥊 Зам Директора (Devil's Advocate):</span>
            </div>
            <div class="opacity-0 group-hover:opacity-100 group-hover/critic:opacity-100 transition-opacity">
              <button 
                type="button" 
                onclick="copyCabinetAdvisorText(this, ${turnIndex}, 'critic')" 
                class="px-2 py-0.5 rounded-md text-slate-400 hover:text-white hover:bg-slate-800 transition flex items-center gap-1 text-[11px]" 
                title="Скопировать ответ"
              >
                <i data-lucide="copy" class="w-3.5 h-3.5"></i>
                <span class="text-[10px] copy-label">Копировать</span>
              </button>
            </div>
          </div>
          <div class="prose text-slate-200 text-xs sm:text-sm leading-relaxed">${marked.parse(criticText)}</div>
        </div>
      `;
    }

    bubble.innerHTML = html;
    container.appendChild(bubble);
  }

  lucide.createIcons();
  container.scrollTop = container.scrollHeight;
}

function renderCabinetHistory(history) {  // active implementation
  currentCabinetHistory = Array.isArray(history) ? history : [];
  const container = document.getElementById("cabinetMessages");
  if (!container) return;

  if (!currentCabinetHistory.length) {
    container.innerHTML = '<div class="text-xs text-slate-500 text-center py-4">Кабинет открыт. Задайте вопрос Главному советнику.</div>';
    return;
  }

  container.innerHTML = "";
  currentCabinetHistory.forEach((item, index) => {
    if (item.user) {
      appendCabinetBubble("user", item.user, index);
    }
    const advisorMsg = item.advisor || item.director || "";
    const criticMsg = item.critic || "";
    if (advisorMsg || criticMsg) {
      appendCabinetBubble("advisor", {
        advisor: advisorMsg,
        critic: criticMsg
      }, index);
    }
  });
  lucide.createIcons();
}

async function rollbackCabinetTurn(turnIndex) {
  if (!currentThreadId) return;
  if (!currentCabinetHistory || turnIndex < 0 || turnIndex >= currentCabinetHistory.length) return;

  const targetTurn = currentCabinetHistory[turnIndex];
  const userText = targetTurn ? (targetTurn.user || "") : "";
  const totalTurns = currentCabinetHistory.length;
  const isLastTurn = (turnIndex === totalTurns - 1);

  if (!isLastTurn) {
    const deletedCount = (totalTurns - turnIndex);
    const confirmed = confirm(
      `Вы собираетесь вернуть сообщение из истории диалога.\n\n` +
      `Это действие удалит данное сообщение и ВСЕ последующие ответы (${deletedCount} реплик) из чата.\n\n` +
      `Текст сообщения вернется в поле ввода для редактирования.\n\n` +
      `Продолжить?`
    );
    if (!confirmed) return;
  }

  if (isCabinetGenerating) {
    await stopCabinetMessage();
  }

  const input = document.getElementById("cabinetInput");
  if (input && userText) {
    input.value = userText;
    autoResizeTextarea(input);
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  }

  try {
    const res = await fetch(`/api/cabinet/rollback/${currentThreadId}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ turn_index: turnIndex })
    });

    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || "Не удалось откатить диалог на сервере");
    }

    const data = await res.json();
    currentCabinetHistory = data.history || [];
    renderCabinetHistory(currentCabinetHistory);
  } catch (err) {
    alert("Ошибка отката диалога: " + err.message);
  }
}

function copyCabinetUserMessage(btn, turnIndex) {
  let text = "";
  if (turnIndex !== null && currentCabinetHistory[turnIndex]) {
    text = currentCabinetHistory[turnIndex].user || "";
  }
  if (!text) {
    const bubble = btn.closest(".group");
    const textEl = bubble ? bubble.querySelector(".whitespace-pre-wrap") : null;
    text = textEl ? textEl.textContent : "";
  }
  if (!text) return;

  const onCopied = () => {
    const icon = btn.querySelector("i");
    if (icon) {
      const orig = icon.getAttribute("data-lucide");
      icon.setAttribute("data-lucide", "check");
      btn.classList.add("text-emerald-400");
  
      setTimeout(() => {
        icon.setAttribute("data-lucide", orig || "copy");
        btn.classList.remove("text-emerald-400");
    
      }, 1500);
    }
  };

  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(onCopied).catch(() => fallbackCopyText(text, onCopied));
  } else {
    fallbackCopyText(text, onCopied);
  }
}

function copyCabinetAdvisorText(btn, turnIndex, role = "advisor") {
  let text = "";
  if (turnIndex !== null && currentCabinetHistory[turnIndex]) {
    const turn = currentCabinetHistory[turnIndex];
    if (role === "critic") {
      text = turn.critic || turn.critic_reply || "";
    } else {
      text = turn.advisor || turn.reply || turn.director_reply || turn.director || "";
    }
  }
  if (!text) {
    const card = btn.closest(".group");
    const prose = card ? card.querySelector(".prose") : null;
    text = prose ? prose.innerText : "";
  }
  if (!text) return;

  const onCopied = () => {
    const label = btn.querySelector(".copy-label");
    const icon = btn.querySelector("i");
    if (label) label.textContent = "Скопировано! ✓";
    if (icon) icon.setAttribute("data-lucide", "check");
    btn.classList.add("text-emerald-400");


    setTimeout(() => {
      if (label) label.textContent = "Копировать";
      if (icon) icon.setAttribute("data-lucide", "copy");
      btn.classList.remove("text-emerald-400");
  
    }, 1500);
  };

  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(onCopied).catch(() => fallbackCopyText(text, onCopied));
  } else {
    fallbackCopyText(text, onCopied);
  }
}

/* removed old cabinet */
/*
  const container = document.getElementById("cabinetMessages");

  if (type === "user") {
    const bubble = document.createElement("div");
    bubble.className = "flex justify-end";
    bubble.innerHTML = `
      <div class="max-w-2xl bg-indigo-600/30 border border-indigo-500/40 rounded-2xl px-4 py-3 text-sm text-slate-100 shadow-md">
        <div class="text-[10px] font-semibold text-indigo-300 uppercase tracking-wider mb-1">Вы:</div>
        <div>${escapeHtml(content)}</div>
      </div>
    `;
    container.appendChild(bubble);
  } else {
    const bubble = document.createElement("div");
    bubble.className = "space-y-2.5";

    // Извлекаем текст советника (с полной обратной совместимостью)
    const advisorText = typeof content === "string" ? content : (
      content.advisor || content.reply || content.director_reply || content.director || ""
    );
    const criticText = typeof content === "object" ? (content.critic_reply || content.critic || "") : "";

    let html = "";

    // 1. Карточка Главного советника (или Директора для старых сессий)
    if (advisorText) {
      html += `
        <div class="bg-slate-950/80 border border-indigo-500/30 rounded-2xl p-4 text-sm shadow-md">
          <div class="flex items-center gap-2 mb-1.5 text-xs font-bold text-indigo-400">
            <i data-lucide="target" class="w-3.5 h-3.5"></i>
            <span>🎯 Главный советник (Product & System Lead):</span>
          </div>
          <div class="prose text-slate-200 text-xs sm:text-sm leading-relaxed">${marked.parse(advisorText)}</div>
        </div>
      `;
    }

    // 2. Если в старых сессиях присутствовал ответ Критика/Зама — сохраняем его
    if (criticText) {
      html += `
        <div class="bg-slate-950/80 border border-rose-500/30 rounded-2xl p-4 text-sm shadow-md">
          <div class="flex items-center gap-2 mb-1.5 text-xs font-bold text-rose-400">
            <i data-lucide="flame" class="w-3.5 h-3.5"></i>
            <span>🥊 Зам Директора (Devil's Advocate):</span>
          </div>
          <div class="prose text-slate-200 text-xs sm:text-sm leading-relaxed">${marked.parse(criticText)}</div>
        </div>
      `;
    }

    bubble.innerHTML = html;
    container.appendChild(bubble);

  }

  container.scrollTop = container.scrollHeight;
}

function renderCabinetHistory(history) {  // active implementation
  const container = document.getElementById("cabinetMessages");
  if (!history || !history.length) {
    container.innerHTML = '<div class="text-xs text-slate-500 text-center py-4">Кабинет открыт. Задайте вопрос Главному советнику.</div>';
    return;
  }

  container.innerHTML = "";
  history.forEach(item => {
    if (item.user) {
      appendCabinetBubble("user", item.user);
    }
    // Строгая обратная совместимость:
    // если в старых сессиях были item.director и item.critic, либо в новых item.advisor
    const advisorMsg = item.advisor || item.director || "";
    const criticMsg = item.critic || "";
    if (advisorMsg || criticMsg) {
      appendCabinetBubble("advisor", {
        advisor: advisorMsg,
        critic: criticMsg
      });
    }
  });
}

};

*/
function cleanMarkdownMath(text) {
  if (!text) return "";
  let s = text;
  // Убираем двойные блоки $$...$$
  s = s.replace(/\$\$([\s\S]*?)\$\$/g, "$1");
  // Преобразование \text{...} -> ...
  s = s.replace(/\\text\{([^}]+)\}/g, "$1");
  // Преобразование \mathbf{...} -> **...**
  s = s.replace(/\\mathbf\{([^}]+)\}/g, "**$1**");
  // Символы умножения и приближения
  s = s.replace(/\\times/g, "×");
  s = s.replace(/\\approx/g, "≈");
  s = s.replace(/\\le/g, "≤").replace(/\\ge/g, "≥");
  s = s.replace(/\\cdot/g, "·");
  // Очистка знаков $ вокруг математических выражений (только если внутри есть знаки математики, чтобы не ломать $3,000 или $50/мес)
  s = s.replace(/\$([^$\n]*?[=×+≈≤≥\^\\_][^$\n]*?)\$/g, "$1");
  return s;
}

async function applyCabinetToRefine() {
  const container = document.getElementById("cabinetMessages");
  const bubbles = container.querySelectorAll(".prose");

  if (!bubbles.length) {
    alert("Диалог в Кабинете пуст. Сначала задайте вопрос Главному советнику и согласуйте изменения.");
    const input = document.getElementById("cabinetInput");
    if (input) input.focus();
    return;
  }

  if (!currentThreadId) {
    alert("Сессия не выбрана.");
    return;
  }

  const applyBtn = document.getElementById("cabinetApplyBtn");
  const origHtml = applyBtn ? applyBtn.innerHTML : "";
  if (applyBtn) {
    applyBtn.disabled = true;
    applyBtn.innerHTML = `<i data-lucide="loader-2" class="w-3.5 h-3.5 animate-spin"></i> <span>Генерация патча...</span>`;

  }

  try {
    const res = await fetch(`/api/cabinet/patch/${currentThreadId}`, {
      method: "POST"
    });

    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      throw new Error(errData.detail || "Не удалось сформировать патч требований");
    }

    const data = await res.json();
    const patch = (data.patch || "").trim();
    if (!patch) throw new Error("Получен пустой патч требований от модели");

    // Подставляем сформированный структурированный патч в поле правок
    const box = document.getElementById("refineBox");
    const input = document.getElementById("refineFeedbackInput");
    if (box && input) {
      box.classList.remove("hidden");
      input.value = patch;
      box.scrollIntoView({ behavior: "smooth" });
    }

    // Предлагаем немедленный перезапуск Совета с этим патчем
    const confirmed = confirm(
      "Сформирован структурированный патч требований:\n\n" +
      patch +
      "\n\nПередать этот патч Совету Стратегов для доработки прямо сейчас?"
    );

    if (confirmed) {
      await submitDirectRefine(patch);
    }
  } catch (err) {
    alert("Ошибка фиксации патча: " + err.message);
  } finally {
    if (applyBtn) {
      applyBtn.disabled = false;
      applyBtn.innerHTML = origHtml;
  
    }
  }
}

async function submitDirectRefine(feedback) {
  setStepStatus("synthesizer", "done", "Отправлено на доработку");
  handleNodeStart("director", "Пересматривает концепт по правкам...");
  ["critic", "realist", "validator"].forEach(n => {
    setStepStatus(n, "pending", "Ожидание");
    updateCard(n, "В очереди", "<p class='text-slate-500 italic'>Ожидание новой редакции...</p>", "slate");
  });

  const startBtn = document.getElementById("startBtn");
  const abortBtn = document.getElementById("abortBtn");
  startBtn.disabled = true;
  abortBtn.classList.remove("hidden");
  abortBtn.classList.add("inline-flex");

  try {
    const res = await fetch(`/api/council/resume/${currentThreadId}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ response: { action: "refine", feedback }, model_preset: getSelectedPreset() })
    });

    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      throw new Error(errData.detail || `Ошибка сервера: ${res.statusText}`);
    }

    connectSSE(currentThreadId, false);
  } catch (err) {
    alert("Ошибка отправки правок: " + err.message);
    finishExecutionState();
  }
}

// =========================================================================
// 5. ИСТОЧНИКИ РЕАЛИСТА И КАРТОЧКИ
// =========================================================================

function renderRealistSources(sources) {
  const box = document.getElementById("sourcesBox-realist");
  const list = document.getElementById("sourcesList-realist");
  if (!sources || !sources.length) {
    box.classList.add("hidden");
    return;
  }

  box.classList.remove("hidden");
  list.innerHTML = sources.map(s => `
    <a 
      href="${s.url}" 
      target="_blank" 
      rel="noopener noreferrer"
      class="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs bg-cyan-950/40 hover:bg-cyan-900/60 border border-cyan-500/30 text-cyan-300 transition"
      title="${escapeHtml(s.title)}"
    >
      <span class="max-w-[180px] truncate">${escapeHtml(s.title || s.domain)}</span>
      <i data-lucide="external-link" class="w-3 h-3 shrink-0"></i>
    </a>
  `).join("");

  lucide.createIcons();
}

function renderValidatorCalculations(calculations) {
  const box = document.getElementById("calculationsBox-validator");
  const list = document.getElementById("calculationsList-validator");
  if (!box || !list) return;

  if (!calculations || !calculations.length) {
    box.classList.add("hidden");
    list.innerHTML = "";
    return;
  }

  box.classList.remove("hidden");
  list.innerHTML = calculations.map((calc, idx) => {
    const label = calc.label || `check_${idx + 1}`;
    const outcome = (calc.outcome || "OK").toString();
    const isOk = outcome.toUpperCase().includes("OK") || outcome === "EXECUTED";
    const badgeClass = isOk
      ? "bg-emerald-500/20 text-emerald-300 border-emerald-500/30"
      : "bg-amber-500/20 text-amber-300 border-amber-500/30";
    const codeSnippet = (calc.code || "").trim();
    const outSnippet = (calc.output || "").trim();
    return `
      <details class="rounded-xl border border-slate-800 bg-slate-900/80 overflow-hidden" ${idx === 0 ? "open" : ""}>
        <summary class="px-3 py-2 text-xs font-mono flex items-center justify-between cursor-pointer hover:bg-slate-800/60 transition">
          <span class="text-slate-200 truncate">#${calc.index || (idx + 1)} • ${escapeHtml(label)}</span>
          <span class="text-[10px] px-1.5 py-0.5 rounded border ${badgeClass}">${escapeHtml(outcome)}</span>
        </summary>
        <div class="px-3 pb-2.5 pt-1 space-y-1.5 border-t border-slate-800/80">
          ${codeSnippet ? `<pre class="text-[11px] font-mono text-indigo-200 bg-slate-950 p-2 rounded-lg overflow-x-auto whitespace-pre-wrap">${escapeHtml(codeSnippet)}</pre>` : ""}
          ${outSnippet ? `<pre class="text-[11px] font-mono text-emerald-300 bg-slate-950/90 p-2 rounded-lg overflow-x-auto whitespace-pre-wrap">${escapeHtml(outSnippet)}</pre>` : ""}
        </div>
      </details>
    `;
  }).join("");

  lucide.createIcons();
}

function updateCard(node, badgeText, markdownText, colorScheme = "emerald") {
  cardRawMarkdown[node] = markdownText;
  const badge = document.getElementById(`badge-${node}`);
  const content = document.getElementById(`content-${node}`);

  if (badge) {
    badge.textContent = badgeText;
    if (colorScheme === "amber") {
      badge.className = "text-xs px-2.5 py-0.5 rounded-full bg-amber-500/20 text-amber-300 border border-amber-500/40 font-medium";
    } else if (colorScheme === "rose") {
      badge.className = "text-xs px-2.5 py-0.5 rounded-full bg-rose-500/20 text-rose-300 border border-rose-500/40 font-medium";
    } else if (colorScheme === "slate") {
      badge.className = "text-xs px-2.5 py-0.5 rounded-full bg-slate-800 text-slate-400 border border-slate-700";
    } else if (colorScheme === "indigo") {
      badge.className = "text-xs px-2.5 py-0.5 rounded-full bg-indigo-500/20 text-indigo-300 border border-indigo-500/40 font-medium";
    } else {
      badge.className = "text-xs px-2.5 py-0.5 rounded-full bg-emerald-500/20 text-emerald-400 border border-emerald-500/30 font-medium";
    }
  }

  if (content) {
    content.innerHTML = marked.parse(cleanMarkdownMath(markdownText || ""));
  }
}

function expandModal(node, title) {
  const modal = document.getElementById("expandModal");
  const modalTitle = document.getElementById("expandModalTitle");
  const modalBody = document.getElementById("expandModalBody");

  modalTitle.textContent = title;
  modalBody.innerHTML = marked.parse(cleanMarkdownMath(cardRawMarkdown[node] || "<p class='text-slate-500'>Нет данных</p>"));
  modal.classList.remove("hidden");
  modal.classList.add("flex");
  lucide.createIcons();
}

function closeExpandModal() {
  const modal = document.getElementById("expandModal");
  modal.classList.add("hidden");
  modal.classList.remove("flex");
}

// =========================================================================
// 6. СЧЕТЧИК ТОКЕНОВ И РАСХОДОВ ($)
function formatCost(cost) {
  if (cost === undefined || cost === null || isNaN(cost) || cost <= 0) return "$0.0000";
  if (cost < 0.0001) {
    // Для микро-тестов выводим с 6 знаками, чтобы пользователь видел реальные доли цента: $0.000035
    return "$" + cost.toFixed(6);
  }
  return "$" + cost.toFixed(4);
}

function updateCostDisplay(usage) {
  if (!usage) return;

  const promptEl = document.getElementById("headerPromptTokens");
  const candEl = document.getElementById("headerCandidatesTokens");
  const costEl = document.getElementById("headerCost");
  const badgeEl = document.getElementById("costTrackerBadge");

  lastTokenUsage = usage;
  const pTokens = usage.prompt_tokens || 0;
  const cTokens = usage.candidates_tokens || 0;
  const tTokens = usage.thoughts_tokens || 0;
  const billedOut = cTokens + tTokens;
  
  // Расчет стоимости по формуле Gemini 3.8 Flash ($0.75 in / $3.75 out за 1M, включая токены мышления thoughts):
  const presetInfo = getActivePresetPricing();
  const costIn = (pTokens * presetInfo.inputRate) / 1000000.0;
  const costOut = (billedOut * presetInfo.outputRate) / 1000000.0;
  const totalCost = usage.total_cost_usd !== undefined ? usage.total_cost_usd : (costIn + costOut);

  if (promptEl) promptEl.textContent = pTokens.toLocaleString();
  if (candEl) candEl.textContent = billedOut.toLocaleString();
  if (costEl) costEl.textContent = formatCost(totalCost);

  // Тултип с детальной прозрачной формулой при наведении мыши
  if (badgeEl) {
    const thoughtsLine = tTokens > 0 ? `  (включая ${tTokens.toLocaleString()} токенов reasoning thoughts)\n` : '';
    badgeEl.title = `Пресет: ${presetInfo.label} (${presetInfo.model}, $${presetInfo.inputRate.toFixed(2)} in / $${presetInfo.outputRate.toFixed(2)} out за 1M):\n` +
      `• Вход: ${pTokens.toLocaleString()} токенов × $${presetInfo.inputRate.toFixed(2)} / 1M = $${costIn.toFixed(6)}\n` +
      `• Выход: ${billedOut.toLocaleString()} токенов × $${presetInfo.outputRate.toFixed(2)} / 1M = $${costOut.toFixed(6)}\n` +
      thoughtsLine +
      `• Итого: ${formatCost(totalCost)}`;
  }
}

// =========================================================================
// 7. ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ И РЕВЬЮ
// =========================================================================

async function submitClarification() {
  const answerInput = document.getElementById("clarificationAnswerInput");
  const answer = answerInput.value.trim();
  if (!answer) return alert("Введите ответ для Директора.");

  document.getElementById("clarificationBanner").classList.add("hidden");
  answerInput.value = "";
  setStepStatus("director", "working", "Учитывает уточнения...");

  try {
    await fetch(`/api/council/resume/${currentThreadId}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ response: answer, model_preset: getSelectedPreset() })
    });
  } catch (err) {
    alert("Ошибка отправки ответа: " + err.message);
  }
}

// =========================================================================
// РЕЖИМ РЕДАКТИРОВАНИЯ СПЕЦИФИКАЦИИ (ПО ГАЛОЧКЕ)
// =========================================================================

function resetSpecEditorUI() {
  const toggle = document.getElementById("specEditToggle");
  const editContainer = document.getElementById("specificationEditContainer");
  const content = document.getElementById("specificationContent");
  if (toggle) toggle.checked = false;
  if (editContainer) editContainer.classList.add("hidden");
  if (content) content.classList.remove("hidden");
}

function toggleSpecEditMode() {
  const toggle = document.getElementById("specEditToggle");
  const editContainer = document.getElementById("specificationEditContainer");
  const content = document.getElementById("specificationContent");
  const textarea = document.getElementById("specificationTextarea");

  if (!toggle || !editContainer || !content || !textarea) return;

  if (toggle.checked) {
    // Включаем режим редактирования: подставляем исходный Markdown
    textarea.value = cardRawMarkdown.synthesizer || "";
    updateSpecCharCount();
    content.classList.add("hidden");
    editContainer.classList.remove("hidden");
    textarea.focus();

  } else {
    // Пользователь снял галочку вручную
    cancelSpecEdit();
  }
}

function updateSpecCharCount() {
  const textarea = document.getElementById("specificationTextarea");
  const countEl = document.getElementById("specCharCount");
  if (!textarea || !countEl) return;
  const val = textarea.value || "";
  const chars = val.length;
  const lines = val.split("\n").length;
  countEl.textContent = `${chars.toLocaleString()} симв. (${lines} строк)`;
}

function handleSpecTextareaKeydown(event) {
  // 1. Быстрое сохранение по Ctrl+S / Cmd+S с обязательным preventDefault()
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
    event.preventDefault();
    saveSpecificationChanges();
    return;
  }

  // 2. Удобная вставка табуляции по Tab
  if (event.key === "Tab") {
    event.preventDefault();
    const textarea = event.target;
    const start = textarea.selectionStart;
    const end = textarea.selectionEnd;
    textarea.value = textarea.value.substring(0, start) + "  " + textarea.value.substring(end);
    textarea.selectionStart = textarea.selectionEnd = start + 2;
    updateSpecCharCount();
  }
}

async function saveSpecificationChanges() {
  const textarea = document.getElementById("specificationTextarea");
  const saveBtn = document.getElementById("saveSpecBtn");
  if (!textarea || !currentThreadId) return;

  const newText = textarea.value.trim();
  if (!newText) {
    alert("Спецификация не может быть пустой.");
    return;
  }

  const origBtnHtml = saveBtn ? saveBtn.innerHTML : "";
  if (saveBtn) {
    saveBtn.disabled = true;
    saveBtn.innerHTML = `<i data-lucide="loader-2" class="w-3.5 h-3.5 animate-spin"></i> <span>Сохранение...</span>`;

  }

  try {
    const res = await fetch(`/api/council/specification/${currentThreadId}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ specification: newText })
    });

    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      throw new Error(errData.detail || "Не удалось сохранить спецификацию на сервере");
    }

    // Обновляем состояние в памяти
    cardRawMarkdown.synthesizer = newText;

    // Очищаем формулы через cleanMarkdownMath и перерисовываем Markdown
    const content = document.getElementById("specificationContent");
    if (content) {
      content.innerHTML = marked.parse(cleanMarkdownMath(newText));
    }

    // Выключаем режим редактирования
    resetSpecEditorUI();


  } catch (err) {
    alert("Ошибка сохранения спецификации: " + err.message);
  } finally {
    if (saveBtn) {
      saveBtn.disabled = false;
      saveBtn.innerHTML = origBtnHtml;
  
    }
  }
}

function cancelSpecEdit() {
  const textarea = document.getElementById("specificationTextarea");
  const currentVal = (textarea ? textarea.value : "").trim();
  const originalVal = (cardRawMarkdown.synthesizer || "").trim();

  if (currentVal !== originalVal) {
    if (!confirm("У вас есть несохраненные изменения в спецификации. Отменить их и выйти?")) {
      const toggle = document.getElementById("specEditToggle");
      if (toggle) toggle.checked = true;
      return;
    }
  }

  resetSpecEditorUI();
}

function showSpecification(specMarkdown, shouldScroll = true) {
  cardRawMarkdown.synthesizer = specMarkdown;
  resetSpecEditorUI();
  const section = document.getElementById("specificationSection");
  const content = document.getElementById("specificationContent");
  section.classList.remove("hidden");
  content.innerHTML = marked.parse(cleanMarkdownMath(specMarkdown || ""));
  if (shouldScroll) {
    section.scrollIntoView({ behavior: "smooth" });
  }
  lucide.createIcons();
}

async function approveSpecification() {
  try {
    await fetch(`/api/council/resume/${currentThreadId}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ response: { action: "approve" } })
    });

    resetReviewButtons(true);
    setStepStatus("synthesizer", "done", "Утверждено");
    finishExecutionState();
    loadSessionsList();
  } catch (err) {
    alert("Ошибка утверждения: " + err.message);
  }
}

function toggleRefineBox() {
  const box = document.getElementById("refineBox");
  box.classList.toggle("hidden");
  if (!box.classList.contains("hidden")) {
    document.getElementById("refineFeedbackInput").focus();
  }
}

async function submitRefine() {
  const feedbackInput = document.getElementById("refineFeedbackInput");
  const feedback = feedbackInput.value.trim();
  if (!feedback) return alert("Укажите замечания для Директора.");

  toggleRefineBox();
  feedbackInput.value = "";

  setStepStatus("synthesizer", "done", "Отправлено на доработку");
  handleNodeStart("director", "Пересматривает концепт по правкам...");
  ["critic", "realist", "validator"].forEach(n => {
    setStepStatus(n, "pending", "Ожидание");
    updateCard(n, "В очереди", "<p class='text-slate-500 italic'>Ожидание новой редакции...</p>", "slate");
  });

  const startBtn = document.getElementById("startBtn");
  const abortBtn = document.getElementById("abortBtn");
  startBtn.disabled = true;
  abortBtn.classList.remove("hidden");
  abortBtn.classList.add("inline-flex");

  try {
    const res = await fetch(`/api/council/resume/${currentThreadId}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ response: { action: "refine", feedback }, model_preset: getSelectedPreset() })
    });

    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      throw new Error(errData.detail || `Ошибка сервера: ${res.statusText}`);
    }

    connectSSE(currentThreadId, false);
  } catch (err) {
    alert("Ошибка отправки правок: " + err.message);
    finishExecutionState();
  }
}

function handleCompleted(finalSpec, finalUsage) {
  setStepStatus("synthesizer", "done", "Завершено");
  finishExecutionState();
  if (finalSpec) showSpecification(finalSpec);
  if (finalUsage) updateCostDisplay(finalUsage);
  showCabinet();
  loadSessionsList();
}

function setStepStatus(stepName, state, statusText) {
  const stepEl = document.getElementById(`step-${stepName}`);
  if (!stepEl) return;

  const icon = stepEl.querySelector(".step-icon");
  const status = stepEl.querySelector(".step-status");
  if (statusText) status.textContent = statusText;

  if (state === "working") {
    stepEl.className = "flex items-center gap-3 p-3 rounded-xl border border-indigo-500/60 bg-indigo-950/40 shadow-lg shadow-indigo-500/10 transition-all duration-300";
    icon.className = "step-icon w-8 h-8 rounded-lg bg-indigo-600 text-white flex items-center justify-center font-bold text-xs pulse-indicator";
    status.className = "step-status text-[10px] text-indigo-300 font-medium truncate";
  } else if (state === "done") {
    stepEl.className = "flex items-center gap-3 p-3 rounded-xl border border-emerald-500/40 bg-emerald-950/20 transition-all duration-300";
    icon.className = "step-icon w-8 h-8 rounded-lg bg-emerald-600 text-white flex items-center justify-center font-bold text-xs";
    status.className = "step-status text-[10px] text-emerald-400 font-medium truncate";
  } else if (state === "paused") {
    stepEl.className = "flex items-center gap-3 p-3 rounded-xl border border-amber-500/60 bg-amber-950/40 transition-all duration-300";
    icon.className = "step-icon w-8 h-8 rounded-lg bg-amber-600 text-slate-950 flex items-center justify-center font-bold text-xs";
    status.className = "step-status text-[10px] text-amber-300 font-medium truncate";
  } else {
    stepEl.className = "flex items-center gap-3 p-3 rounded-xl border border-slate-800 bg-slate-950/40 transition-all duration-300";
    icon.className = "step-icon w-8 h-8 rounded-lg bg-slate-800 text-slate-400 flex items-center justify-center font-bold text-xs";
    status.className = "step-status text-[10px] text-slate-500 truncate";
  }
}

function resetUI() {
  resetSpecEditorUI();
  resetReviewButtons(false);
  cardRawMarkdown = {
    director: "",
    critic: "",
    realist: "",
    validator: "",
    synthesizer: ""
  };
  
  // 1. Баннеры
  const pBanner = document.getElementById("pivotAlertBanner");
  if (pBanner) {
    pBanner.classList.add("hidden");
    pBanner.classList.remove("flex");
  }
  const cBanner = document.getElementById("clarificationBanner");
  if (cBanner) {
    cBanner.classList.add("hidden");
  }
  const refineBox = document.getElementById("refineBox");
  if (refineBox) {
    refineBox.classList.add("hidden");
  }

  // 2. Спецификация
  const specSection = document.getElementById("specificationSection");
  if (specSection) {
    specSection.classList.add("hidden");
  }
  const specContent = document.getElementById("specificationContent");
  if (specContent) {
    specContent.innerHTML = "";
  }
  const specTextarea = document.getElementById("specificationTextarea");
  if (specTextarea) {
    specTextarea.value = "";
  }

  // 3. Кабинет
  const cabSection = document.getElementById("cabinetSection");
  if (cabSection) {
    cabSection.classList.add("hidden");
  }
  const cabMessages = document.getElementById("cabinetMessages");
  if (cabMessages) {
    cabMessages.innerHTML = "";
  }
  const cabInput = document.getElementById("cabinetInput");
  if (cabInput) {
    cabInput.value = "";
  }

  // 4. Источники Реалиста
  const srcBox = document.getElementById("sourcesBox-realist");
  if (srcBox) {
    srcBox.classList.add("hidden");
  }
  const srcList = document.getElementById("sourcesList-realist");
  renderValidatorCalculations([]);
  const clarOpts = document.getElementById("clarificationOptionsContainer");
  if (clarOpts) {
    clarOpts.innerHTML = "";
    clarOpts.classList.add("hidden");
  }
  if (srcList) {
    srcList.innerHTML = "";
  }

  // 5. Все карточки и шаги таймлайна
  const nodes = ["director", "critic", "realist", "validator", "synthesizer"];
  nodes.forEach(node => {
    setStepStatus(node, "pending", "Ожидание");
    const content = document.getElementById(`content-${node}`);
    const badge = document.getElementById(`badge-${node}`);
    if (content) content.innerHTML = '<p class="text-slate-500 italic">Ожидание запуска...</p>';
    if (badge) {
      badge.textContent = "В очереди";
      badge.className = "text-xs px-2.5 py-0.5 rounded-full bg-slate-800 text-slate-400 border border-slate-700";
    }
  });

  // 6. Счетчики расходов
  updateCostDisplay({ prompt_tokens: 0, candidates_tokens: 0, total_cost_usd: 0.0 });

  // 7. Секция прогонов (скрываем при сбросе)
  const runsSec = document.getElementById("runsTabsSection");
  if (runsSec) {
    runsSec.classList.add("hidden");
    runsSec.classList.remove("flex");
  }

  // 8. Кнопки управления выполнением
  finishExecutionState();
}

function escapeHtml(text) {
  const div = document.createElement("div");
  div.textContent = text || "";
  return div.innerHTML;
}

// =========================================================================
// 8. АРХИТЕКТОР ЗАДАЧ (МОДАЛЬНОЕ ОКНО С ШАБЛОНОМ ПРОМПТА)
// =========================================================================

async function openIntakePromptModal() {
  const modal = document.getElementById("intakePromptModal");
  const content = document.getElementById("intakePromptContent");
  if (!modal || !content) return;

  modal.classList.remove("hidden");
  modal.classList.add("flex");
  lucide.createIcons();

  if (!cachedIntakePrompt) {
    content.textContent = "Загрузка системного промпта...";
    try {
      const res = await fetch("/api/council/prompts/intake");
      if (!res.ok) throw new Error("Ошибка загрузки промпта с сервера");
      const data = await res.json();
      cachedIntakePrompt = data.prompt;
      content.textContent = cachedIntakePrompt;
    } catch (err) {
      content.textContent = "Не удалось загрузить промпт: " + err.message;
    }
  } else {
    content.textContent = cachedIntakePrompt;
  }
}

function closeIntakePromptModal() {
  const modal = document.getElementById("intakePromptModal");
  if (modal) {
    modal.classList.add("hidden");
    modal.classList.remove("flex");
  }
}

function copyIntakePrompt() {
  const contentEl = document.getElementById("intakePromptContent");
  const text = contentEl ? contentEl.textContent : "";
  if (!text) return;

  const copySuccess = () => {
    const btnText = document.getElementById("copyIntakePromptBtnText");
    if (btnText) {
      btnText.textContent = "Скопировано! ✓";
      setTimeout(() => {
        btnText.textContent = "Скопировать промпт";
      }, 2000);
    }
  };

  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(copySuccess).catch(() => {
      fallbackCopyText(text, copySuccess);
    });
  } else {
    fallbackCopyText(text, copySuccess);
  }
}

function fallbackCopyText(text, callback) {
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  try {
    document.execCommand("copy");
    if (callback) callback();
  } catch (e) {
    alert("Не удалось скопировать текст в буфер");
  }
  document.body.removeChild(ta);
}

// =========================================================================
// 9. АРХИТЕКТУРНАЯ ДНК (REFERENCE DNA & SPEC EXTRACTION)
// =========================================================================

async function takeSpecAsReference() {
  if (!currentThreadId) {
    alert("Сессия не выбрана");
    return;
  }

  const btn = document.getElementById("takeAsReferenceBtn");
  const origHtml = btn ? btn.innerHTML : "";
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = `<i data-lucide="loader-2" class="w-3.5 h-3.5 animate-spin"></i><span>Извлечение ДНК...</span>`;

  }

  try {
    const res = await fetch(`/api/council/session/${currentThreadId}/dna`, {
      method: "POST"
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || res.statusText);
    }

    const data = await res.json();
    attachedReferenceDna = data.dna;

    // Отображаем чип прикрепленной ДНК
    renderAttachedDnaChip(attachedReferenceDna);

    // Подготавливаем форму для ввода новой задачи с этой основой
    currentThreadId = null;
    try {
      localStorage.removeItem("active_council_session");
    } catch (_) {}
    updateSessionIndicator(null, false);

    const taskInput = document.getElementById("taskInput");
    if (taskInput) {
      taskInput.value = "";
      taskInput.placeholder = "Введите новую задачу, которая будет опираться на эту проверенную Архитектурную ДНК...";
      taskInput.scrollIntoView({ behavior: "smooth", block: "center" });
      taskInput.focus();
    }

    alert("🧬 Архитектурная ДНК успешно извлечена!\nОна прикреплена к форме ввода. Введите новую задачу и запустите Совет — Директор адаптирует проверенный фундамент под ваш новый проект.");
  } catch (err) {
    alert("Не удалось извлечь ДНК: " + err.message);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = origHtml;
  
    }
  }
}

function renderAttachedDnaChip(dnaText) {
  const chip = document.getElementById("attachedDnaChip");
  const preview = document.getElementById("attachedDnaPreview");
  if (!chip || !preview) return;

  if (dnaText && dnaText.trim()) {
    const lines = dnaText.trim().split("\n").filter(l => l.trim().length > 0);
    const snippet = lines.slice(0, 2).join(" • ");
    preview.textContent = snippet.length > 90 ? snippet.slice(0, 90) + "..." : snippet;
    chip.classList.remove("hidden");
    chip.classList.add("flex");
  } else {
    chip.classList.add("hidden");
    chip.classList.remove("flex");
  }
  lucide.createIcons();
}

function detachReferenceDna() {
  attachedReferenceDna = null;
  renderAttachedDnaChip(null);
  const taskInput = document.getElementById("taskInput");
  if (taskInput) {
    taskInput.placeholder = "Например: Платформа для аренды строительной техники с оплатой по смарт-контрактам и IoT-телематикой...";
  }
}

function viewAttachedDna() {
  if (!attachedReferenceDna) return;
  expandModal("dna", "🧬 Архитектурная ДНК проекта (Reference Base)");
  const modalBody = document.getElementById("expandModalBody");
  if (modalBody) {
    modalBody.innerHTML = marked.parse(cleanMarkdownMath(attachedReferenceDna));
  }
}

// =========================================================================
// 10. НАВИГАЦИЯ ПО ИСТОРИИ ПРОГОНОВ (RUN VERSIONING & TABS)
// =========================================================================

function renderRunTabs(runsHistory, currentRun, viewingRun) {
  const section = document.getElementById("runsTabsSection");
  const list = document.getElementById("runTabsList");
  const subtext = document.getElementById("runsTabsSubtext");
  if (!section || !list) return;

  currentRunsHistory = Array.isArray(runsHistory) ? runsHistory : [];
  currentActiveRun = currentRun || 1;
  currentViewingRun = viewingRun || currentActiveRun;

  if (currentRunsHistory.length <= 1) {
    section.classList.add("hidden");
    section.classList.remove("flex");
    return;
  }

  section.classList.remove("hidden");
  section.classList.add("flex");
  list.innerHTML = "";

  if (subtext) {
    subtext.textContent = `Всего прогонов: ${currentRunsHistory.length} • Сейчас открыт: Прогон #${currentViewingRun}`;
  }

  currentRunsHistory.forEach((run) => {
    const runNum = run.run_number;
    const isViewing = runNum === currentViewingRun;
    const isLatest = runNum === currentActiveRun;
    const runType = run.run_type || "initial";

    let typeLabel = "Начальный";
    let badgeBg = "bg-slate-800 text-slate-300";
    let iconName = "play-circle";

    if (runType === "pivot") {
      typeLabel = "Пивот";
      badgeBg = "bg-amber-500/20 text-amber-300 border border-amber-500/30";
      iconName = "refresh-cw";
    } else if (runType === "refine") {
      typeLabel = "Доработка";
      badgeBg = "bg-indigo-500/20 text-indigo-300 border border-indigo-500/30";
      iconName = "git-branch";
    }

    const btn = document.createElement("button");
    btn.type = "button";
    btn.onclick = () => loadSpecificRun(currentThreadId, runNum);

    const activeClasses = isViewing
      ? "bg-indigo-600 text-white shadow-md shadow-indigo-600/30 border-indigo-400 font-bold ring-2 ring-indigo-400/40"
      : "bg-slate-950 hover:bg-slate-800 text-slate-300 border-slate-700/80";

    btn.className = `flex items-center gap-2 px-3 py-1.5 rounded-xl text-xs border transition-all duration-150 ${activeClasses}`;
    btn.title = `Открыть артефакты Прогона #${runNum} (${typeLabel})`;

    btn.innerHTML = `
      <i data-lucide="${iconName}" class="w-3.5 h-3.5"></i>
      <span>Прогон ${runNum}</span>
      <span class="text-[10px] px-1.5 py-0.2 rounded ${badgeBg}">${typeLabel}</span>
      ${isLatest ? '<span class="text-[9px] px-1.5 py-0.2 rounded bg-emerald-500/30 text-emerald-300 font-mono font-bold">HEAD</span>' : ''}
    `;

    list.appendChild(btn);
  });

  lucide.createIcons();
}

async function loadSpecificRun(threadId, runNumber) {
  if (!threadId) return;
  try {
    const res = await fetch(`/api/council/session/${threadId}/run/${runNumber}`);
    if (!res.ok) throw new Error("Не удалось загрузить данные выбранного прогона");
    const data = await res.json();
    restoreFullSession(data);
  } catch (err) {
    alert("Ошибка загрузки прогона: " + err.message);
  }
}
