/*
 * Shared motion helper over anime.js v4.
 *
 * Motion here only confirms a state change (a toast arriving, a row leaving, a dialog
 * opening) and is bounded to 150-250ms, ease-out. Nothing animates on page load.
 * anime.js is optional: when it is blocked, or the visitor prefers reduced motion, `run`
 * skips the animation and calls `onDone` at once, so the page is already in its final
 * state and callers never need a second code path.
 */
(function () {
  "use strict";

  var reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

  function canAnimate() {
    return Boolean(window.anime && window.anime.animate) && !reducedMotion.matches;
  }

  // Animate `targets` with anime.animate, or finish immediately when motion is off.
  function run(targets, params, onDone) {
    if (!canAnimate()) {
      if (onDone) onDone();
      return;
    }
    var options = Object.assign({ ease: "outCubic" }, params);
    if (onDone) options.onComplete = onDone;
    window.anime.animate(targets, options);
  }

  window.PayUpMotion = { canAnimate: canAnimate, run: run };
})();
