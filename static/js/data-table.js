/**
 * Shared helper for rendering a sortable, per-column-filterable, Excel-
 * exportable table (via Tabulator) from JSON data a Django view embedded
 * with {{ data|json_script:"some-id" }}.
 *
 * Every column gets the same "Excel-style" header filter: a small dropdown
 * with a checkbox per unique value found in that column. Column sorting is
 * Tabulator's built-in click-to-sort on the header title. A "Columns ▾"
 * toggle above the table lets the user show/hide columns. Any column with
 * `bottomCalc` set gets a totals row automatically (built into Tabulator).
 */
(function (global) {
    // This file is a plain static .js file, not a Django template, so
    // {% translate %} tags can't go directly in it -- base.html renders a
    // window.DataTableI18n object (real {% translate %} tags there) before
    // this script loads on every page, and every user-visible string below
    // reads from it with the English literal as a fallback (keeps this file
    // working standalone too, e.g. if some future page doesn't extend
    // base.html).
    var i18n = global.DataTableI18n || {};
    function t(key, fallback) {
        return i18n[key] || fallback;
    }

    // Every open toggle/panel pair, so closeAllPanels can tell a click
    // *inside* one of them apart from a click elsewhere on the page --
    // more robust than scattering stopPropagation() on each new child
    // element (easy to miss one and have the panel close under you while
    // still trying to check boxes inside it).
    var openWidgets = [];

    function closeAllPanels(e) {
        openWidgets.slice().forEach(function (widget) {
            if (e && (widget.panel.contains(e.target) || widget.toggle.contains(e.target))) {
                return; // clicked inside this panel (or its own toggle) -- leave it open
            }
            widget.panel.classList.remove('is-open');
            var idx = openWidgets.indexOf(widget);
            if (idx > -1) openWidgets.splice(idx, 1);
        });
    }

    document.addEventListener('click', closeAllPanels);
    // No `true` (capture) here on purpose: with capture:true this would also
    // catch 'scroll' events from *any* nested scrollable element on the page
    // -- including Tabulator's own internal (virtualized) row viewport,
    // which fires one whenever it adjusts its scroll position after a
    // filter/redraw. That closed an open filter panel out from under
    // whoever was mid-click on a checkbox inside it, but only when the row
    // count/previous scroll position happened to require that adjustment --
    // hence it appearing to work "most of the time" and randomly not.
    // Plain (bubble-phase) 'scroll' on window only fires for genuine page
    // scrolling, which is the only case we actually want to react to here
    // (the floating panel is position:fixed, so it visually detaches from
    // its "▾" toggle once the page scrolls under it).
    window.addEventListener('scroll', closeAllPanels);
    window.addEventListener('resize', closeAllPanels);

    // Small "▾ toggle -> floating checkbox panel" widget, shared by the
    // per-column Excel-style filter and the column-visibility chooser.
    // The panel is appended to <body> (not wherever the toggle lives) so it
    // floats freely on top of the page instead of being clipped/pushed by
    // an ancestor with overflow:hidden (Tabulator's header cells do this).
    function createFloatingToggle(label, title) {
        var wrapper = document.createElement('div');
        wrapper.className = 'excel-filter';

        var toggle = document.createElement('span');
        toggle.className = 'excel-filter-toggle';
        toggle.setAttribute('role', 'button');
        toggle.setAttribute('tabindex', '0');
        toggle.title = title || '';
        toggle.textContent = label;
        toggle.addEventListener('keydown', function (e) {
            if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                toggle.click();
            }
        });

        var panel = document.createElement('div');
        panel.className = 'excel-filter-panel';
        document.body.appendChild(panel);

        var widget = {wrapper: wrapper, toggle: toggle, panel: panel};

        function positionPanel() {
            var rect = toggle.getBoundingClientRect();
            panel.style.top = rect.bottom + 'px';
            panel.style.left = rect.left + 'px';
        }

        toggle.addEventListener('click', function (e) {
            e.stopPropagation();
            var isOpen = panel.classList.contains('is-open');
            closeAllPanels();
            if (!isOpen) {
                positionPanel();
                panel.classList.add('is-open');
                openWidgets.push(widget);
                wrapper.dispatchEvent(new Event('panelopen'));
            }
        });
        panel.addEventListener('click', function (e) { e.stopPropagation(); });

        wrapper.appendChild(toggle);
        return widget;
    }

    // Tabulator's fitColumns layout builds each column's header twice during
    // startup (once to measure, once with final widths) -- calling our
    // editor function again for the same field. Without this cache that
    // creates a second, fully independent toggle+panel stacked on top of
    // the first one: clicking "the arrow" then opens whichever of the two
    // Tabulator happened to leave on top, so unchecking a value sometimes
    // landed on a *different* (fresh, closed) panel than the one visibly
    // open -- explains the "closes only sometimes" report. Keyed per-table
    // (see initExcelStyleTable) so two tables on one page can't collide on
    // a shared field name.
    // Dates everywhere in the app are shown day.month.year ("16.12.2026",
    // optionally "16.12.2026 13:05"). As plain text they would sort wrong
    // ("01.12.2026" before "15.11.2026"), so sorting and the filter's value
    // list compare them by a year-month-day key instead. Columns holding
    // such dates get dmyDateSorter automatically (see initExcelStyleTable).
    var DMY_PATTERN = /^(\d{2})\.(\d{2})\.(\d{4})(.*)$/;

    function dmyKey(value) {
        var m = DMY_PATTERN.exec(String(value === null || value === undefined ? '' : value));
        return m ? m[3] + '-' + m[2] + '-' + m[1] + m[4] : null;
    }

    function dmyDateSorter(a, b) {
        var ka = dmyKey(a) || '', kb = dmyKey(b) || '';
        return ka < kb ? -1 : (ka > kb ? 1 : 0);
    }

    function compareFilterValues(a, b) {
        var ka = dmyKey(a), kb = dmyKey(b);
        if (ka !== null && kb !== null) return ka < kb ? -1 : (ka > kb ? 1 : 0);
        return a < b ? -1 : (a > b ? 1 : 0);
    }

    // "2026-12-16" (or "2026-12-16T..."/"2026-12-16 13:05") -> "16.12.2026
    // [13:05]" -- for pages that must keep ISO in their data (a date
    // <input> needs ISO) but show it like every other date.
    function formatDmyDate(value) {
        var m = /^(\d{4})-(\d{2})-(\d{2})[T ]?(\d{2}:\d{2})?/.exec(String(value || ''));
        if (!m) return value || '';
        return m[3] + '.' + m[2] + '.' + m[1] + (m[4] ? ' ' + m[4] : '');
    }
    global.formatDmyDate = formatDmyDate;
    global.dmyDateFormatter = function (cell) { return formatDmyDate(cell.getValue()); };

    function makeExcelStyleFilterEditor(widgetCache, onFilterChange) {
        return function excelStyleFilterEditor(cell, onRendered, success) {
            var column = cell.getColumn();
            var field = column.getField();
            var widget = widgetCache[field];
            if (!widget) {
                widget = createFloatingToggle('▾', t('filter', 'Filter'));
                // null = no filter (everything included); otherwise the
                // list of values still checked. Remembered across panel
                // close/reopen (not just within one open session) so the
                // checkboxes reflect what's actually applied, and so the
                // toggle can show "this column has an active filter" at a
                // glance without opening the panel.
                widget.selectedValues = null;
                widgetCache[field] = widget;
            }

            function currentValues() {
                return column.getTable().getData().map(function (row) {
                    var v = row[field];
                    return v === null || v === undefined || v === '' ? t('blank', '(blank)') : String(v);
                });
            }

            function buildPanel() {
                widget.panel.innerHTML = '';
                var unique = Array.from(new Set(currentValues())).sort(compareFilterValues);
                var checkboxes = [];
                var rows = []; // {label, value} -- for the search box below to show/hide

                function apply() {
                    var checked = checkboxes.filter(function (cb) { return cb.checked; }).map(function (cb) { return cb.value; });
                    widget.selectedValues = checked.length === unique.length ? null : checked;
                    widget.toggle.classList.toggle('is-filtered', widget.selectedValues !== null);
                    success(widget.selectedValues === null ? '' : widget.selectedValues);
                    if (onFilterChange) onFilterChange(field, widget.selectedValues);
                }

                var search = document.createElement('input');
                search.type = 'text';
                search.placeholder = t('search', 'Search...');
                search.className = 'excel-filter-search';
                widget.panel.appendChild(search);

                var allLabel = document.createElement('label');
                var allCb = document.createElement('input');
                allCb.type = 'checkbox';
                allCb.checked = widget.selectedValues === null;
                allLabel.appendChild(allCb);
                allLabel.appendChild(document.createTextNode(' ' + t('all', '(All)')));
                widget.panel.appendChild(allLabel);

                unique.forEach(function (val) {
                    var label = document.createElement('label');
                    var cb = document.createElement('input');
                    cb.type = 'checkbox';
                    cb.checked = widget.selectedValues === null || widget.selectedValues.indexOf(val) > -1;
                    cb.value = val;
                    checkboxes.push(cb);
                    cb.addEventListener('change', function () {
                        allCb.checked = checkboxes.every(function (c) { return c.checked; });
                        apply();
                    });
                    label.appendChild(cb);
                    label.appendChild(document.createTextNode(val));
                    widget.panel.appendChild(label);
                    rows.push({label: label, value: val});
                });

                allCb.addEventListener('change', function () {
                    checkboxes.forEach(function (cb) { cb.checked = allCb.checked; });
                    apply();
                });

                // Only hides rows from view -- doesn't touch their checked
                // state, so narrowing the search then clicking "(All)" still
                // only (de)selects what's currently visible would be
                // surprising; instead "(All)" always means literally all rows,
                // matching what a user expects from a checkbox labelled that.
                search.addEventListener('click', function (e) { e.stopPropagation(); });
                // Multi-word, order-independent matching -- same idea as
                // the project's multi_token_icontains_q helper (see
                // CLAUDE.md) used everywhere else free-text search
                // happens, just a client-side version here since this
                // panel filters values already loaded in the browser, not
                // a server queryset. "сол хрус" -> ["сол","хрус"], both
                // must appear somewhere in the value (any order) for it to
                // match -- so it finds "Солети Хрус Хрус" (flagged live:
                // the plain single-substring check before this needed the
                // typed text to appear as one continuous run, so "сол
                // хрус" itself never matched anything).
                search.addEventListener('input', function () {
                    var tokens = search.value.toLowerCase().split(/\s+/).filter(Boolean);
                    rows.forEach(function (row) {
                        var value = row.value.toLowerCase();
                        var matches = tokens.every(function (t) { return value.indexOf(t) > -1; });
                        row.label.style.display = matches ? '' : 'none';
                    });
                });
                setTimeout(function () { search.focus(); }, 0);
            }

            // Tabulator re-invoking this editor for an already-cached field
            // (see comment above) would otherwise stack a second 'panelopen'
            // listener bound to this call's *stale* `success`/`column` --
            // swap it out instead of piling on.
            if (widget.buildPanel) {
                widget.wrapper.removeEventListener('panelopen', widget.buildPanel);
            }
            widget.buildPanel = buildPanel;
            widget.wrapper.addEventListener('panelopen', buildPanel);
            // Programmatic "reset this column's filter" -- same path as
            // ticking (All) in the panel (success('') + onFilterChange), used
            // by table.clearExcelFilters(). Re-assigned on every editor call
            // for the same reason as buildPanel above: `success` belongs to
            // THIS call.
            widget.clearFilter = function () {
                if (widget.selectedValues === null) return;
                widget.selectedValues = null;
                widget.toggle.classList.remove('is-filtered');
                success('');
                if (onFilterChange) onFilterChange(field, null);
            };
            onRendered(function () {});
            return widget.wrapper;
        };
    }

    function excelStyleFilterFunc(headerValue, rowValue) {
        if (headerValue === '' || !headerValue) return true;
        var display = rowValue === null || rowValue === undefined || rowValue === '' ? t('blank', '(blank)') : String(rowValue);
        return headerValue.indexOf(display) > -1;
    }

    // "Columns ▾" toggle placed just above the table: a checkbox per
    // hideable column to show/hide it via Tabulator's own column.toggle().
    function addColumnChooser(containerElement, table, columns) {
        var bar = document.createElement('div');
        bar.className = 'mb-2';
        var widget = createFloatingToggle(t('columns', 'Columns') + ' ▾', t('chooseVisibleColumns', 'Choose visible columns'));
        // Restyled as a round icon-btn (eye glyph, static/visibility.png)
        // instead of the plain text "Columns ▾" link -- className is
        // REPLACED outright (not appended alongside excel-filter-toggle),
        // since click/keydown/positioning on this widget are all wired to
        // the element itself in createFloatingToggle, not to that class --
        // mixing it with icon-btn's own sizing rules would risk the exact
        // same cross-class specificity fight the bin icon hit earlier
        // (see .icon-btn__glyph--bin's comment in style.css).
        widget.toggle.className = 'icon-btn icon-btn--outline icon-btn--sm';
        widget.toggle.innerHTML =
            '<span class="icon-btn__icon"><span class="icon-btn__glyph icon-btn__glyph--visibility"></span></span>' +
            '<span class="icon-btn__label">' + t('columns', 'Columns') + '</span>';
        bar.appendChild(widget.wrapper);
        containerElement.parentNode.insertBefore(bar, containerElement);

        function buildPanel() {
            widget.panel.innerHTML = '';
            columns.forEach(function (col) {
                if (col.hideable === false || !col.field) return;
                var label = document.createElement('label');
                var cb = document.createElement('input');
                cb.type = 'checkbox';
                var column = table.getColumn(col.field);
                cb.checked = column.isVisible();
                cb.addEventListener('change', function () {
                    if (cb.checked) {
                        column.show();
                    } else {
                        column.hide();
                    }
                });
                label.appendChild(cb);
                label.appendChild(document.createTextNode(' ' + (col.title || col.field)));
                widget.panel.appendChild(label);
            });
        }

        widget.wrapper.addEventListener('panelopen', buildPanel);
    }

    global.initExcelStyleTable = function (elementSelector, dataScriptId, columns, options) {
        options = options || {};
        var data = JSON.parse(document.getElementById(dataScriptId).textContent);

        // Opt-in via the same `options.persist` flag as column width/
        // visibility below (not a separate option) -- this is a bespoke
        // Excel-style filter widget, not Tabulator's own headerFilter
        // state, so its built-in `persistence: {headerFilter: true}` has
        // nothing to hook: our widget never exposes a plain <input> for it
        // to read/write, and restoring through it would re-invoke this
        // editor without any way to carry the checked values along. Rolled
        // by hand instead, same storage key family as Tabulator's own
        // ('tabulator-filters-<persistenceID>' vs. its own
        // 'tabulator-<persistenceID>') so the two don't collide.
        var filterPersistKey = null;
        var savedFilters = {};
        if (options.persist) {
            var persistId = typeof options.persist === 'string' ? options.persist : elementSelector.replace(/^#/, '');
            filterPersistKey = 'tabulator-filters-' + persistId;
            try {
                savedFilters = JSON.parse(window.localStorage.getItem(filterPersistKey) || '{}');
            } catch (e) {
                savedFilters = {};
            }
        }

        // One entry per field currently filtered by the RESTORE mechanism
        // below (table.addFilter, not Tabulator's own headerFilter value) --
        // removed the moment the user actually opens that column's own
        // filter panel, so the restored filter doesn't linger stacked on
        // top of whatever they just picked there.
        var restoreFilterFns = {};

        var filterWidgetCache = {};
        // Tells the page (a CustomEvent on the table element) that the set of
        // active column filters changed -- products_list.html uses it to show
        // a "Clear filters" button. A filter on a HIDDEN column (Columns ▾)
        // is invisible in the headers but still filters the rows, and with
        // persistence it survives reloads, so the page needs another way to
        // know and to undo it.
        function notifyFiltersChanged() {
            var el = document.querySelector(elementSelector);
            if (el) el.dispatchEvent(new CustomEvent('excelfilterchange'));
        }

        var excelStyleFilterEditor = makeExcelStyleFilterEditor(filterWidgetCache, function (field, selectedValues) {
            if (restoreFilterFns[field]) {
                table.removeFilter(restoreFilterFns[field]);
                delete restoreFilterFns[field];
            }
            if (filterPersistKey) {
                if (selectedValues === null) {
                    delete savedFilters[field];
                } else {
                    savedFilters[field] = selectedValues;
                }
                try {
                    window.localStorage.setItem(filterPersistKey, JSON.stringify(savedFilters));
                } catch (e) {}
            }
            notifyFiltersChanged();
        });

        columns.forEach(function (col) {
            // Day.month.year date column (judged by its first non-empty
            // value) -> sort chronologically, not as text.
            if (!col.sorter && col.field) {
                var sample = data.map(function (row) { return row[col.field]; })
                    .find(function (v) { return v !== null && v !== undefined && v !== ''; });
                if (sample !== undefined && dmyKey(sample) !== null) col.sorter = dmyDateSorter;
            }
            if (col.headerFilter === false) return;
            col.headerFilter = excelStyleFilterEditor;
            col.headerFilterFunc = excelStyleFilterFunc;
        });

        var tableConfig = {
            data: data,
            layout: 'fitColumns',
            columns: columns,
            placeholder: options.placeholder || t('noDataFound', 'No data found.'),
            // Opt-in per table (options.height, e.g. 'calc(100vh - 320px)',
            // same idea as the POS cart's own fixed height in sale_add.html).
            // Tabulator only switches to virtual-DOM row rendering (only the
            // rows actually scrolled into view get real DOM nodes) when the
            // table has a bounded height -- without one it falls back to
            // "auto" and renders every row for real, which is fine for a
            // few hundred rows but froze the browser tab outright at
            // 3,000-10,000 (confirmed live: even a trivial JS call timed
            // out for minutes). Left off by default -- a short table looks
            // worse with an empty scroll box than just growing with its
            // content, so this is only worth it for tables expected to
            // hold a lot of rows.
            height: options.height || undefined,
            // Drag a header left/right to reorder columns -- applies to
            // every table built through this helper (see CLAUDE.md table
            // convention). Tabulator keeps track of the new order itself
            // (table.getColumns() reflects it afterwards); nothing here
            // needs to persist it.
            movableColumns: true,
        };

        // Opt-in per table (options.dataTree: the field of the column that
        // should carry the expand/collapse arrow, e.g. 'name') -- renders
        // nested rows (each row's own `_children` array, Tabulator's
        // default dataTreeChildField) as an expandable tree instead of a
        // flat list. Column header filtering/sorting (dataTreeFilter/
        // dataTreeSort, both default true) already walk into every nested
        // row on their own, expanded or not -- nothing extra needed here
        // for those. A bottomCalc on a dataTree table is NOT safe to add
        // without checking first -- confirmed live that this vendored
        // build's dataTree+columnCalcs integration only descends into
        // nested rows inside a *grouped* table's own per-group calc row,
        // so a plain table's table-wide bottom row silently counts/sums
        // top-level rows only, however deep the tree actually goes
        // (dataTreeChildColumnCalcs:true changes nothing for this case).
        if (options.dataTree) {
            tableConfig.dataTree = true;
            tableConfig.dataTreeElementColumn = options.dataTree;
            tableConfig.dataTreeStartExpanded = options.dataTreeStartExpanded !== undefined ? options.dataTreeStartExpanded : true;
        }

        // Opt-in per table (options.persist: true, or a string to use as
        // the storage key instead of deriving one from elementSelector) --
        // remembers column order/visibility/width in localStorage across
        // visits, using Tabulator's own built-in persistence module. Off
        // by default: turning this on for every table at once would be a
        // bigger behavior change than whatever one table actually asked
        // for it.
        if (options.persist) {
            // `{columns: true}` looks equivalent to explicitly listing the
            // properties, but isn't: Tabulator's persistence module only
            // restores a saved property if that key ALREADY exists on the
            // column's original static definition object (it merges by
            // walking Object.keys(originalDef), not the saved data). Most
            // columns here never write `visible: true` explicitly (it's
            // just the default when the key is absent), so a saved
            // `visible: false` for one of THOSE columns was silently
            // dropped on reload -- confirmed live: exactly the columns
            // with no explicit `visible` in their definition were the ones
            // that wouldn't stay hidden after a refresh. Naming the
            // properties explicitly forces the merge to always consider
            // them, regardless of what the original definition happens to
            // declare.
            // 'title' deliberately left OUT of this list (even though an
            // earlier version of this file included it) -- column titles
            // come from Django's {% translate %} at render time, so they
            // can change on their own (a translation edit) independent of
            // anything the user did. If Tabulator is allowed to persist
            // 'title' too, the FIRST page load after turning persistence on
            // freezes whatever title happened to be live at that moment
            // into localStorage -- any later translation fix then gets
            // silently masked by that frozen copy forever, and bumping the
            // persistenceID (see products_list.html) only buys one more
            // reset before the same thing happens again on the next wording
            // change. Confirmed live: a column title edited twice in a row
            // kept showing the FIRST edit, not the second, until this was
            // removed. Width/visible are genuinely user choices (resizing,
            // show/hide) and are fine to remember indefinitely.
            tableConfig.persistence = {columns: ['width', 'visible']};
            tableConfig.persistenceID = typeof options.persist === 'string'
                ? options.persist : elementSelector.replace(/^#/, '');
        }

        var table = new Tabulator(elementSelector, tableConfig);

        // `layout: 'fitColumns'` only fits column widths to the container
        // ONCE, at initial render -- this vendored Tabulator build does NOT
        // recalculate them on its own if the container is resized
        // afterwards (window resized, sidebar toggled, etc.). Without this,
        // a column built wide on a wide window stays that wide (and
        // overflows) after the window is narrowed, and vice versa -- the
        // wrap-instead-of-truncate CSS above can't help either, since the
        // column itself never actually gets narrower to force a wrap.
        // Confirmed live: table.redraw(true) is what actually recalculates
        // it; a plain window 'resize' event firing on its own does nothing.
        var resizeRedrawTimer = null;
        window.addEventListener('resize', function () {
            clearTimeout(resizeRedrawTimer);
            resizeRedrawTimer = setTimeout(function () {
                table.redraw(true);
                // redraw(true) recalculates COLUMN widths but not ROW
                // heights -- a row already rendered once (at the old
                // width) keeps its old cached height even if a cell's
                // text now needs to wrap onto another line at the new
                // (narrower) width, silently clipping that extra line
                // (overflow: hidden on the cell). normalizeHeight(true)
                // is the actual Tabulator internal call that re-measures
                // every row's real content height -- found by grepping
                // the vendored source (rowManager.normalizeHeight), not
                // documented as public API, but the only thing that
                // fixed this when tested live.
                table.rowManager.normalizeHeight(true);
            }, 150);
        });

        // A column can ALSO be resized directly -- dragging its header
        // border -- with the window never changing size at all, so no
        // 'resize' event fires for that case; needs its own listener.
        // 'columnResized' (fired only on drag-release) turned out
        // unreliable to hook (never fired in testing, possibly a Pointer
        // vs Mouse Events mismatch in this vendored build) -- 'columnWidth'
        // is a lower-level event that reliably fires for every width
        // change regardless of cause, confirmed live. Only normalizeHeight
        // is needed here (not a full redraw) -- the column's own new width
        // is already correct; redraw() would recalculate fitColumns and
        // fight the drag the user just did.
        var columnWidthTimer = null;
        table.on('columnWidth', function () {
            clearTimeout(columnWidthTimer);
            columnWidthTimer = setTimeout(function () {
                table.rowManager.normalizeHeight(true);
            }, 150);
        });

        if (options.columnChooser !== false) {
            table.on('tableBuilt', function () {
                addColumnChooser(document.querySelector(elementSelector), table, columns);
            });
        }

        // Restores last visit's active filters -- deliberately NOT via
        // Tabulator's own table.setHeaderFilterValue()/reloadHeaderFilter(),
        // even though that looks like the obvious built-in way to do this.
        // Confirmed live: both internally call generateHeaderFilterElement()
        // to rebuild the header's DOM element before reapplying the value,
        // and that rebuild throws ("e.contentElement.removeChild is not a
        // function") against this custom floating-toggle widget, which
        // doesn't have the plain-input structure Tabulator expects there --
        // not every time, but reliably enough (hit via clearHeaderFilter(),
        // which goes through the exact same rebuild path) that it can't be
        // trusted here. table.addFilter() (Tabulator's OTHER, simpler filter
        // stack -- already used for hideArchivedFilter above) sidesteps that
        // rebuild entirely: it just calls a plain function with each row's
        // data, no DOM involved. widget.selectedValues/the toggle's
        // 'is-filtered' class are still set directly so the checkbox panel
        // and ▾ indicator look right if the user opens it later -- those
        // are plain property/class assignments, not Tabulator API calls,
        // so none of this can throw the way the built-in restore path did.
        // Field names whose column currently has an Excel-style filter on
        // (hidden columns included), and a reset for all of them at once.
        table.activeExcelFilterFields = function () {
            return Object.keys(filterWidgetCache).filter(function (field) {
                return filterWidgetCache[field].selectedValues !== null;
            });
        };
        table.clearExcelFilters = function () {
            Object.keys(filterWidgetCache).forEach(function (field) {
                var widget = filterWidgetCache[field];
                if (widget.clearFilter) widget.clearFilter();
            });
        };

        if (filterPersistKey) {
            table.on('tableBuilt', function () {
                Object.keys(savedFilters).forEach(function (field) {
                    var widget = filterWidgetCache[field];
                    if (!widget) return;
                    var value = savedFilters[field];
                    widget.selectedValues = value;
                    widget.toggle.classList.add('is-filtered');
                    var filterFn = function (data) { return excelStyleFilterFunc(value, data[field]); };
                    restoreFilterFns[field] = filterFn;
                    table.addFilter(filterFn);
                });
                notifyFiltersChanged();
            });
        }

        return table;
    };

    /**
     * Moves "Export to Excel" (round green icon-btn, see style.css) into
     * the "Columns ▾" toolbar bar this file's own addColumnChooser()
     * inserts just above the grid, instead of leaving it as a separate
     * button up in the page header -- one shared implementation instead of
     * copy-pasting the same relocation snippet into every table's own
     * inline <script> (originally written per-page for Products/Categories
     * List, then asked to roll out to every Tabulator table in the app).
     *
     * Call AFTER initExcelStyleTable() returns (so this file's own
     * tableBuilt listener for the Columns chooser -- registered inside
     * initExcelStyleTable, before it returns -- runs first and the bar
     * already exists by the time this one fires).
     *
     * @param table          the Tabulator instance from initExcelStyleTable
     * @param cardSelector   CSS selector for the .data-table-card wrapping
     *                       this table (the toolbar bar is inserted as
     *                       that element's direct child)
     * @param filename       xlsx filename to download as
     * @param sheetName      sheet name inside the workbook
     * @param extraButtons   optional array of extra DOM elements (e.g. an
     *                       "Enable Edit" icon-btn) to insert into the same
     *                       bar, before the Export button
     * @param titleElement   optional DOM element (e.g. a page title +
     *                       popup-tip) inserted as a third child between
     *                       "Columns ▾" and the actions group -- lets a
     *                       page fold its own heading into this bar instead
     *                       of a separate block above the table (first
     *                       used by products_list.html, to reclaim the
     *                       vertical space a standalone header took up).
     */
    global.attachTableExportToToolbar = function (table, cardSelector, filename, sheetName, extraButtons, titleElement) {
        table.on('tableBuilt', function () {
            var card = document.querySelector(cardSelector);
            if (!card) return;
            var bar = card.querySelector(':scope > .mb-2');
            if (!bar) {
                // No "Columns ▾" bar to dock into -- happens on tables built
                // with `columnChooser: false` (e.g. sale_details.html, a
                // short fixed-column list with nothing worth hiding). Build
                // the same bar addColumnChooser() would have, so Export
                // still gets a home instead of silently never appearing.
                bar = document.createElement('div');
                bar.className = 'mb-2';
                card.insertBefore(bar, card.firstElementChild);
                // .data-table-card__toolbar is `justify-content:
                // space-between`, which spreads however many direct
                // children it has evenly -- fine with two (Columns ▾ +
                // this actions group), but this freshly-built bar only
                // ever gets the one actions group, and space-between pins
                // a lone child to the START (left) instead of the end.
                // Confirmed live on refund_new.html (Select All/Export
                // landed top-left instead of top-right). Explicit
                // flex-end only for this lone-child case -- the two-child
                // bar built by addColumnChooser() is untouched.
                bar.style.justifyContent = 'flex-end';
            }
            bar.classList.add('data-table-card__toolbar');

            if (titleElement) bar.appendChild(titleElement);

            // Grouped into ONE wrapper (not appended to the bar individually)
            // -- the bar is `justify-content: space-between`, which spreads
            // however many direct children it has evenly across its width.
            // With Columns ▾ as one child and Edit/Export appended as two
            // MORE separate children, Edit landed floating in the middle
            // instead of sitting next to Export (flagged live). A single
            // wrapper holding both keeps the bar down to two children --
            // Columns ▾ on the left, this whole group on the right -- with
            // Edit and Export adjacent to each other inside it.
            var actionsGroup = document.createElement('div');
            actionsGroup.className = 'data-table-card__toolbar-actions';

            (extraButtons || []).forEach(function (btn) { actionsGroup.appendChild(btn); });

            var exportBtn = document.createElement('button');
            exportBtn.type = 'button';
            exportBtn.className = 'icon-btn icon-btn--export icon-btn--sm';
            // A real (small, flat) Excel file icon, not the white-on-color
            // mask every other icon-btn glyph uses -- Excel's own green/
            // white is the whole point here (flagged live, twice: first
            // wanted the real Excel look instead of a generic download
            // arrow, then specifically the "open book" style -- green
            // cover with a bold white X on the left face, a spreadsheet
            // grid on the right face -- so it's redrawn to match that
            // shape, not just any green document). Inline multi-color SVG,
            // not a mask; the circle behind it stays light/white (see
            // .icon-btn--export in style.css) so these colors don't fight
            // a colored background the way they would on the solid green
            // "+" circle. The reference also had a separate arrow next to
            // the book -- left out here, there's no room for it at icon-
            // btn size and the hover label already says "Export to Excel".
            exportBtn.innerHTML =
                '<span class="icon-btn__icon">' +
                '<svg viewBox="0 0 30 24" width="27" height="21.6" xmlns="http://www.w3.org/2000/svg">' +
                '<polygon points="1,6 15,1 15,23 1,18" fill="#7DBB42"/>' +
                '<path d="M5,7 L11,17 M11,7 L5,17" stroke="#ffffff" stroke-width="2.3" stroke-linecap="round"/>' +
                '<rect x="14.5" y="3" width="14.5" height="18" rx="1.5" fill="#ffffff" stroke="#7DBB42" stroke-width="1.2"/>' +
                '<rect x="14.9" y="3.8" width="13.7" height="3.2" fill="#7DBB42"/>' +
                '<line x1="21.7" y1="7.5" x2="21.7" y2="20.2" stroke="#7DBB42" stroke-width="1"/>' +
                '<line x1="14.9" y1="11.2" x2="29" y2="11.2" stroke="#7DBB42" stroke-width="1"/>' +
                '<line x1="14.9" y1="14.6" x2="29" y2="14.6" stroke="#7DBB42" stroke-width="1"/>' +
                '<line x1="14.9" y1="18" x2="29" y2="18" stroke="#7DBB42" stroke-width="1"/>' +
                '</svg>' +
                '</span>' +
                '<span class="icon-btn__label">' + t('exportToExcel', 'Export to Excel') + '</span>';
            exportBtn.addEventListener('click', function () {
                table.download('xlsx', filename, {sheetName: sheetName});
            });
            actionsGroup.appendChild(exportBtn);

            bar.appendChild(actionsGroup);
        });
    };

    /**
     * "Full Screen" focus-mode toggle for a Tabulator table -- hides the
     * site nav and lets the table's own card take over the page, so only
     * the toolbar + grid are left on screen. Generalized from the
     * page-specific version first built for products_list.html (same
     * body.products-table-focus idea, see that page's own CSS comment in
     * style.css) into a shared helper every report page can call, instead
     * of each one copy-pasting its own version -- flagged live after a
     * report page ended up with the filter bar's own card, this table's
     * card, AND the page's container all nested (three visual "layers"
     * squeezing the grid's actual usable width down to almost nothing).
     * Uses a DIFFERENT body class (report-table-focus, not
     * products-table-focus) and plain `main`/`.container` selectors
     * instead of that page's own `.products-page-main` -- report pages
     * don't have that class, and this way the two toggles can't interfere
     * with each other if a future page somehow used both.
     *
     * Call AFTER attachTableExportToToolbar() (same ordering requirement:
     * the toolbar bar + "Columns ▾" widget need to already exist).
     *
     * @param table         the Tabulator instance from initExcelStyleTable
     * @param cardSelector  CSS selector for the .data-table-card wrapping
     *                      this table (same one passed to
     *                      attachTableExportToToolbar)
     */
    global.attachTableFocusToggle = function (table, cardSelector) {
        table.on('tableBuilt', function () {
            var card = document.querySelector(cardSelector);
            if (!card) return;
            var bar = card.querySelector(':scope > .data-table-card__toolbar');
            var columnsWidget = bar ? bar.querySelector(':scope > .excel-filter') : null;
            if (!bar || !columnsWidget) return;

            var focusBtn = document.createElement('button');
            focusBtn.type = 'button';
            focusBtn.className = 'icon-btn icon-btn--outline icon-btn--sm';
            focusBtn.innerHTML =
                '<span class="icon-btn__icon"><span class="icon-btn__glyph icon-btn__glyph--fullscreen"></span></span>' +
                '<span class="icon-btn__label">' + t('fullScreen', 'Full Screen') + '</span>';

            // Same "wrap both in one flex group" fix as the Columns ▾/
            // Export pairing above -- a loose sibling dropped into a
            // `justify-content: space-between` bar gets its own equal
            // share of space instead of sitting next to the eye icon.
            var leftGroup = document.createElement('div');
            leftGroup.className = 'data-table-card__toolbar-actions';
            bar.insertBefore(leftGroup, columnsWidget);
            leftGroup.appendChild(columnsWidget);
            leftGroup.appendChild(focusBtn);

            // Tabulator's own height option (if the page set one, e.g.
            // Stock Balance's bounded grid) needs to be put back exactly
            // as it was on exit -- captured once up front rather than
            // assumed to be empty, so this doesn't clobber a page that
            // relied on its own fixed height outside focus mode.
            var originalHeight = table.element.style.height;

            focusBtn.addEventListener('click', function () {
                var on = document.body.classList.toggle('report-table-focus');
                focusBtn.classList.toggle('is-active', on);
                focusBtn.querySelector('.icon-btn__label').textContent =
                    on ? t('exitFullScreen', 'Exit Full Screen') : t('fullScreen', 'Full Screen');
                if (on) {
                    document.documentElement.requestFullscreen().catch(function () {});
                    // Smaller offset than the nav alone would need -- focus
                    // mode also hides the page title and the filter bar
                    // (see body.report-table-focus in style.css), leaving
                    // only this table's own small heading + toolbar above
                    // the grid, so there's more room to give back to it.
                    table.element.style.setProperty('height', 'calc(100vh - 135px)', 'important');
                } else {
                    if (document.fullscreenElement) document.exitFullscreen();
                    table.element.style.height = originalHeight;
                }
                // Tabulator doesn't know its container just got taller/
                // shorter on its own -- its own 'resize' listener (see
                // initExcelStyleTable above) is what actually recalculates
                // row virtualization/column widths for the new size.
                window.dispatchEvent(new Event('resize'));
            });
        });
    };
})(window);
