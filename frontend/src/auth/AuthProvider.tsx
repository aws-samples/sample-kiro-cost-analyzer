/**
 * Authentication context for the IAM Identity Center federated session.
 *
 * The browser never holds a token. Sign-in is a server-side (BFF) OAuth
 * code exchange that ends with an opaque, `HttpOnly` session cookie, so the
 * SPA's whole notion of "who am I" is the answer to `GET /api/me`.
 *
 * `scope` is the authorization carrier: `"global"` for callers in the
 * administrator group of the identity store, `"self"` for everyone else.
 */

import { createContext, useCallback, useEffect, useState, type ReactNode } from 'react';
import { get, post } from '../api/client';

/** Authorization breadth the backend resolved for the current session. */
export type AuthScope = 'global' | 'self';

export interface AuthUser {
  /** IAM Identity Center user UUID — the only identity the app knows. */
  userId: string;
  displayName: string;
  scope: AuthScope;
  /** Identity store group ids the user belongs to. */
  groups: string[];
}

export interface AuthContextValue {
  isAuthenticated: boolean;
  user: AuthUser | null;
  loading: boolean;
  /** Start the federated sign-in, optionally returning to `returnTo`. */
  login: (returnTo?: string) => Promise<void>;
  /** End the session server-side, then leave through the IdP logout. */
  logout: () => Promise<void>;
}

export const AuthContext = createContext<AuthContextValue | null>(null);

/**
 * Token keys written by the superseded Cognito-native sign-in. Nothing
 * reads them any more; they are cleared once on boot so a browser that
 * used the old build does not keep credentials at rest.
 */
const LEGACY_TOKEN_KEYS = [
  'kiro_id_token',
  'kiro_access_token',
  'kiro_refresh_token',
  'kiro_token_expiry',
] as const;

function clearLegacyTokens(): void {
  try {
    for (const key of LEGACY_TOKEN_KEYS) {
      localStorage.removeItem(key);
    }
  } catch {
    // Storage may be unavailable (private mode, hardened test runners).
    // Nothing reads these keys, so failing to clear them is not fatal.
  }
}

/**
 * Read the current session.
 *
 * Deliberately a bare `fetch` rather than the shared API client: the client
 * redirects to the sign-in route on `401`, and `401` is the expected,
 * non-exceptional answer here for a signed-out visitor.
 */
async function fetchCurrentUser(): Promise<AuthUser | null> {
  const res = await fetch('/api/me', {
    method: 'GET',
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
  });
  if (res.status === 401) {
    return null;
  }
  if (!res.ok) {
    throw new Error(`GET /api/me failed with status ${res.status}`);
  }
  const body = (await res.json()) as Partial<AuthUser>;
  return {
    userId: body.userId ?? '',
    displayName: body.displayName ?? '',
    scope: body.scope === 'global' ? 'global' : 'self',
    groups: Array.isArray(body.groups) ? body.groups : [],
  };
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null);
  const [loading, setLoading] = useState(true);

  const login = useCallback(async (returnTo?: string): Promise<void> => {
    const params = returnTo ? { returnTo } : undefined;
    const { authorizeUrl } = await get<{ authorizeUrl: string }>('/api/auth/login', params);
    window.location.assign(authorizeUrl);
  }, []);

  const logout = useCallback(async (): Promise<void> => {
    const { logoutUrl } = await post<{ logoutUrl: string }>('/api/auth/logout');
    setUser(null);
    window.location.assign(logoutUrl);
  }, []);

  useEffect(() => {
    let cancelled = false;

    clearLegacyTokens();

    async function init() {
      try {
        const currentUser = await fetchCurrentUser();
        if (!cancelled) {
          setUser(currentUser);
        }
      } catch {
        // Treat an unreachable or failing /api/me as signed out; the login
        // route is always renderable.
        if (!cancelled) {
          setUser(null);
        }
      } finally {
        if (!cancelled) {
          setLoading(false);
        }
      }
    }

    init();
    return () => {
      cancelled = true;
    };
  }, []);

  return (
    <AuthContext.Provider
      value={{
        isAuthenticated: user !== null,
        user,
        loading,
        login,
        logout,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}
