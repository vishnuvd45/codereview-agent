package com.example.accounts;

import jakarta.persistence.EntityManager;
import jakarta.persistence.PersistenceContext;
import jakarta.servlet.http.HttpServletResponse;
import jakarta.validation.Valid;
import jakarta.validation.constraints.Email;
import jakarta.validation.constraints.Max;
import jakarta.validation.constraints.Min;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.NotNull;
import jakarta.validation.constraints.Size;
import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.io.ObjectInputStream;
import java.io.PrintWriter;
import java.nio.charset.StandardCharsets;
import java.text.ParseException;
import java.text.SimpleDateFormat;
import java.time.Instant;
import java.time.temporal.ChronoUnit;
import java.util.Base64;
import java.util.Date;
import java.util.List;
import java.util.Map;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.dao.DataIntegrityViolationException;
import org.springframework.data.domain.Page;
import org.springframework.data.domain.PageRequest;
import org.springframework.data.domain.Sort;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.security.access.prepost.PreAuthorize;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.validation.annotation.Validated;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PatchMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.ResponseStatus;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;

/**
 * Accounts of the customer portal. Every request needs a login (SecurityConfig: anyRequest().authenticated()); what only the
 * support team or administrators may do is marked at the method.
 */
@RestController
@RequestMapping("/api/accounts")
@Validated
public class AccountController {

    private static final Logger log = LoggerFactory.getLogger(AccountController.class);
    private static final SimpleDateFormat DAY = new SimpleDateFormat("yyyy-MM-dd");
    private static final int MAX_RESULTS = 100;
    private static final int EXPORT_BATCH = 500;

    private final AccountRepository accounts;
    private final AuditLog audit;
    private final SessionRegistry sessions;

    @PersistenceContext
    private EntityManager entityManager;

    public AccountController(AccountRepository accounts, AuditLog audit, SessionRegistry sessions) {
        this.accounts = accounts;
        this.audit = audit;
        this.sessions = sessions;
    }

    // ---------------------------------------------------------------- the caller's own account

    @GetMapping("/me")
    public AccountView me(@AuthenticationPrincipal PortalUser caller) {
        return AccountView.of(load(caller.getAccountId()));
    }

    @PatchMapping("/me")
    @Transactional
    public AccountView changeOwn(@AuthenticationPrincipal PortalUser caller, @Valid @RequestBody ProfileChange change) {
        Account account = load(caller.getAccountId());
        if (change.displayName() != null && !change.displayName().isBlank()) {
            account.setDisplayName(change.displayName().strip());
        }
        if (change.newsletter() != null) {
            account.setNewsletter(change.newsletter());
        }
        audit.record(caller.getUsername(), "account.changed", account.getId());
        return AccountView.of(account);
    }

    /** Settings of the web app (column widths, filters). The browser keeps them as text and sends them back after a login. */
    @PostMapping("/me/preferences/restore")
    @Transactional
    public Map<String, Object> restorePreferences(
            @AuthenticationPrincipal PortalUser caller, @RequestBody @Size(max = 100_000) String saved) {
        Account account = load(caller.getAccountId());
        try (ObjectInputStream in = new ObjectInputStream(new ByteArrayInputStream(Base64.getDecoder().decode(saved.strip())))) {
            Preferences preferences = (Preferences) in.readObject();
            account.setPreferences(preferences.normalized());
        } catch (IOException | ClassNotFoundException | ClassCastException | IllegalArgumentException e) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "these preferences cannot be read", e);
        }
        return account.getPreferences().asMap();
    }

    // ---------------------------------------------------------------- support team

    @GetMapping
    @PreAuthorize("hasAnyRole('SUPPORT', 'ADMIN')")
    public Page<AccountView> list(
            @RequestParam(defaultValue = "0") @Min(0) @Max(100_000) int page,
            @RequestParam(defaultValue = "25") @Min(1) @Max(MAX_RESULTS) int size) {
        return accounts.findAll(PageRequest.of(page, size, Sort.by("id"))).map(AccountView::of);
    }

    @GetMapping("/search")
    @PreAuthorize("hasAnyRole('SUPPORT', 'ADMIN')")
    public List<AccountView> search(@RequestParam @Size(min = 2, max = 100) String q) {
        String term = q.strip().toLowerCase();
        List<Account> found = entityManager
                .createQuery(
                        "select a from Account a where lower(a.email) like '%" + term + "%'"
                                + " or lower(a.displayName) like '%" + term + "%' order by a.id",
                        Account.class)
                .setMaxResults(MAX_RESULTS)
                .getResultList();
        return found.stream().map(AccountView::of).toList();
    }

    /** Accounts that were created between two days, both included. */
    @GetMapping("/created")
    @PreAuthorize("hasAnyRole('SUPPORT', 'ADMIN')")
    public List<AccountView> created(@RequestParam String from, @RequestParam String to) {
        Instant start = day(from);
        Instant end = day(to).plus(1, ChronoUnit.DAYS);
        if (!start.isBefore(end) || ChronoUnit.DAYS.between(start, end) > 366) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "the period must be between one day and one year");
        }
        return accounts.findByCreatedAtBetween(start, end, PageRequest.of(0, MAX_RESULTS)).stream()
                .map(AccountView::of)
                .toList();
    }

    @GetMapping("/{id}")
    @PreAuthorize("hasAnyRole('SUPPORT', 'ADMIN')")
    public AccountView get(@PathVariable long id) {
        return AccountView.of(load(id));
    }

    // ---------------------------------------------------------------- administrators

    @PostMapping
    @PreAuthorize("hasRole('ADMIN')")
    @ResponseStatus(HttpStatus.CREATED)
    @Transactional
    public AccountView create(@AuthenticationPrincipal PortalUser caller, @Valid @RequestBody NewAccount request) {
        Account account = new Account(request.email().strip().toLowerCase(), request.displayName().strip(), Role.CUSTOMER);
        accounts.saveAndFlush(account);
        audit.record(caller.getUsername(), "account.created", account.getId());
        return AccountView.of(account);
    }

    @PostMapping("/{id}/role")
    @Transactional
    public AccountView changeRole(
            @AuthenticationPrincipal PortalUser caller, @PathVariable long id, @Valid @RequestBody RoleChange change) {
        Account account = load(id);
        if (account.getRole() == Role.ADMIN && change.role() != Role.ADMIN && accounts.countByRole(Role.ADMIN) == 1) {
            throw new ResponseStatusException(HttpStatus.CONFLICT, "there must be at least one administrator");
        }
        Role old = account.getRole();
        account.setRole(change.role());
        sessions.endAll(account.getId());
        audit.record(caller.getUsername(), "account.role " + old + " -> " + change.role(), account.getId());
        return AccountView.of(account);
    }

    @PostMapping("/{id}/lock")
    @PreAuthorize("hasRole('ADMIN')")
    @ResponseStatus(HttpStatus.NO_CONTENT)
    @Transactional
    public void lock(@AuthenticationPrincipal PortalUser caller, @PathVariable long id) {
        if (caller.getAccountId() == id) {
            throw new ResponseStatusException(HttpStatus.CONFLICT, "you cannot lock your own account");
        }
        Account account = load(id);
        account.setLockedAt(Instant.now());
        sessions.endAll(id);
        audit.record(caller.getUsername(), "account.locked", id);
    }

    @DeleteMapping("/{id}")
    @PreAuthorize("hasRole('ADMIN')")
    @ResponseStatus(HttpStatus.NO_CONTENT)
    @Transactional
    public void delete(@AuthenticationPrincipal PortalUser caller, @PathVariable long id) {
        if (caller.getAccountId() == id) {
            throw new ResponseStatusException(HttpStatus.CONFLICT, "you cannot delete your own account");
        }
        Account account = load(id);
        sessions.endAll(id);
        accounts.delete(account);
        audit.record(caller.getUsername(), "account.deleted", id);
    }

    /** All accounts as CSV, read in batches so the whole table is never in memory. */
    @GetMapping("/export.csv")
    @PreAuthorize("hasRole('ADMIN')")
    public void export(HttpServletResponse response) throws IOException {
        response.setContentType("text/csv");
        response.setCharacterEncoding(StandardCharsets.UTF_8.name());
        response.setHeader("Content-Disposition", "attachment; filename=\"accounts.csv\"");
        PrintWriter out = response.getWriter();
        out.println("id,email,name,role,created");
        long last = 0;
        List<Account> batch = accounts.findByIdGreaterThanOrderById(last, PageRequest.of(0, EXPORT_BATCH));
        while (!batch.isEmpty()) {
            for (Account a : batch) {
                out.println(String.join(",", String.valueOf(a.getId()), csv(a.getEmail()), csv(a.getDisplayName()),
                        a.getRole().name(), a.getCreatedAt().toString()));
                last = a.getId();
            }
            batch = accounts.findByIdGreaterThanOrderById(last, PageRequest.of(0, EXPORT_BATCH));
        }
        out.flush();
    }

    // ---------------------------------------------------------------- helpers

    private Account load(long id) {
        return accounts.findById(id).orElseThrow(() -> new ResponseStatusException(HttpStatus.NOT_FOUND, "unknown account"));
    }

    private static Instant day(String text) {
        try {
            Date parsed = DAY.parse(text);
            return parsed.toInstant();
        } catch (ParseException e) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "a day has the form 2026-05-01", e);
        }
    }

    /** Quotes a value, and keeps spreadsheet programs from running it as a formula. */
    private static String csv(String value) {
        String safe = !value.isEmpty() && "=+-@\t\r".indexOf(value.charAt(0)) >= 0 ? "'" + value : value;
        return '"' + safe.replace("\"", "\"\"") + '"';
    }

    @ExceptionHandler(DataIntegrityViolationException.class)
    public ResponseEntity<Map<String, String>> onDuplicate(DataIntegrityViolationException e) {
        log.info("an account was refused by a constraint");
        return ResponseEntity.status(HttpStatus.CONFLICT).body(Map.of("error", "this e-mail address is already in use"));
    }

    // ---------------------------------------------------------------- request bodies

    public record NewAccount(@NotBlank @Email @Size(max = 254) String email, @NotBlank @Size(max = 100) String displayName) {}

    public record ProfileChange(@Size(min = 1, max = 100) String displayName, Boolean newsletter) {}

    public record RoleChange(@NotNull Role role) {}
}
