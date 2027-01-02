(function () {
  "use strict";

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
        theme === "light" ? "ダークモードに切り替え" : "ライトモードに切り替え"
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
      announce(next === "light" ? "ライトモードにしました" : "ダークモードにしました");
    });
  }
  if (lightQuery && lightQuery.addEventListener) {
    lightQuery.addEventListener("change", function () {
      if (!savedTheme()) setTheme(lightQuery.matches ? "light" : "dark");
    });
  }

  /* 0b. Keep the "server is down" page ready in the browser (see sw.js) */
  if ("serviceWorker" in navigator && window.location.protocol !== "file:") {
    navigator.serviceWorker.register("sw.js").catch(function () {});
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

      var text = targetEl.textContent || "";
      var labelName = btn.getAttribute("data-copy-name") || "コード";

      copyText(text)
        .then(function () {
          btn.setAttribute("data-copied", "true");
          btn.textContent = "コピーしました";
          announce(labelName + "をコピーしました");
          if (resetTimer) window.clearTimeout(resetTimer);
          resetTimer = window.setTimeout(function () {
            btn.removeAttribute("data-copied");
            btn.textContent = defaultText;
          }, 2000);
        })
        .catch(function () {
          announce("コピーに失敗しました");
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
        blinkBtn.textContent = "点滅を停止中（動きを減らす設定）";
        if (blinkStatus) {
          blinkStatus.textContent = "動きを減らす設定のため、灯したままにしています";
        }
        return;
      }

      blinkBtn.disabled = false;
      var paused = document.documentElement.getAttribute("data-blink") === "paused";
      blinkBtn.textContent = paused ? "点滅を動かす" : "点滅を止める";
      if (blinkStatus) {
        blinkStatus.textContent = paused
          ? "カーソルの点滅を止めています"
          : "カーソルは 1.1 秒ごとに点滅しています";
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
      announce(paused ? "カーソルの点滅を動かしました" : "カーソルの点滅を止めました");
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
