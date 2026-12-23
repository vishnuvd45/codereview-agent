import type { NextFunction, Request, Response } from "express";

import { sessions } from "../store/sessions";

export interface Caller {
  userId: number;
  tenantId: number;
  role: "member" | "accountant" | "admin";
}

declare module "express-serve-static-core" {
  interface Request {
    caller: Caller;
  }
}

/** Sets req.caller from the session cookie. It says who is calling, not what the caller may see. */
export async function requireLogin(req: Request, res: Response, next: NextFunction): Promise<void> {
  try {
    const caller = await sessions.fromCookie(req.headers.cookie);
    if (!caller) {
      res.status(401).json({ error: "please log in" });
      return;
    }
    req.caller = caller;
    next();
  } catch (err) {
    next(err);
  }
}

export function requireAccountant(req: Request, res: Response, next: NextFunction): void {
  if (req.caller.role === "member") {
    res.status(403).json({ error: "only accountants can do this" });
    return;
  }
  next();
}
