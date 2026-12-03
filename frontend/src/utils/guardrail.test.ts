import { describe, it, expect } from 'vitest';
import { BLOCKED_CATEGORY, blockedRules, isBlocked, ruleLabel } from './guardrail';

describe('guardrail helpers', () => {
  it('lists the stored rules of a blocked prompt', () => {
    expect(blockedRules(BLOCKED_CATEGORY, ['CONTENT:PROMPT_ATTACK:HIGH'])).toEqual(['CONTENT:PROMPT_ATTACK:HIGH']);
  });
  it('treats old blocked records (no field, empty list) as unknown', () => {
    expect(blockedRules(BLOCKED_CATEGORY, undefined)).toEqual(['unknown']);
    expect(blockedRules(BLOCKED_CATEGORY, [])).toEqual(['unknown']);
  });
  it('returns no rules for work categories', () => {
    expect(blockedRules('Debugging', ['x'])).toEqual([]);
    expect(isBlocked('Debugging')).toBe(false);
  });
  it('translates only the unknown marker', () => {
    expect(ruleLabel('unknown', 'Desconhecida')).toBe('Desconhecida');
    expect(ruleLabel('TOPIC:InstructionOverride', 'Desconhecida')).toBe('TOPIC:InstructionOverride');
  });
});
