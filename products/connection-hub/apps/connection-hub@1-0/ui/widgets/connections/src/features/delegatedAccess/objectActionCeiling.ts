// The one rule Connection Hub applies to named-service `object.action` when it
// reads a Control's operations for a namespace (`selection_matches` in
// connection_hub/delegated_credentials/object_action_ceiling.py):
//
// - `*`, or the exact operation, allows it;
// - a parent such as `object.action` allows its child actions
//   (`object.action.post_message`)...
// - ...unless the list also names actions (`object.action.<name>`): then the
//   bare parent allows only the action call itself, and each child only when
//   it is listed. An administrator's override is such an explicit list.

const OBJECT_ACTION = 'object.action';

/** Whether a Control's operations for one namespace allow `operation`, by the Hub's rule. */
export function controlAllowsNamedOperation(allowed: readonly string[], operation: string): boolean {
  const listsActions = allowed.some((value) => String(value).startsWith(`${OBJECT_ACTION}.`));
  return allowed.some((wanted) => {
    if (wanted === '*' || wanted === operation) return true;
    if (listsActions && wanted === OBJECT_ACTION) return false;
    return operation.startsWith(`${wanted}.`);
  });
}
