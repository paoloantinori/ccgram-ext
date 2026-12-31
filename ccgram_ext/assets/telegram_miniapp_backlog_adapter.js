// Telegram adapter for the backlog-glance page: the only code that touches
// window.Telegram. Every access is guarded so the page still loads in a plain
// browser, where the data route then answers 403.
(function () {
  var tg = window.Telegram && window.Telegram.WebApp;
  if (!tg) return;

  window.BacklogGlanceConfig = { headers: { "X-Telegram-Init-Data": tg.initData || "" } };

  // The launch page's data address ends with the launch prefix; the code that
  // opened it arrives as the start parameter. Telegram passes it in initData
  // and, on some clients, only in the query string.
  var meta = document.querySelector('meta[name="bg-data-url"]');
  var code = (tg.initDataUnsafe && tg.initDataUnsafe.start_param) ||
    new URLSearchParams(location.search).get("tgWebAppStartParam") || "";
  if (meta && /\/launch\/$/.test(meta.content)) meta.content += encodeURIComponent(code);

  var theme = tg.themeParams || {};
  var properties = {
    bg_color: "--bg-page",
    secondary_bg_color: "--bg-card",
    text_color: "--bg-text",
    hint_color: "--bg-muted",
    link_color: "--bg-accent"
  };
  var style = document.documentElement.style;
  Object.keys(properties).forEach(function (key) {
    if (theme[key]) style.setProperty(properties[key], theme[key]);
  });

  if (typeof tg.ready === "function") tg.ready();
  if (typeof tg.expand === "function") tg.expand();

  var back = tg.BackButton;
  if (!back || typeof back.onClick !== "function") return;
  back.onClick(function () {
    if (window.BacklogGlance) window.BacklogGlance.closeDetail();
  });
  document.addEventListener("bg:detail-open", function () { back.show(); });
  document.addEventListener("bg:detail-close", function () { back.hide(); });
})();
