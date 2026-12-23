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
    remotes: null,
    nodeLabel: "服务器1",
    remotesLoadedAt: 0,
    lastRemoteRender: 0,
    remoteEditId: "",
    remoteDeleteTarget: null,
    computePending: false,
    netWaitPending: false,
    adminTarget: null,
    adminSecurityTarget: null,
    selfSecurity: null,
    groupTarget: null,
    slurm: null,
    slurmPromise: null,
    slurmLoadedAt: 0,
    slurmSearch: "",
    cancelJobTarget: null,
    docs: null,
    docsPromise: null,
    docsLoadedAt: 0,
  };

  const ACTION_LABELS = {
    "auth.login": "账户登录",
    "auth.password": "修改登录密码",
    "account.samba": "修改 Samba 设置",
    "user.create": "创建 Linux 用户",
    "user.delete": "删除 Linux 用户",
    "user.password": "重置登录密码",
    "user.samba": "调整 Samba 设置",
    "user.admin": "调整管理员权限",
    "user.groups": "调整共享用户组",
    "group.create": "创建用户组",
    "group.delete": "删除用户组",
    "process.signal": "终止进程",
    "slurm.cancel": "取消 Slurm 任务",
    "power.shutdown": "关闭服务器",
    "power.reboot": "重启服务器",
    "power.cancel": "取消计划电源操作",
    "remote.add": "添加远端节点",
    "remote.update": "更新远端节点",
    "remote.delete": "删除远端节点",
    "remote.test": "测试远端节点",
    "remote.compute": "切换远端计算",
    "remote.netdelay": "调整离线接管等待",
  };

  const THERMAL_WARN_C = 80;
  const THERMAL_HOT_C = 90;
  const THERMAL_SAFE_C = 95;
  const SPARK_COLORS = {
    dark: {
      cpu: "#ad83ff",
      mem: "#ad83ff",
      gpu: "#ad83ff",
      temp: { cool: "#46e7a4", warm: "#ffc35c", hot: "#ff6b82" },
    },
    light: {
      cpu: "#7650d8",
      mem: "#7650d8",
      gpu: "#7650d8",
      temp: { cool: "#0f9468", warm: "#b46f0e", hot: "#cf3551" },
    },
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
      if (state.currentPage === "overview" || state.currentPage === "jobs") {
        loadSlurm().catch(() => {});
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
    window.setInterval(() => {
      if (
        (state.currentPage === "jobs" || state.currentPage === "overview") &&
        !document.hidden
      ) {
        loadSlurm().catch(() => {});
      }
    }, 5000);
  }

  function isAdminSession() {
    return Boolean(state.session && state.session.isAdmin);
  }

  function requireAdmin() {
    if (isAdminSession()) return true;
    showToast("只读账户", "当前账户只能查看信息，无法执行修改操作", "warning", 4200);
    return false;
  }

  function applySession() {
    const username = state.session.username || "admin";
    const isAdmin = isAdminSession();
    const builtin = Boolean(state.session.isBuiltinAdmin);
    setText("#sidebarUser", username);
    setText("#sidebarRole", builtin ? "内置管理员" : isAdmin ? "管理员" : "只读账户");
    const avatar = $(".sidebar-user .avatar");
    if (avatar) avatar.textContent = username.charAt(0).toUpperCase();
    setText("#appVersion", `v${state.session.version || "1.0"}`);
    document.body.classList.toggle("readonly-mode", !isAdmin);
    const rolePill = $("#rolePill");
    if (rolePill) {
      rolePill.hidden = isAdmin;
      rolePill.textContent = builtin ? "只读账户" : "只读账户";
    }
    const readonlyBanner = $("#readonlyBanner");
    if (readonlyBanner) readonlyBanner.hidden = isAdmin;
    const navSecurity = $("#navSecurityBtn");
    if (navSecurity) navSecurity.hidden = false;
    if (state.session.isDefaultPassword && builtin && !state.defaultBannerDismissed) {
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
    renderCluster(data);
    if (state.currentPage === "remotes") {
      const now = Date.now();
      if (data.remotes && now - state.lastRemoteRender > 4000) {
        state.lastRemoteRender = now;
        renderRemotePage(data.remotes);
      }
    }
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
    const disks = Array.isArray(data.disks) ? data.disks : [];
    const net = data.network || {};
    const power = data.power || {};
    const load = Array.isArray(data.load) ? data.load : [0, 0, 0];
    const hostname = host.hostname || "--";
    setText("#hostName", hostname);
    const socketCount = Number(host.sockets) || (Array.isArray(cpu.sockets) ? cpu.sockets.length : 0);
    const cpuName = shortCpuName(host.cpuModel);
    const cpuText = host.cpuModel
      ? (socketCount ? `${socketCount} × ${cpuName}` : cpuName)
      : "自动检测中";
    setText("#heroConfigCpu", cpuText);
    setText("#heroConfigGpu", gpus.length ? gpuInventory(gpus) : "未检测到");
    setText("#heroConfigMem", mem.total ? formatBytes(mem.total) : "--");
    const diskTotal = disks.reduce((sum, disk) => sum + (Number(disk.total) || 0), 0);
    setText("#heroConfigDisk", diskTotal ? formatBytes(diskTotal) : "--");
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
    const powerReady = Boolean(power.available) && Number.isFinite(Number(power.watts));
    setText("#heroPower", powerReady ? formatPower(power.watts) : "--");
    setText("#heroPowerDetail", powerReady ? "整机功耗" : "IPMI 不可用");
    const powerElement = $("#heroPower");
    if (powerElement) {
      powerElement.title = powerReady
        ? `瞬时 ${formatPower(power.watts)} · 最小 ${formatPower(power.min)} · 最大 ${formatPower(power.max)} · 平均 ${formatPower(power.average)}`
        : power.error || "未获取到 IPMI 功耗";
    }
    setText("#heroTime", data.timestamp ? `${timeAgo(data.timestamp)}更新` : "等待遥测数据");
    setText("#sidebarHostname", hostname);
    setText("#sidebarKernel", host.kernel ? `内核 ${host.kernel}` : "内核 --");
    setText("#footerHost", hostname);
  }

  /* -------------------------------------------------------------------- KPI */
  function thermalLevel(value) {
    const temperature = Number(value) || 0;
    return temperature >= THERMAL_HOT_C ? "hot" : temperature >= THERMAL_WARN_C ? "warm" : "cool";
  }

  function hottestTemperature(data) {
    const cpuPeak = Number((data.temperatures || {}).maxCpu) || 0;
    const gpus = Array.isArray(data.gpus) ? data.gpus : [];
    const gpuPeak = gpus.reduce(
      (max, gpu) => Math.max(max, Number(gpu.temperature) || 0),
      0
    );
    return Math.max(cpuPeak, gpuPeak);
  }

  function gpuTagText(localCount, remoteCount) {
    if (localCount && remoteCount) return `${localCount} local + ${remoteCount} remote`;
    if (localCount) return `${localCount} local`;
    if (remoteCount) return `${remoteCount} remote`;
    return "OFFLINE";
  }

  function onlineRemoteGpuCount(data) {
    const servers =
      data && data.remotes && Array.isArray(data.remotes.servers)
        ? data.remotes.servers
        : [];
    return servers.reduce((total, server) => {
      if (!server.online || !server.metrics) return total;
      return total + (Array.isArray(server.metrics.gpus) ? server.metrics.gpus.length : 0);
    }, 0);
  }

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
    const remoteGpus = onlineRemoteGpuCount(data);
    const gpuTag = $("#gpuTag");
    setText("#gpuTag", gpuTagText(gpus.length, remoteGpus));
    if (gpuTag) {
      gpuTag.title = remoteGpus
        ? `本机 ${gpus.length} 张 GPU，在线远端 ${remoteGpus} 张 GPU`
        : `本机 ${gpus.length} 张 GPU，远端 GPU 不在线`;
    }

    // Thermals
    const tempTone = thermalLevel(hottest);
    setText("#tempValue", hottest ? Math.round(hottest) : "--");
    setRing("#tempRing", hottest);
    setText("#tempCpu", cpuMax ? `${cpuMax.toFixed(1)}°C` : "--");
    setText("#tempGpu", gpuMax ? `${gpuMax.toFixed(1)}°C` : "--");
    setText("#tempMargin", hottest ? `${Math.max(0, THERMAL_SAFE_C - hottest).toFixed(0)}°C` : "--");
    const tempRing = $("#tempRing");
    const tempCard = tempRing && tempRing.closest(".metric-card");
    if (tempCard) {
      tempCard.classList.toggle("accent-green", tempTone === "cool");
      tempCard.classList.toggle("accent-amber", tempTone === "warm");
      tempCard.classList.toggle("accent-red", tempTone === "hot");
    }
    const tempTag = $("#tempTag");
    if (tempTag) {
      tempTag.textContent = hottest
        ? tempTone === "hot" ? "CRITICAL" : tempTone === "warm" ? "WARM" : "NOMINAL"
        : "--";
      tempTag.style.color = "";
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
    const smtEnabled =
      typeof cpu.smtActive === "boolean"
        ? cpu.smtActive
        : (Number(cpu.onlineCpus) || cores.length) >
          (Number(cpu.physicalCores) || new Set(cores.map((core) => `${core.socket}:${core.core}`)).size);
    const socketIds = [...new Set(cores.map((core) => core.socket))].sort((a, b) => a - b);
    const groupsForSocket = (socketId) => {
      const groups = new Map();
      cores
        .filter((core) => core.socket === socketId)
        .forEach((core) => {
          const key =
            core.core !== null && core.core !== undefined && Number.isFinite(Number(core.core))
              ? Number(core.core)
              : core.id;
          if (!groups.has(key)) groups.set(key, []);
          groups.get(key).push(core);
        });
      return [...groups.values()]
        .map((group) => group.sort((a, b) => a.id - b.id))
        .sort((a, b) => a[0].id - b[0].id);
    };
    const signature = `${socketIds
      .map((id) => {
        const socket = socketById.get(id) || {};
        const pairs = groupsForSocket(id)
          .map((group) => group.map((core) => core.id).join("-"))
          .join(",");
        return `${id}:${pairs}:${socket.cores || 0}`;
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
            const coreGroups = groupsForSocket(socketId);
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
                  ${coreGroups
                    .map((group) => {
                      const threadIds = group.map((core) => cpuNumber(core.id));
                      const threadLabel = threadIds.join(" / ");
                      const coreLabel = cpuNumber(group[0].core);
                      const cells = group
                        .map(
                          (core) =>
                            `<div class="core-cell" data-core-id="${core.id}" title="CPU ${cpuNumber(core.id)} · 0%">${cpuNumber(core.id)}</div>`
                        )
                        .join("");
                      const singleThread = group.length === 1 && !smtEnabled;
                      const filler =
                        group.length < 2 && smtEnabled
                          ? `<div class="core-cell core-cell-placeholder" title="该物理核心的另一个线程当前离线" aria-hidden="true"></div>`
                          : "";
                      return `<div class="phys-core${singleThread ? " is-single" : ""}" title="SOCKET ${cpuNumber(socketId)} · 物理核心 ${coreLabel} · 逻辑核心 ${threadLabel}" aria-label="物理核心 ${coreLabel}，逻辑核心 ${threadLabel}">${cells}${filler}</div>`;
                    })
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
    const thermalTone = thermalLevel(maxTemp);
    const status = $("#thermalStatus");
    if (status) {
      status.textContent = maxTemp
        ? thermalTone === "hot" ? "高温告警" : thermalTone === "warm" ? "偏热" : "正常"
        : "监测中";
      status.classList.toggle("status-chip-warning", thermalTone === "warm");
      status.classList.toggle("status-chip-danger", thermalTone === "hot");
      status.classList.toggle("status-chip-green", thermalTone === "cool" && maxTemp > 0);
    }
    const thermalPanel = $(".thermal-panel");
    if (thermalPanel) {
      thermalPanel.classList.toggle("is-cool", thermalTone === "cool");
      thermalPanel.classList.toggle("is-warm", thermalTone === "warm");
      thermalPanel.classList.toggle("is-hot", thermalTone === "hot");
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
        const tone = `is-${thermalLevel(entry.value)}`;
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

    grid.innerHTML = gpus.map((gpu) => gpuCard(gpu)).join("");
  }

  const GPU_SPECS = [
    { pattern: /RTX\s*5090\s*D\s*V2/i, busWidth: 384, maxMemoryClock: 14000, peakBandwidth: 1344e9 },
    { pattern: /RTX\s*5090/i, busWidth: 512, maxMemoryClock: 14000, peakBandwidth: 1792e9 },
    { pattern: /RTX\s*5080/i, busWidth: 256, maxMemoryClock: 15000, peakBandwidth: 960e9 },
    { pattern: /RTX\s*5070\s*Ti/i, busWidth: 256, maxMemoryClock: 14000, peakBandwidth: 896e9 },
    { pattern: /RTX\s*5070/i, busWidth: 192, maxMemoryClock: 14000, peakBandwidth: 672e9 },
    { pattern: /RTX\s*5060\s*Ti/i, busWidth: 128, maxMemoryClock: 14000, peakBandwidth: 448e9 },
    { pattern: /RTX\s*5060/i, busWidth: 128, maxMemoryClock: 14000, peakBandwidth: 448e9 },
    { pattern: /RTX\s*4090/i, busWidth: 384, maxMemoryClock: 10500, peakBandwidth: 1008e9 },
    { pattern: /RTX\s*4080/i, busWidth: 256, maxMemoryClock: 11200, peakBandwidth: 716.8e9 },
  ];

  function gpuSpec(name) {
    const text = String(name || "");
    return GPU_SPECS.find((spec) => spec.pattern.test(text)) || null;
  }

  function enrichGpuSpec(gpu) {
    const spec = gpuSpec(gpu.name);
    if (!spec) return gpu;
    const memoryBandwidth = Number(gpu.memoryBandwidth) || spec.peakBandwidth;
    const currentClock = Number(gpu.memoryClock);
    const memoryClockMax =
      gpu.memoryClockMax != null
        ? gpu.memoryClockMax
        : Number.isFinite(currentClock) && spec.maxMemoryClock != null && spec.maxMemoryClock < currentClock
          ? currentClock
          : spec.maxMemoryClock;
    const busWidth = gpu.memoryBusWidth != null ? gpu.memoryBusWidth : spec.busWidth;
    let estimated = gpu.memoryBandwidthEstimated;
    if (
      estimated == null &&
      gpu.memoryUtilization != null &&
      Number.isFinite(Number(gpu.memoryUtilization))
    ) {
      estimated = Math.round((memoryBandwidth * Number(gpu.memoryUtilization)) / 100);
    }
    return {
      ...gpu,
      memoryBandwidth,
      memoryClockMax,
      memoryBusWidth: busWidth,
      memoryBandwidthEstimated: estimated,
    };
  }

  function gpuCard(rawGpu, options = {}) {
    const remote = !!options.remote;
    const hasMemoryFields =
      rawGpu != null &&
      ("memoryUtilization" in rawGpu ||
        "memoryBandwidth" in rawGpu ||
        "memoryClockMax" in rawGpu);
    const gpu = enrichGpuSpec(rawGpu);
        const utilization = Math.max(0, Math.min(100, Number(gpu.utilization) || 0));
        const memoryUtilization =
          gpu.memoryUtilization != null && Number.isFinite(Number(gpu.memoryUtilization))
            ? Math.max(0, Math.min(100, Number(gpu.memoryUtilization)))
            : null;
        const memoryClock = gpu.memoryClock != null ? formatNumber(gpu.memoryClock) : "--";
        const memoryClockMax =
          gpu.memoryClockMax != null ? formatNumber(gpu.memoryClockMax) : "";
        const memoryClockLabel =
          memoryClockMax && Number(gpu.memoryClockMax) !== Number(gpu.memoryClock)
            ? `${memoryClock} / ${memoryClockMax}`
            : memoryClock;
        const memoryBandwidth = Number(gpu.memoryBandwidth) || 0;
        const memoryBandwidthEstimated = Number(gpu.memoryBandwidthEstimated);
        const hasMemoryEstimate =
          gpu.memoryBandwidthEstimated != null && Number.isFinite(memoryBandwidthEstimated);
        const missingActivityHint =
          memoryUtilization == null && remote
            ? !hasMemoryFields
              ? "远端代理版本较旧，未上报显存控制器活动率；升级 remote_agent.py 后可显示。"
              : "当前驱动未提供显存控制器活动率。"
            : "";
        const bandwidthTitle = [
          "实时带宽为估算值：理论峰值 × 显存控制器活动率。",
          memoryBandwidth ? `理论峰值 ${formatBandwidth(memoryBandwidth)}` : "",
          gpu.memoryBusWidth ? `${gpu.memoryBusWidth}-bit 位宽` : "",
          memoryUtilization != null ? `控制器活动 ${memoryUtilization.toFixed(0)}%` : "",
          missingActivityHint,
        ]
          .filter(Boolean)
          .join(" · ");
        const hasProcesses = Array.isArray(gpu.processes);
        const processes = hasProcesses ? gpu.processes : [];
        const procMarkup = !hasProcesses
          ? ""
          : processes.length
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
          <article class="gpu-card${remote ? " is-remote" : ""}">
            <div class="gpu-head">
              <div class="gpu-index">GPU ${Number(gpu.index)}</div>
              <div class="gpu-name">
                <h3 title="${escapeHtml(gpu.name)}">${escapeHtml(shortGpuName(gpu.name))}</h3>
                <span>${escapeHtml(String(gpu.uuid || "").slice(0, 13))}</span>
              </div>
              <span class="gpu-badge">${processes.length || utilization >= 5 ? "RUNNING" : "READY"}</span>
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
                <span>频率 <b>${memoryClockLabel} MHz</b></span>
                <span>占用 <b>${memoryUtilization != null ? `${memoryUtilization.toFixed(0)}%` : "--"}</b></span>
                <span>峰值 <b>${memoryBandwidth ? formatBandwidth(memoryBandwidth) : "--"}</b></span>
              </div>
            </div>
            ${hasProcesses ? `<div class="gpu-processes">${procMarkup}</div>` : ""}
          </article>`;
  }

  function shortCpuName(name) {
    return String(name || "CPU")
      .replace(/\s+\d+-Core Processor$/i, "")
      .replace(/\s+Processor$/i, "")
      .trim();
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

  /* --------------------------------------------------------------- cluster */
  function clampPercent(value) {
    return Math.max(0, Math.min(100, Number(value) || 0));
  }

  function telemetrySummary(metrics) {
    const data = metrics || {};
    const cpu = data.cpu || {};
    const mem = data.memory || {};
    const gpus = Array.isArray(data.gpus) ? data.gpus : [];
    const utilisations = gpus.map((gpu) => Number(gpu.utilization)).filter(Number.isFinite);
    const gpuTemps = gpus.map((gpu) => Number(gpu.temperature)).filter(Number.isFinite);
    const chips =
      data.temperatures && Array.isArray(data.temperatures.cpu) ? data.temperatures.cpu : [];
    const chipTemps = chips
      .map((chip) => Number(chip.max != null ? chip.max : chip.package))
      .filter(Number.isFinite);
    const cpuTemp =
      Number(data.temperatures && data.temperatures.maxCpu) ||
      (chipTemps.length ? Math.max(...chipTemps) : 0);
    const gpuTemp = gpuTemps.length ? Math.max(...gpuTemps) : 0;
    const logicalCpus = Number(cpu.logicalCpus) || Number(cpu.onlineCpus) || 0;
    const onlineCpus = Number(cpu.onlineCpus) || logicalCpus;
    const host = data.host || {};
    const processes = Array.isArray(data.processes) ? data.processes : [];
    return {
      cpuPercent: clampPercent(cpu.percent),
      memPercent: clampPercent(mem.percent),
      memUsed: Number(mem.used) || 0,
      memTotal: Number(mem.total) || 0,
      gpuCount: gpus.length,
      gpuAverage: utilisations.length
        ? utilisations.reduce((sum, value) => sum + value, 0) / utilisations.length
        : 0,
      gpuNames: gpus.map((gpu) => shortGpuName(gpu.name)),
      cpuTemp,
      gpuTemp,
      maxTemp: Math.max(cpuTemp, gpuTemp),
      logicalCpus,
      onlineCpus,
      hostname: host.hostname || "",
      uptime: Number(data.uptime) || 0,
      processCount: Number(data.processCount) || processes.length,
    };
  }

  function remoteJobStats(jobs) {
    const list = Array.isArray(jobs) ? jobs : [];
    const stats = { count: list.length, total: 0, done: 0, running: 0, pending: 0, failed: 0 };
    list.forEach((job) => {
      stats.total += Number(job.total) || 0;
      stats.done += Number(job.done) || 0;
      stats.running += Number(job.running) || 0;
      stats.pending += Number(job.pending) || 0;
      stats.failed += Number(job.failed) || 0;
    });
    stats.progress = stats.total ? Math.round((stats.done * 100) / stats.total) : 0;
    return stats;
  }

  function clusterBar(label, value) {
    const percent = clampPercent(value);
    return `<div class="cluster-bar-row"><span>${label}</span><div class="cluster-bar"><i style="width:${percent.toFixed(1)}%"></i></div><b>${Math.round(percent)}%</b></div>`;
  }

  function clusterCard(label, role, metrics, options = {}) {
    const info = telemetrySummary(metrics);
    const remote = !!options.remote;
    const gpuText = info.gpuCount ? `${info.gpuCount} × ${info.gpuNames[0] || "GPU"}` : "无 GPU";
    const jobs = remote ? remoteJobStats(options.jobs) : null;
    const footerLeft = remote
      ? jobs && jobs.total
        ? `完成 ${jobs.done}/${jobs.total} · 运行 ${jobs.running}${jobs.pending ? ` · 排队 ${jobs.pending}` : ""}${jobs.failed ? ` · 失败 ${jobs.failed}` : ""}`
        : "远端空闲"
      : `${formatNumber(info.processCount)} 进程 · 运行 ${formatUptime(info.uptime)}`;
    const footerRight = remote
      ? `延迟 ${options.latencyMs != null ? `${Math.round(Number(options.latencyMs))} ms` : "--"} · ${options.lastSeen ? timeAgo(options.lastSeen) : "刚刚"}`
      : "LOCAL TELEMETRY";
    return `
      <article class="cluster-card ${remote ? "is-remote" : "is-local"}">
        <div class="cluster-card-head">
          <span class="node-status-dot is-online"></span>
          <div class="cluster-node-copy">
            <strong>${escapeHtml(label)}</strong>
            <span>${escapeHtml(info.hostname || "未知主机")} · ${role}</span>
          </div>
          <span class="cluster-node-tag ${remote ? "is-remote" : "is-local"}">${remote ? "REMOTE" : "LOCAL"}</span>
        </div>
        <div class="cluster-bars">
          ${clusterBar("CPU", info.cpuPercent)}
          ${clusterBar("内存", info.memPercent)}
          ${clusterBar("GPU", info.gpuAverage)}
        </div>
        <div class="cluster-facts">
          <div><span>逻辑核心</span><strong>${info.logicalCpus ? formatNumber(info.logicalCpus) : "--"}</strong></div>
          <div><span>GPU</span><strong>${escapeHtml(gpuText)}</strong></div>
          <div><span>温度峰值</span><strong>${info.maxTemp ? `${Math.round(info.maxTemp)} °C` : "--"}</strong></div>
          <div><span>${remote ? "任务进度" : "内存占用"}</span><strong>${remote ? `${jobs && jobs.total ? jobs.progress : 0}%` : `${formatBytes(info.memUsed)} / ${formatBytes(info.memTotal)}`}</strong></div>
        </div>
        <div class="cluster-card-foot"><span>${footerLeft}</span><span>${footerRight}</span></div>
      </article>`;
  }

  function renderOverviewRemoteGpus(servers) {
    const list = $("#gpuRemoteList");
    if (!list) return;
    const sections = [];
    let remoteTotal = 0;
    (servers || []).forEach((server) => {
      const gpus = Array.isArray(server.metrics && server.metrics.gpus)
        ? server.metrics.gpus.map(normalizeRemoteGpu).filter(Boolean)
        : [];
      if (!gpus.length) return;
      remoteTotal += gpus.length;
      const latency =
        server.latencyMs != null ? `延迟 ${Math.round(Number(server.latencyMs))} ms` : "延迟 --";
      const version = server.metrics && server.metrics.version ? String(server.metrics.version) : "";
      const legacyTelemetry = gpus.some(
        (gpu) =>
          !("memoryUtilization" in gpu) &&
          !("memoryBandwidth" in gpu) &&
          !("memoryClockMax" in gpu)
      );
      const agentMeta = version
        ? legacyTelemetry
          ? `<span class="gpu-remote-warn" title="升级 remote_agent.py 到 v1.2 或更高版本后可显示实时显存带宽与控制器占用">代理 v${escapeHtml(version)} · 待升级</span>`
          : `<span>代理 v${escapeHtml(version)}</span>`
        : "";
      sections.push(`
        <section class="gpu-remote-node">
          <header class="gpu-remote-node-head">
            <span class="node-status-dot is-online"></span>
            <div class="gpu-remote-node-copy">
              <strong>${escapeHtml(server.label)}</strong>
              <span class="mono">${escapeHtml(server.url)}</span>
            </div>
            <div class="gpu-remote-node-meta">
              <span>${gpus.length} 张 GPU</span>
              <span>${latency}</span>
              ${agentMeta}
            </div>
          </header>
          <div class="gpu-grid">${gpus.map((gpu) => gpuCard(gpu, { remote: true, agentVersion: version })).join("")}</div>
        </section>`);
    });
    list.innerHTML = sections.join("");
    const status = $("#gpuStatusChip");
    const localCount = document.querySelectorAll("#gpuGrid .gpu-card").length;
    if (status && localCount + remoteTotal) {
      status.className = "status-chip status-chip-green";
      status.innerHTML = `<span class="status-dot"></span>${localCount} 本机${remoteTotal ? ` + ${remoteTotal} 远端` : ""}`;
    }
  }

  function renderCluster(data) {
    const grid = $("#clusterGrid");
    if (!grid || !data) return;
    const remotes =
      data.remotes && Array.isArray(data.remotes.servers) ? data.remotes.servers : [];
    const onlineRemotes = remotes.filter((server) => server.online && server.metrics);
    const localLabel = data.nodeLabel || state.nodeLabel || "服务器1";
    state.nodeLabel = localLabel;
    renderOverviewRemoteGpus(onlineRemotes);
    const cards = [clusterCard(localLabel, "本机", data)];
    onlineRemotes.forEach((server) => {
      cards.push(
        clusterCard(server.label, "远端节点", server.metrics, {
          remote: true,
          jobs: server.jobs,
          latencyMs: server.latencyMs,
          lastSeen: server.lastSeen,
        })
      );
    });
    let hint = "";
    if (!remotes.length) {
      hint = `<div class="cluster-hint">
        <svg class="icon"><use href="#i-server"/></svg>
        <div><strong>尚未接入远端节点</strong><span>前往“远端节点”页面添加 B 服务器的地址、名称与代理令牌。</span></div>
      </div>`;
    } else if (!onlineRemotes.length) {
      hint = `<div class="cluster-hint is-offline">
        <svg class="icon"><use href="#i-wifi"/></svg>
        <div><strong>远端节点暂不可达</strong><span>已配置 ${remotes.length} 个节点，当前无法获取遥测，因此不显示远端实时信息。</span></div>
      </div>`;
    }
    grid.innerHTML = cards.join("") + hint;
    setText("#clusterCount", cards.length);
    const toggle = $("#computeToggle");
    if (toggle) {
      const enabled = !!(data.remotes && data.remotes.enabled);
      toggle.disabled = !remotes.length;
      if (!state.computePending && toggle.checked !== enabled) toggle.checked = enabled;
    }
  }

  function renderRemotePage(snapshot) {
    if (!snapshot || !Array.isArray(snapshot.servers)) return;
    state.remotes = snapshot;
    const servers = snapshot.servers;
    const online = servers.filter((server) => server.online && server.metrics);
    setText("#remoteCount", formatNumber(servers.length));
    setText("#remoteOnlineCount", `${online.length} / ${servers.length}`);
    setText(
      "#remoteOnlineHint",
      servers.length ? `${Math.round((online.length * 100) / servers.length)}% 可用` : "未配置节点"
    );
    let cores = 0;
    let gpus = 0;
    online.forEach((server) => {
      const info = telemetrySummary(server.metrics);
      cores += info.logicalCpus;
      gpus += info.gpuCount;
    });
    setText("#remoteCoreCount", formatNumber(cores));
    setText("#remoteGpuCount", formatNumber(gpus));
    setText("#remoteListCount", formatNumber(servers.length));

    const chip = $("#remoteListStatus");
    if (chip) {
      if (!servers.length) {
        chip.className = "status-chip";
        chip.textContent = "未配置";
      } else if (online.length === servers.length) {
        chip.className = "status-chip status-chip-green";
        chip.innerHTML = `<span class="status-dot"></span>全部在线`;
      } else if (online.length) {
        chip.className = "status-chip status-chip-warning";
        chip.innerHTML = `<span class="status-dot"></span>部分在线`;
      } else {
        chip.className = "status-chip status-chip-danger";
        chip.textContent = "全部离线";
      }
    }

    const computeSwitch = $("#remoteComputeSwitch");
    if (computeSwitch) {
      if (!state.computePending) computeSwitch.checked = !!snapshot.enabled;
      computeSwitch.disabled = !servers.length;
    }
    setText("#remoteComputeLabel", snapshot.enabled ? "已启用" : "已暂停");
    const toggle = $("#computeToggle");
    if (toggle) {
      if (!state.computePending) toggle.checked = !!snapshot.enabled;
      toggle.disabled = !servers.length;
    }
    const netWaitInput = $("#remoteNetWait");
    if (netWaitInput) {
      netWaitInput.disabled = !isAdminSession() || state.netWaitPending;
      if (!state.netWaitPending && document.activeElement !== netWaitInput) {
        const minutes = Number(snapshot.netWaitMinutes);
        netWaitInput.value = Number.isFinite(minutes) ? String(minutes) : "5";
      }
    }

    const list = $("#remoteList");
    if (!list) return;
    if (!servers.length) {
      list.innerHTML = `
        <div class="remote-empty">
          <svg class="icon"><use href="#i-server"/></svg>
          <strong>还没有配置远端节点</strong>
          <span>点击“添加远端节点”，填写 B 服务器的 IP、端口与代理令牌即可开始监控。</span>
        </div>`;
      return;
    }
    list.innerHTML = servers.map(remoteRow).join("");
  }

  function normalizeRemoteGpu(gpu) {
    if (!gpu || typeof gpu !== "object") return null;
    const used = Number(gpu.memoryUsed);
    const total = Number(gpu.memoryTotal);
    const legacyMb = Number.isFinite(total) && total > 0 && total < 1024 * 1024;
    const scale = legacyMb ? 1024 * 1024 : 1;
    const memoryUsed = Number.isFinite(used) ? used * scale : null;
    const memoryTotal = Number.isFinite(total) ? total * scale : null;
    const rawPercent = Number(gpu.memoryPercent);
    const memoryPercent =
      gpu.memoryPercent != null && Number.isFinite(rawPercent)
        ? rawPercent
        : memoryUsed != null && memoryTotal
          ? (memoryUsed * 100) / memoryTotal
          : null;
    return {
      ...gpu,
      memoryUsed,
      memoryTotal,
      memoryPercent,
      clock: gpu.clock != null ? gpu.clock : gpu.clockGraphics,
      memoryClock: gpu.memoryClock != null ? gpu.memoryClock : gpu.clockMemory,
      processes: Array.isArray(gpu.processes) ? gpu.processes : undefined,
    };
  }

  function remoteRow(server) {
    const online = !!server.online && !!server.metrics;
    const enabled = server.enabled !== false;
    const canManage = isAdminSession();
    const info = online ? telemetrySummary(server.metrics) : null;
    const jobs = online ? remoteJobStats(server.jobs) : null;
    const statusChip = !enabled
      ? `<span class="status-chip">已停用</span>`
      : online
        ? `<span class="status-chip status-chip-green"><span class="status-dot"></span>在线</span>`
        : `<span class="status-chip status-chip-danger">离线</span>`;
    const metricsMarkup = online
      ? `<div><span>CPU</span><strong>${Math.round(info.cpuPercent)}%</strong></div>
         <div><span>内存</span><strong>${Math.round(info.memPercent)}%</strong></div>
         <div><span>GPU</span><strong>${info.gpuCount ? `${info.gpuCount} × ${escapeHtml(info.gpuNames[0] || "GPU")}` : "无"}</strong></div>
         <div><span>任务</span><strong title="${jobs.total ? `完成 ${jobs.done}/${jobs.total} · 运行 ${jobs.running} · 排队 ${jobs.pending} · 失败 ${jobs.failed}` : "远端空闲"}">${jobs.total ? `完成 ${jobs.done}/${jobs.total}` : "空闲"}</strong></div>`
      : `<div class="remote-row-offline-note">${escapeHtml(server.error || "节点不可达，未显示实时数据")}</div>`;
    return `
      <article class="remote-row ${online ? "is-online" : "is-offline"} ${enabled ? "" : "is-disabled"}">
        <div class="remote-row-head">
          <span class="node-status-dot ${online ? "is-online" : "is-offline"}"></span>
          <div class="remote-row-copy">
            <strong>${escapeHtml(server.label)}</strong>
            <span class="mono">${escapeHtml(server.url)}</span>
          </div>
          ${statusChip}
        </div>
        <div class="remote-row-metrics">${metricsMarkup}</div>
        <div class="remote-row-actions">
          ${canManage
            ? `<label class="switch-label" title="启用或停用该节点">
                 <input type="checkbox" data-remote-enable="${escapeHtml(server.id)}" ${enabled ? "checked" : ""}>
                 <span class="switch"></span>启用
               </label>
               <button class="button button-ghost button-small" data-remote-test="${escapeHtml(server.id)}" type="button">测试</button>
               <button class="button button-ghost button-small" data-remote-edit="${escapeHtml(server.id)}" type="button">编辑</button>
               <button class="icon-button subtle remote-delete-btn" data-remote-delete="${escapeHtml(server.id)}" type="button" title="删除节点" aria-label="删除节点">
                 <svg class="icon"><use href="#i-trash"/></svg>
               </button>`
            : `<span class="row-readonly">只读账户</span>`}
        </div>
        <div class="remote-row-foot">
          <span>并发 ${Number(server.slots) || 1}</span>
          <span>${online ? `代理 v${escapeHtml(server.metrics.version || "未知")}` : `配置于 ${formatDateTime(server.createdAt)}`}</span>
          <span>${online ? `延迟 ${server.latencyMs != null ? `${Math.round(Number(server.latencyMs))} ms` : "--"}` : escapeHtml(server.error || "无实时数据")}</span>
          ${online ? `<span>最近响应 ${server.lastSeen ? timeAgo(server.lastSeen) : "刚刚"}</span>` : ""}
        </div>
      </article>`;
  }

  async function loadRemotePage(notify = false) {
    try {
      const result = await api("/api/remotes");
      state.nodeLabel = result.nodeLabel || state.nodeLabel;
      state.remotesLoadedAt = Date.now();
      state.lastRemoteRender = Date.now();
      renderRemotePage(result.data);
      if (notify) showToast("远端状态已刷新", "节点探测结果已更新", "success", 2400);
    } catch (error) {
      if (notify) showToast("读取远端节点失败", error.message, "error");
    }
  }

  function findRemote(serverId) {
    const servers = state.remotes && Array.isArray(state.remotes.servers) ? state.remotes.servers : [];
    return servers.find((server) => server.id === serverId) || null;
  }

  async function setRemoteCompute(enabled) {
    if (!requireAdmin()) return;
    if (state.computePending) return;
    state.computePending = true;
    const toggles = [$("#remoteComputeSwitch"), $("#computeToggle")].filter(Boolean);
    toggles.forEach((element) => {
      element.disabled = true;
    });
    try {
      const result = await api("/api/remotes/compute", { method: "POST", body: { enabled } });
      if (state.remotes) state.remotes.enabled = !!result.enabled;
      toggles.forEach((element) => {
        element.checked = !!result.enabled;
      });
      setText("#remoteComputeLabel", result.enabled ? "已启用" : "已暂停");
      showToast(
        result.enabled ? "远端计算已启用" : "远端计算已暂停",
        result.message || "",
        "success"
      );
    } catch (error) {
      toggles.forEach((element) => {
        element.checked = !enabled;
      });
      showToast("切换失败", error.message, "error");
    } finally {
      state.computePending = false;
      const hasServers = !!(
        state.remotes &&
        Array.isArray(state.remotes.servers) &&
        state.remotes.servers.length
      );
      toggles.forEach((element) => {
        element.disabled = !hasServers;
      });
    }
  }

  async function setRemoteNetWait() {
    if (!requireAdmin()) return;
    if (state.netWaitPending) return;
    const input = $("#remoteNetWait");
    if (!input) return;
    const raw = String(input.value || "").trim();
    const minutes = Number(raw);
    if (!raw || !Number.isFinite(minutes) || minutes < 0 || minutes > 1440) {
      showToast("保存失败", "离线等待需为 0-1440 分钟", "error");
      return;
    }
    state.netWaitPending = true;
    input.disabled = true;
    const button = $("#remoteNetWaitSave");
    if (button) button.disabled = true;
    try {
      const result = await api("/api/remotes/net-delay", {
        method: "POST",
        body: { minutes },
      });
      if (!state.remotes) state.remotes = {};
      state.remotes.netWaitMinutes = result.netWaitMinutes;
      input.value = String(result.netWaitMinutes);
      showToast("已保存", result.message || `离线接管等待 ${result.netWaitMinutes} 分钟`, "success");
    } catch (error) {
      showToast("保存失败", error.message, "error");
    } finally {
      state.netWaitPending = false;
      input.disabled = !isAdminSession();
      if (button) button.disabled = false;
    }
  }

  function generateRemoteToken() {
    const bytes = new Uint8Array(24);
    crypto.getRandomValues(bytes);
    return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  }

  function openRemoteModal(server) {
    if (!requireAdmin()) return;
    $("#remoteForm").reset();
    state.remoteEditId = server ? server.id : "";
    $("#remoteEditId").value = state.remoteEditId;
    setText("#remoteModalTitle", server ? "编辑远端节点" : "添加远端节点");
    $("#remoteLabel").value = server ? server.label : "";
    $("#remoteUrl").value = server ? server.url : "";
    $("#remoteSlots").value = server ? server.slots : 2;
    $("#remoteEnabled").checked = server ? server.enabled !== false : true;
    $("#remoteEnabledRow").hidden = !server;
    $("#remoteToken").value = "";
    $("#remoteToken").required = !server;
    $("#remoteTokenRequired").hidden = !!server;
    $("#remoteToken").placeholder = server
      ? "留空则保留现有令牌"
      : "至少 16 位，与 B 端 --token 一致";
    $("#remoteTokenHint").textContent = server
      ? "留空保留原令牌；填写新值会覆盖服务器端保存的令牌。"
      : "令牌仅写入服务器端的 /etc/nexus/remotes.json，不会回显到浏览器。";
    $("#remoteFormError").hidden = true;
    $("#remoteTestResult").hidden = true;
    $("#remoteTestResult").className = "remote-test-result";
    openModal("remoteModal");
  }

  async function testRemoteFromModal() {
    const resultBox = $("#remoteTestResult");
    const errorBox = $("#remoteFormError");
    const button = $("#remoteTestBtn");
    errorBox.hidden = true;
    resultBox.hidden = true;
    const id = $("#remoteEditId").value;
    const url = $("#remoteUrl").value.trim();
    const token = $("#remoteToken").value.trim();
    if (!id && !url) {
      showFormError(errorBox, "请先填写节点地址");
      return;
    }
    if (!id && token.length < 16) {
      showFormError(errorBox, "代理令牌至少需要 16 个字符");
      return;
    }
    if (token && token.length < 16) {
      showFormError(errorBox, "代理令牌至少需要 16 个字符");
      return;
    }
    const body = { url, token };
    if (id) body.id = id;
    button.disabled = true;
    button.classList.add("is-loading");
    try {
      const result = await api("/api/remotes/test", { method: "POST", body });
      const summary = result.summary || {};
      resultBox.innerHTML = `<strong>连接成功</strong><span>${escapeHtml(summary.hostname || "远端节点")} · ${formatNumber(summary.logicalCpus)} 线程 · ${formatNumber(summary.gpuCount)} GPU · 延迟 ${summary.latencyMs != null ? `${Math.round(Number(summary.latencyMs))} ms` : "--"}</span>`;
      resultBox.className = "remote-test-result is-success";
      resultBox.hidden = false;
    } catch (error) {
      showFormError(errorBox, error.message);
    } finally {
      button.disabled = false;
      button.classList.remove("is-loading");
    }
  }

  async function submitRemote(event) {
    event.preventDefault();
    const errorBox = $("#remoteFormError");
    const button = $("#remoteSaveBtn");
    errorBox.hidden = true;
    const id = $("#remoteEditId").value;
    const label = $("#remoteLabel").value.trim();
    const url = $("#remoteUrl").value.trim();
    const slots = Math.max(1, Math.min(32, Number($("#remoteSlots").value) || 2));
    const token = $("#remoteToken").value.trim();
    const enabled = $("#remoteEnabled").checked;
    if (!label) {
      showFormError(errorBox, "请填写节点名称");
      return;
    }
    if (!url) {
      showFormError(errorBox, "请填写节点地址");
      return;
    }
    if ((!id || token) && token.length < 16) {
      showFormError(errorBox, "代理令牌至少需要 16 个字符");
      return;
    }
    const body = { label, url, slots };
    if (id) {
      body.id = id;
      body.enabled = enabled;
    }
    if (token) body.token = token;
    button.disabled = true;
    button.classList.add("is-loading");
    try {
      const result = await api(id ? "/api/remotes/update" : "/api/remotes/add", {
        method: "POST",
        body,
      });
      closeModal("remoteModal");
      showToast(id ? "节点已更新" : "节点已添加", result.message || "", "success");
      await loadRemotePage();
      if (!id) {
        showToast(
          "下一步：部署 B 端代理",
          "将 remote_agent.py 复制到 B 服务器，并使用刚才填写或生成的同一令牌启动。",
          "warning",
          7000
        );
      }
    } catch (error) {
      showFormError(errorBox, error.message);
    } finally {
      button.disabled = false;
      button.classList.remove("is-loading");
    }
  }

  async function testRemoteById(serverId, button) {
    button.disabled = true;
    button.classList.add("is-loading");
    try {
      const result = await api("/api/remotes/test", {
        method: "POST",
        body: { id: serverId },
      });
      const summary = result.summary || {};
      showToast(
        "连接成功",
        `${summary.hostname || "远端节点"} · ${formatNumber(summary.logicalCpus)} 线程 · ${formatNumber(summary.gpuCount)} GPU · ${summary.latencyMs != null ? `${Math.round(Number(summary.latencyMs))} ms` : ""}`,
        "success"
      );
      loadRemotePage();
    } catch (error) {
      showToast("连接失败", error.message, "error");
    } finally {
      button.disabled = false;
      button.classList.remove("is-loading");
    }
  }

  async function toggleRemoteEnabled(serverId, enabled, input) {
    input.disabled = true;
    try {
      await api("/api/remotes/update", { method: "POST", body: { id: serverId, enabled } });
      showToast(
        enabled ? "节点已启用" : "节点已停用",
        enabled ? "已恢复实时监控与计算调度" : "已停止监控，且不会参与计算调度",
        "success",
        2800
      );
      await loadRemotePage();
    } catch (error) {
      input.checked = !enabled;
      showToast("更新失败", error.message, "error");
    } finally {
      input.disabled = false;
    }
  }

  function openRemoteDelete(server) {
    state.remoteDeleteTarget = server;
    const target = $("#remoteDeleteTarget");
    target.innerHTML = `<div><span>节点</span><strong>${escapeHtml(server.label)}</strong></div><div><span>地址</span><strong class="mono">${escapeHtml(server.url)}</strong></div>`;
    $("#remoteDeleteError").hidden = true;
    openModal("remoteDeleteModal");
  }

  async function submitRemoteDelete() {
    const server = state.remoteDeleteTarget;
    if (!server) return;
    const errorBox = $("#remoteDeleteError");
    const button = $("#confirmRemoteDeleteBtn");
    errorBox.hidden = true;
    button.disabled = true;
    button.classList.add("is-loading");
    try {
      const result = await api("/api/remotes/delete", {
        method: "POST",
        body: { id: server.id },
      });
      closeModal("remoteDeleteModal");
      state.remoteDeleteTarget = null;
      showToast("节点已删除", result.message || "", "success");
      await loadRemotePage();
    } catch (error) {
      showFormError(errorBox, error.message);
    } finally {
      button.disabled = false;
      button.classList.remove("is-loading");
    }
  }

  /* ------------------------------------------------------------------ slurm */
  async function loadSlurm(notify = false, force = false) {
    if (state.slurmPromise) return state.slurmPromise;
    state.slurmPromise = api(force ? "/api/slurm?force=1" : "/api/slurm")
      .then((result) => {
        state.slurm = result.data;
        state.slurmLoadedAt = Date.now();
        renderSlurmPage();
        if (notify) {
          const available = Boolean(result.data && result.data.available);
          showToast(
            "任务队列已刷新",
            available ? "Slurm 状态已更新" : (result.data && result.data.reason) || "Slurm 当前不可用",
            available ? "success" : "warning",
            3000
          );
        }
        return result.data;
      })
      .catch((error) => {
        if (error.status !== 401) {
          renderSlurmError(error.message);
          if (notify) showToast("任务队列读取失败", error.message, "error");
        }
        throw error;
      })
      .finally(() => {
        state.slurmPromise = null;
      });
    return state.slurmPromise;
  }

  function renderSlurmPage() {
    const data = state.slurm || {};
    const summary = data.summary || {};
    const available = Boolean(data.available);
    setText("#slurmRunning", available ? summary.running : "--");
    setText("#slurmPending", available ? summary.pending : "--");
    setText(
      "#slurmCpus",
      available
        ? `${Number(summary.idleCpus) || 0} / ${Number(summary.totalCpus) || 0}`
        : "-- / --"
    );
    setText(
      "#slurmCpusHint",
      available ? `已分配 ${Number(summary.allocatedCpus) || 0} 核` : "等待 Slurm"
    );
    setText(
      "#slurmNodeCount",
      available
        ? `${Number(summary.nodesOnline) || 0} / ${Number(summary.nodes) || 0}`
        : "-- / --"
    );
    setText("#slurmNodeHint", available ? "在线 / 全部" : "等待 Slurm");
    setText("#slurmJobCount", available ? data.jobCount : "--");
    setText("#heroSlurmRunning", available ? summary.running : "--");
    setText("#heroSlurmPending", available ? summary.pending : "--");
    setText(
      "#heroSlurmCpus",
      available
        ? `${Number(summary.idleCpus) || 0} / ${Number(summary.totalCpus) || 0}`
        : "-- / --"
    );
    const heroCoreChip = $("#heroSlurmCpus");
    if (heroCoreChip && heroCoreChip.parentElement) {
      heroCoreChip.parentElement.title = available
        ? "可用核心 / 总核心"
        : data.reason || "Slurm 不可用";
    }
    const heroQueue = $("#heroQueue");
    if (heroQueue) {
      heroQueue.classList.toggle("is-unavailable", !available);
      heroQueue.title = available ? "" : data.reason || "Slurm 不可用";
    }

    const status = $("#slurmStatus");
    if (status) {
      status.className = `status-chip ${available ? "status-chip-green" : "status-chip-danger"}`;
      status.textContent = available ? "SLURM 在线" : "SLURM 不可用";
    }

    if (!available) {
      showSlurmNotice(
        "unavailable",
        "Slurm 暂不可用",
        data.reason || "未检测到可用的 Slurm 服务"
      );
    } else if (data.truncated) {
      showSlurmNotice(
        "warning",
        "任务数量较多",
        `当前共有 ${data.jobCount} 个任务，列表仅显示前 ${Array.isArray(data.jobs) ? data.jobs.length : 0} 个。`
      );
    } else {
      hideSlurmNotice();
    }
    renderSlurmJobs();
  }

  function renderSlurmError(message) {
    state.slurm = null;
    [
      "#slurmRunning",
      "#slurmPending",
      "#slurmJobCount",
      "#heroSlurmRunning",
      "#heroSlurmPending",
    ].forEach((selector) => setText(selector, "--"));
    setText("#slurmCpus", "-- / --");
    setText("#slurmNodeCount", "-- / --");
    setText("#heroSlurmCpus", "-- / --");
    const heroCoreChip = $("#heroSlurmCpus");
    if (heroCoreChip && heroCoreChip.parentElement) {
      heroCoreChip.parentElement.title = message || "Slurm 不可用";
    }
    const heroQueue = $("#heroQueue");
    if (heroQueue) {
      heroQueue.classList.add("is-unavailable");
      heroQueue.title = message || "Slurm 不可用";
    }
    const status = $("#slurmStatus");
    if (status) {
      status.className = "status-chip status-chip-danger";
      status.textContent = "读取失败";
    }
    showSlurmNotice("unavailable", "无法读取任务队列", message || "请稍后重试");
    renderSlurmJobs();
  }

  function showSlurmNotice(type, title, message) {
    const notice = $("#slurmNotice");
    if (!notice) return;
    notice.hidden = false;
    notice.classList.toggle("is-unavailable", type === "unavailable");
    const icon = type === "unavailable" ? "i-alert" : "i-clock";
    notice.innerHTML = `
      <svg class="icon"><use href="#${icon}"/></svg>
      <div><strong>${escapeHtml(title)}</strong><span>${escapeHtml(message)}</span></div>`;
  }

  function hideSlurmNotice() {
    const notice = $("#slurmNotice");
    if (!notice) return;
    notice.hidden = true;
    notice.innerHTML = "";
  }

  function renderSlurmJobs() {
    const body = $("#slurmTableBody");
    if (!body) return;
    const data = state.slurm;
    if (!data) {
      body.innerHTML = `<tr class="empty-row"><td colspan="9"><div class="empty-state"><svg class="icon"><use href="#i-alert"/></svg>任务队列读取失败</div></td></tr>`;
      return;
    }
    if (!data.available) {
      body.innerHTML = `<tr class="empty-row"><td colspan="9"><div class="empty-state"><svg class="icon"><use href="#i-alert"/></svg>${escapeHtml(data.reason || "Slurm 暂不可用")}</div></td></tr>`;
      return;
    }
    const query = state.slurmSearch.trim().toLowerCase();
    const all = Array.isArray(data.jobs) ? data.jobs : [];
    const jobs = query
      ? all.filter((job) =>
          [job.id, job.name, job.user, job.partition, job.state, job.where]
            .map((value) => String(value || "").toLowerCase())
            .some((value) => value.includes(query))
        )
      : all;
    if (!jobs.length) {
      body.innerHTML = query
        ? `<tr class="empty-row"><td colspan="9"><div class="empty-state"><svg class="icon"><use href="#i-search"/></svg>没有匹配“${escapeHtml(query)}”的任务</div></td></tr>`
        : `<tr class="empty-row"><td colspan="9"><div class="empty-state"><svg class="icon"><use href="#i-check"/></svg>当前没有运行或排队任务</div></td></tr>`;
      return;
    }
    const canCancel = isAdminSession();
    body.innerHTML = jobs
      .map((job) => {
        const stateName = String(job.state || "").toUpperCase();
        const stateClass =
          stateName === "RUNNING"
            ? "is-running"
            : stateName === "PENDING"
              ? "is-pending"
              : "is-other";
        const action = canCancel
          ? `<button class="kill-btn job-cancel-btn" data-cancel-job="${escapeHtml(job.id)}" type="button" title="取消任务 ${escapeHtml(job.id)}">
               <svg class="icon"><use href="#i-power"/></svg>取消
             </button>`
          : `<span class="row-readonly">只读</span>`;
        return `
          <tr>
            <td>
              <div class="job-main">
                <span class="job-id">#${escapeHtml(job.id)}</span>
                <span class="job-name" title="${escapeHtml(job.name)}">${escapeHtml(job.name)}</span>
              </div>
            </td>
            <td><span class="user-pill">${escapeHtml(job.user || "?")}</span></td>
            <td><span class="mono">${escapeHtml(job.partition || "—")}</span></td>
            <td><span class="job-state ${stateClass}">${escapeHtml(stateName || "UNKNOWN")}</span></td>
            <td><span class="mono">${escapeHtml(job.elapsed || "—")}</span></td>
            <td>${Number(job.nodes) || 0}</td>
            <td>${Number(job.cpus) || 0}</td>
            <td><span class="job-where" title="${escapeHtml(job.where || "")}">${escapeHtml(job.where || "—")}</span></td>
            <td class="align-right">${action}</td>
          </tr>`;
      })
      .join("");
  }

  function openCancelJobModal(job) {
    if (!requireAdmin()) return;
    if (!job) return;
    state.cancelJobTarget = job;
    const target = $("#cancelJobTarget");
    if (target) {
      target.innerHTML = `
        <div class="kill-target-glyph">#</div>
        <div class="kill-target-copy">
          <strong>${escapeHtml(job.name || "未命名任务")} <span class="pid-value">ID ${escapeHtml(job.id)}</span></strong>
          <span>${escapeHtml(job.user || "?")} · ${escapeHtml(job.partition || "—")} · ${escapeHtml(job.state || "—")} · ${escapeHtml(job.elapsed || "—")}</span>
        </div>`;
    }
    const error = $("#cancelJobError");
    if (error) error.hidden = true;
    openModal("cancelJobModal");
  }

  async function submitCancelJob() {
    if (!state.cancelJobTarget) return;
    const button = $("#confirmCancelJobBtn");
    const original = button.innerHTML;
    const errorBox = $("#cancelJobError");
    button.disabled = true;
    button.classList.add("is-loading");
    button.innerHTML = `<span class="spinner"></span>正在取消...`;
    if (errorBox) errorBox.hidden = true;
    try {
      const result = await api("/api/slurm/cancel", {
        method: "POST",
        body: { jobId: state.cancelJobTarget.id },
      });
      closeModal("cancelJobModal");
      showToast("任务取消请求已提交", result.message || "", "success");
      state.cancelJobTarget = null;
      loadAudit(true);
      window.setTimeout(() => loadSlurm(false, true).catch(() => {}), 800);
    } catch (error) {
      if (errorBox) {
        errorBox.textContent = error.message;
        errorBox.hidden = false;
      }
      if (error.status === 404) {
        window.setTimeout(() => loadSlurm(false, true).catch(() => {}), 400);
      }
    } finally {
      button.disabled = false;
      button.classList.remove("is-loading");
      button.innerHTML = original;
    }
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
              ${isAdminSession()
                ? `<button class="kill-btn" data-pid="${Number(proc.pid)}" type="button" ${protectedPid ? "disabled" : ""} title="${protectedPid ? "受保护进程" : "终止此进程"}">
                     <svg class="icon"><use href="#i-power"/></svg>终止
                   </button>`
                : `<span class="row-readonly">只读</span>`}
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
    if (!requireAdmin()) return;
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

  function userDisplayGroups(user) {
    const username = String(user.username || "").toLowerCase();
    return (user.groups || []).filter(
      (group) => String(group || "").toLowerCase() !== username
    );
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
        userDisplayGroups(user).some((group) => group.toLowerCase().includes(query)) ||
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
        const displayGroups = userDisplayGroups(user);
        const groupChips = displayGroups.length
          ? displayGroups
              .slice(0, 2)
              .map(
                (group) =>
                  `<span class="group-chip ${group === user.primaryGroup ? "is-primary" : ""}" title="${escapeHtml(group)}">${escapeHtml(group)}</span>`
              )
              .join("")
          : `<span class="group-more">—</span>`;
        const extraGroups =
          displayGroups.length > 2
            ? `<span class="group-more">+${displayGroups.length - 2}</span>`
            : "";
        const diskTotal =
          user.homeBytes == null ? null : Number(user.homeBytes) + Number(user.scratchBytes || 0);
        const online = Boolean(user.online);
        const session = online && user.sessions.length ? user.sessions[0] : null;
        const avatarColors = avatarStyle(user.username);
        const protectedUser = Boolean(user.protected);
        const deleteDisabled = protectedUser || online;
        const canManage = isAdminSession();
        const deleteTitle = protectedUser
          ? "系统或保留账户不可删除"
          : online
            ? "用户仍有在线会话，需先退出登录"
            : "删除该用户及其 Home/Scratch 目录";
        const roleBadge = user.isBuiltinAdmin
          ? `<span class="role-tag is-builtin">内置管理员</span>`
          : user.isAdmin
            ? `<span class="role-tag is-admin">管理员</span>`
            : `<span class="role-tag">只读</span>`;
        const sambaAvailable = Boolean(state.users && state.users.sambaAvailable);
        const sambaEnabled = Boolean(user.sambaEnabled);
        const sambaExists = Boolean(user.sambaExists);
        const sambaTitle = sambaEnabled
          ? "Samba 账号已启用"
          : sambaExists
            ? "Samba 账号已禁用"
            : "尚未创建 Samba 账号";
        const sambaTag =
          !user.isBuiltinAdmin && sambaAvailable
            ? `<span class="samba-tag ${sambaEnabled ? "is-enabled" : sambaExists ? "is-disabled" : ""}" title="${sambaTitle}">${sambaEnabled ? "SMB 开" : sambaExists ? "SMB 关" : "无 SMB"}</span>`
            : "";
        const selfRow = Boolean(state.session && state.session.username === user.username);
        const canManageSecurity = canManage && !user.isBuiltinAdmin && !user.isSystem;
        const securityButton = canManageSecurity
          ? `<button class="row-action row-security" type="button"
               data-user-security="${escapeHtml(user.username)}"
               title="管理登录密码与 Samba 设置"
               aria-label="管理登录密码与 Samba 设置">
               <svg class="icon"><use href="#i-key"/></svg>
             </button>`
          : selfRow && !user.isBuiltinAdmin && !user.isSystem
            ? `<button class="row-action row-security" type="button"
                 data-self-security="${escapeHtml(user.username)}"
                 title="修改我的登录密码与 Samba 设置"
                 aria-label="修改我的登录密码与 Samba 设置">
                 <svg class="icon"><use href="#i-key"/></svg>
               </button>`
            : "";
        const groupsButton = protectedUser
          ? ""
          : `<button class="row-action" type="button"
               data-edit-groups="${escapeHtml(user.username)}"
               title="更改共享用户组"
               aria-label="更改共享用户组">
               <svg class="icon"><use href="#i-group"/></svg>
             </button>`;
        const actions = canManage
          ? `${securityButton}${groupsButton}${user.isBuiltinAdmin
              ? ""
              : `<button class="row-action row-admin ${user.isAdmin ? "is-admin" : ""}" type="button"
                   data-admin-user="${escapeHtml(user.username)}"
                   title="${user.isAdmin ? "收回管理员权限" : "授予管理员权限"}"
                   aria-label="${user.isAdmin ? "收回管理员权限" : "授予管理员权限"}">
                   <svg class="icon"><use href="#i-shield"/></svg>
                 </button>`}
             <button class="row-action ${deleteDisabled ? "" : "row-action-danger"}" type="button"
               data-delete-user="${escapeHtml(user.username)}"
               ${deleteDisabled ? "disabled" : ""}
               title="${escapeHtml(deleteTitle)}"
               aria-label="${escapeHtml(deleteTitle)}">
               <svg class="icon"><use href="#${protectedUser ? "i-lock" : "i-trash"}"/></svg>
             </button>`
          : securityButton || `<span class="row-readonly">只读</span>`;
        return `
          <tr data-uid="${user.uid}">
            <td>
              <div class="user-cell">
                <div class="avatar avatar-md" style="${avatarColors}">${escapeHtml(user.username.charAt(0))}</div>
                <div class="user-cell-copy">
                  <strong>${escapeHtml(user.fullName || user.username)}${user.isSystem ? ' <span class="system-account-tag">SYS</span>' : ""} ${roleBadge}${sambaTag ? ` ${sambaTag}` : ""} <span class="user-status-dot ${online ? "is-online" : ""}"></span></strong>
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
            <td class="row-action-cell">${actions}</td>
          </tr>`;
      })
      .join("");
  }

  function renderGroups() {
    const container = $("#groupList");
    if (!container || !state.users) return;
    const preferred = state.users.defaultGroup;
    const groups = (state.users.groups || []).filter(
      (group) => group.name === preferred || !group.isPrivate
    );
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
        const action = group.isSystem || !isAdminSession()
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

  function sharedGroupOptions() {
    const groups = (state.users && state.users.groups) || [];
    const preferred = state.users && state.users.defaultGroup;
    return groups.filter(
      (group) => group.name === preferred || (!group.isSystem && !group.isPrivate)
    );
  }

  function populateGroupSelect() {
    const select = $("#newUserGroup");
    if (!select || !state.users) return;
    const preferred = state.users.defaultGroup;
    const available = sharedGroupOptions();
    const previous = select.value;
    select.innerHTML = available.length
      ? available
          .map(
            (group) =>
              `<option value="${escapeHtml(group.name)}">${escapeHtml(group.name)} · GID ${group.gid}</option>`
          )
          .join("")
      : `<option value="">没有可用的共享用户组</option>`;
    if (preferred && available.some((group) => group.name === preferred)) {
      select.value = preferred;
    } else if (previous && available.some((group) => group.name === previous)) {
      select.value = previous;
    }
  }

  /* ------------------------------------------------------------- add user UI */
  async function openAddUserModal() {
    if (!requireAdmin()) return;
    const form = $("#addUserForm");
    const result = $("#userCreatedResult");
    form.reset();
    form.hidden = false;
    result.hidden = true;
    $("#addUserError").hidden = true;
    const sambaBox = $("#newUserSamba");
    if (sambaBox) sambaBox.checked = true;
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
    const sambaBox = $("#newUserSamba");
    const payload = {
      username: String(formData.get("username") || "").trim(),
      fullName: String(formData.get("fullName") || "").trim(),
      group: String(formData.get("group") || ""),
      password: password || null,
      createSamba: sambaBox ? sambaBox.checked : true,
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
          ? "账户已创建，但部分配置未完全成功，请检查警告。"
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
    if (!requireAdmin()) return;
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
    const forceRow = $("#deleteForceRow");
    if (forceRow) {
      forceRow.hidden = false;
      const checkbox = $("#deleteForceCheckbox");
      if (checkbox) checkbox.checked = false;
    }
    $("#deleteAccountError").hidden = true;
    openModal("deleteAccountModal");
  }

  function openDeleteGroupModal(name) {
    if (!requireAdmin()) return;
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
    const forceRow = $("#deleteForceRow");
    if (forceRow) forceRow.hidden = true;
    $("#deleteAccountError").hidden = true;
    openModal("deleteAccountModal");
  }

  function openAdminRoleModal(username) {
    if (!requireAdmin()) return;
    const user = ((state.users && state.users.users) || []).find(
      (item) => item.username === username
    );
    if (!user || user.isBuiltinAdmin) return;
    const granting = !user.isAdmin;
    state.adminTarget = { username: user.username, isAdmin: granting };
    setText("#adminRoleTitle", granting ? "授予管理员权限" : "收回管理员权限");
    setText(
      "#adminRoleDescription",
      granting
        ? "授予后，该账户可管理用户与用户组、终止进程、执行电源操作并配置远端节点。"
        : "收回后，该账户仅能查看信息，所有修改操作会立即被服务器拒绝。"
    );
    $("#adminRoleTarget").innerHTML = `
      <div class="kill-target-glyph">${escapeHtml(String(user.username).charAt(0).toUpperCase())}</div>
      <div class="kill-target-copy">
        <strong>${escapeHtml(user.username)}</strong>
        <span>UID ${user.uid} · 当前${user.isAdmin ? "为管理员" : "为只读账户"}</span>
      </div>`;
    $("#adminRoleNote").textContent = granting
      ? "内置管理员始终保留权限；系统账户的管理员权限可随时收回。"
      : "该账户正在使用的网页会话会立刻降为只读，无需等待重新登录。";
    $("#adminRoleError").hidden = true;
    const button = $("#confirmAdminRoleBtn");
    button.className = `button ${granting ? "button-primary" : "button-danger"}`;
    button.innerHTML = `<svg class="icon"><use href="#i-shield"/></svg>${granting ? "授予管理员" : "收回权限"}`;
    openModal("adminRoleModal");
  }

  function openUserGroupsModal(username) {
    if (!requireAdmin()) return;
    const user = ((state.users && state.users.users) || []).find(
      (item) => item.username === username
    );
    if (!user || user.protected || user.isSystem) return;
    const options = sharedGroupOptions();
    state.groupTarget = { username: user.username };
    $("#userGroupsTarget").innerHTML = `
      <div class="kill-target-glyph">${escapeHtml(String(user.username).charAt(0).toUpperCase())}</div>
      <div class="kill-target-copy">
        <strong>${escapeHtml(user.username)}</strong>
        <span>UID ${user.uid} · 主组 ${escapeHtml(user.primaryGroup || "-")}</span>
      </div>`;
    const current = new Set(user.groups || []);
    const list = $("#userGroupsList");
    list.innerHTML = options.length
      ? options
          .map((group) => {
            const checked = current.has(group.name) ? " checked" : "";
            const isPrimary = user.primaryGroup === group.name;
            const locked = isPrimary ? ' disabled data-primary="true"' : "";
            return `<label class="group-check-item">
              <input type="checkbox" value="${escapeHtml(group.name)}"${checked}${locked}>
              <span>${escapeHtml(group.name)}${isPrimary ? ' <em class="group-primary-tag">主组</em>' : ""}</span>
              <small>GID ${group.gid} · ${group.memberCount} 人</small>
            </label>`;
          })
          .join("")
      : `<div class="empty-state"><svg class="icon"><use href="#i-group"/></svg>没有可设置的共享用户组</div>`;
    $("#userGroupsError").hidden = true;
    openModal("userGroupsModal");
  }

  function applyUserSambaLinksLoginState() {
    const target = state.adminSecurityTarget || {};
    const available = Boolean(target.sambaAvailable);
    const checkbox = $("#userSambaLinksLogin");
    const option = $("#userSambaLinkOption");
    if (option) option.hidden = !available;
    if (!checkbox) return;
    checkbox.disabled = !available;
    if (!available) checkbox.checked = false;
    const linked = available && checkbox.checked;
    const fields = $("#userSambaPasswordFields");
    if (fields) fields.hidden = linked;
    ["#userSambaPassword", "#userSambaPasswordConfirm"].forEach((selector) => {
      const input = $(selector);
      if (!input) return;
      input.disabled = !available || linked;
      if (linked) input.value = "";
    });
  }

  function openUserSecurityModal(username) {
    if (!requireAdmin()) return;
    const user = ((state.users && state.users.users) || []).find(
      (item) => item.username === username
    );
    if (!user || user.isBuiltinAdmin || user.isSystem) return;
    const sambaAvailable = Boolean(state.users && state.users.sambaAvailable);
    const sambaExists = Boolean(user.sambaExists);
    const sambaEnabled = Boolean(user.sambaEnabled);
    state.adminSecurityTarget = {
      username: user.username,
      sambaAvailable,
      sambaExists,
      sambaEnabled,
    };
    const form = $("#userSecurityForm");
    form.reset();
    $("#userSecurityError").hidden = true;
    $("#userLoginPassword").disabled = false;
    $("#userLoginPasswordConfirm").disabled = false;
    $("#userSecurityTarget").innerHTML = `
      <div class="kill-target-glyph">${escapeHtml(String(user.username).charAt(0).toUpperCase())}</div>
      <div class="kill-target-copy">
        <strong>${escapeHtml(user.username)}</strong>
        <span>UID ${user.uid} · ${escapeHtml(user.fullName || user.username)} · ${escapeHtml(user.shell || "-")}</span>
      </div>`;
    const badge = $("#userSecuritySambaBadge");
    if (badge) {
      badge.textContent = !sambaAvailable
        ? "不可用"
        : sambaEnabled
          ? "已启用"
          : sambaExists
            ? "已禁用"
            : "未创建";
      badge.className = `samba-badge ${
        sambaEnabled
          ? "is-enabled"
          : sambaExists
            ? "is-disabled"
            : sambaAvailable
              ? ""
              : "is-unavailable"
      }`;
    }
    const toggle = $("#userSecuritySambaEnabled");
    if (toggle) {
      toggle.checked = sambaExists ? sambaEnabled : true;
      toggle.disabled = !sambaAvailable;
    }
    applyUserSambaLinksLoginState();
    setText(
      "#userSecuritySambaHint",
      !sambaAvailable
        ? "未检测到 Samba，无法管理 SMB 账号。"
        : sambaExists
          ? sambaEnabled
            ? "当前 Samba 账号已启用。关闭开关可禁止该账号使用文件共享。"
            : "当前 Samba 账号已禁用。打开开关可重新启用，或设置新的 Samba 密码。"
          : "当前未创建 Samba 账号。填写 Samba 密码并保持开关打开即可创建，也可直接勾选与登录密码一致。"
    );
    setText(
      "#userSecuritySambaToggleLabel",
      sambaExists ? "启用 Samba 账号（文件共享登录）" : "创建并启用 Samba 账号"
    );
    openModal("userSecurityModal");
  }

  async function submitUserSecurity(event) {
    event.preventDefault();
    const target = state.adminSecurityTarget;
    if (!target) return;
    const button = $("#saveUserSecurityBtn");
    const errorBox = $("#userSecurityError");
    errorBox.hidden = true;
    const loginPassword = $("#userLoginPassword").value;
    const loginConfirm = $("#userLoginPasswordConfirm").value;
    const linkChecked = target.sambaAvailable && Boolean($("#userSambaLinksLogin").checked);
    const linkLogin = linkChecked && Boolean(loginPassword);
    const sambaPassword = linkChecked ? "" : $("#userSambaPassword").value;
    const sambaConfirm = linkChecked ? "" : $("#userSambaPasswordConfirm").value;
    const sambaEnabled = $("#userSecuritySambaEnabled").checked;
    const payload = { username: target.username };
    if (loginPassword || loginConfirm) {
      if (loginPassword !== loginConfirm) {
        showFormError(errorBox, "两次输入的新登录密码不一致");
        return;
      }
      if (loginPassword.length < 8) {
        showFormError(errorBox, "新登录密码至少需要 8 个字符");
        return;
      }
      payload.password = loginPassword;
    }
    if (target.sambaAvailable) {
      if (linkLogin) {
        if (!target.sambaExists && !sambaEnabled) {
          showFormError(errorBox, "创建 Samba 账号时需要保持开关启用");
          return;
        }
        payload.sambaUseLoginPassword = true;
        payload.sambaEnabled = target.sambaExists ? sambaEnabled : true;
      } else if (linkChecked) {
        if (!target.sambaExists) {
          if (sambaEnabled) {
            showFormError(
              errorBox,
              "创建 Samba 账号时需要填写新登录密码，或取消勾选后单独设置 Samba 密码"
            );
            return;
          }
        } else if (sambaEnabled !== target.sambaEnabled) {
          payload.sambaEnabled = sambaEnabled;
        }
      } else {
        if (sambaPassword || sambaConfirm) {
          if (sambaPassword !== sambaConfirm) {
            showFormError(errorBox, "两次输入的新 Samba 密码不一致");
            return;
          }
          payload.sambaPassword = sambaPassword;
        }
        if (!target.sambaExists) {
          if (payload.sambaPassword) {
            if (!sambaEnabled) {
              showFormError(errorBox, "创建 Samba 账号时需要保持开关启用");
              return;
            }
            payload.sambaEnabled = true;
          }
        } else if (payload.sambaPassword || sambaEnabled !== target.sambaEnabled) {
          payload.sambaEnabled = sambaEnabled;
        }
      }
    }
    if (
      !payload.password &&
      !payload.sambaPassword &&
      !payload.sambaUseLoginPassword &&
      payload.sambaEnabled === undefined
    ) {
      showFormError(errorBox, "请至少填写一项需要修改的设置");
      return;
    }
    const original = button.innerHTML;
    button.disabled = true;
    button.classList.add("is-loading");
    button.innerHTML = `<span class="spinner"></span>保存中...`;
    try {
      const result = await api("/api/users/security", {
        method: "POST",
        body: payload,
      });
      closeModal("userSecurityModal");
      state.adminSecurityTarget = null;
      if (result.requiresLogin) {
        showToast(
          "账户设置已更新",
          result.message || "登录密码已更新，请重新登录",
          "success",
          2400
        );
        window.setTimeout(() => window.location.replace("/login"), 1000);
        return;
      }
      showToast("账户设置已更新", result.message || "设置已保存", "success", 4200);
      await ensureUsers(true).catch(() => {});
      loadAudit(true);
    } catch (error) {
      if (error.data && error.data.requiresLogin) {
        showToast("部分设置已生效", "登录密码已更新，请重新登录", "warning", 2600);
        window.setTimeout(() => window.location.replace("/login"), 1000);
        return;
      }
      showFormError(errorBox, error.message);
    } finally {
      button.disabled = false;
      button.classList.remove("is-loading");
      button.innerHTML = original;
    }
  }

  async function submitUserGroups(event) {
    event.preventDefault();
    const target = state.groupTarget;
    if (!target) return;
    const button = $("#confirmUserGroupsBtn");
    const errorBox = $("#userGroupsError");
    errorBox.hidden = true;
    const groups = $$("#userGroupsList input[type=checkbox]")
      .filter((input) => input.checked || input.dataset.primary === "true")
      .map((input) => input.value);
    const original = button.innerHTML;
    button.disabled = true;
    button.classList.add("is-loading");
    button.innerHTML = `<span class="spinner"></span>正在保存...`;
    try {
      const result = await api("/api/users/groups", {
        method: "POST",
        body: { username: target.username, groups },
      });
      closeModal("userGroupsModal");
      state.groupTarget = null;
      showToast("用户组已更新", result.message, "success", 4200);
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

  async function submitAdminRole() {
    const target = state.adminTarget;
    if (!target) return;
    const button = $("#confirmAdminRoleBtn");
    const errorBox = $("#adminRoleError");
    errorBox.hidden = true;
    const original = button.innerHTML;
    button.disabled = true;
    button.classList.add("is-loading");
    button.innerHTML = `<span class="spinner"></span>正在保存...`;
    try {
      const result = await api("/api/users/admin", {
        method: "POST",
        body: { username: target.username, isAdmin: target.isAdmin },
      });
      closeModal("adminRoleModal");
      state.adminTarget = null;
      showToast("权限已更新", result.message, "success", 4200);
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
      const forceBox = $("#deleteForceCheckbox");
      const force = isUser && Boolean(forceBox && forceBox.checked);
      const result = await api(isUser ? "/api/users/delete" : "/api/groups/delete", {
        method: "POST",
        body: isUser ? { username: target.name, force } : { name: target.name },
      });
      closeModal("deleteAccountModal");
      state.deleteTarget = null;
      const terminated = result.deleted ? result.deleted.terminatedProcesses || 0 : 0;
      const deletedMessage = `${target.name} 已删除${
        terminated ? `，已终止 ${terminated} 个进程` : ""
      }`;
      showToast(
        result.partial ? "删除完成（含警告）" : "删除成功",
        result.partial ? (result.warnings || []).join("；") : deletedMessage,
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
    if (!requireAdmin()) return;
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
        <span>${escapeHtml(meta.detail)} · 操作人 ${escapeHtml((state.session && state.session.username) || "admin")}</span>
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
    if (!requireAdmin()) return;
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
    const syncCheckbox = $("#syncSambaPassword");
    const syncSamba =
      Boolean(syncCheckbox && syncCheckbox.checked) &&
      !(state.session && state.session.isBuiltinAdmin);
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
      const result = await api("/api/auth/password", {
        method: "POST",
        body: { currentPassword, newPassword, syncSamba },
      });
      closeModal("passwordModal");
      state.selfSecurity = null;
      showToast(
        "登录密码已更新",
        result.message || "所有会话已失效，即将返回登录页",
        "success",
        2400
      );
      window.setTimeout(() => window.location.replace("/login"), 1000);
    } catch (error) {
      if (error.data && error.data.requiresLogin) {
        closeModal("passwordModal");
        state.selfSecurity = null;
        showToast(
          "登录密码已更新",
          error.message || "Samba 密码同步失败，请重新登录",
          "warning",
          3000
        );
        window.setTimeout(() => window.location.replace("/login"), 1400);
        return;
      }
      showFormError(errorBox, error.message);
    } finally {
      button.disabled = false;
      button.classList.remove("is-loading");
      button.innerHTML = original;
    }
  }

  async function submitSamba(event) {
    event.preventDefault();
    const button = $("#saveSambaBtn");
    const errorBox = $("#sambaError");
    if (errorBox) errorBox.hidden = true;
    const security = state.selfSecurity || {};
    if (!security.sambaAvailable) {
      showFormError(errorBox, "未安装 Samba，无法管理 SMB 账号");
      return;
    }
    const currentPassword = $("#sambaCurrentPassword").value;
    const sambaEnabled = $("#selfSambaEnabled").checked;
    const sameAsLogin = Boolean($("#selfSambaSameAsLogin").checked);
    const sambaPassword = sameAsLogin ? "" : $("#sambaPassword").value;
    const sambaConfirm = sameAsLogin ? "" : $("#sambaPasswordConfirm").value;
    if (!currentPassword) {
      showFormError(errorBox, "请输入当前登录密码");
      return;
    }
    if (!sameAsLogin && sambaPassword !== sambaConfirm) {
      showFormError(errorBox, "两次输入的新 Samba 密码不一致");
      return;
    }
    const effectiveSambaPassword = sameAsLogin ? currentPassword : sambaPassword;
    const exists = Boolean(security.sambaExists);
    const enabled = Boolean(security.sambaEnabled);
    if (!exists && !effectiveSambaPassword) {
      showFormError(errorBox, "当前未创建 Samba 账号，请填写 Samba 密码或勾选与登录密码一致");
      return;
    }
    if (!exists && !sambaEnabled) {
      showFormError(errorBox, "尚未创建 Samba 账号，请保持开关启用并设置 Samba 密码");
      return;
    }
    if (exists && sambaEnabled === enabled && !effectiveSambaPassword) {
      showFormError(errorBox, "Samba 设置没有变化");
      return;
    }
    const original = button.innerHTML;
    button.disabled = true;
    button.classList.add("is-loading");
    button.innerHTML = `<span class="spinner"></span>保存中...`;
    try {
      const result = await api("/api/account/samba", {
        method: "POST",
        body: {
          currentPassword,
          sambaEnabled,
          sambaPassword: sameAsLogin ? null : sambaPassword || null,
          useLoginPassword: sameAsLogin,
        },
      });
      closeModal("passwordModal");
      state.selfSecurity = null;
      showToast("Samba 设置已更新", result.message || "设置已保存", "success", 4200);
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
    if (!requireAdmin()) return;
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
    const tempTone = thermalLevel(hottestTemperature(state.metrics || {}));
    drawSpark("cpuSpark", history.map((item) => Number(item.cpu)), palette.cpu);
    drawSpark("memSpark", history.map((item) => Number(item.memory)), palette.mem);
    drawSpark("gpuSpark", history.map((item) => Number(item.gpu)), palette.gpu);
    drawSpark("tempSpark", history.map((item) => Number(item.cpuTemp)), palette.temp[tempTone] || palette.temp.cool);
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

  /* -------------------------------------------------------------- help docs */
  async function loadDocs(notify = false) {
    if (state.docsPromise) return state.docsPromise;
    state.docsPromise = api("/api/docs")
      .then((result) => {
        state.docs = result.data || { docs: [] };
        state.docsLoadedAt = Date.now();
        renderDocs();
        if (notify) {
          const count = Array.isArray(state.docs.docs) ? state.docs.docs.length : 0;
          showToast("文档列表已刷新", `共 ${count} 份帮助文档`, "success", 2400);
        }
        return state.docs;
      })
      .catch((error) => {
        if (error.status !== 401) {
          renderDocsError(error.message);
          if (notify) showToast("读取文档失败", error.message, "error");
        }
        throw error;
      })
      .finally(() => {
        state.docsPromise = null;
      });
    return state.docsPromise;
  }

  function renderDocs() {
    const docs = state.docs && Array.isArray(state.docs.docs) ? state.docs.docs : [];
    const list = $("#docsList");
    setText("#docCount", docs.length);
    const status = $("#docsStatus");
    if (status) {
      status.className = docs.length ? "status-chip status-chip-green" : "status-chip";
      status.textContent = docs.length ? `${docs.length} 份文档` : "暂无文档";
    }
    if (!list) return;
    if (!docs.length) {
      list.innerHTML = `
        <div class="docs-empty">
          <svg class="icon"><use href="#i-book"/></svg>
          <strong>暂无帮助文档</strong>
          <span>请将文档放入服务器的 docs 目录后点击刷新列表。</span>
        </div>`;
      return;
    }
    list.innerHTML = docs.map((doc) => {
      const name = String(doc.name || "");
      const safeName = escapeHtml(name);
      const encodedName = encodeURIComponent(name);
      const extension = String(doc.extension || "").toLowerCase();
      const viewButton = doc.viewable
        ? `<a class="button button-primary button-small" href="/api/docs/file?name=${encodedName}&amp;inline=1" target="_blank" rel="noopener">
             <svg class="icon"><use href="#i-book"/></svg>查看
           </a>`
        : "";
      const downloadButton = `<a class="button button-ghost button-small" href="/api/docs/file?name=${encodedName}&amp;download=1" download="${safeName}">
           <svg class="icon"><use href="#i-download"/></svg>下载
         </a>`;
      return `
        <article class="doc-row">
          <div class="doc-icon"><svg class="icon"><use href="#i-book"/></svg></div>
          <div class="doc-copy">
            <strong title="${safeName}">${safeName}</strong>
            <div class="doc-meta">
              <span class="doc-badge">${escapeHtml(extension || "file")}</span>
              <span>${escapeHtml(formatBytes(doc.size))}</span>
              <span>更新于 ${escapeHtml(formatDateTime(doc.modified))}</span>
              <span>${doc.viewable ? "支持在线查看" : "请下载后查看"}</span>
            </div>
          </div>
          <div class="doc-actions">${viewButton}${downloadButton}</div>
        </article>`;
    }).join("");
  }

  function renderDocsError(message) {
    setText("#docCount", "--");
    const status = $("#docsStatus");
    if (status) {
      status.className = "status-chip status-chip-danger";
      status.textContent = "读取失败";
    }
    const list = $("#docsList");
    if (!list) return;
    list.innerHTML = `
      <div class="docs-empty">
        <svg class="icon"><use href="#i-alert"/></svg>
        <strong>读取文档失败</strong>
        <span>${escapeHtml(message || "请稍后重试")}</span>
      </div>`;
  }

  /* -------------------------------------------------------------- navigation */
  function applyPageFromHash() {
    const hash = (window.location.hash || "").replace("#", "");
    setPage(
      ["users", "power", "remotes", "jobs", "docs"].includes(hash) ? hash : "overview",
      false
    );
  }

  function setPage(page, updateHash = true) {
    const target = ["users", "power", "remotes", "jobs", "docs"].includes(page)
      ? page
      : "overview";
    state.currentPage = target;
    $$(".nav-item[data-page]").forEach((button) => {
      button.classList.toggle("is-active", button.dataset.page === target);
    });
    const overview = $("#overviewPage");
    const users = $("#usersPage");
    const power = $("#powerPage");
    const remotes = $("#remotesPage");
    const jobs = $("#jobsPage");
    const docs = $("#docsPage");
    if (overview) overview.hidden = target !== "overview";
    if (users) users.hidden = target !== "users";
    if (power) power.hidden = target !== "power";
    if (remotes) remotes.hidden = target !== "remotes";
    if (jobs) jobs.hidden = target !== "jobs";
    if (docs) docs.hidden = target !== "docs";
    const titles = {
      overview: "系统总览",
      users: "用户与权限",
      remotes: "远端节点",
      jobs: "任务队列",
      docs: "帮助文档",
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
    } else if (target === "remotes") {
      loadRemotePage();
    } else if (target === "jobs") {
      loadSlurm();
    } else if (target === "docs") {
      loadDocs().catch(() => {});
    } else {
      loadSlurm();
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

  function applySelfSambaLinkState() {
    const security = state.selfSecurity || {};
    const available = Boolean(security.sambaAvailable);
    const checkbox = $("#selfSambaSameAsLogin");
    if (!checkbox) return;
    checkbox.disabled = !available;
    if (!available) checkbox.checked = false;
    const linked = available && checkbox.checked;
    const fields = $("#selfSambaPasswordFields");
    if (fields) fields.hidden = linked;
    ["#sambaPassword", "#sambaPasswordConfirm"].forEach((selector) => {
      const input = $(selector);
      if (!input) return;
      input.disabled = !available || linked;
      if (linked) input.value = "";
    });
  }

  function applySelfSyncSambaOption() {
    const security = state.selfSecurity || {};
    const available = Boolean(security.sambaAvailable);
    const exists = Boolean(security.sambaExists);
    const enabled = Boolean(security.sambaEnabled);
    const row = $("#syncSambaPasswordRow");
    const visible = available && exists;
    if (row) row.hidden = !visible;
    const checkbox = $("#syncSambaPassword");
    if (checkbox && !visible) checkbox.checked = false;
    if (visible) {
      setText(
        "#syncSambaPasswordHint",
        enabled
          ? "更新登录密码时，将 Samba 密码一并设为相同的新密码；Samba 账号启用状态保持不变。"
          : "更新登录密码时，将 Samba 密码一并设为相同的新密码；Samba 账号仍保持禁用。"
      );
    }
  }

  function applySelfSecurity() {
    const security = state.selfSecurity || {};
    const available = Boolean(security.sambaAvailable);
    const exists = Boolean(security.sambaExists);
    const enabled = Boolean(security.sambaEnabled);
    const badge = $("#selfSambaBadge");
    if (badge) {
      badge.textContent = !available
        ? "不可用"
        : enabled
          ? "已启用"
          : exists
            ? "已禁用"
            : "未创建";
      badge.className = `samba-badge ${
        enabled
          ? "is-enabled"
          : exists
            ? "is-disabled"
            : available
              ? ""
              : "is-unavailable"
      }`;
    }
    const toggle = $("#selfSambaEnabled");
    if (toggle) {
      toggle.checked = exists ? enabled : true;
      toggle.disabled = !available;
    }
    const currentInput = $("#sambaCurrentPassword");
    if (currentInput) currentInput.disabled = !available;
    applySelfSambaLinkState();
    applySelfSyncSambaOption();
    const saveButton = $("#saveSambaBtn");
    if (saveButton) saveButton.disabled = !available;
    setText(
      "#selfSambaToggleLabel",
      exists ? "启用 Samba 账号（文件共享登录）" : "创建并启用 Samba 账号"
    );
    setText(
      "#selfSambaHint",
      !available
        ? "未检测到 Samba，无法管理 SMB 账号。"
        : exists
          ? enabled
            ? "当前 Samba 账号已启用，可通过文件共享客户端使用该账号登录。"
            : "当前 Samba 账号已禁用，打开开关即可重新启用。"
          : "当前未创建 Samba 账号，填写 Samba 密码或勾选与登录密码一致并保持开关打开即可创建。"
    );
  }

  async function openPasswordModal() {
    if (!state.session) return;
    const builtin = Boolean(state.session.isBuiltinAdmin);
    setText("#passwordModalTitle", "账户安全");
    setText(
      "#passwordModalDescription",
      builtin
        ? "修改内置管理员的登录密码。"
        : "管理当前账户的登录密码与 Samba 文件共享设置。"
    );
    const sambaSection = $("#selfSambaSection");
    if (sambaSection) sambaSection.hidden = builtin;
    const recovery = $("#recoveryNote");
    if (recovery) recovery.hidden = !builtin;
    const form = $("#passwordForm");
    if (form) form.reset();
    const errorBox = $("#passwordError");
    if (errorBox) errorBox.hidden = true;
    const syncRow = $("#syncSambaPasswordRow");
    if (syncRow) syncRow.hidden = true;
    updatePasswordStrength();
    if (builtin) {
      state.selfSecurity = null;
      openModal("passwordModal");
      return;
    }
    const sambaForm = $("#sambaForm");
    if (sambaForm) sambaForm.reset();
    const sambaError = $("#sambaError");
    if (sambaError) sambaError.hidden = true;
    const selfSame = $("#selfSambaSameAsLogin");
    if (selfSame) {
      selfSame.checked = true;
      selfSame.disabled = true;
    }
    const selfFields = $("#selfSambaPasswordFields");
    if (selfFields) selfFields.hidden = false;
    ["#sambaCurrentPassword", "#sambaPassword", "#sambaPasswordConfirm"].forEach((selector) => {
      const input = $(selector);
      if (input) input.disabled = true;
    });
    state.selfSecurity = null;
    const badge = $("#selfSambaBadge");
    if (badge) {
      badge.textContent = "读取中";
      badge.className = "samba-badge is-unavailable";
    }
    setText("#selfSambaHint", "正在读取 Samba 状态...");
    openModal("passwordModal");
    try {
      const result = await api("/api/account/security");
      state.selfSecurity = result.data || {};
      applySelfSecurity();
    } catch (error) {
      setText("#selfSambaHint", "无法读取 Samba 状态");
      showFormError($("#sambaError"), error.message);
    }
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

    $("#refreshJobsBtn").addEventListener("click", () => loadSlurm(true, true));
    $("#refreshDocsBtn").addEventListener("click", () => loadDocs(true).catch(() => {}));
    $("#slurmSearch").addEventListener("input", (event) => {
      state.slurmSearch = event.target.value;
      renderSlurmJobs();
    });
    $("#slurmTableBody").addEventListener("click", (event) => {
      const button = event.target.closest("[data-cancel-job]");
      if (!button || button.disabled) return;
      const jobs = state.slurm && Array.isArray(state.slurm.jobs) ? state.slurm.jobs : [];
      const job = jobs.find((item) => String(item.id) === String(button.dataset.cancelJob));
      if (job) openCancelJobModal(job);
    });
    $("#confirmCancelJobBtn").addEventListener("click", submitCancelJob);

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
      const userSecurityButton = event.target.closest("[data-user-security]");
      if (userSecurityButton) {
        openUserSecurityModal(userSecurityButton.dataset.userSecurity);
        return;
      }
      const selfSecurityButton = event.target.closest("[data-self-security]");
      if (selfSecurityButton) {
        openPasswordModal();
        return;
      }
      const groupsButton = event.target.closest("[data-edit-groups]");
      if (groupsButton) {
        openUserGroupsModal(groupsButton.dataset.editGroups);
        return;
      }
      const adminButton = event.target.closest("[data-admin-user]");
      if (adminButton) {
        openAdminRoleModal(adminButton.dataset.adminUser);
        return;
      }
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
    $("#confirmAdminRoleBtn").addEventListener("click", submitAdminRole);
    $("#userGroupsForm").addEventListener("submit", submitUserGroups);
    $("#userSecurityForm").addEventListener("submit", submitUserSecurity);
    $("#passwordForm").addEventListener("submit", submitPassword);
    $("#sambaForm").addEventListener("submit", submitSamba);
    $("#selfSambaSameAsLogin").addEventListener("change", applySelfSambaLinkState);
    $("#userSambaLinksLogin").addEventListener("change", applyUserSambaLinksLoginState);
    $("#newPassword").addEventListener("input", updatePasswordStrength);
    $("#userSearch").addEventListener("input", renderUsers);
    $("#showSystemUsers").addEventListener("change", renderUsers);
    $("#refreshUsageBtn").addEventListener("click", refreshUsage);

    $("#manageRemotesBtn").addEventListener("click", () => {
      window.location.hash = "remotes";
    });
    $("#addRemoteBtn").addEventListener("click", () => openRemoteModal(null));
    $("#refreshRemotesBtn").addEventListener("click", () => loadRemotePage(true));
    $("#remoteForm").addEventListener("submit", submitRemote);
    $("#remoteTestBtn").addEventListener("click", testRemoteFromModal);
    $("#remoteTokenGenBtn").addEventListener("click", async () => {
      const token = generateRemoteToken();
      $("#remoteToken").value = token;
      const copied = await copyText(token);
      showToast(
        "令牌已生成",
        copied ? "已复制到剪贴板，请配置到 B 服务器的 --token" : "请手动复制并配置到 B 服务器的 --token",
        copied ? "success" : "warning",
        5200
      );
    });
    $("#computeToggle").addEventListener("change", (event) => {
      setRemoteCompute(event.target.checked);
    });
    $("#remoteComputeSwitch").addEventListener("change", (event) => {
      setRemoteCompute(event.target.checked);
    });
    $("#remoteNetWaitSave").addEventListener("click", setRemoteNetWait);
    $("#remoteNetWait").addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        setRemoteNetWait();
      }
    });
    $("#confirmRemoteDeleteBtn").addEventListener("click", submitRemoteDelete);
    $("#remoteList").addEventListener("click", (event) => {
      const testButton = event.target.closest("[data-remote-test]");
      if (testButton) {
        testRemoteById(testButton.dataset.remoteTest, testButton);
        return;
      }
      const editButton = event.target.closest("[data-remote-edit]");
      if (editButton) {
        const server = findRemote(editButton.dataset.remoteEdit);
        if (server) openRemoteModal(server);
        return;
      }
      const deleteButton = event.target.closest("[data-remote-delete]");
      if (deleteButton) {
        const server = findRemote(deleteButton.dataset.remoteDelete);
        if (server) openRemoteDelete(server);
      }
    });
    $("#remoteList").addEventListener("change", (event) => {
      const input = event.target.closest("[data-remote-enable]");
      if (!input) return;
      toggleRemoteEnabled(input.dataset.remoteEnable, input.checked, input);
    });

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
        if (state.currentPage === "jobs" || state.currentPage === "overview") {
          loadSlurm().catch(() => {});
        }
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

  function formatPower(value) {
    const watts = Number(value);
    if (!Number.isFinite(watts) || watts < 0) return "--";
    if (watts >= 1000) return `${(watts / 1000).toFixed(2)} kW`;
    return `${Math.round(watts)} W`;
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