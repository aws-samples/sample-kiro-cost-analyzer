/** Stored category value for prompts blocked by the Bedrock guardrail (a state, not a work category). */
export const BLOCKED_CATEGORY = 'Blocked by Guardrail';

/** Rule label the API sends when a blocked prompt has no stored rule (old records). */
export const UNKNOWN_RULE = 'unknown';

export const isBlocked = (category: string | undefined): boolean => category === BLOCKED_CATEGORY;

/** Rule names for display. Old records (no field) that are blocked read as ["unknown"]. */
export function blockedRules(category: string, rules: string[] | undefined): string[] {
  if (!isBlocked(category)) return [];
  return rules && rules.length > 0 ? rules : [UNKNOWN_RULE];
}

/** Translate the unknown marker; any other rule name is shown as stored. */
export function ruleLabel(rule: string, unknownLabel: string): string {
  return rule === UNKNOWN_RULE ? unknownLabel : rule;
}
