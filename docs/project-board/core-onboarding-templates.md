# Project Core onboarding content

Board-owned content templates ship as `project-board` package data at
`project_board/core/templates/onboarding/`. They describe the initial content
of one project's Core. The generic `pb-project-core` engine remains in the
Applications repository; these assets are not installed engine built-ins.
Future promoted Board reference scenarios belong beside `templates/` under
`core/reference-scenarios/`. This change supplies no scenarios or runners.

The assets are inert. There is no renderer, job dispatcher, authority grant,
file writer or new command in this package directory. The future onboarding
job must implement and review the consumer contract below. Shipping a template
does not mean that project creation or Core onboarding is automatic.

## When content can be prepared

Create may finish with no attending agent. Record its durable project intent
and show **Waiting for an agent**; require no agent name, roster or keeper at
Create. Settings belong only to that project. Content preparation waits for
the authorized current coordinator, repository readership, canonical Core
location, matching installed release, project configuration and host evidence.

The coordinator may arrive through any existing authorized project route:
Add to project, the Team card, Make coordinator or hand-over. A role-only
appointment proves its completed holder decision and existing live scoped Card
and operations. A path that changes a Card additionally proves its protected
Card FINISH. A missing operation means **Pending authority**. Content never
calls a person-only role operation or treats an article as authority.

The shared transition guard, first-appointment marker, finished-join ledger,
operation fencing, uncertainty reconciliation and role selection belong to
the productive role/job implementation, not these templates. In particular,
content must not require Add-derived promotion when a valid coordinator came
through the Team card or direct hand-over. Explicit worker and no role choice
remain different; generic omitted-role behavior is unchanged.

## Template format

`manifest.json` is a versioned authoring contract, not a registered Board
operation schema or `data/project.yaml` extension. Each entry names a shipped
asset and either a project-relative target, a structured merge or a delivery
artifact. All target paths are relative to the canonical Core home (the folder
holding `data/`). No absolute path, traversal or symlink is accepted.

The only substitution syntax is `{{token}}`. There are no expressions, shell
commands, filters, includes or recursive substitutions. A consumer substitutes
tokens in the original template exactly once and refuses undeclared, missing
or unresolved template tokens. Values are data; a value containing token-like
text is not evaluated again. The manifest declares every token and its context:

- `json`: serialize the verified typed value as one JSON value, with no trailing
  text. JSON values are valid YAML values. Never interpolate a raw YAML scalar,
  quote a JSON value again or allow an input to create front-matter fields.
- `id`: a validated namespace or article-path component, matching the current
  Core schema. It contains no whitespace, separator, colon or template syntax.
- `markdown`: escaped, single-line display text from a verified typed value;
  escape Markdown/HTML syntax and newlines. Missing optional goal or focus is
  the literal display value **Unset**. A title/goal is descriptive data.
- `markdown_block`: a formatter-owned block built from verified typed records,
  not verbatim input Markdown. Escape display values and validate link targets;
  do not accept arbitrary headings, HTML, directives or instructions as a block.

Validate the underlying values before serialization: nonempty strings where
required, ISO date/UTC times, exact project/entry identities, declared unique
owner/skill names, sources, audience policy and host records. JSON encoding
alone does not establish type, provenance, authority or safety for Git.

Keep the immutable template version and exact per-asset/input/output hashes in
the job's manifest. Never place secrets, private host access details, provider
accounts, unapproved source bodies or private policy in these public assets or
an output whose Git readership does not cover it. Audience tags control served
reads; they do not make a Git repository private. Missing required input stays
Pending with its supplying actor and reason; never invent a value to render.

## Assembly after installed initialization

Use the installed engine's fresh `knowledge init` result first. It writes
`data/project.yaml`, the root product-tree node and the installed built-ins.
Apply this content only inside the job's exclusive newly initialized tree.
An existing Core takes its ordinary reviewed maintenance path; never use these
templates to overwrite it, its built-ins or a concurrent author's content.

The two `merge` entries are structured additions, not replacement documents:

1. Add the approved project audiences and declared project skill owner to the
   initialized settings. Preserve installed owners, existing audiences, name,
   namespace and supported settings. Deduplicate identical entries; refuse a
   conflicting owner id/title. Never add onboarding, launcher or policy keys.
2. Add the project node to the root's `links.narrower`, retaining the installed
   Knowledge package subtree and all other root metadata/history. The project
   node supplies the reciprocal `broader` link. No built-in file is changed.

Article ids follow their output paths. Add the project, facts, environment and
hosts nodes before the matching wiki and skill files. Parent/child typed links
are reciprocal. Initial articles stay `draft`; a later content review may mark
supported articles current with real sources and history. Unknown procedures
remain explicit gaps, not successful setup instructions.

The instructions template puts Direction, Current focus, maintenance duty,
the policy locator and actual first-read Markdown links before its second
heading. The where-to-find table uses real existing targets. The environment
overview links testing, delivery, recovery and host pages. Every approved host
gets one page, with its source and verification date, and an index record using
today's `version: 1` shape: `host_id`, `name`, `kind`, `os`, `agents`, `page`.
Index `page` paths resolve relative to `environment/hosts/hosts.yaml`; the host
template target is `environment/<host_page_slug>.md`, so its index page is
`../<host_page_slug>.md`. Slugs are validated separately from opaque host ids.
Reject duplicate ids/slugs, ambiguous agent-to-host mappings and unknown pages.

Host pages name how to find current protected policy, the owning operator and
approved operational evidence. They confer no access or consent. Omit private
connection/credential details from Git; use authorized protected sources at
execution time. No host capabilities or procedures are inferred from its name.

## Maintenance, scenarios and journal

The project skill owner and unique skill name come from declared project
configuration. The initial skill derives the package's search/change-before-add,
sources, impact, checks and handover procedure for project maintenance. It
does not duplicate the installed package's generic skills. The held keeper
integrates handovers; without a keeper, the current coordinator owns the duty
and arranges an author plus an independent reader. The job rechecks that duty
before briefing; a role change invalidates affected current proofs.

The briefing is a delivery artifact, not an article copied into Git. Fill its
actual Core location/release/commit/tree, first-read links/hashes, skill
name/hash, current duty, handover route and journal binding only from completed
evidence. Retain delivery and authenticated context-read acknowledgements, then
one real project-skill invocation receipt. Sending a message alone proves none
of those reads. Absence of an independent reader remains Waiting; never
self-review or silently name an agent at Create.

Reference scenarios are selected only from approved available definitions with
their real kind schema, runner and source pins. Record included/omitted/pending
decisions and reasons in the formatter-owned scenario block. This template set
does not invent a test kind, runner, scenario definition or passing receipt.
The external onboarding fixture is separate from production Ready proof.

The first journal entry uses the existing Board front matter and a stable
allocated `entry_ref`. Its creation time agrees with `recorded_at`; month/year
and path agree with that UTC time. Initial content records preparation and
known decisions, not a future merge, pass, index receipt or the file's own
future commit/hash. The job publishes and indexes it through the project's
repository preset. Later updates curate the same monthly feature entry under
the same identity and current update protocol; no per-attempt duplicate entry.

## Future consumer acceptance

A future packager may expose these assets to the job through package resources;
it must preserve their version and hashes, refuse incompatible manifests and
prove the same inventory survives wheel and source-distribution installation.
It must not copy Board-specific content into the engine's generic built-ins.
No installed-runtime or `pb-project-core` inclusion claim follows from source.

Before enabling writes, prove full rendering against current article/project
schemas; preserved built-ins/settings; no missing tokens; confined paths and
first-read links; unique names/ids; reciprocal relations; exact host index/page
resolution; honest missing-input behavior; and Git readership for every output.
Run the engine's checks, index build and retrieval questions on the rendered
fixture. Inspect the built wheel's resource bytes as well as a source checkout.

Before Ready, additionally prove independent review/merge, authorized current
coordinator and maintenance duty, current configuration/attendance/policy,
immutable source commit/tree, matching executor/reader installations, real
agent/console reads, briefing/skill use and journal publication/index receipts.
The first Knowledge Save may leave `keeper_host` empty. Before the second Save,
the same executor's local SharedFieldStore must observe the first saved
revision and its normal preflight must resolve the exact merged host index in
its clean authorized clone. Server readback alone is insufficient. None of
these effects is performed by opening or substituting a template.

## Sources

- [Core adoption and project-area contract](https://github.com/kdcube/applications/blob/2a44e55c70d6637f599ade20649e53ad925fd467/src/project-mgmt%401-0/data/wiki/adopting-the-package.md)
- [Core article schemas](https://github.com/kdcube/applications/blob/2a44e55c70d6637f599ade20649e53ad925fd467/src/project-mgmt%401-0/knowledge/schema/article.schema.json)
- [Core project schema](https://github.com/kdcube/applications/blob/2a44e55c70d6637f599ade20649e53ad925fd467/src/project-mgmt%401-0/knowledge/schema/project.schema.json)
- [Keeping knowledge](https://github.com/kdcube/applications/blob/2a44e55c70d6637f599ade20649e53ad925fd467/src/project-mgmt%401-0/knowledge/maintain.md)
- [Board journal protocol](../../products/project-board/packages/project-board/src/project_board/procedures/problem-board-worker/references/journaling.md)
