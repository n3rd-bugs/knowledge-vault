/* Applies the stored theme before the first paint (base.html loads this without defer). */
(function () {
  try {
    var t = localStorage.getItem("kb-theme");
    if (t) document.documentElement.dataset.theme = t;
  } catch (e) { /* private mode */ }
})();
