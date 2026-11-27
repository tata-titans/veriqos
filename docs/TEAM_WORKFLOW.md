# Team workflow

The shared baseline is `main`. GitHub invitations must be accepted under the exact GitHub account invited. Use a fresh folder on macOS, Ubuntu or Windows to preserve any existing edits. Open the folder in VS Code, or use GitHub Desktop’s **File → Clone Repository** after accepting the invitation.

On each computer, sign into GitHub Desktop or use GitHub CLI with `gh auth login --web --git-protocol https`. After cloning, use these commands for each feature:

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
