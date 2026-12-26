# Porting notes: built-in → external app

This repository was ported from Kiro Crew's built-in Code Review Sage at KiroCrew
`main` `55439d8770`:

- the app, `src/kiro_crew/apps/builtins/code_review_sage/` (`app.json`,
  `backend/routes.py` and `backend/routes_parts/*.py`, every `sage_lib/*.py`, both
  skills, and its own `tests/`);
- the dashboard page, `website/src/apps/code-review-sage/`, and its store art,
  `website/public/app-assets/code-review-sage/`;
- the `apps.codeReviewSage.*` strings of `website/src/i18n/locales/*.json` (for
  English, `en.json` and `en.manual.json` merged), plus the eight dashboard keys
  the page also reads (`app.collapse_sidebar`, `app.expand_sidebar`,
  `apps.issueRadar.components.prDetail.labels`,
  `components.resizeHandle.drag_to_resize`, `lib.scriptLabel.*`);
- the tests outside the app: `test/test_routes_parts_sage_composition_contract.py`,
  `test/test_sage_backend_routes_coverage.py`, `test/test_review_driver_loopback.py`,
  the Code Review Sage cases of `test/test_instance_credential_pairing.py`,
  `test/test_chat_folder_created_at.py`, `test/test_windows_replace_retry_sweep.py`,
  `test/test_security_source_scan_invariants.py`,
  `test/test_transport_permission_floor.py` and
  `test/test_surface_deny_notice_sites.py`, and every
  `website/src/test/CodeReviewSage*.test.*`, `codeReviewSage*.test.ts` and
  `Sage*.test.*`, plus the page's own `api.coverage.test.ts`.

Paths with a line number below refer to that commit. A **gap** is something the
built-in gets from Kiro Crew that an external app has no public way to get yet;
closing one is a Kiro Crew change (a generic, app-agnostic App Kit seam), not a
change here.

## What carried over unchanged

- `app.json` `name` (`code-review-sage`), `version` (`0.9.7`; the wheel built-in is
  `0.9.6`, the last release with a built-in copy, and this release is the one Kiro
  Crew pins when it deletes that copy), `author`,
  `permissions` (`api: ["/api/apps/code-review-sage", "/api/apps/code-review-sage/*",
  "/api/source/pull-request"]`, `network`, `storage`; the last `api` entry is the
  one kirodotdev/KiroCrew#36343 adds to the built-in's own manifest, which the
  pull-request tab and the publish bar call, see gaps 2 and 3; and `chatLaunch`,
  `{"keyPrefix": "sage-followup-", "agents": ["code-review-sage-reviewer", "kirocrew"],
  "folder": "Sage Review", "memoryModes": ["persistent"]}`, which
  kirodotdev/KiroCrew#37492 adds to the built-in's own manifest for the follow-up
  chat, see gap 1; and `githubCli`, the nine `gh` commands this app runs, which
  Kiro Crew App Kit level 31 adds to the built-in's own manifest so the gateway
  can run them for the app through `ctx.github_cli` without handing it the token;
  and, which kirodotdev/KiroCrew#46944 adds to the built-in's own manifest for the
  move onto the public seams, `agentTurns` and `unattended` (a review as an
  unattended pooled turn of the app's own reviewer agent, App Kit level 44),
  `=/api/artifacts` (the report archive created with the app's own token) and the
  poster's two `gh` commands, `POST repos/{owner}/{repo}/pulls/{number}/reviews` and
  `DELETE repos/{owner}/{repo}/pulls/{number}/reviews/{id}`), `dependencies` (`commands: ["gh"]`), `platform`,
  `defaultEnabled: false`, `skills`, and every display field. 
  `tests/test_manifest_contract.py` compares them with the built-in's manifest
  (`tests/fixtures/builtin-app.json`), because adoption refuses a manifest that
  widens a grant or forces the app off.
- Both skills, `skills/sage-review/SKILL.md` and `skills/learn-from-sage/SKILL.md`,
  byte for byte (pinned by digest), so the materialized skill names and the
  reviewer's instructions do not change.
- The review engine's judgment in `sage_lib/`: the one-isolated-session-per-change
  driver, the worker response envelope and its capability binding, the
  blast-radius signals, the Focus Report, the learning store and its
  consolidation, the GitHub adapter and the draft-only posting payload. How a
  review RUNS changed (see "The review runs on the gateway's turn pool" below).
- Every route's method, path, validation, status codes and response shape; the
  run registry (`runs.json`) and its claims; the owner gate on every write.
- Where the data lives: `<data home>/apps/code-review-sage/data/` (`config.json`,
  `runs.json`, `repos.json`, `runs/`, `results/`, `reports/`, `learnings/`). The
  library derives it from the gateway's data home exactly as the built-in did,
  and it is the directory the gateway hands an installed app as `ctx.data_dir`
  (`register_routes` logs a context that names another one). An update or an
  adoption keeps `data/`, so nothing a user has is lost.
- The scripts (`<python> sage_lib/store.py --ensure`, `sage_lib/learning.py`,
  `sage_lib/pipeline.py`, `sage_lib/report.py`) still run from the app root for a
  person's own chat (the `learn-from-sage` skill). The reviewer runs none of them.

## What changed, and why

| Built-in | Here | Why |
|---|---|---|
| No `backend` in `app.json`; `register_routes(app)` called by the `BUILTIN_NAMES` loop and adding 26 absolute routes to `app.router` (`backend/routes.py:550-649`) | `"backend": {"hooks": {"routes", "on_startup", "on_shutdown"}}`, all three in `backend/entry.py`, which forwards to `backend/routes.py`: `register_routes(ctx) -> list[Route]` (`routes.ROUTE_TABLE`, relative paths, the same 26 method/path pairs in the same order), `on_startup(ctx)`, `on_shutdown(ctx)` | The `hooks.routes` contract. `Route` is the app's own frozen dataclass (`backend/_host.py`), accepted structurally from App Kit level 1. The handlers keep their one-argument shape; each record's handler looks its function up by name at call time. The gateway executes a hook's module once per hook entry, so the entry module holds no state and the routes module (imported once, as a sibling) holds all of it. |
| `app.on_startup` hooks for the layout self-heal, the orphan run-dir reap and the transcript sweeper; `app.on_cleanup` retired the review pool (`backend/routes.py:576-643`) | `on_startup(ctx)` runs the same three (the first two off the loop, as before; a re-run replaces the sweeper instead of stacking one); `on_shutdown(ctx)` stops the sweeper and retires the review pool | The gateway's application is frozen once it serves; an app must not append to it. `on_shutdown` also runs on disable and update, not only at exit, so the shared reviewer subprocess no longer outlives a disabled app. It also asks every running review to stop between changes; a review or post task still alive when the next copy loads (an update re-imports the module in the same process) stays live there, its pull requests stay claimed, and its outcome is taken up when it ends, so the new copy never reads it as interrupted or admits a second review or post beside it. |
| `_require_enabled` on the two follow-up handlers (`backend/routes.py:268-290`) | Removed | The route registry deregisters a disabled app's routes; a request already in flight after `on_shutdown` meets an unbound context, and the owner gate refuses it (`tests/test_backend_routes_followup.py::test_a_shut_down_app_starts_no_follow_up`). The `app_disabled` 403 code is gone; the page never branched on it. |
| Absolute self-imports `kiro_crew.apps.builtins.code_review_sage.backend.routes_parts.*` (`backend/routes.py:136-207`), `sys.path.insert(<app root>)` and `from sage_lib import ...` (`backend/routes.py:59-80`, `sage_lib/review_pool.py:45-47`, and the five scripts) | Relative imports everywhere (`from ..sage_lib import ...`, `from . import store`); a script run adds the app root to `sys.path` only when it IS a script (`__package__` empty) | Hook files load into a synthetic package named after the app. Nothing of this app now lands under a bare top-level name (`sage_lib`) or on `sys.path` in the gateway (`tests/test_manifest_contract.py` loads the hooks through the gateway's own loader and checks both). |
| `kiro_crew._facade_compose.compose` (`backend/routes.py:135`) | `backend/_compose.py`, the same rebinding without the orchestrator-class branch the routes never used | A private module. Pure, no policy; the ported composition-contract test pins what it must do. |
| `kiro_crew.dashboard.handlers._shared.require_owner_dashboard_request` (`backend/routes.py:52`, and every part) | `ctx.require_owner(request, operation)` through `_host.require_owner` (App Kit level 1), bound as `require_owner_dashboard_request` on the facade so the parts read unchanged | The same host gate. A denial is audited as `code-review-sage.<verb>` (the built-in wrote `code_review_sage.<verb>`). No context, or a context without the seam: every caller is refused, the owner included. Deleting a namespace asks with `host_only=True` from App Kit level 115 on, so it is the machine owner's alone. |
| `kiro_crew.sel.sel().log_api_access(caller="code-review-sage", ...)` for settings and namespace writes (`backend/routes_parts/settings.py:199`, `namespaces.py:88`) | `ctx.audit.record(operation, outcome, resources=...)` behind the facade's `sel()` | The level-0 audit seam. Rows read caller `app:code-review-sage`, operation `code-review-sage.update_review_settings` / `.create_namespace` / `.delete_namespace`. A context without it is a logged warning, as a failed audit write was. |
| `kiro_crew.loop_lock.LoopBoundLock` (`backend/routes.py:53`) | `_host.LoopBoundLock`: an `asyncio.Lock` rebuilt for each new loop | Private, and a few lines. Every contender is on the gateway's one loop. |
| `request.app["state"]` captured at registration (`backend/routes.py:597-604`) | `ctx.http_app["state"]` (granted because the manifest declares routes) | The same object; without it there is no bell notification and no follow-up, and health says so. |
| `kiro_crew.security.redact_credentials` / `redact_exfiltration_urls`, a **no-op** when the import failed (`sage_lib/store.py:716-731`, `review_driver.py:57`, `learning.py:643`, `pipeline.py:29`) | One redactor, `store.redact_text`, over the same two host passes; a host without them gets `[REDACTED: redaction unavailable]` instead of the text | Model-written text leaves this app for GitHub and the dashboard; a missing redactor must withhold it, not pass it through. |
| `kiro_crew.hooks.safe_read_file_bytes_nolink`, falling back to a plain `read_bytes` that follows links (`sage_lib/store.py:735`, `results.py:21`, `report.py:35`) | The same reader; without it the read is refused | The worker-reachable tree is exactly where a planted link lands. |
| `sage_lib/review_pool.py`: an approval with no security event log (`_sel is None`) still approved (`:113`, `:385-425`) | Refused with `SEL_UNAVAILABLE_REFUSAL` | The permission decision must be audited; a host that cannot record it does not get the tool. |
| `kiro_crew.config.loader.read_local_secret`, falling back to `<home>/.local_secret` when the import failed (`sage_lib/review_driver.py:749-784`) | The same resolver, looked up at call time; without it no credential is sent | That file names whichever gateway generation wrote it last. |
| `kiro_crew.platform_compat` and `kiro_crew.slugs.refused_slug_char`, imported unguarded (`sage_lib/learning.py:47-48`) | Looked up by name; no lock helpers refuse the consolidation lock (`OSError`), no slug reporter names no character | Fail closed where it guards, degrade where it only reports. |
| `kiro_crew.artifacts._SLUG_RE`, unguarded (`sage_lib/report.py:30`) | The host's pattern, else the same pattern restated (pinned equal) | Never more permissive. |
| `kiro_crew.shared_crew.admission.OperationKind` / `turn_gate.run_admitted_or_raise`, unguarded (`sage_lib/review_pool.py:749-750`) | Looked up by name; without them the review is refused before any turn | As before, a host without the gate failed the review; now with a reason. |
| `kiro_crew.atomic_write.atomic_write` / `read_bytes_with_retry`, `kiro_crew.user_json.loads_user_json`, `kiro_crew.model_registry`, `kiro_crew.hooks` (`backend/routes.py:49-54`) | The gateway's own, through `backend/_host.py`, each with a fallback (see gap 7) | No seam. |
| `kiro_crew.dashboard.chat_folder_order.next_folder_order`, `mate_folders.home_owner_of` (`backend/routes.py:368-369`) | The gateway's own; without the mate-home helper no existing folder is adopted (a new one is made) | No seam; the fallback never files a follow-up into a crewmate's home. |
| Loggers `kiro_crew.apps.builtins.code_review_sage.*` / `sage_lib.*` | `kirocrew.app.code-review-sage` for the routes (unchanged), `<package>.sage_lib.*` for the library | The library logger names follow the package the gateway loads it into. |
| GET routes answered HEAD too (aiohttp's `add_get`) | GET only | The registry dispatches the five methods a record may name. The page sends no HEAD. |
| `iconUrl` / `heroImage*` as absolute `/app-assets/code-review-sage/*.svg`, `screenshots` `/app-assets/…` | `iconPath` / `heroImage*` / `screenshots` as repo-relative PNGs under `assets/` | A registry app's art is repo-relative, and the catalog's publish step refuses SVG for a non-builtin source. The PNGs were rendered from the built-in SVGs (kept beside them) in headless Chromium: the icon at 512×512 on an opaque tile with `--ico-a` / `--ico-b` resolved to fixed colours, the heroes at 1200×675 and the detail heroes at 1200×288. `screenshot-main.png` is the built-in's. |
| `ui.pages` `[{"route": "/code-review-sage", "label": "Code Review Sage", "icon": "ScanSearch"}]`, page compiled into the dashboard (`website/src/apps/builtinRegistry.ts`) | `ui.entry: "dist/index.mjs"` (a committed ESM bundle built from `ui/src/`), `ui.pages` `[{"route": "/apps/code-review-sage", "label": "Code Review Sage"}]`, no `icon` | An installed app ships its page as a bundle AppHost loads. The legacy `/code-review-sage` route and `ScanSearch` glyph of an adopted record come from Kiro Crew's adoption pin, never from this manifest. |
| App Store copy keys in the dashboard catalogs (`website/src/components/appstore/appManifest.ts:143-156`) | `l10n` block in `app.json` for the 11 non-English locales | The listing copy travels with the app: the `apps.codeReviewSage.manifest` subtree of `ui/i18n/<locale>.json`, kept equal by a test. |
| No `minKiroCrewVersion`, no `license` | `"minKiroCrewVersion": "0.15.0"` (since 0.9.8; `0.13.0` before), `"license": "Apache-2.0"` | 0.15.0 is the first stable release with App Kit level 44, which a review needs (`sage_lib/_host.py` `REQUIRED_SDK_LEVEL`); 0.14.x ships level 20. 0.13.0 was the first release line with App Kit level 1; a 0.12.x route registry skips every record that is not its own `AppRoute`, so every route of this app would answer 404 there. |
| The rail header showed a fixed `v2.0` (`website/src/apps/code-review-sage/components/RailHeader.tsx:24`) | `v` + `app.json` `version`, imported from the manifest at build time (`ui/tests/SageRailHeaderCov80.test.tsx` reads the same field) | The page named a version the app never had; the listing says the manifest's version, so the header must too. |
| `GET /runs` reported the pool's static default cap (5) until the first review created the pool (`sage_lib/review_pool.py:966-974`, `backend/routes_parts/review_runs.py:591`) | With no batch running, `max` is the configured `review.max_concurrent` (`effective_max_concurrent()`, read off the loop) | The progress panel read "0 of 5 reviewers busy" for a review that then ran one at a time (`tests/test_backend_routes.py::test_runs_reports_the_configured_cap_before_the_first_review`). |
| A built-in that ran a review has `.kiro/settings/cli.json` in its record's folder, beside `app.json`: the review worker's Kiro CLI workspace settings (`sage_lib/review_pool.py` `_write_effort_overlay`, written into the worker's working directory, the app's folder) | The tree ships `.kiro/` (`.kiro/README.md`; `.kiro/settings/` is ignored) | Adoption refuses to swap a record whose folder holds an entry beside `app.json` that nothing rebuilds and the pinned tree does not ship, so every user who had run a review would have stayed on the built-in. An entry the tree ships is replaced, as an update replaces it, and the next review writes the settings again (`tests/test_adoptable_root.py`). |
| The Japanese third highlight said findings are posted as a pending draft GitHub review you submit (`website/src/i18n/locales/ja.json:1157`) | Translated from the English highlight: reviews are read in the app and nothing is posted unless you ask (`app.json` `l10n.ja`, `ui/i18n/ja.json`) | Every other locale says what the English says; this one described a different behaviour. |
| The review ran on Kiro Crew's private ACP runtime, which the pool started per batch and approved every tool call of itself after the permission floor, writing its own SEL rows (`sage_lib/review_pool.py`) | Each review task is ONE unattended pooled turn of this app's own reviewer agent, `ctx.turns.pool().run(..., agent="code-review-sage-reviewer", work_dir=..., tools=["fs_read", "grep"], unattended=True)` (App Kit levels 38 and 44), at the settings' model and effort, with the tool feed relayed as activity and the pool's width set from `review.max_concurrent` | The gateway owns the session, the admission, the gate and every approval: a call is approved without a prompt only on the allowlist, inside the task's own work dir and where `POLICY ∩ PROFILE` does not deny it, and every other call is refused, never asked, with an SEL row each. The app approves nothing itself. |
| Reviews ran as `code-review-sage-reviewer` when a spec of that name was installed, else as `kirocrew` (gap 5) | The app ships its reviewer, `agents/code-review-sage-reviewer.json`: a read and a search, `includeMcpJson: false`, nothing pre-approved | An unattended task runs only one of the app's own agents, and only one whose spec approves nothing itself. `permissions.chatLaunch` already names it, so a follow-up chat runs it too. |
| The reviewer fetched the pull request with `gh api` from its shell, normalized it with `sage_lib/pipeline.py prepare`, loaded the learned patterns with `learning.py list-for-review` and staged a fix's learning with `learning.py stage` | This app's own code prepares each task's work dir before the task (`sage_lib/workspace.py`): `change.json`, `change.diff`, `learned-patterns.md`, the rule pack and `ruleset.md` (the `sage-review` skill), fetched through `ctx.github_cli`; the reviewer reads and searches only there, and a fix's learning comes back in the response envelope (`learning`) and is staged by the driver | An unattended task has no shell: a command's reach cannot be judged, so it is refused. The skills stay byte for byte; the task prompt tells the reviewer the app has run their commands. |
| A separate poster session posted the draft with `gh api` from its shell and wrote its own `posted_comments` | `review_driver._post_draft`, this app's code: `GET .../reviews`, `DELETE .../reviews/{id}` of only this app's stale PENDING draft, `POST .../reviews --input -`, all through `ctx.github_cli`; delivery still counts only once the read-back confirms the draft's content | No LLM turn writes to the pull request, and the token never reaches the app. |
| Every `gh` call ran through Kiro Crew's private `github_runner` (`sage_lib/discovery.py`) | `ctx.github_cli.run(args, ...)` (App Kit level 32) for the 11 commands `permissions.githubCli` declares | The gateway holds each argv to a declared command, pins its host (an Enterprise host must be in the operator's `dashboard.github_hosts` as well as in this app's own `github_hosts`), audits it, and returns only the exit code and the redacted output. |
| The report archive dialled the gateway's own `/api/artifacts` on loopback with its internal secret, and pruned old reports with `DELETE /api/artifacts/{slug}` | `POST /api/artifacts` with the app's own token (`ctx.app_token()`, `=/api/artifacts`), which marks the report `created_by_app`; the prune keeps the newest 20 of the rows so marked and deletes the rest through `DELETE /api/apps/code-review-sage/artifacts/{slug}` (`sage_lib/gateway_api.py`) | The gateway deletes there only an artifact this app created; a report made before the mark existed is never pruned. |
| The finished-run and posted notifications called `state.notify` off the dashboard state | `POST /api/notifications/push` on the declared `reviews` channel (`notifications.channels`) | The push route every app may call; the gateway names this app as the source. |
| A follow-up seeded the kiro-cli transcript's session id into the session map (`state.sessions.seed_conversation`) and made its folder through `state.mutate_folders` | The review turn runs with `keep_transcript=True`; the gateway records it as this app's own and answers a record id, kept beside the run (`sage_lib/followup.py`); a follow-up readies the person's chat with `ctx.chat_launch.prepare(key, resume=id)` (App Kit level 40), and the page's `createChat({..., resume})` is the one step that seeds it | The gateway resumes only a turn it recorded itself. A review on an engine that keeps no transcript offers no follow-up, as before; a descriptor the built-in kept names no record of the gateway's and is not offered. |
| The settings page listed `model_registry.display_list("claude_code")` | `ctx.model_list(request)` (App Kit level 26), the dashboard's own list for the configured engine, its rows' `model_id`; a model is checked with the SDK's `is_model_picker_id` | The model a review asks for is checked again by the pool. |
| The learning merge was a pool task whose worker wrote the merged file | `ctx.turns.run_oneshot` (level 2), a tool-less turn given both files inline; its reply is the merged ruleset | No worker writes anything, and the merge runs on every engine. |

## Every host surface is public

No module of this app has an `import kiro_crew` statement, and the only Kiro Crew
name in its code is the backend SDK package, `kiro_crew.apps.backend_sdk`, which
`sage_lib/_host.py` looks up by name (`sdk` / `require_sdk`), answering `None` on a
gateway whose SDK is older than App Kit level 44 (`REQUIRED_SDK_LEVEL`).
Everything else comes from the App Kit context the hooks are handed, bound once
(`sage_lib/_host.py`, `bind` / `seam`). `tests/test_no_host_imports.py` pins all of
it: no other host name, no lookup of an arbitrary module, every SDK name published
at or below the required level, and no read of the dashboard state.
`register_routes` reports what a gateway lacks through `ctx.health`
(`backend/_host.py`, `capability_issues`).

| Built-in reach | Public replacement | Without it |
|---|---|---|
| `acp.runtime.AcpRuntime`, `acp.types`, `acp_backends`, `agent_sdk.capabilities_for`, `agent_sdk.drivers.acp.build_acp_provider`, `session_pid`, `permission_floor`, `llm_helpers._steer_host_deny`, `sel`, `shared_crew` admission, `workspace_cli_settings`, `kiro_cli`, `config.loader` agent reads, `effort`, `sandbox`, `edition`, `lts_boot` | `ctx.turns.pool().run(..., unattended=True)` (levels 38, 43, 44) and `ctx.turns.run_oneshot` (level 2), behind `permissions.agentTurns` and `permissions.unattended` | No review or merge starts; the preflight and health say why |
| `github_runner` | `ctx.github_cli` (level 32), `permissions.githubCli` | Every `gh` read and the poster refuse with a setup reason |
| `config.paths.config_dir` | `ctx.data_home` (level 26); a script run outside the gateway reads `KIROCREW_HOME`, else `~/.kiro/crew` | The standalone resolution |
| `config.paths.kiro_sessions_dir`, `dashboard` session map and folders | `ctx.chat_launch.prepare` (level 40), `PooledTurn.resume` | No follow-up is offered |
| `loopback_http`, `config.loader.read_local_secret`, the internal secret | `ctx.app_token()` and `ctx.gateway_origin()` (level 5) on `=/api/artifacts` and the app's own namespace | No report is archived; the in-app report is unaffected |
| `state.notify` | `POST /api/notifications/push`, `notifications.channels` | No bell notification |
| `model_registry` | `ctx.model_list(request)` (level 26), SDK `is_model_picker_id` (level 26) | The page offers only "Default (agent config)" |
| `config.loader.KiroCrewConfig` (`dashboard.gitlab_hosts`) | SDK `gitlab_hosts()` (level 22) | Only gitlab.com is worded as GitLab |
| `security.redact_credentials`, `redact_exfiltration_urls` | SDK `scrub_outbound` (level 7), the `ctx.scrub.outbound` pass | The text is withheld (`[REDACTED: redaction unavailable]`) |
| `hooks.safe_read_file_bytes_nolink` | SDK `read_bytes_nofollow` (level 7) | The read is refused |
| `platform_compat` (`restrict_to_owner`, `file_lock`, `open_create_or_existing`, `is_link_or_junction`), `owner_only_files.ensure_directory`, `atomic_write` (`atomic_write`, `replace_with_retry`, `read_bytes_with_retry`, `read_json_or`), `pinned_fs` (`pin_parent`, `supports_pinned_walk`) | The SDK names of the same job: `restrict_to_owner`, `replace_with_retry`, `read_bytes_with_retry` (21), `open_create_or_existing` (22), `file_lock`, `is_link_or_junction`, `ensure_owner_only_dir`, `atomic_write` (7), `pin_parent`, `supports_pinned_walk`, `PinnedPathRefusal` (14) | The standalone fallback each module names; the consolidation lock refuses |
| `atomic_write.anchored_parent`, `refuse_linked_parent`, `platform_compat.remove_with_retry`, `user_json.loads_user_json`, `slugs.refused_slug_char`, `artifacts._SLUG_RE`, `dashboard.chat_folder_order`, `mate_folders` | This app's own code: the link refusal and the lexical anchor below the data home (`store._trust_anchor`, with the SDK's link check), the Windows sharing-violation retry of a tree delete (`store.remove_tree`), the BOM-tolerant JSON read, the namespace character reporter and the slug grammar restated (each pinned equal to the gateway's in `tests/test_host_seams.py`); the follow-up folder is the gateway's (`ctx.chat_launch.prepare`) | Not needed |

## Remaining gaps

1. **Opening a new follow-up session: closed.** The built-in's page armed the
   resume (`POST .../followup`) and then created the named chat slot through the
   dashboard's own `POST /api/chat/slots` (`website/src/apps/code-review-sage/components/ReviewChat.tsx:155`),
   with the reviewer's agent, the `Sage Review` folder and the title. That path
   is outside this app's API grant, and adoption refuses a widened grant. This
   copy sends the same create through the host's chat launcher,
   `useChatLauncher().createChat` (App Kit seam level 10,
   kirodotdev/KiroCrew#37492), with the same key, agent, title, folder and memory
   mode, title and folder only on a new session, and then opens the key it
   answers with `openChat({slotKey})`. The gateway holds that create to the
   manifest's `permissions.chatLaunch`, which declares exactly what the built-in's
   own manifest declares (`tests/test_manifest_chat_launch.py` pins it to the
   follow-up's key derivation, both review agents, the folder and the memory
   mode), so adoption is no widening. A slot the built-in opened before the seam
   is the person's chat under the same prefix, and reopens the same way.
   `createChat` is feature-detected on the launcher, never by the level: on a
   host without it this copy only CONTINUES a follow-up session that already
   exists (`openChat({slotKey})`), and says plainly that a new one cannot be
   opened from the app there
   (`apps.codeReviewSage.components.reviewChat.new_session_unavailable`).
2. **The pull request's own view: closed.** The built-in's detail pane had a
   "Pull request" tab rendering the dashboard's shared `PullRequestPanel`
   (description, checks, comments, the file diff, commits) and header chips
   (open/merged, mergeable, failing checks), all from the dashboard's
   `/api/source/pull-request` (`components/PrReviewDetail.tsx`,
   `components/PrSourcePanel.tsx`). This copy has the same tab and chips: the
   panel is the App SDK's `PullRequestPanel` (seam level 2,
   kirodotdev/KiroCrew#32665), feature-detected in `ui/src/hostSdk.ts`, and the
   payload is read with the dashboard client's body through the host's scoped
   client (`sourceApi.pullRequestSource` in `ui/src/api.ts`), under the panel's
   own query key so the header and the tab share one request. The manifest
   declares `/api/source/pull-request`, which kirodotdev/KiroCrew#36343 (owner
   ruling on Kiro Crew #26967: an app gets what its built-in already uses) also
   declares in the built-in's manifest, so adoption is no widening
   (`permission_refusal` answers `None`). On a host without the SDK panel the
   pane shows the review alone and links the pull request out to GitHub.
3. **Publishing the draft review: closed.** The built-in's publish bar (Approve
   / Request changes / Submit as comment, two clicks, bound to the draft's
   content digest, `components/DraftReviewActions.tsx`) is back, with every
   guard it had: the delivery-evidence and superseded-draft gates, the
   redacted-content and stale-head refusals, Approve withheld while auto-merge is
   armed or the base branch keeps stale approvals. It reads the pending review
   and submits it through the dashboard's `/api/source/pull-request/pending-review`
   and `/submit-review` on the scoped client (`sourceApi` in `ui/src/api.ts`),
   with the dashboard client's request bodies; both are children of the declared
   `/api/source/pull-request`. A refusal keeps the gateway's sentence and its raw
   body (`SourceApiError`), so the sign-in hint and the other markers read the
   same as on the built-in.
4. **The review runtime: closed.** A review is an unattended pooled turn of this
   app's own reviewer agent (`ctx.turns`, levels 38 and 44). The engine is the
   gateway's to judge: an unattended task runs only on an engine whose
   permission requests are known, by its positive identity. On KAS, Kiro Crew's
   default, a review runs, and so it does on a Kiro CLI pick when the installed
   kiro-cli offers its v3 engine, which the gateway then runs on KAS. On Kiro
   CLI's own engine (an older kiro-cli) it is refused before a session opens,
   because that engine reads files inside the session's folder without asking, so
   an unattended read could not be held to the work dir; on any other engine
   (claude, opencode, goose, pi, deepseek, copilot, strands) it is refused
   too. The app words both refusals (`review_pool.KIRO_CLI_UNSUPPORTED_MESSAGE`,
   `ENGINE_UNSUPPORTED_MESSAGE`), and the page shows them in every locale. The
   built-in reviewed on every engine, through its own runtime.
5. **The reviewer agent: closed.** This app ships `code-review-sage-reviewer`
   (`agents/`): a read and a search, nothing pre-approved. A follow-up the
   built-in kept named `kirocrew`, and is not offered (gap 1).
6. **Report archive and notifications: closed.** The app token's create on
   `=/api/artifacts` and the own-artifact delete; the push route.
7. **File helpers: closed.** The SDK's helpers, and this app's own code for the
   few the SDK does not publish (table above). Where the SDK is missing, the
   fallbacks keep the standalone behaviour or refuse, as before.
8. **Execution trust.** A built-in's in-gateway Python is exempt from the
   third-party execution gate (`apps/execution.py`, `is_builtin_app`). This copy's
   hooks load only when the operator trusts it (`agent.apps_trusted`, or
   `agent.apps_allow_third_party`). For an existing user Kiro Crew's adoption
   writes that grant for this repository; a fresh install goes through the normal
   trust dialog.
9. **Styles.** The page keeps the built-in's Tailwind utility class strings. They
   render because the dashboard's stylesheet still carries them while the
   compiled built-in page ships with Kiro Crew.
10. **Dashboard components restated in the bundle** (`ui/src/host/`): the menu
    (the dashboard's is Radix), the dialog focus trap, the column-resize hooks,
    the resize handle, the narrow-viewport check, the icon button, the GitHub
    mark and a few pure helpers (`safeHttpUrl`, `pullRequestErrorDetails`,
    `refusedLetterParams`, `focusOnMount`). Each drops the dashboard-only parts
    (guide probes, stacked overlay coordination, the layout transition, the
    label bubble, storage tier reclaim). An App SDK export of the menu and the
    dialog trap would remove the copies.
11. **Store listing localization.** The catalog's publish step does not carry
    `l10n` yet, so a store row that is not installed shows the English fields.
12. **Sidebar icon on a fresh install.** The `ScanSearch` glyph and the
    `/code-review-sage` route are shown only for an adopted record (from Kiro
    Crew's pin). A fresh install lives at `/apps/code-review-sage` with the
    `iconPath` image.
13. **Author.** `app.json` keeps `"author": "kirocrew"`, the built-in's value; the
    catalog's publish step refuses a manifest-asserted reserved author, so
    attribution is stated on the catalog row.
14. **Built-in-only references left in core** (they go with the core copy, in the
    Kiro Crew change that pins this release). `security_posture.py:1158-1180`
    (the sage paths), the `github_runner.py:7` docstring, the gate rows in
    `test/test_transport_permission_floor.py:803`,
    `test/test_surface_deny_notice_sites.py:151`,
    `test/test_mcp_call_site_auth_coverage.py:99`,
    `test/test_subagent_shared_scratch.py:1207`,
    `test/spawn_audit_app_spawns.py`, `test/test_ci_file_shards.py`,
    `test/campaign_facade_inventories/kiro_crew.apps.builtins.code_review_sage.backend.routes.json`,
    `test/integration/test_boot_smoke.py`, `test/gui_user/features.json` and the
    `website/scripts/capture-sage-*.mjs` scripts name the built-in. They go when
    the built-in does. Core tests that use `code-review-sage` only as a sample
    app name or agent name (token auth, API health, dashboard approval, the ACP
    client's hooks and the others) stay in Kiro Crew with a neutral fixture.

## Fixes since the port

Each change that landed on the built-in after the port (Kiro Crew `main` after
`55439d8770`), carried here so a user on this copy has it too.

| Kiro Crew | What a user sees | Here |
|---|---|---|
| kirodotdev/KiroCrew#45506 | The built-in declares the `gh` commands it runs (`permissions.githubCli`), so the gateway can run them for the app | `app.json`, `tests/fixtures/builtin-app.json` (twin #10); `tests/test_github_cli_catalog.py`, ported from the built-in's own test |
| kirodotdev/KiroCrew#45646 | The gateway hands `gh` the host it checked; the built-in's catalog test holds each argv to be already canonical | `tests/test_github_cli_catalog.py` |
| kirodotdev/KiroCrew#46566 (merged as kirodotdev/KiroCrew#46588) | After Draft all, the Draft review section shows the draft this run just posted instead of "No draft review on this pull request.", without reopening the pull request. A pending draft the run did not create is still refused for publishing | `ui/src/components/DraftReviewActions.tsx`; `ui/tests/CodeReviewSagePublish.test.tsx` |
| kirodotdev/KiroCrew#38781 | A pinned GitHub Enterprise repository keeps its host, so opening it from the repository switcher queries that Enterprise instance instead of github.com. Repositories with the same owner/name on different GitHub hosts remain separate, and existing pins without a host continue to mean github.com | `sage_lib/discovery.py`, `backend/routes_parts/repos.py`, `ui/src/lib/repoIdentity.ts`, `ui/src/context.tsx`, `ui/src/components/RepoSwitcher.tsx`, `ui/src/components/AddReposModal.tsx`; `tests/test_discovery.py`, `tests/test_paste_pr_link.py`, `tests/test_user_repos.py`, `ui/tests/CodeReviewSageAddRepos.test.tsx`, `ui/tests/CodeReviewSageChangeKey.test.tsx`, `ui/tests/CodeReviewSagePersist.test.tsx` |
| kirodotdev/KiroCrew#31145 (part of kirodotdev/KiroCrew#22196) | With `agent.acp_backend` set to a backend the shared review runtime cannot drive but a per-session client can (`claude`, `opencode`, `goose`, `pi`, `deepseek`, `copilot`, `strands`), each review runs on that backend instead of on kiro-cli with a warning, and an LTS build runs it there instead of refusing it. Each in-flight review is its own process, under the same concurrency cap and the same `review.effort`, with temporary memory, and is stopped when the app is disabled. No follow-up chat is offered for such a review | `sage_lib/review_pool.py`; `tests/test_review_pool.py`, `tests/test_review_pool_lts_floor.py`, `tests/test_followup.py`, `tests/test_host_seams.py` |
| kirodotdev/KiroCrew#33491 | A repository on gitlab.com or on a GitLab host the dashboard lists is refused with a sentence that names it as GitLab, and Add repository takes a remote as `git remote -v` prints it (`git@host:group/repo.git`) | `sage_lib/adapters.py`, `backend/routes_parts/repos.py`, `backend/routes_parts/review_runs.py`, `ui/src/components/AddReposModal.tsx`; `tests/test_adapters.py`, `tests/test_add_repo_remote.py`, `ui/tests/CodeReviewSageAddRepos.test.tsx` |
| kirodotdev/KiroCrew#32970 | Kiro Crew's Enterprise Edition is now the LTS Edition. An LTS build keeps the review floor (no automatic fall back to Kiro CLI, a KAS the boot proved unstartable refused before any process); before this the copy asked only for the old names, so on a current LTS build it read as `oss` and fell back. The old names are still asked on a host from before the rename | `sage_lib/review_pool.py`; `tests/test_review_pool_lts_floor.py` (renamed from `test_review_pool_enterprise_floor.py`), and the test dependency now pins Kiro Crew `main` `af94fac51f` |
| kirodotdev/KiroCrew#31136 | A namespace create or delete whose body is JSON but not an object (an array, a string, a number) answers 400 `body_not_object` instead of failing inside the handler | `backend/routes_parts/namespaces.py`; `tests/test_backend_routes_coverage.py` |
| kirodotdev/KiroCrew#21307 | The poster pipes the draft review's JSON to `gh api ... --input -` on stdin, so no temporary file holding the review is left on disk | `sage_lib/review_driver.py`; `tests/test_review_driver.py` |
| kirodotdev/KiroCrew#32618 | A review that finishes while it is open shows its report, instead of staying on "not ready" until it is reopened | `ui/src/context.tsx`; `ui/tests/CodeReviewSageReportAfterFinish.test.tsx` |
| kirodotdev/KiroCrew#33108 | Dismiss finding and Undo keep keyboard focus while they save, and after a failed save | `ui/src/components/FindingCard.tsx`; `ui/tests/CodeReviewSageFindingCardFocus.test.tsx` |
| kirodotdev/KiroCrew#32865 | Open shared copy opens the report through the dashboard's navigator, so in an app pop-out window it opens in the main window instead of loading the dashboard in the pop-out; a modified click still opens a new tab | `ui/src/components/ReportView.tsx` (the host's `useNavigate`, as this page has no router); `ui/tests/CodeReviewSageReportView.test.tsx` |
| kirodotdev/KiroCrew#37492 | Open a follow-up session works again on a review that has none yet: the panel creates the reviewer's chat through the host's chat launcher, held to the manifest's `permissions.chatLaunch` (gap 1). On a host before App Kit level 10 the panel keeps offering only Continue, as before | `app.json`, `ui/src/components/ReviewChat.tsx`, `ui/src/kirocrew-sdk.d.ts`; `tests/test_manifest_chat_launch.py`, `tests/fixtures/builtin-app.json`, `ui/tests/CodeReviewSageReviewChat.test.tsx`, `ui/tests/stubs/app-sdk.ts` |
| kirodotdev/KiroCrew#37408 | Nothing in the app: it redacts through the host's own passes, so it masks what the host's rule table masks. Its tests now plant generated tokens in their published formats, as the built-in's do, since a shape the table does not list is no longer masked. The test dependency pins Kiro Crew `main` `1dfee9ace2` | `tests/test_backend_routes_consolidation.py`, `tests/test_backend_routes_redaction.py`, `tests/test_discovery.py`, `tests/test_finding_headline.py`, `tests/test_host_seams.py`, `tests/test_learning.py`, `tests/test_report.py`, `tests/requirements.txt` |

## Layout

```
backend/
  entry.py              # the three hooks app.json names; holds no state
  routes.py             # the facade: state, follow-up endpoints, ROUTE_TABLE, hooks
  routes_parts/         # the handlers, composed onto routes.py (see its __init__)
    registry.py         # durable run registry (runs.json) + per-change claims
    review_runs.py      # pasted-link / whole-repo kickoffs, background driver, outcome
    run_threads.py      # per-run detail, report, cancel, delete, report archive
    publishing.py       # posting findings to the PR, dismissals, pending count
    repos.py            # repo + PR discovery, pinned-repo list
    settings.py         # review settings: model, effort, namespaces, concurrency
    namespaces.py       # learning namespaces, learnings view, consolidation
  _compose.py           # runs the parts on the facade's namespace
  _host.py              # owner gate, audit, the SDK file helpers, capability report
sage_lib/               # the review engine (its scripts also run from a person's chat)
  _host.py              # the bound context and the backend SDK lookup, nothing else
  review_pool.py        # each review task as one unattended pooled turn (ctx.turns)
  workspace.py          # a task's work dir, prepared by the app before the task
  gateway_api.py        # the app-token routes: the report archive, its prune, the bell
agents/                 # code-review-sage-reviewer, the reviewer the pool runs
skills/                 # sage-review, learn-from-sage (byte for byte)
ui/                     # the page: src/, i18n/, the committed dist/index.mjs
tests/                  # the backend suite (Kiro Crew as a pinned test dependency)
capture/                # README media: scenes, harness, the stand-in gh
```

## UI

The page is `ui/src/`, ported from `website/src/apps/code-review-sage/` with the
same markup, class strings and behaviour. `npm run build` in `ui/` writes the committed `ui/dist/index.mjs`; CI
rebuilds it and fails on a difference. Every request goes through the host's
scoped client (`useAppApi().raw`, handed to `setTransport` by the root), so a
path outside `permissions.api` is refused in the browser; the backend's `code`
and refused character are read back out of the client's refusal, as the
built-in read them off the response. Strings are `i18nT()` over
`ui/i18n/<locale>.json` for all 12 dashboard locales, under the dashboard's own
key paths; one key is new
(`apps.codeReviewSage.components.reviewChat.new_session_unavailable`, shown only on
a host without the chat launcher's create, gap 1).

One behaviour was fixed on the way: starting a review selected the new run
before the run list that names it was re-read, and the effect that drops a
stale selection (`ui/src/context.tsx`) judged it against the list from before
the start, so the detail pane fell back to "Select a review" instead of showing
the progress. The effect now waits for the re-read
(`CodeReviewSageShell.test.tsx`, "opens the review it just started").

| Built-in | Here |
|---|---|
| `fetch('/api/apps/code-review-sage/...')` | `ui/src/api.ts`, the same `sageApi` over the scoped client |
| `components/ErrorNotice`, `MarkdownRenderer`, `Clickable` | The same components from `@kirocrew/app-sdk/ui` |
| `components/SimpleSelect` | `Select` from `@kirocrew/app-sdk/ui` (a native `<select>` on an older host) |
| `guide/trustRoot.guideCaution` | `guideCaution` from `@kirocrew/app-sdk/ui` (no marker on an older host) |
| `hooks/useImeGuard`, `i18n/format.fmtDateTime` / `compareText` | The same names from `@kirocrew/app-sdk` |
| `components/ui/dropdown-menu` (Radix), `hooks/useDialogFocusTrap`, `hooks/useColumnResize` / `usePointerDrag` / `useIsMobile`, `components/ResizeHandle`, `ListDetailBack`, `Tablist.useRovingTabs`, `components/ui.IconButton`, `icons/GithubLogo` | `ui/src/host/` (gap 10) |
| `framer-motion` on the add-repos dialog | No animation (the host does not provide the library) |
| `react-router-dom` `useSearchParams` / `useNavigate` | `?run=` read off `window.location`; the host's chat launcher |
| `api.pullRequestSource`, `api.pullRequestPendingReview` / `submitPullRequestReview` | `sourceApi` in `ui/src/api.ts`, the same paths and bodies over the scoped client (gaps 2 and 3, closed) |
| `PullRequestPanel` from `app-sdk` | The App SDK's `PullRequestPanel`, read through `ui/src/hostSdk.ts` (level 2); without it the review alone |
| `api.createAppChatSlot` (before kirodotdev/KiroCrew#37492, `api.createChatSlot`) | `useChatLauncher().createChat` (level 10), then `openChat({slotKey})`; without it only Continue (gap 1, closed) |
| `i18n/t.i18nT` with keys in the dashboard's catalogs | `ui/src/i18n.ts` over the app's own catalogs |

## Tests

| Built-in test | Here | Change |
|---|---|---|
| The app's own `tests/test_*.py` (41 files) | `tests/`, same names | Imports name the app as the package `code_review_sage` (registered by `tests/conftest.py` over the repository root) instead of `kiro_crew.apps.builtins.code_review_sage` or a bare `sage_lib`; private copies of the routes load inside that package (`tests/backend_routes_helpers.py`); route registration goes through `tests/harness.py` (`mount`), which serves `register_routes(ctx)` and the lifecycle hooks the way the gateway does. The conftest pins the data home, the kiro home and the workspace, and binds the host's own `AppContext`, so the owner gate is the real one. `test_a_disabled_app_answers_nothing` became `test_a_shut_down_app_starts_no_follow_up`; `TestNoBareLibNamespacePollution` now also pins that no bare `sage_lib` is registered. |
| `test/test_routes_parts_sage_composition_contract.py` | `tests/test_routes_parts_composition_contract.py` | Resolves relative imports before checking them; the corpus is this repository's suite; dropped the Kiro Crew leaf-scope gate case. |
| `test/test_sage_backend_routes_coverage.py` | `tests/test_backend_routes_coverage.py` | The audit is patched on the facade's `sel`; registration is tested through the hooks. |
| `test/test_review_driver_loopback.py`, the sage cases of `test/test_instance_credential_pairing.py` | Removed, with the loopback call and the internal secret they tested | `tests/test_gateway_api.py` pins the app-token archive, the own-report prune and the push. |
| The built-in's `tests/test_github_cli_catalog.py` | `tests/test_github_cli_catalog.py` | Every argv this app's code builds, the poster's two writes included, is a declared command, already canonical, and every declared command is built. |
| The sage cases of `test/test_chat_folder_created_at.py`, `test_windows_replace_retry_sweep.py`, `test_security_source_scan_invariants.py`, `test_transport_permission_floor.py`, `test_surface_deny_notice_sites.py` | `tests/test_ported_core_cases.py` | The same assertions over this repository's files. |
| (none) | `tests/test_host_seams.py`, `tests/test_no_host_imports.py`, `tests/test_manifest_contract.py` | Every fail-closed path above and the capability report; only the backend SDK is named; manifest parity, the reviewer agent, the skills' digests, the bundle's imports, the hooks loading through the gateway's module loader, no hardcoded model id, an adoptable tree. |
| (none) | `tests/test_review_pool.py`, `tests/test_workspace.py`, `tests/test_followup.py` | What a review asks of the pool (the agent, the work dir, the allowlist, unattended, the model and effort, the bound, the feed), the engine refusals and their wording, the work dir's files, and the gateway's resume record kept beside the run. `tests/host_seam_fakes.py` stands the seams in. |
| `website/src/test/CodeReviewSage*`, `codeReviewSage*`, `Sage*`, `api.coverage.test.ts` | `ui/tests/`, same names | Run by vitest on jsdom with stand-ins for the host SDK (`ui/tests/stubs/`, plus a router and catalog stand-in). The selects are native in the stand-in, and the SDK's `PullRequestPanel` is a stand-in that renders what it finds under the shared query key. `CodeReviewSagePublish`, `CodeReviewSagePrSource` and the pull-request cases of `CodeReviewSageShell` are the built-in's, over `sourceApi`; `CodeReviewSageReviewChat` creates through the launcher's `createChat` stand-in, and pins the older-host Continue-only panel (gap 1). |
| (none) | `ui/tests/externalSeams.test.tsx` | Catalog coverage and fallback, the scoped transport and its error mapping, the menu and focus-trap stand-ins, the older-host fallbacks. |

## What Kiro Crew keeps doing

A user's built-in record moves onto this repository at the commit Kiro Crew pins,
on the restart after the tree is fetched and verified. Release 0.9.7 is the one
Kiro Crew pins when it deletes its built-in copy, with `minAppSdkLevel` 44 (the
unattended pooled turn): a host below it cannot adopt this pin and keeps the
release it has. The built-in's manifest already declares every permission this
copy declares (kirodotdev/KiroCrew#46944), so the adoption is no widening.

## Release handoff: one commit for both pins

The adoption pin and the catalog row must name the same commit, and that commit
must be the ported tree.

1. Call the full 40-hex SHA of this repository's `main` `C`
   (`git rev-parse HEAD`).
2. In the Kiro Crew release PR that adds adoption, run
   `python3 scripts/adoption_pin.py compute <this URL> C` and add the row it
   prints (commit, `treeSha256`, `archiveSha256`, `legacyNav`) to
   `src/kiro_crew/apps/adoption-pins.json`; then
   `python3 scripts/adoption_pin.py verify`. Until that row exists the release
   adopts nothing, and the catalog row must not switch.
3. The KiroCrewApps row for `code-review-sage` switches to `"type": "git"`, this
   URL, `"ref": "C"`. Never a branch name or a placeholder.
4. Check that both files name the same `C`, and that GitHub serves it: in a
   fresh clone, `git fetch origin C` succeeds and `git cat-file -t C` prints
   `commit`.
5. The catalog PR stays a draft, labelled hold-for-release, until the Kiro Crew
   release that ships adoption and the App Kit level-1 seams is published.
