/*
 * Home page behaviour. Four independent pieces, each a no-op when its markup is absent:
 *
 *   1. The lever frame: pull a lever and the frame answers from the server-rendered detail
 *      for that lever. A locked lever resists, a free lever moves, the lever the agent threw
 *      lights the route. All text comes from the markup; this file holds no data.
 *   2. The story: the step in view takes the stage and lights its station on the rail.
 *   3. The backdrops: posters always; a muted video whose time follows scroll, never
 *      played, only on wide screens and only when motion is allowed.
 *   4. The board: the agent's column resolves once, when the board scrolls into view.
 *
 * Without this file the page is complete: levers are buttons with their state in text, the
 * story reads top to bottom, and every figure is in the markup.
 */
(function () {
  "use strict";

  var reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  var wideScreen = window.matchMedia("(min-width: 769px)");

  function clamp01(value) {
    return Math.min(1, Math.max(0, value));
  }

  // ---- 1. The lever frame ----------------------------------------------------------
  function initFrame() {
    var frame = document.getElementById("frame");
    var readout = document.getElementById("readout");
    if (!frame || !readout) return;

    var items = Array.prototype.slice.call(frame.querySelectorAll("[data-lever-item]"));
    var idleContent = Array.prototype.map.call(readout.childNodes, function (node) {
      return node.cloneNode(true);
    });
    var pulled = null; // the free lever currently pulled, thrown or not

    // What each lever's state text said before anything was pulled.
    var restingText = new Map();
    items.forEach(function (item) {
      var stateText = item.querySelector("[data-lever-state]");
      if (stateText) restingText.set(item, stateText.textContent);
    });

    function leverOf(item) {
      return item.querySelector(".lever");
    }

    function show(nodes) {
      readout.replaceChildren.apply(readout, nodes);
    }

    // On a short screen the readout sits below the fold. Bring it into view only when it is
    // not already, so a laptop that fits the whole frame never scrolls.
    function keepInView(element) {
      var box = element.getBoundingClientRect();
      if (box.top >= 0 && box.bottom <= window.innerHeight) return;
      element.scrollIntoView({ block: "nearest", behavior: reducedMotion.matches ? "auto" : "smooth" });
    }

    function showDetail(strategy) {
      var source = frame.querySelector('[data-detail="' + strategy + '"]');
      if (!source) return;
      show(
        Array.prototype.map.call(source.childNodes, function (node) {
          return node.cloneNode(true);
        })
      );
      keepInView(readout);
    }

    function setCurrent(item) {
      items.forEach(function (other) {
        other.classList.toggle("is-current", other === item);
      });
    }

    function setPull(item, pull) {
      item.setAttribute("data-pull", pull);
      var button = leverOf(item);
      var stateText = item.querySelector("[data-lever-state]");
      if (button.hasAttribute("aria-pressed")) {
        button.setAttribute("aria-pressed", pull === "rest" ? "false" : "true");
      }
      if (!stateText) return;
      if (pull === "rest") {
        stateText.textContent = restingText.get(item);
      } else if (pull === "thrown") {
        stateText.textContent =
          "Pulled. This is the lever the agent threw. The route is lit to the resolution page. Press to return it.";
      } else {
        stateText.textContent = "Pulled. The agent did not throw this lever. Press to return it.";
      }
    }

    // The track is decorative. Its resolution-page station is a mouse target only, so it stays
    // out of the tab order and the readout carries the keyboard and screen reader link.
    function setRoute(lit) {
      frame.classList.toggle("is-routed", lit);
    }

    function resist(item) {
      item.classList.remove("is-resisting");
      // Reading a layout property restarts the keyframes when the same lever is pulled twice.
      void item.offsetWidth;
      item.classList.add("is-resisting");
      window.setTimeout(function () {
        item.classList.remove("is-resisting");
      }, 400);
    }

    function release(item) {
      var wasThrown = item.getAttribute("data-pull") === "thrown";
      setPull(item, "rest");
      if (wasThrown) setRoute(false);
      if (pulled === item) pulled = null;
    }

    function onPull(item) {
      var strategy = item.getAttribute("data-lever-item");
      setCurrent(item);

      if (item.getAttribute("data-state") === "locked") {
        resist(item);
        showDetail(strategy);
        return;
      }

      if (item.getAttribute("data-pull") !== "rest") {
        release(item);
        setCurrent(null);
        show(
          idleContent.map(function (node) {
            return node.cloneNode(true);
          })
        );
        return;
      }

      if (pulled && pulled !== item) release(pulled);
      var thrown = leverOf(item).hasAttribute("data-chosen");
      setPull(item, thrown ? "thrown" : "pulled");
      pulled = item;
      setRoute(thrown);
      showDetail(strategy);
    }

    items.forEach(function (item) {
      leverOf(item).addEventListener("click", function () {
        onPull(item);
      });
    });
  }

  // ---- 2. The story -----------------------------------------------------------------
  var story = {
    root: null,
    steps: [],
    panels: [],
    rail: null,
    active: -1,
  };

  function initStory() {
    story.root = document.getElementById("story");
    if (!story.root) return;
    story.steps = Array.prototype.slice.call(story.root.querySelectorAll(".step"));
    story.panels = Array.prototype.slice.call(story.root.querySelectorAll(".case__panel"));
    story.rail = story.root.querySelector(".story__steps");
    activateStep(0);
  }

  function activateStep(index) {
    if (index === story.active) return;
    story.active = index;
    story.steps.forEach(function (step, position) {
      step.classList.toggle("is-active", position <= index);
    });
    story.panels.forEach(function (panel, position) {
      var on = position === index;
      var was = panel.classList.contains("is-active");
      panel.classList.toggle("is-active", on);
      if (on && !was) {
        window.PayUpMotion.run(panel, { translateY: [8, 0], duration: 200 });
      }
    });
    // Steps 1 and 2 are the frame; 3 and 4 are the decision and its route.
    story.root.setAttribute("data-phase", index >= 2 ? "route" : "interlock");
  }

  function updateStory() {
    if (!story.root) return;
    var midline = window.innerHeight * 0.5;
    var current = 0;
    story.steps.forEach(function (step, position) {
      if (step.getBoundingClientRect().top < midline) current = position;
    });
    activateStep(current);

    var rail = story.rail.getBoundingClientRect();
    story.rail.style.setProperty("--story-progress", clamp01((midline - rail.top) / rail.height).toFixed(3));
  }

  // ---- 3. Backdrops -----------------------------------------------------------------
  var videos = {}; // backdrop name -> <video>

  function videosAllowed() {
    return wideScreen.matches && !reducedMotion.matches;
  }

  function addVideo(backdrop) {
    var name = backdrop.getAttribute("data-backdrop");
    if (videos[name]) return;
    var video = document.createElement("video");
    video.className = "backdrop__video";
    video.muted = true;
    video.setAttribute("muted", "");
    video.playsInline = true;
    video.preload = "auto";
    video.disablePictureInPicture = true;
    video.tabIndex = -1;
    video.setAttribute("aria-hidden", "true");
    // A seek is skipped while the video has no metadata or is still seeking, so catch up
    // when either finishes instead of waiting for the next scroll event.
    video.addEventListener("loadedmetadata", scheduleUpdate);
    video.addEventListener("seeked", scheduleUpdate);
    video.src = "/static/video/" + name + ".mp4";
    backdrop.insertBefore(video, backdrop.querySelector(".backdrop__veil"));
    videos[name] = video;
  }

  function dropVideos() {
    Object.keys(videos).forEach(function (name) {
      videos[name].remove();
      delete videos[name];
    });
  }

  // Video time follows scroll. Never played: a loop would be idle motion.
  function seek(name, progress) {
    var video = videos[name];
    if (!video || video.readyState < 1 || !video.duration || video.seeking) return;
    var target = clamp01(progress) * (video.duration - 0.05);
    if (Math.abs(video.currentTime - target) > 0.03) video.currentTime = target;
  }

  // The poster is the first frame, so no video is fetched until the visitor scrolls. The hero
  // clip (2.7 MB) follows the first scroll; the story's two (5 MB between them) wait a little
  // longer, until the hero is mostly behind the visitor.
  function addVideosForScrollPosition() {
    var scrolled = window.scrollY;
    var wanted = [];
    if (scrolled > 0) wanted.push('[data-scrub-section="hero"] [data-backdrop]');
    if (scrolled >= 120) wanted.push('[data-scrub-section="story"] [data-backdrop]');
    wanted.forEach(function (selector) {
      Array.prototype.forEach.call(document.querySelectorAll(selector), addVideo);
    });
  }

  function updateBackdrops() {
    if (!videosAllowed()) return;
    addVideosForScrollPosition();
    var hero = document.getElementById("hero");
    if (hero) seek("cabin", window.scrollY / hero.offsetHeight);
    if (story.root) {
      var box = story.root.getBoundingClientRect();
      var span = box.height - window.innerHeight;
      var progress = span > 0 ? clamp01(-box.top / span) : 0;
      seek("interlock", progress / 0.5);
      seek("route", (progress - 0.5) / 0.5);
    }
  }

  function syncVideos() {
    if (!videosAllowed()) dropVideos();
  }

  // ---- 4. The board -----------------------------------------------------------------
  function initBoard() {
    var board = document.querySelector("[data-board]");
    if (!board || !window.PayUpMotion.canAnimate() || !("IntersectionObserver" in window)) return;
    var cells = board.querySelectorAll("[data-board-agent]");
    var watcher = new IntersectionObserver(
      function (entries) {
        if (!entries.some(function (entry) { return entry.isIntersecting; })) return;
        watcher.disconnect();
        window.PayUpMotion.run(
          cells,
          { opacity: [0, 1], translateX: [-8, 0], duration: 200, delay: window.anime.stagger(25) },
          function () {
            Array.prototype.forEach.call(cells, function (cell) {
              cell.style.opacity = "";
              cell.style.transform = "";
            });
          }
        );
      },
      { threshold: 0.15 }
    );
    // Hidden only after the observer is armed, so a failure above leaves the column visible.
    watcher.observe(board);
    Array.prototype.forEach.call(cells, function (cell) {
      cell.style.opacity = "0";
    });
  }

  // ---- Scroll plumbing ----------------------------------------------------------------
  var queued = false;

  function scheduleUpdate() {
    if (queued) return;
    queued = true;
    window.requestAnimationFrame(function () {
      queued = false;
      updateStory();
      updateBackdrops();
    });
  }

  function start() {
    initFrame();
    initStory();
    initBoard();
    syncVideos();
    scheduleUpdate();
    window.addEventListener("scroll", scheduleUpdate, { passive: true });
    window.addEventListener("resize", scheduleUpdate);
    [reducedMotion, wideScreen].forEach(function (query) {
      query.addEventListener("change", function () {
        syncVideos();
        scheduleUpdate();
      });
    });
  }

  start();
})();
