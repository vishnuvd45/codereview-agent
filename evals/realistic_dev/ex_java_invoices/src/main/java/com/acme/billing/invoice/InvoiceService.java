package com.acme.billing.invoice;

import com.lowagie.text.Document;
import com.lowagie.text.DocumentException;
import com.lowagie.text.PageSize;
import com.lowagie.text.Paragraph;
import com.lowagie.text.pdf.PdfPTable;
import com.lowagie.text.pdf.PdfWriter;
import java.io.ByteArrayOutputStream;
import java.math.BigDecimal;
import java.math.RoundingMode;
import java.time.Clock;
import java.time.LocalDate;
import java.time.Year;
import java.time.YearMonth;
import java.time.format.DateTimeFormatter;
import java.util.ArrayList;
import java.util.List;
import java.util.SortedMap;
import java.util.TreeMap;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;

/**
 * Life cycle of an invoice: draft, issue, payments, reminders and the PDF copy.
 *
 * <p>Callers pass the account of the signed-in user. An invoice of another account is reported
 * as missing. The clock bean runs in the time zone of the company.
 */
@Service
public class InvoiceService {

    private static final Logger log = LoggerFactory.getLogger(InvoiceService.class);

    private static final BigDecimal HUNDRED = new BigDecimal("100");
    private static final int PAYMENT_TERM_DAYS = 14;
    private static final int REMINDER_INTERVAL_DAYS = 7;

    private static final DateTimeFormatter NUMBER_YEAR = DateTimeFormatter.ofPattern("YYYY");
    private static final DateTimeFormatter PRINT_DATE = DateTimeFormatter.ofPattern("dd.MM.yyyy");

    private final InvoiceRepository invoices;
    private final PaymentRepository payments;
    private final ReminderOutbox outbox;
    private final Clock clock;

    public InvoiceService(
            InvoiceRepository invoices, PaymentRepository payments, ReminderOutbox outbox, Clock clock) {
        this.invoices = invoices;
        this.payments = payments;
        this.outbox = outbox;
        this.clock = clock;
    }

    /** One position as entered by the user. The tax rate is a percentage, such as 19. */
    public record LineInput(String description, BigDecimal quantity, BigDecimal unitPrice, BigDecimal taxRate) {
    }

    /** Thrown when the invoice does not exist for this account. */
    public static class InvoiceNotFoundException extends RuntimeException {
        public InvoiceNotFoundException(Long id) {
            super("Invoice " + id + " not found");
        }
    }

    /** Creates a draft. Net and tax are rounded per line, as the tax office expects. */
    @Transactional
    public Invoice createDraft(Long accountId, String recipient, List<LineInput> inputs) {
        if (inputs.isEmpty()) {
            throw new IllegalArgumentException("An invoice needs at least one line");
        }
        List<InvoiceLine> lines = new ArrayList<>();
        BigDecimal total = new BigDecimal("0.00");
        for (LineInput input : inputs) {
            if (input.quantity().signum() <= 0 || input.unitPrice().signum() < 0 || input.taxRate().signum() < 0) {
                throw new IllegalArgumentException("Invalid line: " + input.description());
            }
            BigDecimal net = input.quantity().multiply(input.unitPrice()).setScale(2, RoundingMode.HALF_UP);
            BigDecimal tax = net.multiply(input.taxRate()).divide(HUNDRED, 2, RoundingMode.HALF_UP);
            lines.add(new InvoiceLine(input.description(), input.quantity(), net, tax));
            total = total.add(net).add(tax);
        }
        if (total.signum() == 0) {
            throw new IllegalArgumentException("The total must be greater than zero");
        }
        return invoices.save(new Invoice(accountId, recipient, lines, total));
    }

    /** Gives a draft its number and dates. It cannot be edited from here on. */
    @Transactional
    public Invoice issue(Long invoiceId, Long accountId) {
        Invoice invoice = loadForUpdate(invoiceId, accountId);
        if (invoice.getStatus() != InvoiceStatus.DRAFT) {
            throw new IllegalStateException("Only drafts can be issued");
        }
        LocalDate today = LocalDate.now(clock);
        invoice.setNumber(nextInvoiceNumber(today));
        invoice.setIssuedOn(today);
        invoice.setDueOn(today.plusDays(PAYMENT_TERM_DAYS));
        invoice.setStatus(InvoiceStatus.ISSUED);
        return invoice;
    }

    /** The year of issue and a running number that never restarts, for example INV-2025-004211. */
    private String nextInvoiceNumber(LocalDate issuedOn) {
        return String.format("INV-%s-%06d", issuedOn.format(NUMBER_YEAR), invoices.nextNumber());
    }

    /**
     * Books a payment. The bank import can deliver the same reference twice, so a known reference
     * changes nothing.
     */
    @Transactional
    public Invoice recordPayment(Long invoiceId, Long accountId, BigDecimal amount, String reference) {
        if (amount.signum() <= 0 || amount.stripTrailingZeros().scale() > 2) {
            throw new IllegalArgumentException("Amount must be positive with at most two decimals");
        }
        // The row lock also covers the check for a known reference.
        Invoice invoice = loadForUpdate(invoiceId, accountId);
        if (payments.existsByInvoiceIdAndReference(invoiceId, reference)) {
            return invoice;
        }
        if (!invoice.isOpen()) {
            throw new IllegalStateException("Invoice is not open for payments");
        }
        if (amount.compareTo(invoice.outstanding()) > 0) {
            throw new IllegalArgumentException("Payment exceeds the outstanding amount");
        }

        LocalDate today = LocalDate.now(clock);
        payments.save(new Payment(invoiceId, reference, amount, today));
        invoice.setPaidAmount(invoice.getPaidAmount().add(amount));
        if (invoice.outstanding().equals(BigDecimal.ZERO)) {
            invoice.setStatus(InvoiceStatus.PAID);
            invoice.setPaidOn(today);
        }
        return invoice;
    }

    /** Cancels an invoice that nobody has paid anything for. */
    @Transactional
    public Invoice cancel(Long invoiceId, Long accountId) {
        Invoice invoice = loadForUpdate(invoiceId, accountId);
        boolean cancellable = invoice.getStatus() == InvoiceStatus.DRAFT || invoice.isOpen();
        if (!cancellable || invoice.getPaidAmount().signum() > 0) {
            throw new IllegalStateException("This invoice cannot be cancelled");
        }
        invoice.setStatus(InvoiceStatus.CANCELLED);
        return invoice;
    }

    /**
     * Reminds customers of overdue invoices, at most once a week per invoice. Scheduling is only
     * enabled on the worker, which runs as a single instance.
     */
    @Scheduled(cron = "0 15 6 * * *", zone = "Europe/Berlin")
    public void sendOverdueReminders() {
        LocalDate today = LocalDate.now(clock);
        List<Long> ids = invoices.findIdsToRemind(today, today.minusDays(REMINDER_INTERVAL_DAYS));
        int failed = 0;
        for (Long id : ids) {
            try {
                remind(id, today);
            } catch (RuntimeException e) {
                failed++;
                log.error("Reminder for invoice {} failed", id, e);
            }
        }
        log.info("Reminders finished: {} due, {} failed", ids.size(), failed);
    }

    /** Marks one invoice as overdue and queues the mail, independent of the other invoices. */
    @Transactional(propagation = Propagation.REQUIRES_NEW)
    public void remind(Long invoiceId, LocalDate today) {
        Invoice invoice = invoices.findById(invoiceId).orElseThrow(() -> new InvoiceNotFoundException(invoiceId));
        if (!invoice.isOpen()) {
            return; // paid or cancelled since the ids were read
        }
        invoice.setStatus(InvoiceStatus.OVERDUE);
        invoice.setLastReminderOn(today);
        invoice.setReminderCount(invoice.getReminderCount() + 1);
        outbox.queueReminder(invoiceId, invoice.getNumber(), invoice.getReminderCount());
    }

    /** Invoiced totals per month of one year, without cancelled invoices. Empty months are zero. */
    @Transactional(readOnly = true)
    public SortedMap<YearMonth, BigDecimal> monthlyTotals(Long accountId, Year year) {
        SortedMap<YearMonth, BigDecimal> totals = new TreeMap<>();
        for (int month = 1; month <= 12; month++) {
            totals.put(year.atMonth(month), BigDecimal.ZERO);
        }
        LocalDate from = year.atDay(1);
        LocalDate to = year.atMonth(12).atEndOfMonth();
        for (Invoice invoice : invoices.findByAccountIdAndIssuedOnBetween(accountId, from, to)) {
            if (invoice.getStatus() != InvoiceStatus.CANCELLED) {
                totals.merge(YearMonth.from(invoice.getIssuedOn()), invoice.getTotal(), BigDecimal::add);
            }
        }
        return totals;
    }

    /** Renders the customer copy of an issued invoice as a PDF file. */
    @Transactional(readOnly = true)
    public byte[] exportPdf(Long invoiceId, Long accountId) {
        Invoice invoice = invoices.findByIdAndAccountId(invoiceId, accountId)
                .orElseThrow(() -> new InvoiceNotFoundException(invoiceId));
        if (invoice.getNumber() == null) {
            throw new IllegalStateException("Drafts have no PDF");
        }

        ByteArrayOutputStream buffer = new ByteArrayOutputStream();
        Document document = new Document(PageSize.A4);
        try {
            PdfWriter.getInstance(document, buffer);
            document.open();
            document.add(new Paragraph("Invoice " + invoice.getNumber()));
            document.add(new Paragraph(invoice.getRecipient()));
            document.add(new Paragraph("Date: " + invoice.getIssuedOn().format(PRINT_DATE)));
            document.add(new Paragraph("Due: " + invoice.getDueOn().format(PRINT_DATE)));
            document.add(lineTable(invoice));
            document.add(new Paragraph("Total: " + money(invoice.getTotal())));
            if (invoice.getStatus() == InvoiceStatus.CANCELLED) {
                document.add(new Paragraph("CANCELLED"));
            }
            return buffer.toByteArray();
        } catch (DocumentException e) {
            throw new IllegalStateException("Could not render invoice " + invoiceId, e);
        } finally {
            document.close();
        }
    }

    private static PdfPTable lineTable(Invoice invoice) {
        PdfPTable table = new PdfPTable(4);
        for (String heading : List.of("Description", "Quantity", "Net", "Tax")) {
            table.addCell(heading);
        }
        table.setHeaderRows(1);
        for (InvoiceLine line : invoice.getLines()) {
            table.addCell(line.getDescription());
            table.addCell(line.getQuantity().stripTrailingZeros().toPlainString());
            table.addCell(money(line.getNet()));
            table.addCell(money(line.getTax()));
        }
        return table;
    }

    private static String money(BigDecimal amount) {
        return amount.setScale(2, RoundingMode.HALF_UP).toPlainString() + " EUR";
    }

    private Invoice loadForUpdate(Long invoiceId, Long accountId) {
        return invoices.findForUpdate(invoiceId, accountId)
                .orElseThrow(() -> new InvoiceNotFoundException(invoiceId));
    }
}
