import { createHash } from 'node:crypto';
import type { Pool, PoolClient } from 'pg';

import { withTransaction } from '../db/pool';
import type {
  PaymentIntent,
  PaymentProvider,
  PaymentSucceededEvent,
} from '../payments/paymentProvider';

const MAX_LINES = 50;
const MAX_QUANTITY = 99;
const MAX_PAGE_SIZE = 100;
const IDEMPOTENCY_KEY = /^[A-Za-z0-9_-]{16,80}$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export type OrderStatus = 'pending_payment' | 'paid' | 'expired';

export interface CheckoutLine {
  productId: string;
  quantity: number;
}

export interface CheckoutRequest {
  lines: CheckoutLine[];
  couponCode?: string;
}

export interface Order {
  id: string;
  status: OrderStatus;
  currency: string;
  subtotalCents: number;
  discountCents: number;
  totalCents: number;
  createdAt: Date;
}

export interface CheckoutResult {
  order: Order;
  /** Null when nothing is left to pay. */
  clientSecret: string | null;
}

interface OrderRow {
  id: string;
  status: OrderStatus;
  currency: string;
  subtotal_cents: number;
  discount_cents: number;
  total_cents: number;
  payment_intent_id: string | null;
  created_at: Date;
}

interface ProductRow {
  id: string;
  name: string;
  price_cents: number;
  currency: string;
  stock: number;
}

/** A request the customer can correct; the route maps `status` to HTTP. */
export class CheckoutError extends Error {
  constructor(
    readonly status: 400 | 404 | 409 | 422,
    message: string,
  ) {
    super(message);
    this.name = 'CheckoutError';
  }
}

const ORDER_COLUMNS = `id, status, currency, subtotal_cents, discount_cents,
  total_cents, payment_intent_id, created_at`;

function toOrder(row: OrderRow): Order {
  return {
    id: row.id,
    status: row.status,
    currency: row.currency,
    subtotalCents: row.subtotal_cents,
    discountCents: row.discount_cents,
    totalCents: row.total_cents,
    createdAt: row.created_at,
  };
}

/** Validates the cart, merges repeated products and sorts them by id. */
function normalizeLines(lines: CheckoutLine[]): CheckoutLine[] {
  if (!Array.isArray(lines) || lines.length === 0 || lines.length > MAX_LINES) {
    throw new CheckoutError(400, `An order needs 1 to ${MAX_LINES} lines`);
  }
  const quantities = new Map<string, number>();
  for (const line of lines) {
    if (typeof line?.productId !== 'string' || !UUID.test(line.productId)) {
      throw new CheckoutError(400, 'Invalid product id');
    }
    if (!Number.isInteger(line.quantity) || line.quantity < 1) {
      throw new CheckoutError(400, 'Quantity must be a positive whole number');
    }
    const productId = line.productId.toLowerCase();
    const quantity = (quantities.get(productId) ?? 0) + line.quantity;
    if (quantity > MAX_QUANTITY) {
      throw new CheckoutError(400, `At most ${MAX_QUANTITY} pieces per product`);
    }
    quantities.set(productId, quantity);
  }
  return [...quantities]
    .map(([productId, quantity]) => ({ productId, quantity }))
    .sort((a, b) => (a.productId < b.productId ? -1 : 1));
}

function normalizeCoupon(code: unknown): string | null {
  if (code === undefined || code === null || code === '') {
    return null;
  }
  if (typeof code !== 'string' || code.length > 40) {
    throw new CheckoutError(400, 'Invalid coupon code');
  }
  return code.trim().toUpperCase() || null;
}

/** Fingerprint that ties an idempotency key to one particular cart. */
function hashRequest(lines: CheckoutLine[], couponCode: string | null): string {
  return createHash('sha256').update(JSON.stringify([lines, couponCode])).digest('hex');
}

export class CheckoutService {
  constructor(
    private readonly db: Pool,
    private readonly payments: PaymentProvider,
  ) {}

  /**
   * Places an order and returns what the browser needs to pay for it.
   *
   * The client sends a fresh idempotency key per checkout and repeats it on
   * retries; a repeated call returns the first order. Unpaid orders are
   * expired, and their stock and coupon returned, by the order-expiry job.
   */
  async checkout(
    customerId: string,
    idempotencyKey: string,
    request: CheckoutRequest,
  ): Promise<CheckoutResult> {
    if (typeof idempotencyKey !== 'string' || !IDEMPOTENCY_KEY.test(idempotencyKey)) {
      throw new CheckoutError(400, 'A valid Idempotency-Key header is required');
    }
    const lines = normalizeLines(request.lines);
    const couponCode = normalizeCoupon(request.couponCode);
    const requestHash = hashRequest(lines, couponCode);

    const row = await withTransaction(this.db, async (client) => {
      // A parallel request with the same key waits here for the first commit.
      const claimed = await client.query(
        `INSERT INTO checkout_requests (customer_id, idempotency_key, request_hash)
         VALUES ($1, $2, $3)
         ON CONFLICT (customer_id, idempotency_key) DO NOTHING`,
        [customerId, idempotencyKey, requestHash],
      );
      if (claimed.rowCount === 0) {
        return this.loadEarlierOrder(client, customerId, idempotencyKey, requestHash);
      }
      const order = await this.placeOrder(client, customerId, lines, couponCode);
      await client.query(
        `UPDATE checkout_requests SET order_id = $3
          WHERE customer_id = $1 AND idempotency_key = $2`,
        [customerId, idempotencyKey, order.id],
      );
      return order;
    });

    // Outside the transaction, so no row locks are held during the call. If it
    // fails, the client retries with the same key and continues from here.
    const intent = row.status === 'pending_payment' ? await this.ensureIntent(row) : null;
    return { order: toOrder(row), clientSecret: intent?.clientSecret ?? null };
  }

  async getOrder(customerId: string, orderId: string): Promise<Order> {
    if (!UUID.test(orderId)) {
      throw new CheckoutError(404, 'Order not found');
    }
    const { rows } = await this.db.query<OrderRow>(
      `SELECT ${ORDER_COLUMNS} FROM orders WHERE id = $1 AND customer_id = $2`,
      [orderId, customerId],
    );
    if (rows.length === 0) {
      throw new CheckoutError(404, 'Order not found');
    }
    return toOrder(rows[0]);
  }

  async listOrders(customerId: string, limit = 20): Promise<Order[]> {
    const pageSize = Math.min(Math.max(Math.trunc(limit) || 1, 1), MAX_PAGE_SIZE);
    const { rows } = await this.db.query<OrderRow>(
      `SELECT ${ORDER_COLUMNS} FROM orders
        WHERE customer_id = $1
        ORDER BY created_at DESC, id
        LIMIT $2`,
      [customerId, pageSize],
    );
    return rows.map(toOrder);
  }

  /**
   * Records a successful payment. The provider repeats events, so a second
   * delivery for the same intent is accepted without any effect.
   */
  async markPaid(event: PaymentSucceededEvent): Promise<void> {
    const updated = await this.db.query(
      `UPDATE orders
          SET status = 'paid', paid_at = now(), payment_intent_id = $2
        WHERE id = $1 AND status = 'pending_payment'
          AND total_cents = $3 AND currency = $4`,
      [event.orderId, event.intentId, event.amountCents, event.currency.toUpperCase()],
    );
    if (updated.rowCount === 1) {
      return;
    }
    const repeated = await this.db.query(
      `SELECT 1 FROM orders WHERE id = $1 AND status = 'paid' AND payment_intent_id = $2`,
      [event.orderId, event.intentId],
    );
    if (repeated.rowCount === 0) {
      // The webhook route reports this and leaves the event for manual refund.
      throw new Error(`Payment ${event.intentId} does not match order ${event.orderId}`);
    }
  }

  private async loadEarlierOrder(
    client: PoolClient,
    customerId: string,
    idempotencyKey: string,
    requestHash: string,
  ): Promise<OrderRow> {
    const { rows } = await client.query<OrderRow & { request_hash: string }>(
      `SELECT r.request_hash, o.*
         FROM checkout_requests r JOIN orders o ON o.id = r.order_id
        WHERE r.customer_id = $1 AND r.idempotency_key = $2`,
      [customerId, idempotencyKey],
    );
    if (rows.length === 0) {
      throw new CheckoutError(409, 'This checkout is no longer available');
    }
    if (rows[0].request_hash !== requestHash) {
      throw new CheckoutError(422, 'Idempotency-Key was already used for another cart');
    }
    return rows[0];
  }

  /** Prices the cart from the catalog, reserves stock and stores the order. */
  private async placeOrder(
    client: PoolClient,
    customerId: string,
    lines: CheckoutLine[],
    couponCode: string | null,
  ): Promise<OrderRow> {
    const productIds = lines.map((line) => line.productId);
    // Locked in id order, so overlapping carts cannot deadlock.
    const { rows: products } = await client.query<ProductRow>(
      `SELECT id, name, price_cents, currency, stock
         FROM products
        WHERE id = ANY($1::uuid[]) AND active
        ORDER BY id
          FOR UPDATE`,
      [productIds],
    );
    const byId = new Map(products.map((product) => [product.id, product]));

    let subtotalCents = 0;
    const items = lines.map(({ productId, quantity }) => {
      const product = byId.get(productId);
      if (!product) {
        throw new CheckoutError(404, `Product ${productId} is not available`);
      }
      if (product.currency !== products[0].currency) {
        throw new CheckoutError(422, 'All products must use the same currency');
      }
      if (product.stock < quantity) {
        throw new CheckoutError(409, `Only ${product.stock} left of ${product.name}`);
      }
      subtotalCents += product.price_cents * quantity;
      return { productId, quantity, unitPriceCents: product.price_cents };
    });

    const percentOff = couponCode ? await this.redeemCoupon(client, couponCode) : 0;
    const discountCents = Math.floor((subtotalCents * percentOff) / 100);
    const totalCents = subtotalCents - discountCents;

    const { rows } = await client.query<OrderRow>(
      `INSERT INTO orders (customer_id, status, currency, subtotal_cents, discount_cents,
                           total_cents, coupon_code, paid_at)
       VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
       RETURNING ${ORDER_COLUMNS}`,
      [
        customerId,
        totalCents === 0 ? 'paid' : 'pending_payment',
        products[0].currency,
        subtotalCents,
        discountCents,
        totalCents,
        couponCode,
        totalCents === 0 ? new Date() : null,
      ],
    );

    const params: unknown[] = [rows[0].id];
    const tuples = items.map((item) => {
      const first = params.push(item.productId, item.quantity, item.unitPriceCents) - 2;
      return `($1, $${first}, $${first + 1}, $${first + 2})`;
    });
    await client.query(
      `INSERT INTO order_items (order_id, product_id, quantity, unit_price_cents)
       VALUES ${tuples.join(', ')}`,
      params,
    );
    await client.query(
      `UPDATE products p SET stock = p.stock - i.quantity
         FROM order_items i
        WHERE i.order_id = $1 AND p.id = i.product_id`,
      [rows[0].id],
    );
    return rows[0];
  }

  /** Uses up one redemption and returns the discount in whole percent. */
  private async redeemCoupon(client: PoolClient, code: string): Promise<number> {
    const { rows } = await client.query<{ percent_off: number }>(
      `UPDATE coupons SET redeemed_count = redeemed_count + 1
        WHERE code = $1 AND active
          AND (expires_at IS NULL OR expires_at > now())
          AND (max_redemptions IS NULL OR redeemed_count < max_redemptions)
        RETURNING percent_off`,
      [code],
    );
    if (rows.length === 0) {
      throw new CheckoutError(422, 'This coupon is not valid');
    }
    return rows[0].percent_off;
  }

  /** Returns the payment intent of an order, creating it on first use. */
  private async ensureIntent(order: OrderRow): Promise<PaymentIntent> {
    if (order.payment_intent_id) {
      return this.payments.retrieveIntent(order.payment_intent_id);
    }
    const intent = await this.payments.createIntent({
      amountCents: order.total_cents,
      currency: order.currency,
      idempotencyKey: `order-${order.id}`,
      metadata: { orderId: order.id },
    });
    await this.db.query(
      `UPDATE orders SET payment_intent_id = $2 WHERE id = $1 AND payment_intent_id IS NULL`,
      [order.id, intent.id],
    );
    return intent;
  }
}
