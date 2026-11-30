import { describe, expect, it } from 'vitest';
import { FEATURES } from './features';

describe('unreleased features', () => {
  it('are all off unless a build turns them on', () => {
    expect(FEATURES).toEqual({ agentWorkroom: false, managedSplit: false, openPoolContributor: false });
  });
});
