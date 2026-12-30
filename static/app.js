(function () {
  "use strict";

  var READ_KEY = "daily_rss_read_v1";
  var THEME_KEY = "daily_rss_theme";
  var TRANSLATE_KEY = "daily_rss_translate";
  var MAX_READ_IDS = 2000;

  function loadReadIds() {
    try {
      var raw = localStorage.getItem(READ_KEY);
      if (!raw) return [];
      var parsed = JSON.parse(raw);
      return Array.isArray(parsed) ? parsed : [];
    } catch (e) {
      return [];
    }
  }

  function saveReadIds(list) {
    try {
      var trimmed = list.length > MAX_READ_IDS ? list.slice(list.length - MAX_READ_IDS) : list;
      localStorage.setItem(READ_KEY, JSON.stringify(trimmed));
    } catch (e) {}
  }

  function isSafeUrl(url) {
    return typeof url === "string" && /^https?:\/\//i.test(url.trim());
  }

  function getEffectiveTheme() {
    var attr = document.documentElement.getAttribute("data-theme");
    if (attr === "light" || attr === "dark") return attr;
    if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
      return "dark";
    }
    return "light";
  }

  function initThemeToggle() {
    var btn = document.getElementById("theme-toggle");
    if (!btn) return;
    btn.addEventListener("click", function () {
      var next = getEffectiveTheme() === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try {
        localStorage.setItem(THEME_KEY, next);
      } catch (e) {}
    });
  }

  function initArchiveSelect() {
    var select = document.getElementById("archive-select");
    if (!select) return;
    select.addEventListener("change", function () {
      if (select.value) {
        window.location.href = select.value;
      }
    });
  }

  function createEl(tag, cls, text) {
    var el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function initFeedInteractions() {
    var feedListEl = document.getElementById("feed-list");
    var globalResultsEl = document.getElementById("global-search-results");
    var cards = Array.prototype.slice.call(document.querySelectorAll("#feed-list .card[data-id]"));
    var sections = Array.prototype.slice.call(document.querySelectorAll("#feed-list .category-section"));
    var categoryButtons = Array.prototype.slice.call(
      document.querySelectorAll("[data-category-filter]")
    );
    var searchInput = document.getElementById("search-input");
    var hideReadBtn = document.getElementById("hide-read-toggle");
    var highlightOnlyBtn = document.getElementById("highlight-only-toggle");
    var translateBtn = document.getElementById("translate-toggle");
    var globalSearchBtn = document.getElementById("global-search-toggle");
    var visibleCountEl = document.getElementById("visible-count");
    var unreadCountEl = document.getElementById("unread-count");
    var scopeLabelEl = document.getElementById("scope-label");
    var filterEmptyEl = document.getElementById("filter-empty");
    var rootPrefix = (document.body && document.body.getAttribute("data-root-prefix")) || "";

    var readList = loadReadIds();
    var readSet = new Set(readList);
    var activeCategory = "";
    var searchQuery = "";
    var hideRead = false;
    var highlightOnly = false;
    var showZh = true;
    try {
      var savedLang = localStorage.getItem(TRANSLATE_KEY);
      if (savedLang === "orig") showZh = false;
    } catch (e) {}

    function applyLanguagePreference() {
      if (translateBtn) {
        translateBtn.classList.toggle("is-active", showZh);
        translateBtn.setAttribute("aria-pressed", showZh ? "true" : "false");
        translateBtn.textContent = showZh ? "中译开" : "原文";
      }
      cards.forEach(function (card) {
        var box = card.querySelector(".bilingual-box");
        if (!box) return;
        var titleEl = card.querySelector(".card-title[data-zh]");
        if (titleEl) {
          titleEl.textContent = showZh
            ? titleEl.getAttribute("data-zh")
            : titleEl.getAttribute("data-orig");
        }
        var sumEl = card.querySelector(".card-summary-text[data-zh]");
        if (sumEl) {
          var targetSum = showZh
            ? sumEl.getAttribute("data-zh")
            : sumEl.getAttribute("data-orig");
          sumEl.textContent = targetSum || sumEl.getAttribute("data-zh");
        }
        var labelEl = box.querySelector(".bilingual-toggle-label");
        if (labelEl) {
          labelEl.textContent = showZh ? "查看英文原文" : "查看中文翻译";
        }
        var altTitleEl = box.querySelector(".bilingual-title");
        if (altTitleEl) {
          altTitleEl.textContent = showZh
            ? box.getAttribute("data-alt-orig")
            : box.getAttribute("data-alt-zh");
        }
        var altSumEl = box.querySelector(".bilingual-summary");
        if (altSumEl) {
          altSumEl.textContent = showZh
            ? box.getAttribute("data-alt-orig-sum")
            : box.getAttribute("data-alt-zh-sum");
        }
      });
    }
    var globalMode = false;
    var searchIndexCache = null;
    var searchIndexLoading = false;

    function syncCardState(card) {
      var id = card.getAttribute("data-id");
      var isRead = readSet.has(id);
      card.classList.toggle("is-read", isRead);
      var btn = card.querySelector("[data-read-toggle]");
      if (btn) {
        btn.setAttribute("aria-pressed", isRead ? "true" : "false");
        btn.textContent = isRead ? "✓ 已读" : "标记已读";
      }
    }

    function setRead(id, isRead) {
      if (!id) return;
      var changed = false;
      if (isRead && !readSet.has(id)) {
        readSet.add(id);
        readList.push(id);
        changed = true;
      } else if (!isRead && readSet.has(id)) {
        readSet.delete(id);
        readList = readList.filter(function (x) {
          return x !== id;
        });
        changed = true;
      }
      if (changed) {
        saveReadIds(readList);
      }
    }

    function renderGlobalResults() {
      if (!globalResultsEl) return;
      while (globalResultsEl.firstChild) {
        globalResultsEl.removeChild(globalResultsEl.firstChild);
      }

      if (searchIndexLoading) {
        var loading = createEl("div", "empty-state");
        loading.appendChild(createEl("p", "empty-title", "正在加载近 30 天归档…"));
        globalResultsEl.appendChild(loading);
        return;
      }

      if (!Array.isArray(searchIndexCache)) {
        var err = createEl("div", "empty-state");
        err.appendChild(createEl("p", "empty-title", "索引暂不可用"));
        err.appendChild(createEl("p", "empty-desc", "暂无法加载 30 天全局索引，请稍后再试。"));
        globalResultsEl.appendChild(err);
        return;
      }

      var matches = searchIndexCache.filter(function (entry) {
        var isRead = readSet.has(entry.id);
        if (activeCategory && entry.cat !== activeCategory) return false;
        if (highlightOnly && !entry.hl && !entry.ep) return false;
        if (hideRead && isRead) return false;
        if (searchQuery) {
          var blob = [entry.t, entry.ot, entry.s, entry.src, entry.cat, entry.note, entry.d]
            .join(" ")
            .toLowerCase();
          if (blob.indexOf(searchQuery) === -1) return false;
        }
        return true;
      });

      if (visibleCountEl) visibleCountEl.textContent = "显示 " + matches.length + " 篇";
      if (scopeLabelEl) scopeLabelEl.textContent = "当前：近 30 天（" + searchIndexCache.length + "）";

      if (matches.length === 0) {
        var empty = createEl("div", "empty-state");
        empty.appendChild(createEl("p", "empty-title", "未找到匹配结果"));
        empty.appendChild(createEl("p", "empty-desc", "试试更短的关键词或切换分类。"));
        globalResultsEl.appendChild(empty);
        return;
      }

      matches.slice(0, 120).forEach(function (entry, idx) {
        var card = createEl(
          "article",
          "card" + (entry.ep ? " is-editor-pick" : entry.hl ? " is-highlight" : "") + (readSet.has(entry.id) ? " is-read" : "")
        );
        card.setAttribute("data-id", entry.id);

        var meta = createEl("div", "card-meta");
        meta.appendChild(createEl("span", "card-idx", (idx + 1 < 10 ? "0" : "") + (idx + 1)));
        if (entry.ep) meta.appendChild(createEl("span", "pick-badge", "📌 主理人推荐"));
        else if (entry.hl) meta.appendChild(createEl("span", "highlight-badge", "★ 必读"));
        if (entry.ht) meta.appendChild(createEl("span", "hot-badge", "🔥 多源热议"));
        if (entry.src) meta.appendChild(createEl("span", "source-badge", entry.src));
        if (entry.cat) meta.appendChild(createEl("span", "category-label", entry.cat));
        if (entry.d) meta.appendChild(createEl("time", "", entry.d));
        card.appendChild(meta);

        var h2 = createEl("h2", "card-heading");
        if (isSafeUrl(entry.l)) {
          var a = createEl("a", "card-title", entry.t || "无标题");
          a.href = entry.l;
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.addEventListener("click", function () {
            setRead(entry.id, true);
            card.classList.add("is-read");
            var b = card.querySelector(".read-btn");
            if (b) {
              b.setAttribute("aria-pressed", "true");
              b.textContent = "✓ 已读";
            }
          });
          h2.appendChild(a);
        } else {
          h2.appendChild(createEl("span", "card-title", entry.t || "无标题"));
        }
        card.appendChild(h2);

        if (entry.ot) {
          card.appendChild(createEl("p", "card-en-title", "EN: " + entry.ot));
        }
        if (entry.note) {
          card.appendChild(createEl("p", "editor-note-box", "💬 老张点评：" + entry.note));
        }
        if (entry.s && entry.s !== entry.note) {
          card.appendChild(createEl("p", "card-summary-text", entry.s));
        }

        var actions = createEl("div", "card-actions");
        var btn = createEl("button", "read-btn", readSet.has(entry.id) ? "✓ 已读" : "标记已读");
        btn.type = "button";
        btn.setAttribute("aria-pressed", readSet.has(entry.id) ? "true" : "false");
        btn.addEventListener("click", function () {
          var next = !readSet.has(entry.id);
          setRead(entry.id, next);
          card.classList.toggle("is-read", next);
          btn.setAttribute("aria-pressed", next ? "true" : "false");
          btn.textContent = next ? "✓ 已读" : "标记已读";
        });
        actions.appendChild(btn);
        card.appendChild(actions);

        globalResultsEl.appendChild(card);
      });
    }

    function ensureSearchIndexLoaded(cb) {
      if (Array.isArray(searchIndexCache)) {
        cb();
        return;
      }
      if (searchIndexLoading) return;
      searchIndexLoading = true;
      renderGlobalResults();
      fetch(rootPrefix + "search-index.json")
        .then(function (r) {
          if (!r.ok) throw new Error("HTTP " + r.status);
          return r.json();
        })
        .then(function (data) {
          searchIndexCache = Array.isArray(data) ? data : [];
          searchIndexLoading = false;
          cb();
        })
        .catch(function () {
          searchIndexCache = null;
          searchIndexLoading = false;
          cb();
        });
    }

    function applyFilters() {
      if (globalMode && globalResultsEl) {
        if (feedListEl) feedListEl.hidden = true;
        globalResultsEl.hidden = false;
        ensureSearchIndexLoaded(renderGlobalResults);
        return;
      }

      if (feedListEl) feedListEl.hidden = false;
      if (globalResultsEl) globalResultsEl.hidden = true;
      if (scopeLabelEl) scopeLabelEl.textContent = "当前：今日";

      var visibleCount = 0;
      var unreadTotal = 0;

      cards.forEach(function (card) {
        var id = card.getAttribute("data-id");
        var cat = card.getAttribute("data-category") || "";
        var searchBlob = card.getAttribute("data-search") || "";
        var isHighlight = card.getAttribute("data-highlight") === "1";
        var isRead = readSet.has(id);

        if (!isRead) unreadTotal += 1;

        var matchCategory = !activeCategory || cat === activeCategory;
        var matchSearch = !searchQuery || searchBlob.indexOf(searchQuery) !== -1;
        var matchRead = !hideRead || !isRead;
        var matchHighlight = !highlightOnly || isHighlight;

        var show = matchCategory && matchSearch && matchRead && matchHighlight;
        card.hidden = !show;
        if (show) visibleCount += 1;
      });

      if (visibleCountEl) visibleCountEl.textContent = "显示 " + visibleCount + " 篇";
      if (unreadCountEl) unreadCountEl.textContent = "未读 " + unreadTotal + " 篇";
      sections.forEach(function (sec) {
        var secCards = sec.querySelectorAll(".card[data-id]");
        var anyVisible = false;
        for (var i = 0; i < secCards.length; i++) {
          if (!secCards[i].hidden) {
            anyVisible = true;
            break;
          }
        }
        sec.hidden = !anyVisible;
      });
      if (filterEmptyEl && cards.length > 0) filterEmptyEl.hidden = visibleCount > 0;
    }

    cards.forEach(function (card) {
      syncCardState(card);

      var link = card.querySelector("a.card-title");
      if (link) {
        link.addEventListener("click", function () {
          var id = card.getAttribute("data-id");
          setRead(id, true);
          syncCardState(card);
          applyFilters();
        });
      }

      var readBtn = card.querySelector("[data-read-toggle]");
      if (readBtn) {
        readBtn.addEventListener("click", function () {
          var id = card.getAttribute("data-id");
          var nextState = !readSet.has(id);
          setRead(id, nextState);
          syncCardState(card);
          applyFilters();
        });
      }
    });

    categoryButtons.forEach(function (btn) {
      btn.addEventListener("click", function () {
        activeCategory = btn.getAttribute("data-category-filter") || "";
        categoryButtons.forEach(function (other) {
          var active = other === btn;
          other.classList.toggle("is-active", active);
          other.setAttribute("aria-pressed", active ? "true" : "false");
        });
        applyFilters();
      });
    });

    if (searchInput) {
      var timer = null;
      searchInput.addEventListener("input", function () {
        clearTimeout(timer);
        timer = setTimeout(function () {
          searchQuery = searchInput.value.trim().toLowerCase();
          applyFilters();
        }, 80);
      });
    }

    if (globalSearchBtn && globalResultsEl) {
      globalSearchBtn.addEventListener("click", function () {
        globalMode = !globalMode;
        globalSearchBtn.classList.toggle("is-active", globalMode);
        globalSearchBtn.setAttribute("aria-pressed", globalMode ? "true" : "false");
        applyFilters();
      });
    }

    if (highlightOnlyBtn) {
      highlightOnlyBtn.addEventListener("click", function () {
        highlightOnly = !highlightOnly;
        highlightOnlyBtn.classList.toggle("is-active", highlightOnly);
        highlightOnlyBtn.setAttribute("aria-pressed", highlightOnly ? "true" : "false");
        applyFilters();
      });
    }

    if (translateBtn) {
      translateBtn.addEventListener("click", function () {
        showZh = !showZh;
        try {
          localStorage.setItem(TRANSLATE_KEY, showZh ? "zh" : "orig");
        } catch (e) {}
        applyLanguagePreference();
      });
    }

    applyLanguagePreference();

    if (hideReadBtn) {
      hideReadBtn.addEventListener("click", function () {
        hideRead = !hideRead;
        hideReadBtn.classList.toggle("is-active", hideRead);
        hideReadBtn.setAttribute("aria-pressed", hideRead ? "true" : "false");
        applyFilters();
      });
    }

    applyFilters();
  }

  initThemeToggle();
  initArchiveSelect();
  initFeedInteractions();
})();
