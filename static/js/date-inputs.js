/**
 * Every date field in the app shows day.month.year (16.12.2026), whatever
 * the browser's own language/region is.
 *
 * Why: a native <input type="date"> formats its value by the BROWSER's
 * locale -- an English (US) browser shows 12/16/2026 and a page can't
 * change that. So every such input (and every date+time input marked
 * data-datetime-picker) is handed to flatpickr (static/vendor/flatpickr,
 * MIT, kept locally like Tabulator -- no internet needed):
 *
 *   - the ORIGINAL input keeps its name and its ISO value ("2026-12-16" /
 *     "2026-12-16 13:05") -- that's what gets submitted, so no view, form
 *     or other script has to change;
 *   - flatpickr adds a visible text input next to it (`altInput`) showing
 *     the same date as "16.12.2026" ("16.12.2026 13:05"), with a calendar
 *     in Bulgarian when the page is in Bulgarian. Typing a date by hand
 *     ("16.12.2026") still works (`allowInput`).
 *
 * Scripts that SET a date input's value themselves (e.g. "Days back" on
 * New Order, the quick periods on Fiscal Reports) must call
 * setDateInputValue(input, isoString) instead of `input.value = ...`, or
 * the visible field would keep showing the old date.
 *
 * Not covered on purpose: the expiry-date cell editor inside the delivery
 * grid (_delivery_items_table.html) -- it is created on the fly and
 * commits on blur, which a popup calendar would trigger too early; the
 * grid itself already SHOWS the value as day.month.year.
 */
(function (global) {
    if (typeof global.flatpickr !== 'function') return;

    var lang = (document.documentElement.getAttribute('lang') || '').toLowerCase();
    var locale = Object.assign(
        {},
        lang.indexOf('bg') === 0 && global.flatpickr.l10ns && global.flatpickr.l10ns.bg
            ? global.flatpickr.l10ns.bg
            : global.flatpickr.l10ns.default,
        {firstDayOfWeek: 1}  // weeks start on Monday in Bulgaria
    );

    function enhance(input) {
        if (input._flatpickr) return;
        var withTime = input.hasAttribute('data-datetime-picker');
        // flatpickr turns the original into type="hidden"; remember the
        // validation it carried so the visible field can enforce it.
        var required = input.required;
        var fp = global.flatpickr(input, {
            locale: locale,
            allowInput: true,
            altInput: true,
            enableTime: withTime,
            time_24hr: true,
            dateFormat: withTime ? 'Y-m-d H:i' : 'Y-m-d',
            altFormat: withTime ? 'd.m.Y H:i' : 'd.m.Y',
            disableMobile: true,  // same look on a touchscreen, not the native wheel
        });
        if (fp.altInput) {
            fp.altInput.required = required;
            // Keep the original's width hints (inline style / size) on the
            // field the user actually sees.
            if (input.getAttribute('style')) fp.altInput.setAttribute('style', input.getAttribute('style'));
            fp.altInput.setAttribute('inputmode', 'numeric');
        }
    }

    function enhanceAll(root) {
        (root || document).querySelectorAll('input[type="date"], input[data-datetime-picker]').forEach(enhance);
    }

    // Sets a date input to an ISO value ("2026-12-16"), keeping the visible
    // day.month.year field in sync. Works with or without flatpickr.
    global.setDateInputValue = function (input, isoValue) {
        if (!input) return;
        if (input._flatpickr) {
            input._flatpickr.setDate(isoValue || null, false);
        } else {
            input.value = isoValue || '';
        }
    };

    global.enhanceDateInputs = enhanceAll;

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function () { enhanceAll(); });
    } else {
        enhanceAll();
    }
})(window);
