package com.acme.billing.invoice;

import org.springframework.data.jpa.repository.JpaRepository;

/** (invoice_id, reference) is unique in the table. */
public interface PaymentRepository extends JpaRepository<Payment, Long> {

    boolean existsByInvoiceIdAndReference(Long invoiceId, String reference);
}
