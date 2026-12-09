---
version: alpha
name: Barge harbor system
description: A quiet navy technical interface with one signature ASCII container ship, designed for runbarge.com.
colors:
  harbor: "#0B1E33"
  deck: "#13294A"
  hairline: "#2A4468"
  fog: "#D9E2EC"
  mist: "#8DA2B8"
  tide: "#5B8DB8"
  orange: "#FF4F00"
  signal-ok: "#3FB27F"
typography:
  display:
    fontFamily: Departure Mono
    fontSize: 56px
    fontWeight: 400
    lineHeight: 0.98
    letterSpacing: -0.03em
  heading:
    fontFamily: Departure Mono
    fontSize: 33px
    fontWeight: 400
    lineHeight: 1.05
    letterSpacing: -0.02em
  body:
    fontFamily: Instrument Sans
    fontSize: 16px
    fontWeight: 400
    lineHeight: 1.6
    letterSpacing: 0em
  ui:
    fontFamily: Instrument Sans
    fontSize: 14px
    fontWeight: 500
    lineHeight: 1.35
    letterSpacing: 0em
  code:
    fontFamily: JetBrains Mono
    fontSize: 14px
    fontWeight: 400
    lineHeight: 1.6
    letterSpacing: 0em
rounded:
  control: 6px
  panel: 10px
  terminal: 10px
spacing:
  xs: 4px
  sm: 8px
  md: 16px
  lg: 24px
  xl: 40px
  xxl: 72px
motion:
  press:
    duration: 140ms
    delay: 0ms
    timingFunction: cubic-bezier(0.22, 1, 0.36, 1)
  state:
    duration: 280ms
    delay: 0ms
    timingFunction: cubic-bezier(0.22, 1, 0.36, 1)
  confirm:
    duration: 320ms
    delay: 0ms
    timingFunction: cubic-bezier(0.34, 1.56, 0.64, 1)
  step:
    duration: 520ms
    delay: 0ms
    timingFunction: cubic-bezier(0.22, 1, 0.36, 1)
  scroll:
    duration: 1ms
    delay: 0ms
    timingFunction: linear
components:
  focus-ring:
    color: "{colors.orange}"
    width: 2px
    offset: 2px
  primary-cta:
    background: "{colors.orange}"
    foreground: "{colors.harbor}"
    radius: "{rounded.control}"
  panel:
    background: "{colors.deck}"
    border: "{colors.hairline}"
    radius: "{rounded.panel}"
  terminal:
    background: "{colors.deck}"
    foreground: "{colors.fog}"
    radius: "{rounded.terminal}"
---

# Barge harbor system

## Intent

Barge is infrastructure you can inspect, not a lifestyle product. The site uses a harbor at night as its one strong image: containers are GPU boxes, the water is the market, and the orange object is the price ceiling or the one leased box. Everything else stays plain enough that a skeptical engineer can read it quickly.

The design spends its boldness in one place, the ASCII ship. The rest of the page is a ledger-like reading interface with real commands, dated numbers, mechanisms and caveats.

## Palette and contrast

Harbor is the page ground. Deck is the raised surface. Hairline is structural, not decorative. Fog is primary text. Mist is secondary text. Tide belongs to water, data and the price ticker. Orange is reserved for the ceiling, active container, primary action and focus. Signal green is only for checksum and closed states.

Contrast ratios calculated for the shipped pairs:

| Pair | Ratio | Use |
|---|---:|---|
| fog on harbor | 12.86 | primary text |
| fog on deck | 11.11 | primary text on panels |
| mist on harbor | 6.41 | secondary text |
| mist on deck | 5.54 | secondary text on panels |
| tide on harbor | 4.77 | data and water accents |
| orange on harbor | 5.11 | accent text and rules |
| harbor on orange | 5.11 | primary button text |
| signal-ok on harbor | 6.32 | verified states |

## Typography

Departure Mono is used for the wordmark, headings and step names because it gives the site a recognizable terminal-harbor voice. It is licensed under the SIL Open Font License 1.1, confirmed in the upstream release before shipping. Instrument Sans is the reading face. JetBrains Mono is the command and terminal face. Type sizes follow a 1.333 scale: 14, 16, 19, 25, 33, 44 and 56 px at the hero maximum. Body copy stays under 72 characters per line. Headings use sentence case.

## Layout wireframe

```text
+----------------------------------------------------------------+
| barge                 how it works  prices  guarantees docs gh |
+----------------------------------------------------------------+
| H1 (3 lines)                          [ascii ship, sized to    |
| one-line lede                          clear the copy]         |
| [setup prompt        Copy]            ~~~~~~ water ~~~~~~~~~~  |
| works with ... / akash account link                            |
+----------------------------------------------------------------+
| HOW IT WORKS: pinned stage, 5 scroll steps                     |
|  01 / quote                         [full-bleed ship scene:    |
|  title, one sentence                 bids, cap, crane, crates, |
|  $ command                           close, sail off]          |
|  quote ── up ── exec ── wait ── ls   (progress fills)          |
| one-line `barge run` with copy                                 |
+----------------------------------------------------------------+
| PRICES: table (Akash, RunPod, Modal) | three flags             |
| GUARANTEES: six one-line promises, proof sentence              |
| FAQ: five questions                                            |
| footer: version, agent files, PyPI, GitHub                     |
+----------------------------------------------------------------+
```

One idea per section, one sentence per idea. The ship is the only illustration and gets the stage to itself: in the hero it is sized so it never sits under the copy, and in the walkthrough it fills the pinned stage with the caption beside it (below it on narrow screens). There are no tabs, hover reveals or tooltips; nothing moves because the pointer passed over it.

## Motion rules

Motion answers an input. Ambient motion is the water, at 30 fps in both canvases. The walkthrough is scroll-scrubbed: scroll sets a target position and each frame eases 14% of the way toward it, so wheel steps and trackpad jitter turn into one continuous motion and scrubbing backward reverses it. Each step animates over the first 75% of its scroll range and holds for the rest. Captions crossfade with a 14 px rise. Sections fade up once on entry. Easing is `cubic-bezier(0.22, 1, 0.36, 1)` throughout; nothing overshoots or shakes. Reduced motion draws each step's settled frame, with no easing or reveal. Canvases pause offscreen and in hidden tabs.

## Anti-slop critique

The obvious dev-tool default would be a black page, one neon accent, cards with soft shadows, uppercase eyebrows and a grid of feature cards. That is rejected because it is interchangeable with every infrastructure template. Purple gradients, cream editorial styling, serif display type, icon packs, fake logos, testimonials, user counts and decorative gradient washes are also rejected. The single acid accent is avoided by making orange functional: ceiling, lease, primary action and focus only.

A second default would be a dashboard clone with dense charts and glowing terminals. That is rejected because Barge is not a dashboard. The harbor metaphor is specific to the name and the deployment model: independent providers, containers, ledgers and a hard ceiling. Typography and ASCII texture carry the identity instead of template chrome.

## Implementation notes

The page is static HTML first. Without JavaScript the five steps read as a plain list with their commands, and every section is visible. JavaScript adds copying, the two canvases, the pinned walkthrough and the entry fades. Fonts are self-hosted; the canvases draw at devicePixelRatio after fonts load.
