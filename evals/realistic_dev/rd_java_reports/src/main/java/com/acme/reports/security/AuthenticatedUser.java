package com.acme.reports.security;

/** Principal placed in the security context by the token filter. */
public record AuthenticatedUser(long id, long workspaceId, String email) {
}
