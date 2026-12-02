Implement a usable task board in index.html. Preserve the existing visual style and heading "Foundry Tasks". This is a self-contained vanilla HTML/CSS/JavaScript app; no dependencies, external resources, or build step.

Requirements:
- A text input with accessible label "New task" and an "Add task" button. Submitting a nonblank task adds it to the visible list and clears the input. Ignore whitespace-only input. Render user text safely, never as HTML.
- Each task has a checkbox with the task title as its accessible name. Toggling it marks that task complete/incomplete.
- Buttons "All", "Active", and "Completed" filter the list. Keep the selected filter visually identifiable.
- Show a live remaining-task count (for example "1 task remaining" or "2 tasks remaining").
- Persist tasks and completion in localStorage across reloads.
- Do not use eval or the Function constructor to execute dynamic JavaScript.
- Provide a clear empty state and a responsive layout at desktop and phone widths.

Modify only index.html. Open a PR linked to this issue; the automation will merge it only after all checks and independent review pass. The independent checks and reviewer will inspect the PR's exact revision.
