import type { Knex } from "knex";

import { db } from "./db";

export interface Invoice {
  id: number;
  tenant_id: number;
  customer_id: number;
  number: string;
  status: "draft" | "sent" | "paid" | "void";
  currency: string;
  total_cents: number;
  approved_by: number | null;
  notes: string;
  due_on: string;
}

/** Loads one invoice by its id. Callers check that it belongs to the right tenant. */
export async function findInvoice(id: number, trx: Knex = db): Promise<Invoice | undefined> {
  return trx<Invoice>("invoices").where({ id }).first();
}

/** Loads one invoice of a tenant. */
export async function findTenantInvoice(tenantId: number, id: number, trx: Knex = db): Promise<Invoice | undefined> {
  return trx<Invoice>("invoices").where({ id, tenant_id: tenantId }).first();
}

/** Writes the given columns. */
export async function updateInvoice(tenantId: number, id: number, changes: Partial<Invoice>, trx: Knex = db): Promise<number> {
  return trx<Invoice>("invoices").where({ id, tenant_id: tenantId }).update(changes);
}

export async function writeAudit(
  entry: { tenantId: number; userId: number; action: string; invoiceId: number },
  trx: Knex = db,
): Promise<void> {
  await trx("audit_log").insert({
    tenant_id: entry.tenantId,
    user_id: entry.userId,
    action: entry.action,
    invoice_id: entry.invoiceId,
    at: trx.fn.now(),
  });
}
