(() => {
  "use strict";

  const reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const clamp = (n, lo, hi) => Math.max(lo, Math.min(hi, n));
  const easeOut = (p) => 1 - Math.pow(1 - clamp(p, 0, 1), 3);
  const easeInOut = (p) => { p = clamp(p, 0, 1); return p < 0.5 ? 4 * p * p * p : 1 - Math.pow(-2 * p + 2, 3) / 2; };
  const announcer = document.getElementById("announcer");
  const say = (text) => { if (announcer) announcer.textContent = text; };
  let celebrate = () => {};

  // Copy buttons
  document.querySelectorAll("[data-copy]").forEach((button) => {
    button.addEventListener("click", async () => {
      const target = document.getElementById(button.dataset.copy);
      if (!target) return;
      const text = target.textContent.trim();
      try {
        if (navigator.clipboard && window.isSecureContext) await navigator.clipboard.writeText(text);
        else {
          const area = Object.assign(document.createElement("textarea"), { value: text });
          area.style.cssText = "position:fixed;opacity:0";
          document.body.appendChild(area);
          area.select();
          document.execCommand("copy");
          area.remove();
        }
        button.classList.add("copied");
        const label = button.dataset.done && button.querySelector("span");
        const was = label ? label.textContent : "";
        if (label) label.textContent = button.dataset.done;
        say("Copied");
        if (button.classList.contains("primary-copy")) celebrate();
        setTimeout(() => { button.classList.remove("copied"); if (label) label.textContent = was; }, 1600);
      } catch {
        say("Copy failed. Select the text instead.");
      }
    });
  });

  // Nav border once the page moves
  const nav = document.querySelector(".nav");
  const onScrollNav = () => nav && nav.classList.toggle("scrolled", scrollY > 8);
  addEventListener("scroll", onScrollNav, { passive: true });
  onScrollNav();

  // Ships
  const heroCanvas = document.getElementById("harbor-canvas");
  const walkCanvas = document.getElementById("walk-canvas");
  const clearOf = (canvas, el) => () => {
    if (!el) return 0;
    return el.getBoundingClientRect().right - canvas.getBoundingClientRect().left + 40;
  };
  const heroShip = heroCanvas && window.Ship
    ? new Ship(heroCanvas, { mode: "hero", reserve: clearOf(heroCanvas, document.querySelector(".hero-copy")) }) : null;
  const walkShip = walkCanvas && window.Ship
    ? new Ship(walkCanvas, { mode: "walk", reserve: clearOf(walkCanvas, document.querySelector(".captions")) }) : null;
  const slotOf = (ship) => ship.slots === 6 ? 3 : 2;
  let heroVisible = true;
  let walkVisible = false;
  let liftStart = -Infinity;
  let heroBaseValid = false;

  const heroTicker = "a100 $0.507/h · cap $1.00/h · sha256 ok · box closed · nothing left billing · ";
  function heroState(now) {
    const e = now - liftStart;
    const lift = e >= 0 && e < 700 && !reduce ? Math.sin(Math.PI * easeOut(e / 700)) * 2 : 0;
    return { activeSlot: slotOf(heroShip), activeOn: true, ticker: heroTicker, hullName: "barge", lights: true, lift };
  }
  celebrate = () => { liftStart = performance.now(); heroBaseValid = false; };

  const bids = [
    { v: 0.507, c: -30, r: 0, win: true },
    { v: 0.62, c: -17, r: 2 },
    { v: 0.74, c: -4, r: 0 },
    { v: 1.18, c: 8, r: 2 },
    { v: 1.65, c: 19, r: 0 },
  ];

  // One state per step; p is that step's eased progress, so every step starts where the last one ended.
  function walkState(step, p, time) {
    const st = {
      activeSlot: slotOf(walkShip), crane: true, hullName: "exp1", lights: true,
      activeOn: false, activeVisible: true, activeGrey: false, cap: 1,
    };
    switch (step) {
      case 0:
        st.activeVisible = false;
        st.ceiling = "open";
        st.bids = bids;
        st.bidP = p;
        break;
      case 1: {
        const drop = easeInOut(clamp((p - 0.15) / 0.6, 0, 1));
        st.bids = p < 0.35 ? bids : null;
        st.bidP = 1;
        st.bidFade = clamp(1 - p / 0.35, 0, 1);
        st.lift = 12 * (1 - drop);
        st.activeGrey = drop < 1;
        st.activeOn = drop >= 1;
        st.ceiling = p > 0.7 ? "locked" : "open";
        if (p > 0.7) st.label = "a100 $0.507/h";
        break;
      }
      case 2:
        st.activeOn = true;
        st.ceiling = "locked";
        st.crates = { n: 4, p: clamp(p / 0.7, 0, 1) };
        if (p > 0.55) st.okText = "sha256 ok";
        if (p > 0.72) { st.hum = true; st.label = "train"; }
        break;
      case 3: {
        const done = p > 0.6;
        st.crates = { n: 4, p: clamp(p / 0.55, 0, 1), back: true };
        st.activeOn = !done;
        st.activeGrey = done;
        st.hum = !done;
        st.ceiling = done ? "open" : "locked";
        st.label = done ? "closed" : "train";
        st.labelColor = done ? Ship.color.ok : undefined;
        if (p > 0.4) st.okText = "exit 0";
        break;
      }
      case 4:
        st.activeGrey = true;
        st.foreign = true;
        st.scan = clamp(p / 0.6, 0, 1);
        st.label = p > 0.6 ? "0 left billing" : "closed";
        st.labelColor = Ship.color.ok;
        st.wake = p > 0.7;
        st.sail = -easeInOut(clamp((p - 0.7) / 0.3, 0, 1)) * 6;
        break;
    }
    return st;
  }

  // Story: scroll sets a target, the frame loop eases toward it
  const track = document.querySelector(".story-track");
  const caps = [...document.querySelectorAll(".cap")];
  const goButtons = [...document.querySelectorAll("[data-go]")];
  const N = caps.length;
  let target = 0;
  let shown = 0;
  let currentStep = -1;

  function readTarget() {
    if (!track) return;
    const r = track.getBoundingClientRect();
    const run = Math.max(1, r.height - innerHeight);
    target = clamp(-r.top / run, 0, 1) * N;
  }

  function setStep(i) {
    if (i === currentStep) return;
    currentStep = i;
    caps.forEach((c, k) => c.classList.toggle("on", k === i));
    goButtons.forEach((b, k) => {
      if (k === i) b.setAttribute("aria-current", "true");
      else b.removeAttribute("aria-current");
    });
  }

  function renderStory(time) {
    const pos = clamp(shown, 0, N - 1e-4);
    const step = Math.floor(pos);
    // Each step animates over its first 75%, then holds so the reader can take it in.
    const p = easeOut(clamp((pos - step) / 0.75, 0, 1));
    setStep(step);
    goButtons.forEach((b, k) => b.style.setProperty("--fill", `${clamp(shown - k, 0, 1) * 100}%`));
    if (walkShip) walkShip.draw(walkState(step, p, time), time);
  }

  goButtons.forEach((b) => b.addEventListener("click", () => {
    if (!track) return;
    const run = track.offsetHeight - innerHeight;
    const top = track.getBoundingClientRect().top + scrollY;
    const k = Number(b.dataset.go);
    scrollTo({ top: top + run * ((k + 0.78) / N), behavior: reduce ? "auto" : "smooth" });
  }));

  if ("IntersectionObserver" in window) {
    if (heroCanvas) new IntersectionObserver(([e]) => { heroVisible = e.isIntersecting; }).observe(heroCanvas);
    if (walkCanvas) new IntersectionObserver(([e]) => { walkVisible = e.isIntersecting; }).observe(walkCanvas);
  }

  let lastHero = -Infinity;
  let lastWalk = -Infinity;
  function frame(now) {
    const time = now / 1000;
    if (!document.hidden) {
      if (heroShip && heroVisible && now - lastHero >= 33) {
        lastHero = now;
        const lifting = now - liftStart < 700;
        const st = heroState(now);
        st.partial = !lifting && heroBaseValid;
        heroBaseValid = !lifting;
        heroShip.draw(st, time);
      }
      if (walkShip && walkVisible) {
        const delta = target - shown;
        shown = Math.abs(delta) < 0.0005 ? target : shown + delta * 0.14;
        if (now - lastWalk >= 33) { lastWalk = now; renderStory(time); }
      }
    }
    requestAnimationFrame(frame);
  }

  function start() {
    if (heroShip) { heroShip.resize(); heroBaseValid = false; heroCanvas.classList.add("ready"); }
    if (walkShip) walkShip.resize();
    readTarget();
    shown = target;
    if (reduce) {
      if (heroShip) heroShip.draw(heroState(0), 0);
      renderStory(0);
    } else requestAnimationFrame(frame);
  }

  addEventListener("scroll", () => {
    readTarget();
    if (reduce) { shown = target; renderStory(0); }
  }, { passive: true });
  addEventListener("resize", () => {
    if (heroShip) { heroShip.resize(); heroBaseValid = false; }
    if (walkShip) walkShip.resize();
    readTarget();
    if (reduce) { if (heroShip) heroShip.draw(heroState(0), 0); renderStory(0); }
  });
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(start);
  else start();

  // Reveal on enter, once
  const reveals = [...document.querySelectorAll(".reveal")];
  if ("IntersectionObserver" in window && !reduce) {
    const io = new IntersectionObserver((entries) => {
      entries.forEach((e) => {
        if (!e.isIntersecting) return;
        e.target.classList.add("in");
        io.unobserve(e.target);
      });
    }, { rootMargin: "0px 0px -12% 0px" });
    reveals.forEach((el) => io.observe(el));
  } else reveals.forEach((el) => el.classList.add("in"));

  // Current section in nav
  const links = new Map([...document.querySelectorAll("[data-nav]")].map((a) => [a.dataset.nav, a]));
  if ("IntersectionObserver" in window) {
    const io = new IntersectionObserver((entries) => {
      entries.forEach((e) => {
        if (!e.isIntersecting) return;
        links.forEach((a) => a.removeAttribute("aria-current"));
        const a = links.get(e.target.id);
        if (a) a.setAttribute("aria-current", "true");
      });
    }, { rootMargin: "-45% 0px -50% 0px" });
    links.forEach((_, id) => { const s = document.getElementById(id); if (s) io.observe(s); });
  }
})();
