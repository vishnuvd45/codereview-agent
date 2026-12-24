package com.acme.billing.invoice;

/** Stores mails in the outbox table. Joins the caller's transaction, or opens its own. */
public interface ReminderOutbox {

    void queueReminder(Long invoiceId, String invoiceNumber, int reminderNumber);
}
