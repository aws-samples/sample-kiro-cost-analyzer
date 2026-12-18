/**
 * Same-origin API root. The SPA and the API share one CloudFront
 * distribution, so the API is always reachable at `/api` — there is no
 * build-time API URL any more. Call sites pass paths that already carry the
 * `/api` prefix (e.g. `/api/usage`), so the prefix is only prepended when a
 * caller passes a root-relative path without it.
 */
const BASE_URL = '/api';

/** Path of the sign-in route the SPA renders when there is no session. */
const SIGN_IN_PATH = '/login';

/** Name of the script-readable CSRF cookie issued by the auth backend. */
const CSRF_COOKIE = 'kca_csrf';

/**
 * Read the double-submit CSRF token from the script-readable cookie.
 *
 * The session cookie itself is `HttpOnly` and unreadable here by design;
 * `kca_csrf` is the companion the backend compares against the session
 * record on every state-changing request.
 */
function readCsrfToken(): string | null {
  const cookies = document.cookie ? document.cookie.split('; ') : [];
  for (const cookie of cookies) {
    const separator = cookie.indexOf('=');
    if (separator === -1) continue;
    if (cookie.slice(0, separator) === CSRF_COOKIE) {
      return decodeURIComponent(cookie.slice(separator + 1));
    }
  }
  return null;
}

/** HTTP methods that carry the CSRF header. */
const MUTATING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

/**
 * Drop the client-side remnants of a session the server has already
 * rejected and send the browser to the sign-in route.
 *
 * The session lives in an `HttpOnly` cookie the SPA cannot clear, so the
 * only state worth discarding here is the companion CSRF cookie. The
 * redirect is skipped when the sign-in route is already showing, which
 * would otherwise loop on the `401` that `GET /api/me` returns when signed
 * out.
 */
function handleUnauthorized() {
  document.cookie = `${CSRF_COOKIE}=; Max-Age=0; Path=/; SameSite=Lax`;
  if (window.location.pathname !== SIGN_IN_PATH) {
    window.location.assign(SIGN_IN_PATH);
  }
}

export class ApiError extends Error {
  status: number;
  body: string;

  constructor(status: number, body: string) {
    const message =
      status >= 500
        ? 'Erro interno do servidor. Tente novamente mais tarde.'
        : body || `Erro na requisição (${status})`;
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.body = body;
  }

  get isServerError(): boolean {
    return this.status >= 500;
  }

  get isClientError(): boolean {
    return this.status >= 400 && this.status < 500;
  }
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
  };

  if (MUTATING_METHODS.has(method)) {
    const csrfToken = readCsrfToken();
    if (csrfToken) {
      headers['X-CSRF-Token'] = csrfToken;
    }
  }

  const url = path.startsWith(`${BASE_URL}/`) ? path : `${BASE_URL}${path}`;

  const res = await fetch(url, {
    method,
    headers,
    // The session is an HttpOnly cookie; it only travels when the request
    // is credentialed.
    credentials: 'same-origin',
    body: body ? JSON.stringify(body) : undefined,
  });

  if (res.status === 401) {
    handleUnauthorized();
    throw new ApiError(401, 'Sessão expirada. Redirecionando para login...');
  }

  if (!res.ok) {
    // Only the API's own `message` field (a safe, English, machine-authored
    // string per the backend's response contract) is used as the error
    // body. The raw response text is never used as a fallback — an
    // unparseable body could be an HTML error page from an intermediary
    // (API Gateway/CloudFront) or, in a backend bug scenario, an echo of
    // request-supplied data, neither of which should be surfaced verbatim.
    const text = await res.text();
    let apiMessage = `Erro na requisição (${res.status})`;
    try {
      const parsed = JSON.parse(text);
      if (typeof parsed.message === 'string' && parsed.message) {
        apiMessage = parsed.message;
      }
    } catch {
      // Not JSON — keep the generic fallback above.
    }
    throw new ApiError(res.status, apiMessage);
  }

  const contentType = res.headers.get('content-type') || '';
  if (contentType.includes('application/json')) {
    return res.json() as Promise<T>;
  }
  return res.text() as Promise<T>;
}

export function get<T>(path: string, params?: Record<string, string>): Promise<T> {
  const query = params ? '?' + new URLSearchParams(params).toString() : '';
  return request<T>('GET', `${path}${query}`);
}

export function post<T>(path: string, body?: unknown): Promise<T> {
  return request<T>('POST', path, body);
}

export function put<T>(path: string, body?: unknown): Promise<T> {
  return request<T>('PUT', path, body);
}

export function patch<T>(path: string, body?: unknown): Promise<T> {
  return request<T>('PATCH', path, body);
}

export function del<T>(path: string): Promise<T> {
  return request<T>('DELETE', path);
}
