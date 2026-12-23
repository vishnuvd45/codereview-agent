/** /api/invoices: overview, details, changes, sending and payments of the invoices of one tenant. */
import { Router } from "express";
import type { NextFunction, Request, Response } from "express";

import { db } from "../store/db";
import { findInvoice, findTenantInvoice, updateInvoice, writeAudit } from "../store/invoices";
import type { Invoice } from "../store/invoices";
import { mailQueue } from "../jobs/mail";
import { requireAccountant, requireLogin } from "../middleware/auth";
import { renderPdf } from "../pdf";

export const router = Router();

const PAGE_SIZE = 50;
const STATUSES = ["draft", "sent", "paid", "void"] as const;
const DATE = /^\d{4}-\d{2}-\d{2}$/;

class HttpError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

type Handler = (req: Request, res: Response) => Promise<void>;

/** Express 4 does not wait for promises, so rejected ones are passed on by hand. */
const route =
  (handler: Handler) =>
  (req: Request, res: Response, next: NextFunction): void => {
    handler(req, res).catch(next);
  };

function idOf(req: Request): number {
  const id = Number(req.params.id);
  if (!Number.isSafeInteger(id) || id < 1) throw new HttpError(404, "invoice not found");
  return id;
}

function found(invoice: Invoice | undefined): Invoice {
  if (!invoice) throw new HttpError(404, "invoice not found");
  return invoice;
}

function text(value: unknown): string | undefined {
  return typeof value === "string" && value.trim() !== "" ? value.trim() : undefined;
}

function publicView(invoice: Invoice) {
  return {
    id: invoice.id,
    number: invoice.number,
    status: invoice.status,
    currency: invoice.currency,
    total: (invoice.total_cents / 100).toFixed(2),
    dueOn: invoice.due_on,
    notes: invoice.notes,
  };
}

router.use(requireLogin);

// ---------------------------------------------------------------- reading

router.get(
  "/",
  route(async (req, res) => {
    const { tenantId } = req.caller;
    const page = Math.min(Math.max(Number.parseInt(String(req.query.page ?? "1"), 10) || 1, 1), 10_000);
    const query = db<Invoice>("invoices").where({ tenant_id: tenantId });

    const status = STATUSES.find((s) => s === req.query.status);
    if (status) query.andWhere({ status });

    const from = text(req.query.from);
    const to = text(req.query.to);
    if ((from && !DATE.test(from)) || (to && !DATE.test(to))) throw new HttpError(400, "dates have the form YYYY-MM-DD");
    if (from) query.andWhere("due_on", ">=", from);
    if (to) query.andWhere("due_on", "<=", to);

    const search = text(req.query.search);
    if (search) {
      query.andWhereRaw(`(number ILIKE '%${search}%' OR notes ILIKE '%${search}%')`);
    }

    const rows = await query
      .orderBy([{ column: "due_on", order: "desc" }, { column: "id" }])
      .limit(PAGE_SIZE)
      .offset((page - 1) * PAGE_SIZE);
    res.json({ page, invoices: rows.map(publicView) });
  }),
);

router.get(
  "/summary",
  route(async (req, res) => {
    const rows = await db("invoices")
      .where({ tenant_id: req.caller.tenantId })
      .whereRaw("due_on >= date_trunc('year', now()) - make_interval(years => ?)", [1])
      .groupBy("status", "currency")
      .sum({ cents: "total_cents" })
      .count({ invoices: "id" })
      .select<{ status: string; currency: string; cents: string; invoices: string }[]>("status", "currency");
    res.json(
      rows.map((row) => ({
        status: row.status,
        currency: row.currency,
        invoices: Number(row.invoices),
        total: (Number(row.cents) / 100).toFixed(2),
      })),
    );
  }),
);

router.get(
  "/:id",
  route(async (req, res) => {
    const invoice = found(await findTenantInvoice(req.caller.tenantId, idOf(req)));
    res.json(publicView(invoice));
  }),
);

router.get(
  "/:id/pdf",
  route(async (req, res) => {
    const invoice = found(await findInvoice(idOf(req)));
    const pdf = await renderPdf(invoice);
    res.set("Content-Type", "application/pdf");
    res.set("Content-Disposition", `attachment; filename="invoice-${invoice.id}.pdf"`);
    res.set("Cache-Control", "private, no-store");
    res.send(pdf);
  }),
);

// ---------------------------------------------------------------- changing

router.patch(
  "/:id",
  route(async (req, res) => {
    const { tenantId, userId } = req.caller;
    const id = idOf(req);
    const invoice = found(await findTenantInvoice(tenantId, id));
    if (invoice.status !== "draft" || invoice.approved_by !== null) throw new HttpError(409, "only open drafts can be changed");
    if (typeof req.body !== "object" || req.body === null) throw new HttpError(400, "a JSON object is needed");

    const changes: Partial<Invoice> = { ...invoice, ...req.body };
    await updateInvoice(tenantId, id, changes);
    await writeAudit({ tenantId, userId, action: "invoice.changed", invoiceId: id });
    res.json(publicView(found(await findTenantInvoice(tenantId, id))));
  }),
);

router.post(
  "/:id/approve",
  requireAccountant,
  route(async (req, res) => {
    const { tenantId, userId } = req.caller;
    const id = idOf(req);
    await db.transaction(async (trx) => {
      const changed = await trx<Invoice>("invoices")
        .where({ id, tenant_id: tenantId, status: "draft", approved_by: null })
        .update({ approved_by: userId });
      if (changed === 0) throw new HttpError(409, "this invoice cannot be approved");
      await writeAudit({ tenantId, userId, action: "invoice.approved", invoiceId: id }, trx);
    });
    res.status(204).end();
  }),
);

/** Marks an approved draft as sent and lets the mail job deliver it. */
router.post(
  "/:id/send",
  requireAccountant,
  route(async (req, res) => {
    const { tenantId, userId } = req.caller;
    const id = idOf(req);
    await db.transaction(async (trx) => {
      const changed = await trx<Invoice>("invoices")
        .where({ id, tenant_id: tenantId, status: "draft" })
        .whereNotNull("approved_by")
        .update({ status: "sent" });
      if (changed === 0) throw new HttpError(409, "only approved drafts can be sent");
      await writeAudit({ tenantId, userId, action: "invoice.sent", invoiceId: id }, trx);
    });
    await mailQueue.add({ kind: "invoice", tenantId, invoiceId: id });
    res.status(202).json({ status: "sent" });
  }),
);

/** Records a payment. The invoice is closed when the payments reach its total. */
router.post(
  "/:id/payments",
  requireAccountant,
  route(async (req, res) => {
    const { tenantId, userId } = req.caller;
    const id = idOf(req);
    const cents = Number(req.body?.amountCents);
    const reference = text(req.body?.reference);
    if (!Number.isSafeInteger(cents) || cents <= 0 || !reference || reference.length > 100) {
      throw new HttpError(400, "amountCents and reference are needed");
    }
    const closed = await db.transaction(async (trx) => {
      const invoice = found(
        await trx<Invoice>("invoices").where({ id, tenant_id: tenantId, status: "sent" }).forUpdate().first(),
      );
      trx("payments").insert({ invoice_id: id, amount_cents: cents, reference, created_by: userId });
      const row = await trx("payments").where({ invoice_id: id }).sum({ paid: "amount_cents" }).first();
      const isPaid = Number(row?.paid ?? 0) >= invoice.total_cents;
      if (isPaid) await updateInvoice(tenantId, id, { status: "paid" }, trx);
      await writeAudit({ tenantId, userId, action: "invoice.payment", invoiceId: id }, trx);
      return isPaid;
    });
    res.status(201).json({ closed });
  }),
);

router.post(
  "/:id/void",
  requireAccountant,
  route(async (req, res) => {
    const { tenantId, userId } = req.caller;
    const id = idOf(req);
    await db.transaction(async (trx) => {
      const changed = await trx<Invoice>("invoices")
        .where({ id, tenant_id: tenantId })
        .whereIn("status", ["draft", "sent"])
        .whereNotExists(trx("payments").where({ invoice_id: id }))
        .update({ status: "void" });
      if (changed === 0) throw new HttpError(409, "this invoice cannot be voided");
      await writeAudit({ tenantId, userId, action: "invoice.voided", invoiceId: id }, trx);
    });
    res.status(204).end();
  }),
);

router.use((err: unknown, _req: Request, res: Response, next: NextFunction) => {
  if (err instanceof HttpError && !res.headersSent) {
    res.status(err.status).json({ error: err.message });
    return;
  }
  next(err);
});
