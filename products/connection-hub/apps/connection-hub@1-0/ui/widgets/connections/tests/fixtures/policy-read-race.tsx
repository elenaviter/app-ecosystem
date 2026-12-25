// The save-during-read race, run through the real reducer (Vite resolves the store's imports here; `node --test` cannot).
// A policy choice saved while that Card's policies are being read must survive the stale answer still in flight.
import reducer, {
  readInvocationPolicies, updateDelegatedAccess, setDelegatedInvocationPolicy, loadDelegatedAccess,
} from '../../src/features/delegatedAccess/delegatedAccessSlice'

type A = { type: string; payload: unknown; meta: { arg: unknown; requestId: string; requestStatus: string } }
const once = (access = 'c', id = 'p', revision = 1) => ({
  policy_id: id, revision, mode: 'once', state: 'available', remaining: null,
  authority: { access_id: access, resource: 'r', surface: 's', operation: 'o' },
})
const pend = (ids: string[], requestId: string): A =>
  ({ type: readInvocationPolicies.pending.type, payload: undefined, meta: { arg: ids, requestId, requestStatus: 'pending' } })
const ful = (ids: string[], requestId: string, payload: unknown): A =>
  ({ type: readInvocationPolicies.fulfilled.type, payload, meta: { arg: ids, requestId, requestStatus: 'fulfilled' } })
const init = reducer(undefined, { type: '@@init' } as never)
const seed = (over: Record<string, unknown>) => ({ ...init, items: [{ access_id: 'c' }], focusedCard: { access_id: 'c' }, ...over }) as never

// Row 2: focused Card, the second read starts at once.
let s: any = seed({})
s = reducer(s, pend(['c'], 'R1') as never)
s = reducer(s, { type: updateDelegatedAccess.fulfilled.type, payload: { access: { access_id: 'c', invocation_policies: [once()] } }, meta: { arg: { accessId: 'c' }, requestId: 'U1', requestStatus: 'fulfilled' } } as never)
const dueAfterSave = s.delegatedAccess ? s.delegatedAccess.policyReads.c : s.policyReads.c
s = reducer(s, pend(['c'], 'R2') as never)
s = reducer(s, ful(['c'], 'R1', { c: [] }) as never)       // stale answer, no saved policy
const survivedStale = s.focusedCard.invocation_policies?.[0]?.mode === 'once' && s.policyReads.c === 'reading'
s = reducer(s, ful(['c'], 'R2', { c: [once()] }) as never)  // server truth
const finalOnce = s.focusedCard.invocation_policies?.[0]?.mode === 'once' && s.policyReads.c === undefined && s.policyReadReq.c === undefined

// Row 3: a list Card that is not focused is marked by its own policy.
let t: any = seed({ items: [{ access_id: 'c' }, { access_id: 'd' }], focusedCard: { access_id: 'c' } })
t = reducer(t, pend(['d'], 'R1') as never)
t = reducer(t, { type: setDelegatedInvocationPolicy.fulfilled.type, payload: { policy: once('d', 'q') }, meta: { arg: {}, requestId: 'S1', requestStatus: 'fulfilled' } } as never)
const listCardDue = t.policyReads.d === 'due'
t = reducer(t, ful(['d'], 'R1', { d: [] }) as never)
const staleIgnored = t.policyReads.d === 'due'

// Row 3b: a read is in flight; a list reload keeps the Card's known rows and marks it due. The reload must also
// forget the awaited read, or the first read's stale answer (which predates those rows) overwrites them.
let v: any = seed({ items: [{ access_id: 'c', invocation_policies: [once()] }], focusedCard: { access_id: 'c', invocation_policies: [once()] } })
v = reducer(v, pend(['c'], 'R1') as never)
v = reducer(v, { type: loadDelegatedAccess.pending.type, payload: undefined, meta: { arg: undefined, requestId: 'L1', requestStatus: 'pending' } } as never)
v = reducer(v, { type: loadDelegatedAccess.fulfilled.type, payload: { platform_user_id: 'u', items: [{ access_id: 'c' }], resources: [] }, meta: { arg: undefined, requestId: 'L1', requestStatus: 'fulfilled' } } as never)
v = reducer(v, ful(['c'], 'R1', { c: [] }) as never)        // the first read's stale answer, from before the save
const reloadThenStaleRead = v.items[0].invocation_policies?.[0]?.mode === 'once' && v.policyReads.c === 'due'

;(window as unknown as Record<string, unknown>).__race = {
  dueAfterSave: dueAfterSave === 'due', survivedStale, finalOnce, listCardDue, staleIgnored, reloadThenStaleRead,
}
document.getElementById('root')!.textContent = 'done'
