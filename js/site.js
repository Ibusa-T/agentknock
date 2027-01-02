(function () {
  "use strict";

  var TEXTS = {
    ja: {
      toDark: "ダークモードに切り替え",
      toLight: "ライトモードに切り替え",
      nowLight: "ライトモードにしました",
      nowDark: "ダークモードにしました",
      code: "コード",
      copied: "コピーしました",
      copyFailed: "コピーに失敗しました",
      blinkReduced: "点滅を停止中（動きを減らす設定）",
      blinkReducedStatus: "動きを減らす設定のため、灯したままにしています",
      blinkStart: "点滅を動かす",
      blinkStop: "点滅を止める",
      blinkPausedStatus: "カーソルの点滅を止めています",
      blinkOnStatus: "カーソルは 1.1 秒ごとに点滅しています",
      blinkStarted: "カーソルの点滅を動かしました",
      blinkStopped: "カーソルの点滅を止めました",
      copiedName: "{name}をコピーしました"
    },
    en: {
      toDark: "Switch to dark mode",
      toLight: "Switch to light mode",
      nowLight: "Light mode is on",
      nowDark: "Dark mode is on",
      code: "Code",
      copied: "Copied",
      copyFailed: "Could not copy",
      blinkReduced: "Blinking is off (reduced motion)",
      blinkReducedStatus: "The cursor stays lit because your device asks for reduced motion",
      blinkStart: "Start blinking",
      blinkStop: "Stop blinking",
      blinkPausedStatus: "The cursor is not blinking",
      blinkOnStatus: "The cursor blinks every 1.1 seconds",
      blinkStarted: "The cursor is blinking again",
      blinkStopped: "The cursor stopped blinking",
      copiedName: "Copied: {name}"
    },
    zh: {
      toDark: "切换到深色模式",
      toLight: "切换到浅色模式",
      nowLight: "已切换到浅色模式",
      nowDark: "已切换到深色模式",
      code: "代码",
      copied: "已复制",
      copyFailed: "复制失败",
      blinkReduced: "闪烁已停止（减弱动态效果设置）",
      blinkReducedStatus: "因设备设置为减弱动态效果，光标保持常亮",
      blinkStart: "开始闪烁",
      blinkStop: "停止闪烁",
      blinkPausedStatus: "光标闪烁已停止",
      blinkOnStatus: "光标每 1.1 秒闪烁一次",
      blinkStarted: "光标已开始闪烁",
      blinkStopped: "光标已停止闪烁",
      copiedName: "已复制：{name}"
    }
  };
  var text = TEXTS[document.documentElement.lang.slice(0, 2)] || TEXTS.ja;

  var liveRegion = document.getElementById("live-status");

  function announce(msg) {
    if (!liveRegion) return;
    liveRegion.textContent = "";
    window.setTimeout(function () {
      liveRegion.textContent = msg;
    }, 10);
  }

  /* 0a. Light / dark switch. Without a choice, the page follows the device setting. */
  var root = document.documentElement;
  var themeBtn = document.querySelector("[data-theme-toggle]");
  var lightQuery = window.matchMedia
    ? window.matchMedia("(prefers-color-scheme: light)")
    : null;

  function savedTheme() {
    try {
      return window.localStorage.getItem("wakebit-theme");
    } catch (err) {
      return null;
    }
  }

  function setTheme(theme) {
    root.setAttribute("data-theme", theme);
    if (themeBtn) {
      themeBtn.setAttribute(
        "aria-label",
        theme === "light" ? text.toDark : text.toLight
      );
    }
  }

  setTheme(root.getAttribute("data-theme") === "light" ? "light" : "dark");
  if (themeBtn) {
    themeBtn.addEventListener("click", function () {
      var next = root.getAttribute("data-theme") === "light" ? "dark" : "light";
      setTheme(next);
      try {
        window.localStorage.setItem("wakebit-theme", next);
      } catch (err) {
        /* The choice then lasts for this page only. */
      }
      announce(next === "light" ? text.nowLight : text.nowDark);
    });
  }
  if (lightQuery && lightQuery.addEventListener) {
    lightQuery.addEventListener("change", function () {
      if (!savedTheme()) setTheme(lightQuery.matches ? "light" : "dark");
    });
  }

  /* 0c. Language menu: close it with Escape or a click outside */
  var languageMenu = document.querySelector(".language-menu");
  if (languageMenu) {
    document.addEventListener("click", function (ev) {
      if (!languageMenu.contains(ev.target)) languageMenu.open = false;
    });
    languageMenu.addEventListener("keydown", function (ev) {
      if (ev.key !== "Escape" || !languageMenu.open) return;
      languageMenu.open = false;
      languageMenu.querySelector("summary").focus();
    });
  }

  /* 0b. Keep the "server is down" page ready in the browser (see sw.js) */
  /* The pages in en/ and zh/ share the one at the top, so that it covers all of them. */
  var swAddress = text === TEXTS.ja ? "sw.js" : "../sw.js";
  if ("serviceWorker" in navigator && window.location.protocol !== "file:") {
    navigator.serviceWorker.register(swAddress).catch(function () {});
  }

  /* 1. Copy buttons with Clipboard API + local file:// fallback */
  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text).catch(function () {
        return legacyCopy(text);
      });
    }
    return legacyCopy(text);
  }

  function legacyCopy(text) {
    return new Promise(function (resolve, reject) {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.select();
      try {
        var ok = document.execCommand("copy");
        document.body.removeChild(ta);
        if (ok) {
          resolve();
        } else {
          reject(new Error("copy failed"));
        }
      } catch (err) {
        document.body.removeChild(ta);
        reject(err);
      }
    });
  }

  document.querySelectorAll("[data-copy-target]").forEach(function (btn) {
    var defaultText = btn.textContent.trim();
    var resetTimer = null;

    btn.addEventListener("click", function () {
      var targetId = btn.getAttribute("data-copy-target");
      var targetEl = targetId ? document.getElementById(targetId) : null;
      if (!targetEl) return;

      var content = targetEl.textContent || "";
      var labelName = btn.getAttribute("data-copy-name") || text.code;

      copyText(content)
        .then(function () {
          btn.setAttribute("data-copied", "true");
          btn.textContent = text.copied;
          announce(text.copiedName.replace("{name}", labelName));
          if (resetTimer) window.clearTimeout(resetTimer);
          resetTimer = window.setTimeout(function () {
            btn.removeAttribute("data-copied");
            btn.textContent = defaultText;
          }, 2000);
        })
        .catch(function () {
          announce(text.copyFailed);
        });
    });
  });

  /* 2. Package manager tabs (uv / pip) with ArrowLeft / ArrowRight / Home / End */
  var allTablists = Array.prototype.slice.call(
    document.querySelectorAll('[role="tablist"][data-sync-group]')
  );

  function activatePkg(pkgValue, moveFocusGroup) {
    allTablists.forEach(function (list) {
      var tabs = Array.prototype.slice.call(list.querySelectorAll('[role="tab"]'));
      tabs.forEach(function (tab) {
        var selected = tab.getAttribute("data-pkg") === pkgValue;
        tab.setAttribute("aria-selected", selected ? "true" : "false");
        tab.setAttribute("tabindex", selected ? "0" : "-1");
        if (selected && moveFocusGroup === list) {
          tab.focus();
        }
      });
    });

    document.querySelectorAll("[data-pkg-panel]").forEach(function (panel) {
      var match = panel.getAttribute("data-pkg-panel") === pkgValue;
      panel.hidden = !match;
    });
  }

  if (allTablists.length > 0) {
    activatePkg("uv", null);

    allTablists.forEach(function (list) {
      var tabs = Array.prototype.slice.call(list.querySelectorAll('[role="tab"]'));
      tabs.forEach(function (tab, idx) {
        tab.addEventListener("click", function () {
          activatePkg(tab.getAttribute("data-pkg"), null);
        });

        tab.addEventListener("keydown", function (ev) {
          var nextIdx = null;
          if (ev.key === "ArrowRight" || ev.key === "ArrowDown") {
            nextIdx = (idx + 1) % tabs.length;
          } else if (ev.key === "ArrowLeft" || ev.key === "ArrowUp") {
            nextIdx = (idx - 1 + tabs.length) % tabs.length;
          } else if (ev.key === "Home") {
            nextIdx = 0;
          } else if (ev.key === "End") {
            nextIdx = tabs.length - 1;
          }
          if (nextIdx === null) return;
          ev.preventDefault();
          activatePkg(tabs[nextIdx].getAttribute("data-pkg"), list);
        });
      });
    });
  }

  /* 3. Top page cursor blink pause/resume toggle (respects prefers-reduced-motion) */
  var blinkBtn = document.querySelector("[data-blink-toggle]");
  var blinkStatus = document.getElementById("blink-status");
  if (blinkBtn) {
    var motionQuery = window.matchMedia
      ? window.matchMedia("(prefers-reduced-motion: reduce)")
      : null;

    function syncBlinkUI() {
      var reduced = motionQuery && motionQuery.matches;
      if (reduced) {
        document.documentElement.setAttribute("data-blink", "paused");
        blinkBtn.disabled = true;
        blinkBtn.textContent = text.blinkReduced;
        if (blinkStatus) {
          blinkStatus.textContent = text.blinkReducedStatus;
        }
        return;
      }

      blinkBtn.disabled = false;
      var paused = document.documentElement.getAttribute("data-blink") === "paused";
      blinkBtn.textContent = paused ? text.blinkStart : text.blinkStop;
      if (blinkStatus) {
        blinkStatus.textContent = paused
          ? text.blinkPausedStatus
          : text.blinkOnStatus;
      }
    }

    syncBlinkUI();
    if (motionQuery && motionQuery.addEventListener) {
      motionQuery.addEventListener("change", syncBlinkUI);
    }

    blinkBtn.addEventListener("click", function () {
      if (motionQuery && motionQuery.matches) return;
      var paused = document.documentElement.getAttribute("data-blink") === "paused";
      document.documentElement.setAttribute("data-blink", paused ? "on" : "paused");
      syncBlinkUI();
      announce(paused ? text.blinkStarted : text.blinkStopped);
    });
  }

  /* 4. Mobile doc drawers (目次 / このページの内容) */
  var triggers = Array.prototype.slice.call(
    document.querySelectorAll("[data-drawer-target]")
  );

  function closeAllDrawers(returnFocusToTrigger) {
    triggers.forEach(function (btn) {
      var id = btn.getAttribute("data-drawer-target");
      var panel = id ? document.getElementById(id) : null;
      var wasOpen = btn.getAttribute("aria-expanded") === "true";
      btn.setAttribute("aria-expanded", "false");
      if (panel) panel.classList.remove("is-open");
      if (wasOpen && returnFocusToTrigger) {
        btn.focus();
      }
    });
  }

  if (triggers.length > 0) {
    triggers.forEach(function (btn) {
      btn.addEventListener("click", function () {
        var id = btn.getAttribute("data-drawer-target");
        var panel = id ? document.getElementById(id) : null;
        if (!panel) return;
        var willOpen = btn.getAttribute("aria-expanded") !== "true";
        closeAllDrawers(false);
        if (willOpen) {
          btn.setAttribute("aria-expanded", "true");
          panel.classList.add("is-open");
        }
      });
    });

    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") {
        closeAllDrawers(true);
      }
    });

    document.addEventListener("click", function (ev) {
      var target = ev.target;
      if (!(target instanceof Element)) return;
      if (target.closest("[data-drawer-target]")) return;
      var openPanel = document.querySelector(".docs-sidebar.is-open, .docs-toc.is-open");
      if (!openPanel) return;
      if (openPanel.contains(target)) {
        if (target.closest("a")) {
          closeAllDrawers(false);
        }
        return;
      }
      closeAllDrawers(false);
    });
  }

  /* 5. Sidebar scroll continuation indicator (shown only when clipped below) */
  var docSidebar = document.getElementById("doc-sidebar");
  var scrollCue = document.getElementById("sidebar-scroll-cue");
  if (docSidebar && scrollCue) {
    function syncSidebarCue() {
      var hasOverflow = docSidebar.scrollHeight - docSidebar.clientHeight > 4;
      var atBottom = docSidebar.scrollTop + docSidebar.clientHeight >= docSidebar.scrollHeight - 4;
      scrollCue.hidden = !(hasOverflow && !atBottom);
    }
    syncSidebarCue();
    docSidebar.addEventListener("scroll", syncSidebarCue, { passive: true });
    window.addEventListener("resize", syncSidebarCue);
  }

  /* 6. Table horizontal scroll indicator (non-overflowing tables hide hint) */
  var tableBlocks = Array.prototype.slice.call(
    document.querySelectorAll(".doc-table-block")
  );
  if (tableBlocks.length > 0) {
    function syncOneTable(block) {
      var wrap = block.querySelector(".doc-table-wrap");
      var hint = block.querySelector(".table-scroll-hint");
      if (!wrap) return;
      var hasOverflowX = wrap.scrollWidth - wrap.clientWidth > 4;
      if (hint) {
        hint.classList.toggle("is-visible", hasOverflowX);
      }
      if (!hasOverflowX) {
        wrap.removeAttribute("data-more-right");
        wrap.removeAttribute("data-more-left");
        return;
      }
      var atRight = wrap.scrollLeft + wrap.clientWidth >= wrap.scrollWidth - 4;
      var atLeft = wrap.scrollLeft <= 4;
      wrap.setAttribute("data-more-right", atRight ? "false" : "true");
      wrap.setAttribute("data-more-left", atLeft ? "false" : "true");
    }

    function syncAllTables() {
      tableBlocks.forEach(syncOneTable);
    }

    syncAllTables();
    tableBlocks.forEach(function (block) {
      var wrap = block.querySelector(".doc-table-wrap");
      if (wrap) {
        wrap.addEventListener("scroll", function () { syncOneTable(block); }, { passive: true });
      }
    });
    window.addEventListener("resize", syncAllTables);
  }
})();
