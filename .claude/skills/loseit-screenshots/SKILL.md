---
name: loseit-screenshots
description: Use when the user mentions a screenshot, says "look at the screenshot", asks you to inspect the current UI/screen, or refers to a screen capture. Fetches the latest screenshots from Dropbox with the repo script so you can READ them — never tell the user you cannot see images.
---

# loseit Screenshots

Use this skill whenever the user references a screenshot or asks you to look at
their screen. It exists so you can actually inspect what they captured instead of
saying you cannot see images.

## Workflow

1. From the repo root, run:
   `bash scripts/fetch-recent-screenshots.sh [minutes]`
   (default 60; pass a smaller window like `10` when the user just took it).

2. The script prints the saved paths under `/tmp/loseit-screenshots/`.

3. Open the most relevant image with the **Read** tool (it renders images
   visually). Prefer the newest `.png`, unless the user clearly refers to an
   older capture.

4. Answer from the screenshot you actually inspected — what the screen shows, the
   UI state, an error, a check status. Do NOT guess, and NEVER tell the user "I
   can't see images" or "no image reached my session": this skill fetches them
   precisely so you can read them.

5. Do not ask the user to re-attach a screenshot before trying this. If the
   script produced images, inspect them first.

## Notes

- The script pulls recent files from `~/Dropbox/Screenshots`, `~/Dropbox/Records`,
  and the `~/Library/CloudStorage/Dropbox/...` paths when they still exist.
- It copies matching files into `/tmp/loseit-screenshots/` with
  deduplication.
- If the user says only "look at the screenshot", default to the newest fetched
  image.
- If the newest image is not the relevant one, open the small set of recent
  images until you find the matching state instead of telling the user no
  screenshot was available.
