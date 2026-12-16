-- Per-group Buben moderation roles. Telegram's actual creator remains authoritative.
CREATE TABLE IF NOT EXISTS bot_group_roles (
    group_id UUID NOT NULL,
    user_id BIGINT NOT NULL,
    role SMALLINT NOT NULL CHECK (role BETWEEN 1 AND 4),
    display_name TEXT NOT NULL DEFAULT '',
    assigned_by BIGINT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (group_id, user_id)
);
CREATE INDEX IF NOT EXISTS bot_group_roles_group_role_idx
    ON bot_group_roles(group_id, role DESC);
