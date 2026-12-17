# YZM505 vibe-coding runs

Code snapshots for the study "Quality Evolution of Vibe-Coded Software: A Longitudinal Empirical Study of Maintainability, Regression and Security Across Successive Change Requests".

All code on the run branches was written by a coding agent from natural-language prompts. No human edited it.

## Layout

- `main`: this README only.
- One branch per app and run, 6 in total:
  - `task-manager/run1`, `task-manager/run2`
  - `room-booking/run1`, `room-booking/run2`
  - `mini-shop/run1`, `mini-shop/run2`
- Pilot branches start with `pilot/` and are not part of the results.
- Every branch starts from the tag `empty-start`, an empty commit.
- Each step is one commit, made by the run script after the agent finishes, with the message `CRxx: <title>`. The commit body records the model, the agent version and the date.
- Each step also has a tag: `<app>-r<run>-cr<xx>`, for example `tm-r1-cr03`, `rb-r2-cr07`, `ms-r3-cr09`.

The prompts, the acceptance tests, the agent logs and the measurements are kept in the separate project folder, so the agent never sees them.
