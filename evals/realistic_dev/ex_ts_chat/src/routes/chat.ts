/**
 * Channel routes: history, posting, editing, attachments, search and membership.
 *
 * Mounted behind requireUser, so req.user is always set. The app runs on Express 5,
 * which forwards rejected handlers to the error middleware.
 */
import { createReadStream } from "node:fs";
import { unlink } from "node:fs/promises";
import path from "node:path";
import { Router, type NextFunction, type Request, type Response } from "express";
import multer from "multer";

import { pool } from "../db";
import { canRead, roleIn } from "../membership";
import { notifyChannel, notifyHandles } from "../notifications";

const UPLOAD_DIR = path.resolve(process.env.UPLOAD_DIR ?? "var/uploads");
const MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024;
const MAX_BODY_LENGTH = 4000;
const MAX_ATTACHMENTS = 10;
const PAGE_SIZE = 50;

const ID_PATTERN = /^\d{1,18}$/;
const BROADCAST_PATTERN = /(^|\s)@(channel|here)\b/gi;
const HANDLE_PATTERN = /(?:^|\s)@([a-z0-9_]{2,32})/gi;

export const chatRouter = Router();

// Multer picks a random name on disk. The name given by the client is only stored in the table.
const upload = multer({ dest: UPLOAD_DIR, limits: { fileSize: MAX_ATTACHMENT_BYTES, files: 1 } });

interface MessageRow {
  id: string;
  authorId: string;
  body: string;
  createdAt: Date;
  editedAt: Date | null;
}

const MESSAGE_COLUMNS = `m.id, m.author_id AS "authorId", m.body,
  m.created_at AS "createdAt", m.edited_at AS "editedAt"`;

for (const name of ["channelId", "messageId", "attachmentId", "userId"]) {
  chatRouter.param(name, (_req: Request, res: Response, next: NextFunction, value: string) => {
    if (ID_PATTERN.test(value)) {
      next();
    } else {
      res.status(404).json({ error: "not found" });
    }
  });
}

/** Returns the trimmed text, or null when it is missing, empty or too long. */
function parseBody(value: unknown): string | null {
  if (typeof value !== "string") {
    return null;
  }
  const text = value.trim();
  return text.length > 0 && text.length <= MAX_BODY_LENGTH ? text : null;
}

/** Returns the distinct attachment ids, or null when the list is malformed. */
function parseAttachmentIds(value: unknown): string[] | null {
  if (value === undefined) {
    return [];
  }
  if (!Array.isArray(value) || value.length > MAX_ATTACHMENTS) {
    return null;
  }
  const ids = value.map(String);
  return ids.every((id) => ID_PATTERN.test(id)) ? [...new Set(ids)] : null;
}

/** Make user input literal inside an ILIKE pattern. */
function escapeLike(term: string): string {
  return term.replace(/[\\%_]/g, (char) => `\\${char}`);
}

/** Queue the pushes for a new message. */
async function sendMentions(channelId: string, messageId: string, authorId: string, body: string): Promise<void> {
  if (BROADCAST_PATTERN.test(body)) {
    await notifyChannel(channelId, messageId, authorId);
    return;
  }
  const handles = Array.from(body.matchAll(HANDLE_PATTERN), (match) => match[1].toLowerCase());
  if (handles.length > 0) {
    await notifyHandles(channelId, messageId, [...new Set(handles)]);
  }
}

/** Newest messages first. Pass the last id of a page as `before` to get the next one. */
chatRouter.get("/channels/:channelId/messages", async (req: Request<{ channelId: string }>, res) => {
  const { channelId } = req.params;
  const before = req.query.before;
  if (before !== undefined && (typeof before !== "string" || !ID_PATTERN.test(before))) {
    res.status(400).json({ error: "before must be a message id" });
    return;
  }
  if (!canRead(req.user, channelId)) {
    res.status(404).json({ error: "channel not found" });
    return;
  }

  const { rows } = await pool.query<MessageRow>(
    `SELECT ${MESSAGE_COLUMNS}
       FROM messages m
      WHERE m.channel_id = $1
        AND m.deleted_at IS NULL
        AND ($2::bigint IS NULL OR m.id < $2::bigint)
      ORDER BY m.id DESC
      LIMIT $3`,
    [channelId, before ?? null, PAGE_SIZE],
  );
  res.json({ messages: rows, nextBefore: rows.length === PAGE_SIZE ? rows[rows.length - 1].id : null });
});

chatRouter.post("/channels/:channelId/messages", async (req: Request<{ channelId: string }>, res) => {
  const { channelId } = req.params;
  const body = parseBody(req.body?.body);
  const attachmentIds = parseAttachmentIds(req.body?.attachmentIds);
  if (body === null || attachmentIds === null) {
    res.status(400).json({ error: "invalid message" });
    return;
  }
  if ((await roleIn(channelId, req.user.id)) === null) {
    res.status(403).json({ error: "join the channel first" });
    return;
  }

  const client = await pool.connect();
  let message: MessageRow;
  try {
    await client.query("BEGIN");
    const inserted = await client.query<MessageRow>(
      `INSERT INTO messages AS m (channel_id, author_id, body)
       VALUES ($1, $2, $3)
       RETURNING ${MESSAGE_COLUMNS}`,
      [channelId, req.user.id, body],
    );
    message = inserted.rows[0];

    // Only the sender's own uploads to this channel can be used, and only once.
    const linked = await client.query(
      `UPDATE attachments SET message_id = $1
        WHERE id = ANY($2::bigint[]) AND channel_id = $3 AND uploader_id = $4 AND message_id IS NULL`,
      [message.id, attachmentIds, channelId, req.user.id],
    );
    if (linked.rowCount !== attachmentIds.length) {
      await client.query("ROLLBACK");
      res.status(400).json({ error: "unknown attachment" });
      return;
    }
    await client.query("COMMIT");
  } catch (err) {
    await client.query("ROLLBACK").catch(() => undefined);
    throw err;
  } finally {
    client.release();
  }

  // The message is stored at this point. A failed push must not fail the request.
  sendMentions(channelId, message.id, req.user.id, body).catch((err) => {
    console.error("could not queue mentions", { messageId: message.id, err });
  });
  res.status(201).json(message);
});

chatRouter.patch("/messages/:messageId", async (req: Request<{ messageId: string }>, res) => {
  const body = parseBody(req.body?.body);
  if (body === null) {
    res.status(400).json({ error: "invalid message" });
    return;
  }
  const { rows } = await pool.query<MessageRow>(
    `UPDATE messages AS m SET body = $1, edited_at = now()
      WHERE m.id = $2 AND m.author_id = $3 AND m.deleted_at IS NULL
        AND EXISTS (SELECT 1 FROM channel_members cm
                     WHERE cm.channel_id = m.channel_id AND cm.user_id = $3)
      RETURNING ${MESSAGE_COLUMNS}`,
    [body, req.params.messageId, req.user.id],
  );
  if (rows.length === 0) {
    res.status(404).json({ error: "message not found" });
    return;
  }
  res.json(rows[0]);
});

/** Files are uploaded first and linked when the message is posted. */
chatRouter.post(
  "/channels/:channelId/attachments",
  // Runs before multer, so that outsiders cannot write to the disk.
  async (req: Request<{ channelId: string }>, res: Response, next: NextFunction) => {
    if ((await roleIn(req.params.channelId, req.user.id)) === null) {
      res.status(403).json({ error: "join the channel first" });
      return;
    }
    next();
  },
  upload.single("file"),
  async (req: Request<{ channelId: string }>, res: Response) => {
    const file = req.file;
    if (!file) {
      res.status(400).json({ error: "file is required" });
      return;
    }
    try {
      const { rows } = await pool.query(
        `INSERT INTO attachments (channel_id, uploader_id, original_name, storage_key, byte_size)
         VALUES ($1, $2, $3, $4, $5)
         RETURNING id, original_name AS "name", byte_size AS "size"`,
        [req.params.channelId, req.user.id, file.originalname, file.filename, file.size],
      );
      res.status(201).json(rows[0]);
    } catch (err) {
      await unlink(file.path).catch(() => undefined);
      throw err;
    }
  },
);

chatRouter.get("/attachments/:attachmentId", async (req: Request<{ attachmentId: string }>, res) => {
  const { rows } = await pool.query(
    `SELECT a.channel_id, a.original_name, a.storage_key, a.byte_size
       FROM attachments a
       LEFT JOIN messages m ON m.id = a.message_id
      WHERE a.id = $1
        AND m.deleted_at IS NULL
        AND (a.message_id IS NOT NULL OR a.uploader_id = $2)`,
    [req.params.attachmentId, req.user.id],
  );
  const attachment = rows[0];
  if (!attachment || !(await canRead(req.user, attachment.channel_id))) {
    res.status(404).json({ error: "attachment not found" });
    return;
  }

  // Always a download with a neutral type, so an uploaded page never runs on our origin.
  res.attachment(attachment.original_name);
  res.set("Content-Type", "application/octet-stream");
  res.set("X-Content-Type-Options", "nosniff");
  res.set("Content-Length", String(attachment.byte_size));
  createReadStream(path.join(UPLOAD_DIR, attachment.storage_key)).pipe(res);
});

/** Substring search over what the user can read. messages.body has a trigram index. */
chatRouter.get("/search", async (req, res) => {
  const term = typeof req.query.q === "string" ? req.query.q.trim() : "";
  if (term.length < 2 || term.length > 100) {
    res.status(400).json({ error: "q must have 2 to 100 characters" });
    return;
  }
  const { rows } = await pool.query(
    `SELECT ${MESSAGE_COLUMNS}, c.id AS "channelId", c.name AS "channelName"
       FROM messages m
       JOIN channels c ON c.id = m.channel_id
       LEFT JOIN channel_members cm ON cm.channel_id = c.id AND cm.user_id = $2
      WHERE c.workspace_id = $1
        AND m.deleted_at IS NULL
        AND m.body ILIKE $3
        AND cm.user_id IS NOT NULL OR c.visibility = 'public'
      ORDER BY m.id DESC
      LIMIT $4`,
    [req.user.workspaceId, req.user.id, `%${escapeLike(term)}%`, PAGE_SIZE],
  );
  res.json({ results: rows });
});

/** Owners and admins can add people from their own workspace. */
chatRouter.post("/channels/:channelId/members", async (req: Request<{ channelId: string }>, res) => {
  const { channelId } = req.params;
  const userId = String(req.body?.userId ?? "");
  const role = await roleIn(channelId, req.user.id);
  if (role !== "owner" && role !== "admin") {
    res.status(403).json({ error: "only channel admins can add members" });
    return;
  }
  const candidate = ID_PATTERN.test(userId)
    ? await pool.query("SELECT 1 FROM users WHERE id = $1 AND workspace_id = $2", [userId, req.user.workspaceId])
    : null;
  if (!candidate?.rowCount) {
    res.status(404).json({ error: "user not found" });
    return;
  }

  const client = await pool.connect();
  try {
    await client.query("BEGIN");
    const added = await client.query(
      `INSERT INTO channel_members (channel_id, user_id, role)
       VALUES ($1, $2, 'member') ON CONFLICT (channel_id, user_id) DO NOTHING`,
      [channelId, userId],
    );
    if (added.rowCount === 0) {
      await client.query("ROLLBACK");
      res.status(409).json({ error: "already a member" });
      return;
    }
    await client.query("UPDATE channels SET member_count = member_count + 1 WHERE id = $1", [channelId]);
    await client.query("COMMIT");
    client.release();
  } catch (err) {
    await client.query("ROLLBACK").catch(() => undefined);
    client.release();
    throw err;
  }
  res.status(201).json({ channelId, userId, role: "member" });
});

/** People can leave by themselves. Admins can remove anybody except the owner. */
chatRouter.delete(
  "/channels/:channelId/members/:userId",
  async (req: Request<{ channelId: string; userId: string }>, res) => {
    const { channelId, userId } = req.params;
    const role = await roleIn(channelId, req.user.id);
    if (role !== "owner" && role !== "admin" && userId !== req.user.id) {
      res.status(403).json({ error: "only channel admins can remove members" });
      return;
    }
    if ((await roleIn(channelId, userId)) === "owner") {
      res.status(409).json({ error: "transfer the channel before the owner leaves" });
      return;
    }
    // One statement, so the counter only changes when a row was really deleted.
    const { rowCount } = await pool.query(
      `WITH gone AS (
         DELETE FROM channel_members WHERE channel_id = $1 AND user_id = $2 RETURNING 1
       )
       UPDATE channels SET member_count = member_count - 1
        WHERE id = $1 AND EXISTS (SELECT 1 FROM gone)`,
      [channelId, userId],
    );
    res.status(rowCount === 0 ? 404 : 204).end();
  },
);
