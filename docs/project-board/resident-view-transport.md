# Resident viewer input adapter

`project_board.contract.resident_view.ResidentViewPush` is a server-side adapter
for a bounded viewer input. It delegates transport and current authority to the
SDK's `DataBusLiveSessionPublisher.publish_exact` and uses the distinct event
`project.resident.view.input.v1`. It has no worker-stream or principal-fanout
fallback. This module is not wired into the live Board path.

Server admission supplies an SDK exact Card route and the current project,
enrollment, generation and request identity. Constructing a route is not
authorization. The SDK validates the shared registration, lease, original
credential session and current Card authority, and the holding ingress repeats
those checks before local delivery. All ingress replicas need that SDK guard
before use. The adapter does not replace project/source policy or enrollment
admission.

The input must be a plain Python `dict` representing a JSON object no larger
than 16 KiB. Object keys must be strings at every depth; values may be plain
`dict`, `list`, string, integer, finite float, boolean or `None`. Non-string
keys, tuple/set/bytes values, custom containers, cycles and non-finite numbers
are refused before transport, without coercion or input text in errors.
It is privately copied before the transport awaits authority. Identifiers are bounded and generations
fit a positive signed 64-bit integer. Provider failures expose only
`work_resident_route_unavailable`; cancellation propagates. A return value of
one means queued, not delivered. The adapter writes no payload record and does
not log input or provider exception text.

This covers only server-to-resident Card input. Transient inbound processor
dispatch and exact platform/browser session targeting require separate SDK
support. Viewer answers and live subscriptions also need bounded framing,
current reader policy, enrollment-generation fencing and once-only terminal
admission before the new path can be enabled. Existing retained Data Bus
publish, results and dead-letter paths must not carry viewer payloads.
