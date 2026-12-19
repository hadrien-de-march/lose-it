---
name: loseit-screenshots
description: Use when working in this repo and the user mentions a screenshot, asks you to inspect the current UI, or wants you to look at recent screen captures. Fetch the latest images with the repo script, then inspect them with the image viewer before making frontend changes.
---

# loseit Screenshots

Use this skill when the user asks about screenshots in this repository.

## Workflow

1. From the repo root, run:
   `bash scripts/fetch-recent-screenshots.sh [minutes]`

2. Read the printed paths in `/tmp/loseit-screenshots/`.

3. Open the most relevant image with `view_image`.
   Prefer the newest `.png`, unless the user clearly refers to an older capture.

4. Base frontend fixes on the screenshot you actually inspected.
   Do not guess what the UI looks like.

5. Do not ask the user to re-attach a screenshot until you have tried this workflow.
   If the script produced images, inspect them and work from those files first.

## Notes

- The script pulls recent files from `~/Dropbox/Screenshots`, `~/Dropbox/Records`,
  `~/Library/CloudStorage/Dropbox/Screenshots`, and `~/Library/CloudStorage/Dropbox/Records`.
- It copies matching files into `/tmp/loseit-screenshots/` with deduplication.
- If the user says only "look at the screenshot", default to the newest fetched image.
- If the newest image is not the relevant one, open the small set of recent images until you find the matching UI state instead of telling the user no screenshot was available.
