import { describe, it, expect, vi } from 'vitest';
import { fetchUser } from './api/user';

// MRC001: ghostExport does not exist in ./api/user
vi.mock('./api/user', () => ({
  fetchUser: vi.fn(),
  ghostExport: vi.fn(),
}));

describe('UserService', () => {
  it('handles user response with drifted mock', async () => {
    // MRC002: hallucinated `userId`, missing `id` and `email`, invalid literal role `superadmin`
    vi.mocked(fetchUser).mockResolvedValue({
      userId: 'u-1',
      role: 'superadmin',
    });

    const res = await fetchUser('u-1');
    // MRC003: fetchUser only takes 1 parameter, test asserts 2
    expect(fetchUser).toHaveBeenCalledWith('u-1', 'extra-param');
    expect(res).toEqual({ userId: 'u-1', role: 'superadmin' });
  });

  it('fake tautology test', () => {
    // MRC006: tautological assertion
    expect(true).toBe(true);
  });
});
