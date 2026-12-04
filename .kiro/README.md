# .kiro

Kiro Crew's built-in Code Review Sage ran its review worker with the app's folder
as its working directory, and wrote that worker's Kiro CLI workspace settings here
before each review session (`.kiro/settings/cli.json`, which carried the review's
reasoning effort). This app writes nothing here: a review is a pooled turn of the
gateway, which takes the effort per session and runs in the review's own work dir
under the app's data directory. The settings file is never committed (`.gitignore`).

This README is committed so the folder is part of the app. When Kiro Crew moves an
existing built-in Code Review Sage onto this repository, it refuses the move while
the old folder holds an entry beside `app.json` that the new tree does not ship,
because the move would delete it. Every built-in install that ran a review has this
folder, so shipping it lets the move replace it instead of keeping that user on the
built-in.
