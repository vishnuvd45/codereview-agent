package com.acme.billing.invoice;

import jakarta.persistence.LockModeType;
import java.time.LocalDate;
import java.util.List;
import java.util.Optional;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Lock;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.repository.query.Param;

public interface InvoiceRepository extends JpaRepository<Invoice, Long> {

    Optional<Invoice> findByIdAndAccountId(Long id, Long accountId);

    @Lock(LockModeType.PESSIMISTIC_WRITE)
    @Query("select i from Invoice i where i.id = :id and i.accountId = :accountId")
    Optional<Invoice> findForUpdate(@Param("id") Long id, @Param("accountId") Long accountId);

    /** Both dates are included. */
    List<Invoice> findByAccountIdAndIssuedOnBetween(Long accountId, LocalDate from, LocalDate to);

    /** Open invoices past their due date that had no reminder since the given day. */
    @Query("""
            select i.id from Invoice i
            where i.status in (com.acme.billing.invoice.InvoiceStatus.ISSUED,
                               com.acme.billing.invoice.InvoiceStatus.OVERDUE)
              and i.dueOn < :today
              and (i.lastReminderOn is null or i.lastReminderOn <= :remindedBefore)
            order by i.id
            """)
    List<Long> findIdsToRemind(@Param("today") LocalDate today, @Param("remindedBefore") LocalDate remindedBefore);

    @Query(value = "select nextval('invoice_number_seq')", nativeQuery = true)
    long nextNumber();
}
