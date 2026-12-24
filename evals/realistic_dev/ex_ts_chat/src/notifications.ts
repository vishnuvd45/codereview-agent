import { pool } from "./db";

/** Queue a push for every member of the channel except the author. */
export async function notifyChannel(channelId: string, messageId: string, authorId: string): Promise<void> {
  await pool.query(
    `INSERT INTO notification_jobs (user_id, message_id)
     SELECT user_id, $2 FROM channel_members WHERE channel_id = $1 AND user_id <> $3`,
    [channelId, messageId, authorId],
  );
}

/** Queue a push for the named members. Handles that are not in the channel are ignored. */
export async function notifyHandles(channelId: string, messageId: string, handles: string[]): Promise<void> {
  await pool.query(
    `INSERT INTO notification_jobs (user_id, message_id)
     SELECT cm.user_id, $2
       FROM channel_members cm JOIN users u ON u.id = cm.user_id
      WHERE cm.channel_id = $1 AND lower(u.handle) = ANY($3)`,
    [channelId, messageId, handles],
  );
}
