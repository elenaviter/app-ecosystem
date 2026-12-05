/** The coding runtime as a word on a card's face: "Claude Code", "Codex". */
export function vendorLabel(value: string): string {
  if (value === 'claude-code') return 'Claude Code';
  if (value === 'codex') return 'Codex';
  return value || 'Coding runtime';
}
