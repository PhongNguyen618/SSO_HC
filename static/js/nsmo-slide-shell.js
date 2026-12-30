/* NSMO Slide Presentation Shell v1.0 (offline-first, zero innerHTML, zero external URLs)
   Canonical source: SSO-Platform-Gateway/platform/design/nsmo-slide-shell.js
   Shared by BallotVision (live.html, live_guide.html) and SSO_HC (event_slides.html). */
(function (global) {
  "use strict";

  function escapeHtml(val) {
    return String(val === null || val === undefined ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function _readStorage(key) {
    try {
      return global.localStorage ? global.localStorage.getItem(key) : null;
    } catch (e) {
      return null;
    }
  }

  function _writeStorage(key, value) {
    try {
      if (global.localStorage) global.localStorage.setItem(key, value);
    } catch (e) {
      /* ignore unavailable storage */
    }
  }

  function applyTheme(storageKey, btnId, opts) {
    const options = opts || {};
    const className = options.className || "theme-dark";
    const darkLabel = options.darkLabel || "☀️ Slide Sáng NSMO";
    const lightLabel = options.lightLabel || "🌙 Giao diện Tối";
    const mode = _readStorage(storageKey) || options.defaultMode || "light";
    const isDark = mode === "dark";
    if (document && document.body && document.body.classList) {
      document.body.classList.toggle(className, isDark);
    }
    if (btnId && document && document.getElementById) {
      const btn = document.getElementById(btnId);
      if (btn) btn.textContent = isDark ? darkLabel : lightLabel;
    }
    return isDark;
  }

  function toggleTheme(storageKey, btnId, opts) {
    const options = opts || {};
    const className = options.className || "theme-dark";
    const currentlyDark = Boolean(
      document && document.body && document.body.classList && document.body.classList.contains(className)
    );
    const nextMode = currentlyDark ? "light" : "dark";
    _writeStorage(storageKey, nextMode);
    return applyTheme(storageKey, btnId, options);
  }

  function toggleFullscreen() {
    try {
      if (!document.fullscreenElement) {
        const p = document.documentElement.requestFullscreen();
        if (p && typeof p.catch === "function") p.catch(function () {});
      } else {
        const p = document.exitFullscreen();
        if (p && typeof p.catch === "function") p.catch(function () {});
      }
    } catch (e) {
      /* Fullscreen API unavailable */
    }
  }

  function fitSlide(slideEl, innerSelector, minScale, maxScaleOverride) {
    if (!slideEl || !slideEl.querySelector) return;
    const inner = slideEl.querySelector(innerSelector || ".slide-fit");
    if (!inner) return;
    inner.style.transform = "none";
    inner.style.width = "";
    inner.style.marginLeft = "";
    const avail = slideEl.clientHeight;
    if (avail <= 0) return;
    const min = typeof minScale === "number" ? minScale : 0.36;
    const maxScale = typeof maxScaleOverride === "number" ? maxScaleOverride : 1.45;
    let s = 1;
    for (let i = 0; i < 4; i++) {
      inner.style.width = (100 / s) + "%";
      const need = inner.scrollHeight;
      if (need <= 0) break;
      const next = Math.max(min, Math.min(maxScale, (avail - 6) / need));
      if (Math.abs(next - s) < 0.01) {
        s = next;
        break;
      }
      s = next;
    }
    const applyScale = function (val) {
      if (Math.abs(val - 1) > 0.01) {
        inner.style.width = (100 / val) + "%";
        inner.style.transform = "scale(" + val + ")";
        inner.style.marginLeft = (-(100 / val - 100) / 2) + "%";
      } else {
        inner.style.width = "";
        inner.style.transform = "none";
        inner.style.marginLeft = "";
      }
    };
    applyScale(s);
    for (
      let i = 0;
      i < 8 &&
      ((inner.getBoundingClientRect && inner.getBoundingClientRect().height > avail - 4) ||
        inner.scrollHeight * s > avail - 4) &&
      s > min;
      i++
    ) {
      s = Math.max(min, s * 0.96);
      applyScale(s);
    }
  }

  function fitAllSlides(slides, innerSelector, minScale, maxScaleOverride) {
    if (!slides) return;
    const arr = Array.from(slides);
    const run = function () {
      arr.forEach(function (slide) {
        fitSlide(slide, innerSelector, minScale, maxScaleOverride);
      });
    };
    if (typeof global.requestAnimationFrame === "function") {
      global.requestAnimationFrame(run);
    } else {
      run();
    }
  }

  global.NsmoSlideShell = {
    version: "1.0.0",
    escapeHtml: escapeHtml,
    applyTheme: applyTheme,
    toggleTheme: toggleTheme,
    toggleFullscreen: toggleFullscreen,
    fitSlide: fitSlide,
    fitAllSlides: fitAllSlides,
  };
})(typeof window !== "undefined" ? window : globalThis);
