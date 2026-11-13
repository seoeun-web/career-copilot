/* calendar.js — renders a ```calendar fenced JSON block as a small
 * schedule card: { source, fetchedAt, events: [{start, end, title, text}] }.
 * Exposes window.Calendar.renderCard(data) -> HTML string (single line,
 * no embedded newlines, so the caller can safely splice it into markdown
 * on its own line before running the rest of the text through a markdown
 * renderer).
 */
(function (global) {
  "use strict";

  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function isHttpUrl(s) {
    return typeof s === "string" && /^https?:\/\//i.test(s);
  }

  function formatRange(start, end) {
    if (start && end && start !== end) return escapeHtml(start) + " ~ " + escapeHtml(end);
    return escapeHtml(start || end || "");
  }

  function renderEventRow(ev) {
    ev = ev || {};
    var range = formatRange(ev.start, ev.end);
    var hasTitle = typeof ev.title === "string" && ev.title !== "";
    var title = escapeHtml(hasTitle ? ev.title : (ev.text || ""));
    var showText = hasTitle && ev.text && ev.text !== ev.title;
    return (
      '<div class="cal-event">' +
        '<div class="cal-event-date">' + range + "</div>" +
        '<div class="cal-event-body">' +
          '<div class="cal-event-title">' + title + "</div>" +
          (showText ? '<div class="cal-event-text">' + escapeHtml(ev.text) + "</div>" : "") +
        "</div>" +
      "</div>"
    );
  }

  function renderCard(data) {
    data = data || {};
    var events = Array.isArray(data.events) ? data.events : [];
    var source = typeof data.source === "string" ? data.source : "";
    var fetchedAt = typeof data.fetchedAt === "string" ? data.fetchedAt : "";

    var html = '<div class="calendar-card">';
    html += events.length
      ? '<div class="cal-events">' + events.map(renderEventRow).join("") + "</div>"
      : '<div class="cal-empty">일정 정보가 없습니다</div>';

    if (source || fetchedAt) {
      html += '<div class="cal-meta">';
      if (source) {
        // "[이름](URL)" or a bare URL becomes a link; http/https only.
        var md = /^\[([^\]]+)\]\((\S+)\)$/.exec(source.trim());
        var href = md ? md[2] : source.trim();
        var label = md ? md[1] : "출처";
        html += isHttpUrl(href)
          ? '<a class="cal-source" href="' + escapeHtml(href) + '" target="_blank" rel="noopener noreferrer">' + escapeHtml(label) + "</a>"
          : '<span class="cal-source">' + escapeHtml(source) + "</span>";
      }
      if (fetchedAt) html += '<span class="cal-fetched">' + escapeHtml(fetchedAt) + "</span>";
      html += "</div>";
    }
    html += "</div>";
    return html;
  }

  global.Calendar = { renderCard: renderCard };
})(window);
