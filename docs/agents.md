# Agents

Twelve agents, each a Python module exposing `build(runtime) -> OttoAgent`.
Prompts are string constants in the module, tools are async functions wrapped
with `function_tool` at build time, and the tree is declared as `AgentSpec`
data in `otto/plugins/builtin.py` — there is no YAML or prompt-file layer.

Related docs: [Architecture](architecture.md) · [Configuration](configuration.md) ·
[Development](development.md)

Every agent's model comes from `settings.openai.model_for(name)`: a per-agent
override wins, then `manager_model` for the three orchestrators, then
`default_model`.

## manager

The top-level orchestrator. Given a goal it must call `create_plan` first,
delegate each step to a specialist tool, and call `mark_task` after every step.
`mark_task` tells it how many retries a failed step has left; it is expected to
retry with *adjusted* instructions rather than the same ones.

| Tool | Does |
|---|---|
| `create_plan(goal, tasks_json)` | Persist a plan of `{description, assignee}` steps |
| `get_plan()` | The current plan with each task's state, attempts, result, error |
| `mark_task(task_id, state, result, error)` | Record an outcome; reports remaining retries |
| `call_outreach_manager`, `call_video_manager`, `call_idea_research`, `call_lead_finder` | Delegate |

Assignees are validated against the agent names it can actually reach, so a
hallucinated assignee is rejected at plan time rather than failing later.

> "find 10 leads at seed-stage fintechs and draft intro emails"

## outreach_manager

Coordinates the pipeline: find → enrich → draft → (gated) send. Also owns the
do-not-contact list, because "please remove me" arrives mid-conversation.

| Tool | Does |
|---|---|
| `outreach_status()` | Lead counts by status, message counts by status |
| `suppress_contact(target, reason, channel="*")` | Add to the do-not-contact list |
| `unsuppress_contact(target, channel="*")` | Remove an entry (only on explicit request) |
| `list_suppressions(limit)` | Read the list |
| `call_lead_finder`, `call_lead_enricher`, `call_email_outreach`, `call_linkedin_outreach`, `call_twitter_outreach` | Delegate |

> "check for replies from last week's leads and suppress anyone who asked to be removed"

## lead_finder

Discovers prospects via Composio web search. Instructed never to invent contact
details — unknown fields stay empty, and `save_lead` dedupes by email.

| Tool | Does |
|---|---|
| `search_web(query)` | Composio search (Tavily, falling back to generic web) |
| `save_lead(full_name, source, notes, …)` | Persist a prospect; returns its id |
| `list_leads(status, limit)` | Read saved leads |

> "find heads of growth at seed-stage fintechs in the UK"

## lead_enricher

Pushes a lead into a Clay table and waits for the enriched row to come back to
Otto's local callback listener. Requires a Clay table configured per
[Configuration](configuration.md#clay), including a tunnel if Clay's cloud
cannot reach your machine.

> "enrich the leads that are still marked new"

## email_outreach

Drafts and sends Gmail messages. `draft_message` refuses a suppressed lead;
`send_email` re-checks the recipient, then gates the send. The reviewer may edit
the subject or body in the modal, and the edited version is what is sent and
stored.

| Tool | Does |
|---|---|
| `fetch_recent_emails(query, max_results)` | Read Gmail (read-only tool) |
| `draft_message(lead_id, subject, body)` | Persist a draft |
| `send_email(message_id, to_email)` | **Gated.** Send via Composio Gmail |

> "draft a short intro email to lead <id> mentioning their Series A"

## linkedin_outreach / twitter_outreach

Same shape per channel: a read tool, `draft_message`, and a gated publish tool
(`publish_linkedin_post`, `post_tweet`). Tweets are length-checked at draft
time *and* after a reviewer edit — an edit that pushes past 280 characters
posts nothing and says so.

## idea_research

Web research through Composio Search; findings are persisted so later runs can
search them (`research_findings`).

> "what angles are B2B fintechs using in cold outreach this quarter?"

## video_manager

Decides which kind of video is wanted — AVATAR (HeyGen), FACELESS (voiceover
only), or MOTION_GRAPHICS (Remotion) — then delegates. `video_status` lists all
jobs.

> "make a 30-second faceless explainer about our pricing change and upload it as private"

## asset_generator

| Tool | Does |
|---|---|
| `generate_voiceover(script, title)` | **Gated.** ElevenLabs TTS → mp3 in the assets dir |
| `generate_avatar_video(script, title, avatar_id, voice_id)` | **Gated.** HeyGen avatar video |
| `list_heygen_avatars()` / `list_heygen_voices()` | Read-only lookups |
| `get_video_job(job_id)` | Job status and assets |

Both generators spend money, so both are gated, and each success appends to the
`spend` ledger (characters for ElevenLabs, videos for HeyGen).

## motion_graphics

Builds a Remotion project and renders it locally. Writes are confined to the
project's `src/` and `public/`; asset imports must come from Otto's assets dir.
Rendering is local, so it needs no approval — but it is slow, so the prompt
tells the agent to render once the code is complete.

| Tool | Does |
|---|---|
| `scaffold_remotion_project(slug)` | `npx create-video` + install the Remotion AI skills |
| `write_remotion_file(job_id, relpath, content)` | Write under `src/` or `public/` only |
| `read_remotion_file(job_id, relpath)` | Read a project file |
| `import_asset(job_id, source_path, public_name)` | Copy an asset into `public/` |
| `render_remotion_video(job_id, composition_id)` | Render to MP4 |

## youtube_uploader

Uploads a READY job with a rendered file on disk. The upload arguments are built
once and reviewed as-is; title, description, and privacy can be edited in the
modal. Defaults to `private` unless the user asked otherwise.

## Adding an agent

See [Development](development.md#adding-an-agent). In short: write a module with
`build(runtime)`, add an `AgentSpec` to a `PluginSet`, and declare `manages=`
edges if it orchestrates others.
