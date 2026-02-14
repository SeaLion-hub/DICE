-- 018_add_user_role.sql
-- Add role column to users for RBAC (user | admin).

ALTER TABLE users ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'user';

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint WHERE conname = 'chk_users_role'
  ) THEN
    ALTER TABLE users ADD CONSTRAINT chk_users_role CHECK (role IN ('user', 'admin'));
  END IF;
END $$;

COMMENT ON COLUMN users.role IS 'User role: user (default) or admin';
