package com.acme.billing.invoice;

import jakarta.persistence.Column;
import jakarta.persistence.Embeddable;
import java.math.BigDecimal;

@Embeddable
public class InvoiceLine {

    @Column(nullable = false, length = 200)
    private String description;

    @Column(nullable = false, precision = 10, scale = 3)
    private BigDecimal quantity;

    @Column(nullable = false, precision = 12, scale = 2)
    private BigDecimal net;

    @Column(nullable = false, precision = 12, scale = 2)
    private BigDecimal tax;

    protected InvoiceLine() {
    }

    public InvoiceLine(String description, BigDecimal quantity, BigDecimal net, BigDecimal tax) {
        this.description = description;
        this.quantity = quantity;
        this.net = net;
        this.tax = tax;
    }

    public String getDescription() {
        return description;
    }

    public BigDecimal getQuantity() {
        return quantity;
    }

    public BigDecimal getNet() {
        return net;
    }

    public BigDecimal getTax() {
        return tax;
    }
}
