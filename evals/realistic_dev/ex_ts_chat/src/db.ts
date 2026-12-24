import { Pool } from "pg";

// bigint columns arrive as strings, which is what the API returns as well.
export const pool = new Pool({
  connectionString: process.env.DATABASE_URL,
  max: 10,
  idleTimeoutMillis: 30_000,
});
