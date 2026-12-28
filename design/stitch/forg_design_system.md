---
name: "FORG Command"
description: "Dark, terminal-inspired engineering command center design system with deep charcoal surfaces, electric lime accents, and crisp technical typography."
---

## Overview

FORG Command is a dark-first, terminal-inspired developer workspace built for autonomous software engineering. Inspired by the precision of Linear, Cursor, Warp Terminal, and Vercel, it prioritizes high information density without visual clutter, crisp 1px structural borders, and immediate legibility across code, logs, and task pipelines.

## Colors

The palette pairs deep neutral charcoal surfaces with an electric lime green accent (`#9EF01A`) reserved strictly for primary actions, active focus states, and successful completions. Amber (`#F59E0B`) signals ongoing or queued agent execution, while muted slate-grey text maintains calm hierarchy across dense engineering metadata.

```yaml
colors:
  accent: "#9EF01A"
  on-accent: "#112000"
  success: "#9EF01A"
  on-success: "#112000"
  warning: "#F59E0B"
  on-warning: "#1A1200"
  danger: "#F87171"
  on-danger: "#2D0606"
  info: "#38BDF8"
  on-info: "#082032"
  light:
    primary: "#426900"
    on-primary: "#FFFFFF"
    primary-container: "#9EF01A"
    on-primary-container: "#112000"
    secondary: "#426900"
    on-secondary: "#FFFFFF"
    secondary-container: "#BEEF7D"
    on-secondary-container: "#203600"
    error: "#BA1A1A"
    on-error: "#FFFFFF"
    error-container: "#FFDAD6"
    on-error-container: "#410002"
    background: "#F9F9FD"
    on-background: "#1A1C1F"
    surface: "#F9F9FD"
    surface-container-lowest: "#FFFFFF"
    surface-container-low: "#F3F3F7"
    surface-container: "#EDEDF2"
    surface-container-high: "#E8E8EC"
    surface-container-highest: "#E2E2E6"
    on-surface: "#1A1C1F"
    on-surface-variant: "#5D5E62"
    outline: "#76777B"
    outline-variant: "#C6C6CA"
  dark:
    primary: "#9EF01A"
    on-primary: "#112000"
    primary-container: "#203600"
    on-primary-container: "#D3FF98"
    secondary: "#A6D567"
    on-secondary: "#112000"
    secondary-container: "#262A20"
    on-secondary-container: "#C1F280"
    error: "#FFB4AB"
    on-error: "#690005"
    error-container: "#93000A"
    on-error-container: "#FFDAD6"
    background: "#0C0E11"
    on-background: "#E2E2E6"
    surface: "#111316"
    surface-container-lowest: "#090B0D"
    surface-container-low: "#15171B"
    surface-container: "#1A1C20"
    surface-container-high: "#22252A"
    surface-container-highest: "#2B2E34"
    on-surface: "#E2E2E6"
    on-surface-variant: "#90949C"
    outline: "#6E727A"
    outline-variant: "#262930"
```

## Typography

A three-role technical type system: **Alatsi** for sharp geometric display headings, **Instrument Sans** for clean UI navigation and body copy, and **Red Hat Mono** for terminal logs, file paths, git branches, timestamps, and code diffs. All numeric metrics, timestamps, and progress percentages use `tabular-nums`.

```yaml
typography:
  display-lg:
    fontFamily: "Alatsi"
    fontSize: 36px
    fontWeight: 400
    lineHeight: 44px
    letterSpacing: -0.5px
  display-lg-mobile:
    fontFamily: "Alatsi"
    fontSize: 28px
    fontWeight: 400
    lineHeight: 34px
    letterSpacing: -0.25px
  headline-lg:
    fontFamily: "Instrument Sans"
    fontSize: 26px
    fontWeight: 600
    lineHeight: 32px
    letterSpacing: -0.4px
  headline-md:
    fontFamily: "Instrument Sans"
    fontSize: 20px
    fontWeight: 600
    lineHeight: 28px
    letterSpacing: -0.25px
  headline-sm:
    fontFamily: "Instrument Sans"
    fontSize: 16px
    fontWeight: 600
    lineHeight: 24px
    letterSpacing: -0.15px
  title-md:
    fontFamily: "Instrument Sans"
    fontSize: 14px
    fontWeight: 600
    lineHeight: 20px
    letterSpacing: 0px
  body-md:
    fontFamily: "Instrument Sans"
    fontSize: 14px
    fontWeight: 400
    lineHeight: 20px
    letterSpacing: 0px
  body-sm:
    fontFamily: "Instrument Sans"
    fontSize: 13px
    fontWeight: 400
    lineHeight: 18px
    letterSpacing: 0px
  label-lg:
    fontFamily: "Instrument Sans"
    fontSize: 13px
    fontWeight: 500
    lineHeight: 18px
    letterSpacing: 0px
  label-sm:
    fontFamily: "Instrument Sans"
    fontSize: 12px
    fontWeight: 500
    lineHeight: 16px
    letterSpacing: 0.3px
  mono-md:
    fontFamily: "Red Hat Mono"
    fontSize: 13px
    fontWeight: 400
    lineHeight: 20px
    letterSpacing: 0px
  mono-sm:
    fontFamily: "Red Hat Mono"
    fontSize: 12px
    fontWeight: 400
    lineHeight: 18px
    letterSpacing: 0px
  mono-xs:
    fontFamily: "Red Hat Mono"
    fontSize: 12px
    fontWeight: 500
    lineHeight: 16px
    letterSpacing: 0.2px
```

## Layout & Spacing

Desktop-first fluid application shell with a fixed-width `240px` left navigation sidebar, a `56px` top command header, and a responsive `12`-column main workspace grid. Built on a strict `4px` base unit (`8px`, `12px`, `16px`, `24px`, `32px`) to keep terminal panels, task rows, and status strips tightly aligned.

```yaml
spacing:
  gutter-xs: 4px
  gutter-sm: 8px
  gutter-md: 12px
  gutter-lg: 16px
  gutter-xl: 24px
  section: 32px
  page-margin: 24px
```

## Elevation & Depth

Flat, structural layering using tonal surface steps (`#090B0D` terminal wells → `#111316` canvas → `#15171B` sidebar → `#1A1C20` cards → `#22252A` interactive hover) paired with crisp `1px` hairline borders (`outline-variant: #262930`). Avoid heavy drop shadows, neon glow blobs, and glassmorphic blurs.

## Shapes

Restrained, crisp corners that reinforce a precision engineering tool: `4px` for badges and code tags, `6px` for buttons and inputs, `8px` for cards and terminal panels, and `9999px` for status dots and user avatars.

```yaml
rounded:
  xs: 4px
  sm: 6px
  DEFAULT: 8px
  md: 8px
  lg: 12px
  full: 9999px
```

## Motion & Micro-interaction

Snappy, deterministic transitions (`100ms`–`150ms`) on hover, focus, and tab switches. Only animate `color`, `background-color`, `border-color`, `opacity`, and `transform`. No decorative loops or bouncing animations.

```yaml
motion:
  state-change:
    duration: 120ms
    delay: 0ms
    timingFunction: cubic-bezier(0.2, 0, 0, 1)
  surface-enter:
    duration: 200ms
    delay: 0ms
    timingFunction: cubic-bezier(0.2, 0, 0, 1)
```

## Voice & Content Strategy

Terse, technical, and action-oriented. Use sentence case across headings, labels, and navigation items. Refer to autonomous jobs as **tasks**, repositories by `org/repo` slug, and execution phases in active present-participle or concise noun form (`Indexing source files`, `Running test suite`, `PR #418 opened`). Avoid marketing buzzwords or conversational filler.

## Components

Component implementations live as individual HTML sticker sheet files in
`components/`. Each file contains the canonical, styled HTML components with
`<!-- COMPONENT: name -->` comment markers. Read each file before use.

- **Badge** → `@components/badge.html` — `badge-numeric`, `badge-dot`
- **Button** → `@components/button.html` — `button-primary`, `button-icon`, `button-with-icon`
- **Card** → `@components/card.html` — `card-elevated`, `card-action`, `card-interactive`, `card-interactive-2`
- **Input Field** → `@components/input-field.html` — `input-field-text`, `input-field-icon`
- **Tabs** → `@components/tabs.html` — `tabs-horizontal`, `tabs-with-icon`
