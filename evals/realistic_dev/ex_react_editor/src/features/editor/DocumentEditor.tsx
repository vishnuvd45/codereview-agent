import { memo, useCallback, useEffect, useMemo, useState } from "react";
import type { FormEvent, KeyboardEvent } from "react";

import {
  ConflictError,
  createComment,
  deleteComment,
  fetchComments,
  fetchDocument,
  saveDocument,
  setCommentResolved,
} from "../../api/documents";
import type { CommentDto } from "../../api/documents";

const AUTOSAVE_DELAY_MS = 1500;
const RETRY_DELAY_MS = 10_000;
const MAX_COMMENT_LENGTH = 2000;

interface DocumentEditorProps {
  /** The page renders this component with key={documentId}, so state never crosses documents. */
  documentId: string;
  currentUserId: string;
  /** The page blocks in-app navigation while this reports true. Pass a stable function. */
  onDirtyChange?: (dirty: boolean) => void;
}

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** Wrap every occurrence of the filter text in a <mark>. */
function highlight(body: string, filter: string): string {
  if (!filter) {
    return body;
  }
  return body.replace(new RegExp(escapeRegExp(filter), "gi"), "<mark>$&</mark>");
}

function countWords(text: string): number {
  const trimmed = text.trim();
  return trimmed === "" ? 0 : trimmed.split(/\s+/).length;
}

interface CommentItemProps {
  comment: CommentDto;
  filter: string;
  canDelete: boolean;
  onToggle: (commentId: string, resolved: boolean) => void;
  onDelete: (commentId: string) => void;
}

/** Long documents collect hundreds of comments, so rows only render when their props change. */
const CommentItem = memo(function CommentItem({
  comment,
  filter,
  canDelete,
  onToggle,
  onDelete,
}: CommentItemProps) {
  return (
    <li className={comment.resolved ? "comment comment--resolved" : "comment"}>
      <header>
        <strong>{comment.authorName}</strong>
        <time dateTime={comment.createdAt}>{new Date(comment.createdAt).toLocaleString()}</time>
      </header>
      <p dangerouslySetInnerHTML={{ __html: highlight(comment.body, filter) }} />
      <footer>
        <button type="button" onClick={() => onToggle(comment.id, !comment.resolved)}>
          {comment.resolved ? "Reopen" : "Resolve"}
        </button>
        {canDelete && (
          <button type="button" onClick={() => onDelete(comment.id)}>
            Delete
          </button>
        )}
      </footer>
    </li>
  );
});

export function DocumentEditor({ documentId, currentUserId, onDirtyChange }: DocumentEditorProps) {
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState(false);

  const [title, setTitle] = useState("");
  const [content, setContent] = useState("");
  const [version, setVersion] = useState(0);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveFailed, setSaveFailed] = useState(false);
  const [conflict, setConflict] = useState(false);
  const [savedAt, setSavedAt] = useState<Date | null>(null);

  const [comments, setComments] = useState<CommentDto[]>([]);
  const [filter, setFilter] = useState("");
  const [showResolved, setShowResolved] = useState(true);
  const [draft, setDraft] = useState("");
  const [posting, setPosting] = useState(false);
  const [commentError, setCommentError] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    Promise.all([
      fetchDocument(documentId, controller.signal),
      fetchComments(documentId, controller.signal),
    ])
      .then(([doc, loadedComments]) => {
        if (controller.signal.aborted) {
          return;
        }
        setTitle(doc.title);
        setContent(doc.content);
        setVersion(doc.version);
        setSavedAt(new Date(doc.updatedAt));
        setComments(loadedComments);
        setLoading(false);
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setLoadError(true);
          setLoading(false);
        }
      });
    return () => controller.abort();
  }, [documentId]);

  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);

  const save = useCallback(async () => {
    setSaving(true);
    try {
      const saved = await saveDocument(documentId, { title, content, version });
      setVersion(saved.version);
      setSavedAt(new Date(saved.updatedAt));
      setSaveFailed(false);
      setDirty(false);
    } catch (error) {
      if (error instanceof ConflictError) {
        setConflict(true);
      } else {
        setSaveFailed(true);
      }
    } finally {
      setSaving(false);
    }
  }, [documentId, title, content, version]);

  // Autosave after a pause in typing. Only one save runs at a time, because each one
  // needs the version that the previous one returned.
  useEffect(() => {
    if (!dirty || saving || conflict) {
      return;
    }
    const timer = window.setTimeout(() => void save(), saveFailed ? RETRY_DELAY_MS : AUTOSAVE_DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [dirty, saving, conflict, saveFailed, save]);

  // Do not wait for the timer when the tab is closed or sent to the background.
  useEffect(() => {
    const handleVisibilityChange = () => {
      if (document.visibilityState === "hidden" && dirty && !saving && !conflict) {
        void save();
      }
    };
    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => document.removeEventListener("visibilitychange", handleVisibilityChange);
  }, []);

  const handleKeyDown = (event: KeyboardEvent<HTMLElement>) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
      event.preventDefault();
      if (dirty && !saving && !conflict) {
        void save();
      }
    }
  };

  const handleToggle = useCallback(
    async (commentId: string, resolved: boolean) => {
      setCommentError(null);
      try {
        const updated = await setCommentResolved(documentId, commentId, resolved);
        setComments((current) => {
          const next = [...current];
          const target = next.find((comment) => comment.id === commentId);
          if (target) {
            target.resolved = updated.resolved;
          }
          return next;
        });
      } catch {
        setCommentError("The comment could not be updated.");
      }
    },
    [documentId],
  );

  const handleDelete = useCallback(
    async (commentId: string) => {
      if (!window.confirm("Delete this comment?")) {
        return;
      }
      setCommentError(null);
      try {
        await deleteComment(documentId, commentId);
        setComments((current) => current.filter((comment) => comment.id !== commentId));
      } catch {
        setCommentError("The comment could not be deleted.");
      }
    },
    [documentId],
  );

  const handleSubmitComment = async (event: FormEvent) => {
    event.preventDefault();
    const body = draft.trim();
    if (!body || posting) {
      return;
    }
    setPosting(true);
    setCommentError(null);
    try {
      const created = await createComment(documentId, body);
      setComments((current) => [...current, created]);
      setDraft("");
    } catch {
      setCommentError("The comment could not be posted.");
    } finally {
      setPosting(false);
    }
  };

  const activeFilter = filter.trim();
  const visibleComments = useMemo(() => {
    const needle = activeFilter.toLowerCase();
    return comments
      .filter((comment) => showResolved || !comment.resolved)
      .filter((comment) => comment.body.toLowerCase().includes(needle))
      .sort((a, b) => Date.parse(a.createdAt) - Date.parse(b.createdAt));
  }, [comments, activeFilter, showResolved]);
  const openCount = comments.filter((comment) => !comment.resolved).length;

  if (loading) {
    return <p role="status">Loading...</p>;
  }
  if (loadError) {
    return <p role="alert">This document could not be loaded. Reload the page to try again.</p>;
  }

  let saveStatus = savedAt ? `Saved ${savedAt.toLocaleTimeString()}` : "";
  if (conflict) {
    saveStatus = "Somebody else changed this document. Copy your text and reload the page.";
  } else if (saving) {
    saveStatus = "Saving...";
  } else if (saveFailed) {
    saveStatus = "Not saved. Trying again shortly.";
  } else if (dirty) {
    saveStatus = "Unsaved changes";
  }

  return (
    <div className="editor">
      <main onKeyDown={handleKeyDown}>
        <input
          aria-label="Title"
          value={title}
          onChange={(event) => {
            setTitle(event.target.value);
            setDirty(true);
          }}
        />
        <textarea
          aria-label="Content"
          value={content}
          onChange={(event) => {
            setContent(event.target.value);
            setDirty(true);
          }}
        />
        <p role="status">
          {saveStatus} - {countWords(content)} words
        </p>
      </main>

      <aside aria-label="Comments">
        <h2>Comments ({openCount} open)</h2>
        <input
          type="search"
          aria-label="Filter comments"
          value={filter}
          onChange={(event) => setFilter(event.target.value)}
        />
        <label>
          <input
            type="checkbox"
            checked={showResolved}
            onChange={(event) => setShowResolved(event.target.checked)}
          />
          Show resolved
        </label>
        {commentError && <p role="alert">{commentError}</p>}
        <ul>
          {visibleComments.map((comment) => (
            <CommentItem
              key={comment.id}
              comment={comment}
              filter={activeFilter}
              canDelete={comment.authorId === currentUserId}
              onToggle={handleToggle}
              onDelete={handleDelete}
            />
          ))}
        </ul>
        <form onSubmit={handleSubmitComment}>
          <textarea
            aria-label="New comment"
            maxLength={MAX_COMMENT_LENGTH}
            value={draft}
            disabled={posting}
            onChange={(event) => setDraft(event.target.value)}
          />
          <button type="submit" disabled={posting || draft.trim() === ""}>
            Comment
          </button>
        </form>
      </aside>
    </div>
  );
}
