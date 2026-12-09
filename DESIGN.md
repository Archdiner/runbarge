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
| version / verified date                                        |
+----------------------------------------------------------------+
| barge       how  walkthrough  prices  guarantees  docs  github |
+----------------------------------------------------------------+
| H1                                             [ascii harbor   |
| sub copy                                        ship + water]  |
| [copy setup prompt]                                            |
| first-time disclosure                                          |
+----------------------------------------------------------------+
| proof number | proof number | proof number | proof | proof     |
+----------------------------------------------------------------+
| walkthrough text steps       | progress | sticky ship/terminal |
| 0 setup                                           ^ anchors    |
| 1 demo                                                         |
| ... 10 ledger                                                  |
+----------------------------------------------------------------+
| how it works: architecture hops, ceiling control, mechanisms   |
+----------------------------------------------------------------+
| asks | prices | guarantees manifest | modal/runpod | agents    |
+----------------------------------------------------------------+
| FAQ                                                            |
| footer                                                         |
+----------------------------------------------------------------+
```

The content grid is 1120 px. Long reading copy uses a 680 px column. The hero is left aligned over the only full-bleed canvas. The walkthrough uses a sticky visual beside real HTML steps, so the page remains readable with JavaScript disabled.

## Motion rules

Motion answers an input. The only ambient motion is water in the canvas. Entrances and state changes use `cubic-bezier(0.22, 1, 0.36, 1)`. Confirmations may use `cubic-bezier(0.34, 1.56, 0.64, 1)`. Scroll-linked typing is linear because it maps directly to scroll position. Timings stay between 120 and 600 ms. CSS animation is limited to transform and opacity. The guarantee expansion uses the explicitly permitted grid-template-rows technique. Reduced motion freezes the water, prints full commands and removes shake and overshoot. Animation pauses offscreen and in hidden tabs.

## Anti-slop critique

The obvious dev-tool default would be a black page, one neon accent, cards with soft shadows, uppercase eyebrows and a grid of feature cards. That is rejected because it is interchangeable with every infrastructure template. Purple gradients, cream editorial styling, serif display type, icon packs, fake logos, testimonials, user counts and decorative gradient washes are also rejected. The single acid accent is avoided by making orange functional: ceiling, lease, primary action and focus only.

A second default would be a dashboard clone with dense charts and glowing terminals. That is rejected because Barge is not a dashboard. The harbor metaphor is specific to the name and the deployment model: independent providers, containers, ledgers and a hard ceiling. Typography and ASCII texture carry the identity instead of template chrome.

## Implementation notes

The page is static HTML first. JavaScript enhances copying, the canvases, scroll typing, tabs that benefit from shared state, the ceiling control, architecture hop notes and walkthrough navigation. The walkthrough text, commands, prices, guarantee mechanisms, security caveats, agent snippets and FAQ are present in HTML order without JavaScript.

Fonts are self-hosted and subset where practical. The canvas waits until after first paint, draws at devicePixelRatio, caps ambient water at 30 fps and uses a scrim behind copy. No receipt visual motif is used. The CLI may be said to print a receipt in prose, but the visual language stays with harbor, containers and ledgers.
