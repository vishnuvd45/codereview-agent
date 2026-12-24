-- User ids are numbered per tenant: the first user of every tenant has id 1.
CREATE TABLE profiles (
    tenant_id    bigint NOT NULL REFERENCES tenants (id),
    user_id      bigint NOT NULL,
    display_name text NOT NULL,
    email        text NOT NULL,
    title        text NOT NULL DEFAULT '',
    last_seen_at timestamptz,
    PRIMARY KEY (tenant_id, user_id)
);
