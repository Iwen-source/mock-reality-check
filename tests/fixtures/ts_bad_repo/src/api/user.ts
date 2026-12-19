export interface UserDto {
  id: string;
  email: string;
  role: 'admin' | 'member';
  age?: number;
}

export async function fetchUser(userId: string): Promise<UserDto> {
  return { id: userId, email: 'real@example.com', role: 'member' };
}
