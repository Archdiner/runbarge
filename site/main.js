(() => {
  "use strict";

  const reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const announcer = document.getElementById("announcer");
  const say = (text) => { if (announcer) announcer.textContent = text; };
  const clamp = (n, lo, hi) => Math.max(lo, Math.min(hi, n));
  let celebrateHero = () => {};

  document.querySelectorAll("[data-copy]").forEach((button) => {
    button.addEventListener("click", async () => {
      const target = document.getElementById(button.dataset.copy);
      if (!target) return;
      const text = target.textContent.trim();
      try {
        if (navigator.clipboard && window.isSecureContext) await navigator.clipboard.writeText(text);
        else {
          const area = document.createElement("textarea");
          area.value = text;
          area.setAttribute("readonly", "");
          area.style.position = "fixed";
          area.style.opacity = "0";
          document.body.appendChild(area);
          area.select();
          document.execCommand("copy");
          area.remove();
        }
        button.classList.add("copied");
        say("Copied");
        if (button.classList.contains("primary-copy")) celebrateHero();
        setTimeout(() => button.classList.remove("copied"), 1400);
      } catch {
        say("Copy failed. Select the text instead.");
      }
    });
  });

  function initTabs(list, onChange) {
    if (!list) return;
    const tabs = [...list.querySelectorAll('[role="tab"]')];
    if (!tabs.length) return;
    const underline = document.createElement("span");
    underline.className = "tab-underline";
    underline.setAttribute("aria-hidden", "true");
    list.prepend(underline);

    const move = (tab) => {
      const lr = list.getBoundingClientRect();
      const r = tab.getBoundingClientRect();
      underline.style.transform = `translateX(${r.left - lr.left}px) scaleX(${r.width})`;
    };
    const activate = (tab) => {
      tabs.forEach((t) => {
        const selected = t === tab;
        t.setAttribute("aria-selected", String(selected));
        t.tabIndex = selected ? 0 : -1;
      });
      move(tab);
      if (onChange) onChange(tab);
    };
    tabs.forEach((tab, i) => {
      tab.addEventListener("click", () => activate(tab));
      tab.addEventListener("keydown", (event) => {
        if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
        event.preventDefault();
        let next = i;
        if (event.key === "ArrowRight") next = (i + 1) % tabs.length;
        if (event.key === "ArrowLeft") next = (i - 1 + tabs.length) % tabs.length;
        if (event.key === "Home") next = 0;
        if (event.key === "End") next = tabs.length - 1;
        tabs[next].focus();
        activate(tabs[next]);
      });
    });
    addEventListener("resize", () => move(tabs.find((t) => t.getAttribute("aria-selected") === "true") || tabs[0]));
    tabs.forEach((tab, i) => { tab.tabIndex = i === 0 ? 0 : -1; });
    requestAnimationFrame(() => move(tabs[0]));
    return activate;
  }

  const setupLabel = document.getElementById("setup-label");
  const setupPanel = document.getElementById("setup-panel");
  const setupPrompt = document.getElementById("setup-prompt");
  initTabs(document.querySelector(".agent-tabs"), (tab) => {
    if (!setupLabel || !setupPanel || !setupPrompt) return;
    setupPrompt.classList.add("switching");
    setTimeout(() => {
      setupLabel.textContent = `Copy setup prompt for ${tab.dataset.agent}`;
      setupPanel.setAttribute("aria-labelledby", tab.id);
      setupPrompt.classList.remove("switching");
    }, reduce ? 0 : 120);
  });

  document.querySelectorAll("[data-tabs]").forEach((box) => {
    const list = box.querySelector(".tab-list");
    const tabs = [...box.querySelectorAll('[role="tab"]')];
    const panels = tabs.map((tab) => document.getElementById(tab.getAttribute("aria-controls"))).filter(Boolean);
    const activate = initTabs(list, (tab) => {
      panels.forEach((panel) => { panel.hidden = panel.id !== tab.getAttribute("aria-controls"); });
    });
    panels.forEach((panel, i) => { panel.hidden = i !== 0; });
    if (activate) activate(tabs[0]);
  });

  const heroCanvas = document.getElementById("harbor-canvas");
  const walkCanvas = document.getElementById("walk-canvas");
  const heroShip = heroCanvas ? new Ship(heroCanvas, { mode: "hero" }) : null;
  const walkShip = walkCanvas ? new Ship(walkCanvas, { mode: "walk" }) : null;
  let heroHover = -1;
  let heroLiftStart = -Infinity;
  let walkProgress = 0;
  let boots = 1;
  let restartAt = -10;
  let heroVisible = true;
  let walkVisible = true;
  let currentStep = -1;
  let heroBaseValid = false;

  const activeSlot = (ship) => ship.slots === 6 ? 3 : 2;
  const shipTicker = "a100 $0.507/h on 2026-12-08 · cap $1.00/h · sha256 ok · box closed · ";

  function heroState(now) {
    const elapsed = now - heroLiftStart;
    const lift = elapsed >= 0 && elapsed < 520 && !reduce ? Math.sin(Math.PI * elapsed / 520) : 0;
    return {
      activeSlot: activeSlot(heroShip), activeOn: true, ticker: shipTicker,
      hullName: "barge", lights: true, crane: false, hover: heroHover, lift,
    };
  }

  function drawHeroReduced() {
    if (heroShip && reduce) heroShip.draw(heroState(performance.now()), 0);
  }

  function drawWalkReduced() {
    if (walkShip && reduce && currentStep >= 0) walkShip.draw(walkState(currentStep, walkProgress, 0), 0);
  }

  celebrateHero = () => {
    heroLiftStart = performance.now();
    drawHeroReduced();
  };

  const tip = document.getElementById("canvas-tip");
  if (heroCanvas && heroShip) {
    document.querySelector(".hero").addEventListener("pointermove", (event) => {
      const rect = heroCanvas.getBoundingClientRect();
      const x = event.clientX - rect.left;
      const y = event.clientY - rect.top;
      const hit = heroShip.hit(x, y);
      heroHover = hit;
      if (tip) {
        tip.hidden = hit < 0;
        tip.classList.toggle("show", hit >= 0);
        if (hit >= 0) {
          const active = hit === activeSlot(heroShip);
          tip.textContent = active ? "leased: one Akash deployment under your cap" : "a GPU box: one Akash deployment";
          tip.style.left = `${clamp(x + 14, 12, Math.max(12, rect.width - 250))}px`;
          tip.style.top = `${clamp(y + 14, 12, Math.max(12, rect.height - 58))}px`;
        }
      }
      drawHeroReduced();
    });
    document.querySelector(".hero").addEventListener("pointerleave", () => {
      heroHover = -1;
      if (tip) {
        tip.hidden = true;
        tip.classList.remove("show");
      }
      drawHeroReduced();
    });
  }

  const bidEls = [...document.querySelectorAll(".bid")];
  const bidOffsets = [[-30, 0], [-18, 2], [-6, 0], [6, 2], [16, 0]];
  const cheapestBid = Math.min(...bidEls.map((el) => Number(el.dataset.price)));
  const sampleBids = bidEls.map((el, i) => ({
    v: Number(el.dataset.price), c: bidOffsets[i][0], r: bidOffsets[i][1], win: Number(el.dataset.price) === cheapestBid,
  }));
  const stepTickers = [
    "setup: version, key, balance, network, open boxes",
    "demo: prove the loop, then close the box",
    "quote: read bids, close, cost nothing",
    "up: intent first, acceptable bid under the cap",
    "put: 1 MB chunks, sha256 before rename",
    "sh: one short request",
    "exec --resume: exit code in jobs/train.exit",
    "status: logs by offset, cost by wallclock",
    "wait --get --down: results safe, billing stopped",
    "ls and gc: foreign deployments reported only",
    "ledger: evidence per provider",
  ];

  function walkState(index, progress, time) {
    const slot = activeSlot(walkShip);
    const state = {
      activeSlot: slot, ticker: `${stepTickers[index]} · `, crane: true, dock: true,
      hullName: "exp1", lights: true, activeOn: false, activeVisible: true,
      activeGrey: false, cap: 1,
    };
    const eased = 1 - Math.pow(1 - clamp(progress, 0, 1), 3);
    switch (index) {
      case 0:
        state.activeVisible = false;
        state.lights = progress > 0.25;
        state.sail = -(1 - eased) * 14;
        break;
      case 1:
        state.activeOn = progress < 0.86;
        state.activeGrey = progress >= 0.86;
        state.sail = Math.sin(clamp(progress, 0, 1) * Math.PI * 2) * 5;
        state.label = progress < 0.86 ? "demo" : "closed";
        state.labelColor = progress < 0.86 ? Ship.color.orangeMuted : Ship.color.ok;
        break;
      case 2:
        state.activeVisible = false;
        state.bids = sampleBids;
        state.bidP = progress;
        state.ceiling = "open";
        break;
      case 3:
        state.lift = 8 * (1 - clamp(progress / 0.58, 0, 1));
        state.activeOn = progress > 0.5;
        state.activeGrey = progress <= 0.5;
        state.ceiling = progress > 0.68 ? "locked" : "open";
        state.label = progress > 0.68 ? "a100 $0.507/h" : "";
        state.bids = progress < 0.3 ? sampleBids : null;
        state.bidP = 1;
        break;
      case 4:
        state.activeOn = true;
        state.ceiling = "locked";
        state.crates = { n: 5, p: progress };
        if (progress > 0.82) state.okText = "sha256 ok";
        break;
      case 5:
        state.activeOn = true;
        state.ceiling = "locked";
        state.flicker = progress > 0.42 && progress < 0.58;
        state.side = "one request";
        state.sideColor = Ship.color.mist;
        break;
      case 6:
        state.activeOn = true;
        state.ceiling = "locked";
        state.hum = true;
        state.label = "train";
        state.side = `boot ${boots}`;
        state.sideColor = boots > 1 ? Ship.color.orange : Ship.color.mist;
        state.flicker = time - restartAt < 0.9;
        break;
      case 7:
        state.activeOn = true;
        state.ceiling = "locked";
        state.hum = true;
        state.label = "train";
        state.side = "$0.507/h x time";
        state.sideColor = Ship.color.orangeMuted;
        break;
      case 8:
        state.crates = { n: 5, p: progress, back: true };
        state.activeOn = progress < 0.62;
        state.activeGrey = progress >= 0.62;
        state.ceiling = progress < 0.72 ? "locked" : "open";
        if (progress > 0.45) state.okText = "sha256 ok";
        if (progress >= 0.62) {
          state.label = "closed";
          state.labelColor = Ship.color.ok;
        }
        break;
      case 9:
        state.activeGrey = true;
        state.foreign = true;
        state.scan = clamp(progress * 1.2 - 0.1, 0, 1);
        state.label = "closed";
        state.labelColor = Ship.color.ok;
        break;
      case 10:
        state.activeGrey = true;
        state.wake = true;
        state.sail = -eased * 7;
        break;
    }
    return state;
  }

  if ("IntersectionObserver" in window) {
    if (heroCanvas) new IntersectionObserver((entries) => { heroVisible = entries[0].isIntersecting; }).observe(heroCanvas);
    if (walkCanvas) new IntersectionObserver((entries) => { walkVisible = entries[0].isIntersecting; }).observe(walkCanvas);
  }

  let lastHeroFrame = -Infinity;
  let lastWalkFrame = -Infinity;
  function shipFrame(now) {
    const time = now / 1000;
    if (!document.hidden) {
      const lifting = now - heroLiftStart < 520;
      const heroInterval = lifting || heroHover >= 0 ? 33 : 100;
      if (heroShip && heroVisible && now - lastHeroFrame > heroInterval) {
        lastHeroFrame = now;
        const interactive = lifting || heroHover >= 0;
        const state = heroState(now);
        state.partial = !interactive && heroBaseValid;
        heroBaseValid = !interactive;
        heroShip.draw(state, time);
      }
      if (walkShip && walkVisible && currentStep >= 0 && now - lastWalkFrame > 33) {
        lastWalkFrame = now;
        walkShip.draw(walkState(currentStep, walkProgress, time), time);
      }
    }
    if (!reduce) requestAnimationFrame(shipFrame);
  }

  function startShips() {
    if (heroShip) { heroShip.resize(); heroBaseValid = false; }
    if (walkShip) walkShip.resize();
    if (reduce) {
      drawHeroReduced();
      drawWalkReduced();
    } else {
      requestAnimationFrame(shipFrame);
    }
  }
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(startShips);
  else startShips();
  addEventListener("resize", () => {
    if (heroShip) { heroShip.resize(); heroBaseValid = false; }
    if (walkShip) walkShip.resize();
    drawHeroReduced();
    drawWalkReduced();
  });

  // Typing length derives from scroll progress, so scrubbing backward un-types it.
  const walkthrough = document.querySelector(".walkthrough");
  const stepEls = [...document.querySelectorAll(".step")];
  const railLinks = [...document.querySelectorAll(".progress-rail a")];
  const terminal = document.getElementById("terminal-text");
  const prevButton = document.getElementById("prev-step");
  const nextButton = document.getElementById("next-step");
  const steps = stepEls.map((el) => ({
    el,
    command: (el.querySelector(".step-command code") || {}).textContent?.trim() || "",
    output: (el.querySelector(".step-output")?.content || el.querySelector(".step-output") || { textContent: "" }).textContent.trim(),
  }));
  let ticking = false;

  function stepProgress(el, mid) {
    const rect = el.getBoundingClientRect();
    return clamp((mid - rect.top) / Math.max(1, rect.height), 0, 1);
  }

  function renderTerminal(index, progress) {
    if (!terminal || !steps[index]) return;
    const { command, output } = steps[index];
    const typedLength = reduce ? command.length : Math.floor(clamp(progress * 1.45, 0, 1) * command.length);
    const typed = command.slice(0, typedLength);
    const shell = typed ? `$ ${typed}` : "$";
    const cursor = !reduce && typedLength < command.length ? "_" : "";
    const finished = typedLength >= command.length && progress > 0.66;
    terminal.textContent = shell + cursor + (finished && output ? `\n${output}` : "");
  }

  function updateWalk() {
    ticking = false;
    if (!steps.length) return;
    const mobile = innerWidth < 980;
    const mid = innerHeight * (mobile ? 0.68 : 0.52);
    let index = 0;
    steps.forEach((step, i) => {
      const rect = step.el.getBoundingClientRect();
      if (rect.top <= mid) index = i;
    });
    const progress = stepProgress(steps[index].el, mid);
    walkProgress = progress;
    if (index !== currentStep) {
      currentStep = index;
      stepEls.forEach((el, i) => el.classList.toggle("active", i === index));
      railLinks.forEach((link, i) => {
        if (i === index) link.setAttribute("aria-current", "true");
        else link.removeAttribute("aria-current");
      });
      if (prevButton) prevButton.disabled = index === 0;
      if (nextButton) nextButton.disabled = index === steps.length - 1;
    }
    renderTerminal(index, progress);
    drawWalkReduced();
  }

  function requestWalkUpdate() {
    if (!ticking) {
      ticking = true;
      requestAnimationFrame(updateWalk);
    }
  }

  function goStep(index) {
    const target = steps[clamp(index, 0, steps.length - 1)];
    if (!target) return;
    target.el.scrollIntoView({ behavior: reduce ? "auto" : "smooth", block: "center" });
  }

  if (steps.length) {
    stepEls[0].classList.add("active");
    addEventListener("scroll", requestWalkUpdate, { passive: true });
    addEventListener("resize", requestWalkUpdate);
    requestWalkUpdate();
    if (prevButton) prevButton.addEventListener("click", () => goStep(currentStep - 1));
    if (nextButton) nextButton.addEventListener("click", () => goStep(currentStep + 1));
    walkthrough.addEventListener("keydown", (event) => {
      if (!["ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp"].includes(event.key)) return;
      if (event.target.matches("input, textarea, select")) return;
      event.preventDefault();
      const delta = event.key === "ArrowRight" || event.key === "ArrowDown" ? 1 : -1;
      goStep(currentStep + delta);
    });
  }

  const restartButton = document.querySelector('[data-action="restart"]');
  if (restartButton) {
    restartButton.addEventListener("click", () => {
      boots += 1;
      restartAt = performance.now() / 1000;
      drawWalkReduced();
      say(`Container restarted. Boot ${boots}; job resumed from its checkpoint.`);
    });
  }

  const capRange = document.getElementById("cap-range");
  const capOut = document.getElementById("cap-out");
  const hoursInput = document.getElementById("hours-input");
  const budgetInput = document.getElementById("budget-input");
  const worstOut = document.getElementById("worst-out");
  const budgetState = document.getElementById("budget-state");
  const ceilingLab = document.querySelector(".ceiling-lab");
  const bids = bidEls;
  let wasRefused = null;

  function money(n) { return `$${n.toFixed(2)}`; }
  function updateCeiling() {
    if (!capRange || !hoursInput || !budgetInput) return;
    const cap = Number(capRange.value);
    const rawHours = Number(hoursInput.value);
    const hours = Number.isFinite(rawHours) ? clamp(rawHours, 1, 12) : 1;
    const rawBudget = budgetInput.value === "" ? null : Number(budgetInput.value);
    const budget = Number.isFinite(rawBudget) ? rawBudget : null;
    const worst = cap * hours;
    if (capOut) capOut.textContent = money(cap);
    if (worstOut) worstOut.textContent = money(worst);

    const eligible = bids.filter((bid) => Number(bid.dataset.price) <= cap);
    const pick = eligible.length ? eligible.reduce((a, b) => Number(a.dataset.price) < Number(b.dataset.price) ? a : b) : null;
    bids.forEach((bid) => {
      const price = Number(bid.dataset.price);
      bid.classList.toggle("over", price > cap);
      bid.classList.toggle("pick", bid === pick);
    });

    const refused = budget !== null && worst > budget;
    if (budgetState) {
      budgetState.classList.toggle("refused", refused);
      budgetState.textContent = refused
        ? `refused: worst case exceeds --budget ${money(budget)}`
        : budget === null ? "allowed: no --budget set" : `allowed under --budget ${money(budget)}`;
    }
    if (ceilingLab) {
      if (refused && wasRefused === false) {
        ceilingLab.classList.remove("refused");
        void ceilingLab.offsetWidth;
        ceilingLab.classList.add("refused");
      } else {
        ceilingLab.classList.toggle("refused", refused);
      }
    }
    wasRefused = refused;
  }

  if (capRange) {
    capRange.addEventListener("input", updateCeiling);
    hoursInput.addEventListener("input", updateCeiling);
    hoursInput.addEventListener("change", () => {
      hoursInput.value = String(clamp(Number(hoursInput.value) || 1, 1, 12));
      updateCeiling();
    });
    budgetInput.addEventListener("input", updateCeiling);
    document.querySelectorAll("[data-hours]").forEach((button) => {
      button.addEventListener("click", () => {
        hoursInput.value = String(clamp(Number(hoursInput.value || 1) + Number(button.dataset.hours), 1, 12));
        updateCeiling();
      });
    });
    updateCeiling();
  }

  const hopNote = document.getElementById("hop-note");
  const hops = [...document.querySelectorAll(".hop")];
  hops.forEach((hop) => {
    const activate = () => {
      hops.forEach((h) => h.classList.toggle("active", h === hop));
      if (hopNote) hopNote.textContent = hop.dataset.note || "";
    };
    hop.addEventListener("pointerenter", activate);
    hop.addEventListener("focus", activate);
    hop.addEventListener("click", activate);
  });

  const race = document.querySelector(".price-race");
  if (race) {
    if (reduce || !("IntersectionObserver" in window)) race.classList.add("seen");
    else {
      const observer = new IntersectionObserver((entries) => {
        if (!entries[0].isIntersecting) return;
        race.classList.add("seen");
        observer.disconnect();
      }, { threshold: 0.35 });
      observer.observe(race);
    }
  }

  const navMap = new Map([...document.querySelectorAll("[data-nav]")].map((a) => [a.dataset.nav, a]));
  const navSections = [...navMap.keys()].map((id) => document.getElementById(id)).filter(Boolean);
  if (navSections.length && "IntersectionObserver" in window) {
    const navObserver = new IntersectionObserver((entries) => {
      entries.forEach((entry) => {
        if (!entry.isIntersecting) return;
        navMap.forEach((link) => link.removeAttribute("aria-current"));
        const link = navMap.get(entry.target.id);
        if (link) link.setAttribute("aria-current", "true");
      });
    }, { rootMargin: "-35% 0px -55% 0px", threshold: 0 });
    navSections.forEach((section) => navObserver.observe(section));
  }
})();
