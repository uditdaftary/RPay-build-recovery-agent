/*
 * The guided demo: shows the six server-rendered steps one at a time, and asks the live model
 * for the decision when step 2 opens.
 *
 * Everything the page says is already in the HTML. Without this script the six steps are
 * stacked and the decision shown is the offline stand-in's, labelled as such. With it, a live
 * answer replaces the stand-in's panels as a whole (decision, message and log together), so a
 * live decision and a stand-in message are never on screen at once. There is deliberately no
 * control that jumps to the last step: Back and Next are the only way to move.
 */
(function () {
  "use strict";

  var root = document.getElementById("demo");
  if (!root) return;

  var steps = Array.prototype.slice.call(root.querySelectorAll(".demo-step"));
  var stops = Array.prototype.slice.call(root.querySelectorAll(".demo-track__stop"));
  var controls = document.getElementById("demo-controls");
  var backButton = document.getElementById("demo-back");
  var nextButton = document.getElementById("demo-next");
  var position = document.getElementById("demo-position");
  var total = steps.length;
  var labels = stops.map(function (stop) {
    return stop.querySelector(".demo-track__label").textContent;
  });

  var current = 0;
  var furthest = 1;
  var liveRequested = false;

  var slots = {
    decision: document.getElementById("slot-decision"),
    message: document.getElementById("slot-message"),
    log: document.getElementById("slot-log"),
  };

  function stepFromHash() {
    var match = /^#step-(\d+)$/.exec(window.location.hash);
    return match ? parseInt(match[1], 10) : null;
  }

  function show(n, moveFocus) {
    current = n;
    steps.forEach(function (step, index) {
      step.hidden = index + 1 !== n;
    });
    stops.forEach(function (stop, index) {
      stop.classList.toggle("is-done", index + 1 < n);
      if (index + 1 === n) {
        stop.setAttribute("aria-current", "step");
      } else {
        stop.removeAttribute("aria-current");
      }
    });
    position.textContent = "Step " + n + " of " + total + ": " + labels[n - 1];
    backButton.disabled = n === 1;
    // The last step ends in its own "Enter the app" button, so Next has nowhere to go.
    nextButton.hidden = n === total;

    var step = steps[n - 1];
    PayUpMotion.run(step, { opacity: [0, 1], translateY: [8, 0], duration: 200 });
    if (moveFocus) {
      var heading = step.querySelector("h2");
      if (heading) heading.focus();
    }
    if (n === 2) requestLive();
  }

  function go(n) {
    if (n < 1 || n > total || n === current) return;
    if (n > furthest) furthest = n;
    // A history entry per step, so the browser's Back button steps back through the demo.
    window.history.pushState(null, "", "#step-" + n);
    show(n, true);
  }

  backButton.addEventListener("click", function () {
    go(current - 1);
  });
  nextButton.addEventListener("click", function () {
    go(current + 1);
  });
  window.addEventListener("popstate", function () {
    var n = stepFromHash() || 1;
    // Only steps already reached: a pasted #step-6 does not skip the walk-through.
    if (n <= furthest && n !== current) show(n, true);
  });

  // ---- The live decision -------------------------------------------------

  function note(text, className) {
    var paragraph = document.createElement("p");
    paragraph.className = className;
    paragraph.textContent = text;
    return paragraph;
  }

  function setBusy(busy) {
    Object.keys(slots).forEach(function (name) {
      if (busy) {
        slots[name].setAttribute("aria-busy", "true");
      } else {
        slots[name].removeAttribute("aria-busy");
      }
    });
  }

  function updateNavBudget(body) {
    var status = document.getElementById("live-status");
    if (!status) return;
    var state = body.live_available ? "on" : "off";
    status.setAttribute("data-state", state);
    var text = status.querySelector(".live-status__text");
    if (text) text.textContent = "Live model " + state;
    if (typeof body.remaining_usd === "number") {
      var budget = status.querySelector(".live-status__budget");
      if (!budget) {
        budget = document.createElement("span");
        budget.className = "live-status__budget";
        status.appendChild(budget);
      }
      budget.textContent = "USD " + body.remaining_usd.toFixed(2) + " left";
    }
  }

  function updateResolutionPage(path) {
    if (!path) return;
    var frame = document.getElementById("resolution-frame");
    var link = document.getElementById("resolution-link");
    if (frame && frame.getAttribute("src") !== path) frame.setAttribute("src", path);
    if (link) link.setAttribute("href", path);
  }

  function requestLive() {
    if (liveRequested || root.getAttribute("data-live-available") !== "true") return;
    liveRequested = true;

    var saved = {};
    Object.keys(slots).forEach(function (name) {
      saved[name] = slots[name].innerHTML;
      slots[name].replaceChildren(
        note(
          name === "decision"
            ? "Asking the live model. This can take up to 45 seconds."
            : "Waiting for the decision.",
          "state"
        )
      );
    });
    setBusy(true);

    fetch(root.getAttribute("data-decision-url"), {
      method: "POST",
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    })
      .then(function (response) {
        return response
          .json()
          .catch(function () {
            return {};
          })
          .then(function (body) {
            if (!response.ok) throw new Error(body.error || "HTTP " + response.status);
            return body;
          });
      })
      .then(function (body) {
        // Markup the server rendered from the same Jinja macros as the first paint, with
        // autoescaping on, so model-written text inside it is already escaped.
        slots.decision.innerHTML = body.decision_html;
        slots.message.innerHTML = body.message_html;
        slots.log.innerHTML = body.log_html;
        var intro = document.getElementById("decision-intro");
        if (intro) {
          intro.textContent =
            "Asked when this step opened. The label on each panel says who answered, because a visit that runs out of live budget falls back to the stand-in.";
        }
        updateNavBudget(body);
        updateResolutionPage(body.resolution_path);
      })
      .catch(function (error) {
        // Put the offline panels back exactly as they were, and say why.
        Object.keys(slots).forEach(function (name) {
          slots[name].innerHTML = saved[name];
        });
        slots.decision.insertBefore(
          note(
            "The live request failed (" + error.message + "). The panels show the offline stand-in's decision, as labelled.",
            "callout callout-fault"
          ),
          slots.decision.firstChild
        );
      })
      .then(function () {
        setBusy(false);
      });
  }

  // ---- Start --------------------------------------------------------------

  root.classList.add("is-stepper");
  controls.hidden = false;
  if (stepFromHash()) {
    // A pasted or reloaded #step-N starts at step 1; drop the hash so Back stays honest.
    window.history.replaceState(null, "", window.location.pathname + window.location.search);
  }
  show(1, false);
})();
