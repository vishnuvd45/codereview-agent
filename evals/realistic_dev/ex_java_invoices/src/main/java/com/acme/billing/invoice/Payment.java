package com.acme.billing.invoice;

import jakarta.persistence.Entity;
import jakarta.persistence.GeneratedValue;
import jakarta.persistence.GenerationType;
import jakarta.persistence.Id;
import java.math.BigDecimal;
import java.time.LocalDate;

@Entity
public class Payment {

    @Id
    @GeneratedValue(strategy = GenerationType.IDENTITY)
    private Long id;

    private Long invoiceId;
    private String reference;
    private BigDecimal amount;
    private LocalDate receivedOn;

    protected Payment() {
    }

    public Payment(Long invoiceId, String reference, BigDecimal amount, LocalDate receivedOn) {
        this.invoiceId = invoiceId;
        this.reference = reference;
        this.amount = amount;
        this.receivedOn = receivedOn;
    }
}
