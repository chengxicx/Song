/*
 * Home book listing page script (extracted from book/tablelisting.html
 * so it is a cacheable, content-hashed static file instead of ~19KB of
 * inline script re-sent in every dynamic HTML response).
 *
 * Configuration comes from window.LUTE_BOOK_LISTING, set by a tiny inline
 * bootstrap in the template.
 */
var _luteBookListingCfg = window.LUTE_BOOK_LISTING || {
  status: 'active',
  isArchived: false,
  currentLanguageId: 0,
  initialSearch: ''
};

  /* The book listing. */
  var book_listing_table;
  function setTagFilter(tag) {
    currentTagFilter = tag || "";
    const pill = document.getElementById('activeTagFilter');
    const nameSpan = document.getElementById('activeTagName');
    const headerLabel = document.getElementById('tagsHeaderLabel');
    if (currentTagFilter) {
      if (nameSpan) nameSpan.textContent = currentTagFilter;
      if (pill) pill.style.display = 'inline-block';
      if (headerLabel) headerLabel.style.display = 'none';
    } else {
      if (pill) pill.style.display = 'none';
      if (headerLabel) headerLabel.style.display = '';
    }
    if (book_listing_table) {
      book_listing_table.draw();
    }
  }

  function setNewWordFilter(filter) {
    currentNewWordFilter = filter || "";
    const pill = document.getElementById('activeNewWordFilter');
    const nameSpan = document.getElementById('activeNewWordName');
    const headerLabel = document.getElementById('newWordHeaderLabel');
    if (currentNewWordFilter) {
      if (nameSpan) nameSpan.textContent = currentNewWordFilter;
      if (pill) pill.style.display = 'inline-block';
      if (headerLabel) headerLabel.style.display = 'none';
    } else {
      if (pill) pill.style.display = 'none';
      if (headerLabel) headerLabel.style.display = '';
    }
    if (book_listing_table) {
      book_listing_table.draw();
    }
  }

  function setTypeFilter(btype) {
    currentTypeFilter = btype || "";
    const pill = document.getElementById('activeTypeFilter');
    const nameSpan = document.getElementById('activeTypeName');
    const headerLabel = document.getElementById('typeHeaderLabel');
    // The icon/text toggle is hidden while the filter pill shows, so
    // both fit on one line in the narrow Type column.
    const toggle = document.getElementById('typeDisplayToggle');
    if (currentTypeFilter) {
      const m = BOOK_TYPE_META[currentTypeFilter];
      if (nameSpan) nameSpan.textContent = (m && m.short) || currentTypeFilter;
      if (pill) pill.style.display = 'inline-block';
      if (headerLabel) headerLabel.style.display = 'none';
      if (toggle) toggle.style.display = 'none';
    } else {
      if (pill) pill.style.display = 'none';
      if (headerLabel) headerLabel.style.display = '';
      if (toggle) toggle.style.display = '';
    }
    if (book_listing_table) {
      book_listing_table.draw();
    }
    apply_book_type_width();
  }

  let setup_book_datatable = function(initial_search) {
    // Backend state saves are debounced: DataTables fires stateSaveCallback
    // several times around init (defaults, then restored state) and again
    // per change; each burst collapses into one POST carrying the final
    // state.  localStorage keeps the instant per-browser fallback.
    var _saveTimer = null;
    var _pendingStateJson = null;
    // Natural sort for the title column: episode numbers compare
    // numerically, so "2." sorts before "10." (same as the series page).
    var natural_collator = new Intl.Collator([], { numeric: true, sensitivity: 'base' });
    $.fn.dataTable.ext.type.order['natural-asc'] = function (a, b) {
      return natural_collator.compare(String(a), String(b));
    };
    $.fn.dataTable.ext.type.order['natural-desc'] = function (a, b) {
      return natural_collator.compare(String(b), String(a));
    };
    var _book_table_options = {
      layout: {
        topStart: [
          function() {
            return $('#defaultLanguageSelect');
          }
        ],
        topEnd: 'search',
        bottomStart: [
          'pageLength',
          {
            info: {
              callback: function (s, start, end, max, total, result) {
                return `${start} ${I18N.t('to')} ${end} ${I18N.t('of')} ${max}`;
              }
            }
          }
        ],
        bottomEnd: 'paging'
      },
      responsive: false,
      scrollX: true,
      autoWidth: false,
      select: false,
      lengthMenu: [ 10, 25, 50, 100 ],
      pageLength: 25,
      paging: true,
      info: true,
      searching: true,
      processing: true,
      serverSide: true,
      stickyHeader: false,
      // Default sort: Last read (column 9 = LastOpenedDate), newest first.
      // (Column 0 is the Type icon column.)
      order: [[9, 'desc']],
      stateSave: true,
      stateDuration: 0,
      stateSaveCallback: function(settings, data) {
        // The saved state holds column visibility/order by index, so it
        // only matches one column layout: bump this whenever a column is
        // added, removed or reordered.  Otherwise a returning visitor
        // gets the old layout's visibility applied to the wrong columns.
        // (v7 = the AI Explain column added between Tags and Progress.)
        data.version = 7;
        var stateJson = JSON.stringify(data);
        // Always save to localStorage as instant fallback.
        localStorage.setItem('booklisting_datatables_state', stateJson);
        // Debounce the backend save so a burst of stateSaveCallback calls
        // (init + redraws) becomes a single POST with the final state.
        _pendingStateJson = stateJson;
        if (_saveTimer) clearTimeout(_saveTimer);
        _saveTimer = setTimeout(function() {
          _saveTimer = null;
          var payload = _pendingStateJson;
          try {
            $.ajax({
              url: '/settings/datatables_state/save',
              method: 'POST',
              contentType: 'application/json',
              data: JSON.stringify({ key: 'booklisting', value: payload }),
              xhrFields: { withCredentials: true }
            }).fail(function() { /* swallow, localStorage already has it */ });
          } catch(e) {}
        }, 1000);
      },
      stateLoadCallback: function(settings, callback) {
        // Always prefer the local snapshot (synchronous, always reflects
        // the most recent actions in this browser).  The server copy is
        // only used as a fallback when there is no local state, so that
        // a stale server state can't resurrect a column the user hid.
        var saved = localStorage.getItem('booklisting_datatables_state');
        if (saved) {
          try {
            var ld = JSON.parse(saved);
            if (ld && ld.version === 7) {
              callback(ld);
              return;
            }
          } catch (err) { /* ignore malformed state */ }
        }
        // No local state — try the server as a fallback.
        $.ajax({
          url: '/settings/datatables_state/load/booklisting',
          method: 'GET',
          dataType: 'json',
          success: function(resp) {
            if (resp && resp.value) {
              try {
                var sd = JSON.parse(resp.value);
                if (sd && sd.version === 7) {
                  localStorage.setItem('booklisting_datatables_state', resp.value);
                  callback(sd);
                  return;
                }
              } catch (err) { /* ignore malformed state */ }
            }
            callback(null);
          },
          error: function() {
            callback(null);
          }
        });
      },
      search: { search: initial_search },
      columns: [
        { name: "BookType", className: "col-type", width: "6%", data: "BookType", searchable: false, render: render_book_type },
        { name: "BkTitle", className: "col-title", width: "18%", data: "BkTitle", type: "natural", render: render_book_title },
        { name: "LgName", className: "col-lang", width: "7%", data: "LgName" },
        { name: "TagList", className: "col-tags", width: "12%", data: "TagList", render: render_tag_list },
        { name: "AiExplainPercent", className: "col-aiexplain", width: "9%", data: "AiExplainPercent", searchable: false, render: render_ai_explain },
        { name: "ProgressPercent", className: "col-progress", width: "9%", data: "ProgressPercent", searchable: false, render: render_book_progress },
        { name: "WordCount", className: "col-words", width: "8%", data: "WordCount" },
        { name: "UnknownPercent", className: "col-status", width: "9%", data: "UnknownPercent", searchable: false, render: render_book_stats_graph_placeholder },
        { name: "NewWordPercent", className: "col-newword", width: "9%", data: "NewWordPercent", searchable: false, orderable: true, render: render_new_word_placeholder },
        { name: "LastOpenedDate", className: "col-lastread", width: "8%", data: "LastOpenedDate", searchable: false, render: render_last_opened_date },
        { name: "Actions", className: "col-actions", width: "5%", data: null, searchable: false, orderable: false, render: render_book_actions },
      ],
      createdRow: function(row, data, dataIndex) {
        if (data['SeriesTag']) {
          row.classList.add('series-row');
        }
      },
      // Load all visible rows' stats in a single batched request instead
      // of one /book/table_stats/<id> request per row. This dramatically
      // reduces DB connection-pool pressure and load on page draw.
      drawCallback: function(settings) {
        ajax_in_book_stats(settings);
      },
      initComplete: function() {
        enable_column_resize();
        apply_book_type_width_when_ready();
        // Note: ajax_in_book_stats is deliberately NOT called here — the
        // drawCallback above already fires on the initial draw, so calling
        // it here too would double every /book/table_stats request (a real
        // slowdown when stats are stale and must be recomputed).
        // DataTables 2 中，column.visible() 不会触发 drawCallback，
        // 因此需要监听 column-visibility 事件来触发统计加载。
        // 注意：必须使用 DataTables API on() 方法（不是 jQuery on），
        // 事件名不带 .dt 命名空间。
        book_listing_table.on('column-visibility', function(e, settings) {
          ajax_in_book_stats(null);
        });
      },
      ajax: {
        url: "/book/datatables/" + (_luteBookListingCfg.status || "active"),
        // Additional filters.  func calls are required to get the
        // current filter field values.  These are included in the
        // data sent to the controller.
        data: {
          filtLanguage: () => $("#defaultLanguageSelect").val(),
          filtTag: () => currentTagFilter,
          filtNewWord: () => currentNewWordFilter,
          filtType: () => currentTypeFilter,
        },

        type: "POST",
        dataType: "json"
      },

    };
    if (!_luteBookListingCfg.isArchived) {
      _book_table_options.language = {
        emptyTable: I18N.t("No books available. <a href='/book/new'>Create one?</a>")
      };
    }
    book_listing_table = $('#booktable').DataTable(_book_table_options);
  } // end setup_book_datatable


  let setup_language_filter = function(current_language_id = 0) {
    const dropdown = $('#defaultLanguageSelect');
    dropdown.val(current_language_id);
    const lang_count = $("#defaultLanguageSelect option").length;
    if (lang_count == 1) {
      dropdown.css("display", "none");
    }

    dropdown.on('change', function() {
      const langid = $(this).val();
      $.post(`/settings/set/current_language_id/${langid}`);
      $('#booktable').DataTable().draw();
    });
  };


  var _pageshow_first_load = true;
  window.addEventListener('pageshow', function(e) {
    if (_pageshow_first_load) {
      _pageshow_first_load = false;
      return;
    }
    if (book_listing_table) {
      book_listing_table.ajax.reload(null, false);
    }
  });

  document.addEventListener('DOMContentLoaded', function () {
    // Type display mode must be set before the table's first draw so the
    // renderers pick it up.  Only this page reads the saved preference
    // (the header toggle lives here); the series overview stays icons.
    try {
      if (localStorage.getItem('booklisting_type_display') === 'text') {
        book_type_display_mode = 'text';
      }
    } catch (err) { /* ignore */ }
    const typeToggle = document.getElementById('typeDisplayToggle');
    if (typeToggle && book_type_display_mode === 'text') {
      typeToggle.title = I18N.t('Show icons');
    }
    const current_language_id = _luteBookListingCfg.currentLanguageId;
    // Language filter is set up first, because its value
    // is used during the initial datatable draw.
    setup_language_filter(current_language_id);
    setup_book_datatable(_luteBookListingCfg.initialSearch || "");

    // 顶部齿轮图标 — 弹出自定义列显隐菜单（不再依赖 DataTables colvis 的隐藏按钮，
    // 避免弹窗被滚动容器裁剪）。菜单用 position:fixed 定位，和 Action 菜单同一套逻辑。
    function buildColvisMenu() {
      var menu = document.getElementById('colvis-menu');
      if (!menu || !book_listing_table) return;
      menu.innerHTML = '';
      // DataTables 隐藏列时会从 DOM 中移除对应的 <th>，导致通过 DOM
      // 索引取标签名会错位。因此这里用硬编码的列名 → 标签映射，
      // 完全脱离 DOM，确保标签与列索引一一对应。
      var columnLabels = {
        BookType: I18N.t('Type'),
        BkTitle: I18N.t('Title'),
        LgName: I18N.t('Language'),
        TagList: I18N.t('Tags'),
        AiExplainPercent: I18N.t('AI Explain'),
        ProgressPercent: I18N.t('Progress'),
        WordCount: I18N.t('Word count'),
        UnknownPercent: I18N.t('Status'),
        NewWordPercent: I18N.t('New word'),
        LastOpenedDate: I18N.t('Last read'),
        Actions: I18N.t('Actions')
      };
      book_listing_table.columns().every(function() {
        var colIdx = this.index();
        // DataTables 2.0.2 的 column API 没有 .name() 方法，
        // 改用 settings().init().columns[colIdx].name 获取列名。
        var colSettings = book_listing_table.settings().init();
        var colName = colSettings.columns[colIdx].name;
        var title = columnLabels[colName] || colName;
        if (colName === 'Actions') return;
        var label = document.createElement('label');
        label.className = 'colvis-item';
        var cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.checked = this.visible();
        var span = document.createElement('span');
        span.textContent = title;
        label.appendChild(cb);
        label.appendChild(span);
        cb.addEventListener('change', function() {
          book_listing_table.column(colIdx).visible(cb.checked);
          // 直接触发统计加载，不依赖 column-visibility 事件（某些 DataTables 2 版本
          // 在 checkbox 触发的 column.visible() 调用中可能不会冒泡该事件）。
          ajax_in_book_stats(null);
        });
        menu.appendChild(label);
      });
    }

    function positionColvisMenu() {
      var menu = document.getElementById('colvis-menu');
      var gear = document.getElementById('datatables_config_widget_top');
      if (!menu || !gear) return;
      // .menu-bar 有 backdrop-filter，会使内部的 position:fixed 被限制在
      // 52px 高的顶栏内（containing block），导致菜单被“吞掉”看不到。
      // 因此把菜单重新挂到 document.body 下，确保 fixed 相对视口定位。
      if (menu.parentNode !== document.body) {
        document.body.appendChild(menu);
      }
      menu.style.display = 'block';
      var rect = gear.getBoundingClientRect();
      var menuH = menu.offsetHeight;
      var winH = window.innerHeight;
      var winW = window.innerWidth;
      var menuW = menu.offsetWidth;
      var top = rect.bottom + 6;
      if (top + menuH > winH - 8) top = rect.top - menuH - 6;
      var left = rect.left;
      if (left + menuW > winW - 8) left = winW - menuW - 8;
      menu.style.top = Math.max(4, top) + 'px';
      menu.style.left = Math.max(4, left) + 'px';
    }

    function hideColvisMenu() {
      var menu = document.getElementById('colvis-menu');
      if (menu) menu.style.display = 'none';
    }

    $(document).on('click', '#datatables_config_widget_top', function(e) {
      e.preventDefault();
      e.stopPropagation();
      var menu = document.getElementById('colvis-menu');
      if (menu && menu.style.display === 'block') {
        hideColvisMenu();
      } else {
        // 即使构建菜单时出错，也要保证菜单弹出来
        try { buildColvisMenu(); } catch (err) { console.error('buildColvisMenu:', err); }
        positionColvisMenu();
      }
    });

    // 点击其他区域关闭列显隐菜单（菜单被挂到 body 下，需同时识别菜单自身区域）
    $(document).on('click', function(e) {
      if (!$(e.target).closest('#datatables_config_widget_top, #colvis-menu').length) {
        hideColvisMenu();
      }
    });

    // 底栏旧齿轮保持兼容（已被隐藏，仅防意外使用）
    $("#datatables_config_toggle").click(function(e) {
      e.preventDefault();
      e.stopPropagation();
      var menu = document.getElementById('colvis-menu');
      if (menu && menu.style.display === 'block') {
        hideColvisMenu();
      } else {
        buildColvisMenu();
        positionColvisMenu();
      }
    });

    // Click clear link in header to clear tag filter
    $(document).on('click', '#clearTagFilter', function(e) {
      e.preventDefault();
      e.stopPropagation();
      setTagFilter('');
    });

    // Click clear link in header to clear new word filter
    $(document).on('click', '#clearNewWordFilter', function(e) {
      e.preventDefault();
      e.stopPropagation();
      setNewWordFilter('');
    });

    // Click clear link in header to clear type filter
    $(document).on('click', '#clearTypeFilter', function(e) {
      e.preventDefault();
      e.stopPropagation();
      setTypeFilter('');
    });

  });

  // added class is used for changing static image to rotating arrow animation
  // The refresh <a> must not navigate (no default action): navigating to
  // /refresh_all_stats reloads the whole page and leaves every stats cell
  // on a skeleton while all books re-calculate.  Instead mark all books
  // stale via AJAX, then reload the visible stats columns in place.
  $(document).on('click', 'a.refresh', function(e) {
    e.preventDefault();
    e.stopPropagation();
    $(e.currentTarget).addClass('refreshed');
    if (!book_listing_table) return;
    $.ajax({
      url: '/refresh_all_stats',
      method: 'POST',
      success: function() {
        // Don't redraw the table: a draw re-fetches the rows from the
        // server, and since every book was just marked stale the server
        // returns rows with no status data, which would blank the Status
        // and New word columns during the slow recalc. Instead reload the
        // stats for the current page in place, keeping the existing values
        // visible until fresh ones arrive.
        var req = ajax_in_book_stats(null);
        // Stop the spinner once the stats request settles.
        $.when(req).always(function() {
          $(e.currentTarget).removeClass('refreshed');
        });
      }
    });
  });

  /**
   * Clearing the state is required for acceptance tests,
   * because otherwise state is accidentally applied to
   * following tests, messing up test results.
   * I tried various things such as setting and clearing
   * the filter input box, but this was the only method
   * that worked reliably.
   * This is called from the lute_test_client.py.
   */
  function clear_datatable_state() {
    book_listing_table.state.clear();
  }

