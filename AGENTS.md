# VeriQoS development

Work in a development checkout on a short-lived feature branch from shared main. The Ubuntu gateway deployment uses a separate checkout. Leave its processes and network settings alone during development and publication.

Run `make test` and relevant offline checks. Review the working and staged diffs and stage only the task files. Keep secrets, host configuration, raw evidence and unfinished edits local. Commit completed verified changes with a meaningful message, push the current feature branch to the team's verified origin, and report branch, commit and pull request if applicable. Use regular pushes and resolve divergence explicitly.

Open a pull request for review. Deployment and privileged experiments require an agreed maintenance window.
