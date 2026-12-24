import { pool } from "./db";
import type { SessionUser } from "./middleware/auth";

export type Role = "owner" | "admin" | "member";

/** The user's role in the channel, or null for somebody who has not joined. */
export async function roleIn(channelId: string, userId: string): Promise<Role | null> {
  const { rows } = await pool.query(
    "SELECT role FROM channel_members WHERE channel_id = $1 AND user_id = $2",
    [channelId, userId],
  );
  return rows[0]?.role ?? null;
}

/** Members can read. So can everybody in the workspace when the channel is public. */
export async function canRead(user: SessionUser, channelId: string): Promise<boolean> {
  const { rowCount } = await pool.query(
    `SELECT 1
       FROM channels c
       LEFT JOIN channel_members cm ON cm.channel_id = c.id AND cm.user_id = $2
      WHERE c.id = $1
        AND c.workspace_id = $3
        AND (c.visibility = 'public' OR cm.user_id IS NOT NULL)`,
    [channelId, user.id, user.workspaceId],
  );
  return rowCount === 1;
}
