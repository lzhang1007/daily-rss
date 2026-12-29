(function () {
  "use strict";

  var READ_KEY = "daily_rss_read_v1";
  var THEME_KEY = "daily_rss_theme";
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

  function initFeedInteractions() {
    var cards = Array.prototype.slice.call(document.querySelectorAll(".card[data-id]"));
    var categoryButtons = Array.prototype.slice.call(
      document.querySelectorAll("[data-category-filter]")
    );
    var searchInput = document.getElementById("search-input");
    var hideReadBtn = document.getElementById("hide-read-toggle");
    var highlightOnlyBtn = document.getElementById("highlight-only-toggle");
    var visibleCountEl = document.getElementById("visible-count");
    var unreadCountEl = document.getElementById("unread-count");
    var filterEmptyEl = document.getElementById("filter-empty");

    var readList = loadReadIds();
    var readSet = new Set(readList);
    var activeCategory = "";
    var searchQuery = "";
    var hideRead = false;
    var highlightOnly = false;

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

    function applyFilters() {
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

      if (visibleCountEl) {
        visibleCountEl.textContent = "SHOW " + visibleCount;
      }
      if (unreadCountEl) {
        unreadCountEl.textContent = "UNREAD " + unreadTotal;
      }
      if (filterEmptyEl && cards.length > 0) {
        filterEmptyEl.hidden = visibleCount > 0;
      }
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

    if (highlightOnlyBtn) {
      highlightOnlyBtn.addEventListener("click", function () {
        highlightOnly = !highlightOnly;
        highlightOnlyBtn.classList.toggle("is-active", highlightOnly);
        highlightOnlyBtn.setAttribute("aria-pressed", highlightOnly ? "true" : "false");
        applyFilters();
      });
    }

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
