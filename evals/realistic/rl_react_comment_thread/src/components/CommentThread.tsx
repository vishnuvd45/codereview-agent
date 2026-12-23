import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent, KeyboardEvent } from "react";

import { api, ApiError } from "../api";
import { useCurrentUser } from "../hooks/useCurrentUser";
import { Avatar } from "./Avatar";
import { Spinner } from "./Spinner";

export interface Comment {
  id: string;
  articleId: string;
  parentId: string | null;
  author: { id: string; name: string; avatarUrl: string | null; website: string | null };
  /** HTML made from the Markdown the author typed. HTML inside of the Markdown is kept as it is. */
  bodyHtml: string;
  createdAt: string;
  editedAt: string | null;
  likes: number;
  likedByMe: boolean;
}

interface CommentPage {
  comments: Comment[];
  nextCursor: string | null;
}

interface Props {
  articleId: string;
  /** Comments can be closed by the editors; existing ones stay visible. */
  closed?: boolean;
}

type Sort = "newest" | "oldest" | "popular";

const MAX_LENGTH = 4000;
const MAX_DEPTH = 4;

const SORTS: Record<Sort, (a: Comment, b: Comment) => number> = {
  newest: (a, b) => b.createdAt.localeCompare(a.createdAt),
  oldest: (a, b) => a.createdAt.localeCompare(b.createdAt),
  popular: (a, b) => b.likes - a.likes || b.createdAt.localeCompare(a.createdAt),
};

function childrenByParent(comments: Comment[], sort: Sort): Map<string | null, Comment[]> {
  const known = new Set(comments.map((comment) => comment.id));
  const result = new Map<string | null, Comment[]>();
  for (const comment of [...comments].sort(SORTS[sort])) {
    // replies to a deleted comment move to the top level
    const parent = comment.parentId !== null && known.has(comment.parentId) ? comment.parentId : null;
    const list = result.get(parent);
    if (list) {
      list.push(comment);
    } else {
      result.set(parent, [comment]);
    }
  }
  return result;
}

function messageOf(error: unknown): string {
  if (error instanceof ApiError && error.status === 429) {
    return "You are writing very fast. Please wait a moment.";
  }
  return "That did not work. Please try again.";
}

const relative = new Intl.RelativeTimeFormat("en", { numeric: "auto" });

function timeAgo(iso: string, now: number): string {
  const seconds = Math.round((new Date(iso).getTime() - now) / 1000);
  const minutes = Math.round(seconds / 60);
  const hours = Math.round(minutes / 60);
  if (Math.abs(seconds) < 60) return "just now";
  if (Math.abs(minutes) < 60) return relative.format(minutes, "minute");
  if (Math.abs(hours) < 24) return relative.format(hours, "hour");
  return relative.format(Math.round(hours / 24), "day");
}

function useNow(intervalMs: number): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), intervalMs);
    return () => window.clearInterval(timer);
  }, [intervalMs]);
  return now;
}

// ---------------------------------------------------------------- form

interface FormProps {
  label: string;
  onSubmit: (text: string) => Promise<void>;
  onCancel?: () => void;
}

function CommentForm({ label, onSubmit, onCancel }: FormProps) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const trimmed = text.trim();

  const submit = async () => {
    if (!trimmed || busy) return;
    setBusy(true);
    setError(null);
    try {
      await onSubmit(trimmed);
      setText("");
    } catch (err) {
      setError(messageOf(err));
    } finally {
      setBusy(false);
    }
  };

  const onFormSubmit = (event: FormEvent) => {
    event.preventDefault();
    void submit();
  };

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      void submit();
    }
  };

  return (
    <form className="comment-form" onSubmit={onFormSubmit}>
      <label>
        {label}
        <textarea value={text} maxLength={MAX_LENGTH} rows={4} onChange={(e) => setText(e.target.value)} onKeyDown={onKeyDown} />
      </label>
      <div className="comment-form-footer">
        <span aria-live="polite">{MAX_LENGTH - text.length} characters left</span>
        {onCancel && (
          <button type="button" onClick={onCancel}>
            Cancel
          </button>
        )}
        <button type="submit" disabled={!trimmed || busy}>
          {busy ? "Sending" : "Send"}
        </button>
      </div>
      {error && <p role="alert">{error}</p>}
    </form>
  );
}

// ---------------------------------------------------------------- one comment

interface ItemProps {
  comment: Comment;
  tree: Map<string | null, Comment[]>;
  depth: number;
  now: number;
  canReply: boolean;
  onReply: (parentId: string, text: string) => Promise<void>;
  onLike: (comment: Comment) => void;
}

function CommentItem({ comment, tree, depth, now, canReply, onReply, onLike }: ItemProps) {
  const [replying, setReplying] = useState(false);
  const replies = tree.get(comment.id) ?? [];
  const { author } = comment;

  return (
    <li id={`comment-${comment.id}`}>
      <div className="comment-head">
        <Avatar name={author.name} url={author.avatarUrl} />
        {author.website ? (
          <a href={author.website} rel="nofollow ugc noopener" target="_blank">
            {author.name}
          </a>
        ) : (
          <span>{author.name}</span>
        )}
        <time dateTime={comment.createdAt}>{timeAgo(comment.createdAt, now)}</time>
        {comment.editedAt && <span className="edited">edited</span>}
      </div>
      <div className="comment-body" dangerouslySetInnerHTML={{ __html: comment.bodyHtml }} />
      <div className="comment-actions">
        <button type="button" aria-pressed={comment.likedByMe} onClick={() => onLike(comment)}>
          Like ({comment.likes})
        </button>
        {canReply && depth < MAX_DEPTH && (
          <button type="button" onClick={() => setReplying((open) => !open)}>
            Reply
          </button>
        )}
      </div>
      {replying && (
        <CommentForm
          label={`Reply to ${author.name}`}
          onCancel={() => setReplying(false)}
          onSubmit={async (text) => {
            await onReply(comment.id, text);
            setReplying(false);
          }}
        />
      )}
      {replies.length > 0 && (
        <ul>
          {replies.map((reply) => (
            <CommentItem
              key={reply.id}
              comment={reply}
              tree={tree}
              depth={depth + 1}
              now={now}
              canReply={canReply}
              onReply={onReply}
              onLike={onLike}
            />
          ))}
        </ul>
      )}
    </li>
  );
}

// ---------------------------------------------------------------- thread

export function CommentThread({ articleId, closed = false }: Props) {
  const user = useCurrentUser();
  const now = useNow(60_000);
  const [comments, setComments] = useState<Comment[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [sort, setSort] = useState<Sort>("newest");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [atBottom, setAtBottom] = useState(false);
  const loadingMore = useRef(false);

  useEffect(() => {
    setLoading(true);
    setError(null);
    setComments([]);
    setCursor(null);
    api
      .get<CommentPage>(`/articles/${encodeURIComponent(articleId)}/comments`)
      .then((page) => {
        setComments(page.comments);
        setCursor(page.nextCursor);
      })
      .catch((err: unknown) => setError(messageOf(err)))
      .finally(() => setLoading(false));
  }, [articleId]);

  useEffect(() => {
    const onScroll = () => {
      const { scrollTop, scrollHeight, clientHeight } = document.documentElement;
      setAtBottom(scrollHeight - scrollTop - clientHeight < 400);
    };
    window.addEventListener("scroll", onScroll, { passive: true });
    onScroll();
  }, [comments.length]);

  const loadMore = useCallback(async () => {
    if (!cursor || loadingMore.current) return;
    loadingMore.current = true;
    try {
      const page = await api.get<CommentPage>(
        `/articles/${encodeURIComponent(articleId)}/comments?cursor=${encodeURIComponent(cursor)}`,
      );
      setComments((current) => {
        const known = new Set(current.map((comment) => comment.id));
        return [...current, ...page.comments.filter((comment) => comment.articleId === articleId && !known.has(comment.id))];
      });
      setCursor(page.nextCursor);
    } catch (err) {
      setError(messageOf(err));
    } finally {
      loadingMore.current = false;
    }
  }, [articleId, cursor]);

  useEffect(() => {
    if (atBottom) void loadMore();
  }, [atBottom, loadMore]);

  const add = async (parentId: string | null, text: string) => {
    const created = await api.post<Comment>(`/articles/${encodeURIComponent(articleId)}/comments`, { parentId, text });
    setComments((current) => [created, ...current]);
  };

  const toggleLike = async (comment: Comment) => {
    const change = (liked: boolean) =>
      setComments((current) =>
        current.map((c) =>
          c.id === comment.id && c.likedByMe !== liked ? { ...c, likedByMe: liked, likes: c.likes + (liked ? 1 : -1) } : c,
        ),
      );
    const liked = !comment.likedByMe;
    change(liked);
    try {
      await api.put(`/comments/${encodeURIComponent(comment.id)}/like`, { liked });
    } catch (err) {
      change(!liked);
      setError(messageOf(err));
    }
  };

  const tree = useMemo(() => childrenByParent(comments, sort), [comments, sort]);
  const roots = tree.get(null) ?? [];

  return (
    <section aria-label="Comments">
      <header>
        <h2>{comments.length === 1 ? "1 comment" : `${comments.length} comments`}</h2>
        <select aria-label="Order" value={sort} onChange={(e) => setSort(e.target.value as Sort)}>
          <option value="newest">Newest first</option>
          <option value="oldest">Oldest first</option>
          <option value="popular">Most liked</option>
        </select>
      </header>
      {closed ? (
        <p>The comments on this article are closed.</p>
      ) : user ? (
        <CommentForm label="Your comment" onSubmit={(text) => add(null, text)} />
      ) : (
        <p>Please log in to write a comment.</p>
      )}
      {error && <p role="alert">{error}</p>}
      <ul className="comments">
        {roots.map((comment) => (
          <CommentItem
            key={comment.id}
            comment={comment}
            tree={tree}
            depth={0}
            now={now}
            canReply={Boolean(user) && !closed}
            onReply={add}
            onLike={(c) => void toggleLike(c)}
          />
        ))}
      </ul>
      {loading && <Spinner />}
    </section>
  );
}
