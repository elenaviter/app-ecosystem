// The page reads the once-or-always policies of the Cards it shows with a call of its own; these Cards have none.
export function noInvocationPolicies(data: Record<string, unknown> | undefined) {
  const accessIds = (data?.access_ids || []) as string[]
  return { ok: true, invocation_policies: Object.fromEntries(accessIds.map((id) => [id, []])) } as never
}
