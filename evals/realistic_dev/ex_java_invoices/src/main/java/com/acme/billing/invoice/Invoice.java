package com.acme.billing.invoice;

import jakarta.persistence.Column;
import jakarta.persistence.ElementCollection;
import jakarta.persistence.Entity;
import jakarta.persistence.EnumType;
import jakarta.persistence.Enumerated;
import jakarta.persistence.GeneratedValue;
import jakarta.persistence.GenerationType;
import jakarta.persistence.Id;
import jakarta.persistence.OrderColumn;
import jakarta.persistence.Version;
import java.math.BigDecimal;
import java.time.LocalDate;
import java.util.ArrayList;
import java.util.List;

/** All amounts are in euro with two decimals. */
@Entity
public class Invoice {

    @Id
    @GeneratedValue(strategy = GenerationType.IDENTITY)
    private Long id;

    @Version
    private long version;

    @Column(nullable = false)
    private Long accountId;

    @Column(unique = true, length = 32)
    private String number;

    @Enumerated(EnumType.STRING)
    @Column(nullable = false, length = 16)
    private InvoiceStatus status = InvoiceStatus.DRAFT;

    @Column(nullable = false, length = 200)
    private String recipient;

    @ElementCollection
    @OrderColumn(name = "position")
    private List<InvoiceLine> lines = new ArrayList<>();

    @Column(nullable = false, precision = 12, scale = 2)
    private BigDecimal total;

    @Column(nullable = false, precision = 12, scale = 2)
    private BigDecimal paidAmount = new BigDecimal("0.00");

    private LocalDate issuedOn;
    private LocalDate dueOn;
    private LocalDate paidOn;
    private LocalDate lastReminderOn;
    private int reminderCount;

    protected Invoice() {
    }

    public Invoice(Long accountId, String recipient, List<InvoiceLine> lines, BigDecimal total) {
        this.accountId = accountId;
        this.recipient = recipient;
        this.lines = new ArrayList<>(lines);
        this.total = total;
    }

    /** What the customer still has to pay. */
    public BigDecimal outstanding() {
        return total.subtract(paidAmount);
    }

    /** Issued and not settled yet. */
    public boolean isOpen() {
        return status == InvoiceStatus.ISSUED || status == InvoiceStatus.OVERDUE;
    }

    public Long getId() { return id; }
    public Long getAccountId() { return accountId; }
    public String getNumber() { return number; }
    public void setNumber(String number) { this.number = number; }
    public InvoiceStatus getStatus() { return status; }
    public void setStatus(InvoiceStatus status) { this.status = status; }
    public String getRecipient() { return recipient; }
    public List<InvoiceLine> getLines() { return lines; }
    public BigDecimal getTotal() { return total; }
    public BigDecimal getPaidAmount() { return paidAmount; }
    public void setPaidAmount(BigDecimal paidAmount) { this.paidAmount = paidAmount; }
    public LocalDate getIssuedOn() { return issuedOn; }
    public void setIssuedOn(LocalDate issuedOn) { this.issuedOn = issuedOn; }
    public LocalDate getDueOn() { return dueOn; }
    public void setDueOn(LocalDate dueOn) { this.dueOn = dueOn; }
    public LocalDate getPaidOn() { return paidOn; }
    public void setPaidOn(LocalDate paidOn) { this.paidOn = paidOn; }
    public LocalDate getLastReminderOn() { return lastReminderOn; }
    public void setLastReminderOn(LocalDate lastReminderOn) { this.lastReminderOn = lastReminderOn; }
    public int getReminderCount() { return reminderCount; }
    public void setReminderCount(int reminderCount) { this.reminderCount = reminderCount; }
}
