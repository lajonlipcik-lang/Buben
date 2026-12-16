-- Reserve role level 5 for the Telegram group creator.
ALTER TABLE bot_group_roles
    DROP CONSTRAINT IF EXISTS bot_group_roles_role_check;
ALTER TABLE bot_group_roles
    ADD CONSTRAINT bot_group_roles_role_check CHECK (role BETWEEN 1 AND 5);
