const MAX_MEMO_LEN = 50;
const POLL_INTERVAL_MS = 2000;

const els = {
  deviceMeta: document.getElementById("device-meta"),
  connBadge: document.getElementById("connection-badge"),
  connText: document.getElementById("connection-text"),
  memoDisplayText: document.getElementById("memo-display-text"),
  memoUpdated: document.getElementById("memo-updated"),
  memoForm: document.getElementById("memo-form"),
  memoInput: document.getElementById("memo-input"),
  charCounter: document.getElementById("char-counter"),
  saveBtn: document.getElementById("save-btn"),
  clearBtn: document.getElementById("clear-btn"),
  memoFeedback: document.getElementById("memo-feedback"),
  hwTimestamp: document.getElementById("hw-timestamp"),
  cpuPercent: document.getElementById("cpu-percent"),
  cpuBar: document.getElementById("cpu-bar"),
  cpuDetail: document.getElementById("cpu-detail"),
  tempValue: document.getElementById("temp-value"),
  tempBar: document.getElementById("temp-bar"),
  tempDetail: document.getElementById("temp-detail"),
  memPercent: document.getElementById("mem-percent"),
  memBar: document.getElementById("mem-bar"),
  memDetail: document.getElementById("mem-detail"),
  diskPercent: document.getElementById("disk-percent"),
  diskBar: document.getElementById("disk-bar"),
  diskDetail: document.getElementById("disk-detail"),
};

let lastMemoSignature = null;
let feedbackTimer = null;

function formatBytes(bytes) {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const idx = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
  const val = bytes / Math.pow(1024, idx);
  return `${val.toFixed(idx >= 3 ? 1 : 0)} ${units[idx]}`;
}

function formatUptime(seconds) {
  if (seconds === null || seconds === undefined) return "";
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  const mins = Math.floor((seconds % 3600) / 60);
  const parts = [];
  if (days > 0) parts.push(`${days}일`);
  if (hours > 0 || days > 0) parts.push(`${hours}시간`);
  parts.push(`${mins}분`);
  return `가동 ${parts.join(" ")}`;
}

function setBarState(barEl, percent, warnAt = 70, dangerAt = 88) {
  const clamped = Math.max(0, Math.min(100, percent || 0));
  barEl.style.width = `${clamped}%`;
  barEl.classList.remove("warn", "danger");
  if (clamped >= dangerAt) {
    barEl.classList.add("danger");
  } else if (clamped >= warnAt) {
    barEl.classList.add("warn");
  }
}

function updateCounter() {
  const len = Array.from(els.memoInput.value).length;
  els.charCounter.textContent = `${len} / ${MAX_MEMO_LEN}`;
  els.charCounter.classList.toggle("limit", len >= MAX_MEMO_LEN);
}

function showFeedback(message, isError = false) {
  if (feedbackTimer) clearTimeout(feedbackTimer);
  els.memoFeedback.textContent = message;
  els.memoFeedback.classList.toggle("error", isError);
  if (message) {
    feedbackTimer = setTimeout(() => {
      els.memoFeedback.textContent = "";
    }, 3000);
  }
}

function renderMemo(memo) {
  if (!memo) return;
  const sig = `${memo.text || ""}::${memo.updated_at || ""}`;
  const text = memo.text || "";

  if (text.length > 0) {
    els.memoDisplayText.textContent = text;
    els.memoDisplayText.classList.remove("empty");
    els.memoUpdated.textContent = memo.updated_at ? `최근 수정: ${memo.updated_at}` : "";
  } else {
    els.memoDisplayText.textContent = "등록된 메모가 없습니다.";
    els.memoDisplayText.classList.add("empty");
    els.memoUpdated.textContent = "";
  }

  // 입력창에 포커스가 없을 때만 원격 메모 값으로 입력창 동기화
  if (lastMemoSignature !== sig && document.activeElement !== els.memoInput) {
    els.memoInput.value = text;
    updateCounter();
  }
  lastMemoSignature = sig;
}

function renderHardware(hw) {
  if (!hw) return;
  const uptimeText = formatUptime(hw.uptime_seconds);
  els.deviceMeta.textContent = [hw.hostname, hw.model, uptimeText].filter(Boolean).join(" · ");
  els.hwTimestamp.textContent = hw.timestamp || "";

  // CPU
  const cpuPct = hw.cpu?.percent ?? 0;
  els.cpuPercent.textContent = `${cpuPct.toFixed(1)}%`;
  setBarState(els.cpuBar, cpuPct);
  const loadStr = Array.isArray(hw.cpu?.load_avg) ? hw.cpu.load_avg.join(" / ") : "--";
  els.cpuDetail.textContent = `${hw.cpu?.cores ?? 1}코어 · Load ${loadStr}`;

  // CPU 온도
  const temp = hw.cpu?.temperature_c;
  if (temp !== null && temp !== undefined) {
    els.tempValue.textContent = `${temp.toFixed(1)}°C`;
    // 30°C ~ 85°C 구간을 0~100% 게이지로 매핑
    const tempPct = ((temp - 25) / 60) * 100;
    setBarState(els.tempBar, tempPct, 55, 75);
    els.tempDetail.textContent = temp >= 75 ? "고온 주의" : temp >= 60 ? "다소 높음" : "정상 범위";
  } else {
    els.tempValue.textContent = "N/A";
    setBarState(els.tempBar, 0);
    els.tempDetail.textContent = "온도 센서 미지원 환경";
  }

  // 메모리
  const memPct = hw.memory?.percent ?? 0;
  els.memPercent.textContent = `${memPct.toFixed(1)}%`;
  setBarState(els.memBar, memPct);
  els.memDetail.textContent = `${formatBytes(hw.memory?.used_bytes)} / ${formatBytes(hw.memory?.total_bytes)}`;

  // 디스크
  const diskPct = hw.disk?.percent ?? 0;
  els.diskPercent.textContent = `${diskPct.toFixed(1)}%`;
  setBarState(els.diskBar, diskPct, 75, 90);
  els.diskDetail.textContent = `${formatBytes(hw.disk?.used_bytes)} / ${formatBytes(hw.disk?.total_bytes)} (여유 ${formatBytes(hw.disk?.free_bytes)})`;
}

async function fetchStats() {
  try {
    const res = await fetch("/api/stats", { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    renderHardware(data.hardware);
    renderMemo(data.memo);
    els.connBadge.classList.remove("offline");
    els.connText.textContent = "실시간 모니터링";
  } catch (_err) {
    els.connBadge.classList.add("offline");
    els.connText.textContent = "연결 끊김";
  }
}

async function saveMemo(text) {
  const charLen = Array.from(text).length;
  if (charLen > MAX_MEMO_LEN) {
    showFeedback(`메모는 ${MAX_MEMO_LEN}자 이내로 입력해주세요. (현재 ${charLen}자)`, true);
    return;
  }

  els.saveBtn.disabled = true;
  els.clearBtn.disabled = true;
  try {
    const res = await fetch("/api/memo", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
    });
    const payload = await res.json();
    if (!res.ok) {
      throw new Error(payload.error || "저장에 실패했습니다.");
    }
    lastMemoSignature = null;
    renderMemo(payload);
    els.memoInput.value = payload.text;
    updateCounter();
    showFeedback(payload.text ? "메모가 업데이트되었습니다." : "메모를 비웠습니다.");
  } catch (err) {
    showFeedback(err.message || "메모 저장 중 오류가 발생했습니다.", true);
  } finally {
    els.saveBtn.disabled = false;
    els.clearBtn.disabled = false;
  }
}

els.memoInput.addEventListener("input", () => {
  const chars = Array.from(els.memoInput.value);
  if (chars.length > MAX_MEMO_LEN) {
    els.memoInput.value = chars.slice(0, MAX_MEMO_LEN).join("");
  }
  updateCounter();
});

els.memoForm.addEventListener("submit", (e) => {
  e.preventDefault();
  saveMemo(els.memoInput.value.trim());
});

els.clearBtn.addEventListener("click", () => {
  saveMemo("");
});

updateCounter();
fetchStats();
setInterval(fetchStats, POLL_INTERVAL_MS);
