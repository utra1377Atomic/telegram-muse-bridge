# CI Matrix Execution Policy

The CI workflow runs the offline/unit suite on Ubuntu, Windows, and macOS with Python 3.11, 3.12, and 3.13, plus a separate full-history Gitleaks scan.

- `fail-fast: false` keeps independent matrix evidence available when one leg fails.
- `cancel-in-progress: false` prevents a newer push/PR event from cancelling an existing matrix run in the same concurrency group.
- Push and pull-request runs use separate group keys; repeated runs are queued rather than replacing earlier evidence.
- Matrix jobs have a 30-minute timeout; Gitleaks has a 20-minute timeout.
- A cancelled, skipped-required, queued, or missing job is not green. The release gate requires every expected job to finish successfully on the exact candidate SHA.

Do not infer success from a partial matrix, a previous commit, a workflow badge, or a run whose logs are unavailable.