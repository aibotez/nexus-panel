(() => {
  "use strict";

  const $ = (selector) => document.querySelector(selector);
  const form = $("#loginForm");
  const usernameInput = $("#username");
  const passwordInput = $("#password");
  const button = $("#loginButton");
  const errorBox = $("#loginError");
  const errorText = $("#loginErrorText");
  let submitting = false;

  document.addEventListener("DOMContentLoaded", init);

  async function init() {
    try {
      const response = await fetch("/api/auth/session", {
        credentials: "same-origin",
        cache: "no-store",
      });
      if (response.ok) {
        const data = await response.json();
        if (data.authenticated) {
          window.location.replace("/");
          return;
        }
      }
    } catch (error) {
      // the panel can still be usable while telemetry initializes
    }

    checkHealth();
    window.setInterval(checkHealth, 15000);

    form.addEventListener("submit", submit);
    $("#passwordToggle").addEventListener("click", togglePassword);
    [usernameInput, passwordInput].forEach((input) => {
      input.addEventListener("input", hideError);
    });

    if (usernameInput.value.trim()) {
      passwordInput.focus();
    } else {
      usernameInput.focus();
    }
  }

  async function checkHealth() {
    const label = $("#serverState");
    if (!label) return;
    try {
      const response = await fetch("/api/health", { cache: "no-store" });
      const data = await response.json();
      if (response.ok && data.ok) {
        label.textContent = "在线";
        label.classList.add("is-online");
        label.classList.remove("is-offline");
      } else {
        throw new Error("unhealthy");
      }
    } catch (error) {
      label.textContent = "不可达";
      label.classList.add("is-offline");
      label.classList.remove("is-online");
    }
  }

  function togglePassword() {
    const toggle = $("#passwordToggle");
    const visible = passwordInput.type === "text";
    passwordInput.type = visible ? "password" : "text";
    toggle.setAttribute("aria-label", visible ? "显示密码" : "隐藏密码");
    toggle.classList.toggle("is-visible", !visible);
    passwordInput.focus({ preventScroll: true });
  }

  async function submit(event) {
    event.preventDefault();
    if (submitting) return;
    hideError();

    const username = usernameInput.value.trim();
    const password = passwordInput.value;
    if (!username) {
      showError("请输入管理员账号");
      usernameInput.focus();
      return;
    }
    if (!password) {
      showError("请输入登录密码");
      passwordInput.focus();
      return;
    }

    setLoading(true);
    try {
      const response = await fetch("/api/auth/login", {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ username, password }),
      });
      let data = null;
      try {
        data = await response.json();
      } catch (error) {
        data = null;
      }
      if (!response.ok || !data || data.ok === false) {
        const message =
          response.status === 429
            ? (data && data.error) || "登录尝试过多，请稍后重试"
            : (data && data.error) || "账号或密码错误";
        showError(message);
        passwordInput.select();
        setLoading(false);
        return;
      }
      button.classList.add("is-success");
      setText($("#loginButton .button-label"), "验证通过，正在进入...");
      window.setTimeout(() => window.location.replace("/"), 260);
    } catch (error) {
      showError("无法连接服务器，请检查网络或服务状态");
      setLoading(false);
    }
  }

  function setLoading(loading) {
    submitting = loading;
    button.disabled = loading;
    button.classList.toggle("is-loading", loading);
    const label = $("#loginButton .button-label");
    const spinner = $("#loginButton .button-spinner");
    if (label) label.hidden = loading;
    if (spinner) spinner.hidden = !loading;
  }

  function showError(message) {
    errorText.textContent = message;
    errorBox.hidden = false;
    form.classList.add("has-error");
    errorBox.animate(
      [
        { transform: "translateX(0)" },
        { transform: "translateX(-4px)" },
        { transform: "translateX(4px)" },
        { transform: "translateX(0)" },
      ],
      { duration: 240, easing: "ease-out" }
    );
  }

  function hideError() {
    errorBox.hidden = true;
    form.classList.remove("has-error");
  }

  function setText(element, value) {
    if (element) element.textContent = value;
  }
})();