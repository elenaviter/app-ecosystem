export type Place = { alias: string; state: 'running' | 'starting' | 'signing_in' | 'waiting_approval'; until?: string };

// W2579: the number says what it counts, and beside it which agents hold its places now and how many are free.
export function placeName(place: Place): string {
  const waits = place.state === 'signing_in' ? 'sign-in open' : place.state === 'waiting_approval' ? 'waits for your approval' : '';
  if (waits) {
    const until = (place.until || '').slice(11, 16);
    return `${place.alias} (${waits}${until ? ` until ${until}Z` : ''})`;
  }
  return place.state === 'starting' ? `${place.alias} (starting)` : place.alias;
}

export function placesInUse(places: Place[] | null, capacity: number | null): string {
  if (places === null) return '';
  const used = places.length;
  const names = used ? ` (${places.map(placeName).join(', ')})` : '';
  const free = Number.isInteger(capacity) && (capacity ?? 0) >= 1 ? `, ${Math.max(0, (capacity as number) - used)} free` : '';
  return `${used} in use now${names}${free}.`;
}
