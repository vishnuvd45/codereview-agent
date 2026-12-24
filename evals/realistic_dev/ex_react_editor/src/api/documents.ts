export interface DocumentDto {
  id: string;
  title: string;
  content: string;
  version: number;
  updatedAt: string;
}

export interface CommentDto {
  id: string;
  authorId: string;
  authorName: string;
  /** Exactly what the author typed. */
  body: string;
  resolved: boolean;
  createdAt: string;
}

/** Somebody else saved the document after the version that was sent. */
export class ConflictError extends Error {}

// Browsers refuse keepalive requests with more than 64 KiB of body.
const KEEPALIVE_LIMIT = 60_000;

async function request<T>(method: string, url: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const payload = body === undefined ? undefined : JSON.stringify(body);
  const response = await fetch(url, {
    method,
    signal,
    credentials: "same-origin",
    headers: payload ? { "Content-Type": "application/json" } : undefined,
    body: payload,
    keepalive: payload !== undefined && new Blob([payload]).size < KEEPALIVE_LIMIT,
  });
  if (response.status === 409) {
    throw new ConflictError("version conflict");
  }
  if (!response.ok) {
    throw new Error(`${method} ${url} answered ${response.status}`);
  }
  return response.status === 204 ? (undefined as T) : ((await response.json()) as T);
}

const base = (documentId: string) => `/api/documents/${encodeURIComponent(documentId)}`;

export const fetchDocument = (id: string, signal?: AbortSignal) =>
  request<DocumentDto>("GET", base(id), undefined, signal);

export const saveDocument = (id: string, changes: Pick<DocumentDto, "title" | "content" | "version">) =>
  request<DocumentDto>("PUT", base(id), changes);

export const fetchComments = (id: string, signal?: AbortSignal) =>
  request<CommentDto[]>("GET", `${base(id)}/comments`, undefined, signal);

export const createComment = (id: string, body: string) =>
  request<CommentDto>("POST", `${base(id)}/comments`, { body });

export const setCommentResolved = (id: string, commentId: string, resolved: boolean) =>
  request<CommentDto>("PATCH", `${base(id)}/comments/${encodeURIComponent(commentId)}`, { resolved });

export const deleteComment = (id: string, commentId: string) =>
  request<void>("DELETE", `${base(id)}/comments/${encodeURIComponent(commentId)}`);
