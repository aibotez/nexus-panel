(() => {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  const state = {
    session: null,
    csrf: "",
    metrics: null,
    history: [],
    users: null,
    usersLoaded: false,
    usersPromise: null,
    usersLoading: false,
    currentPage: "overview",
    stream: null,
    streamConnected: false,
    streamWasOffline: false,
    processData: [],
    processSearch: "",
    processSort: "cpu",
    processSortDir: "desc",
    processPaused: false,
    killTarget: null,
    deleteTarget: null,
    powerTarget: null,
    lastMetricsAt: 0,
    lastUsersLiveRender: 0,
    booted: false,
    cpuSignature: "",
    lastCreatedPassword: "",
    auditLoadedAt: 0,
    auditPromise: null,
    defaultBannerDismissed: sessionStorage.getItem("nexus_default_dismissed") === "1",
    authModalOpen: false,
  };

  const ACTION_LABELS = {
    "auth.login": "管理员登录",
    "auth.password": "修改登录密码",
    "user.create": "创建 Linux 用户",
    "user.delete": "删除 Linux 用户",
    "group.create": "创建用户组",
    "group.delete": "删除用户组",
    "process.signal": "终止进程",
    "power.shutdown": "关闭服务器",
    "power.reboot": "重启服务器",
    "power.cancel": "取消计划电源操作",
  };

  const SPARK_COLORS = {
    dark: { cpu: "#56e6ff", mem: "#ad83ff", gpu: "#46e7a4", temp: "#ffc35c" },
    light: { cpu: "#087f9c", mem: "#7650d8", gpu: "#0f9468", temp: "#b46f0e" },
  };

  const CHART_THEME = {
    dark: {
      networkGrid: "rgba(255,255,255,0.045)",
      networkIn: "#56e6ff",
      networkOut: "#ad83ff",
    },
    light: {
      networkGrid: "rgba(28,52,88,0.1)",
      networkIn: "#087f9c",
      networkOut: "#7650d8",
    },
  };

  const HEAT_STOPS = {
    dark: [
      [0, [35, 49, 68]],
      [5, [40, 98, 117]],
      [22, [47, 174, 165]],
      [42, [174, 193, 101]],
      [62, [228, 139, 70]],
      [82, [218, 70, 81]],
      [100, [255, 66, 99]],
    ],
    light: [
      [0, [226, 235, 244]],
      [5, [183, 221, 229]],
      [22, [120, 204, 197]],
      [42, [162, 194, 108]],
      [62, [225, 159, 69]],
      [82, [211, 82, 92]],
      [100, [238, 45, 78]],
    ],
  };

  function currentTheme() {
    return document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
  }

  function cpuNumber(value) {
    return Number(value) + 1;
  }

  function formatCpuList(ids) {
    return ids.map((id) => cpuNumber(id)).join(", ");
  }

  document.addEventListener("DOMContentLoaded", boot);

  async function boot() {
    bindUI();
    startClock();
    setTimeout(hideLoader, 4500);

    try {
      const session = await api("/api/auth/session");
      if (!session.authenticated) {
        window.location.replace("/login");
        return;
      }
      state.session = session;
      state.csrf = session.csrfToken;
      applySession();
      applyPageFromHash();
      connectStream();

      try {
        await refreshMetrics();
      } catch (error) {
        if (error.status !== 401) {
          showToast("遥测连接失败", error.message, "error");
        }
      }

      if (state.currentPage === "users") {
        ensureUsers();
        loadAudit();
      }
      state.booted = true;
      hideLoader();
    } catch (error) {
      hideLoader();
      if (error.status !== 401) {
        showToast("控制台初始化失败", error.message || "无法连接服务器", "error");
      }
    }

    window.setInterval(checkStreamHealth, 8000);
    window.setInterval(() => {
      if (state.currentPage === "users" && state.usersLoaded && !document.hidden) {
        ensureUsers(true).catch(() => {});
      }
    }, 20000);
  }

  function applySession() {
    const username = state.session.username || "admin";
    setText("#sidebarUser", username);
    const avatar = $(".sidebar-user .avatar");
    if (avatar) avatar.textContent = username.charAt(0).toUpperCase();
    setText("#appVersion", `v${state.session.version || "1.0"}`);
    if (state.session.isDefaultPassword && !state.defaultBannerDismissed) {
      $("#defaultPasswordBanner").hidden = false;
    }
  }

  /* -------------------------------------------------------------- transport */
  async function api(path, options = {}) {
    const method = options.method || "GET";
    const headers = { Accept: "application/json", ...(options.headers || {}) };
    const init = {
      method,
      headers,
      credentials: "same-origin",
      cache: "no-store",
    };
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
    if (method !== "GET" && method !== "HEAD" && options.csrf !== false) {
      headers["X-CSRF-Token"] = state.csrf;
    }
    let response;
    try {
      response = await fetch(path, init);
    } catch (error) {
      const wrapped = new Error("无法连接服务器，请检查网络");
      wrapped.network = true;
      throw wrapped;
    }
    let data = null;
    const type = response.headers.get("content-type") || "";
    if (type.includes("application/json")) {
      try {
        data = await response.json();
      } catch (error) {
        data = null;
      }
    }
    if (response.status === 401) {
      window.location.replace("/login");
      const error = new Error("登录已失效");
      error.status = 401;
      throw error;
    }
    if (!response.ok || (data && data.ok === false)) {
      const error = new Error((data && data.error) || `请求失败 (${response.status})`);
      error.status = response.status;
      error.data = data || {};
      throw error;
    }
    if (data === null) {
      throw new Error("服务器返回了无法解析的响应");
    }
    return data;
  }

  async function refreshMetrics() {
    const result = await api("/api/metrics");
    if (result && result.data) applyMetrics(result.data);
  }

  function connectStream() {
    if (state.stream) {
      state.stream.close();
      state.stream = null;
    }
    setConnection(false, "连接中");
    const stream = new EventSource("/api/stream");
    state.stream = stream;
    stream.onopen = () => {
      state.streamConnected = true;
      setConnection(true);
    };
    stream.addEventListener("metrics", (event) => {
      if (state.streamWasOffline) {
        state.streamWasOffline = false;
        showToast("实时连接已恢复", "遥测数据持续同步中", "success", 2600);
      }
      state.streamConnected = true;
      setConnection(true);
      try {
        applyMetrics(JSON.parse(event.data));
      } catch (error) {
        console.error("invalid telemetry frame", error);
      }
    });
    stream.addEventListener("auth-expired", () => {
      window.location.replace("/login");
    });
    stream.onerror = () => {
      state.streamConnected = false;
      state.streamWasOffline = true;
      setConnection(false, "重连中");
    };
  }

  function checkStreamHealth() {
    if (!state.lastMetricsAt) return;
    const age = Date.now() - state.lastMetricsAt;
    if (age > 10000 && state.streamConnected) {
      state.streamConnected = false;
      setConnection(false, "数据延迟");
    }
    if (age > 25000 && !document.hidden) {
      fetch("/api/auth/session", { credentials: "same-origin" })
        .then((response) => response.json())
        .then((data) => {
          if (!data.authenticated) window.location.replace("/login");
        })
        .catch(() => {});
    }
  }

  function setConnection(online, customLabel) {
    const pill = $("#connectionPill");
    const label = $("#connectionLabel");
    if (!pill || !label) return;
    pill.classList.toggle("is-offline", !online);
    label.textContent = customLabel || (online ? "实时连接" : "连接中断");
  }

  function applyMetrics(data) {
    if (!data || typeof data !== "object" || data.collecting) return;
    state.metrics = data;
    state.lastMetricsAt = Date.now();
    state.history = Array.isArray(data.history) ? data.history : [];
    state.streamConnected = true;
    setConnection(true);
    renderHost(data);
    renderKpis(data);
    renderCpu(data.cpu || {});
    renderThermals(data);
    renderGpus(data);
    renderDisks(data);
    renderNetwork(data);
    renderProcesses(data);
    if (state.currentPage === "users" && state.usersLoaded) {
      const now = Date.now();
      if (now - state.lastUsersLiveRender > 4000) {
        state.lastUsersLiveRender = now;
        renderUsers();
      }
    }
    setText("#lastSync", formatClock(data.timestamp));
    drawCharts();
  }

  /* ------------------------------------------------------------------- host */
  function renderHost(data) {
    const host = data.host || {};
    const cpu = data.cpu || {};
    const mem = data.memory || {};
    const gpus = Array.isArray(data.gpus) ? data.gpus : [];
    const net = data.network || {};
    const load = Array.isArray(data.load) ? data.load : [0, 0, 0];
    const hostname = host.hostname || "--";
    setText("#hostName", hostname);
    setText("#hostCpuModel", host.cpuModel || "自动检测中");
    setText("#hostOs", host.os || "--");
    setText("#hostKernel", host.kernel || "--");
    const logicalCpus = Number(host.logicalCpus) || 0;
    const onlineCpus = Number(host.onlineCpus) || logicalCpus;
    const physicalCores = Number(host.physicalCores) || 0;
    const offlineCpus = Array.isArray(host.offlineCpus) ? host.offlineCpus : [];
    const socketLabel = host.sockets
      ? `${host.sockets} SOCKET · ${physicalCores}C / ${logicalCpus}T`
      : "--";
    setText("#hostSockets", socketLabel);
    const socketElement = $("#hostSockets");
    if (socketElement) {
      socketElement.classList.toggle("is-warning", offlineCpus.length > 0);
      socketElement.title = offlineCpus.length
        ? `硬件逻辑核心 ${logicalCpus}，当前在线 ${onlineCpus}；离线 CPU：${formatCpuList(offlineCpus)}`
        : `物理核心 ${physicalCores}，逻辑核心 ${logicalCpus}`;
    }
    setText("#heroUptime", formatUptime(data.uptime));
    setText("#heroLoad", load.map((value) => Number(value).toFixed(2)).join(" / "));
    setText("#heroProcesses", formatNumber(data.processCount));
    setText("#heroGpus", `${gpus.length}`);
    setText("#heroGpuDetail", gpus.length ? gpuInventory(gpus) : "未检测到 GPU");
    setText("#heroNetwork", formatRate((net.rxBytesPerSecond || 0) + (net.txBytesPerSecond || 0)));
    setText("#heroTime", data.timestamp ? `${timeAgo(data.timestamp)}更新` : "等待遥测数据");
    setText("#sidebarHostname", hostname);
    setText("#sidebarKernel", host.kernel ? `内核 ${host.kernel}` : "内核 --");
    setText("#footerHost", hostname);
  }

  /* -------------------------------------------------------------------- KPI */
  function renderKpis(data) {
    const cpu = data.cpu || {};
    const mem = data.memory || {};
    const gpus = Array.isArray(data.gpus) ? data.gpus : [];
    const temps = data.temperatures || {};
    const load = Array.isArray(data.load) ? data.load : [0, 0, 0];
    const gpuUtils = gpus.map((gpu) => Number(gpu.utilization) || 0);
    const gpuAverage = gpuUtils.length ? gpuUtils.reduce((a, b) => a + b, 0) / gpuUtils.length : 0;
    const gpuMemUsed = gpus.reduce((sum, gpu) => sum + (gpu.memoryUsed || 0), 0);
    const gpuMemTotal = gpus.reduce((sum, gpu) => sum + (gpu.memoryTotal || 0), 0);
    const gpuTemps = gpus.map((gpu) => Number(gpu.temperature)).filter(Number.isFinite);
    const cpuMax = Number(temps.maxCpu) || 0;
    const gpuMax = gpuTemps.length ? Math.max(...gpuTemps) : 0;
    const hottest = Math.max(cpuMax, gpuMax);

    // CPU
    setText("#cpuValue", Math.round(Number(cpu.percent) || 0));
    setRing("#cpuRing", cpu.percent);
    setText("#cpuFreq", cpu.avgFreqMhz ? `${formatNumber(cpu.avgFreqMhz)} MHz` : "--");
    setText("#cpuLoad1", Number(load[0] || 0).toFixed(2));
    const logicalCpus = Number(cpu.logicalCpus) || Number(cpu.onlineCpus) || 0;
    const onlineCpus = Number(cpu.onlineCpus) || logicalCpus;
    const offlineCpus = Array.isArray(cpu.offlineCpus) ? cpu.offlineCpus : [];
    setText(
      "#cpuThreads",
      logicalCpus ? (onlineCpus === logicalCpus ? `${logicalCpus}` : `${onlineCpus} / ${logicalCpus}`) : "--"
    );
    const cpuThreadsElement = $("#cpuThreads");
    if (cpuThreadsElement) {
      cpuThreadsElement.classList.toggle("is-warning", offlineCpus.length > 0);
      cpuThreadsElement.title = offlineCpus.length
        ? `硬件逻辑核心 ${logicalCpus}，在线 ${onlineCpus}，离线 CPU ${formatCpuList(offlineCpus)}`
        : "";
    }
    setText("#cpuTag", `${(cpu.sockets || []).length} SOCKETS`);

    // Memory
    setText("#memValue", Math.round(Number(mem.percent) || 0));
    setRing("#memRing", mem.percent);
    setText("#memUsed", formatBytes(mem.used));
    setText("#memAvail", formatBytes(mem.available));
    setText("#memCached", formatBytes(mem.cached));
    setText("#memTag", `${formatBytes(mem.total)} RAM`);
    const memHw = mem.hardware || {};
    const memParts = [];
    if (memHw.type) {
      memParts.push(memHw.speedMt ? `${memHw.type}-${formatNumber(memHw.speedMt)}` : memHw.type);
    }
    if (memHw.channelCount) memParts.push(`${memHw.channelCount} 通道`);
    if (memHw.moduleCount) memParts.push(`${memHw.moduleCount} 条`);
    setText("#memHardware", memParts.join(" · ") || "硬件信息不可用");
    setText(
      "#memBandwidth",
      memHw.theoreticalBandwidth ? `理论峰值 ${formatBandwidth(memHw.theoreticalBandwidth)}` : "理论带宽 --"
    );
    const memMeta = $("#memMeta");
    if (memMeta) {
      memMeta.title =
        "当前平台未开放 DRAM 实时计数器，因此不显示实时系统内存带宽；百分比为容量占用率，带宽为按内存频率与通道数计算的理论峰值。";
    }

    // GPU
    const gpuBandwidth = gpus.reduce(
      (sum, gpu) => sum + (Number(gpu.memoryBandwidthEstimated) || 0),
      0
    );
    setText("#gpuValue", Math.round(gpuAverage));
    setRing("#gpuRing", gpuAverage);
    setText("#gpuMemory", gpuMemTotal ? `${formatBytes(gpuMemUsed)}` : "--");
    setText("#gpuTemp", gpuMax ? `${Math.round(gpuMax)}°C` : "--");
    setText("#gpuBandwidth", gpus.length ? `≈ ${formatBandwidth(gpuBandwidth)}` : "--");
    setText("#gpuTag", gpus.length ? `${gpus.length} ONLINE` : "OFFLINE");

    // Thermals
    setText("#tempValue", hottest ? Math.round(hottest) : "--");
    setRing("#tempRing", hottest);
    setText("#tempCpu", cpuMax ? `${cpuMax.toFixed(1)}°C` : "--");
    setText("#tempGpu", gpuMax ? `${gpuMax.toFixed(1)}°C` : "--");
    setText("#tempMargin", hottest ? `${Math.max(0, 95 - hottest).toFixed(0)}°C` : "--");
    const tempTag = $("#tempTag");
    if (tempTag) {
      tempTag.textContent = hottest >= 90 ? "CRITICAL" : hottest >= 80 ? "WARM" : "NOMINAL";
      tempTag.style.color = hottest >= 90 ? "var(--red)" : hottest >= 80 ? "var(--amber)" : "";
    }
  }

  function setRing(selector, value) {
    const element = $(selector);
    if (!element) return;
    const clamped = Math.max(0, Math.min(100, Number(value) || 0));
    element.style.setProperty("--value", clamped.toFixed(1));
  }

  /* --------------------------------------------------------------- CPU grid */
  function formatCpuRanges(ids) {
    const sorted = [...new Set(ids.map((id) => Number(id)).filter(Number.isFinite))].sort(
      (a, b) => a - b
    );
    if (!sorted.length) return "";
    const ranges = [];
    let start = sorted[0];
    let previous = sorted[0];
    for (const value of sorted.slice(1)) {
      if (value === previous + 1) {
        previous = value;
        continue;
      }
      ranges.push([start, previous]);
      start = value;
      previous = value;
    }
    ranges.push([start, previous]);
    return ranges
      .map(([from, to]) => (from === to ? `${cpuNumber(from)}` : `${cpuNumber(from)}-${cpuNumber(to)}`))
      .join(" · ");
  }

  function renderCpu(cpu) {
    const cores = Array.isArray(cpu.cores) ? cpu.cores : [];
    const sockets = Array.isArray(cpu.sockets) ? cpu.sockets : [];
    const socketById = new Map(sockets.map((socket) => [socket.id, socket]));
    const offlineCpus = Array.isArray(cpu.offlineCpus)
      ? cpu.offlineCpus.map((id) => Number(id)).filter(Number.isFinite)
      : [];
    const socketIds = [...new Set(cores.map((core) => core.socket))].sort((a, b) => a - b);
    const signature = `${socketIds
      .map((id) => {
        const socket = socketById.get(id) || {};
        return `${id}:${cores.filter((core) => core.socket === id).length}:${socket.cores || 0}`;
      })
      .join("|")}|offline:${offlineCpus.join(",")}`;

    const pills = $("#cpuSocketPills");
    if (pills) {
      pills.innerHTML = sockets
        .map(
          (socket) =>
            `<span class="socket-pill"><i></i>SOCKET ${escapeHtml(cpuNumber(socket.id))} <b>${Number(socket.usage || 0).toFixed(0)}%</b></span>`
        )
        .join("");
    }

    if (signature !== state.cpuSignature) {
      state.cpuSignature = signature;
      const container = $("#cpuSockets");
      if (container) {
        container.innerHTML = socketIds
          .map((socketId) => {
            const socketCores = cores.filter((core) => core.socket === socketId);
            const socket = socketById.get(socketId) || {};
            const physicalCores =
              Number(socket.cores) || new Set(socketCores.map((core) => core.core)).size;
            const threads = Number(socket.threads) || socketCores.length;
            const ranges = formatCpuRanges(socketCores.map((core) => core.id));
            return `
              <div class="cpu-socket" data-socket="${socketId}">
                <div class="socket-head">
                  <div class="socket-head-left">
                    <strong>SOCKET ${cpuNumber(socketId)}</strong>
                    <span>${threads} ONLINE · ${physicalCores} CORES</span>
                    <span class="socket-range">CPU ${ranges}</span>
                  </div>
                  <div class="socket-load" data-socket-load="${socketId}">0<small>%</small></div>
                </div>
                <div class="core-grid">
                  ${socketCores
                    .map(
                      (core) =>
                        `<div class="core-cell" data-core-id="${core.id}" title="CPU ${cpuNumber(core.id)} · 0%">${cpuNumber(core.id)}</div>`
                    )
                    .join("")}
                </div>
              </div>`;
          })
          .join("");
      }
    }

    cores.forEach((core) => {
      const cell = document.querySelector(`.core-cell[data-core-id="${core.id}"]`);
      if (!cell) return;
      const usage = Math.max(0, Math.min(100, Number(core.usage) || 0));
      cell.style.backgroundColor = heatColor(usage);
      cell.style.color = coreTextColor(usage);
      cell.title = `CPU ${cpuNumber(core.id)} · Socket ${cpuNumber(core.socket)} · Core ${cpuNumber(core.core)} · ${usage.toFixed(1)}% · ${formatNumber(core.freqMhz)} MHz`;
      cell.setAttribute(
        "aria-label",
        `CPU ${cpuNumber(core.id)}，使用率 ${usage.toFixed(1)}%`
      );
    });

    sockets.forEach((socket) => {
      const load = document.querySelector(`[data-socket-load="${socket.id}"]`);
      if (load) load.innerHTML = `${Number(socket.usage || 0).toFixed(0)}<small>%</small>`;
    });

    const offlineWrap = $("#cpuOffline");
    const offlineGrid = $("#cpuOfflineGrid");
    if (offlineWrap && offlineGrid) {
      offlineWrap.hidden = offlineCpus.length === 0;
      offlineGrid.innerHTML = offlineCpus
        .map(
          (cpuId) =>
            `<div class="core-cell core-cell-offline" title="CPU ${cpuNumber(cpuId)} · 离线，内核未激活，不可调度" aria-label="CPU ${cpuNumber(cpuId)} 离线">${cpuNumber(cpuId)}</div>`
        )
        .join("");
      setText(
        "#cpuOfflineMeta",
        `${offlineCpus.length} 个逻辑核心${offlineCpus.length ? ` · CPU ${formatCpuList(offlineCpus)}` : ""}`
      );
    }

    const logicalCpus = Number(cpu.logicalCpus) || Number(cpu.onlineCpus) || cores.length;
    const onlineCpus = Number(cpu.onlineCpus) || cores.length;
    setText(
      "#cpuLegendMeta",
      `${onlineCpus} / ${logicalCpus} ONLINE${offlineCpus.length ? ` · ${offlineCpus.length} OFFLINE` : ""} · AVG ${formatNumber(cpu.avgFreqMhz)} MHz`
    );
  }

  function coreTextColor(usage) {
    if (currentTheme() === "light") {
      return usage > 28 ? "rgba(10, 27, 44, 0.76)" : "rgba(38, 63, 88, 0.72)";
    }
    return usage > 28 ? "rgba(3, 9, 15, 0.72)" : "rgba(210, 225, 242, 0.52)";
  }

  function heatColor(value) {
    const stops = HEAT_STOPS[currentTheme()];
    const clamped = Math.max(0, Math.min(100, Number(value) || 0));
    for (let i = 1; i < stops.length; i += 1) {
      if (clamped <= stops[i][0]) {
        const [low, lowColor] = stops[i - 1];
        const [high, highColor] = stops[i];
        const ratio = (clamped - low) / Math.max(1, high - low);
        const rgb = lowColor.map((channel, index) =>
          Math.round(channel + (highColor[index] - channel) * ratio)
        );
        return `rgb(${rgb.join(" ")})`;
      }
    }
    return `rgb(${stops[stops.length - 1][1].join(" ")})`;
  }

  /* --------------------------------------------------------------- thermal */
  function renderThermals(data) {
    const cpuTemps = data.temperatures && Array.isArray(data.temperatures.cpu)
      ? data.temperatures.cpu
      : [];
    const gpus = Array.isArray(data.gpus) ? data.gpus : [];
    const entries = [];

    cpuTemps.forEach((chip, index) => {
      entries.push({
        name: chip.name || `CPU ${cpuNumber(index)}`,
        detail: `Tctl · ${chip.max != null ? `峰值 ${Number(chip.max).toFixed(1)}°C` : "封装温度"}`,
        value: Number(chip.package) || 0,
        kind: "cpu",
      });
    });
    gpus.forEach((gpu) => {
      entries.push({
        name: `GPU ${gpu.index} · ${shortGpuName(gpu.name)}`,
        detail: gpu.fan != null ? `风扇 ${Math.round(gpu.fan)}% · ${formatNumber(gpu.power)} W` : "核心温度",
        value: Number(gpu.temperature) || 0,
        kind: "gpu",
      });
    });
    const diskTemps = data.temperatures && Array.isArray(data.temperatures.disk)
      ? data.temperatures.disk
      : [];
    diskTemps.forEach((disk) => {
      const source = disk.source === "smartctl" ? "SMART" : "hwmon";
      const serial = disk.serial ? ` · ${disk.serial}` : "";
      entries.push({
        name: disk.name || (disk.model ? `硬盘 ${disk.model}` : "硬盘"),
        detail: `${source}${serial}`,
        value: Number(disk.temperature) || 0,
        kind: "disk",
      });
    });

    const maxTemp = entries.reduce((max, entry) => Math.max(max, entry.value), 0);
    const status = $("#thermalStatus");
    if (status) {
      status.textContent = maxTemp >= 90 ? "高温告警" : maxTemp >= 80 ? "偏热" : "正常";
      status.classList.toggle("status-chip-warning", maxTemp >= 80 && maxTemp < 90);
      status.classList.toggle("status-chip-danger", maxTemp >= 90);
      status.classList.toggle("status-chip-green", maxTemp < 80);
    }
    setText("#thermalMax", maxTemp ? maxTemp.toFixed(0) : "--");
    const thermalBar = $("#thermalBar");
    if (thermalBar) thermalBar.style.width = `${Math.min(100, maxTemp)}%`;

    const list = $("#thermalList");
    if (!list) return;
    if (!entries.length) {
      list.innerHTML = `<div class="empty-state"><svg class="icon"><use href="#i-thermometer"/></svg>未读取到温度传感器</div>`;
      return;
    }
    list.innerHTML = entries
      .map((entry) => {
        const tone = entry.value >= 90 ? "is-hot" : entry.value >= 80 ? "is-warm" : "is-cool";
        const icon = entry.kind === "disk" ? "i-disk" : entry.kind === "gpu" ? "i-gpu" : "i-thermometer";
        return `
          <div class="temp-row ${tone} temp-row-${entry.kind}">
            <div class="temp-row-head">
              <svg class="icon"><use href="#${icon}"/></svg>
              <strong>${escapeHtml(entry.name)}</strong>
            </div>
            <div class="temp-row-value">${entry.value ? entry.value.toFixed(1) : "--"}°C</div>
            <div class="temp-row-detail">
              <span>${escapeHtml(entry.detail)}</span>
              <div class="temp-mini-bar"><i style="width:${Math.min(100, entry.value)}%"></i></div>
            </div>
          </div>`;
      })
      .join("");
  }

  /* ------------------------------------------------------------------- GPU */
  function renderGpus(data) {
    const gpus = Array.isArray(data.gpus) ? data.gpus : [];
    const grid = $("#gpuGrid");
    const status = $("#gpuStatusChip");
    if (!grid) return;

    if (status) {
      if (gpus.length) {
        status.className = "status-chip status-chip-green";
        status.innerHTML = `<span class="status-dot"></span>${gpus.length} ONLINE`;
      } else {
        status.className = "status-chip status-chip-warning";
        status.textContent = "未检测到 GPU";
      }
    }

    if (!gpus.length) {
      grid.innerHTML = `
        <div class="gpu-empty">
          <svg class="icon"><use href="#i-gpu"/></svg>
          <strong>未检测到可用的 NVIDIA GPU</strong>
          <span>${escapeHtml(data.gpuError || "请检查 nvidia-smi 与驱动状态")}</span>
        </div>`;
      return;
    }

    grid.innerHTML = gpus
      .map((gpu) => {
        const utilization = Math.max(0, Math.min(100, Number(gpu.utilization) || 0));
        const memoryUtilization =
          gpu.memoryUtilization != null && Number.isFinite(Number(gpu.memoryUtilization))
            ? Math.max(0, Math.min(100, Number(gpu.memoryUtilization)))
            : null;
        const memoryClock = gpu.memoryClock != null ? formatNumber(gpu.memoryClock) : "--";
        const memoryClockMax =
          gpu.memoryClockMax != null ? formatNumber(gpu.memoryClockMax) : "";
        const memoryBandwidth = Number(gpu.memoryBandwidth) || 0;
        const memoryBandwidthEstimated = Number(gpu.memoryBandwidthEstimated);
        const hasMemoryEstimate =
          gpu.memoryBandwidthEstimated != null && Number.isFinite(memoryBandwidthEstimated);
        const bandwidthTitle = [
          "实时带宽为估算值：理论峰值 × 显存控制器活动率。",
          memoryBandwidth ? `理论峰值 ${formatBandwidth(memoryBandwidth)}` : "",
          gpu.memoryBusWidth ? `${gpu.memoryBusWidth}-bit 位宽` : "",
          memoryUtilization != null ? `控制器活动 ${memoryUtilization.toFixed(0)}%` : "",
        ]
          .filter(Boolean)
          .join(" · ");
        const processes = Array.isArray(gpu.processes) ? gpu.processes : [];
        const procMarkup = processes.length
          ? processes
              .slice(0, 5)
              .map(
                (proc) => `
                  <span class="gpu-process" title="${escapeHtml(proc.user + " · PID " + proc.pid + " · " + proc.command)}">
                    <b>${escapeHtml(proc.name || "process")}</b>
                    <span>${formatBytes(proc.memory)}</span>
                  </span>`
              )
              .join("")
          : `<div class="gpu-idle"><span class="user-status-dot"></span>当前无计算任务</div>`;
        return `
          <article class="gpu-card">
            <div class="gpu-head">
              <div class="gpu-index">GPU ${Number(gpu.index)}</div>
              <div class="gpu-name">
                <h3 title="${escapeHtml(gpu.name)}">${escapeHtml(shortGpuName(gpu.name))}</h3>
                <span>${escapeHtml(String(gpu.uuid || "").slice(0, 13))}</span>
              </div>
              <span class="gpu-badge">${processes.length ? "RUNNING" : "READY"}</span>
            </div>
            <div class="gpu-body">
              <div class="gpu-ring-wrap">
                <div class="gpu-ring" style="--value:${utilization.toFixed(1)}"></div>
                <div class="gpu-ring-label">
                  <strong>${Math.round(utilization)}</strong>
                  <span>UTIL %</span>
                </div>
              </div>
              <div class="gpu-detail">
                <div>
                  <div class="memory-line-head">
                    <span>显存占用</span>
                    <b>${formatBytes(gpu.memoryUsed)} / ${formatBytes(gpu.memoryTotal)}</b>
                  </div>
                  <div class="gpu-memory-bar"><i style="width:${Math.min(100, Number(gpu.memoryPercent) || 0)}%"></i></div>
                </div>
                <div class="gpu-stats">
                  <div class="gpu-stat"><span>温度</span><strong>${gpu.temperature != null ? `${Number(gpu.temperature).toFixed(0)} °C` : "--"}</strong></div>
                  <div class="gpu-stat"><span>功率</span><strong>${gpu.power != null ? `${Number(gpu.power).toFixed(1)} W` : "--"}</strong></div>
                  <div class="gpu-stat"><span>SM 频率</span><strong>${gpu.clock != null ? `${formatNumber(gpu.clock)} MHz` : "--"}</strong></div>
                  <div class="gpu-stat"><span>风扇</span><strong>${gpu.fan != null ? `${Math.round(gpu.fan)} %` : "--"}</strong></div>
                </div>
              </div>
            </div>
            <div class="gpu-bandwidth" title="${escapeHtml(bandwidthTitle)}">
              <div class="gpu-bandwidth-head">
                <span>显存带宽 <em>实时估算</em></span>
                <strong>${hasMemoryEstimate ? `≈ ${formatBandwidth(memoryBandwidthEstimated)}` : "--"}</strong>
              </div>
              <div class="gpu-bandwidth-track"><i style="width:${memoryUtilization != null ? memoryUtilization.toFixed(1) : 0}%"></i></div>
              <div class="gpu-bandwidth-meta">
                <span>频率 <b>${memoryClock}${memoryClockMax ? ` / ${memoryClockMax}` : ""} MHz</b></span>
                <span>占用 <b>${memoryUtilization != null ? `${memoryUtilization.toFixed(0)}%` : "--"}</b></span>
                <span>峰值 <b>${memoryBandwidth ? formatBandwidth(memoryBandwidth) : "--"}</b></span>
              </div>
            </div>
            <div class="gpu-processes">${procMarkup}</div>
          </article>`;
      })
      .join("");
  }

  function shortGpuName(name) {
    return String(name || "NVIDIA GPU")
      .replace(/^NVIDIA\s+/i, "")
      .replace(/^GeForce\s+/i, "");
  }

  function gpuInventory(gpus) {
    const counts = new Map();
    gpus.forEach((gpu) => {
      const name = shortGpuName(gpu.name);
      counts.set(name, (counts.get(name) || 0) + 1);
    });
    return [...counts.entries()].map(([name, count]) => `${count} × ${name}`).join(" + ");
  }

  /* ------------------------------------------------------------------ disks */
  function renderDisks(data) {
    const disks = Array.isArray(data.disks) ? data.disks : [];
    const total = disks.reduce((sum, disk) => sum + (disk.total || 0), 0);
    const used = disks.reduce((sum, disk) => sum + (disk.used || 0), 0);
    const free = disks.reduce((sum, disk) => sum + (disk.free || 0), 0);
    setText("#diskTotal", formatBytes(total));
    setText("#diskUsedTotal", formatBytes(used));
    setText("#diskFreeTotal", formatBytes(free));
    const chip = $("#diskStatusChip");
    if (chip) {
      const high = disks.some((disk) => Number(disk.percent) >= 88);
      chip.textContent = `${disks.length} POOLS`;
      chip.classList.toggle("status-chip-warning", high);
      chip.classList.toggle("status-chip-green", !high);
    }
    const list = $("#diskList");
    if (!list) return;
    if (!disks.length) {
      list.innerHTML = `<div class="empty-state"><svg class="icon"><use href="#i-disk"/></svg>未发现本地文件系统</div>`;
      return;
    }
    list.innerHTML = disks
      .map((disk) => {
        const percent = Math.max(0, Math.min(100, Number(disk.percent) || 0));
        const level = percent >= 90 ? "is-danger" : percent >= 80 ? "is-warning" : "";
        return `
          <div class="disk-item">
            <div class="disk-icon"><svg class="icon"><use href="#i-disk"/></svg></div>
            <div class="disk-info">
              <div class="disk-info-head">
                <strong>${escapeHtml(disk.mount)}</strong>
                <span>${escapeHtml(disk.fstype)} · ${formatBytes(disk.used)} / ${formatBytes(disk.total)}</span>
              </div>
              <div class="disk-bar"><i class="${level}" style="width:${percent}%"></i></div>
            </div>
            <div class="disk-percent">${percent.toFixed(0)}%<small>${escapeHtml(shortDevice(disk.device))}</small></div>
          </div>`;
      })
      .join("");
  }

  function shortDevice(device) {
    const value = String(device || "");
    return value.split("/").filter(Boolean).pop() || value;
  }

  /* ---------------------------------------------------------------- network */
  function renderNetwork(data) {
    const net = data.network || {};
    setText("#netRxRate", formatRate(net.rxBytesPerSecond || 0));
    setText("#netTxRate", formatRate(net.txBytesPerSecond || 0));
    setText("#netInterfaces", formatNumber(net.interfaces || 0));
    setText("#netTotalRx", formatBytes(net.rxBytes || 0));
    setText("#netTotalTx", formatBytes(net.txBytes || 0));
    setText("#networkStatus", net.interfaces ? `${net.interfaces} LINKS` : "NO LINK");
  }

  /* --------------------------------------------------------------- process */
  function renderProcesses(data) {
    state.processData = Array.isArray(data.processes) ? data.processes : [];
    setText("#processCountBadge", formatNumber(data.processCount || state.processData.length));
    if (state.processPaused) {
      setText("#processStatus", "PAUSED");
      return;
    }
    renderProcessRows();
  }

  function renderProcessRows() {
    const body = $("#processTableBody");
    if (!body) return;
    const query = state.processSearch.trim().toLowerCase();
    let rows = state.processData.slice();
    if (query) {
      rows = rows.filter(
        (proc) =>
          String(proc.pid).includes(query) ||
          String(proc.user || "").toLowerCase().includes(query) ||
          String(proc.name || "").toLowerCase().includes(query) ||
          String(proc.command || "").toLowerCase().includes(query)
      );
    }
    const dir = state.processSortDir === "asc" ? 1 : -1;
    rows.sort((a, b) => {
      if (state.processSort === "pid") return (a.pid - b.pid) * dir;
      if (state.processSort === "memory") return ((a.rssBytes || 0) - (b.rssBytes || 0)) * dir;
      return ((Number(a.cpu) || 0) - (Number(b.cpu) || 0)) * dir;
    });

    if (!rows.length) {
      body.innerHTML = query
        ? `<tr class="empty-row"><td colspan="7"><div class="empty-state"><svg class="icon"><use href="#i-search"/></svg>没有匹配“${escapeHtml(query)}”的进程</div></td></tr>`
        : `<tr class="empty-row"><td colspan="7"><div class="empty-state"><svg class="icon"><use href="#i-activity"/></svg>暂无进程数据</div></td></tr>`;
      return;
    }

    body.innerHTML = rows
      .slice(0, 100)
      .map((proc) => {
        const cpu = Number(proc.cpu) || 0;
        const memory = Number(proc.memory) || 0;
        const gpuMemory = Number(proc.gpuMemory) || 0;
        const gpuIndexes = Array.isArray(proc.gpuIndexes) ? proc.gpuIndexes : [];
        const initial = String(proc.name || "?").replace(/^[^a-zA-Z0-9]+/, "").charAt(0).toUpperCase() || "•";
        const protectedPid = Number(proc.pid) <= 1;
        return `
          <tr>
            <td>
              <div class="proc-main">
                <div class="proc-glyph">${escapeHtml(initial)}</div>
                <div class="proc-text">
                  <span class="proc-name" title="${escapeHtml(proc.name)}">${escapeHtml(proc.name)}</span>
                  <span class="proc-command" title="${escapeHtml(proc.command)}">${escapeHtml(proc.command)}</span>
                </div>
              </div>
            </td>
            <td><span class="user-pill">${escapeHtml(proc.user)}</span></td>
            <td><span class="pid-value">${Number(proc.pid)}</span></td>
            <td>
              <div class="usage-cell">
                <div class="usage-cell-line"><strong>${cpu.toFixed(1)}</strong><small>%</small></div>
                <div class="mini-meter"><i style="width:${Math.min(100, cpu)}%"></i></div>
              </div>
            </td>
            <td>
              <div class="usage-cell">
                <div class="usage-cell-line"><strong>${formatBytes(proc.rssBytes)}</strong><small>${memory.toFixed(1)}%</small></div>
                <div class="mini-meter memory"><i style="width:${Math.min(100, memory * 4)}%"></i></div>
              </div>
            </td>
            <td>
              ${
                gpuMemory
                  ? `<span class="gpu-mem-cell">${gpuIndexes.map((index) => `<span class="gpu-chip">G${escapeHtml(index)}</span>`).join("")}${formatBytes(gpuMemory)}</span>`
                  : `<span class="gpu-mem-empty">—</span>`
              }
            </td>
            <td class="align-right">
              <button class="kill-btn" data-pid="${Number(proc.pid)}" type="button" ${protectedPid ? "disabled" : ""} title="${protectedPid ? "受保护进程" : "终止此进程"}">
                <svg class="icon"><use href="#i-power"/></svg>终止
              </button>
            </td>
          </tr>`;
      })
      .join("");
  }

  function setProcessSort(sortKey) {
    if (state.processSort === sortKey) {
      state.processSortDir = state.processSortDir === "asc" ? "desc" : "asc";
    } else {
      state.processSort = sortKey;
      state.processSortDir = sortKey === "pid" ? "asc" : "desc";
    }
    $$(".sort-button").forEach((button) => {
      const active = button.dataset.sort === state.processSort;
      button.classList.toggle("is-active", active);
      let arrow = button.querySelector(".sort-arrow");
      if (active) {
        if (!arrow) {
          arrow = document.createElement("span");
          arrow.className = "sort-arrow";
          button.appendChild(arrow);
        }
        arrow.textContent = state.processSortDir === "asc" ? "↑" : "↓";
      } else if (arrow) {
        arrow.remove();
      }
    });
    renderProcessRows();
  }

  function toggleProcessPause() {
    state.processPaused = !state.processPaused;
    const button = $("#processPauseBtn");
    const status = $("#processStatus");
    if (button) {
      button.innerHTML = state.processPaused
        ? `<svg class="icon"><use href="#i-play"/></svg><span>继续</span>`
        : `<svg class="icon"><use href="#i-pause"/></svg><span>暂停</span>`;
    }
    if (status) {
      status.textContent = state.processPaused ? "PAUSED" : "LIVE";
      status.classList.toggle("status-chip-warning", state.processPaused);
    }
    if (!state.processPaused) renderProcessRows();
  }

  /* ------------------------------------------------------------ kill modal */
  function openKillModal(proc) {
    if (!proc) return;
    state.killTarget = proc;
    const target = $("#killTarget");
    if (target) {
      target.innerHTML = `
        <div class="kill-target-glyph">${escapeHtml(String(proc.name || "?").charAt(0).toUpperCase())}</div>
        <div class="kill-target-copy">
          <strong>${escapeHtml(proc.name)} <span class="pid-value">PID ${Number(proc.pid)}</span></strong>
          <span>${escapeHtml(proc.user)} · ${escapeHtml(proc.command)}</span>
        </div>`;
    }
    const form = $("#killForm");
    if (form) {
      const term = form.querySelector('input[value="TERM"]');
      if (term) term.checked = true;
    }
    openModal("killModal");
  }

  async function submitKill(event) {
    event.preventDefault();
    if (!state.killTarget) return;
    const signalInput = $('input[name="killSignal"]:checked');
    const button = $("#confirmKillBtn");
    const original = button.innerHTML;
    button.disabled = true;
    button.classList.add("is-loading");
    button.innerHTML = `<span class="spinner"></span>正在发送...`;
    try {
      const result = await api("/api/processes/kill", {
        method: "POST",
        body: { pid: state.killTarget.pid, signal: signalInput ? signalInput.value : "TERM" },
      });
      closeModal("killModal");
      showToast("进程操作已执行", result.message, "success");
      window.setTimeout(() => refreshMetrics().catch(() => {}), 700);
      loadAudit(true);
    } catch (error) {
      showToast("终止失败", error.message, "error");
    } finally {
      button.disabled = false;
      button.classList.remove("is-loading");
      button.innerHTML = original;
    }
  }

  /* ------------------------------------------------------------------ users */
  async function ensureUsers(force = false) {
    if (state.usersPromise) return state.usersPromise;
    if (state.usersLoaded && !force) {
      renderUsers();
      renderGroups();
      renderSessions();
      updateUserStats();
      return state.users;
    }
    state.usersLoading = true;
    state.usersPromise = api("/api/users")
      .then((result) => {
        state.users = result.data;
        state.usersLoaded = true;
        state.lastUsersLiveRender = Date.now();
        renderUsers();
        renderGroups();
        renderSessions();
        updateUserStats();
        populateGroupSelect();
        return state.users;
      })
      .catch((error) => {
        if (error.status !== 401) {
          showToast("用户数据加载失败", error.message, "error");
        }
        throw error;
      })
      .finally(() => {
        state.usersLoading = false;
        state.usersPromise = null;
      });
    return state.usersPromise;
  }

  function updateUserStats() {
    const data = state.users;
    if (!data) return;
    setText("#userCount", formatNumber(data.regularUserCount));
    setText("#groupCount", formatNumber((data.groups || []).length));
    setText("#onlineCount", formatNumber(data.onlineCount));
    const totalDisk = (data.diskTotals && (data.diskTotals.homeBytes + data.diskTotals.scratchBytes)) || 0;
    setText("#userDiskTotal", formatBytes(totalDisk));
    setText("#onlineHint", `${(data.sessions || []).length} 个活跃会话`);
    setText(
      "#usageUpdated",
      data.usageCalculatedAt ? `${timeAgo(data.usageCalculatedAt)}计算` : "后台计算中"
    );
    const updated = $("#usageUpdated");
    if (updated) updated.title = data.usageCalculatedAt ? formatDateTime(data.usageCalculatedAt) : "首次磁盘扫描可能需要数分钟";
  }

  function renderUsers() {
    const body = $("#usersTableBody");
    if (!body || !state.users) return;
    const query = ($("#userSearch").value || "").trim().toLowerCase();
    const showSystem = $("#showSystemUsers").checked;
    const users = (state.users.users || []).filter((user) => showSystem || !user.isSystem);
    const filtered = users.filter((user) => {
      if (!query) return true;
      return (
        user.username.toLowerCase().includes(query) ||
        String(user.fullName || "").toLowerCase().includes(query) ||
        user.groups.some((group) => group.toLowerCase().includes(query)) ||
        String(user.uid).includes(query)
      );
    });

    setText("#userTableHint", `${filtered.length} / ${users.length} 个账户`);
    if (!filtered.length) {
      body.innerHTML = `<tr class="empty-row"><td colspan="6"><div class="empty-state"><svg class="icon"><use href="#i-users"/></svg>没有匹配的用户</div></td></tr>`;
      return;
    }
    body.innerHTML = filtered
      .map((user) => {
        const stats =
          (state.metrics && state.metrics.userStats && state.metrics.userStats[String(user.uid)]) || {};
        const cpu = Number(stats.cpu ?? user.cpu) || 0;
        const memoryBytes = Number(stats.memoryBytes ?? user.memoryBytes) || 0;
        const processes = Number(stats.processes ?? user.processes) || 0;
        const groupChips = user.groups
          .slice(0, 2)
          .map(
            (group, index) =>
              `<span class="group-chip ${index === 0 ? "is-primary" : ""}" title="${escapeHtml(group)}">${escapeHtml(group)}</span>`
          )
          .join("");
        const extraGroups =
          user.groups.length > 2 ? `<span class="group-more">+${user.groups.length - 2}</span>` : "";
        const diskTotal =
          user.homeBytes == null ? null : Number(user.homeBytes) + Number(user.scratchBytes || 0);
        const online = Boolean(user.online);
        const session = online && user.sessions.length ? user.sessions[0] : null;
        const avatarColors = avatarStyle(user.username);
        const protectedUser = Boolean(user.protected);
        const deleteDisabled = protectedUser || online;
        const deleteTitle = protectedUser
          ? "系统或保留账户不可删除"
          : online
            ? "用户仍有在线会话，需先退出登录"
            : "删除该用户及其 Home/Scratch 目录";
        return `
          <tr data-uid="${user.uid}">
            <td>
              <div class="user-cell">
                <div class="avatar avatar-md" style="${avatarColors}">${escapeHtml(user.username.charAt(0))}</div>
                <div class="user-cell-copy">
                  <strong>${escapeHtml(user.fullName || user.username)}${user.isSystem ? ' <span class="system-account-tag">SYS</span>' : ""} <span class="user-status-dot ${online ? "is-online" : ""}"></span></strong>
                  <span>${escapeHtml(user.username)} · UID ${user.uid}</span>
                </div>
              </div>
            </td>
            <td><div class="group-chips">${groupChips}${extraGroups}</div></td>
            <td>
              <div class="user-resource-cell">
                <div class="user-resource-row"><span>CPU</span><div class="mini-meter"><i style="width:${Math.min(100, cpu)}%"></i></div><strong>${cpu.toFixed(1)}%</strong></div>
                <div class="user-resource-row"><span>MEM</span><div class="mini-meter memory"><i style="width:${Math.min(100, (memoryBytes / Math.max(1, (state.metrics && state.metrics.memory && state.metrics.memory.total) || 1)) * 100)}%"></i></div><strong>${formatBytes(memoryBytes)}</strong></div>
                <div class="user-resource-row"><span>PROC</span><span class="proc-count">${processes} 个进程</span><strong></strong></div>
              </div>
            </td>
            <td>
              <div class="user-disk-cell">
                <span class="user-disk-total ${diskTotal == null ? "is-pending" : ""}">${diskTotal == null ? "计算中..." : formatBytes(diskTotal)}</span>
                <div class="user-disk-split">
                  <span>Home <b>${user.homeBytes == null ? "--" : formatBytes(user.homeBytes)}</b></span>
                  <span>Scratch <b>${user.scratchBytes == null ? "--" : formatBytes(user.scratchBytes)}</b></span>
                </div>
              </div>
            </td>
            <td>
              <div class="login-cell ${online ? "is-online" : ""}">
                ${online ? `在线 · ${user.sessions.length}` : "离线"}
                <span>${session ? `${escapeHtml(session.tty)} · ${escapeHtml(session.host || "本地")}` : (user.shell || "")}</span>
              </div>
            </td>
            <td class="row-action-cell">
              <button class="row-action ${deleteDisabled ? "" : "row-action-danger"}" type="button"
                data-delete-user="${escapeHtml(user.username)}"
                ${deleteDisabled ? "disabled" : ""}
                title="${escapeHtml(deleteTitle)}"
                aria-label="${escapeHtml(deleteTitle)}">
                <svg class="icon"><use href="#${protectedUser ? "i-lock" : "i-trash"}"/></svg>
              </button>
            </td>
          </tr>`;
      })
      .join("");
  }

  function renderGroups() {
    const container = $("#groupList");
    if (!container || !state.users) return;
    const groups = state.users.groups || [];
    setText("#groupCountBadge", `${groups.length}`);
    if (!groups.length) {
      container.innerHTML = `<div class="empty-state"><svg class="icon"><use href="#i-group"/></svg>暂无用户组</div>`;
      return;
    }
    container.innerHTML = groups
      .map((group) => {
        const members = Array.isArray(group.members) ? group.members : [];
        const preview = members.length
          ? members.slice(0, 3).map(escapeHtml).join(" · ") + (members.length > 3 ? ` +${members.length - 3}` : "")
          : "暂无成员";
        const isDefault = group.name === state.users.defaultGroup;
        const deleteBlocked = isDefault || group.memberCount > 0;
        const deleteTitle = isDefault
          ? "默认共享用户组不可删除"
          : group.memberCount > 0
            ? `仍有 ${group.memberCount} 名成员`
            : "删除用户组";
        const action = group.isSystem
          ? ""
          : `<button class="group-delete ${deleteBlocked ? "" : "is-danger"}" type="button"
               data-delete-group="${escapeHtml(group.name)}"
               ${deleteBlocked ? "disabled" : ""}
               title="${escapeHtml(deleteTitle)}"
               aria-label="${escapeHtml(deleteTitle)}">
               <svg class="icon"><use href="#${deleteBlocked ? "i-lock" : "i-trash"}"/></svg>
             </button>`;
        return `
          <div class="group-item" title="${escapeHtml(members.join(", ") || "无成员")}">
            <div class="group-glyph">${escapeHtml(String(group.name).charAt(0).toUpperCase())}</div>
            <div class="group-copy">
              <strong>${escapeHtml(group.name)}</strong>
              <span>GID ${group.gid} · ${preview}</span>
            </div>
            <span class="group-count">${group.memberCount}</span>
            ${action}
          </div>`;
      })
      .join("");
  }

  function renderSessions() {
    const container = $("#sessionsList");
    if (!container || !state.users) return;
    const sessions = state.users.sessions || [];
    setText("#sessionCount", sessions.length);
    if (!sessions.length) {
      container.innerHTML = `<div class="empty-state"><svg class="icon"><use href="#i-wifi"/></svg>当前没有在线会话</div>`;
      return;
    }
    container.innerHTML = sessions
      .map(
        (session) => `
          <div class="session-item">
            <div class="avatar avatar-md" style="${avatarStyle(session.user)}">${escapeHtml(session.user.charAt(0))}</div>
            <div class="session-copy">
              <strong>${escapeHtml(session.user)}</strong>
              <span>${escapeHtml(session.host || "本地终端")} · ${escapeHtml(session.started)}</span>
            </div>
            <span class="session-tty">${escapeHtml(session.tty)}</span>
          </div>`
      )
      .join("");
  }

  async function loadAudit(force = false) {
    if (state.auditPromise) return state.auditPromise;
    if (!force && Date.now() - state.auditLoadedAt < 15000) return;
    state.auditPromise = api("/api/audit?limit=18")
      .then((result) => {
        state.auditLoadedAt = Date.now();
        renderAudit(result.entries || []);
      })
      .catch(() => {})
      .finally(() => {
        state.auditPromise = null;
      });
    return state.auditPromise;
  }

  function renderAudit(entries) {
    const container = $("#auditList");
    if (!container) return;
    if (!entries.length) {
      container.innerHTML = `<div class="empty-state"><svg class="icon"><use href="#i-shield"/></svg>暂无操作记录</div>`;
      return;
    }
    container.innerHTML = entries
      .map((entry) => {
        const label = ACTION_LABELS[entry.action] || entry.action || "系统操作";
        const ok = entry.result === "ok";
        const partial = entry.result === "partial";
        const target = entry.target && entry.target !== "web" ? entry.target : "";
        return `
          <div class="audit-entry ${ok ? "is-ok" : partial ? "" : "is-error"}">
            <div class="audit-copy">
              <strong>${escapeHtml(label)}${target ? ` · ${escapeHtml(target)}` : ""}${partial ? "（部分完成）" : ""}</strong>
              <span>${escapeHtml(entry.actor || "system")} · ${escapeHtml(entry.ip || "-")} · ${formatAuditTime(entry.time)}</span>
            </div>
          </div>`;
      })
      .join("");
  }

  function populateGroupSelect() {
    const select = $("#newUserGroup");
    if (!select || !state.users) return;
    const groups = state.users.groups || [];
    const shared = groups.filter((group) => !group.isSystem);
    const available = shared.length ? shared : groups;
    const previous = select.value;
    select.innerHTML = available
      .map(
        (group) =>
          `<option value="${escapeHtml(group.name)}">${escapeHtml(group.name)} · GID ${group.gid}</option>`
      )
      .join("");
    const preferred = state.users.defaultGroup;
    if (preferred && available.some((group) => group.name === preferred)) {
      select.value = preferred;
    } else if (previous && available.some((group) => group.name === previous)) {
      select.value = previous;
    }
  }

  /* ------------------------------------------------------------- add user UI */
  async function openAddUserModal() {
    const form = $("#addUserForm");
    const result = $("#userCreatedResult");
    form.reset();
    form.hidden = false;
    result.hidden = true;
    $("#addUserError").hidden = true;
    state.lastCreatedPassword = "";
    openModal("addUserModal");
    const select = $("#newUserGroup");
    select.innerHTML = `<option value="">正在加载用户组...</option>`;
    try {
      await ensureUsers();
      populateGroupSelect();
      $("#newUsername").focus();
    } catch (error) {
      $("#addUserError").textContent = "无法加载用户组，请检查服务状态";
      $("#addUserError").hidden = false;
    }
  }

  async function submitAddUser(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const button = $("#createUserBtn");
    const errorBox = $("#addUserError");
    errorBox.hidden = true;
    const formData = new FormData(form);
    const password = String(formData.get("password") || "");
    const payload = {
      username: String(formData.get("username") || "").trim(),
      fullName: String(formData.get("fullName") || "").trim(),
      group: String(formData.get("group") || ""),
      password: password || null,
    };
    if (!payload.username || !payload.group) {
      showFormError(errorBox, "请填写用户名并选择用户组");
      return;
    }
    const original = button.innerHTML;
    button.disabled = true;
    button.classList.add("is-loading");
    button.innerHTML = `<span class="spinner"></span>正在创建...`;
    try {
      const result = await api("/api/users", { method: "POST", body: payload });
      const created = result.user || {};
      state.lastCreatedPassword = password || created.generatedPassword || "";
      $("#addUserForm").hidden = true;
      $("#userCreatedResult").hidden = false;
      setText("#createdUsername", created.username || payload.username);
      setText("#createdPassword", state.lastCreatedPassword || "使用预设密码");
      setText(
        "#userCreatedMessage",
        result.partial
          ? "账户已创建，但部分共享目录设置失败，请检查警告。"
          : "请妥善保存初始密码，此信息不会再次显示。"
      );
      const warnings = $("#createdWarnings");
      if (result.warnings && result.warnings.length) {
        warnings.textContent = result.warnings.join("；");
        warnings.hidden = false;
      } else {
        warnings.hidden = true;
      }
      $("#createdCommands").textContent = (result.commands || []).join("\n");
      $("#copyCredentialBtn").hidden = !state.lastCreatedPassword;
      showToast(
        result.partial ? "用户已创建（含警告）" : "用户创建成功",
        `${created.username || payload.username} 已加入 ${created.group || payload.group}`,
        result.partial ? "warning" : "success",
        5000
      );
      await ensureUsers(true).catch(() => {});
      loadAudit(true);
    } catch (error) {
      showFormError(errorBox, error.message);
    } finally {
      button.disabled = false;
      button.classList.remove("is-loading");
      button.innerHTML = original;
    }
  }

  async function submitAddGroup(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const button = $("#createGroupBtn");
    const errorBox = $("#addGroupError");
    errorBox.hidden = true;
    const formData = new FormData(form);
    const payload = {
      name: String(formData.get("name") || "").trim(),
      gid: String(formData.get("gid") || "").trim() || null,
    };
    const original = button.innerHTML;
    button.disabled = true;
    button.classList.add("is-loading");
    button.innerHTML = `<span class="spinner"></span>创建中...`;
    try {
      const result = await api("/api/groups", { method: "POST", body: payload });
      closeModal("addGroupModal");
      form.reset();
      showToast("用户组创建成功", `${result.group.name} · GID ${result.group.gid}`, "success");
      await ensureUsers(true).catch(() => {});
      populateGroupSelect();
      loadAudit(true);
    } catch (error) {
      showFormError(errorBox, error.message);
    } finally {
      button.disabled = false;
      button.classList.remove("is-loading");
      button.innerHTML = original;
    }
  }

  function showFormError(element, message) {
    if (!element) return;
    element.textContent = message || "操作失败";
    element.hidden = false;
  }

  /* --------------------------------------------------------- delete account */
  function openDeleteUserModal(username) {
    const user = ((state.users && state.users.users) || []).find(
      (item) => item.username === username
    );
    if (!user || user.protected || user.online) return;
    state.deleteTarget = { type: "user", name: user.username };
    $("#deleteAccountTitle").textContent = "删除 Linux 用户";
    $("#deleteAccountDescription").textContent =
      "将永久删除该账户、Home 目录以及共享 Scratch 目录。";
    $("#deleteAccountTarget").innerHTML = `
      <div class="kill-target-glyph">U</div>
      <div class="kill-target-copy">
        <strong>${escapeHtml(user.username)}</strong>
        <span>UID ${user.uid} · ${escapeHtml(user.home || "Home")} · ${escapeHtml(user.scratchPath || "Scratch")}</span>
      </div>`;
    $("#deleteAccountNote").textContent =
      "该用户的私有组会一并清理；共享用户组和其他用户的数据不会删除。";
    $("#deleteAccountError").hidden = true;
    openModal("deleteAccountModal");
  }

  function openDeleteGroupModal(name) {
    const group = ((state.users && state.users.groups) || []).find(
      (item) => item.name === name
    );
    if (!group || group.isSystem || group.memberCount > 0) return;
    if (state.users && group.name === state.users.defaultGroup) return;
    state.deleteTarget = { type: "group", name: group.name };
    $("#deleteAccountTitle").textContent = "删除用户组";
    $("#deleteAccountDescription").textContent =
      "将从系统中永久删除该用户组，此操作不可撤销。";
    $("#deleteAccountTarget").innerHTML = `
      <div class="kill-target-glyph">G</div>
      <div class="kill-target-copy">
        <strong>${escapeHtml(group.name)}</strong>
        <span>GID ${group.gid} · ${group.memberCount} 名成员</span>
      </div>`;
    $("#deleteAccountNote").textContent =
      "只允许删除没有成员的非系统用户组；默认共享组不可删除。";
    $("#deleteAccountError").hidden = true;
    openModal("deleteAccountModal");
  }

  async function submitDeleteAccount() {
    const target = state.deleteTarget;
    if (!target) return;
    const button = $("#confirmDeleteAccountBtn");
    const errorBox = $("#deleteAccountError");
    errorBox.hidden = true;
    const original = button.innerHTML;
    button.disabled = true;
    button.classList.add("is-loading");
    button.innerHTML = `<span class="spinner"></span>正在删除...`;
    try {
      const isUser = target.type === "user";
      const result = await api(isUser ? "/api/users/delete" : "/api/groups/delete", {
        method: "POST",
        body: isUser ? { username: target.name } : { name: target.name },
      });
      closeModal("deleteAccountModal");
      state.deleteTarget = null;
      showToast(
        result.partial ? "删除完成（含警告）" : "删除成功",
        result.partial ? (result.warnings || []).join("；") : `${target.name} 已删除`,
        result.partial ? "warning" : "success",
        result.partial ? 6500 : 4000
      );
      await ensureUsers(true).catch(() => {});
      populateGroupSelect();
      loadAudit(true);
    } catch (error) {
      showFormError(errorBox, error.message);
    } finally {
      button.disabled = false;
      button.classList.remove("is-loading");
      button.innerHTML = original;
    }
  }

  /* --------------------------------------------------------------- power ops */
  const POWER_META = {
    reboot: {
      label: "重启服务器",
      word: "重启",
      description: "重启会终止所有用户会话、GPU 任务与后台服务，并在数分钟后重新上线。",
      note: "重启后当前网页连接会中断，请等待主机恢复后重新打开控制台。",
      glyph: "R",
      detail: "重新加载内核与驱动",
    },
    shutdown: {
      label: "关闭服务器",
      word: "关机",
      description: "关闭服务器会切断主机电源，所有用户会话与运行中的任务都会立即终止。",
      note: "关机后必须到机房或通过带外管理手动开机，无法从网页恢复。",
      glyph: "P",
      detail: "切断主机电源",
    },
  };

  function currentPowerMeta() {
    return POWER_META[state.powerTarget] || POWER_META.reboot;
  }

  function openPowerModal(action) {
    const meta = POWER_META[action];
    if (!meta) return;
    state.powerTarget = action;
    $("#powerForm").reset();
    $("#powerDelay").value = "0";
    $("#powerConfirm").value = "";
    $("#powerModalTitle").textContent = meta.label;
    $("#powerModalDescription").textContent = meta.description;
    $("#powerModalTarget").innerHTML = `
      <div class="kill-target-glyph">${meta.glyph}</div>
      <div class="kill-target-copy">
        <strong>四室微波组算力服务器</strong>
        <span>${escapeHtml(meta.detail)} · 操作人 admin</span>
      </div>`;
    $("#powerConfirmWord").textContent = meta.word;
    $("#powerModalNote").textContent = meta.note;
    $("#powerError").hidden = true;
    const button = $("#confirmPowerBtn");
    button.innerHTML = `<svg class="icon"><use href="#i-power"/></svg>确认${meta.word}`;
    button.disabled = true;
    button.classList.remove("is-loading");
    openModal("powerModal");
  }

  function updatePowerConfirmState() {
    const button = $("#confirmPowerBtn");
    if (!button || button.classList.contains("is-loading")) return;
    button.disabled = $("#powerConfirm").value.trim() !== currentPowerMeta().word;
  }

  async function submitPower(event) {
    event.preventDefault();
    const action = state.powerTarget;
    const meta = currentPowerMeta();
    if (!action) return;
    const confirmText = $("#powerConfirm").value.trim();
    const delay = Number($("#powerDelay").value);
    const errorBox = $("#powerError");
    errorBox.hidden = true;
    if (confirmText !== meta.word) {
      showFormError(errorBox, `请输入“${meta.word}”以确认操作`);
      return;
    }
    const button = $("#confirmPowerBtn");
    const original = button.innerHTML;
    button.disabled = true;
    button.classList.add("is-loading");
    button.innerHTML = `<span class="spinner"></span>正在提交...`;
    try {
      const result = await api("/api/system/power", {
        method: "POST",
        body: { action, delay, confirm: confirmText },
      });
      closeModal("powerModal");
      state.powerTarget = null;
      showToast(
        delay === 0 ? `${meta.word}指令已下发` : "已安排电源操作",
        result.message,
        "success",
        delay === 0 ? 9000 : 5500
      );
      loadAudit(true);
      if (delay === 0) {
        showToast(
          "连接即将中断",
          "服务器正在执行电源操作，恢复后请重新打开控制台。",
          "warning",
          9000
        );
      }
    } catch (error) {
      showFormError(errorBox, error.message);
    } finally {
      button.classList.remove("is-loading");
      button.innerHTML = original;
      updatePowerConfirmState();
    }
  }

  async function cancelScheduledPower() {
    const button = $("#cancelShutdownBtn");
    if (button.disabled) return;
    const original = button.innerHTML;
    button.disabled = true;
    button.classList.add("is-loading");
    button.innerHTML = `<span class="spinner"></span>正在取消...`;
    try {
      const result = await api("/api/system/power", {
        method: "POST",
        body: { action: "cancel", delay: 0, confirm: "" },
      });
      showToast("已取消计划", result.message, "success");
      loadAudit(true);
    } catch (error) {
      showToast("取消失败", error.message, "error", 6000);
    } finally {
      button.disabled = false;
      button.classList.remove("is-loading");
      button.innerHTML = original;
    }
  }

  /* --------------------------------------------------------------- password */
  async function submitPassword(event) {
    event.preventDefault();
    const button = $("#savePasswordBtn");
    const errorBox = $("#passwordError");
    errorBox.hidden = true;
    const currentPassword = $("#currentPassword").value;
    const newPassword = $("#newPassword").value;
    const confirmPassword = $("#confirmPassword").value;
    if (newPassword !== confirmPassword) {
      showFormError(errorBox, "两次输入的新密码不一致");
      return;
    }
    if (newPassword.length < 8) {
      showFormError(errorBox, "新密码至少需要 8 个字符");
      return;
    }
    const original = button.innerHTML;
    button.disabled = true;
    button.classList.add("is-loading");
    button.innerHTML = `<span class="spinner"></span>更新中...`;
    try {
      await api("/api/auth/password", {
        method: "POST",
        body: { currentPassword, newPassword },
      });
      closeModal("passwordModal");
      showToast("密码已更新", "所有会话已失效，即将返回登录页", "success", 2200);
      window.setTimeout(() => window.location.replace("/login"), 1000);
    } catch (error) {
      showFormError(errorBox, error.message);
    } finally {
      button.disabled = false;
      button.classList.remove("is-loading");
      button.innerHTML = original;
    }
  }

  function updatePasswordStrength() {
    const value = $("#newPassword").value;
    let score = 0;
    if (value.length >= 8) score += 1;
    if (value.length >= 12) score += 1;
    if (/[A-Z]/.test(value) && /[a-z]/.test(value)) score += 1;
    if (/\d/.test(value) && /[^A-Za-z0-9]/.test(value)) score += 1;
    const bar = $("#passwordStrengthBar");
    const label = $("#passwordStrengthText");
    const colors = ["var(--red)", "var(--amber)", "#bed05b", "var(--green)"];
    const labels = ["至少 8 个字符", "强度：一般", "强度：良好", "强度：很强"];
    if (bar) {
      bar.style.width = `${Math.min(100, (score / 4) * 100)}%`;
      bar.style.background = colors[Math.max(0, score - 1)];
    }
    if (label) label.textContent = labels[Math.max(0, score - 1)];
  }

  /* ---------------------------------------------------------------- refresh */
  async function refreshUsage() {
    const button = $("#refreshUsageBtn");
    if (!button) return;
    button.classList.add("is-spinning");
    button.disabled = true;
    try {
      const result = await api("/api/users/refresh-usage", { method: "POST", body: {} });
      showToast("磁盘扫描已触发", result.message, "success");
      setText("#usageUpdated", "重新计算中...");
      window.setTimeout(() => ensureUsers(true).catch(() => {}), 5000);
      window.setTimeout(() => ensureUsers(true).catch(() => {}), 16000);
      window.setTimeout(() => ensureUsers(true).catch(() => {}), 35000);
    } catch (error) {
      showToast("触发失败", error.message, "error");
    } finally {
      button.classList.remove("is-spinning");
      button.disabled = false;
    }
  }

  async function manualRefresh() {
    const buttons = ["#topRefreshBtn", "#navRefreshBtn"].map((selector) => $(selector)).filter(Boolean);
    buttons.forEach((button) => button.classList.add("is-spinning"));
    try {
      connectStream();
      await refreshMetrics();
      if (state.currentPage === "users") {
        await ensureUsers(true);
        loadAudit(true);
      }
    } catch (error) {
      showToast("刷新失败", error.message, "error");
    } finally {
      buttons.forEach((button) => button.classList.remove("is-spinning"));
    }
  }

  async function logout() {
    try {
      await api("/api/auth/logout", { method: "POST", body: {} });
    } catch (error) {
      if (error.status !== 401) showToast("退出请求失败", error.message, "error");
    } finally {
      window.location.replace("/login");
    }
  }

  /* ----------------------------------------------------------------- charts */
  function drawCharts() {
    const history = state.history || [];
    const palette = SPARK_COLORS[currentTheme()];
    drawSpark("cpuSpark", history.map((item) => Number(item.cpu)), palette.cpu);
    drawSpark("memSpark", history.map((item) => Number(item.memory)), palette.mem);
    drawSpark("gpuSpark", history.map((item) => Number(item.gpu)), palette.gpu);
    drawSpark("tempSpark", history.map((item) => Number(item.cpuTemp)), palette.temp);
    drawNetworkChart(history);
  }

  function prepareCanvas(canvas) {
    if (!canvas) return null;
    const rect = canvas.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) return null;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const width = Math.floor(rect.width);
    const height = Math.floor(rect.height);
    if (canvas.width !== Math.floor(width * dpr) || canvas.height !== Math.floor(height * dpr)) {
      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);
    return { ctx, width, height };
  }

  function drawSpark(id, values, color) {
    const canvas = document.getElementById(id);
    if (!canvas) return;
    const prepared = prepareCanvas(canvas);
    if (!prepared) return;
    const { ctx, width, height } = prepared;
    const data = values.filter((value) => Number.isFinite(value));
    if (data.length < 2) return;
    const pad = 3;
    const min = Math.min(...data);
    const max = Math.max(...data);
    const range = max - min || 1;
    const pointFor = (value, index) => ({
      x: pad + (index / (data.length - 1)) * (width - pad * 2),
      y: height - pad - ((value - min) / range) * (height - pad * 2),
    });
    const points = data.map(pointFor);

    const gradient = ctx.createLinearGradient(0, 0, 0, height);
    gradient.addColorStop(0, hexToRgba(color, 0.2));
    gradient.addColorStop(1, hexToRgba(color, 0));
    ctx.beginPath();
    ctx.moveTo(points[0].x, height);
    points.forEach((point) => ctx.lineTo(point.x, point.y));
    ctx.lineTo(points[points.length - 1].x, height);
    ctx.closePath();
    ctx.fillStyle = gradient;
    ctx.fill();

    ctx.beginPath();
    points.forEach((point, index) => {
      if (index === 0) ctx.moveTo(point.x, point.y);
      else ctx.lineTo(point.x, point.y);
    });
    ctx.strokeStyle = hexToRgba(color, 0.88);
    ctx.lineWidth = 1.35;
    ctx.lineJoin = "round";
    ctx.lineCap = "round";
    ctx.stroke();

    const last = points[points.length - 1];
    ctx.beginPath();
    ctx.arc(last.x, last.y, 1.8, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.shadowColor = hexToRgba(color, 0.8);
    ctx.shadowBlur = 7;
    ctx.fill();
    ctx.shadowBlur = 0;
  }

  function drawNetworkChart(history) {
    const canvas = $("#netChart");
    if (!canvas) return;
    const prepared = prepareCanvas(canvas);
    if (!prepared) return;
    const { ctx, width, height } = prepared;
    const rx = history.map((item) => Number(item.rx) || 0);
    const tx = history.map((item) => Number(item.tx) || 0);
    if (rx.length < 2 && tx.length < 2) return;
    const max = Math.max(1, ...rx, ...tx);
    const pad = 4;
    const drawLine = (data, color) => {
      if (data.length < 2) return;
      const points = data.map((value, index) => ({
        x: pad + (index / (data.length - 1)) * (width - pad * 2),
        y: height - pad - (value / max) * (height - pad * 2),
      }));
      const gradient = ctx.createLinearGradient(0, 0, 0, height);
      gradient.addColorStop(0, hexToRgba(color, 0.16));
      gradient.addColorStop(1, hexToRgba(color, 0));
      ctx.beginPath();
      ctx.moveTo(points[0].x, height);
      points.forEach((point) => ctx.lineTo(point.x, point.y));
      ctx.lineTo(points[points.length - 1].x, height);
      ctx.closePath();
      ctx.fillStyle = gradient;
      ctx.fill();

      ctx.beginPath();
      points.forEach((point, index) => {
        if (index === 0) ctx.moveTo(point.x, point.y);
        else ctx.lineTo(point.x, point.y);
      });
      ctx.strokeStyle = hexToRgba(color, 0.9);
      ctx.lineWidth = 1.35;
      ctx.lineJoin = "round";
      ctx.stroke();
    };
    ctx.strokeStyle = CHART_THEME[currentTheme()].networkGrid;
    ctx.lineWidth = 1;
    [0.25, 0.5, 0.75].forEach((ratio) => {
      const y = pad + (height - pad * 2) * ratio;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(width, y);
      ctx.stroke();
    });
    drawLine(tx, CHART_THEME[currentTheme()].networkOut);
    drawLine(rx, CHART_THEME[currentTheme()].networkIn);
  }

  function hexToRgba(hex, alpha) {
    const value = String(hex).replace("#", "");
    const normalized = value.length === 3 ? value.split("").map((char) => char + char).join("") : value;
    const number = parseInt(normalized, 16);
    const red = (number >> 16) & 255;
    const green = (number >> 8) & 255;
    const blue = number & 255;
    return `rgba(${red}, ${green}, ${blue}, ${alpha})`;
  }

  /* -------------------------------------------------------------- navigation */
  function applyPageFromHash() {
    const hash = (window.location.hash || "").replace("#", "");
    setPage(hash === "users" || hash === "power" ? hash : "overview", false);
  }

  function setPage(page, updateHash = true) {
    const target = page === "users" || page === "power" ? page : "overview";
    state.currentPage = target;
    $$(".nav-item[data-page]").forEach((button) => {
      button.classList.toggle("is-active", button.dataset.page === target);
    });
    const overview = $("#overviewPage");
    const users = $("#usersPage");
    const power = $("#powerPage");
    if (overview) overview.hidden = target !== "overview";
    if (users) users.hidden = target !== "users";
    if (power) power.hidden = target !== "power";
    const titles = {
      overview: "系统总览",
      users: "用户与权限",
      power: "电源管理",
    };
    setText("#pageTitle", titles[target]);
    setText("#pageEyebrow", "四室微波组算力服务器");
    document.title = `四室微波组算力服务器 · ${titles[target]}`;
    if (updateHash && window.location.hash !== `#${target}`) {
      history.replaceState(null, "", `#${target}`);
    }
    closeMobileSidebar();
    window.scrollTo({ top: 0, behavior: "smooth" });
    if (target === "users") {
      ensureUsers();
      loadAudit();
    } else if (target === "power") {
      loadAudit();
    } else {
      window.requestAnimationFrame(drawCharts);
    }
  }

  function closeMobileSidebar() {
    $("#sidebar").classList.remove("is-open");
    $("#sidebarBackdrop").classList.remove("is-visible");
  }

  /* ------------------------------------------------------------------ modal */
  function openModal(id) {
    const modal = document.getElementById(id);
    if (!modal) return;
    state.authModalOpen = true;
    modal.hidden = false;
    document.body.classList.add("modal-open");
    window.setTimeout(() => {
      const focusable =
        modal.querySelector(
          "form input:not([type=hidden]):not([disabled]), form select:not([disabled]), form button:not([disabled])"
        ) || modal.querySelector("button:not([disabled])");
      if (focusable) focusable.focus({ preventScroll: true });
    }, 60);
  }

  function closeModal(id) {
    const modal = document.getElementById(id);
    if (!modal) return;
    modal.hidden = true;
    state.authModalOpen = $$(".modal-backdrop:not([hidden])").length > 0;
    if (!state.authModalOpen) document.body.classList.remove("modal-open");
  }

  function closeAnyModal() {
    const open = $$(".modal-backdrop:not([hidden])");
    if (!open.length) return false;
    open.forEach((modal) => {
      modal.hidden = true;
    });
    state.authModalOpen = false;
    document.body.classList.remove("modal-open");
    return true;
  }

  function openPasswordModal() {
    const form = $("#passwordForm");
    form.reset();
    $("#passwordError").hidden = true;
    updatePasswordStrength();
    openModal("passwordModal");
  }

  /* ------------------------------------------------------------------- util */
  function bindUI() {
    $$(".nav-item[data-page]").forEach((button) => {
      button.addEventListener("click", () => {
        const page = button.dataset.page;
        if (window.location.hash === `#${page}`) setPage(page);
        else window.location.hash = page;
      });
    });
    window.addEventListener("hashchange", applyPageFromHash);
    $("#mobileMenuBtn").addEventListener("click", () => {
      $("#sidebar").classList.add("is-open");
      $("#sidebarBackdrop").classList.add("is-visible");
    });
    $("#sidebarBackdrop").addEventListener("click", closeMobileSidebar);
    $("#logoutBtn").addEventListener("click", logout);
    $("#navSecurityBtn").addEventListener("click", openPasswordModal);
    $("#topSettingsBtn").addEventListener("click", openPasswordModal);
    $("#changeDefaultPasswordBtn").addEventListener("click", openPasswordModal);
    $("#dismissPasswordBanner").addEventListener("click", () => {
      $("#defaultPasswordBanner").hidden = true;
      sessionStorage.setItem("nexus_default_dismissed", "1");
      state.defaultBannerDismissed = true;
    });
    $("#topRefreshBtn").addEventListener("click", manualRefresh);
    $("#navRefreshBtn").addEventListener("click", manualRefresh);

    $$(".modal-close, [data-close-modal]").forEach((button) => {
      button.addEventListener("click", () => {
        const modal = button.closest(".modal-backdrop");
        if (modal) closeModal(modal.id);
      });
    });
    $$(".modal-backdrop").forEach((backdrop) => {
      backdrop.addEventListener("mousedown", (event) => {
        if (event.target === backdrop) closeModal(backdrop.id);
      });
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        if (!closeAnyModal()) closeMobileSidebar();
      }
    });

    $("#processSearch").addEventListener("input", (event) => {
      state.processSearch = event.target.value;
      renderProcessRows();
    });
    $("#processPauseBtn").addEventListener("click", toggleProcessPause);
    $$(".sort-button").forEach((button) => {
      button.addEventListener("click", () => setProcessSort(button.dataset.sort));
    });
    $("#processTableBody").addEventListener("click", (event) => {
      const button = event.target.closest(".kill-btn");
      if (!button || button.disabled) return;
      const pid = Number(button.dataset.pid);
      const proc =
        state.processData.find((item) => Number(item.pid) === pid) ||
        (state.metrics && state.metrics.processes || []).find((item) => Number(item.pid) === pid);
      if (proc) openKillModal(proc);
    });
    $("#killForm").addEventListener("submit", submitKill);

    $$("[data-power-action]").forEach((button) => {
      button.addEventListener("click", () => openPowerModal(button.dataset.powerAction));
    });
    $("#powerForm").addEventListener("submit", submitPower);
    $("#powerConfirm").addEventListener("input", updatePowerConfirmState);
    $("#cancelShutdownBtn").addEventListener("click", cancelScheduledPower);

    $("#addUserBtn").addEventListener("click", openAddUserModal);
    $("#addUserForm").addEventListener("submit", submitAddUser);
    $("#addGroupBtn").addEventListener("click", () => {
      $("#addGroupForm").reset();
      $("#addGroupError").hidden = true;
      openModal("addGroupModal");
    });
    $("#addGroupForm").addEventListener("submit", submitAddGroup);
    $("#usersTableBody").addEventListener("click", (event) => {
      const button = event.target.closest("[data-delete-user]");
      if (!button || button.disabled) return;
      openDeleteUserModal(button.dataset.deleteUser);
    });
    $("#groupList").addEventListener("click", (event) => {
      const button = event.target.closest("[data-delete-group]");
      if (!button || button.disabled) return;
      openDeleteGroupModal(button.dataset.deleteGroup);
    });
    $("#confirmDeleteAccountBtn").addEventListener("click", submitDeleteAccount);
    $("#passwordForm").addEventListener("submit", submitPassword);
    $("#newPassword").addEventListener("input", updatePasswordStrength);
    $("#userSearch").addEventListener("input", renderUsers);
    $("#showSystemUsers").addEventListener("change", renderUsers);
    $("#refreshUsageBtn").addEventListener("click", refreshUsage);

    $("#generatePasswordBtn").addEventListener("click", () => {
      $("#newUserPassword").value = generatePassword();
      $("#newUserPassword").focus();
    });
    $("#copyCredentialBtn").addEventListener("click", async () => {
      if (!state.lastCreatedPassword) return;
      const copied = await copyText(state.lastCreatedPassword);
      showToast(copied ? "密码已复制" : "复制失败", copied ? "请粘贴到安全的位置保存" : "请手动选择复制", copied ? "success" : "warning");
    });

    let resizeTimer = null;
    window.addEventListener("resize", () => {
      window.clearTimeout(resizeTimer);
      resizeTimer = window.setTimeout(drawCharts, 140);
    });
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        drawCharts();
        if (state.currentPage === "users" && state.usersLoaded) renderUsers();
      }
    });
    document.addEventListener("nexus:themechange", () => {
      if (state.metrics) {
        renderCpu(state.metrics.cpu || {});
        drawCharts();
      }
    });
  }

  function startClock() {
    const update = () => {
      const now = new Date();
      setText("#clock", now.toLocaleTimeString("zh-CN", { hour12: false }));
      const weekday = now.toLocaleDateString("zh-CN", { weekday: "short" });
      setText(
        "#clockDate",
        `${now.getFullYear()}.${String(now.getMonth() + 1).padStart(2, "0")}.${String(now.getDate()).padStart(2, "0")} ${weekday}`
      );
    };
    update();
    window.setInterval(update, 1000);
  }

  function hideLoader() {
    const loader = $("#appLoader");
    if (!loader || loader.classList.contains("is-hidden")) return;
    loader.classList.add("is-hidden");
    window.setTimeout(() => loader.remove(), 450);
  }

  function generatePassword(length = 20) {
    const alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!@#%+-_";
    const values = new Uint32Array(length);
    crypto.getRandomValues(values);
    return Array.from(values, (value) => alphabet[value % alphabet.length]).join("");
  }

  async function copyText(value) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(value);
        return true;
      }
    } catch (error) {
      // fall through to the legacy path
    }
    try {
      const area = document.createElement("textarea");
      area.value = value;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      const ok = document.execCommand("copy");
      area.remove();
      return ok;
    } catch (error) {
      return false;
    }
  }

  function showToast(title, message, type = "success", duration = 4200) {
    const stack = $("#toastStack");
    if (!stack) return;
    const toast = document.createElement("div");
    toast.className = `toast ${type}`;
    const icon = type === "error" ? "i-alert" : type === "warning" ? "i-alert" : "i-check";
    toast.innerHTML = `
      <div class="toast-icon"><svg class="icon"><use href="#${icon}"/></svg></div>
      <div class="toast-copy"><strong></strong><span></span></div>`;
    toast.querySelector("strong").textContent = title || "";
    toast.querySelector("span").textContent = message || "";
    stack.appendChild(toast);
    const remove = () => {
      if (!toast.isConnected) return;
      toast.classList.add("is-leaving");
      window.setTimeout(() => toast.remove(), 210);
    };
    window.setTimeout(remove, duration);
    toast.addEventListener("click", remove);
  }

  function avatarStyle(username) {
    const text = String(username || "?");
    let hash = 0;
    for (let i = 0; i < text.length; i += 1) {
      hash = (hash * 31 + text.charCodeAt(i)) >>> 0;
    }
    const hueA = hash % 360;
    const hueB = (hueA + 42) % 360;
    return `--avatar-a:hsl(${hueA} 78% 62%);--avatar-b:hsl(${hueB} 72% 57%)`;
  }

  function formatBytes(value) {
    const number = Number(value);
    if (!Number.isFinite(number)) return "--";
    if (number < 1024) return `${Math.round(number)} B`;
    const units = ["KiB", "MiB", "GiB", "TiB", "PiB"];
    let size = number;
    let unit = -1;
    do {
      size /= 1024;
      unit += 1;
    } while (size >= 1024 && unit < units.length - 1);
    const digits = size >= 100 ? 0 : size >= 10 ? 1 : 2;
    return `${size.toFixed(digits)} ${units[unit]}`;
  }

  function formatRate(value) {
    const bytes = Number(value) || 0;
    if (bytes < 1024) return `${Math.round(bytes)} B/s`;
    if (bytes >= 1024 * 1024 * 1024) return `${(bytes / 1024 / 1024 / 1024).toFixed(2)} GiB/s`;
    if (bytes >= 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MiB/s`;
    return `${(bytes / 1024).toFixed(1)} KiB/s`;
  }

  function formatBandwidth(value) {
    const bytes = Number(value);
    if (!Number.isFinite(bytes) || bytes < 0) return "--";
    if (bytes === 0) return "0 B/s";
    if (bytes >= 1e12) return `${(bytes / 1e12).toFixed(2)} TB/s`;
    if (bytes >= 1e9) return `${(bytes / 1e9).toFixed(1)} GB/s`;
    if (bytes >= 1e6) return `${(bytes / 1e6).toFixed(1)} MB/s`;
    if (bytes >= 1e3) return `${(bytes / 1e3).toFixed(1)} KB/s`;
    return `${Math.round(bytes)} B/s`;
  }

  function formatNumber(value) {
    const number = Number(value);
    if (!Number.isFinite(number)) return "--";
    return new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 0 }).format(number);
  }

  function formatUptime(value) {
    let seconds = Math.max(0, Number(value) || 0);
    const days = Math.floor(seconds / 86400);
    seconds -= days * 86400;
    const hours = Math.floor(seconds / 3600);
    seconds -= hours * 3600;
    const minutes = Math.floor(seconds / 60);
    if (days > 0) return `${days}天 ${hours}小时`;
    if (hours > 0) return `${hours}小时 ${minutes}分`;
    return `${minutes}分钟`;
  }

  function formatClock(epochSeconds) {
    if (!epochSeconds) return "--";
    return new Date(epochSeconds * 1000).toLocaleTimeString("zh-CN", { hour12: false });
  }

  function formatDateTime(epochSeconds) {
    if (!epochSeconds) return "--";
    return new Date(epochSeconds * 1000).toLocaleString("zh-CN", { hour12: false });
  }

  function formatAuditTime(value) {
    if (!value) return "--";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return escapeHtml(String(value));
    return date.toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
  }

  function timeAgo(epochSeconds) {
    const seconds = Math.max(0, Date.now() / 1000 - Number(epochSeconds || 0));
    if (seconds < 5) return "刚刚";
    if (seconds < 60) return `${Math.round(seconds)} 秒前`;
    if (seconds < 3600) return `${Math.round(seconds / 60)} 分钟前`;
    if (seconds < 86400) return `${Math.round(seconds / 3600)} 小时前`;
    return `${Math.round(seconds / 86400)} 天前`;
  }

  function setText(selector, value) {
    const element = typeof selector === "string" ? $(selector) : selector;
    if (element) element.textContent = value == null ? "--" : String(value);
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, (character) => {
      switch (character) {
        case "&": return "&amp;";
        case "<": return "&lt;";
        case ">": return "&gt;";
        case '"': return "&quot;";
        case "'": return "&#39;";
        default: return character;
      }
    });
  }
})();