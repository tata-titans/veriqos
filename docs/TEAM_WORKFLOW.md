# Team workflow

The private shared repository is [tata-titans/veriqos](https://github.com/tata-titans/veriqos), owned by the `tata-titans` organization. The shared baseline is `main`. GitHub invitations must be accepted under the exact GitHub account invited. Use a fresh folder on macOS, Ubuntu or Windows to preserve any existing edits. Open the folder in VS Code, or use GitHub Desktop’s **File → Clone Repository** after accepting the invitation.

On each computer, sign into GitHub Desktop or use GitHub CLI with `gh auth login --web --git-protocol https`. Abhi should accept the invitation as `abhijeetpachar3008-ops`. The other teammate should use the exact account the owner invites. On the Mac or the other computer, run:

```sh
git clone https://github.com/tata-titans/veriqos.git veriqos-team
cd veriqos-team
git switch main
```

Use a different new directory name if `veriqos-team` already exists. For each feature:

```sh
git switch main
git pull --ff-only origin main
git switch -c feature/describe-change
# Edit files and run make test.
git diff
git add path/to/changed-file
git diff --cached
git commit -m "Describe the completed change"
git push -u origin HEAD
gh pr create --base main --fill
```

Review the pull request and wait for offline checks before merging. Fetch and pull teammate changes when on `main`. In GitHub Desktop use **Fetch origin**, then **Pull origin**. Local uncommitted files remain on the current computer. Source pushes never update the live Ubuntu gateway. Update its deployment explicitly during a maintenance window.

## Simultaneous editing

Install the VS Code extension `MS-vsliveshare.vsliveshare` and sign in. The Ubuntu host opens only the development folder, runs **Live Share: Start collaboration session**, and sends the private invite link to the two teammates. Each teammate opens it in their browser and approves launching VS Code. The host approves guests and keeps VS Code open during the session. Share the project only. Terminals and server ports require separate approval. Use commits and pull requests to keep the finished work in GitHub. [Microsoft setup and joining guide](https://learn.microsoft.com/en-us/visualstudio/liveshare/use/share-project-join-session-visual-studio-code)

## Provenance

The Ubuntu release started as a ZIP snapshot marked `913a334` with a separate local Git history. The consolidated tree imports that snapshot over the earlier two-commit local repository and replays the queue instrumentation and merged dashboard source changes. The original live checkout, history, router-specific configuration, runtime notes, and raw evidence are preserved locally. The earlier GitHub repository is a read-only reference.

Remote legacy history requires repository access. The legacy repository returned 404 through the connector and through authenticated Git and GitHub CLI as `heyvansh1`. The original replay commits and later legacy NEXT.md revisions still need comparison if access becomes available. Abhi's Mac checkout holds the Claude branch `claude/live-dashboard` (tip `b5159b1`, CTRL-01 fix `62d6814`). On 27 Nov its `controller.py` and `flowwatch.py` were compared with `main`: `main` contains the fix and differs only by the later queue-view and per-flow direction additions.

## Optional Ubuntu publisher

The default workflow publishes on task completion through the development agent or a teammate. For unattended retries, the Ubuntu-only timer checks every five minutes while the user service manager and laptop are awake. It publishes the already-committed tip of one explicitly approved `ubuntu/*` branch and exits on a failed push. The next timer invocation can retry after connectivity or authentication returns. Divergence requires human resolution. Worktree changes, other branches, and the gateway deployment are outside this timer's scope.

Review the units in `tools/publisher/`. The local file `~/.config/veriqos/publisher.env` holds `VERIQOS_PUBLISH_URL` (the exact origin push URL) and `VERIQOS_PUBLISH_BRANCH` (the approved branch). Keep authentication in the development user's Git credential helper or a repository-scoped credential outside Git. Test the service once and compare the local tip with `git ls-remote origin refs/heads/BRANCH` before enabling the timer.

Install both units in `~/.config/systemd/user/`, run `systemctl --user daemon-reload`, and enable with `systemctl --user enable --now veriqos-publish.timer`. Inspect logs with `journalctl --user -u veriqos-publish.service`. Disable with `systemctl --user disable --now veriqos-publish.timer`. Teammates still publish their own branches from their own computers.
