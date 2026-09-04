// ---------- Theme ----------
function initTheme() {
  const saved = localStorage.getItem('quiz_theme') || 'dark';
  if (saved === 'light') document.body.classList.add('light');
  updateThemeButtons();
}
function toggleTheme() {
  document.body.classList.toggle('light');
  localStorage.setItem('quiz_theme', document.body.classList.contains('light') ? 'light' : 'dark');
  updateThemeButtons();
}
function updateThemeButtons() {
  const isLight = document.body.classList.contains('light');
  document.querySelectorAll('.theme-btn').forEach(b => b.textContent = isLight ? 'Dark' : 'Light');
}

// ---------- Sound ----------
let audioCtx = null;
function isMuted() { return localStorage.getItem('quiz_muted') === '1'; }
function toggleMute() {
  localStorage.setItem('quiz_muted', isMuted() ? '0' : '1');
  updateMuteButtons();
}
function updateMuteButtons() {
  document.querySelectorAll('.mute-btn').forEach(b => b.textContent = isMuted() ? 'Sound: Off' : 'Sound: On');
}
function beep(freq, duration, type, vol) {
  if (isMuted()) return;
  try {
    audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    const osc = audioCtx.createOscillator();
    const gain = audioCtx.createGain();
    osc.type = type || 'sine';
    osc.frequency.value = freq;
    gain.gain.value = vol == null ? 0.15 : vol;
    osc.connect(gain);
    gain.connect(audioCtx.destination);
    osc.start();
    osc.stop(audioCtx.currentTime + (duration || 150) / 1000);
  } catch (e) { /* ignore autoplay restrictions */ }
}
function soundTick() { beep(880, 70, 'square', 0.06); }
function soundSubmit() { beep(600, 90, 'sine', 0.12); }
function soundReveal() { beep(660, 120, 'sine', 0.15); setTimeout(() => beep(880, 150, 'sine', 0.15), 130); }
function soundFanfare() { [523, 659, 784, 1046].forEach((f, i) => setTimeout(() => beep(f, 220, 'triangle', 0.2), i * 170)); }

// ---------- Toasts ----------
function showToast(message, type) {
  let wrap = document.getElementById('toastWrap');
  if (!wrap) {
    wrap = document.createElement('div');
    wrap.id = 'toastWrap';
    wrap.className = 'fixed top-4 right-4 z-50 flex flex-col gap-2 items-end';
    document.body.appendChild(wrap);
  }
  const colors = { success: 'bg-emerald-600', error: 'bg-red-600', info: 'bg-indigo-600' };
  const el = document.createElement('div');
  el.className = `toast ${colors[type] || colors.info} text-white px-4 py-3 rounded-xl shadow-lg font-medium max-w-sm`;
  el.textContent = message;
  wrap.appendChild(el);
  setTimeout(() => {
    el.style.transition = 'opacity .3s';
    el.style.opacity = '0';
    setTimeout(() => el.remove(), 300);
  }, 3500);
}

// ---------- LaTeX (KaTeX) ----------
// Renders $...$, $$...$$, \(...\) and \[...\] inside the given element(s).
// Question/option text goes through escapeHtml() before this runs, so raw
// LaTeX source (including backslashes) survives untouched for KaTeX to read.
function renderMath(el) {
  if (!el || typeof renderMathInElement !== 'function') return;
  try {
    renderMathInElement(el, {
      delimiters: [
        { left: '$$', right: '$$', display: true },
        { left: '\\[', right: '\\]', display: true },
        { left: '$', right: '$', display: false },
        { left: '\\(', right: '\\)', display: false },
      ],
      throwOnError: false,
    });
  } catch (e) { /* malformed LaTeX in a question shouldn't break the page */ }
}

// ---------- Confetti ----------
function celebrate() {
  if (typeof confetti === 'function') {
    confetti({ particleCount: 150, spread: 80, origin: { y: 0.6 } });
    setTimeout(() => confetti({ particleCount: 100, spread: 100, origin: { y: 0.5 } }), 300);
  }
}

document.addEventListener('DOMContentLoaded', () => {
  initTheme();
  updateMuteButtons();
});
