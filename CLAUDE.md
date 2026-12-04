# ESP Rowing Monitor WebGUI

Installable Progressive Web App for [ESP Rowing Monitor](https://github.com/Abasz/ESPRowingMonitor):
live dashboard, device settings, logbook, session analysis, firmware update flow, and
export/import tools. Angular 22 standalone components, Angular Material, Web Bluetooth / WebUSB,
IndexedDB (Dexie) for local persistence.

## Commands

- `npm start` — dev server (`ng serve`).
- `npm run build` — production build (runs `build:prepare` first: builds tools, generates version, fetches profiles).
- `npm test` — full test run (`test:tools` then `ng test --watch=false`).
- Single spec: `npx ng test --browsers=ChromiumHeadless --include=src/path/to/file.spec.ts`
- `npm run lint` — lint `src/` and `tools/` via `ng lint`; `npx eslint .` additionally covers the root config files (flat config in `eslint.config.mjs`).

## Architecture

- `SessionManagerService` owns the session lifecycle state machine (idle→running↔paused→stopped),
  the stopwatch/timer, recording triggers, distance-regression detection, and all reset logic.
  `MetricsService` only calculates metrics and emits **raw cumulative device totals** via
  `rawMetrics$`; SessionManager's `scan` accumulator converts them to session-relative values
  using a seed / `previousRawMetrics` offset.
- A BLE disconnect must **not** auto-stop a running session (mirrors Garmin). The timer keeps
  running on wall-clock time and recording keeps capturing the last metrics until the device
  resumes. SessionManager subscribes to `connectionStatus$` only to read the device name.
- Session-analysis charts: no custom downsampling / LOD / web-workers. Use Chart.js's built-in
  `decimation` plugin (`lttb`). Keep force-curve charts to a ~15–20 stroke visible window and
  pan/scroll beyond it.
- App settings (not device-sent) live in `localStorage` via `ConfigManagerService`, which
  structure-merges defaults on load. The config shape has migrated V0→V4; migrations run
  defensively (read old, write new, remove old key only after a successful write).
- Open Rowing Monitor (`github.com/JaapvanEkris/openrowingmonitor` — `app/recorders/fitRecorder.js`,
  `SessionManager.js`) is the reference implementation for session / lap / FIT-export logic.
- Feature specs are kept as `*.plan-instruction.md` / `plan.md` files in the repo root — check
  for one before starting a named feature.

## Testing

When writing or modifying unit tests, follow [.claude/testing-guide.md](.claude/testing-guide.md).
Key points: Vitest via the Angular CLI for `src/` (`npx ng test`, never `vitest run` directly);
plain `vitest run` only for `tools/`. Explicit `fixture.detectChanges()`, `(): void =>` /
`async (): Promise<void> =>` return types on every `describe`/`it`, Vitest functions imported
explicitly. The app is zoneless (no `zone.js`) — `await fixture.whenStable()` after state changes.
Reusable mocks live in `*.test.helpers.ts` files; check for one before writing an inline mock.

## Conventions

- Use comments sparingly; code should be self-explanatory. A comment covers a non-obvious
  constraint or quirk, never a restatement of what the code does. Keep each comment on one line.
- No abbreviations — variables, arguments, lambda / `reduce` params; no single-letter names
  except `x` / `y` in geometric contexts.
- Early-return guard clauses over nested `if/else`; reverse a condition (`!== "running"`) rather
  than stack a 3-way `||`.
- Prefer `undefined` over `null`; prefer discriminated unions over optional fields guarded by
  runtime null checks.
- Services inject their dependencies explicitly — no prop drilling or passing signals through
  intermediaries.
- Pragmatic RxJS: method-scoped state + plain subscriptions, `combineLatest` / `pairwise`, over
  `scan` / `switchMap` / tagged-union / `linkedSignal` machinery when the simpler form works.
- `APP_INITIALIZER` is deprecated → `provideAppInitializer`. Inject with `inject()` fields at the
  top of the class, typed and `readonly`, never constructor parameters; `@Service()` for
  root-provided services and `@Service({ autoProvided: false })` for component-scoped ones;
  provider factories call `inject()` instead of listing `deps`.
- Bootstrap uses provider functions only — no `importProvidersFrom` and no `HTTP_INTERCEPTORS`;
  HTTP interceptors are `HttpInterceptorFn` values passed to `withInterceptors`.
- Route parameters reach components as bound inputs (`withComponentInputBinding()` +
  `input.required<string>()`), not through an injected `ActivatedRoute`. Inputs are delivered during
  change detection, so specs must flush between `setInput` and asserting on the reaction. The route
  table lives in `src/app/app.routes.ts`; `app.routes.spec.ts` pins the binding and the parameter
  names with `RouterTestingHarness`.
- Don't persist values that can be computed from data already stored (DB rows, export models).
- Styling: never hardcode colors, hex, or opacity — in TypeScript or SCSS. Use Material 3 tokens
  (`var(--mat-sys-*)`), the `flex-layout` utility classes / mixins (import mixins-only in
  components), `em` over `rem`, and native `<button>` over `<div role="button">`. Component
  stylesheets have a ~2.1 kB budget; the initial bundle warns at 500 kB — duplicate `@use`
  imports blow the per-component budget, so keep global utility classes in `styles.scss`.

## Commits & review

- Run a code review (`/code-review` or the reviewer agent) **and** the full test suite before
  every commit; fix all findings first.
- Don't auto-commit — the maintainer reviews and stages changes per the plan.
- Each commit is self-contained with its own passing tests. Split config changes from UI
  changes; do removals / cleanup as their own commit before the feature that builds on them.
- Milestone / phase-driven: group changes into independently committable units, non-breaking
  before breaking.
- Fold follow-up fixes into their originating commit with fixup + autosquash / interactive
  rebase with edit stops.
- Commit message style: see the personal `commit-style` memory (50/72, imperative, no
  conventional-commits prefix, `Key changes:` bullet section).
