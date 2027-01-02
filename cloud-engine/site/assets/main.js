// @section: page-interactions
document.documentElement.classList.add("js-ready");
const MANIFEST_URL = "assets/versions.json";

/* ---------- toast ---------- */

const toast = document.createElement("div");
toast.className = "toast";
toast.setAttribute("role", "status");
document.body.appendChild(toast);

let toastTimer = 0;

function say(message) {
  toast.textContent = message;
  toast.dataset.show = "1";
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    toast.dataset.show = "0";
  }, 1900);
}

/* ---------- clipboard ---------- */

async function copyText(text, button) {
  if (!text || text.startsWith("__")) {
    say("地址还没就位，稍后再试");
    return;
  }

  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
    } else {
      const field = document.createElement("textarea");
      field.value = text;
      field.setAttribute("readonly", "");
      field.style.position = "fixed";
      field.style.opacity = "0";
      document.body.appendChild(field);
      field.select();
      document.execCommand("copy");
      document.body.removeChild(field);
    }
    say("已复制");
    if (button) {
      const original = button.textContent;
      button.dataset.done = "1";
      button.textContent = "已复制";
      window.setTimeout(() => {
        button.dataset.done = "0";
        button.textContent = original;
      }, 1600);
    }
  } catch (error) {
    say("复制失败，请手动选中");
  }
}

document.addEventListener("click", (event) => {
  const copyButton = event.target.closest("[data-copy]");
  if (copyButton) {
    const value = copyButton.dataset.copy;
    if (value && !value.startsWith("__")) {
      copyText(value, copyButton);
    } else {
      const anchor = document.querySelector(
        `[data-download="${copyButton.dataset.copyTarget || ""}"]`
      );
      copyText(anchor ? anchor.href : "", copyButton);
    }
    return;
  }

  const blockButton = event.target.closest("[data-copy-block]");
  if (blockButton) {
    const block = blockButton.closest(".code-card");
    const code = block ? block.querySelector("code") : null;
    if (code) copyText(code.textContent.trim(), blockButton);
  }
});

/* ---------- manifest hydration ---------- */

function formatSize(bytes) {
  if (!bytes) return "";
  if (bytes >= 1048576) return (bytes / 1048576).toFixed(1) + " MB";
  if (bytes >= 1024) return (bytes / 1024).toFixed(0) + " KB";
  return bytes + " B";
}

function applyManifest(manifest) {
  if (!manifest) return;

  const targets = {
    linux: manifest.assets?.linux,
    weights: manifest.assets?.weights,
    android: manifest.assets?.android,
    windows: manifest.assets?.windows,
    macos: manifest.assets?.macos,
  };

  Object.entries(targets).forEach(([key, asset]) => {
    if (!asset || !asset.url) return;

    document.querySelectorAll(`[data-download="${key}"]`).forEach((link) => {
      link.href = asset.url;
      link.setAttribute("download", asset.filename || "");
      link.dataset.resolved = "1";
    });

    document
      .querySelectorAll(`[data-copy="${key}"]`)
      .forEach((button) => {
        button.dataset.copy = asset.url;
      });
  });

  const linuxUrl = document.querySelector('[data-text="linux-url"]');
  if (linuxUrl && targets.linux?.url) {
    linuxUrl.textContent = shorten(targets.linux.url);
    linuxUrl.title = targets.linux.url;
  }

  const nnueUrl = document.querySelector('[data-text="nnue-url"]');
  if (nnueUrl && targets.weights?.url) {
    nnueUrl.textContent = shorten(targets.weights.url);
    nnueUrl.title = targets.weights.url;
  }

  const code = document.querySelector(".code-card code");
  if (code && targets.linux?.url && targets.weights?.url) {
    code.textContent = [
      `curl -L -o pikafish "${targets.linux.url}" && chmod +x pikafish`,
      `curl -L -o pikafish.nnue "${targets.weights.url}"      # 必须与引擎同版本`,
      `./pikafish <<< $'uci\\nposition startpos\\ngo depth 18\\nquit'`,
    ].join("\n");
  }
}

function shorten(url) {
  try {
    const parsed = new URL(url, window.location.href);
    const tail = parsed.pathname.split("/").filter(Boolean).pop() || "";
    return tail.length > 42 ? tail.slice(0, 39) + "…" : tail || url;
  } catch (error) {
    return url;
  }
}

/* ---------- liveness probe ---------- */

function setProbe(key, state, meta) {
  const row = document.querySelector(`[data-probe="${key}"]`);
  if (!row) return;
  const stateEl = row.querySelector('[data-role="state"]');
  const metaEl = row.querySelector('[data-role="meta"]');
  if (stateEl) {
    stateEl.dataset.state = state;
    stateEl.textContent =
      state === "ok" ? "可达" : state === "bad" ? "异常" : "待定";
  }
  if (metaEl && meta) metaEl.textContent = meta;
}

async function probe(key, url) {
  if (!url || url.startsWith("__")) {
    setProbe(key, "pending", "尚未绑定地址");
    return;
  }

  const started = performance.now();
  const bust = url.includes("?") ? "&_=" : "?_=";

  try {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), 8000);
    const response = await fetch(`${url}${bust}${Date.now()}`, {
      method: "GET",
      headers: { Range: "bytes=0-0" },
      cache: "no-store",
      signal: controller.signal,
    });
    window.clearTimeout(timer);

    const ms = Math.round(performance.now() - started);
    if (response.ok || response.status === 206) {
      const range = response.headers.get("content-range") || "";
      const total = range.split("/").pop();
      const size = Number(total) || Number(response.headers.get("content-length"));
      setProbe(
        key,
        "ok",
        `${response.status} · ${ms} ms${size ? " · " + formatSize(size) : ""}`
      );
    } else {
      setProbe(key, "bad", `HTTP ${response.status} · ${ms} ms`);
    }
  } catch (error) {
    setProbe(key, "bad", error.name === "AbortError" ? "超时 8s" : "请求失败");
  }
}

async function runProbes(manifest) {
  const jobs = [
    probe("engine", manifest?.assets?.linux?.url),
    probe("weights", manifest?.assets?.weights?.url),
    probe("manifest", MANIFEST_URL),
  ];
  await Promise.allSettled(jobs);
}

/* ---------- boot ---------- */

async function boot() {
  let manifest = null;
  try {
    const response = await fetch(`${MANIFEST_URL}?_=${Date.now()}`, {
      cache: "no-store",
    });
    if (response.ok) manifest = await response.json();
  } catch (error) {
    manifest = null;
  }

  applyManifest(manifest);
  runProbes(manifest);
}

boot();
