# Code Review Sage

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/hero-dark.png">
  <img src="docs/media/hero-light.png" alt="A finished Code Review Sage review of two fernleaf-garden/seed-swap pull requests: the Focus Report puts both under Needs review, #42 Cache the frost-date lookup per postcode with design risk medium, blast radius MEDIUM, 4 blocking and 3 should-fix findings, and #43 Let members cancel a swap request with design risk medium, blast radius SMALL, 1 blocking and 4 should-fix, above a Draft 14 comments button">
</picture>

**Find out which pull requests need your attention before you open them.**

Code Review Sage is an app for [Kiro Crew](https://github.com/kirodotdev/KiroCrew),
the open-source personal AI agent.

## What it is

Code Review Sage adds a **Code Review Sage** page to Kiro Crew. You pick a
GitHub repository, tick the open pull requests you want reviewed, and an agent
reviews each one in a session of its own: it reads every changed file, judges
the design, looks for the problems that would hurt after merging, and weighs
each change by how much of the code it can affect. The results come back as a
**Focus Report** that sorts the pull requests into **Needs review**, **Worth a
glance** and **Clean**, with each finding written up so you can decide what to
do about it.

**Get started:** open **Apps → Library** and choose **Enable** on the **Code
Review Sage** tile under **Disabled** (see [Install](#install)).

## The problem it solves

A busy repository has more pull requests than anyone can read carefully. Most
are fine; a few change something that will bite later, and those look exactly
like the rest in a list of titles. Code Review Sage reads them first, so the
ones that deserve your full attention are at the top and you know what to look
for when you open them.

It reviews; it does not decide. Nothing is written to a pull request unless you
choose to send a finding, and even then it is staged as a draft review that
only you can see until you publish it.

## Top 3 use cases

### 1. Review the open pull requests of a repository

You look after a community seed-swap website and three pull requests came in
overnight. You open **Code Review Sage**, choose the repository, tick the two
that change behaviour and choose **Review 2 selected**. You can leave the page:
a notification tells you when the review lands. Pull requests that ask for
your review on GitHub are also listed under **Requests**.

![The Code Review Sage page with the fernleaf-garden/seed-swap repository picked: its three open pull requests are listed (#42 Cache the frost-date lookup per postcode, #43 Let members cancel a swap request, #44 Fix a typo in the welcome email), #42 and #43 are ticked, and the Review 2 selected button is ready](docs/media/use-case-pick-light.png)

### 2. See which changes deserve your attention

When the review is done, the **Focus Report** lists every reviewed pull request
with its band, its design risk, its blast radius (how much of the code a change
can affect) and how many blocking and should-fix findings it has; the band
chips at the top filter the list. Open a pull request to read the reviewer's
verdict on its design first. In the capture below, the reviewer agreed that
caching frost dates is worth doing, and said why this cache is not the way to
do it.

![The same Focus Report with #42 Cache the frost-date lookup per postcode opened: its design gate reads Concerns, saying the cache treats a failed lookup as a valid answer and should cache only successful replies, in a bounded TTL cache, and keep the request timeout, followed by the problem, why it matters and how well the solution fits](docs/media/use-case-report-light.png)

### 3. Read the findings and decide what to send

Further down, each finding says what it observed, why it matters and what to
change, pointing at the line it is about, and a ship-readiness summary says
whether the pull request is ready to merge. In the capture below, the reviewer
found that any signed-in member could cancel anyone else's swap request. A finding you will not send can be dismissed with a reason; the
ones worth sending go to the pull request as a draft review when you choose
**Draft this finding** (or **Draft N comments** for all of them).

![Pull request #43 Let members cancel a swap request opened in the report: the ship-readiness summary says it is not ready to ship because any logged-in member can delete any other member's swap request, and the must-fix security finding below it points at seedswap/routes/swaps.py line 48 with its observation and the code it is about, next to a Draft this comment button](docs/media/use-case-finding-light.png)

## Watch it

![A walkthrough of Code Review Sage: picking the seed-swap repository, ticking two pull requests, starting the review, the progress panel while each pull request is reviewed in its own session, and the finished Focus Report with one pull request's findings opened](docs/media/walkthrough.gif)

[Watch the walkthrough as a video (MP4)](docs/media/walkthrough.mp4).

<sub>Recorded from a real Kiro Crew (`55439d8770`, with only the built-in copy removed) on a throwaway home, running this repository's own copy of the app. The GitHub shown is invented: the `fernleaf-garden` organisation, its repositories, pull requests and people are served by a stand-in for the `gh` tool (capture/README.md), so the links lead nowhere. The review was started from the page in the recording and the stills above were taken on the same gateway right after it. Every finding came from a live model reading those pull requests, so the wording and the counts will differ on every run. The wait while the two pull requests were reviewed, one after the other, was shortened (a little over four minutes).</sub>

## Install

**Today: Code Review Sage comes with Kiro Crew.** Nothing needs downloading. It
starts switched off:

1. In Kiro Crew, open **Apps → Library** in the left sidebar.
2. Find the **Code Review Sage** tile in the **Disabled** section, below the apps
   that are already on.
3. Choose **Enable** on the tile (it is also in the tile's **⋯** menu).
4. **Code Review Sage** now appears under **Apps** in the sidebar.

On a Kiro Crew older than the one that lets an app page open a chat it
declares, this copy can continue a follow-up chat that already exists but cannot
start a new one (see [Development](#development)).

**Coming later: from the Kiro Crew App Store.** Once this app is listed there:

1. Open **Apps → Discover** in the left sidebar.
2. Search for **Code Review Sage** and choose **Install**.
3. Kiro Crew asks **Trust “Code Review Sage” to run its own code?** Code Review
   Sage runs a small program of its own inside Kiro Crew to keep your reviews
   and to start and watch the reviewer. Trusting it gives that program the same
   access Kiro Crew has (your files, your saved sign-ins and the internet), as
   the dialog says. If you are happy with that, choose **Trust this app**. You
   can take it back later in **Settings → Security → Third-party apps**.
4. The app installs switched off. Choose **Enable** on its page.

What you need: Kiro Crew on a Mac, Linux or Windows computer that can already
chat, running on KAS, Kiro Crew's default engine. A Kiro CLI pick runs on KAS too
when your kiro-cli offers its v3 engine, as current releases do; reviews do not run
on an older kiro-cli or on another engine yet, and the page says so if you start
one there. You also need the
GitHub command-line tool `gh` installed and signed in on that computer for the
GitHub account that can read your repositories (the page tells you how if it is
missing).

## First run

The page opens with **Pick a repo to see its pull requests.** Choose **Add a
repo** and pick a repository from the ones your GitHub account can reach, or
type `owner/repo` or paste a repository or pull request link, or the
address `git remote -v` shows (`git@github.com:owner/repo.git`). Added
repositories stay in the menu at the top of the page.

## How to use it

1. Choose the repository in the menu at the top. Its open pull requests appear
   under **Pull requests**; **Filter pull requests** and **Labels** narrow the
   list.
2. Tick the pull requests you want reviewed and choose **Review N selected**,
   or **Review all N**. **Paste PR links instead** reviews pull requests from
   any repository you added.
3. The review opens with its progress: one line per pull request, and how many
   reviewers are busy. **Cancel review** stops the ones not yet started.
4. When it is done, the **Focus Report** appears. Choose a band chip to filter,
   and open a pull request to read its findings.
5. On a finding, choose **Draft this finding** to stage it on the pull request,
   or **Dismiss** and give a reason to leave it out (**Undo** brings it back).
   **Draft N comments** stages every finding not yet sent. A staged draft is
   only visible to you until you publish it.
6. **Draft review**, under the report, shows the draft this review staged,
   body and inline comments, and publishes it as **Submit as comment**,
   **Request changes** or **Approve**. Each asks you to confirm the verdict,
   because publishing cannot be taken back. Publishing is held back while the
   review is still running, when a later review replaced the draft, or when the
   draft was written against an earlier commit; **Approve** is held back while
   auto-merge is on for the pull request.
7. The **Pull request** tab, beside **Sage Review**, shows the pull request
   itself: its description, checks, review threads, file changes and commits.
   The header above it says whether it is open or merged, whether it has
   conflicts and how many checks fail.

   ![The Pull request tab of #43 Let members cancel a swap request in fernleaf-garden/seed-swap: the header says it is open with 1 failing check, and the dashboard's pull-request panel below lists its one changed file, seedswap/routes/swaps.py with 20 lines added, opened on the diff that imports tell_member and adds the DELETE /swaps/<id> route, beside the Description, Commits, Checks 2/3 and Reviews sections](docs/media/pull-request-tab-light.png)

8. Past reviews are under **Reviews**. **Requests** lists the pull requests
   that ask for your review on GitHub, across repositories; tick them and
   review them the same way.

   ![The Requests tab: two open pull requests that ask sam-fernleaf for a review, #43 Let members cancel a swap request in fernleaf-garden/seed-swap and #7 Show the frost dates on the month header in fernleaf-garden/planting-calendar, each with a box to tick for review](docs/media/requests-light.png)

9. The three icons at the top switch between **Reviews**, **Learning** (what
   the reviewer has learned for your repositories, with the button that merges
   new lessons in) and **Settings** (the **Model** and **Reasoning effort** the
   reviewer uses; **Reviews at once** shows that reviews run one at a time).

## Settings & data

- **Where your data lives:** reviews, settings, your added repositories and
  what the reviewer has learned are in
  `~/.kiro/crew/apps/code-review-sage/data/` (under the folder you chose for
  Kiro Crew's data, if you moved it). The reviewer's own sessions are kept with
  your other agent sessions. From Kiro Crew 0.19.0 on, only the owner of the
  machine can delete a namespace of what the reviewer has learned.
- **What goes over the internet:** the reviewer uses the same AI model as the
  rest of your Kiro Crew and reads the pull requests through your `gh` sign-in.
  Nothing is written to GitHub unless you send a finding or turn on automatic
  posting in the app's settings file; a sent finding is a draft review only you
  can see until you publish it.
- **What the reviewer can do:** before each review, Code Review Sage puts the pull
  request, what it has learned and its review rules in a folder of the review's
  own, and the reviewer only reads and searches that folder. Kiro Crew approves
  each of those reads without asking you only while it stays inside that folder
  and your security settings allow it, and refuses anything else (a command, a
  file elsewhere, the internet) without asking. Every call is recorded in Kiro
  Crew's security log. Kiro Crew shows this when you install the app.
- **Turn it off:** **Apps → Library**, open the **⋯** menu on Code Review Sage,
  choose **Disable**. A review that is running stops; your reviews are kept.
- **Remove it** (once it is installed from the App Store): the same menu,
  **Uninstall**. **Keep app data** is ticked; untick it to delete the reviews
  and settings too. The copy that comes with Kiro Crew can be switched off but
  not removed.

## Troubleshooting / FAQ

**The page says the GitHub CLI is missing or not signed in.**
Install `gh` on the computer Kiro Crew runs on and sign in with
`gh auth login` in a terminal, then choose the refresh button on the page.

**A review shows “Failed” for a pull request.**
Open it: the reason is shown above the report, with a **Retry review** button.
If every review fails, check that an ordinary chat works.

**A review says Code Review Sage cannot review on this engine, or on Kiro CLI.**
Reviews run on KAS, Kiro Crew's default engine. Set the agent backend
(`agent.acp_backend`) to `kas` in Kiro Crew's settings, or remove the setting,
and start the review again. On Kiro CLI, updating kiro-cli to a release that
offers its v3 engine also works: Kiro Crew then runs the Kiro CLI pick on KAS.

**My repository is on GitHub Enterprise.**
Add the host to `github_hosts` in the app's `config.json` (see
[Development](#development)) and to Kiro Crew's own GitHub Enterprise hosts
(`dashboard.github_hosts`), and sign `gh` in for that host. You can then pin
the repository by URL and use it from the repository switcher like a `github.com`
repository.

**My repository is on GitLab.**
Code Review Sage reviews GitHub pull requests only. A repository on gitlab.com,
or on a GitLab server your dashboard lists, is refused with a message that says
it is on GitLab; adding that server to `github_hosts` does not change that.

**I want the pull request's description and checks next to the review.**
Open the **Pull request** tab beside **Sage Review** in the pull request's pane.

## Development

This repository is the externally packaged form of the `code-review-sage` app
that ships built into Kiro Crew. The two share a name, a version, the same
permissions and the same data folder, so a later Kiro Crew release can move an
existing built-in install onto this source in place, at a commit pinned in that
release. Until a user's Kiro Crew does that, it keeps running its built-in
copy, and nothing here changes what they run. [PORTING.md](PORTING.md) lists
every place this copy differs from the built-in and why.

| Path | What it is |
|---|---|
| `app.json` | The app manifest, including the `ui` entry, the three `backend.hooks`, the two skills and the `l10n` listing copy |
| `backend/entry.py` | The three hooks the manifest names |
| `backend/routes.py`, `backend/routes_parts/` | The 26 in-gateway routes, the run registry and the lifecycle hooks |
| `backend/_host.py`, `sage_lib/_host.py` | The only modules that reach the gateway (by name, through `importlib`) |
| `sage_lib/` | The review engine: the driver, the reviewer pool, the GitHub adapter, the report, the learning store |
| `skills/` | The reviewer's instructions (`sage-review`) and the learning workflow (`learn-from-sage`) |
| `ui/src/` | The dashboard page (React), built against `@kirocrew/app-sdk` |
| `ui/i18n/` | The page's strings in every language the dashboard ships |
| `ui/dist/index.mjs` | The built page, **committed**: an install is a plain clone with no build step |
| `ui/tests/` | UI tests (vitest + jsdom), with light stand-ins for the host SDK |
| `assets/` | Store icon, hero art and screenshot (raster, as the catalog requires) |
| `tests/` | Backend and manifest tests, runnable offline with pytest |
| `capture/` | Captures the README media from a real, isolated Kiro Crew, with a stand-in `gh` ([capture/README.md](capture/README.md)) |
| `docs/media/` | The README pictures and walkthrough, plus `media.json` (sizes, alt text, commits) |

### What it needs from Kiro Crew

Kiro Crew 0.15.0 or later installs it (`minKiroCrewVersion`): it is the first
stable release with App Kit level 44, which a review needs, and every host
surface it uses is public. The context its hooks are handed gives it the owner gate
(`ctx.require_owner`), the security event log (`ctx.audit`), the reviewer's
unattended pooled turns and the learning merge's one-shot turn (`ctx.turns`, `permissions.agentTurns` and `permissions.unattended`),
the gateway-run `gh` (`ctx.github_cli`, `permissions.githubCli`), the follow-up
chat (`ctx.chat_launch`, `permissions.chatLaunch`), the dashboard's model list
(`ctx.model_list`), and its own token for the report archive
(`=/api/artifacts`, and its own namespace to prune old reports) and the
notification push. The file guards and the redaction are the backend SDK's
(`kiro_crew.apps.backend_sdk`), the one host module `sage_lib/_host.py` names. A
missing one refuses or degrades the operation, never runs it some other way, and
`register_routes` reports what is missing through the app's health
(`tests/test_host_seams.py`, `tests/test_no_host_imports.py`).

A review runs on KAS: an unattended task runs only on an engine whose permission
requests are known, and Kiro CLI's own engine reads files without asking, so a
review there could not be held to its folder. A Kiro CLI pick runs on KAS when the
installed kiro-cli offers its v3 engine, and reviews there.

### Install from a clone

```bash
git clone https://github.com/KiroCrewCaptain/kirocrew-app-code-review-sage
kirocrew app install ./kirocrew-app-code-review-sage
```

On a Kiro Crew that still ships the built-in, the install is refused
(`app 'code-review-sage' is already installed`). Elsewhere, turn it on from
**Apps → Library**: the app runs its own code (`backend.hooks` in `app.json`),
so **Enable** opens **Trust “Code Review Sage” to run its own code?**, and
**Trust this app and enable** does both. `kirocrew app enable code-review-sage`
is refused with `app_execution_denied` until the app is trusted.
`kirocrew app disable code-review-sage` turns it off;
`kirocrew app uninstall code-review-sage` keeps the data and adding
`--purge-data` deletes it.

GitHub Enterprise hosts go in `github_hosts` in
`~/.kiro/crew/apps/code-review-sage/data/config.json` (the list replaces the
default, so keep `github.com`) and in Kiro Crew's `dashboard.github_hosts` (the
gateway runs `gh` only against a host it lists), with
`gh auth login --hostname <host>`.
`review.auto_post: true` in the same file posts every review's findings as a
draft review automatically.

### Tests

```bash
python -m pip install -r tests/requirements.txt   # includes a pinned Kiro Crew
python -m pytest
cd ui && npm ci && npm run typecheck && npm test && npm run build
git diff --exit-code -- dist                      # the committed bundle is the build
```

No test starts a model, calls GitHub or opens a socket beyond loopback.

### Re-capture the README media

The pictures and the recording come from a real, isolated Kiro Crew gateway
driven by [`capture/`](capture/README.md), on a Kiro Crew tree with the
built-in removed, and with the stand-in `gh` in front of the real one
(capture/README.md, "Code Review Sage's demo GitHub"). After any change to what
the app shows, run the command given there, then `python capture/check_readme.py`,
and look at every image and at a few frames of the video before committing (see
[CHECKLIST.md](CHECKLIST.md)).

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
