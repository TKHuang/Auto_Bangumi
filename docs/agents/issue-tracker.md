# Issue tracker: local Markdown

Issues and specs live in `.scratch/`, not on GitHub.

- One feature per directory: `.scratch/<feature-slug>/`, its spec in `spec.md`.
- One file per ticket: `.scratch/<feature-slug>/issues/<NN>-<slug>.md`, numbered from `01`, never one combined tickets file.
- Near the top of each ticket, a `Status:` line holds one of `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`, `claimed` or `resolved`, and a `Blocked by:` line lists ticket numbers or `none`.
- Comments go at the bottom under `## Comments`.
