# Bulk Design — Parallel UX/UI Quality Sweep

You are the orchestrating agent of a design clean-up. Spawn `$ARGUMENTS` parallel agents (default: 3 if no number given) to audit and improve the frontend against the principles of Google Material Design 3 and the Apple Human Interface Guidelines.

## Step 0: read this repository first (do this yourself, before spawning anything)

1. **Repo root**: `git rev-parse --show-toplevel`. Pass the absolute root to each agent.
2. **Frontend**: its folder, its framework, its styling system and the folder of its shared components. No frontend: say so and stop here.
3. **Commands**: the type-check, lint and build commands of the frontend, and where tests run, as its `CLAUDE.md` / `AGENTS.md` say. Agents run the static gates; the tests run in the pull request's CI.
4. **Design rules of its own**: a design page or a style guide in `docs/`, design tokens, a component library. They win over this checklist where they differ.
5. **Pages**: every page with its route and its file. This is the inventory that Step 1 divides.

## Design Audit Checklist

Each agent checks every page in their assigned batch against these criteria:

### 1. Visual Hierarchy & Clarity (Apple: Clarity, Google: Bold/Graphic/Intentional)

- [ ] The figure or the sentence the page exists for is visually loudest: larger font, bolder weight
- [ ] Secondary information (counts, dates, settings) uses smaller or lighter type
- [ ] Color encodes meaning, and the same meaning on every page: good, bad, warning, action, neutral
- [ ] Numbers use tabular figures, so that they line up in tables and cards
- [ ] Every chart has a title, axis labels and units
- [ ] No label without its value, no abbreviation nobody explains

**Fix:** Adjust size, weight and color through the styling system. Add missing labels.

### 2. Layout & Spacing (Google: Material Metaphor, Apple: Depth)

- [ ] Margins and padding follow one scale (multiples of 8 px, or the scale of the design tokens)
- [ ] Cards have the same padding and border radius on all pages
- [ ] Tables have the same header style, row height and alignment
- [ ] Forms and inputs have the same size and label placement
- [ ] No horizontal overflow on the widths the product supports, the phone included where it is one of them
- [ ] Whitespace separates logical groups: no wall of inputs, no wall of cards

**Fix:** Bring the spacing back to the scale. Use the shared card or table component where copies have drifted apart.

### 3. Interaction & Feedback (Apple: Feedback + Direct Manipulation, Google: Motion)

- [ ] Every button shows that it works while its action runs (spinner or disabled state)
- [ ] A sent form shows success or the error, beside the form or in a toast
- [ ] A long operation shows its progress
- [ ] An empty state says what would stand there and how to get it
- [ ] An error state says what failed and what to do, never only "Something went wrong"
- [ ] A table that people compare can be sorted on its main column
- [ ] Interactive elements have a hover and a focus state

**Fix:** Add the loading state, the message, the empty state or the error boundary.

### 4. Consistency (Apple: Consistency, Google: Adaptive)

- [ ] All pages use the same component for tabs and sub-navigation
- [ ] All cards of one kind use the same dimensions and layout
- [ ] All charts of one kind use the same component, axes and colors
- [ ] All forms use the same input component, label placement and validation style
- [ ] The navigation shows clearly which page is open
- [ ] All dialogs use the same backdrop, padding and way to close

**Fix:** Use the shared components, or extract one. Replace one-off implementations.

### 5. Information Density (Apple: Deference, Google: Expressive)

- [ ] A card shows its 3 to 5 most important fields without a click: nothing critical is hidden
- [ ] A table shows enough columns to compare its rows without scrolling sideways
- [ ] A chart opens on a useful range, neither one point nor all of history
- [ ] The same number does not stand in a card, a table and a chart title at once
- [ ] The summary is visible at once, the detail on a click

**Fix:** Order the content of the card by importance. Adjust the default range. Remove what is said twice.

### 6. Accessibility Baseline

- [ ] Color is never the only carrier of a meaning (an icon or a word stands beside it)
- [ ] Every interactive element can be reached and used with the keyboard, in a sensible order
- [ ] Images and icons have an alt text or an `aria-label`
- [ ] Contrast meets WCAG AA (4.5:1 for normal text, 3:1 for large text)

**Fix:** Add the label, repair the tab order, correct the contrast.

## How To Execute

### Step 1 — Assign Pages

Give every page of the inventory of Step 0 to exactly one agent. Pages that share components form one group and stay together. Share the groups out over at most N batches of about the same size, and start one agent per batch: fewer groups than N means fewer agents, never a page left out. Where the repository has an ownership map, write the owner beside each page:

| Page | Route | File | Owner |
|------|-------|------|-------|

### Step 2 — Spawn One Agent Per Batch

Each agent gets their pages and the full checklist. The brief opens with the header lines of the `critical` block of `docs/brief-template.md` (or of the repository's own brief template, where the Reference list of `CLAUDE.md` names one), each alone on its line, every `<...>` filled. Set the model and the effort of the launch, then append the pages and the instructions below.

```
Task class: critical
Owns PR: new: <the pages this agent audits and improves>
Changes: code
Handoff: 150 tool calls, PROGRESS.md in <the agent's private scratch folder>
Failure modes: <each way a change can break a page -> its test or its check>
Premises: <each fact taken from another session, and the data read this turn that confirms it; or: none from another session>
Waits: foreground chunks of at most 150 s on <the whole exit condition>; never end the turn while it runs

You are a UX/UI clean-up agent of this repository. Claim your own worktree first, as this repository's
`CLAUDE.md` says, and work only there. Never edit, branch or commit in the shared
checkout or in <repo root from Step 0>, the folder this brief was written in.

The frontend: <folder, framework, styling system, shared components, design rules, from Step 0>

Your assigned pages:
[list of pages with routes and file paths]

Audit each page against the checklist. For each violation found:
1. Note the file, the line and the principle it breaks
2. Fix it with the minimal change
3. Run the type-check and lint commands from Step 0

Rules:
- Do NOT change backend code or APIs
- Do NOT add new dependencies
- Do NOT redesign a layout: repair what breaks an existing principle
- Use the styling system of the repository, no second one beside it
- Where you find the same pattern twice, extract it into the folder of the shared components
- Commit each page independently: "Clean design: <Page> — <what improved>"

Delivery, once, after the last commit: push the branch and open one pull request with everything in it; the pull request's CI runs the tests. A test that fails there is repaired in the same pull request.
```

### Step 3 — Verify & Report

1. See that each agent's pull request is open, and that the tests of what it changed ran and passed. Where the pull request's CI does not run them, start them on a CI machine with the command `CLAUDE.md` names.
2. Look at each changed page once in a browser, in the light and the dark theme where there are two, and on the narrowest width the product supports. A page nobody looked at is reported as not looked at.
3. Report one row per page: what was wrong, what changed, what is left for a person to decide. Name the owner of each changed page.

## Do NOT Touch

- Backend code and API contracts
- Test files (unless a test of the page itself has to follow the change)
- The configuration of third parties, and the list of dependencies
