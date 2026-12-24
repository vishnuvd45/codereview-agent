package com.acme.reports.web;

import com.acme.reports.security.AuthenticatedUser;
import java.io.BufferedWriter;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import javax.xml.parsers.DocumentBuilder;
import javax.xml.parsers.DocumentBuilderFactory;
import javax.xml.parsers.ParserConfigurationException;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.core.io.FileSystemResource;
import org.springframework.core.io.Resource;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpStatus;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.security.access.prepost.PreAuthorize;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.PutMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.ResponseStatus;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.multipart.MultipartFile;
import org.springframework.web.server.ResponseStatusException;
import org.w3c.dom.Document;
import org.w3c.dom.Element;
import org.w3c.dom.NodeList;
import org.xml.sax.SAXException;

/**
 * Saved reports of a workspace: listing, editing, CSV export and the import of
 * report definitions from the old desktop tool.
 *
 * <p>All statements are restricted to the workspace of the caller. Exports are
 * written to {@code <export root>/<workspace id>/} and removed by a nightly job.
 */
@RestController
@RequestMapping("/api/reports")
public class ReportController {

    private static final Logger log = LoggerFactory.getLogger(ReportController.class);

    private static final int PAGE_SIZE = 50;
    private static final int MAX_TITLE_LENGTH = 200;
    private static final Set<String> STATUSES = Set.of("DRAFT", "PUBLISHED", "ARCHIVED");

    private final JdbcTemplate jdbc;
    private final Path exportRoot;
    private final List<String> importWarnings = new ArrayList<>();

    public ReportController(JdbcTemplate jdbc, @Value("${reports.export-root}") Path exportRoot) {
        this.jdbc = jdbc;
        this.exportRoot = exportRoot.toAbsolutePath().normalize();
    }

    public record Report(long id, String title, String status, String ownerEmail, Instant updatedAt) {
    }

    public record ReportUpdate(String title, String status) {
    }

    public record ReportRow(String label, long units, long amountCents) {
    }

    public record ImportResult(int imported, List<String> warnings) {
    }

    /** Lists the reports of the workspace, optionally filtered by title. */
    @GetMapping
    @PreAuthorize("hasRole('VIEWER')")
    public List<Report> list(
            @AuthenticationPrincipal AuthenticatedUser user,
            @RequestParam(defaultValue = "") String q,
            @RequestParam(defaultValue = "updated_at") String sort,
            @RequestParam(defaultValue = "false") boolean ascending,
            @RequestParam(defaultValue = "0") int page) {
        if (page < 0) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "page must not be negative");
        }
        String direction = ascending ? "ASC" : "DESC";
        String sql = "SELECT id, title, status, owner_email, updated_at FROM reports"
                + " WHERE workspace_id = ? AND LOWER(title) LIKE ? ESCAPE '!'"
                + " ORDER BY " + sort + " " + direction + ", id"
                + " LIMIT ? OFFSET ?";
        return jdbc.query(sql, ReportController::mapReport,
                user.workspaceId(), containsPattern(q), PAGE_SIZE, (long) page * PAGE_SIZE);
    }

    @GetMapping("/{id}")
    @PreAuthorize("hasRole('VIEWER')")
    public Report get(@AuthenticationPrincipal AuthenticatedUser user, @PathVariable long id) {
        return requireReport(user, id);
    }

    /** Changes title and status. Archived reports are read-only. */
    @PutMapping("/{id}")
    @PreAuthorize("hasRole('EDITOR')")
    public Report update(
            @AuthenticationPrincipal AuthenticatedUser user,
            @PathVariable long id,
            @RequestBody ReportUpdate update) {
        requireTitle(update.title());
        if (update.status() == null || !STATUSES.contains(update.status())) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "unknown status");
        }
        int changed = jdbc.update(
                "UPDATE reports SET title = ?, status = ?, updated_at = CURRENT_TIMESTAMP"
                        + " WHERE id = ? AND workspace_id = ? AND status <> 'ARCHIVED'",
                update.title().strip(), update.status(), id, user.workspaceId());
        Report current = requireReport(user, id);
        if (changed == 0) {
            throw new ResponseStatusException(HttpStatus.CONFLICT, "report is archived");
        }
        return current;
    }

    /** Removes a report together with its rows. */
    @DeleteMapping("/{id}")
    @ResponseStatus(HttpStatus.NO_CONTENT)
    @Transactional
    public void delete(@AuthenticationPrincipal AuthenticatedUser user, @PathVariable long id) {
        requireReport(user, id);
        jdbc.update("DELETE FROM report_rows WHERE report_id = ?", id);
        jdbc.update("DELETE FROM reports WHERE id = ? AND workspace_id = ?", id, user.workspaceId());
        log.info("report {} deleted by user {}", id, user.id());
    }

    /** Writes the rows of a report, at most a few thousand, to a CSV file and returns its name. */
    @PostMapping("/{id}/exports")
    @PreAuthorize("hasRole('VIEWER')")
    @ResponseStatus(HttpStatus.CREATED)
    public Map<String, String> export(
            @AuthenticationPrincipal AuthenticatedUser user, @PathVariable long id) throws IOException {
        requireReport(user, id);
        List<ReportRow> rows = jdbc.query(
                "SELECT label, units, amount_cents FROM report_rows WHERE report_id = ? ORDER BY position",
                (rs, n) -> new ReportRow(rs.getString("label"), rs.getLong("units"), rs.getLong("amount_cents")),
                id);

        Path directory = Files.createDirectories(workspaceDirectory(user));
        String fileName = "report-" + id + "-" + UUID.randomUUID() + ".csv";
        try (BufferedWriter out = Files.newBufferedWriter(directory.resolve(fileName), StandardCharsets.UTF_8)) {
            out.write("label,units,amount_cents\r\n");
            for (ReportRow row : rows) {
                out.write(csvCell(row.label()) + "," + row.units() + "," + row.amountCents() + "\r\n");
            }
        }
        return Map.of("file", fileName);
    }

    /** Streams an export that was created by {@link #export}. */
    @GetMapping("/exports/download")
    @PreAuthorize("hasRole('VIEWER')")
    public ResponseEntity<Resource> download(
            @AuthenticationPrincipal AuthenticatedUser user, @RequestParam String file) {
        Path path = workspaceDirectory(user).resolve(file);
        if (!Files.isRegularFile(path)) {
            throw new ResponseStatusException(HttpStatus.NOT_FOUND, "export not found");
        }
        return ResponseEntity.ok()
                .contentType(new MediaType("text", "csv", StandardCharsets.UTF_8))
                .header(HttpHeaders.CONTENT_DISPOSITION, "attachment; filename=\"report.csv\"")
                .body(new FileSystemResource(path));
    }

    /**
     * Imports the XML file of the desktop tool. Every {@code <report>} element
     * becomes a draft; elements without a usable title are skipped and reported.
     */
    @PostMapping("/import")
    @PreAuthorize("hasRole('EDITOR')")
    @Transactional
    public ImportResult importDefinitions(
            @AuthenticationPrincipal AuthenticatedUser user, @RequestParam MultipartFile file)
            throws IOException {
        importWarnings.clear();
        NodeList nodes = parse(file).getElementsByTagName("report");
        int imported = 0;
        for (int i = 0; i < nodes.getLength(); i++) {
            Element element = (Element) nodes.item(i);
            String title = childText(element, "title");
            if (title.isBlank() || title.length() > MAX_TITLE_LENGTH) {
                importWarnings.add("report " + (i + 1) + " has no usable title: \"" + abbreviate(title) + "\"");
                continue;
            }
            jdbc.update(
                    "INSERT INTO reports (workspace_id, title, description, status, owner_email, updated_at)"
                            + " VALUES (?, ?, ?, 'DRAFT', ?, CURRENT_TIMESTAMP)",
                    user.workspaceId(), title, childText(element, "description"), user.email());
            imported++;
        }
        log.info("user {} imported {} reports", user.id(), imported);
        return new ImportResult(imported, List.copyOf(importWarnings));
    }

    private static Document parse(MultipartFile file) throws IOException {
        try (InputStream in = file.getInputStream()) {
            DocumentBuilderFactory factory = DocumentBuilderFactory.newInstance();
            factory.setNamespaceAware(false);
            DocumentBuilder builder = factory.newDocumentBuilder();
            return builder.parse(in);
        } catch (SAXException e) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "file is not well-formed XML", e);
        } catch (ParserConfigurationException e) {
            throw new IllegalStateException("no XML parser available", e);
        }
    }

    /** Trimmed text of the first child element with that name, "" when absent. */
    private static String childText(Element parent, String name) {
        NodeList children = parent.getElementsByTagName(name);
        return children.getLength() == 0 ? "" : children.item(0).getTextContent().strip();
    }

    private Report requireReport(AuthenticatedUser user, long id) {
        List<Report> found = jdbc.query(
                "SELECT id, title, status, owner_email, updated_at FROM reports"
                        + " WHERE id = ? AND workspace_id = ?",
                ReportController::mapReport, id, user.workspaceId());
        if (found.isEmpty()) {
            throw new ResponseStatusException(HttpStatus.NOT_FOUND, "report not found");
        }
        return found.get(0);
    }

    private Path workspaceDirectory(AuthenticatedUser user) {
        return exportRoot.resolve(Long.toString(user.workspaceId()));
    }

    private static void requireTitle(String title) {
        if (title == null || title.isBlank() || title.length() > MAX_TITLE_LENGTH) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "title must have 1 to 200 characters");
        }
    }

    private static Report mapReport(ResultSet rs, int rowNumber) throws SQLException {
        return new Report(
                rs.getLong("id"),
                rs.getString("title"),
                rs.getString("status"),
                rs.getString("owner_email"),
                rs.getTimestamp("updated_at").toInstant());
    }

    /** LIKE pattern that matches the text literally anywhere in the column. */
    private static String containsPattern(String text) {
        String escaped = text.toLowerCase(Locale.ROOT)
                .replace("!", "!!").replace("%", "!%").replace("_", "!_");
        return "%" + escaped + "%";
    }

    /**
     * Quotes a CSV cell. Labels are free text, so a leading formula character is
     * prefixed to keep spreadsheet programs from evaluating it.
     */
    private static String csvCell(String value) {
        if (value == null || value.isEmpty()) {
            return "";
        }
        String text = "=+-@\t\r".indexOf(value.charAt(0)) >= 0 ? "'" + value : value;
        return "\"" + text.replace("\"", "\"\"") + "\"";
    }

    private static String abbreviate(String text) {
        return text.length() <= 40 ? text : text.substring(0, 40) + "...";
    }
}
