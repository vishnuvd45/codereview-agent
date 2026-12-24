import type { NextFunction, Request, Response } from "express";
import { pool } from "../db";

export interface SessionUser {
  id: string;
  workspaceId: string;
  handle: string;
}

declare global {
  namespace Express {
    interface Request {
      user: SessionUser;
    }
  }
}

/** Resolves the bearer token to a user, or answers 401. */
export async function requireUser(req: Request, res: Response, next: NextFunction): Promise<void> {
  const token = req.get("authorization")?.replace(/^Bearer /, "");
  if (token) {
    const { rows } = await pool.query(
      `SELECT u.id, u.workspace_id AS "workspaceId", u.handle
         FROM sessions s JOIN users u ON u.id = s.user_id
        WHERE s.token_hash = encode(sha256($1::bytea), 'hex') AND s.expires_at > now()`,
      [Buffer.from(token)],
    );
    if (rows[0]) {
      req.user = rows[0];
      next();
      return;
    }
  }
  res.status(401).json({ error: "not signed in" });
}
