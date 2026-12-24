## Review guidelines

- Report every finding you can see in one review. Don't save some for a later push.
- Flag P0, P1 and P2 issues: bugs, security holes, data loss, broken rollback, wrong docs or permissions. Skip style and naming nits.
- Review the PR's head commit only. Don't raise something the head already fixes.
- When several findings share one cause, say so in one finding and name the simpler design.
- Say whether you reproduced each finding or reasoned it from the code.
- Code vendored from another repo and pinned by hash: say once that the fix belongs upstream, and name the file.
- This repo:
  - There are no GitHub Actions workflows here: checks, builds and releases never run on Actions.
  - Tests touch no cluster and no GitHub; they run on a machine you control.
