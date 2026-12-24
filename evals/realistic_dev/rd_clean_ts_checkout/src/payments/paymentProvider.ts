export interface PaymentIntent {
  id: string;
  /** Handed to the browser to complete this one payment. */
  clientSecret: string;
}

export interface CreateIntentInput {
  amountCents: number;
  currency: string;
  /** Repeating a call with the same key returns the intent created first. */
  idempotencyKey: string;
  metadata: { orderId: string };
}

export interface PaymentProvider {
  createIntent(input: CreateIntentInput): Promise<PaymentIntent>;
  retrieveIntent(intentId: string): Promise<PaymentIntent>;
}

/** A payment event whose signature the webhook route has already verified. */
export interface PaymentSucceededEvent {
  intentId: string;
  orderId: string;
  amountCents: number;
  currency: string;
}
